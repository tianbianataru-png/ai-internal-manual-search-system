"""シングルサインオン(OpenID Connect の認可コードフロー + PKCE)。

流れ: begin() で IdP のログイン画面へ送る → IdP から戻ったら finish() が code を ID トークンに交換して検証し、
resolve_user() が自社のユーザーと結びつける。ID トークンは署名・発行元・宛先・有効期限・nonce をすべて検証する。
"""
import base64
import hashlib
import logging
import secrets
import sqlite3
import time
from urllib.parse import urlencode, urlparse

import httpx
import jwt

from app.config import get_settings
from app.db.database import get_connection
from app.services import auth_service

logger = logging.getLogger(__name__)

STATE_SECONDS = 600  # ログイン開始から戻るまでの有効時間
CACHE_SECONDS = 3600
TIMEOUT = 10
ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"]  # none や HS256 は受け付けない
SSO_PASSWORD_MARK = "sso$"  # SSOユーザーのpassword_hash。パスワードでは絶対に一致しない

_cache: dict = {}


class SsoError(Exception):
    """code は画面に渡す短い種別、detail は操作ログ用(利用者には見せない)。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def enabled() -> bool:
    s = get_settings()
    return bool(s.sso_issuer and s.sso_client_id and s.sso_redirect_uri)


# ---- IdP との通信(テストでは差し替える) ----
def _get_json(url: str) -> dict:
    r = httpx.get(url, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def _post_form(url: str, data: dict) -> dict:
    r = httpx.post(url, data=data, timeout=TIMEOUT, headers={"Accept": "application/json"})
    if r.status_code >= 400:
        raise SsoError("failed", f"トークン交換に失敗(HTTP {r.status_code})")
    return r.json()


def _check_https(url: str, what: str) -> None:
    u = urlparse(url)
    if u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")):
        return
    raise SsoError("failed", f"{what}がHTTPSではありません")


def _cached(key: str, loader):
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    value = loader()
    _cache[key] = (time.time() + CACHE_SECONDS, value)
    return value


def _discovery() -> dict:
    issuer = get_settings().sso_issuer.rstrip("/")

    def load():
        _check_https(issuer, "SSO_ISSUER")
        doc = _get_json(issuer + "/.well-known/openid-configuration")
        if str(doc.get("issuer", "")).rstrip("/") != issuer:
            raise SsoError("failed", "IdPのissuerが設定と一致しません")
        for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            _check_https(doc.get(k, ""), k)
        return doc

    try:
        return _cached("discovery", load)
    except SsoError:
        raise
    except Exception as e:  # 通信エラー・形式エラー
        raise SsoError("failed", f"IdPの設定を取得できません: {type(e).__name__}")


def _signing_key(kid: str | None):
    """JWKSから署名の鍵を探す。見つからなければ一度だけ取り直す(IdPの鍵の入れ替え対応)。"""
    uri = _discovery()["jwks_uri"]
    for fresh in (False, True):
        if fresh:
            _cache.pop("jwks", None)
        try:
            jwks = _cached("jwks", lambda: _get_json(uri))
        except Exception as e:
            raise SsoError("failed", f"署名の鍵を取得できません: {type(e).__name__}")
        for jwk in jwks.get("keys", []):
            if jwk.get("kid") == kid and jwk.get("use", "sig") == "sig":
                return jwt.PyJWK(jwk).key
    raise SsoError("failed", "署名の鍵が見つかりません")


# ---- ログインの開始 ----
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def begin() -> tuple[str, str]:
    """IdPのログイン画面のURLと、ブラウザのCookieに入れる state を返す。"""
    if not enabled():
        raise SsoError("failed", "SSOが無効です")
    s = get_settings()
    doc = _discovery()
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    now = int(time.time())
    with get_connection() as conn:
        conn.execute("DELETE FROM sso_states WHERE expires_at < ?", (now,))
        conn.execute("INSERT INTO sso_states(state, nonce, verifier, expires_at) VALUES (?,?,?,?)",
                     (state, nonce, verifier, now + STATE_SECONDS))
    query = urlencode({
        "response_type": "code", "client_id": s.sso_client_id, "redirect_uri": s.sso_redirect_uri,
        "scope": s.sso_scopes, "state": state, "nonce": nonce,
        "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
    })
    return f"{doc['authorization_endpoint']}{'&' if '?' in doc['authorization_endpoint'] else '?'}{query}", state


# ---- IdPから戻ったあと ----
def _consume_state(state: str, cookie_state: str | None) -> sqlite3.Row:
    """使い捨ての state を取り出す。ブラウザのCookieと一致しなければ拒否する(他人が始めたログインの横取り防止)。"""
    if not state or not cookie_state or not secrets.compare_digest(state, cookie_state):
        raise SsoError("failed", "stateがCookieと一致しません")
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM sso_states WHERE state=?", (state,)).fetchone()
        conn.execute("DELETE FROM sso_states WHERE state=?", (state,))
    if row is None or row["expires_at"] < time.time():
        raise SsoError("failed", "stateが無効または期限切れです")
    return row


def _verify_id_token(id_token: str, nonce: str) -> dict:
    s = get_settings()
    try:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") not in ALGORITHMS:
            raise SsoError("failed", f"署名方式が許可されていません: {header.get('alg')}")
        claims = jwt.decode(
            id_token, _signing_key(header.get("kid")), algorithms=ALGORITHMS, audience=s.sso_client_id,
            issuer=_discovery()["issuer"], options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            leeway=60,
        )
    except SsoError:
        raise
    except jwt.PyJWTError as e:
        raise SsoError("failed", f"IDトークンの検証に失敗: {type(e).__name__}")
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise SsoError("failed", "nonceが一致しません")
    return claims


def finish(code: str, state: str, cookie_state: str | None) -> dict:
    """認可コードを検証済みのIDトークンのクレームに変える。"""
    if not enabled():
        raise SsoError("failed", "SSOが無効です")
    st = _consume_state(state, cookie_state)
    if not code:
        raise SsoError("failed", "codeがありません")
    s = get_settings()
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": s.sso_redirect_uri,
            "client_id": s.sso_client_id, "code_verifier": st["verifier"]}
    if s.sso_client_secret:
        data["client_secret"] = s.sso_client_secret
    try:
        tokens = _post_form(_discovery()["token_endpoint"], data)
    except SsoError:
        raise
    except Exception as e:
        raise SsoError("failed", f"トークン交換で通信エラー: {type(e).__name__}")
    if not tokens.get("id_token"):
        raise SsoError("failed", "IDトークンが返されませんでした")
    return _verify_id_token(tokens["id_token"], st["nonce"])


# ---- 自社のユーザーとの結びつけ ----
def _allowed_domains() -> list[str]:
    return [d.strip().lower().lstrip("@") for d in get_settings().sso_allowed_domains.split(",") if d.strip()]


def _unique_username(conn: sqlite3.Connection, email: str) -> str:
    base = email[:50]
    if not conn.execute("SELECT 1 FROM users WHERE username=?", (base,)).fetchone():
        return base
    for i in range(2, 100):
        name = f"{email[:45]}~{i}"
        if not conn.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
            return name
    raise SsoError("failed", "ユーザー名を決められません")


def resolve_user(claims: dict) -> dict:
    """検証済みのクレームから、ログインさせるユーザーを決める(必要なら登録・結びつけ)。"""
    s = get_settings()
    subject = f"{claims['iss']}|{claims['sub']}"
    email = str(claims.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise SsoError("noemail", "IDトークンにメールアドレスがありません")
    verified = claims.get("email_verified")
    if isinstance(verified, str):
        verified = verified.lower() == "true"
    if verified is False or (verified is None and not s.sso_trust_unverified_email):
        raise SsoError("unverified", f"メールアドレスが確認済みではありません: {email}")
    domains = _allowed_domains()
    if domains and email.rsplit("@", 1)[1] not in domains:
        raise SsoError("domain", f"許可されていないドメイン: {email}")

    with get_connection() as conn:
        row = conn.execute("SELECT * FROM users WHERE sso_subject=?", (subject,)).fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if row is not None:
                if row["sso_subject"]:  # 同じメールだが、別のSSOアカウントに結びついている
                    raise SsoError("failed", f"別のSSOアカウントと結びついています: {email}")
                conn.execute("UPDATE users SET sso_subject=? WHERE id=?", (subject, row["id"]))
                row = conn.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
            elif s.sso_auto_create:
                username = _unique_username(conn, email)
                uid = conn.execute(
                    "INSERT INTO users(username, password_hash, role, email, sso_subject) VALUES (?,?,?,?,?)",
                    (username, SSO_PASSWORD_MARK, "user", email, subject),
                ).lastrowid
                row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            else:
                raise SsoError("unregistered", f"未登録のユーザー: {email}")
        if row["disabled"]:
            raise SsoError("disabled", f"停止中のユーザー: {row['username']}")
        token = auth_service._new_session(conn, row["id"])
    return {"token": token, "user": auth_service._public(row)}
