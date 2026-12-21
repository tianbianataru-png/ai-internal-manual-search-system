from datetime import datetime

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import manual_service, review_notify_service, weekly_report_service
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
    monkeypatch.setattr(s, "weekly_report_enabled", False)
    monkeypatch.setattr(s, "weekly_report_weekday", 0)
    monkeypatch.setattr(s, "weekly_report_hour", 9)
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    database.init_db()
    sent = []
    monkeypatch.setattr(review_notify_service, "_post", lambda url, payload: sent.append((url, payload)))
    yield sent
    monkeypatch.setattr(vector_store, "_client", None)


def _both(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "review_notify_slack_webhook_url", SLACK)
    monkeypatch.setattr(s, "review_notify_teams_webhook_url", TEAMS)


def test_build_report_text(env):
    title, lines = weekly_report_service.build()
    assert "週次レポート" in title
    assert any(x.startswith("質問 0件") for x in lines)
    assert any("OpenAI料金" in x for x in lines)


def test_manual_send_to_both_channels(env, monkeypatch):
    _both(monkeypatch)
    admin = make_client("admin", "admin")
    r = admin.post("/api/dashboard/weekly-report/send")
    assert r.status_code == 200 and sorted(r.json()["sent"]) == ["Slack", "Teams"] and r.json()["failed"] == {}
    assert {u for u, _ in env} == {SLACK, TEAMS}
    assert "週次レポート" in next(p for u, p in env if u == SLACK)["text"]
    assert weekly_report_service.status()["last_sent"]


def test_send_without_channels_and_permission(env):
    admin = make_client("admin", "admin")
    assert admin.post("/api/dashboard/weekly-report/send").status_code == 400
    user = make_client("user1", "user")
    assert user.get("/api/dashboard/weekly-report").status_code == 403
    assert user.post("/api/dashboard/weekly-report/send").status_code == 403


def test_http_failure_is_reported_without_url(env, monkeypatch):
    _both(monkeypatch)

    def boom(url, payload):
        raise OSError("接続できません")
    monkeypatch.setattr(review_notify_service, "_post", boom)
    r = weekly_report_service.send()
    assert r["sent"] == [] and set(r["failed"]) == {"Slack", "Teams"}
    assert SLACK not in str(r)
    assert weekly_report_service.status()["last_sent"] is None  # 送れなかったら記録しない


def test_schedule_first_run_waits_for_next_slot(env, monkeypatch):
    _both(monkeypatch)
    monkeypatch.setattr(get_settings(), "weekly_report_enabled", True)
    mon_10 = datetime(2026, 12, 21, 10, 0)  # 月曜
    assert weekly_report_service.tick(mon_10) is None  # 有効にした直後は送らない
    assert env == []
    assert weekly_report_service.tick(datetime(2026, 12, 22, 10, 0)) is None  # 火曜: 今週分の枠は前に過ぎている
    assert weekly_report_service.tick(datetime(2026, 12, 28, 8, 59)) is None  # 次の月曜の9時前
    assert weekly_report_service.tick(datetime(2026, 12, 28, 9, 0))["sent"]  # 次の月曜9時
    assert len(env) == 2
    assert weekly_report_service.tick(datetime(2026, 12, 28, 12, 0)) is None  # 同じ週には2回送らない
    assert weekly_report_service.tick(datetime(2027, 1, 4, 9, 30))["sent"]  # 翌週


def test_tick_disabled(env, monkeypatch):
    _both(monkeypatch)
    assert weekly_report_service.tick(datetime(2026, 12, 28, 9, 0)) is None and env == []
