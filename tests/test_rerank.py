import json
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.services import rerank_service


def _hits(n):
    return [{"text": f"文章{i}", "metadata": {"filename": "a.txt", "manual_id": 1, "chunk_index": i}} for i in range(n)]


class FakeClient:
    def __init__(self, content=None, error=None):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self._content, self._error = content, error

    def _create(self, **kw):
        self.calls.append(kw)
        if self._error:
            raise self._error
        msg = SimpleNamespace(content=self._content)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)


@pytest.fixture()
def on(monkeypatch):
    monkeypatch.setattr(get_settings(), "rerank_enabled", True)


def test_reorders_by_score_and_cuts_to_top_k(on):
    c = FakeClient(json.dumps({"scores": [1, 9, 5, 9]}))
    out = rerank_service.rerank("Q", _hits(4), 3, client=c)
    assert [h["text"] for h in out] == ["文章1", "文章3", "文章2"]  # 同点(9)は元の順序
    assert len(c.calls) == 1


def test_failure_keeps_original_order(on):
    out = rerank_service.rerank("Q", _hits(4), 2, client=FakeClient(error=RuntimeError("boom")))
    assert [h["text"] for h in out] == ["文章0", "文章1"]


@pytest.mark.parametrize("content", ["not json", '{"scores": [1, 2]}', '{"scores": ["a", 1, 2]}', '{"x": 1}', "[1,2,3]"])
def test_bad_response_keeps_original_order(on, content):
    out = rerank_service.rerank("Q", _hits(3), 2, client=FakeClient(content))
    assert [h["text"] for h in out] == ["文章0", "文章1"]


def test_disabled_or_single_hit_skips_ai(monkeypatch):
    c = FakeClient('{"scores": [1, 9]}')
    assert [h["text"] for h in rerank_service.rerank("Q", _hits(2), 5, client=c)] == ["文章0", "文章1"]  # 無効
    monkeypatch.setattr(get_settings(), "rerank_enabled", True)
    assert len(rerank_service.rerank("Q", _hits(1), 5, client=c)) == 1
    assert c.calls == []


def test_no_api_key_skips_ai(on, monkeypatch):
    monkeypatch.setattr(get_settings(), "openai_api_key", "")
    assert len(rerank_service.rerank("Q", _hits(3), 2)) == 2
