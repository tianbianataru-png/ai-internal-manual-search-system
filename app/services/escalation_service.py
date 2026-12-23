"""担当者への転送。AIが答えられなかった(または納得できなかった)質問を、人の担当者に回す。

利用者が回答の下の「担当者に聞く」を押すと、質問(と任意の補足)を担当者のSlack/Teamsチャンネルへ送り、記録を残す。
管理者は「担当者への転送」の一覧で、回答を書いて返すか、回答なしで対応済みにできる。
返した回答は、質問者の「質問履歴」に表示される(開くまでは未読として件数を出す)。
送り先は ESCALATE_SLACK_WEBHOOK_URL / ESCALATE_TEAMS_WEBHOOK_URL(受信Webhook)。どちらも空なら、
見直し期限の通知と同じ REVIEW_NOTIFY_* の送り先を使う。送り先がなければ転送は無効(ボタンも出さない)。
送る文章は、機密情報のマスキングを通す(パスワードなどを、チャンネルに流さないため)。
"""
from app.config import get_settings
from app.db.database import get_connection
from app.services import audit_service, masking_service, review_notify_service, slack_service

MAX_NOTE = 500
MAX_QUESTION_SENT = 500
MAX_ANSWER = 2000


class EscalationError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _urls() -> dict[str, str]:
    s = get_settings()
    urls = {"Slack": (s.escalate_slack_webhook_url or "").strip(), "Teams": (s.escalate_teams_webhook_url or "").strip()}
    urls = {k: v for k, v in urls.items() if v}
    return urls or review_notify_service._urls()


def enabled() -> bool:
    return bool(_urls())


def _lines(esc: dict) -> tuple[str, list[str]]:
    title = f"担当者への転送: 質問が届きました(#{esc['id']})"
    q, _ = masking_service.inspect(esc["question"][:MAX_QUESTION_SENT])
    lines = [f"質問者: {esc['username']}", f"質問: {q}"]
    if esc["note"]:
        n, _ = masking_service.inspect(esc["note"])
        lines.append(f"補足: {n}")
    lines.append("画面の「担当者への転送」タブから、回答を返せます。")
    return title, lines


def _send(esc: dict) -> tuple[list[str], dict[str, str]]:
    title, lines = _lines(esc)
    sent, failed = [], {}
    for channel, url in _urls().items():
        if not url.lower().startswith("https://"):
            failed[channel] = "URLは https:// で始まる必要があります。"
            continue
        try:
            if channel == "Slack":
                esc_ = slack_service._escape
                payload = {"text": "\n".join([f":raising_hand: *{esc_(title)}*", *(f"• {esc_(x)}" for x in lines)])}
            else:
                payload = review_notify_service._teams_payload(title, lines)
            review_notify_service._post(url, payload)
            sent.append(channel)
        except Exception as e:  # noqa: BLE001  URLには秘密が含まれるので、エラー本文だけ
            failed[channel] = f"{type(e).__name__}: {e}"[:150]
    return sent, failed


def _row(r) -> dict:
    return {
        "id": r["id"], "history_id": r["history_id"], "username": r["username"], "question": r["question"],
        "note": r["note"], "status": r["status"], "sent": [c for c in r["sent"].split(",") if c],
        "failed": [c for c in r["failed"].split(",") if c],
        "created_at": r["created_at"], "resolved_at": r["resolved_at"], "resolved_by": r["resolved_by"],
        "answer": r["answer"], "answered_at": r["answered_at"], "answered_by": r["answered_by"], "seen_at": r["seen_at"],
    }


def create(history_id: int, user: dict, note: str = "") -> dict:
    """自分の質問履歴の1件を担当者へ転送する。送れなくても記録は残し、管理者の一覧から見られるようにする。"""
    if not enabled():
        raise EscalationError("担当者への転送は設定されていません(管理者に連絡してください)。", 503)
    note = (note or "").strip()
    if len(note) > MAX_NOTE:
        raise EscalationError(f"補足は{MAX_NOTE}文字以内にしてください。")
    with get_connection() as conn:
        h = conn.execute("SELECT id, question FROM chat_history WHERE id=? AND user_id=?", (history_id, user["id"])).fetchone()
        if h is None:
            raise EscalationError("履歴が見つかりません。", 404)
        dup = conn.execute("SELECT id FROM escalations WHERE history_id=? AND status='open'", (history_id,)).fetchone()
        if dup:
            raise EscalationError("この質問は、すでに担当者へ転送済みです(対応を待っています)。", 409)
        eid = conn.execute(
            "INSERT INTO escalations(history_id, user_id, username, question, note) VALUES (?,?,?,?,?)",
            (history_id, user["id"], user["username"], h["question"], note)).lastrowid
        row = conn.execute("SELECT * FROM escalations WHERE id=?", (eid,)).fetchone()
    sent, failed = _send(_row(row))
    with get_connection() as conn:
        conn.execute("UPDATE escalations SET sent=?, failed=? WHERE id=?", (",".join(sent), ",".join(failed), eid))
        row = conn.execute("SELECT * FROM escalations WHERE id=?", (eid,)).fetchone()
    result = _row(row)
    result["failed_reasons"] = failed
    return result


def list_all(status: str | None = None, limit: int = 200) -> list[dict]:
    # deliverable: 質問者の履歴が残っていて、回答を届けられる
    sql, args = ("SELECT *, EXISTS(SELECT 1 FROM chat_history h WHERE h.id=escalations.history_id "
                 "AND h.user_id=escalations.user_id) AS deliverable FROM escalations"), []
    if status in ("open", "done"):
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with get_connection() as conn:
        return [{**_row(r), "deliverable": bool(r["deliverable"])} for r in conn.execute(sql, args).fetchall()]


def answer(escalation_id: int, admin: dict, text: str) -> dict:
    """質問者に回答を返して、対応済みにする。書き直すと上書きし、質問者にはもう一度未読として出る。"""
    text = (text or "").strip()
    if not text:
        raise EscalationError("回答を入力してください。")
    if len(text) > MAX_ANSWER:
        raise EscalationError(f"回答は{MAX_ANSWER}文字以内にしてください。")
    with get_connection() as conn:
        esc = conn.execute("SELECT history_id, user_id FROM escalations WHERE id=?", (escalation_id,)).fetchone()
        if esc is None:
            raise EscalationError("転送が見つかりません。", 404)
        if conn.execute("SELECT 1 FROM chat_history WHERE id=? AND user_id=?", (esc["history_id"], esc["user_id"])).fetchone() is None:
            raise EscalationError("質問者の履歴が削除されているため、回答を届けられません。直接連絡してください。", 409)
        conn.execute(
            "UPDATE escalations SET answer=?, answered_at=datetime('now','localtime'), answered_by=?, seen_at=NULL, "
            "status='done', resolved_at=COALESCE(resolved_at, datetime('now','localtime')), "
            "resolved_by=COALESCE(resolved_by, ?) WHERE id=?",
            (text, admin["username"], admin["username"], escalation_id))
        return _row(conn.execute("SELECT * FROM escalations WHERE id=?", (escalation_id,)).fetchone())


# ---- 質問した人への見せ方 ----
def for_history(history_id: int, user_id: int) -> list[dict]:
    """自分の履歴1件の転送と回答(古い順)。開いた回答は既読にする。担当者の名前は返さない。"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT status, note, answer, answered_at, created_at FROM escalations "
            "WHERE history_id=? AND user_id=? ORDER BY id", (history_id, user_id)).fetchall()
        conn.execute(
            "UPDATE escalations SET seen_at=datetime('now','localtime') "
            "WHERE history_id=? AND user_id=? AND answer<>'' AND seen_at IS NULL", (history_id, user_id))
    return [dict(r) for r in rows]


def states(user_id: int) -> dict[int, dict]:
    """履歴IDごとの転送の状態(一覧の表示用)。status は answered / open / done。"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT history_id, MAX(answer<>'') AS answered, MAX(status='open') AS waiting, "
            "MAX(answer<>'' AND seen_at IS NULL) AS unread FROM escalations WHERE user_id=? GROUP BY history_id",
            (user_id,)).fetchall()
    return {r["history_id"]: {"status": "open" if r["waiting"] else "answered" if r["answered"] else "done",
                              "unread": bool(r["unread"])} for r in rows}


def unread_count(user_id: int) -> int:
    """まだ開いていない回答がある質問の数(削除した履歴は数えない)。"""
    with get_connection() as conn:
        return conn.execute(
            "SELECT COUNT(DISTINCT e.history_id) FROM escalations e "
            "JOIN chat_history h ON h.id=e.history_id AND h.user_id=e.user_id "
            "WHERE e.user_id=? AND e.answer<>'' AND e.seen_at IS NULL", (user_id,)).fetchone()[0]


def resolve(escalation_id: int, admin: dict) -> dict:
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE escalations SET status='done', resolved_at=datetime('now','localtime'), resolved_by=? "
            "WHERE id=? AND status='open'", (admin["username"], escalation_id))
        if cur.rowcount == 0:
            exists = conn.execute("SELECT 1 FROM escalations WHERE id=?", (escalation_id,)).fetchone()
            raise EscalationError("すでに対応済みです。" if exists else "転送が見つかりません。", 409 if exists else 404)
        return _row(conn.execute("SELECT * FROM escalations WHERE id=?", (escalation_id,)).fetchone())
