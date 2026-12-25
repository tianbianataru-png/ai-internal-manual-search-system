"""承認・却下の結果と担当者の回答を、質問した本人にSlack/Teamsで知らせる。

送り先の決め方:
- 承認・却下: Slack/Teamsで聞いた質問は、元のスレッド(会話)。画面で聞いた質問は、本人との1対1のチャット。
- 担当者の回答: 本人との1対1のチャット。1対1で送れないときは、元がチャンネルなら「届きました」とだけ知らせる(本文は出さない)。
1対1のチャットは、Slackはメールアドレスで本人を調べて送る。Teamsは、本人がボットと1対1で話したことがある場合だけ送れる。
送る直前に、利用停止・部署の権限を確かめる。通知に失敗しても、承認や回答の操作は成功のまま(結果は操作ログに残す)。
"""
import json
import logging
import threading

from app.config import get_settings
from app.db.database import get_connection
from app.services import (audit_service, department_service, manual_service, slack_action_service, slack_service,
                          teams_service)

logger = logging.getLogger(__name__)

MAX_QUESTION = 100


def enabled() -> bool:
    return get_settings().asker_notify_enabled and (slack_service.enabled() or teams_service.enabled())


def _run_background(fn) -> None:  # テストでは同じ場所で実行できるよう、差し替えられるようにしてある
    threading.Thread(target=fn, daemon=True).start()


# ---- 送り先の記録(質問を受けたときに呼ぶ。失敗しても回答は止めない) ----
def remember_slack(history_id: int, channel: str, thread_ts: str, private: bool) -> None:
    _save_origin(history_id, "slack", private, {"channel": channel, "thread_ts": thread_ts})


def remember_teams(history_id: int, user_id: int, activity: dict) -> None:
    conversation = activity.get("conversation") or {}
    private = conversation.get("conversationType") == "personal"
    ref = {k: activity.get(k) for k in ("id", "serviceUrl", "conversation", "from", "recipient")}
    _save_origin(history_id, "teams", private, ref)
    if private:
        try:
            with get_connection() as conn:
                conn.execute("INSERT OR REPLACE INTO teams_personal_refs(user_id, data) VALUES (?,?)",
                             (user_id, json.dumps(ref, ensure_ascii=False)))
        except Exception:  # noqa: BLE001
            logger.exception("Teamsの1対1の送り先の記録に失敗")


def _save_origin(history_id: int, kind: str, private: bool, data: dict) -> None:
    try:
        with get_connection() as conn:
            conn.execute("INSERT OR REPLACE INTO notify_origins(history_id, kind, private, data) VALUES (?,?,?,?)",
                         (history_id, kind, int(private), json.dumps(data, ensure_ascii=False)))
    except Exception:  # noqa: BLE001
        logger.exception("通知の送り先の記録に失敗")


# ---- 通知 ----
def approval_decided(history_id: int, admin: dict) -> None:
    """承認・却下の直後に呼ぶ。"""
    if enabled():
        _run_background(lambda: _safely(_send_approval, history_id, admin))


def escalation_answered(escalation_id: int, admin: dict) -> None:
    """担当者が回答を返した直後に呼ぶ。"""
    if enabled():
        _run_background(lambda: _safely(_send_answer, escalation_id, admin))


def _safely(fn, target_id: int, admin: dict) -> None:
    try:
        fn(target_id, admin)
    except Exception:  # noqa: BLE001
        logger.exception("質問者への通知に失敗")
        audit_service.record("answer_notify", user=admin, detail=f"#{target_id} 通知に失敗")


def _short(question: str) -> str:
    q = " ".join(question.split())
    return q if len(q) <= MAX_QUESTION else q[:MAX_QUESTION - 1] + "…"


def _load(history_id: int, user_id: int | None = None):
    """(履歴, 利用者, 元の送り先)。履歴が削除された・利用停止の人には送らないので、そのときは None。"""
    with get_connection() as conn:
        history = conn.execute("SELECT * FROM chat_history WHERE id=?", (history_id,)).fetchone()
        if history is None or (user_id is not None and history["user_id"] != user_id):
            return None
        user = conn.execute("SELECT id, email, disabled FROM users WHERE id=?", (history["user_id"],)).fetchone()
        if user is None or user["disabled"]:
            return None
        row = conn.execute("SELECT kind, private, data FROM notify_origins WHERE history_id=?", (history_id,)).fetchone()
    origin = {"kind": row["kind"], "private": bool(row["private"]), "data": json.loads(row["data"])} if row else None
    return history, user, origin


def _body(kind: str, head: str, result: dict) -> str:
    """kind(slack / teams)の書式で、見出しと本文をつなげる。見出しには利用者の入力が入るので無害化する。"""
    service = slack_service if kind == "slack" else teams_service
    head = slack_service._escape(head)
    if kind == "teams":
        head = head.replace("\n", "\n\n")
    return head + ("\n\n" if kind == "teams" else "\n") + service.format_reply(result)


def _post_slack(channel: str, head: str, result: dict, thread_ts: str | None = None) -> None:
    """Slackへ投稿する。公開できた回答(result に id がある)には、評価などのボタンを付ける。"""
    text = _body("slack", head, result)
    slack_service.post_message(channel, text, thread_ts=thread_ts,
                               blocks=slack_action_service.answer_blocks(text, result))


def _send_origin(origin: dict, head: str, result: dict) -> str | None:
    """元のスレッド(会話)へ送る。送れたら送り先の名前、その連携が無効なら None。"""
    kind, data = origin["kind"], origin["data"]
    if kind == "slack" and slack_service.enabled():
        _post_slack(data["channel"], head, result, thread_ts=data["thread_ts"])
        return "Slack(元のスレッド)"
    if kind == "teams" and teams_service.enabled():
        teams_service.post_reply(data, _body(kind, head, result))
        return "Teams(元の会話)"
    return None


def _send_direct(user, head: str, result: dict) -> str | None:
    """本人との1対1のチャットへ送る。送れる手段がなければ None。"""
    if slack_service.enabled() and user["email"]:
        try:
            slack_user = slack_service.find_user_by_email(user["email"])
        except Exception:  # noqa: BLE001  Slackにいない人など。Teamsを試す
            logger.warning("Slackの利用者を調べられませんでした", exc_info=True)
        else:
            _post_slack(slack_user, head, result)
            return "Slack(本人あて)"
    if teams_service.enabled():
        with get_connection() as conn:
            row = conn.execute("SELECT data FROM teams_personal_refs WHERE user_id=?", (user["id"],)).fetchone()
        if row:
            teams_service.send_message(json.loads(row["data"]), _body("teams", head, result))
            return "Teams(本人あて)"
    return None


def _can_see(user_id: int, sources: list[dict]) -> bool:
    """出典のマニュアルを、今もすべて見られるか(回答を作ったあとに権限が変わっていないか)。"""
    allowed = department_service.accessible_manual_ids(user_id)
    return allowed is None or all(s.get("manual_id") in allowed for s in sources)


def _send_approval(history_id: int, admin: dict) -> None:
    loaded = _load(history_id)
    if loaded is None:
        return
    history, user, origin = loaded
    question = f"質問: {_short(history['question'])}"
    if history["approval_status"] == "approved":
        sources = [s for s in json.loads(history["sources"]) if isinstance(s, dict)]
        if _can_see(user["id"], sources):
            head = f"担当者が内容を確認し、回答を公開しました。\n{question}"
            result = {"id": history_id, "answer": history["answer"], "sources": sources,
                      "stale": manual_service.stale_warnings(sources)}
        else:
            head = f"担当者の確認が終わりました。\n{question}"
            result = {"answer": "閲覧できる範囲が変わったため、回答はここに表示できません。「質問履歴」で確認してください。"}
    elif history["approval_status"] == "rejected":
        head = f"担当者が確認した結果、回答は公開されませんでした。\n{question}"
        result = {"answer": f"担当者のコメント: {history['approval_comment']}"}
    else:
        return
    sent = _send_origin(origin, head, result) if origin else None
    sent = sent or _send_direct(user, head, result)
    _record(history_id, admin, sent)


def _send_answer(escalation_id: int, admin: dict) -> None:
    with get_connection() as conn:
        esc = conn.execute("SELECT * FROM escalations WHERE id=?", (escalation_id,)).fetchone()
    if esc is None or not esc["answer"]:
        return
    loaded = _load(esc["history_id"], esc["user_id"])
    if loaded is None:
        return
    history, user, origin = loaded
    head = f"担当者から回答が届きました。\n質問: {_short(history['question'])}"
    result = {"answer": esc["answer"]}
    sent = _send_direct(user, head, result)
    if sent is None and origin:
        if not origin["private"]:  # チャンネルには、担当者の回答の本文も質問も出さない
            head = "担当者から回答が届きました。"
            result = {"answer": "このシステムの「質問履歴」で確認してください。"}
        sent = _send_origin(origin, head, result)
    _record(history["id"], admin, sent)


def _record(history_id: int, admin: dict, sent: str | None) -> None:
    audit_service.record("answer_notify", user=admin, detail=f"履歴#{history_id} {sent or '送り先がないため通知なし'}")
