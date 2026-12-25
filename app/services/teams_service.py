"""Teams連携: Teamsのボットに質問すると、登録マニュアルだけを根拠にした回答を返す。

流れ: TeamsのBot Frameworkが /api/teams/messages にメッセージ(Activity)を送る → 付いている署名付きトークン(JWT)を検証
      → すぐ200を返す → 裏で「Teamsのメール → このシステムのユーザー」を照合し、そのユーザーの権限(部署の制限)で質問に答え、
      同じ会話(チャンネルならスレッド)に返信する。
メールが登録されていない人・停止中のユーザーには回答しない(部署ごとの閲覧制限を守るため)。Slack連携(slack_service)と同じ方針。
"""
import html
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

import jwt

from app.config import get_settings
from app.services import auth_service, qa_service, slack_service, thread_service
from app.services.embedding import EmbeddingError

logger = logging.getLogger(__name__)

OPENID_METADATA_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
TOKEN_ISSUER = "https://api.botframework.com"  # Bot Frameworkが付ける署名の発行者
TOKEN_SCOPE = "https://api.botframework.com/.default"
LEEWAY_SECONDS = 300  # 時計のずれの許容
MAX_REPLY_CHARS = 3000
HTTP_TIMEOUT = 10

MSG_UNLINKED = ("あなたのTeamsのメールアドレスが、このシステムのユーザーに登録されていないため回答できません。"
                "管理者に、メールアドレスの登録を依頼してください。")
MSG_NO_EMAIL = "Teamsからメールアドレスを取得できなかったため回答できません。管理者に連絡してください。"
MSG_EMPTY = "質問を入力してください。(例: 有給休暇の申請方法を教えてください)"
MSG_ERROR = "回答の生成中にエラーが発生しました。時間をおいて、もう一度お試しください。"


def enabled() -> bool:
    s = get_settings()
    return bool(s.teams_app_id and s.teams_app_password)


def is_safe_service_url(url: str | None) -> bool:
    """返信の送り先(serviceUrl)は https のみ。アクセストークンを、変なURLへ送らないための確認。"""
    if not url:
        return False
    p = urllib.parse.urlparse(url)
    return p.scheme == "https" and bool(p.hostname)


# ---- 受信したリクエストの検証 ----
_jwks_client: "jwt.PyJWKClient | None" = None
_jwks_lock = threading.Lock()


def _http_json(req: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:  # 本文(トークンなどが入りうる)は出さず、状態だけ残す
        raise RuntimeError(f"{req.full_url} への要求が失敗しました(HTTP {e.code})") from None


def _signing_key(token: str):
    """トークンの署名を確かめる公開鍵を、Bot Frameworkの公開している鍵一覧から取り出す。"""
    global _jwks_client
    with _jwks_lock:
        if _jwks_client is None:
            meta = _http_json(urllib.request.Request(OPENID_METADATA_URL))
            _jwks_client = jwt.PyJWKClient(meta["jwks_uri"], timeout=HTTP_TIMEOUT)
        client = _jwks_client
    return client.get_signing_key_from_jwt(token).key


def verify_request(auth_header: str | None, activity: dict) -> bool:
    """Bot Frameworkが付けた署名付きトークンを検証する。正規のBot Frameworkからのリクエストだけを通す。

    署名・発行者・宛先(このボットのアプリID)・有効期限を確認し、さらに、トークンに入っている serviceurl が
    メッセージの serviceUrl と同じことを確認する(返信の送り先のすり替えを防ぐ)。
    """
    app_id = get_settings().teams_app_id
    if not (app_id and auth_header and auth_header.startswith("Bearer ")):
        return False
    token = auth_header[len("Bearer "):].strip()
    try:
        claims = jwt.decode(
            token, _signing_key(token), algorithms=["RS256"], audience=app_id, issuer=TOKEN_ISSUER,
            leeway=LEEWAY_SECONDS, options={"require": ["exp", "iss", "aud"]})
    except Exception:
        logger.warning("Teamsのトークンの検証に失敗", exc_info=True)
        return False
    service_url = activity.get("serviceUrl")
    return bool(is_safe_service_url(service_url)
                and (claims.get("serviceurl") or "").rstrip("/") == service_url.rstrip("/"))


# ---- Bot Framework API(標準ライブラリだけで呼ぶ) ----
_token_cache: dict = {"token": None, "expires": 0.0}
_token_lock = threading.Lock()


def _access_token() -> str:
    """ボットとして返信するためのアクセストークンを取る(期限まで使い回す)。"""
    s = get_settings()
    with _token_lock:
        if _token_cache["token"] and time.time() < _token_cache["expires"] - 60:
            return _token_cache["token"]
        tenant = s.teams_tenant_id or "botframework.com"
        form = urllib.parse.urlencode({
            "grant_type": "client_credentials", "client_id": s.teams_app_id,
            "client_secret": s.teams_app_password, "scope": TOKEN_SCOPE}).encode()
        data = _http_json(urllib.request.Request(
            f"https://login.microsoftonline.com/{urllib.parse.quote(tenant, safe='')}/oauth2/v2.0/token",
            data=form, method="POST"))
        _token_cache["token"] = data["access_token"]
        _token_cache["expires"] = time.time() + int(data.get("expires_in", 3600))
        return _token_cache["token"]


def _api(method: str, service_url: str, path: str, payload: dict | None = None) -> dict:
    if not is_safe_service_url(service_url):
        raise RuntimeError("serviceUrl が安全ではありません")
    headers = {"Authorization": f"Bearer {_access_token()}"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(service_url.rstrip("/") + path, data=data, method=method, headers=headers)
    return _http_json(req)


def _seg(value: str) -> str:
    return urllib.parse.quote(value, safe="")  # 会話IDには ; や : が入るので、URLの1区間として安全にする


def fetch_email(service_url: str, conversation_id: str, user_id: str) -> str | None:
    """会話のメンバー情報から、質問した人のメールアドレスを調べる(Graphの権限は不要)。"""
    member = _api("GET", service_url, f"/v3/conversations/{_seg(conversation_id)}/members/{_seg(user_id)}")
    return member.get("email") or member.get("userPrincipalName") or None


def post_reply(activity: dict, text: str) -> None:
    """受け取ったメッセージへの返信を投稿する(チャンネルでは、そのメッセージのスレッドに付く)。"""
    _api("POST", activity["serviceUrl"],
         f"/v3/conversations/{_seg(activity['conversation']['id'])}/activities/{_seg(activity['id'])}",
         {"type": "message", "text": text, "textFormat": "markdown",
          "from": activity.get("recipient"), "conversation": activity.get("conversation"),
          "recipient": activity.get("from"), "replyToId": activity["id"]})


def send_message(ref: dict, text: str) -> None:
    """以前に受け取った会話(ref)へ、返信ではない新しいメッセージを投稿する。"""
    _api("POST", ref["serviceUrl"], f"/v3/conversations/{_seg(ref['conversation']['id'])}/activities",
         {"type": "message", "text": text, "textFormat": "markdown",
          "from": ref.get("recipient"), "conversation": ref.get("conversation"), "recipient": ref.get("from")})


# ---- 質問の取り出し・回答の整形 ----
_AT_TAG = re.compile(r"<at>.*?</at>", re.DOTALL)


def extract_question(text: str) -> str:
    """メッセージから、ボットへのメンション(<at>ボット名</at>)を取り除いた質問文を返す。"""
    return html.unescape(_AT_TAG.sub("", text or "")).strip()


def format_reply(result: dict) -> str:
    """回答の結果(qa_service.ask の戻り値)を、Teamsに投稿する文章にする。"""
    esc = slack_service._escape  # & < > を無害にする(Teamsはマークダウン内のHTMLを解釈するため)
    lines = [esc(result["answer"])]
    if result.get("from_faq"):
        lines.append("\n_(管理者が登録したFAQの回答です)_")
    sources = result.get("sources") or []
    if sources:
        lines += ["", "**出典**", *dict.fromkeys(slack_service._source_line(s) for s in sources)]
    stale = result.get("stale") or []
    if stale:
        lines += ["", "**注意**: 見直し期限を過ぎたマニュアルを根拠にしているため、内容が古い可能性があります", *(f"• {slack_service._escape(w['manual_name'])}(期限 {w['review_due']})" for w in stale)]
    related = result.get("related") or []
    if related:
        lines += ["", "**近い資料(回答の根拠ではありません)**", *dict.fromkeys(slack_service._source_line(s) for s in related)]
    text = "\n".join(lines).replace("\n", "\n\n")  # Teamsのマークダウンは、改行を空行にしないと詰まって表示される
    if len(text) > MAX_REPLY_CHARS:
        text = text[: MAX_REPLY_CHARS - 1] + "…"
    return text


def answer_for(activity: dict) -> str:
    """メッセージ1件に対する返信文を作る(本人確認 → 質問 → 整形)。例外は出さず、利用者向けの文を返す。"""
    question = extract_question(activity.get("text", ""))
    if not question:
        return MSG_EMPTY
    try:
        email = fetch_email(activity["serviceUrl"], activity["conversation"]["id"], activity["from"]["id"])
    except Exception:
        logger.exception("Teamsのメールアドレス取得に失敗")
        return MSG_NO_EMAIL
    if not email:
        return MSG_NO_EMAIL
    user = auth_service.find_active_by_email(email)
    if user is None:
        return MSG_UNLINKED
    try:
        result = thread_service.ask(question, user["id"], f"teams:{activity['conversation']['id']}")
        from app.services import asker_notify_service  # 循環import回避
        asker_notify_service.remember_teams(result["id"], user["id"], activity)
        return format_reply(result)
    except (qa_service.QuestionError, qa_service.ChatError, EmbeddingError) as e:
        return str(e)
    except Exception:
        logger.exception("Teamsの質問への回答に失敗")
        return MSG_ERROR


# ---- メッセージの処理 ----
_seen: "OrderedDict[str, None]" = OrderedDict()
_seen_lock = threading.Lock()
MAX_SEEN = 1000


def _first_time(key: str) -> bool:
    """同じメッセージを2回処理しない(Bot Frameworkは応答が遅いと再送することがある)。"""
    with _seen_lock:
        if key in _seen:
            return False
        _seen[key] = None
        while len(_seen) > MAX_SEEN:
            _seen.popitem(last=False)
        return True


def handle_activity(activity: dict) -> None:
    """メッセージ1件を処理して返信する(裏のスレッドから呼ぶ。例外は出さない)。"""
    try:
        if activity.get("type") != "message":  # 参加通知などは無視する
            return
        if not (activity.get("id") and activity.get("serviceUrl") and (activity.get("conversation") or {}).get("id")
                and (activity.get("from") or {}).get("id")):
            return
        if not _first_time(f"{activity['conversation']['id']}:{activity['id']}"):
            return
        post_reply(activity, answer_for(activity))
    except Exception:
        logger.exception("Teamsのメッセージ処理に失敗")
