import json
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import embedding, masking_service, qa_service, rerank_service, query_expansion
from tests.helpers import make_client


def _mynumber(prefix11: str = "12345678901") -> str:
    """検査用数字を付けた、正しいマイナンバー(12桁)を作る。"""
    nums = [int(c) for c in prefix11]
    total = sum(nums[11 - n] * (n + 1 if n <= 6 else n - 5) for n in range(1, 12))
    r = total % 11
    return prefix11 + str(0 if r <= 1 else 11 - r)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(vector_store, "_client", None)
    database.init_db()
    yield s
    monkeypatch.setattr(vector_store, "_client", None)


def test_mynumber_only_when_check_digit_matches(env):
    good = _mynumber()
    out, found = masking_service.inspect(f"番号は{good}です")
    assert good not in out and "【マイナンバー】" in out and found == {"mynumber": 1}
    # 検査用数字が合わない12桁(注文番号など)は伏せない
    bad = good[:-1] + str((int(good[-1]) + 1) % 10)
    assert masking_service.inspect(f"注文番号 {bad}")[0] == f"注文番号 {bad}"


def test_mynumber_with_separators_fullwidth_and_keyword(env):
    good = _mynumber()
    spaced = f"{good[:4]}-{good[4:8]}-{good[8:]}"
    assert masking_service.inspect(f"A {spaced} B")[1] == {"mynumber": 1}
    full = good.translate(str.maketrans("0123456789", "０１２３４５６７８９"))
    assert masking_service.inspect(full)[1] == {"mynumber": 1}
    # 「マイナンバー」と書いてあれば、検査用数字が合わなくても(入力ミスでも)伏せる
    wrong = "123456789012"
    out, found = masking_service.inspect(f"マイナンバー: {wrong}")
    assert wrong not in out and found == {"mynumber": 1}


def test_card_requires_luhn(env):
    out, found = masking_service.inspect("カード 4111 1111 1111 1111 です")
    assert "4111" not in out and found == {"card": 1}
    assert masking_service.inspect("管理番号 4111111111111112")[1] == {}  # Luhnに合わない


def test_bank_account_needs_keyword(env):
    out, found = masking_service.inspect("普通 口座番号:1234567 まで")
    assert "1234567" not in out and found == {"bank": 1}
    assert masking_service.inspect("内線 1234567")[1] == {}  # キーワードなしの数字は伏せない


def test_secrets(env):
    out, found = masking_service.inspect("パスワード: Abcd1234xyz と sk-abcdefghijklmnopqrstuvwxyz123456")
    assert "Abcd1234xyz" not in out and "sk-abc" not in out and found == {"secret": 2}
    # 日本語の文章(パスワードの運用ルール)は伏せない
    text = "パスワードは定期的に変更してください"
    assert masking_service.inspect(text) == (text, {})


def test_email_and_phone_off_by_default_and_can_be_enabled(env, monkeypatch):
    text = "総務 03-1234-5678 / soumu@example.co.jp / 090-1234-5678"
    assert masking_service.inspect(text) == (text, {})
    monkeypatch.setattr(env, "masking_categories", "email,phone")
    out, found = masking_service.inspect(text)
    assert found == {"email": 1, "phone": 2} and "soumu@" not in out and "03-1234" not in out


def test_disabled_and_unknown_category(env, monkeypatch):
    good = _mynumber()
    monkeypatch.setattr(env, "masking_enabled", False)
    assert masking_service.inspect(good) == (good, {})
    monkeypatch.setattr(env, "masking_enabled", True)
    monkeypatch.setattr(env, "masking_categories", "nothing, mynumber")
    assert masking_service.enabled_categories() == ["mynumber"]


def test_counts_are_recorded_without_values(env):
    good = _mynumber()
    masking_service.mask(f"{good} と 4111111111111111", "answer")
    masking_service.mask_many(["a", f"{good}"], "embedding")
    with database.get_connection() as c:
        rows = [tuple(r) for r in c.execute("SELECT point, category, count FROM masking_log ORDER BY point, category").fetchall()]
    assert rows == [("answer", "card", 1), ("answer", "mynumber", 1), ("embedding", "mynumber", 1)]
    assert good not in json.dumps(rows)  # 値は残らない


class FakeEmbeddings:
    def __init__(self):
        self.inputs = []
        self.embeddings = SimpleNamespace(create=self._create)

    def _create(self, model, input):
        self.inputs.append(list(input))
        return SimpleNamespace(data=[SimpleNamespace(index=i, embedding=[0.0]) for i in range(len(input))], usage=None)


def test_embedding_sends_masked_text(env):
    good = _mynumber()
    c = FakeEmbeddings()
    embedding.embed_texts([f"社員の番号 {good}", "普通の文章"], client=c)
    assert good not in c.inputs[0][0] and "【マイナンバー】" in c.inputs[0][0] and c.inputs[0][1] == "普通の文章"


class FakeChat:
    def __init__(self, content="{}"):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self.content = content

    def _create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))], usage=None)


def test_answer_request_masks_question_sources_and_history_but_not_the_hits(env):
    good = _mynumber()
    hits = [{"text": f"本人番号は {good}", "metadata": {"filename": "a.txt", "manual_id": 1}}]
    history = [{"question": f"番号 {good}", "answer": "パスワード: Abcd1234xyz"}]
    _, _, messages = qa_service._build_request(f"{good} は?", hits, FakeChat(), history)
    sent = json.dumps(messages, ensure_ascii=False)
    assert good not in sent and "Abcd1234xyz" not in sent
    assert hits[0]["text"] == f"本人番号は {good}"  # 画面に出す出典の原文は変えない


def test_rerank_and_expansion_mask(env, monkeypatch):
    good = _mynumber()
    monkeypatch.setattr(env, "rerank_enabled", True)
    monkeypatch.setattr(env, "query_expansion_enabled", True)
    c = FakeChat(json.dumps({"scores": [1, 2], "queries": ["x"]}))
    hits = [{"text": f"A {good}", "metadata": {"filename": "a"}}, {"text": "B", "metadata": {"filename": "b"}}]
    rerank_service.rerank(f"Q {good}", hits, 2, client=c)
    query_expansion.expand(f"Q {good}", client=c)
    assert good not in json.dumps(c.calls, ensure_ascii=False)
    assert len(c.calls) == 2


def test_admin_api(env):
    client = make_client()
    masking_service.mask(_mynumber(), "answer")
    d = client.get("/api/masking").json()
    assert d["enabled"] is True and d["stats"]["total"] == 1
    assert {c["key"]: c["enabled"] for c in d["categories"]}["mynumber"] is True
    assert {c["key"]: c["enabled"] for c in d["categories"]}["email"] is False
    r = client.post("/api/masking/test", json={"text": f"番号 {_mynumber()}"}).json()
    assert "【マイナンバー】" in r["masked"] and r["found"][0]["count"] == 1
    assert client.get("/api/masking").json()["stats"]["total"] == 1  # 試しは件数に数えない
    assert make_client("taro", "user").get("/api/masking").status_code == 403
