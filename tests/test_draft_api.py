"""回答できなかった質問からの、マニュアル下書きの作成と登録。"""
import json
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import draft_service, manual_service, qa_service
from tests.helpers import make_client

Q = "経費精算の期限は?"
GOOD = {"title": "経費精算のルール", "body": "■ 申請期限\n・期限は【要記入:締切日】です。\n■ 申請先\n・【要記入:提出先】"}


class FakeClient:
    """OpenAIの代わり。content を返し、呼ばれた内容を messages に残す。"""

    def __init__(self, content):
        self.messages = None
        outer = self

        def create(**kw):
            outer.messages = kw["messages"]
            msg = SimpleNamespace(content=content)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(s, "openai_api_key", "sk-test")
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(qa_service, "embed_query", lambda q: [1.0, 0.0])
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    database.init_db()
    yield
    monkeypatch.setattr(vector_store, "_client", None)


def _patch_ai(monkeypatch, content):
    fake = FakeClient(content)
    monkeypatch.setattr(draft_service, "OpenAI", lambda api_key=None: fake)
    return fake


def test_draft_is_a_skeleton_and_not_registered(env, monkeypatch):
    fake = _patch_ai(monkeypatch, json.dumps(GOOD, ensure_ascii=False))
    admin = make_client("admin", "admin")
    r = admin.post("/api/feedback/unanswered/draft", json={"question": Q})
    assert r.status_code == 200
    d = r.json()
    assert d["title"] == "経費精算のルール" and d["placeholders"] == 2 and d["related"] == []
    assert "【要記入" in fake.messages[0]["content"]  # 事実を書かせない指示が入っている
    assert Q in fake.messages[1]["content"]
    assert admin.get("/api/manuals").json() == []  # 下書きを作っただけでは登録されない
    assert admin.get("/api/history").json() == []  # 履歴にも残らない


def test_draft_passes_related_manual_as_reference(env, monkeypatch):
    mid = 1
    with database.get_connection() as c:
        c.execute("INSERT INTO manuals(user_id, filename, stored_path, file_type, status) VALUES (1,'旅費規程.txt','x','txt','ready')")
    vector_store.add_chunks(mid, 1, ["出張の旅費は事前に申請する。"], [[1.0, 0.0]], [{"filename": "旅費規程.txt"}])
    fake = _patch_ai(monkeypatch, json.dumps(GOOD, ensure_ascii=False))
    d = make_client("admin", "admin").post("/api/feedback/unanswered/draft", json={"question": Q}).json()
    assert [s["manual_name"] for s in d["related"]] == ["旅費規程.txt"]
    assert "旅費規程.txt" in fake.messages[1]["content"]


@pytest.mark.parametrize("content", ["not json", json.dumps({"title": "x"}), json.dumps({"title": "", "body": "a"}), json.dumps({"title": 1, "body": 2})])
def test_bad_ai_response_is_502(env, monkeypatch, content):
    _patch_ai(monkeypatch, content)
    assert make_client("admin", "admin").post("/api/feedback/unanswered/draft", json={"question": Q}).status_code == 502


def test_draft_needs_api_key_valid_question_and_admin(env, monkeypatch):
    admin = make_client("admin", "admin")
    monkeypatch.setattr(get_settings(), "openai_api_key", "")
    assert admin.post("/api/feedback/unanswered/draft", json={"question": Q}).status_code == 503
    monkeypatch.setattr(get_settings(), "openai_api_key", "sk-test")
    assert admin.post("/api/feedback/unanswered/draft", json={"question": "  "}).status_code == 400
    taro = make_client("taro", "user")
    assert taro.post("/api/feedback/unanswered/draft", json={"question": Q}).status_code == 403
    assert taro.post("/api/feedback/unanswered/draft/register", json={"title": "a", "body": "b"}).status_code == 403


def test_register_refuses_while_placeholder_remains(env):
    admin = make_client("admin", "admin")
    r = admin.post("/api/feedback/unanswered/draft/register", json=GOOD)
    assert r.status_code == 400 and "2か所" in r.json()["detail"]
    assert admin.get("/api/manuals").json() == []


def test_register_edited_draft_becomes_searchable_text_manual(env):
    admin = make_client("admin", "admin")
    body = "■ 申請期限\n・経費は翌月5日までに申請します。"
    r = admin.post("/api/feedback/unanswered/draft/register",
                   json={"title": '経費/精算:ルール?', "body": body, "category": "経理"})
    assert r.status_code == 201
    m = r.json()
    assert m["status"] == "ready" and m["filename"] == "経費精算ルール.txt" and m["category"] == "経理" and m["chunk_count"] >= 1
    # 登録したマニュアルが、元の質問の再チェックで見つかる
    assert admin.post("/api/feedback/unanswered/recheck", json={"question": Q}).json()["found"] is True
    assert admin.post("/api/feedback/unanswered/draft/register", json={"title": " ", "body": body}).status_code == 400
    assert admin.post("/api/feedback/unanswered/draft/register", json={"title": "a", "body": body, "department_ids": [999]}).status_code in (400, 404)
