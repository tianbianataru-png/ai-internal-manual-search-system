import pytest

from app.config import get_settings


@pytest.fixture(autouse=True)
def _no_rerank_by_default(monkeypatch):
    """テストで本物のOpenAIを呼ばないよう、リランキングと質問の言い換えは既定で切る(それぞれのテストだけ有効にする)。"""
    monkeypatch.setattr(get_settings(), "rerank_enabled", False)
    monkeypatch.setattr(get_settings(), "query_expansion_enabled", False)
