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


def _escalated(monkeypatch):
    monkeypatch.setattr(get_settings(), "escalate_slack_webhook_url", SLACK)
    taro = make_client("taro", "user")
    hid = _hist(taro)
    taro.post("/api/escalations", json={"history_id": hid, "note": "お願いします"})
    admin = make_client("admin", "admin")
    return taro, admin, hid, admin.get("/api/escalations").json()[0]["id"]


def test_answer_reaches_asker(env, monkeypatch):
    taro, admin, hid, eid = _escalated(monkeypatch)
    item = taro.get("/api/history").json()[0]
    assert item["escalation_status"] == "open" and item["escalation_unread"] is False

    assert taro.put(f"/api/escalations/{eid}/answer", json={"answer": "x"}).status_code == 403
    assert admin.put(f"/api/escalations/{eid}/answer", json={"answer": "  "}).status_code == 400
    assert admin.put(f"/api/escalations/{eid}/answer", json={"answer": "a" * 2001}).status_code == 422
    assert admin.put("/api/escalations/999/answer", json={"answer": "x"}).status_code == 404
    r = admin.put(f"/api/escalations/{eid}/answer", json={"answer": "経理に申請書を出してください。"})
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["answered_by"] == "admin"

    assert taro.get("/api/escalations/unread").json() == {"count": 1}
    assert admin.get("/api/escalations/unread").json() == {"count": 0}
    item = taro.get("/api/history").json()[0]
    assert item["escalation_status"] == "answered" and item["escalation_unread"] is True

    detail = taro.get(f"/api/history/{hid}").json()
    assert detail["escalations"][0]["answer"] == "経理に申請書を出してください。"
    assert "answered_by" not in detail["escalations"][0]
    assert taro.get("/api/escalations/unread").json() == {"count": 0}
    assert admin.get("/api/escalations").json()[0]["seen_at"]

    # 書き直すと、もう一度未読になる
    admin.put(f"/api/escalations/{eid}/answer", json={"answer": "訂正します。"})
    assert taro.get("/api/escalations/unread").json() == {"count": 1}
    assert "escalate_answer" in [a["action"] for a in admin.get("/api/audit").json()]


def test_answer_after_history_deleted(env, monkeypatch):
    taro, admin, hid, eid = _escalated(monkeypatch)
    assert admin.get("/api/escalations").json()[0]["deliverable"] is True
    taro.delete(f"/api/history/{hid}")
    assert admin.get("/api/escalations").json()[0]["deliverable"] is False
    assert admin.put(f"/api/escalations/{eid}/answer", json={"answer": "x"}).status_code == 409


def test_old_table_gets_answer_columns(env):
    with database.get_connection() as c:
        for name in ("answer", "answered_at", "answered_by", "seen_at"):
            c.execute(f"ALTER TABLE escalations DROP COLUMN {name}")
    database.init_db()
    with database.get_connection() as c:
        assert {"answer", "answered_at", "answered_by", "seen_at"} <= {r["name"] for r in c.execute("PRAGMA table_info(escalations)")}
