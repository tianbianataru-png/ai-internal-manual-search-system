"""Slack連携: Slackのボットに質問すると、登録マニュアルだけを根拠にした回答を返す。

流れ: Slackが /api/slack/events にイベントを送る → 署名を検証 → すぐ200を返す(Slackは3秒以内の応答を求める)
      → 裏で「Slackのメール → このシステムのユーザー」を照合し、そのユーザーの権限(部署の制限)で質問に答え、スレッドに返信する。
メールが登録されていない人・停止中のユーザーには回答しない(部署ごとの閲覧制限を守るため)。
"""
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

from app.config import get_settings
from app.services import auth_service, qa_service, thread_service
from app.services.embedding import EmbeddingError

logger = logging.getLogger(__name__)

SLACK_API = "https://slack.com/api/"
MAX_AGE_SECONDS = 300  # 署名の時刻がこれより古い(または先の)リクエストは受け付けない(使い回しの防止)
MAX_REPLY_CHARS = 3000  # Slackの1メッセージの表示に収まる長さの目安
HTTP_TIMEOUT = 10

MSG_UNLINKED = ("あなたのSlackのメールアドレスが、このシステムのユーザーに登録されていないため回答できません。"
                "管理者に、メールアドレスの登録を依頼してください。")
MSG_NO_EMAIL = "Slackからメールアドレスを取得できなかったため回答できません。管理者に連絡してください(ボットの権限 users:read.email が必要です)。"
MSG_EMPTY = "質問を入力してください。(例: 有給休暇の申請方法を教えてください)"
MSG_ERROR = "回答の生成中にエラーが発生しました。時間をおいて、もう一度お試しください。"


def enabled() -> bool:
    s = get_settings()
    return bool(s.slack_bot_token and s.slack_signing_secret)


# ---- 署名の検証 ----
def verify_signature(body: bytes, timestamp: str | None, signature: str | None, secret: str | None = None,
                     now: float | None = None) -> bool:
    """Slackが付ける署名(v0)を検証する。秘密(署名シークレット)を知っているSlackからのリクエストだけを通す。"""
    secret = get_settings().slack_signing_secret if secret is None else secret
    if not (secret and timestamp and signature):
        return False
    try:
        if abs((time.time() if now is None else now) - int(timestamp)) > MAX_AGE_SECONDS:
            return False
    except ValueError:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# ---- Slack API(標準ライブラリだけで呼ぶ) ----
def _call(method: str, params: dict | None = None, payload: dict | None = None) -> dict:
    token = get_settings().slack_bot_token
    if payload is not None:
        req = urllib.request.Request(
            SLACK_API + method, data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
    else:
        req = urllib.request.Request(
            SLACK_API + method + "?" + urllib.parse.urlencode(params or {}),
            headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as res:
        data = json.loads(res.read().decode("utf-8"))
    if not data.get("ok"):
        raise RuntimeError(f"Slack API {method} が失敗しました: {data.get('error', '不明')}")
    return data


def fetch_email(slack_user_id: str) -> str | None:
    """SlackユーザーIDからメールアドレスを調べる(users:read.email の権限が必要)。"""
    data = _call("users.info", {"user": slack_user_id})
    return (data.get("user", {}).get("profile", {}) or {}).get("email") or None


def post_message(channel: str, text: str, thread_ts: str | None = None, blocks: list | None = None) -> None:
    payload = {"channel": channel, "text": text}
    if blocks:  # ボタンなど。このとき text は、通知の一覧などに出る代わりの文になる
        payload["blocks"] = blocks
    if thread_ts:
        payload["thread_ts"] = thread_ts
    _call("chat.postMessage", payload=payload)


def find_user_by_email(email: str) -> str:
    """メールアドレスからSlackのユーザーIDを調べる(本人あての通知に使う。users:read.email の権限が必要)。"""
    return _call("users.lookupByEmail", {"email": email})["user"]["id"]


# ---- 質問の取り出し・回答の整形 ----
_MENTION = re.compile(r"<@[A-Z0-9]+(?:\|[^>]*)?>")


def extract_question(text: str) -> str:
    """メッセージから、ボットへのメンション(@ボット名)を取り除いた質問文を返す。"""
    return _MENTION.sub("", text or "").strip()


def _escape(text: str) -> str:
    """Slackの特殊文字(& < >)を無害にする(@チャンネル宛ての通知などを勝手に起こさないため)。"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _source_line(s: dict) -> str:
    name = s.get("manual_name") or "不明"
    unit = "スライド" if name.lower().endswith(".pptx") else "シート" if name.lower().endswith(".xlsx") else "p."
    label = f"{name}({unit}{s['page']})" if s.get("page") is not None else name
    return f"• {'[%s] ' % s['ref'] if s.get('ref') is not None else ''}{_escape(label)}"


def format_reply(result: dict) -> str:
    """回答の結果(qa_service.ask の戻り値)を、Slackに投稿する文章にする。"""
    lines = [_escape(result["answer"])]
    if result.get("from_faq"):
        lines.append("\n_(管理者が登録したFAQの回答です)_")
    sources = result.get("sources") or []
    if sources:
        lines += ["", "*出典*", *dict.fromkeys(_source_line(s) for s in sources)]
    stale = result.get("stale") or []
    if stale:
        lines += ["", "*注意*: 見直し期限を過ぎたマニュアルを根拠にしているため、内容が古い可能性があります", *(f"• {_escape(w['manual_name'])}(期限 {w['review_due']})" for w in stale)]
    related = result.get("related") or []
    if related:
        lines += ["", "*近い資料(回答の根拠ではありません)*", *dict.fromkeys(_source_line(s) for s in related)]
    text = "\n".join(lines)
    if len(text) > MAX_REPLY_CHARS:
        text = text[: MAX_REPLY_CHARS - 1] + "…"
    return text


def answer_for(slack_user_id: str, text: str, thread_key: str | None = None, on_result=None) -> str:
    """Slackの発言1件に対する返信文を作る(本人確認 → 質問 → 整形)。例外は出さず、利用者向けの文を返す。"""
    question = extract_question(text)
    if not question:
        return MSG_EMPTY
    try:
        email = fetch_email(slack_user_id)
    except Exception:
        logger.exception("Slackのメールアドレス取得に失敗")
        return MSG_NO_EMAIL
    if not email:
        return MSG_NO_EMAIL
    user = auth_service.find_active_by_email(email)
    if user is None:
        return MSG_UNLINKED
    try:
        result = thread_service.ask(question, user["id"], thread_key)
        if on_result:
            on_result(result)
        return format_reply(result)
    except qa_service.QuestionError as e:
        return str(e)
    except (qa_service.ChatError, EmbeddingError) as e:
        return str(e)
    except Exception:
        logger.exception("Slackの質問への回答に失敗")
        return MSG_ERROR


# ---- イベントの処理 ----
_seen: "OrderedDict[str, None]" = OrderedDict()
_seen_lock = threading.Lock()
MAX_SEEN = 1000


def _first_time(key: str) -> bool:
    """同じイベントを2回処理しない(Slackは応答が遅いと同じイベントを再送する)。"""
    with _seen_lock:
        if key in _seen:
            return False
        _seen[key] = None
        while len(_seen) > MAX_SEEN:
            _seen.popitem(last=False)
        return True


def handle_event(payload: dict) -> None:
    """event_callback の1件を処理して、スレッドに返信する(裏のスレッドから呼ぶ。例外は出さない)。"""
    try:
        event = payload.get("event") or {}
        etype, channel = event.get("type"), event.get("channel")
        user_id, ts = event.get("user"), event.get("ts")
        if not (channel and user_id and ts):
            return
        # ボット自身・他のボットの発言、編集・削除などは無視する(ボット同士の無限ループの防止)
        if event.get("bot_id") or event.get("subtype"):
            return
        is_dm = etype == "message" and event.get("channel_type") == "im"
        if not (is_dm or etype == "app_mention"):
            return
        if not _first_time(f"{channel}:{ts}"):  # app_mention と message が同じ発言で2回届く場合にも効く
            return
        thread_ts = event.get("thread_ts") or ts  # 返信先のスレッド。同じスレッドでの質問は「会話の続き」になる
        from app.services import asker_notify_service, slack_action_service  # 循環import回避
        results = []

        def on_result(r):
            results.append(r)
            asker_notify_service.remember_slack(r["id"], channel, thread_ts, is_dm)

        reply = answer_for(user_id, event.get("text", ""), f"slack:{channel}:{thread_ts}", on_result=on_result)
        blocks = slack_action_service.answer_blocks(reply, results[0]) if results else None
        post_message(channel, reply, thread_ts=thread_ts, blocks=blocks)
    except Exception:
        logger.exception("Slackのイベント処理に失敗")
