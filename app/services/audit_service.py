"""操作ログ(ログイン・ユーザー管理・マニュアル管理の記録)。パスワードなどの秘密は記録しない。"""
import hashlib
import hmac
import json
import logging
from datetime import datetime

from fastapi import Request

from app.config import get_settings
from app.db.database import get_connection

logger = logging.getLogger(__name__)

# 記録する操作の種類
ACTIONS = (
    "login", "login_failed", "sso_login", "logout", "password_change",
    "user_create", "password_reset", "user_delete", "account_locked", "user_unlock", "user_disable", "user_enable", "user_email", "backup", "backup_auto", "backup_verify",
    "manual_upload", "manual_update", "manual_delete", "manual_category", "manual_restore",
    "manual_review_due", "manual_departments", "user_departments", "department_create", "department_rename", "department_delete",
    "manual_import", "faq_create", "faq_update", "faq_delete", "faq_enabled",
    "faq_suggest_dismiss", "faq_suggest_restore",
    "manual_review_done", "unanswered_resolve", "unanswered_restore", "review_notify",
    "eval_case_approve", "eval_case_reject", "eval_case_delete", "eval_case_add", "eval_run", "eval_baseline",
    "manual_draft", "escalate", "escalate_resolve", "escalate_answer", "answer_notify", "conflict_scan", "conflict_dismiss", "conflict_reopen",
    # 閲覧の記録(誰が何を聞き、どの資料を開いたか)
    "ask", "manual_view", "manual_version_download",
)
MAX_DETAIL = 200


def client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _digest(prev: str, user_id, username: str, action: str, detail: str, ip: str, created_at: str) -> str:
    """1件分のハッシュ。直前の行のハッシュを含めるので、途中の行の書き換え・削除があとから分かる。
    AUDIT_HMAC_KEY があれば鍵つき(DBだけを手に入れた人は、書き換えたあとのハッシュを作り直せない)。"""
    payload = json.dumps([prev, user_id, username, action, detail, ip, created_at], ensure_ascii=False).encode()
    key = get_settings().audit_hmac_key.encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest() if key else hashlib.sha256(payload).hexdigest()


def record(action: str, request: Request | None = None, user: dict | None = None,
           username: str = "", detail: str = "") -> None:
    """ログを1件残す。記録に失敗しても、本来の操作は止めない。"""
    try:
        if user:
            username = user["username"]
        user_id = user["id"] if user else None
        username = (username or "")[:50]
        detail = (detail or "")[:MAX_DETAIL]
        ip = client_ip(request) if request else ""
        created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")  # 直前のハッシュを読んで書くまでの間に、別の記録が割り込まないようにする
            last = conn.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
            prev = (last["hash"] or "") if last else ""
            conn.execute(
                "INSERT INTO audit_log(user_id, username, action, detail, ip, created_at, hash) VALUES (?,?,?,?,?,?,?)",
                (user_id, username, action, detail, ip, created_at,
                 _digest(prev, user_id, username, action, detail, ip, created_at)),
            )
    except Exception:  # noqa: BLE001
        logger.exception("操作ログの記録に失敗しました: %s", action)


def record_ask(user_id: int, question: str, sources: list[dict], channel: str = "web") -> None:
    """質問を記録する(Web・Slack・Teams共通)。AUDIT_LOG_QUESTIONS=false なら質問文は残さず、見た資料の名前だけ残す。"""
    try:
        with get_connection() as conn:
            row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
        names = list(dict.fromkeys(s.get("manual_name") or "" for s in sources if s.get("manual_name")))
        cited = "、".join(names) if names else "出典なし"
        text = " ".join((question or "").split())[:80] if get_settings().audit_log_questions else "(質問文は記録しない設定)"
        record("ask", user={"id": user_id, "username": row["username"] if row else ""},
               detail=f"[{channel}] {text} → {cited}")
    except Exception:  # noqa: BLE001
        logger.exception("質問の記録に失敗しました")


def _filters(action: str | None, username: str | None, date_from: str | None, date_to: str | None,
             keyword: str | None) -> tuple[str, list]:
    where: list[str] = []
    params: list = []
    if action:
        where.append("action = ?")
        params.append(action)
    for col, value in (("username", username), ("detail", keyword)):
        value = (value or "").strip()
        if value:
            esc = value.replace("!", "!!").replace("%", "!%").replace("_", "!_")  # LIKEのワイルドカードを文字として扱う
            where.append(f"{col} LIKE ? ESCAPE '!'")
            params.append(f"%{esc}%")
    if date_from:
        where.append("date(created_at) >= ?")
        params.append(date_from)
    if date_to:
        where.append("date(created_at) <= ?")
        params.append(date_to)
    return (" WHERE " + " AND ".join(where)) if where else "", params


def list_logs(limit: int = 100, offset: int = 0, action: str | None = None, username: str | None = None,
              date_from: str | None = None, date_to: str | None = None, keyword: str | None = None) -> list[dict]:
    """新しい順。username・keyword は部分一致、date_from・date_to は YYYY-MM-DD(その日を含む)。"""
    where, params = _filters(action, username, date_from, date_to, keyword)
    sql = f"SELECT id, username, action, detail, ip, created_at FROM audit_log{where} ORDER BY id DESC LIMIT ? OFFSET ?"
    with get_connection() as conn:
        return [dict(r) for r in conn.execute(sql, [*params, limit, offset]).fetchall()]


def verify() -> dict:
    """ハッシュのつながりを確かめる。
    {ok, checked(確かめた件数), legacy(ハッシュ導入前で確かめられない件数), broken_id(最初におかしかった行のID)}。
    分かるのは、途中の行の書き換え・削除・挿入。いちばん新しい側の行をまとめて消された場合は分からない
    (バックアップや外部への保管と合わせて使う)。"""
    checked = legacy = 0
    prev = ""
    started = False
    with get_connection() as conn:
        for r in conn.execute("SELECT id, user_id, username, action, detail, ip, created_at, hash FROM audit_log ORDER BY id"):
            if not r["hash"]:
                if started:  # つながりが始まったあとにハッシュのない行がある=あとから挿入された
                    return {"ok": False, "checked": checked, "legacy": legacy, "broken_id": r["id"]}
                legacy += 1
                continue
            started = True
            expected = _digest(prev, r["user_id"], r["username"], r["action"], r["detail"], r["ip"], r["created_at"])
            if not hmac.compare_digest(expected, r["hash"]):
                return {"ok": False, "checked": checked, "legacy": legacy, "broken_id": r["id"]}
            prev = r["hash"]
            checked += 1
    return {"ok": True, "checked": checked, "legacy": legacy, "broken_id": None}
