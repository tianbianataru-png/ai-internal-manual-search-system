"""回答の承認フロー。「要承認」にしたマニュアルを出典にした回答は、管理者が確認するまで質問した人に見せない。

流れ: 質問 → 回答を作る(履歴には本物の回答を pending で保存)→ 質問した人には「確認中」とだけ見せる →
管理者が「承認」すると本来の回答と出典が見えるようになる / 「却下」すると、却下したことと管理者のコメントだけが見える。
FAQの回答(管理者が登録済み)・「資料にない」の回答は対象外。承認待ちの回答は、会話の続き・評価・FAQ候補にも使わない。
"""
import json
import logging
import threading

from app.db.database import get_connection
from app.services import audit_service, review_notify_service, slack_service

log = logging.getLogger(__name__)

PENDING_MESSAGE = "この回答は、担当者が内容を確認しています。確認が終わると「質問履歴」に表示されます(しばらくしてからご覧ください)。"
REJECTED_MESSAGE = "担当者が確認した結果、この回答は公開されませんでした。"
VISIBLE_SQL = "(approval_status IS NULL OR approval_status = 'approved')"  # 質問した人に見せてよい回答の条件
MAX_COMMENT = 500


class ApprovalError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# ---- マニュアルの「要承認」設定 ----
def set_requires_approval(manual_id: int, value: bool) -> tuple[str, bool]:
    with get_connection() as conn:
        row = conn.execute("SELECT filename FROM manuals WHERE id=?", (manual_id,)).fetchone()
        if row is None:
            raise ApprovalError("マニュアルが見つかりません。", 404)
        conn.execute("UPDATE manuals SET requires_approval=? WHERE id=?", (1 if value else 0, manual_id))
    return row["filename"], bool(value)


def manual_ids_requiring(manual_ids) -> set[int]:
    """渡されたマニュアルIDのうち、「要承認」のもの。"""
    ids = sorted({int(i) for i in manual_ids if i is not None})
    if not ids:
        return set()
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT id FROM manuals WHERE requires_approval = 1 AND id IN ({','.join('?' * len(ids))})", ids).fetchall()
    return {r["id"] for r in rows}


def hits_require(hits: list[dict]) -> bool:
    """検索で見つかった文章に、要承認のマニュアルが含まれるか(含まれるなら、回答を作っている途中の文章も見せない)。"""
    return bool(manual_ids_requiring(h["metadata"].get("manual_id") for h in hits))


def sources_require(sources: list[dict]) -> bool:
    return bool(manual_ids_requiring(s.get("manual_id") for s in sources))


# ---- 質問した人への見せ方 ----
def mask(status: str | None, comment: str | None, answer: str, sources: list) -> tuple[str, list]:
    """承認待ち・却下の回答は、本物の回答の代わりに案内文だけを見せる。(回答, 出典)を返す。"""
    if status == "pending":
        return PENDING_MESSAGE, []
    if status == "rejected":
        return REJECTED_MESSAGE + (f"\n担当者のコメント: {comment}" if comment else ""), []
    return answer, sources


# ---- 管理者への通知 ----
def _run_background(fn) -> None:  # テストでは同じ場所で実行できるよう、差し替えられるようにしてある
    threading.Thread(target=fn, daemon=True).start()


def notify_new(history_id: int, question: str, username: str) -> None:
    """承認待ちが増えたことを、見直し期限の通知と同じSlack/Teamsに知らせる(失敗しても回答は止めない)。"""
    urls = review_notify_service._urls()
    if not urls:
        return
    title = "承認待ちの回答があります"
    lines = [f"質問者: {username}", f"質問: {' '.join(question.split())[:100]}", "管理画面の「回答の承認」で確認してください。"]

    def send():
        for channel, url in urls.items():
            if not url.lower().startswith("https://"):
                continue
            try:
                if channel == "Slack":
                    esc = slack_service._escape
                    payload = {"text": "\n".join([f":white_check_mark: *{esc(title)}*", *(f"• {esc(x)}" for x in lines)])}
                else:
                    payload = review_notify_service._teams_payload(title, lines)
                review_notify_service._post(url, payload)
            except Exception as e:  # noqa: BLE001  URLには秘密が含まれるので出さない
                log.warning("承認待ちの通知に失敗(%s): %s", channel, type(e).__name__)
    _run_background(send)


# ---- 管理者の画面 ----
def _item(r) -> dict:
    try:
        sources = [x for x in json.loads(r["sources"]) if isinstance(x, dict)]
    except ValueError:
        sources = []
    return {
        "id": r["id"], "question": r["question"], "answer": r["answer"], "username": r["username"] or "",
        "channel": r["channel"], "created_at": r["created_at"], "status": r["approval_status"],
        "comment": r["approval_comment"] or "", "reviewed_by": r["approval_by"] or "", "reviewed_at": r["approval_at"] or "",
        "sources": [{"manual_name": s.get("manual_name", ""), "page": s.get("page"), "text": s.get("text", "")} for s in sources],
    }


def list_items(status: str | None = "pending", limit: int = 200) -> list[dict]:
    sql = ("SELECT h.*, u.username FROM chat_history h LEFT JOIN users u ON u.id = h.user_id "
           "WHERE h.approval_status IS NOT NULL")
    args: list = []
    if status in ("pending", "approved", "rejected"):
        sql += " AND h.approval_status = ?"
        args.append(status)
    sql += " ORDER BY h.id DESC LIMIT ?"
    args.append(limit)
    with get_connection() as conn:
        return [_item(r) for r in conn.execute(sql, args).fetchall()]


def pending_count() -> int:
    with get_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM chat_history WHERE approval_status = 'pending'").fetchone()[0]


def decide(history_id: int, approve: bool, admin: dict, comment: str = "") -> dict:
    comment = (comment or "").strip()
    if len(comment) > MAX_COMMENT:
        raise ApprovalError(f"コメントは{MAX_COMMENT}文字以内で入力してください。")
    if not approve and not comment:
        raise ApprovalError("却下するときは、質問した人に伝えるコメントを入力してください。")
    with get_connection() as conn:
        # 承認待ちのときだけ更新する(同時に2人が操作しても、先の判断を上書きしない)
        cur = conn.execute(
            "UPDATE chat_history SET approval_status=?, approval_comment=?, approval_by=?, approval_at=datetime('now','localtime') "
            "WHERE id=? AND approval_status='pending'",
            ("approved" if approve else "rejected", comment, admin["username"], history_id))
        if cur.rowcount == 0:
            exists = conn.execute("SELECT approval_status FROM chat_history WHERE id=?", (history_id,)).fetchone()
            if exists is None or exists["approval_status"] is None:
                raise ApprovalError("承認の対象の回答が見つかりません。", 404)
            raise ApprovalError("この回答はすでに確認済みです。", 409)
        row = conn.execute("SELECT h.*, u.username FROM chat_history h LEFT JOIN users u ON u.id = h.user_id WHERE h.id=?",
                           (history_id,)).fetchone()
    return _item(row)
