from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.db import database
from app.main import app  # noqa: F401
from app.services import embedding, ocr, qa_service, usage_service
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "openai_api_key", "dummy")
    monkeypatch.setattr(s, "monthly_budget_jpy", 0)
    database.init_db()


def _rows():
    with database.get_connection() as c:
        return [dict(r) for r in c.execute("SELECT kind, model, input_tokens, output_tokens FROM api_usage ORDER BY id")]


def test_chat_embedding_ocr_usage_recorded(env):
    chat = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kw: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="答え[1]"))],
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=200, total_tokens=1200))
    )))
    hits = [{"text": "本文", "metadata": {"filename": "a.pdf"}, "distance": 0.1}]
    qa_service._generate_answer("質問?", hits, chat)
    ocr.ocr_image(b"png", chat)
    emb = SimpleNamespace(embeddings=SimpleNamespace(create=lambda model, input: SimpleNamespace(
        data=[SimpleNamespace(index=0, embedding=[1.0])], usage=SimpleNamespace(prompt_tokens=50, total_tokens=50))))
    embedding.embed_texts(["a"], emb)
    assert [(r["kind"], r["input_tokens"], r["output_tokens"]) for r in _rows()] == [
        ("chat", 1000, 200), ("ocr", 1000, 200), ("embedding", 50, 0)]


def test_stream_usage_recorded_from_last_chunk(env):
    chunks = [
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="答え"))], usage=None),
        SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=300, completion_tokens=40, total_tokens=340)),
    ]
    seen = {}

    def create(**kw):
        seen.update(kw)
        return iter(chunks)

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    hits = [{"text": "本文", "metadata": {"filename": "a.pdf"}, "distance": 0.1}]
    assert "".join(qa_service._generate_answer_stream("質問?", hits, fake)) == "答え"
    assert seen["stream_options"] == {"include_usage": True}
    assert [(r["kind"], r["input_tokens"], r["output_tokens"]) for r in _rows()] == [("chat", 300, 40)]


def test_no_usage_in_response_records_nothing(env):
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kw: SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="x"))]))))
    ocr.ocr_image(b"png", fake)
    assert _rows() == []


def test_cost_calculation_and_budget(env, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "usd_jpy", 100.0)
    monkeypatch.setattr(s, "price_chat_input", 0.25)
    monkeypatch.setattr(s, "price_chat_output", 2.00)
    monkeypatch.setattr(s, "price_embedding", 0.02)
    usage_service.record("chat", "m", 1_000_000, 1_000_000)  # 0.25 + 2.00 = 2.25ドル = 225円
    usage_service.record("embedding", "e", 1_000_000, 0)  # 0.02ドル = 2円
    c = make_client().get("/api/feedback/cost").json()
    assert c["this_month"]["cost_jpy"] == 227 and c["overall"]["cost_jpy"] == 227
    kinds = {k["kind"]: k for k in c["this_month"]["by_kind"]}
    assert kinds["chat"]["calls"] == 1 and kinds["chat"]["cost_jpy"] == 225 and kinds["ocr"]["calls"] == 0
    assert len(c["monthly"]) == 1 and c["monthly"][0]["cost_jpy"] == 227
    assert c["budget_jpy"] == 0 and not c["over_budget"] and not c["may_exceed_budget"]

    monkeypatch.setattr(s, "monthly_budget_jpy", 200)
    c = make_client("admin2").get("/api/feedback/cost").json()
    assert c["over_budget"] and c["may_exceed_budget"]


def test_ocr_price_override(env, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "price_ocr_input", 1.0)
    monkeypatch.setattr(s, "price_ocr_output", 0.0)
    assert usage_service.cost_usd("ocr", 1_000_000, 1_000_000) == pytest.approx(1.0)


def test_cost_admin_only(env):
    taro = make_client("taro", "user")
    assert taro.get("/api/feedback/cost").status_code == 403
