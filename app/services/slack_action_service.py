"""Slackの回答に付けるボタン(評価・担当者に聞く)。

流れ: 回答にボタンを付けて投稿 → 押されると、Slackが /api/slack/interactions に送る → 署名を検証してすぐ200を返す
      → 裏で「Slackのメール → このシステムのユーザー」を照合し、画面と同じ評価・転送の処理を呼ぶ → 押した人だけに見える返事を出す。
押せるのは質問した本人だけ(チャンネルでは、ほかのメンバーにもボタンが見えるため、毎回確かめる)。
"""
import json
import logging
import urllib.request

from app.config import get_settings
from app.db.database import get_connection
from app.services import audit_service, auth_service, escalation_service, history_service, slack_service
from app.services.escalation_service import EscalationError
from app.services.history_service import HistoryError

logger = logging.getLogger(__name__)

RATE_GOOD, RATE_BAD, ESCALATE = "answer_good", "answer_bad", "answer_escalate"
RESPONSE_URL_PREFIX = "https://hooks.slack.com/"
MAX_SECTION_CHARS = 3000  # Slackの1ブロックに入る文字数の上限(超えると投稿が失敗する)

MSG_NOT_OWNER = "このボタンを使えるのは、質問した本人だけです。"
MSG_UNLINKED = "あなたのSlackのメールアドレスが、このシステムのユーザーに登録されていないため操作できません。"
MSG_ERROR = "操作に失敗しました。時間をおいて、もう一度お試しください。"


def _button(label: str, action_id: str, history_id: int, confirm: dict | None = None) -> dict:
    button = {"type": "button", "action_id": action_id, "value": str(history_id),
              "text": {"type": "plain_text", "text": label}}
    if confirm:
        button["confirm"] = confirm
    return button


def answer_blocks(text: str, result: dict) -> list[dict] | None:
    """回答の投稿に付けるブロック。ボタンを付けない場合(無効・承認待ち)は None。"""
    if not get_settings().slack_buttons_enabled or result.get("pending") or not result.get("id"):
        return None
    history_id = result["id"]
    buttons = [_button("👍 役に立った", RATE_GOOD, history_id), _button("👎 役に立たなかった", RATE_BAD, history_id)]
    if escalation_service.enabled():
        confirm = {"title": {"type": "plain_text", "text": "担当者に聞く"},
                   "text": {"type": "plain_text", "text": "この質問を担当者に送ります。よろしいですか?"},
                   "confirm": {"type": "plain_text", "text": "送る"},
                   "deny": {"type": "plain_text", "text": "やめる"}}
        buttons.append(_button("担当者に聞く", ESCALATE, history_id, confirm))
    # 承認の通知は見出しの分だけ長くなるので、上限を超える場合は分ける
    sections = [{"type": "section", "text": {"type": "mrkdwn", "text": text[i:i + MAX_SECTION_CHARS]}}
                for i in range(0, len(text), MAX_SECTION_CHARS)]
    return [*sections, {"type": "actions", "elements": buttons}]


def _respond(response_url: str, text: str, thread_ts: str | None) -> None:
    """押した人だけに見える返事を出す(元の回答は書き換えない)。"""
    if not response_url.startswith(RESPONSE_URL_PREFIX):
        logger.warning("Slackの返信先URLが想定外のため、返事を送りません")
        return
    payload = {"response_type": "ephemeral", "replace_original": False, "text": text}
    if thread_ts:
        payload["thread_ts"] = thread_ts
    req = urllib.request.Request(response_url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=slack_service.HTTP_TIMEOUT):
        pass


def _perform(action_id: str, history_id: int, slack_user_id: str) -> str:
    """ボタン1回分の操作をして、押した人への返事の文を返す。"""
    email = slack_service.fetch_email(slack_user_id)
    user = auth_service.find_active_by_email(email)
    if user is None:
        return MSG_UNLINKED
    with get_connection() as conn:
        owned = conn.execute("SELECT 1 FROM chat_history WHERE id=? AND user_id=?", (history_id, user["id"])).fetchone()
    if owned is None:  # 他人の質問、または履歴が削除されている
        return MSG_NOT_OWNER
    try:
        if action_id == ESCALATE:
            r = escalation_service.create(history_id, user)
            audit_service.record("escalate", user=user, detail=f"#{r['id']} Slackから 送信: {'、'.join(r['sent']) or 'なし'}"
                                 + (f" / 失敗: {'、'.join(r['failed'])}" if r["failed"] else ""))
            if r["sent"]:
                return "担当者に送りました。回答が届いたらお知らせします。" if get_settings().asker_notify_enabled \
                    else "担当者に送りました。回答は「質問履歴」で確認してください。"
            return "担当者への通知は送れませんでしたが、質問は記録しました(管理者の一覧に表示されます)。"
        rating = "good" if action_id == RATE_GOOD else "bad"
        history_service.set_rating(history_id, user["id"], rating)
        return f"「{'役に立った' if rating == 'good' else '役に立たなかった'}」と評価しました。ありがとうございます。"
    except (EscalationError, HistoryError) as e:
        return str(e)


def handle(payload: dict) -> None:
    """block_actions の1件を処理する(裏のスレッドから呼ぶ。例外は出さない)。"""
    try:
        if payload.get("type") != "block_actions":
            return
        action = (payload.get("actions") or [{}])[0]
        action_id, value = action.get("action_id"), str(action.get("value") or "")
        slack_user_id = (payload.get("user") or {}).get("id")
        response_url = payload.get("response_url") or ""
        if action_id not in (RATE_GOOD, RATE_BAD, ESCALATE) or not (value.isdigit() and slack_user_id and response_url):
            return
        try:
            reply = _perform(action_id, int(value), slack_user_id)
        except Exception:  # noqa: BLE001
            logger.exception("Slackのボタン操作に失敗")
            reply = MSG_ERROR
        _respond(response_url, reply, (payload.get("container") or {}).get("thread_ts"))
    except Exception:  # noqa: BLE001
        logger.exception("Slackのボタンの処理に失敗")
