import os
import time

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import import_service, manual_service
from app.services.embedding import EmbeddingError
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    monkeypatch.setattr(s, "import_dir", str(inbox))
    monkeypatch.setattr(s, "import_settle_seconds", 0)
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    monkeypatch.setattr(import_service, "_last", None)
    database.init_db()
    yield inbox
    monkeypatch.setattr(vector_store, "_client", None)


def _put(inbox, rel, text="本文です。"):
    p = inbox / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _manuals(admin):
    return {m["filename"]: m for m in admin.get("/api/manuals").json()}


def test_new_files_registered_with_category_and_department(env):
    admin = make_client("admin", "admin")
    acc = admin.post("/api/departments", json={"name": "経理"}).json()["id"]
    _put(env, "top.txt")
    _put(env, "経理/a.txt")
    _put(env, "人事/b.txt")  # 同名の部署なし → 分類だけ
    _put(env, "経理/sub/c.txt")  # 直下のフォルダ名が分類
    _put(env, "readme.md")  # 対象外の拡張子は無視
    _put(env, "~$temp.txt")  # 一時ファイルは無視
    r = import_service.scan()
    assert r["added"] == 4 and r["failed"] == 0 and r["found"] == 4  # 対象外の拡張子・一時ファイルは数えない
    m = _manuals(admin)
    assert set(m) == {"top.txt", "a.txt", "b.txt", "c.txt"}
    assert m["top.txt"]["category"] == "" and m["top.txt"]["departments"] == []
    assert m["a.txt"]["category"] == "経理" and [d["id"] for d in m["a.txt"]["departments"]] == [acc]
    assert m["c.txt"]["category"] == "経理" and [d["id"] for d in m["c.txt"]["departments"]] == [acc]
    assert m["b.txt"]["category"] == "人事" and m["b.txt"]["departments"] == []
    # 部署の制限が効いている
    taro = make_client("taro", "user")
    assert set(_manuals(taro)) == {"top.txt", "b.txt"}


def test_unchanged_then_modified_updates_with_version(env):
    admin = make_client("admin", "admin")
    p = _put(env, "a.txt", "最初")
    assert import_service.scan()["added"] == 1
    r = import_service.scan()
    assert (r["added"], r["updated"], r["unchanged"]) == (0, 0, 1)
    p.write_text("変更後", encoding="utf-8")
    r = import_service.scan()
    assert r["updated"] == 1 and r["added"] == 0
    m = _manuals(admin)["a.txt"]
    assert m["version"] == 2 and len(admin.get(f"/api/manuals/{m['id']}/versions").json()) == 2
    assert len(admin.get("/api/manuals").json()) == 1


def test_category_not_overwritten_on_update(env):
    admin = make_client("admin", "admin")
    p = _put(env, "経理/a.txt", "最初")
    import_service.scan()
    mid = _manuals(admin)["a.txt"]["id"]
    admin.put(f"/api/manuals/{mid}/category", json={"category": "総務"})
    p.write_text("変更後", encoding="utf-8")
    import_service.scan()
    assert _manuals(admin)["a.txt"]["category"] == "総務"


def test_deleted_manual_not_reimported_until_file_changes(env):
    admin = make_client("admin", "admin")
    p = _put(env, "a.txt", "最初")
    import_service.scan()
    mid = _manuals(admin)["a.txt"]["id"]
    assert admin.delete(f"/api/manuals/{mid}").status_code == 204
    assert import_service.scan()["unchanged"] == 1 and _manuals(admin) == {}
    assert [s["state"] for s in import_service.list_sources()] == ["deleted"]
    p.write_text("新しい内容", encoding="utf-8")
    assert import_service.scan()["added"] == 1 and "a.txt" in _manuals(admin)


def test_failure_not_retried_automatically_but_retry_failed_works(env, monkeypatch):
    admin = make_client("admin", "admin")
    _put(env, "a.txt")

    def boom(texts):
        raise EmbeddingError("一時的な失敗")
    monkeypatch.setattr(manual_service, "embed_texts", boom)
    r = import_service.scan()
    assert r["failed"] == 1 and "一時的な失敗" in r["errors"][0]
    assert _manuals(admin)["a.txt"]["status"] == "error"
    assert import_service.scan()["unchanged"] == 1  # 自動では再試行しない
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    assert import_service.scan(retry_failed=True)["updated"] == 1
    assert _manuals(admin)["a.txt"]["status"] == "ready" and len(_manuals(admin)) == 1
    assert [s["state"] for s in import_service.list_sources()] == ["ok"]


def test_invalid_file_recorded_as_failed(env):
    admin = make_client("admin", "admin")
    (env / "empty.txt").write_bytes(b"")
    r = import_service.scan()
    assert r["failed"] == 1 and "空のファイル" in r["errors"][0]
    assert _manuals(admin) == {}
    assert import_service.scan()["unchanged"] == 1


def test_recently_modified_file_waits(env, monkeypatch):
    make_client("admin", "admin")
    monkeypatch.setattr(get_settings(), "import_settle_seconds", 3600)
    _put(env, "a.txt")
    r = import_service.scan()
    assert r["waiting"] == 1 and r["found"] == 1
    old = time.time() - 7200
    os.utime(env / "a.txt", (old, old))
    assert import_service.scan()["added"] == 1


def test_move_or_rename_keeps_manual(env):
    admin = make_client("admin", "admin")
    _put(env, "a.txt", "同じ内容")
    import_service.scan()
    (env / "sub").mkdir()
    (env / "a.txt").rename(env / "sub" / "b.txt")
    r = import_service.scan()
    assert r["updated"] == 1 and r["added"] == 0
    assert len(admin.get("/api/manuals").json()) == 1
    assert [s["rel_path"] for s in import_service.list_sources()] == ["sub/b.txt"]


def test_empty_folder_reports_zero_found(env):
    make_client("admin", "admin")
    (env / "経理").mkdir()
    _put(env, "memo.md")
    r = import_service.scan()
    assert r["found"] == 0 and r["added"] == 0


def test_missing_file_keeps_manual(env):
    admin = make_client("admin", "admin")
    _put(env, "a.txt")
    import_service.scan()
    (env / "a.txt").unlink()
    import_service.scan()
    assert "a.txt" in _manuals(admin)
    assert [s["state"] for s in import_service.list_sources()] == ["missing"]


def test_api(env, monkeypatch):
    admin = make_client("admin", "admin")
    user = make_client("taro", "user")
    assert user.get("/api/imports").status_code == 403 and user.post("/api/imports/scan").status_code == 403
    _put(env, "a.txt")
    st = admin.get("/api/imports").json()
    assert st["enabled"] and st["directory_exists"] and st["sources"] == [] and st["last_scan"] is None
    r = admin.post("/api/imports/scan", json={"retry_failed": False})
    assert r.status_code == 200 and r.json()["added"] == 1
    st = admin.get("/api/imports").json()
    assert st["last_scan"]["added"] == 1 and st["sources"][0]["state"] == "ok" and st["sources"][0]["manual_name"] == "a.txt"
    logs = admin.get("/api/audit?action=manual_import").json()
    assert logs and logs[0]["username"] == "自動取り込み"
    # 実行中なら 409
    assert import_service._scan_lock.acquire(blocking=False)
    try:
        assert admin.post("/api/imports/scan").status_code == 409
    finally:
        import_service._scan_lock.release()
    # 無効・フォルダなし
    monkeypatch.setattr(get_settings(), "import_dir", str(env / "nothing"))
    assert admin.post("/api/imports/scan").status_code == 400
    monkeypatch.setattr(get_settings(), "import_dir", "")
    assert admin.get("/api/imports").json()["enabled"] is False
    assert admin.post("/api/imports/scan").status_code == 400
