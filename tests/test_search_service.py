import pytest

from app.config import get_settings
from app.db import vector_store
from app.services import search_service
from app.services.search_service import hybrid_search, keyword_search, tokenize


def test_tokenize_bigrams_and_normalization():
    assert tokenize("経費精算") == ["経費", "費精", "精算"]
    assert tokenize("ＡＢ-12") == ["ab", "12"]  # 全角→半角・小文字化・記号で区切る


def _doc(text, i=0):
    return {"text": text, "metadata": {"manual_id": 1, "chunk_index": i}}


def test_keyword_search_finds_exact_term_and_ranks_it_first():
    docs = [_doc("出張時の宿泊費は上限1万円です。", 0), _doc("型番XR-200の交換手順を説明します。", 1)]
    hits = keyword_search("XR-200の交換", docs)
    assert hits and hits[0]["metadata"]["chunk_index"] == 1


def test_keyword_search_ignores_weak_overlap():
    docs = [_doc("有給休暇は入社6か月後から取得できます。")]
    assert keyword_search("経費の精算はいつまで?", docs) == []


@pytest.fixture()
def store(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(vector_store, "_client", None)
    yield
    monkeypatch.setattr(vector_store, "_client", None)


def test_hybrid_rescues_keyword_match_with_far_vector(store):
    # ベクトル上は遠い(距離1.0)が、言葉が一致するチャンクも拾う
    vector_store.add_chunks(
        1, 1, ["型番XR-200の交換手順", "無関係な文章"], [[0.0, 1.0], [0.0, 1.0]],
        [{"filename": "a.txt"}, {"filename": "a.txt"}],
    )
    hits = hybrid_search([1.0, 0.0], "XR-200の交換手順は?", top_k=5, max_distance=0.6)
    assert [h["text"] for h in hits] == ["型番XR-200の交換手順"]


def test_hybrid_merges_without_duplicates(store):
    vector_store.add_chunks(
        1, 1, ["有給休暇は入社6か月後から。"], [[1.0, 0.0]], [{"filename": "a.txt"}]
    )
    hits = hybrid_search([1.0, 0.0], "有給休暇はいつから", top_k=5, max_distance=0.6)
    assert len(hits) == 1 and "distance" in hits[0]
