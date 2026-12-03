import pytest

from app.config import get_settings


@pytest.fixture(autouse=True)
def _no_rerank_by_default(monkeypatch):
    """テストで本物のOpenAIを呼ばないよう、リランキングは既定で切る(リランキングのテストだけ有効にする)。"""
    monkeypatch.setattr(get_settings(), "rerank_enabled", False)
