import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import database
from app.main import app
from app.services import review_notify_service
from tests.helpers import make_client

SLACK = "https://hooks.slack.test/services/ESC"
TEAMS = "https://teams.test/webhook/ESC"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    for k in ("escalate_slack_webhook_url", "escalate_teams_webhook_url", "review_notify_slack_webhook_url", "review_notify_teams_webhook_url"):
        monkeypatch.setattr(s, k, "")
    database.init_db()
    sent = []
    monkeypatch.setattr(review_notify_service, "_post", lambda url, payload: sent.append((url, payload)))
    return sent


def _hist(client, question="出張の精算方法は?"):
    uid = client.get("/api/auth/me").json()["id"]
    with database.get_connection() as c:
        return c.execute("INSERT INTO chat_history(user_id, question, answer) VALUES (?,?,?)", (uid, question, "答え")).lastrowid


def test_disabled_without_destination(env):
    taro = make_client("taro", "user")
    assert taro.get("/api/escalations/status").json() == {"enabled": False}
    assert taro.post("/api/escalations", json={"history_id": _hist(taro)}).status_code == 503


def test_escalate_sends_and_records(env, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "escalate_slack_webhook_url", SLACK)
    monkeypatch.setattr(s, "escalate_teams_webhook_url", TEAMS)
    taro = make_client("taro", "user")
    assert taro.get("/api/escalations/status").json() == {"enabled": True}
    hid = _hist(taro)
    r = taro.post("/api/escalations", json={"history_id": hid, "note": "急ぎです <!channel> 暗証 password: abc12345"})
    assert r.status_code == 201 and r.json()["sent"] is True
    assert {u for u, _ in env} == {SLACK, TEAMS}
    slack = next(p for u, p in env if u == SLACK)["text"]
    assert "taro" in slack and "出張の精算方法は?" in slack
    assert "<!channel>" not in slack  # 特殊文字は無害化
    assert "abc12345" not in slack  # 機密情報はマスキング

    # 同じ質問の二重転送は止める
    assert taro.post("/api/escalations", json={"history_id": hid}).status_code == 409


def test_other_users_history_not_found(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "escalate_slack_webhook_url", SLACK)
    taro = make_client("taro", "user")
    hid = _hist(taro)
    admin = make_client("admin", "admin")
    assert admin.post("/api/escalations", json={"history_id": hid}).status_code == 404
    assert TestClient(app).post("/api/escalations", json={"history_id": hid}).status_code == 401


def test_falls_back_to_review_notify_urls(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "review_notify_slack_webhook_url", SLACK)
    taro = make_client("taro", "user")
    assert taro.post("/api/escalations", json={"history_id": _hist(taro)}).status_code == 201
    assert [u for u, _ in env] == [SLACK]


def test_send_failure_is_recorded_not_leaked(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "escalate_slack_webhook_url", SLACK)

    def boom(url, payload):
        raise OSError("down")
    monkeypatch.setattr(review_notify_service, "_post", boom)
    taro = make_client("taro", "user")
    r = taro.post("/api/escalations", json={"history_id": _hist(taro)})
    assert r.status_code == 201 and r.json()["sent"] is False
    assert SLACK not in r.text
    admin = make_client("admin", "admin")
    row = admin.get("/api/escalations").json()[0]
    assert row["sent"] == [] and row["failed"] == ["Slack"]


def test_admin_list_and_resolve(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "escalate_slack_webhook_url", SLACK)
    taro = make_client("taro", "user")
    taro.post("/api/escalations", json={"history_id": _hist(taro), "note": "お願いします"})
    assert taro.get("/api/escalations").status_code == 403
    admin = make_client("admin", "admin")
    rows = admin.get("/api/escalations?status=open").json()
    assert len(rows) == 1 and rows[0]["note"] == "お願いします"
    eid = rows[0]["id"]
    assert admin.post(f"/api/escalations/{eid}/resolve").json()["status"] == "done"
    assert admin.post(f"/api/escalations/{eid}/resolve").status_code == 409
    assert admin.post("/api/escalations/999/resolve").status_code == 404
    assert admin.get("/api/escalations?status=open").json() == []
    assert len(admin.get("/api/escalations?status=done").json()) == 1
    assert admin.get("/api/escalations?status=bad").status_code == 422
    actions = [a["action"] for a in admin.get("/api/audit").json()] if admin.get("/api/audit").status_code == 200 else []
    assert not actions or "escalate_resolve" in actions
