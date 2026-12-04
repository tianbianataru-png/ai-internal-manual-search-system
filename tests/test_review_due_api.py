from datetime import date, timedelta

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import manual_service
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    database.init_db()
    yield tmp_path
    monkeypatch.setattr(vector_store, "_client", None)


def _upload(client, name):
    r = client.post("/api/manuals", files={"file": (name, "本文です。".encode())})
    assert r.status_code == 201
    return r.json()


def _set(client, mid, due):
    return client.put(f"/api/manuals/{mid}/review-due", json={"review_due": due})


def _d(days):
    return (date.today() + timedelta(days=days)).isoformat()


def test_alerts_split_overdue_and_soon(env):
    admin = make_client("admin", "admin")
    a, b, c, d = (_upload(admin, f"{n}.txt") for n in "abcd")
    assert a["review_due"] is None
    assert _set(admin, a["id"], _d(-3)).status_code == 204
    assert _set(admin, b["id"], _d(10)).status_code == 204
    assert _set(admin, c["id"], _d(manual_service.REVIEW_ALERT_DAYS)).status_code == 204
    assert _set(admin, d["id"], _d(manual_service.REVIEW_ALERT_DAYS + 1)).status_code == 204  # まだ先

    r = admin.get("/api/manuals/review-alerts").json()
    assert [x["filename"] for x in r["overdue"]] == ["a.txt"] and r["overdue"][0]["days_left"] == -3
    assert [x["filename"] for x in r["soon"]] == ["b.txt", "c.txt"]
    shown = {m["filename"]: m["review_due"] for m in admin.get("/api/manuals").json()}
    assert shown["a.txt"] == _d(-3)


def test_clear_and_validate(env):
    admin = make_client("admin", "admin")
    m = _upload(admin, "a.txt")
    _set(admin, m["id"], _d(-1))
    assert _set(admin, m["id"], None).status_code == 204
    assert admin.get("/api/manuals/review-alerts").json()["overdue"] == []
    assert _set(admin, m["id"], "2026/13/40").status_code == 400
    assert _set(admin, 999, _d(1)).status_code == 404


def test_admin_only(env):
    admin = make_client("admin", "admin")
    m = _upload(admin, "a.txt")
    user = make_client("taro", "user")
    assert user.get("/api/manuals/review-alerts").status_code == 403
    assert _set(user, m["id"], _d(1)).status_code == 403
