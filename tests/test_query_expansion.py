import json
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.db import vector_store
from app.services import query_expansion, search_service


class FakeClient:
    def __init__(self, content=None, error=None):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self._content, self._error = content, error

    def _create(self, **kw):
        self.calls.append(kw)
        if self._error:
            raise self._error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))], usage=None)


@pytest.fixture()
def on(monkeypatch):
    monkeypatch.setattr(get_settings(), "query_expansion_enabled", True)


def test_expand_returns_variants_without_original_or_duplicates(on):
    c = FakeClient(json.dumps({"queries": ["年次有給休暇の取得時期", " 有給はいつから? ", "年次有給休暇の取得時期", "", 5, "三つ目"]}))
    assert query_expansion.expand("有給はいつから?", client=c) == ["年次有給休暇の取得時期", "三つ目"]  # 最大2件
    assert len(c.calls) == 1


def test_failure_and_bad_response_give_no_variants(on):
    assert query_expansion.expand("Q", client=FakeClient(error=RuntimeError("x"))) == []
    for bad in ("not json", '{"queries": "a"}', "[1]", '{"x": 1}'):
        assert query_expansion.expand("Q", client=FakeClient(bad)) == []


def test_disabled_or_no_key_skips_ai(monkeypatch):
    c = FakeClient('{"queries": ["a"]}')
    assert query_expansion.expand("Q", client=c) == []  # 無効
    monkeypatch.setattr(get_settings(), "query_expansion_enabled", True)
    monkeypatch.setattr(get_settings(), "openai_api_key", "")
    assert query_expansion.expand("Q") == []
    assert c.calls == []


def test_multi_search_finds_chunk_only_the_variant_reaches(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(vector_store, "_client", None)
    vector_store.add_chunks(1, 1, ["年次有給休暇は入社6か月後から付与されます。"], [[0.0, 1.0]], [{"filename": "rule.txt"}])
    try:
        # 元の質問のベクトルは遠く、言葉も重ならない。言い換え(正式名称)のベクトルと言葉なら届く
        queries = [("有給はいつから", [1.0, 0.0]), ("年次有給休暇の付与時期", [0.0, 1.0])]
        assert search_service.hybrid_search([1.0, 0.0], "有給はいつから", 5, 0.6) == []
        hits = search_service.multi_hybrid_search(queries, top_k=5, max_distance=0.6)
        assert [h["text"][:6] for h in hits] == ["年次有給休暇"]
        assert len(search_service.multi_hybrid_search(queries[:1], top_k=5, max_distance=0.6)) == 0
    finally:
        monkeypatch.setattr(vector_store, "_client", None)
