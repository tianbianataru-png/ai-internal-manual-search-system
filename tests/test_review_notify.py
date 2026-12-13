import json
from datetime import date, datetime, timedelta

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import manual_service, review_notify_service
from tests.helpers import make_client

SLACK = "https://hooks.slack.test/services/AAA"
TEAMS = "https://teams.test/webhook/BBB"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(s, "review_notify_slack_webhook_url", "")
    monkeypatch.setattr(s, "review_notify_teams_webhook_url", "")
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    database.init_db()
    sent = []
    monkeypatch.setattr(review_notify_service, "_post", lambda url, payload: sent.append((url, payload)))
    yield sent
    monkeypatch.setattr(vector_store, "_client", None)


def _d(days):
    return (date.today() + timedelta(days=days)).isoformat()


def _manual(client, name, due):
    mid = client.post("/api/manuals", files={"file": (name, "本文です。".encode())}).json()["id"]
    client.put(f"/api/manuals/{mid}/review-due", json={"review_due": due})
    return mid


def test_not_configured(env):
    admin = make_client("admin", "admin")
    assert admin.get("/api/manuals/review-notify").json()["enabled"] is False
    assert admin.post("/api/manuals/review-notify/send").status_code == 400


def test_sends_to_both_and_escapes(env, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "review_notify_slack_webhook_url", SLACK)
    monkeypatch.setattr(s, "review_notify_teams_webhook_url", TEAMS)
    admin = make_client("admin", "admin")
    _manual(admin, "<!channel>古い.txt", _d(-3))
    _manual(admin, "近い.txt", _d(5))
    _manual(admin, "先.txt", _d(200))
    r = admin.post("/api/manuals/review-notify/send").json()
    assert r["sent"] == ["Slack", "Teams"] and r["failed"] == {} and r["skipped"] == ""
    urls = [u for u, _ in env]
    assert urls == [SLACK, TEAMS]
    slack_text = env[0][1]["text"]
    assert "&lt;!channel&gt;古い.txt" in slack_text and "<!channel>" not in slack_text
    assert "近い.txt" in slack_text and "先.txt" not in slack_text and "3日超過" in slack_text
    card = env[1][1]["attachments"][0]["content"]
    assert card["type"] == "AdaptiveCard" and any("近い.txt" in b["text"] for b in card["body"])
    assert admin.get("/api/manuals/review-notify").json()["last_sent"]
    assert "review_notify" in [x["action"] for x in admin.get("/api/audit").json()]


def test_nothing_to_notify(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "review_notify_slack_webhook_url", SLACK)
    admin = make_client("admin", "admin")
    _manual(admin, "先.txt", _d(200))
    r = admin.post("/api/manuals/review-notify/send").json()
    assert r["sent"] == [] and r["skipped"] and env == []


def test_interval_and_force(env, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "review_notify_slack_webhook_url", SLACK)
    monkeypatch.setattr(s, "review_notify_interval_days", 7)
    admin = make_client("admin", "admin")
    _manual(admin, "古い.txt", _d(-1))
    now = datetime.now()
    assert review_notify_service.notify(now=now)["sent"] == ["Slack"]
    assert review_notify_service.notify(now=now + timedelta(days=6))["skipped"]  # まだ間隔がたっていない
    assert len(env) == 1
    assert review_notify_service.notify(now=now + timedelta(days=7))["sent"] == ["Slack"]
    assert review_notify_service.notify(now=now + timedelta(days=7), force=True)["sent"] == ["Slack"]  # 手動は間隔に関係なく送る
    assert len(env) == 3


def test_failure_does_not_block_other_channel_and_hides_url(env, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "review_notify_slack_webhook_url", SLACK)
    monkeypatch.setattr(s, "review_notify_teams_webhook_url", TEAMS)

    def post(url, payload):
        if url == SLACK:
            raise OSError("接続できません")
        env.append((url, payload))
    monkeypatch.setattr(review_notify_service, "_post", post)
    admin = make_client("admin", "admin")
    _manual(admin, "古い.txt", _d(-1))
    r = admin.post("/api/manuals/review-notify/send").json()
    assert r["sent"] == ["Teams"] and list(r["failed"]) == ["Slack"]
    assert SLACK not in json.dumps(r) and "AAA" not in json.dumps(r)


def test_failure_everywhere_is_retried_and_http_rejected(env, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "review_notify_slack_webhook_url", "http://insecure.test/x")
    admin = make_client("admin", "admin")
    _manual(admin, "古い.txt", _d(-1))
    r = review_notify_service.notify()
    assert r["sent"] == [] and "Slack" in r["failed"] and env == []
    assert review_notify_service.status()["last_sent"] is None  # 送れていないので、次回また試す


def test_many_manuals_are_truncated(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "review_notify_slack_webhook_url", SLACK)
    admin = make_client("admin", "admin")
    for i in range(review_notify_service.MAX_LISTED + 3):
        _manual(admin, f"m{i:02}.txt", _d(-1))
    admin.post("/api/manuals/review-notify/send")
    assert "ほか 3件" in env[0][1]["text"]


def test_admin_only(env):
    make_client("admin", "admin")
    user = make_client("taro", "user")
    assert user.get("/api/manuals/review-notify").status_code == 403
    assert user.post("/api/manuals/review-notify/send").status_code == 403
