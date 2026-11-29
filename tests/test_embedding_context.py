import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.main import app  # noqa: F401
from app.services import manual_service
from app.services.search_service import keyword_search
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(vector_store, "_client", None)
    database.init_db()
    yield
    monkeypatch.setattr(vector_store, "_client", None)


def test_embedding_input_has_filename_without_extension():
    assert manual_service.embedding_input("就業規則.pdf", "有給は6か月後。") == "【就業規則】\n有給は6か月後。"


def test_filename_is_embedded_but_not_stored(env, monkeypatch):
    seen = []
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: seen.extend(texts) or [[1.0, 0.0] for _ in texts])
    admin = make_client("admin", "admin")
    r = admin.post("/api/manuals", files={"file": ("就業規則.txt", "有給休暇は6か月後からです。".encode())})
    assert r.status_code == 201
    assert seen == ["【就業規則】\n有給休暇は6か月後からです。"]  # ベクトル化にはファイル名が付く
    assert vector_store.get_collection().get()["documents"] == ["有給休暇は6か月後からです。"]  # 保存・表示は本文だけ


def test_keyword_search_matches_filename():
    docs = [
        {"text": "有給休暇は入社6か月後から。", "metadata": {"filename": "就業規則.pdf"}},
        {"text": "有給休暇は入社6か月後から。", "metadata": {"filename": "派遣社員ガイド.pdf"}},
    ]
    hits = keyword_search("派遣社員ガイドの有給休暇", docs)
    assert hits[0]["metadata"]["filename"] == "派遣社員ガイド.pdf"


def test_reindex_all_rebuilds_with_filename_and_survives_failure(env, monkeypatch):
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    admin = make_client("admin", "admin")
    ok = admin.post("/api/manuals", files={"file": ("a.txt", "AAAの手順です。".encode())}).json()
    bad = admin.post("/api/manuals", files={"file": ("b.txt", "BBBの手順です。".encode())}).json()
    with database.get_connection() as c:  # b の元ファイルを消して失敗させる
        path = c.execute("SELECT stored_path FROM manuals WHERE id=?", (bad["id"],)).fetchone()[0]
    import pathlib
    pathlib.Path(path).unlink()

    seen = []
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: seen.extend(texts) or [[0.0, 1.0] for _ in texts])
    results = {r["id"]: r for r in manual_service.reindex_all()}
    assert results[ok["id"]]["ok"] and not results[bad["id"]]["ok"]
    assert "【a】\nAAAの手順です。" in seen
    docs = vector_store.get_collection().get()["documents"]
    assert sorted(docs) == ["AAAの手順です。", "BBBの手順です。"]  # 失敗した b は元のまま残る
