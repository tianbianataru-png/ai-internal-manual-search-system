import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import get_settings
from app.db import database, vector_store
from app.services import auth_service, qa_service, teams_service
from tests.helpers import make_client

APP_ID = "11111111-2222-3333-4444-555555555555"
SERVICE_URL = "https://smba.trafficmanager.net/jp/"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "teams_app_id", APP_ID)
    monkeypatch.setattr(s, "teams_app_password", "secret")
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(qa_service, "embed_query", lambda q: [1.0, 0.0])
    monkeypatch.setattr(qa_service, "_generate_answer", lambda q, hits, client=None, history=None: "入社6か月後からです。[1]")
    monkeypatch.setattr(teams_service, "_seen", teams_service.OrderedDict())
    monkeypatch.setattr(teams_service, "_signing_key", lambda token: _KEY.public_key())  # 本物の公開鍵一覧を取りに行かない
    database.init_db()
    with database.get_connection() as c:
        c.execute("INSERT INTO manuals(id, user_id, filename, stored_path, file_type, status) VALUES (1,1,'rule.pdf','x','pdf','ready')")
    vector_store.add_chunks(1, 1, ["有給休暇は入社6か月後から。"], [[1.0, 0.0]], [{"filename": "rule.pdf", "page": 3}])
    posted, emails = [], {"U1": "taro@example.com"}
    monkeypatch.setattr(teams_service, "post_reply", lambda activity, text: posted.append((activity["id"], text)))
    monkeypatch.setattr(teams_service, "fetch_email", lambda service_url, conv, uid: emails.get(uid))
    admin = make_client()
    yield admin, posted, emails
    monkeypatch.setattr(vector_store, "_client", None)


def _token(key=_KEY, aud=APP_ID, iss=teams_service.TOKEN_ISSUER, serviceurl=SERVICE_URL, exp_in=3600):
    claims = {"aud": aud, "iss": iss, "serviceurl": serviceurl, "exp": int(time.time()) + exp_in}
    return jwt.encode(claims, key, algorithm="RS256")


def _auth(**kw):
    return {"Authorization": "Bearer " + _token(**kw)}


def _activity(text="<at>マニュアルBot</at> 有給はいつから?", id_="a1", user="U1", **extra):
    return {"type": "message", "id": id_, "text": text, "serviceUrl": SERVICE_URL,
            "conversation": {"id": "19:abc@thread.tacv2;messageid=1"}, "from": {"id": user},
            "recipient": {"id": "28:bot"}, **extra}


def _post(client, activity, headers=None):
    return client.post("/api/teams/messages", content=json.dumps(activity).encode(),
                       headers={"Content-Type": "application/json", **(_auth() if headers is None else headers)})


def _link(admin, email="taro@example.com", username="taro"):
    auth_service.create_user(username, "password-123", "user")
    uid = next(u["id"] for u in admin.get("/api/users").json() if u["username"] == username)
    assert admin.put(f"/api/users/{uid}/email", json={"email": email}).status_code == 204
    return uid


# ---- 署名(トークン)・入口 ----
def test_disabled_without_settings(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "teams_app_password", "")
    assert _post(env[0], _activity()).status_code == 404


def test_valid_token_is_accepted(env):
    assert _post(env[0], _activity()).status_code == 200


@pytest.mark.parametrize("headers", [
    {},                                                       # トークンなし
    {"Authorization": "Bearer abc"},                          # 壊れたトークン
    _auth(key=_OTHER_KEY),                                    # 別の鍵で署名(偽造)
    _auth(aud="other-app-id"),                                # 宛先が別のボット
    _auth(iss="https://evil.example.com"),                    # 発行者が違う
    _auth(exp_in=-1000),                                      # 期限切れ
    _auth(serviceurl="https://evil.example.com/"),            # 返信の送り先が、トークンと食い違う
])
def test_rejects_bad_requests(env, headers):
    admin, posted, _ = env
    assert _post(admin, _activity(), headers=headers).status_code == 401
    assert posted == []


def test_rejects_non_https_service_url(env):
    admin, posted, _ = env
    act = _activity()
    act["serviceUrl"] = "http://smba.trafficmanager.net/jp/"
    assert _post(admin, act, headers=_auth(serviceurl=act["serviceUrl"])).status_code == 401


def test_rejects_invalid_body(env):
    r = env[0].post("/api/teams/messages", content=b"not json", headers=_auth())
    assert r.status_code == 400


# ---- 回答 ----
def test_message_is_answered_with_sources(env):
    admin, posted, _ = env
    _link(admin)
    assert _post(admin, _activity()).status_code == 200  # TestClient は応答後の処理まで終えてから返る
    (aid, text), = posted
    assert aid == "a1"
    assert "入社6か月後からです。" in text and "rule.pdf(p.3)" in text and "**出典**" in text


def test_unlinked_user_is_refused_and_no_ai_call(env, monkeypatch):
    admin, posted, _ = env
    monkeypatch.setattr(qa_service, "_generate_answer", lambda *a, **k: pytest.fail("AIを呼んではいけない"))
    _post(admin, _activity())
    assert posted[0][1] == teams_service.MSG_UNLINKED


def test_disabled_user_is_refused(env):
    admin, posted, _ = env
    uid = _link(admin)
    assert admin.put(f"/api/users/{uid}/disabled", json={"disabled": True}).status_code == 204
    _post(admin, _activity())
    assert posted[0][1] == teams_service.MSG_UNLINKED


def test_missing_email_from_teams(env):
    admin, posted, emails = env
    emails["U1"] = None
    _post(admin, _activity())
    assert posted[0][1] == teams_service.MSG_NO_EMAIL


def test_empty_question(env):
    admin, posted, _ = env
    _link(admin)
    _post(admin, _activity(text="<at>マニュアルBot</at>&nbsp;"))
    assert posted[0][1] == teams_service.MSG_EMPTY


def test_answer_is_saved_to_that_users_history(env):
    admin, _, _ = env
    uid = _link(admin)
    _post(admin, _activity())
    with database.get_connection() as c:
        row = c.execute("SELECT user_id, question FROM chat_history").fetchone()
    assert row["user_id"] == uid and row["question"] == "有給はいつから?"  # メンションは質問に含めない


def test_department_restriction_applies_to_teams_user(env, monkeypatch):
    admin, posted, _ = env
    _link(admin)  # 部署なしのユーザー
    dept = admin.post("/api/departments", json={"name": "経理部"}).json()["id"]
    from app.services import department_service
    department_service.set_manual_departments(1, [dept])
    monkeypatch.setattr(qa_service, "_generate_answer", lambda *a, **k: pytest.fail("見られない資料でAIを呼んではいけない"))
    _post(admin, _activity())
    assert qa_service.NOT_FOUND in posted[0][1]


# ---- 重複・不要なイベントの無視 ----
def test_duplicate_is_ignored(env):
    admin, posted, _ = env
    _link(admin)
    _post(admin, _activity())
    _post(admin, _activity())  # Bot Frameworkの再送
    assert len(posted) == 1


def test_non_message_activities_are_ignored(env):
    admin, posted, _ = env
    _link(admin)
    _post(admin, _activity(id_="a2", type="conversationUpdate"))
    _post(admin, {k: v for k, v in _activity(id_="a3").items() if k != "from"})
    assert posted == []


# ---- 整形 ----
def test_format_reply_escapes_and_truncates():
    text = teams_service.format_reply({"answer": "<at>全員</at> A&B " + "あ" * 4000, "sources": [], "related": []})
    assert "<at>" not in text and "&lt;at&gt;" in text and len(text) <= teams_service.MAX_REPLY_CHARS


def test_extract_question():
    assert teams_service.extract_question("<at>マニュアルBot</at> こんにちは&nbsp; ") == "こんにちは"
    assert teams_service.extract_question("有給は&lt;何日&gt;?") == "有給は<何日>?"


# ---- 会話の続き(同じ会話) ----
def test_follow_up_in_same_conversation_uses_previous_turn(env, monkeypatch):
    admin, _, _ = env
    _link(admin)
    seen = []
    monkeypatch.setattr(qa_service, "_generate_answer",
                        lambda q, hits, client=None, history=None: seen.append(history) or "入社6か月後からです。[1]")
    _post(admin, _activity(id_="a1"))
    _post(admin, _activity("<at>マニュアルBot</at> それはいつまで?", id_="a2"))
    other = _activity("別の会話", id_="a3")
    other["conversation"] = {"id": "19:other@thread.tacv2"}
    _post(admin, other)
    assert seen[0] == [] and [h["question"] for h in seen[1]] == ["有給はいつから?"] and seen[2] == []


def test_where_the_question_was_asked_is_remembered(env):
    admin = env[0]
    _link(admin)
    _post(admin, _activity())
    with database.get_connection() as c:
        assert c.execute("SELECT kind FROM notify_origins").fetchone()["kind"] == "teams"
