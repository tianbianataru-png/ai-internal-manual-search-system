import hashlib
import hmac
import json
import time

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import auth_service, qa_service, slack_service
from tests.helpers import make_client

SECRET = "test-signing-secret"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "slack_bot_token", "xoxb-test")
    monkeypatch.setattr(s, "slack_signing_secret", SECRET)
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(qa_service, "embed_query", lambda q: [1.0, 0.0])
    monkeypatch.setattr(qa_service, "_generate_answer", lambda q, hits, client=None, history=None: "入社6か月後からです。[1]")
    monkeypatch.setattr(slack_service, "_seen", slack_service.OrderedDict())
    database.init_db()
    with database.get_connection() as c:  # 検索結果のマニュアルが実在しないと、一般ユーザーの権限判定で除外される
        c.execute("INSERT INTO manuals(id, user_id, filename, stored_path, file_type, status) VALUES (1,1,'rule.pdf','x','pdf','ready')")
    vector_store.add_chunks(1, 1, ["有給休暇は入社6か月後から。"], [[1.0, 0.0]], [{"filename": "rule.pdf", "page": 3}])
    posted, emails = [], {"U1": "taro@example.com"}
    monkeypatch.setattr(slack_service, "post_message",
                        lambda ch, text, thread_ts=None, blocks=None: posted.append((ch, text, thread_ts)))
    monkeypatch.setattr(slack_service, "fetch_email", lambda uid: emails.get(uid))
    admin = make_client()
    yield admin, posted, emails
    monkeypatch.setattr(vector_store, "_client", None)


def _sign(body: bytes, ts=None, secret=SECRET):
    ts = str(int(time.time()) if ts is None else ts)
    sig = "v0=" + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig, "Content-Type": "application/json"}


def _post(client, payload, headers=None):
    body = json.dumps(payload).encode()
    return client.post("/api/slack/events", content=body, headers=headers or _sign(body))


def _link(admin, email="taro@example.com", username="taro"):
    auth_service.create_user(username, "password-123", "user")
    uid = next(u["id"] for u in admin.get("/api/users").json() if u["username"] == username)
    assert admin.put(f"/api/users/{uid}/email", json={"email": email}).status_code == 204
    return uid


def _mention(text="<@UBOT> 有給はいつから?", ts="1.1", user="U1", channel="C1", **extra):
    return {"type": "event_callback", "event": {"type": "app_mention", "user": user, "text": text,
                                                "channel": channel, "ts": ts, **extra}}


# ---- 署名・入口 ----
def test_signature_verification():
    body = b'{"a":1}'
    h = _sign(body)
    assert slack_service.verify_signature(body, h["X-Slack-Request-Timestamp"], h["X-Slack-Signature"], SECRET)
    assert not slack_service.verify_signature(b'{"a":2}', h["X-Slack-Request-Timestamp"], h["X-Slack-Signature"], SECRET)
    assert not slack_service.verify_signature(body, h["X-Slack-Request-Timestamp"], "v0=bad", SECRET)
    old = _sign(body, ts=int(time.time()) - 1000)
    assert not slack_service.verify_signature(body, old["X-Slack-Request-Timestamp"], old["X-Slack-Signature"], SECRET)
    assert not slack_service.verify_signature(body, None, None, SECRET)


def test_disabled_without_settings(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "slack_bot_token", "")
    assert _post(env[0], {"type": "url_verification", "challenge": "x"}).status_code == 404


def test_rejects_bad_signature(env):
    admin = env[0]
    r = _post(admin, {"type": "url_verification", "challenge": "x"}, headers=_sign(b"other"))
    assert r.status_code == 401


def test_url_verification_returns_challenge(env):
    assert _post(env[0], {"type": "url_verification", "challenge": "abc"}).json() == {"challenge": "abc"}


# ---- 回答 ----
def test_mention_answers_in_thread_with_sources(env):
    admin, posted, _ = env
    _link(admin)
    assert _post(admin, _mention()).status_code == 200  # TestClient は応答後の処理まで終えてから返る
    (ch, text, thread), = posted
    assert ch == "C1" and thread == "1.1"
    assert "入社6か月後からです。" in text and "rule.pdf(p.3)" in text and "*出典*" in text


def test_direct_message_is_answered(env):
    admin, posted, _ = env
    _link(admin)
    ev = {"type": "event_callback", "event": {"type": "message", "channel_type": "im", "user": "U1",
                                              "text": "有給は?", "channel": "D1", "ts": "2.2"}}
    _post(admin, ev)
    assert len(posted) == 1 and posted[0][0] == "D1"


def test_unlinked_user_is_refused_and_no_ai_call(env, monkeypatch):
    admin, posted, _ = env
    monkeypatch.setattr(qa_service, "_generate_answer", lambda *a, **k: pytest.fail("AIを呼んではいけない"))
    _post(admin, _mention())
    assert posted[0][1] == slack_service.MSG_UNLINKED


def test_disabled_user_is_refused(env):
    admin, posted, _ = env
    uid = _link(admin)
    assert admin.put(f"/api/users/{uid}/disabled", json={"disabled": True}).status_code == 204
    _post(admin, _mention())
    assert posted[0][1] == slack_service.MSG_UNLINKED


def test_email_match_is_case_insensitive(env):
    admin, posted, emails = env
    _link(admin, email="Taro@Example.com")
    _post(admin, _mention())
    assert "入社6か月後からです。" in posted[0][1]


def test_missing_email_from_slack(env):
    admin, posted, emails = env
    emails["U1"] = None
    _post(admin, _mention())
    assert posted[0][1] == slack_service.MSG_NO_EMAIL


def test_empty_question(env):
    admin, posted, _ = env
    _link(admin)
    _post(admin, _mention(text="<@UBOT>  "))
    assert posted[0][1] == slack_service.MSG_EMPTY


def test_answer_is_saved_to_that_users_history(env):
    admin, _, _ = env
    uid = _link(admin)
    _post(admin, _mention())
    with database.get_connection() as c:
        row = c.execute("SELECT user_id, question FROM chat_history").fetchone()
    assert row["user_id"] == uid and row["question"] == "有給はいつから?"  # メンションは質問に含めない


def test_department_restriction_applies_to_slack_user(env, monkeypatch):
    admin, posted, _ = env
    _link(admin)  # 部署なしのユーザー
    dept = admin.post("/api/departments", json={"name": "経理部"}).json()["id"]
    from app.services import department_service
    department_service.set_manual_departments(1, [dept])
    monkeypatch.setattr(qa_service, "_generate_answer", lambda *a, **k: pytest.fail("見られない資料でAIを呼んではいけない"))
    department_service.set_manual_departments(1, [dept])
    _post(admin, _mention())
    assert qa_service.NOT_FOUND in posted[0][1]


def test_where_the_question_was_asked_is_remembered(env):
    admin, _, _ = env
    _link(admin)
    _post(admin, _mention())
    with database.get_connection() as c:
        row = c.execute("SELECT kind, private, data FROM notify_origins").fetchone()
    assert (row["kind"], row["private"]) == ("slack", 0) and json.loads(row["data"]) == {"channel": "C1", "thread_ts": "1.1"}


# ---- 重複・ループ防止 ----
def test_duplicate_and_retry_are_ignored(env):
    admin, posted, _ = env
    _link(admin)
    _post(admin, _mention())
    _post(admin, _mention())  # 同じ発言(app_mention と message の二重配信など)
    body = json.dumps(_mention(ts="9.9")).encode()
    _post(admin, _mention(ts="9.9"), headers={**_sign(body), "X-Slack-Retry-Num": "1"})  # Slackの再送
    assert len(posted) == 1


def test_bot_messages_are_ignored(env):
    admin, posted, _ = env
    _link(admin)
    _post(admin, _mention(ts="3.1", bot_id="B1"))
    _post(admin, _mention(ts="3.2", subtype="message_changed"))
    assert posted == []


def test_other_events_are_ignored(env):
    admin, posted, _ = env
    _post(admin, {"type": "event_callback", "event": {"type": "message", "channel_type": "channel", "user": "U1",
                                                      "text": "雑談", "channel": "C1", "ts": "4.1"}})
    assert posted == []


# ---- メールアドレスの設定 ----
def test_set_email_validation_and_uniqueness(env):
    admin, _, _ = env
    uid = _link(admin)
    assert admin.put(f"/api/users/{uid}/email", json={"email": "bad"}).status_code == 400
    other = auth_service.create_user("hanako", "password-123")["id"]
    assert admin.put(f"/api/users/{other}/email", json={"email": "TARO@example.com"}).status_code == 409
    assert admin.put(f"/api/users/{uid}/email", json={"email": ""}).status_code == 204  # 解除
    assert next(u for u in admin.get("/api/users").json() if u["id"] == uid)["email"] == ""
    assert admin.put("/api/users/999/email", json={"email": "a@b.co"}).status_code == 404


def test_format_reply_escapes_and_truncates():
    text = slack_service.format_reply({"answer": "<!channel> A&B " + "あ" * 4000, "sources": [], "related": []})
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text and len(text) <= slack_service.MAX_REPLY_CHARS


def test_extract_question():
    assert slack_service.extract_question("<@U123ABC> こんにちは  ") == "こんにちは"


# ---- 会話の続き(同じスレッド) ----
def _capture_history(monkeypatch):
    seen = []
    monkeypatch.setattr(qa_service, "_generate_answer",
                        lambda q, hits, client=None, history=None: seen.append(history) or "入社6か月後からです。[1]")
    return seen


def test_follow_up_in_same_thread_uses_previous_turn(env, monkeypatch):
    admin, posted, _ = env
    _link(admin)
    seen = _capture_history(monkeypatch)
    _post(admin, _mention(ts="1.1"))
    _post(admin, _mention("<@UBOT> それはいつまで?", ts="1.2", thread_ts="1.1"))
    assert seen[0] == []
    assert [h["question"] for h in seen[1]] == ["有給はいつから?"]
    assert posted[1][2] == "1.1"  # 同じスレッドに返信する


def test_other_thread_or_other_user_is_not_a_follow_up(env, monkeypatch):
    admin, _, emails = env
    _link(admin)
    _link(admin, "hanako@example.com", "hanako")
    emails["U2"] = "hanako@example.com"
    seen = _capture_history(monkeypatch)
    _post(admin, _mention(ts="1.1"))
    _post(admin, _mention("別の質問", ts="2.1"))  # 別スレッド
    _post(admin, _mention("横から質問", ts="1.3", thread_ts="1.1", user="U2"))  # 同じスレッドの別の人
    assert seen == [[], [], []]


def test_old_thread_is_treated_as_new_question(env, monkeypatch):
    admin, _, _ = env
    _link(admin)
    seen = _capture_history(monkeypatch)
    _post(admin, _mention(ts="1.1"))
    with database.get_connection() as c:
        c.execute("UPDATE chat_thread_turns SET created_at = datetime('now','localtime','-2 hours')")
    _post(admin, _mention("それは?", ts="1.2", thread_ts="1.1"))
    assert seen == [[], []]
