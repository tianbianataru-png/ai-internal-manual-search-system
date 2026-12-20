import json
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import database, vector_store
from app.main import app
from app.services import auth_service, sso_service
from tests.helpers import make_client

ISSUER = "https://idp.example.com"
CLIENT_ID = "client-1"
REDIRECT = "http://testserver/api/auth/sso/callback"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key, kid="k1"):
    d = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    d.update(kid=kid, use="sig", alg="RS256")
    return d


@pytest.fixture()
def idp(tmp_path, monkeypatch):
    """SSOを有効にし、IdPとの通信を偽物に差し替える。claims を書き換えて、IdPが返す内容を変えられる。"""
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(vector_store, "_client", None)
    for k, v in dict(sso_issuer=ISSUER, sso_client_id=CLIENT_ID, sso_client_secret="shh", sso_redirect_uri=REDIRECT,
                     sso_allowed_domains="", sso_auto_create=False, sso_password_login=True,
                     sso_trust_unverified_email=False).items():
        monkeypatch.setattr(s, k, v)
    database.init_db()
    sso_service._cache.clear()
    auth_service._failures.clear()

    state = {"claims": {}, "key": _KEY, "kid": "k1", "posted": None, "nonce": None, "token_error": False}

    def get_json(url):
        if url.endswith("/.well-known/openid-configuration"):
            return {"issuer": ISSUER, "authorization_endpoint": ISSUER + "/auth",
                    "token_endpoint": ISSUER + "/token", "jwks_uri": ISSUER + "/jwks"}
        if url.endswith("/jwks"):
            return {"keys": [_jwk(_KEY)]}
        raise AssertionError(url)

    def post_form(url, data):
        state["posted"] = data
        if state["token_error"]:
            raise sso_service.SsoError("failed", "x")
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "u-1", "iat": now, "exp": now + 300,
                  "nonce": state["nonce"], "email": "taro@example.com", "email_verified": True}
        claims.update(state["claims"])
        claims = {k: v for k, v in claims.items() if v is not None}
        return {"id_token": jwt.encode(claims, state["key"], algorithm="RS256", headers={"kid": state["kid"]})}

    monkeypatch.setattr(sso_service, "_get_json", get_json)
    monkeypatch.setattr(sso_service, "_post_form", post_form)
    yield state
    monkeypatch.setattr(vector_store, "_client", None)


def _login_flow(client, state):
    """ログイン開始 → IdPから戻る、までを行い、コールバックの応答を返す。"""
    r = client.get("/api/auth/sso/login", follow_redirects=False)
    assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query)
    state["nonce"] = q["nonce"][0]
    state["query"] = q
    return client.get("/api/auth/sso/callback", params={"code": "abc", "state": q["state"][0]}, follow_redirects=False)


def test_config_reports_sso(idp):
    c = TestClient(app)
    assert c.get("/api/auth/config").json() == {"sso_enabled": True, "sso_label": get_settings().sso_button_label,
                                                "password_login": True}


def test_disabled_sso_is_404(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_issuer", "")
    c = TestClient(app)
    assert c.get("/api/auth/config").json()["sso_enabled"] is False
    assert c.get("/api/auth/sso/login", follow_redirects=False).status_code == 404
    assert c.get("/api/auth/sso/callback", follow_redirects=False).status_code == 404


def test_begin_sends_pkce_and_state(idp):
    c = TestClient(app)
    r = c.get("/api/auth/sso/login", follow_redirects=False)
    u = urlparse(r.headers["location"])
    q = parse_qs(u.query)
    assert u.geturl().startswith(ISSUER + "/auth?")
    assert q["client_id"] == [CLIENT_ID] and q["redirect_uri"] == [REDIRECT]
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"] and q["nonce"] and q["state"]
    assert "httponly" in r.headers["set-cookie"].lower()


def test_login_existing_user_by_email_links_account(idp):
    admin = make_client("boss")  # 管理者
    created = auth_service.create_user("taro", "password-123", "user")
    auth_service.set_email(created["id"], "Taro@Example.com")
    c = TestClient(app)
    r = _login_flow(c, idp)
    assert r.status_code == 303 and r.headers["location"] == "/"
    me = c.get("/api/auth/me").json()
    assert me["username"] == "taro" and me["sso"] is True
    assert idp["posted"]["code_verifier"] and idp["posted"]["client_secret"] == "shh"
    # 2回目は sub で見つかる(メールが変わっても同じ人)
    idp["claims"] = {"email": "taro.new@example.com"}
    c2 = TestClient(app)
    assert _login_flow(c2, idp).headers["location"] == "/"
    assert c2.get("/api/auth/me").json()["username"] == "taro"
    del admin


def test_unregistered_user_refused_when_no_auto_create(idp):
    c = TestClient(app)
    r = _login_flow(c, idp)
    assert r.headers["location"] == "/?sso_error=unregistered"
    assert c.get("/api/auth/me").status_code == 401


def test_auto_create_makes_ordinary_user_who_cannot_use_password(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_auto_create", True)
    c = TestClient(app)
    assert _login_flow(c, idp).headers["location"] == "/"
    me = c.get("/api/auth/me").json()
    assert me["role"] == "user" and me["email"] == "taro@example.com" and me["sso"] is True
    # パスワードでは入れない(どんな文字列でも)
    for pw in ("sso$", "", "password-123"):
        r = TestClient(app).post("/api/auth/login", json={"username": "taro@example.com", "password": pw})
        assert r.status_code == 401
    # SSOユーザーのパスワードは設定できない
    admin = make_client("boss")
    uid = me["id"]
    assert admin.put(f"/api/users/{uid}/password", json={"password": "new-password-1"}).status_code == 400


def test_domain_restriction(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_auto_create", True)
    monkeypatch.setattr(get_settings(), "sso_allowed_domains", "corp.example.com, @other.com")
    c = TestClient(app)
    assert _login_flow(c, idp).headers["location"] == "/?sso_error=domain"
    idp["claims"] = {"email": "x@corp.example.com"}
    assert _login_flow(c, idp).headers["location"] == "/"
    idp["claims"] = {"sub": "u-3", "email": "x@evilcorp.example.com"}  # 末尾一致だけでは通さない
    assert _login_flow(TestClient(app), idp).headers["location"] == "/?sso_error=domain"


def test_unverified_email_refused(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_auto_create", True)
    idp["claims"] = {"email_verified": False}
    assert _login_flow(TestClient(app), idp).headers["location"] == "/?sso_error=unverified"
    idp["claims"] = {"email_verified": None}  # クレームなし
    assert _login_flow(TestClient(app), idp).headers["location"] == "/?sso_error=unverified"
    monkeypatch.setattr(get_settings(), "sso_trust_unverified_email", True)
    assert _login_flow(TestClient(app), idp).headers["location"] == "/"


def test_disabled_user_refused(idp):
    make_client("boss")
    u = auth_service.create_user("taro", "password-123")
    auth_service.set_email(u["id"], "taro@example.com")
    auth_service.set_disabled(u["id"], True, acting_user_id=0)
    c = TestClient(app)
    assert _login_flow(c, idp).headers["location"] == "/?sso_error=disabled"
    assert c.get("/api/auth/me").status_code == 401


def test_email_already_bound_to_other_sso_account_refused(idp):
    u = auth_service.create_user("taro", "password-123")
    auth_service.set_email(u["id"], "taro@example.com")
    assert _login_flow(TestClient(app), idp).headers["location"] == "/"
    idp["claims"] = {"sub": "u-other"}  # 同じメールで別のSSOアカウント
    assert _login_flow(TestClient(app), idp).headers["location"] == "/?sso_error=failed"


@pytest.mark.parametrize("claims,why", [
    ({"aud": "someone-else"}, "宛先違い"),
    ({"iss": "https://evil.example.com"}, "発行元違い"),
    ({"exp": 1}, "期限切れ"),
    ({"nonce": "wrong"}, "nonce違い"),
    ({"sub": None}, "subなし"),
])
def test_bad_id_token_claims_refused(idp, monkeypatch, claims, why):
    monkeypatch.setattr(get_settings(), "sso_auto_create", True)
    idp["claims"] = claims
    c = TestClient(app)
    assert _login_flow(c, idp).headers["location"] == "/?sso_error=failed", why
    assert c.get("/api/auth/me").status_code == 401


def test_token_signed_with_wrong_key_refused(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_auto_create", True)
    idp["key"] = _OTHER_KEY
    c = TestClient(app)
    assert _login_flow(c, idp).headers["location"] == "/?sso_error=failed"
    assert c.get("/api/auth/me").status_code == 401


def test_unsigned_token_refused(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_auto_create", True)
    now = int(time.time())
    c = TestClient(app)
    r = c.get("/api/auth/sso/login", follow_redirects=False)
    q = parse_qs(urlparse(r.headers["location"]).query)
    forged = jwt.encode({"iss": ISSUER, "aud": CLIENT_ID, "sub": "u", "iat": now, "exp": now + 99,
                         "nonce": q["nonce"][0], "email": "a@example.com", "email_verified": True},
                        key=None, algorithm="none")
    monkeypatch.setattr(sso_service, "_post_form", lambda url, data: {"id_token": forged})
    r = c.get("/api/auth/sso/callback", params={"code": "abc", "state": q["state"][0]}, follow_redirects=False)
    assert r.headers["location"] == "/?sso_error=failed"


def test_state_must_match_cookie_and_is_single_use(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_auto_create", True)
    victim = TestClient(app)
    r = victim.get("/api/auth/sso/login", follow_redirects=False)
    q = parse_qs(urlparse(r.headers["location"]).query)
    idp["nonce"] = q["nonce"][0]
    # 別のブラウザ(Cookieなし)が state だけ持ってきても通さない
    attacker = TestClient(app)
    r = attacker.get("/api/auth/sso/callback", params={"code": "abc", "state": q["state"][0]}, follow_redirects=False)
    assert r.headers["location"] == "/?sso_error=failed"
    # 他人の試行ではstateは消費されない(妨害されない)。本人のブラウザなら成功する
    r = victim.get("/api/auth/sso/callback", params={"code": "abc", "state": q["state"][0]}, follow_redirects=False)
    assert r.headers["location"] == "/"
    # 一度使ったstateは、同じブラウザでも再利用できない
    victim.cookies.set("sso_state", q["state"][0], path="/api/auth/sso")
    r = victim.get("/api/auth/sso/callback", params={"code": "abc", "state": q["state"][0]}, follow_redirects=False)
    assert r.headers["location"] == "/?sso_error=failed"


def test_state_expires(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_auto_create", True)
    c = TestClient(app)
    r = c.get("/api/auth/sso/login", follow_redirects=False)
    q = parse_qs(urlparse(r.headers["location"]).query)
    idp["nonce"] = q["nonce"][0]
    with database.get_connection() as conn:
        conn.execute("UPDATE sso_states SET expires_at=1")
    r = c.get("/api/auth/sso/callback", params={"code": "abc", "state": q["state"][0]}, follow_redirects=False)
    assert r.headers["location"] == "/?sso_error=failed"


def test_idp_error_and_token_exchange_failure(idp):
    c = TestClient(app)
    r = c.get("/api/auth/sso/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert r.headers["location"] == "/?sso_error=denied"
    idp["token_error"] = True
    assert _login_flow(c, idp).headers["location"] == "/?sso_error=failed"


def test_password_login_can_be_limited_to_admins(idp, monkeypatch):
    monkeypatch.setattr(get_settings(), "sso_password_login", False)
    auth_service.create_user("boss", "password-123", "admin")
    auth_service.create_user("taro", "password-123", "user")
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": "taro", "password": "password-123"}).status_code == 403
    assert c.post("/api/auth/login", json={"username": "boss", "password": "password-123"}).status_code == 200
    assert c.get("/api/auth/config").json()["password_login"] is False


def test_audit_log_records_sso_login_and_failure(idp):
    admin = make_client("boss")
    u = auth_service.create_user("taro", "password-123")
    auth_service.set_email(u["id"], "taro@example.com")
    _login_flow(TestClient(app), idp)
    idp["claims"] = {"sub": "u-9", "email": "nobody@example.com"}
    _login_flow(TestClient(app), idp)
    rows = admin.get("/api/audit").json()
    rows = rows["items"] if isinstance(rows, dict) else rows
    actions = [(r["action"], r["username"]) for r in rows]
    assert ("sso_login", "taro") in actions
    assert any(a == "login_failed" and "未登録" in r["detail"] for a, r in
               ((r["action"], r) for r in rows))
