import gc
import zipfile
from datetime import datetime, timedelta

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import backup_auto_service as svc
from app.services import review_notify_service
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "data" / "app.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "data" / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "data" / "uploads")
    monkeypatch.setattr(s, "backup_dir", str(tmp_path / "backups"))
    monkeypatch.setattr(s, "backup_auto_enabled", True)
    monkeypatch.setattr(s, "review_notify_slack_webhook_url", "")
    monkeypatch.setattr(s, "review_notify_teams_webhook_url", "")
    monkeypatch.setattr(vector_store, "_client", None)
    database.init_db()
    yield tmp_path
    monkeypatch.setattr(vector_store, "_client", None)
    gc.collect()


def _seed(with_file=True):
    s = get_settings()
    s.upload_dir.mkdir(parents=True, exist_ok=True)
    f = s.upload_dir / "abc.txt"
    if with_file:
        f.write_text("有給は6か月後", encoding="utf-8")
    with database.get_connection() as c:
        c.execute("INSERT INTO manuals(id, user_id, filename, stored_path, file_type, status, chunk_count)"
                  " VALUES (1, 1, 'rule.txt', ?, 'txt', 'ready', 1)", (str(f),))
    vector_store.add_chunks(1, 1, ["有給は6か月後"], [[1.0, 0.0]], [{"filename": "rule.txt"}])


def _touch(d, dt):
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"backup-{dt.strftime('%Y%m%d-%H%M%S')}.zip"
    p.write_bytes(b"x")
    return p.name


def test_run_creates_verified_backup_and_state(env):
    make_client("admin", "admin")
    _seed()
    r = svc.run_backup("manual")
    assert r["ok"] and r["verify"]["ok"] and r["verify"]["manuals"] == 1 and r["verify"]["chunks"] == 1
    assert (env / "backups" / r["name"]).is_file()
    assert not list((env / "backups").glob("*.partial")) and not list((env / "backups").glob("*_work"))
    st = svc.status()
    assert st["last_success"] and not st["last_error"] and [b["name"] for b in st["backups"]] == [r["name"]]
    with database.get_connection() as c:
        row = c.execute("SELECT username, detail FROM audit_log WHERE action='backup_auto'").fetchone()
    assert row["username"] == "管理者(手動)" and "検査OK" in row["detail"]


def test_missing_original_file_is_only_a_warning(env):
    make_client("admin", "admin")
    _seed(with_file=False)
    r = svc.run_backup("auto")
    assert r["ok"] and r["verify"]["warnings"] and "元ファイル" in r["verify"]["warnings"][0]


def test_failed_verification_is_not_saved_and_notifies(env, monkeypatch):
    make_client("admin", "admin")
    _seed()
    monkeypatch.setattr(get_settings(), "review_notify_slack_webhook_url", "https://hooks.slack.com/services/x")
    sent = []
    monkeypatch.setattr(review_notify_service, "_post", lambda url, payload: sent.append(payload))
    monkeypatch.setattr(svc, "verify_backup", lambda p: {"ok": False, "problems": ["壊れている"], "warnings": [], "users": 0, "manuals": 0, "files": 0, "chunks": 0})
    r = svc.run_backup("auto")
    assert not r["ok"] and "壊れている" in r["error"]
    assert svc.list_backups() == [] and not list((env / "backups").glob("*.partial"))
    assert len(sent) == 1 and "失敗" in str(sent[0])
    st = svc.status()
    assert "壊れている" in st["last_error"] and st["last_success"] is None


def test_verify_detects_corrupt_and_missing_parts(env, tmp_path):
    make_client("admin", "admin")
    _seed()
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    assert not svc.verify_backup(bad)["ok"]
    good = svc.run_backup("auto")
    src = env / "backups" / good["name"]
    broken = tmp_path / "broken.zip"
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(broken, "w") as zo:
        for n in zi.namelist():
            if n != "chunks.json":
                zo.writestr(n, zi.read(n))
    r = svc.verify_backup(broken)
    assert not r["ok"] and "必要なファイル" in r["problems"][0]
    # DBが壊れている
    broken2 = tmp_path / "broken2.zip"
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(broken2, "w") as zo:
        for n in zi.namelist():
            zo.writestr(n, b"garbage" * 100 if n == "app.db" else zi.read(n))
    assert not svc.verify_backup(broken2)["ok"]


def test_prune_keeps_recent_and_first_of_month(env, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "backup_keep_daily", 3)
    monkeypatch.setattr(s, "backup_keep_monthly", 2)
    d = env / "backups"
    now = datetime(2026, 12, 20, 3, 0)
    names = {}
    for dt in [datetime(2026, 10, 1, 3), datetime(2026, 10, 15, 3), datetime(2026, 11, 1, 3), datetime(2026, 11, 20, 3),
               datetime(2026, 12, 1, 3), datetime(2026, 12, 18, 3), datetime(2026, 12, 19, 3), datetime(2026, 12, 20, 3)]:
        names[dt] = _touch(d, dt)
    removed = set(svc.prune(now))
    kept = {p.name for p in d.iterdir()}
    # 直近3個(12/18,19,20) + 直近2か月(12月・11月)の月初め(12/1, 11/1)
    assert kept == {names[datetime(2026, 12, 18, 3)], names[datetime(2026, 12, 19, 3)], names[datetime(2026, 12, 20, 3)],
                    names[datetime(2026, 12, 1, 3)], names[datetime(2026, 11, 1, 3)]}
    assert removed == {names[datetime(2026, 10, 1, 3)], names[datetime(2026, 10, 15, 3)], names[datetime(2026, 11, 20, 3)]}


def test_prune_removes_old_partial_only_and_ignores_other_files(env):
    d = env / "backups"
    d.mkdir()
    other = d / "memo.txt"
    other.write_text("x")
    old = d / "backup-20260101-030000.zip.partial"
    old.write_bytes(b"x")
    import os
    t = (datetime.now() - timedelta(days=3)).timestamp()
    os.utime(old, (t, t))
    fresh = d / "backup-20261220-030000.zip.partial"
    fresh.write_bytes(b"x")
    svc.prune(datetime.now())
    assert other.exists() and fresh.exists() and not old.exists()


def test_is_due_schedule(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "backup_hour", 3)
    assert svc.is_due(datetime(2026, 12, 20, 10, 0))  # まだ一度も作っていない
    svc._update_state(last_success="2026-12-20T03:05:00")
    assert not svc.is_due(datetime(2026, 12, 20, 10, 0))  # 今日の分は済み
    assert not svc.is_due(datetime(2026, 12, 21, 2, 0))  # 次の予定(21日3時)の前
    assert svc.is_due(datetime(2026, 12, 21, 3, 1))
    # 失敗した直後は連続して試さない。1時間たてば再試行
    svc._update_state(last_error="x", last_attempt="2026-12-21T03:01:00")
    assert not svc.is_due(datetime(2026, 12, 21, 3, 30))
    assert svc.is_due(datetime(2026, 12, 21, 4, 5))


def test_disabled_has_no_next_run(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "backup_auto_enabled", False)
    assert svc.status()["enabled"] is False and svc.status()["next_run"] is None


def test_api(env):
    admin = make_client("admin", "admin")
    taro = make_client("taro", "user")
    _seed()
    for url in ("/api/backup/auto",):
        assert taro.get(url).status_code == 403
    assert taro.post("/api/backup/auto/run").status_code == 403
    r = admin.post("/api/backup/auto/run").json()
    assert r["ok"]
    name = r["name"]
    st = admin.get("/api/backup/auto").json()
    assert st["enabled"] and st["backups"][0]["name"] == name
    v = admin.post(f"/api/backup/auto/verify/{name}").json()
    assert v["ok"]
    d = admin.get(f"/api/backup/auto/files/{name}")
    assert d.status_code == 200 and d.headers["content-type"] == "application/zip"
    # 名前の細工は受け付けない
    assert admin.post("/api/backup/auto/verify/..%2Fapp.db").status_code in (404, 405)
    assert admin.get("/api/backup/auto/files/passwd").status_code == 404
    assert admin.post("/api/backup/auto/verify/backup-20200101-000000.zip").status_code == 404
    actions = [x["action"] for x in admin.get("/api/audit").json()]
    assert "backup_auto" in actions and "backup_verify" in actions
