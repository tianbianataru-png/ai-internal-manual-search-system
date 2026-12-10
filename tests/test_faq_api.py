import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import faq_service, qa_service
from app.services.embedding import EmbeddingError
from tests.helpers import make_client

# 文章ごとの「向き」を決めたダミーのベクトル(コサイン距離: 同じ向き=0、直角=1)
VEC = {
    "有給はいつから?": [1.0, 0.0, 0.0],
    "有給休暇はいつ取れますか": [0.98, 0.2, 0.0],   # 距離 約0.02
    "入社後いつから有給?": [0.9, 0.44, 0.0],         # 距離 約0.1
    "経費の精算方法": [0.0, 1.0, 0.0],
    "全然ちがう質問": [0.0, 0.0, 1.0],
}


def _vec(text):
    return VEC.get(text, [0.0, 0.0, 1.0])


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "faq_max_distance", 0.3)
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(faq_service, "embed_texts", lambda texts: [_vec(t) for t in texts])
    monkeypatch.setattr(faq_service, "embed_query", lambda t: _vec(t))
    monkeypatch.setattr(qa_service, "embed_query", lambda q: [1.0, 0.0])
    calls = []
    monkeypatch.setattr(qa_service, "_generate_answer", lambda q, hits, client=None, history=None: calls.append(q) or "AIの回答")
    database.init_db()
    env_calls = calls
    yield env_calls
    monkeypatch.setattr(vector_store, "_client", None)


def _faq(admin, question="有給はいつから?", answer="入社6か月後からです。", **kw):
    r = admin.post("/api/faqs", json={"question": question, "answer": answer, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def test_matching_question_returns_faq_without_ai(env):
    admin = make_client("admin", "admin")
    f = _faq(admin, variants=["入社後いつから有給?"])
    user = make_client("taro", "user")
    body = user.post("/api/ask", json={"question": "有給休暇はいつ取れますか"}).json()
    assert body["answer"] == "入社6か月後からです。" and body["from_faq"] is True
    assert body["sources"][0]["manual_name"] == faq_service.FAQ_SOURCE_NAME and body["sources"][0]["manual_id"] is None
    assert env == []  # AIは呼ばれていない
    assert admin.get("/api/faqs").json()[0]["hit_count"] == 1
    # 履歴に残り、評価もできる
    hid = body["id"]
    assert user.get(f"/api/history/{hid}").json()["sources"][0]["manual_name"] == faq_service.FAQ_SOURCE_NAME
    assert user.put(f"/api/history/{hid}/rating", json={"rating": "good"}).status_code == 204


def test_variant_is_used_and_unrelated_goes_to_ai(env):
    admin = make_client("admin", "admin")
    _faq(admin, question="経費の精算方法", answer="月末までに申請。", variants=["有給はいつから?"])
    r = admin.post("/api/ask", json={"question": "有給はいつから?"}).json()
    assert r["from_faq"] is True and r["answer"] == "月末までに申請。"  # 言い換えに一致
    r = admin.post("/api/ask", json={"question": "全然ちがう質問"}).json()
    assert r["from_faq"] is False and env == []  # 資料が無いのでAIも呼ばれない
    assert r["answer"] == qa_service.NOT_FOUND


def test_distance_threshold(env, monkeypatch):
    admin = make_client("admin", "admin")
    _faq(admin)
    assert admin.post("/api/ask", json={"question": "入社後いつから有給?"}).json()["from_faq"] is True  # 距離0.1
    monkeypatch.setattr(get_settings(), "faq_max_distance", 0.05)
    assert admin.post("/api/ask", json={"question": "入社後いつから有給?"}).json()["from_faq"] is False


def test_disabled_faq_not_used(env):
    admin = make_client("admin", "admin")
    f = _faq(admin)
    assert admin.put(f"/api/faqs/{f['id']}/enabled", json={"enabled": False}).status_code == 204
    assert admin.post("/api/ask", json={"question": "有給はいつから?"}).json()["from_faq"] is False
    assert admin.put(f"/api/faqs/{f['id']}/enabled", json={"enabled": True}).status_code == 204
    assert admin.post("/api/ask", json={"question": "有給はいつから?"}).json()["from_faq"] is True


def test_department_restriction(env):
    admin = make_client("admin", "admin")
    acc = admin.post("/api/departments", json={"name": "経理"}).json()["id"]
    _faq(admin, department_ids=[acc])
    hanako, taro = make_client("hanako", "user"), make_client("taro", "user")
    uid = next(u["id"] for u in admin.get("/api/users").json() if u["username"] == "hanako")
    assert admin.put(f"/api/users/{uid}/departments", json={"department_ids": [acc]}).status_code == 204
    assert hanako.post("/api/ask", json={"question": "有給はいつから?"}).json()["from_faq"] is True
    assert taro.post("/api/ask", json={"question": "有給はいつから?"}).json()["from_faq"] is False
    assert admin.post("/api/ask", json={"question": "有給はいつから?"}).json()["from_faq"] is True
    # 使われている部署は消せない
    r = admin.delete(f"/api/departments/{acc}")
    assert r.status_code == 409 and "FAQ" in r.json()["detail"]
    assert next(d for d in admin.get("/api/departments").json() if d["id"] == acc)["faq_count"] == 1


def test_not_used_for_followups_or_scoped_questions(env):
    admin = make_client("admin", "admin")
    _faq(admin)
    first = admin.post("/api/ask", json={"question": "全然ちがう質問"}).json()
    assert admin.post("/api/ask", json={"question": "有給はいつから?", "previous_ids": [first["id"]]}).json()["from_faq"] is False
    assert admin.post("/api/ask", json={"question": "有給はいつから?", "manual_id": 1}).json()["from_faq"] is False
    assert admin.post("/api/ask", json={"question": "有給はいつから?", "category": "経理"}).json()["from_faq"] is False


def test_stream_returns_done_only(env):
    admin = make_client("admin", "admin")
    _faq(admin)
    r = admin.post("/api/ask/stream", json={"question": "有給はいつから?"})
    assert r.status_code == 200
    assert "event: delta" not in r.text and "event: done" in r.text and "入社6か月後からです。" in r.text


def test_no_embedding_call_when_no_faq(env, monkeypatch):
    admin = make_client("admin", "admin")
    def boom(t):
        raise AssertionError("FAQが無いのにベクトル化した")
    monkeypatch.setattr(faq_service, "embed_query", boom)
    assert admin.post("/api/ask", json={"question": "有給はいつから?"}).json()["from_faq"] is False


def test_faq_embedding_failure_falls_back_to_normal_answer(env, monkeypatch):
    admin = make_client("admin", "admin")
    _faq(admin)
    def fail(t):
        raise EmbeddingError("失敗")
    monkeypatch.setattr(faq_service, "embed_query", fail)
    r = admin.post("/api/ask", json={"question": "有給はいつから?"})
    assert r.status_code == 200 and r.json()["from_faq"] is False


def test_crud_and_validation(env, monkeypatch):
    admin = make_client("admin", "admin")
    f = _faq(admin, variants=["a", "a", " ", "有給はいつから?"])  # 重複・空・質問と同じものは除く
    assert f["variants"] == ["a"]
    assert admin.post("/api/faqs", json={"question": " ", "answer": "x"}).status_code == 400
    assert admin.post("/api/faqs", json={"question": "q", "answer": ""}).status_code == 400
    assert admin.post("/api/faqs", json={"question": "q", "answer": "x", "variants": [f"v{i}" for i in range(6)]}).status_code == 400
    assert admin.post("/api/faqs", json={"question": "q", "answer": "x", "department_ids": [999]}).status_code == 404
    # 質問を変えると再ベクトル化、回答だけなら再ベクトル化しない
    n = []
    monkeypatch.setattr(faq_service, "embed_texts", lambda texts: n.append(1) or [_vec(t) for t in texts])
    assert admin.put(f"/api/faqs/{f['id']}", json={"question": f["question"], "answer": "新回答", "variants": ["a"]}).json()["answer"] == "新回答"
    assert n == []
    assert admin.put(f"/api/faqs/{f['id']}", json={"question": "経費の精算方法", "answer": "新回答"}).status_code == 200
    assert n == [1]
    assert admin.post("/api/ask", json={"question": "経費の精算方法"}).json()["answer"] == "新回答"
    assert admin.put("/api/faqs/999", json={"question": "q", "answer": "a"}).status_code == 404
    assert admin.delete(f"/api/faqs/{f['id']}").status_code == 204
    assert admin.get("/api/faqs").json() == [] and admin.delete(f"/api/faqs/{f['id']}").status_code == 404


def test_embedding_error_blocks_save(env, monkeypatch):
    admin = make_client("admin", "admin")
    def fail(texts):
        raise EmbeddingError("失敗")
    monkeypatch.setattr(faq_service, "embed_texts", fail)
    assert admin.post("/api/faqs", json={"question": "q", "answer": "a"}).status_code == 502
    assert admin.get("/api/faqs").json() == []


def test_test_endpoint_and_admin_only(env):
    admin = make_client("admin", "admin")
    a = _faq(admin)
    b = _faq(admin, question="経費の精算方法", answer="x")
    admin.put(f"/api/faqs/{b['id']}/enabled", json={"enabled": False})
    r = admin.post("/api/faqs/test", json={"question": "入社後いつから有給?"}).json()
    assert [x["id"] for x in r] == [a["id"], b["id"]]
    assert r[0]["matches"] is True and 0.05 < r[0]["distance"] < 0.15 and r[1]["matches"] is False
    assert admin.post("/api/faqs/test", json={"question": " "}).status_code == 400
    user = make_client("taro", "user")
    for call in (lambda: user.get("/api/faqs"), lambda: user.post("/api/faqs", json={"question": "q", "answer": "a"}),
                 lambda: user.post("/api/faqs/test", json={"question": "q"}), lambda: user.delete(f"/api/faqs/{a['id']}"),
                 lambda: user.put(f"/api/faqs/{a['id']}/enabled", json={"enabled": False})):
        assert call().status_code == 403


def _hist(user_id, question, answer, sources, rating=None):
    import json
    from app.db.database import get_connection
    with get_connection() as conn:
        conn.execute("INSERT INTO chat_history(user_id, question, answer, sources, rating) VALUES (?,?,?,?,?)",
                     (user_id, question, answer, json.dumps(sources, ensure_ascii=False), rating))


def test_suggestions(env):
    admin = make_client("admin", "admin")
    make_client("taro", "user")
    src = [{"manual_id": 1, "manual_name": "就業規則.pdf", "page": 3, "text": "x", "ref": None}]
    faq_src = [{"manual_id": None, "manual_name": faq_service.FAQ_SOURCE_NAME, "page": None, "text": "x", "ref": None}]
    # 2回(表記ゆれ含む)・2人が質問。新しい回答が「役に立たなかった」なので、案は古い「役に立った」回答
    _hist(1, "残業の申請方法は?", "古い回答", src, rating=1)
    _hist(2, "残業の申請方法は?", "新しい回答", src, rating=-1)
    _hist(2, "残業の申請方法は?", "最新の未評価", src)
    _hist(1, "ＶＰＮの 接続方法", "VPNの回答", src)  # 1回だけ → 候補にならない
    _hist(1, "経費の精算方法", "A", src); _hist(2, "経費の精算方法", "B", src, rating=-1)  # 1件は未評価 → 候補
    _hist(1, "全部ダメな質問", "x", src, rating=-1); _hist(1, "全部ダメな質問", "y", src, rating=-1)  # 案にできる回答なし
    _hist(1, "回答できない質問", qa_service.NOT_FOUND, []); _hist(1, "回答できない質問", qa_service.NOT_FOUND, [])
    _hist(1, "FAQ済みの質問", "z", faq_src); _hist(1, "FAQ済みの質問", "z", faq_src)
    _hist(1, "有給はいつから?", "AI回答", src); _hist(1, "有給はいつから?", "AI回答", src)  # 登録済みFAQと同じ → 除く
    _faq(admin)
    r = admin.get("/api/faqs/suggestions")
    assert r.status_code == 200
    items = r.json()
    by = {i["question"]: i for i in items}
    assert set(by) == {"残業の申請方法は?", "経費の精算方法"}
    ot = by["残業の申請方法は?"]
    assert ot["count"] == 3 and ot["users"] == 2 and ot["good"] == 1 and ot["bad"] == 1
    assert ot["answer"] == "古い回答" and ot["sources"] == ["就業規則.pdf"]
    assert by["経費の精算方法"]["answer"] == "A"
    assert items[0]["question"] == "残業の申請方法は?"  # 回数の多い順
    assert len(admin.get("/api/faqs/suggestions?min_count=1").json()) == 3  # 残業・経費・VPN(全部ダメは案なしで除外)
    assert make_client("hanako", "user").get("/api/faqs/suggestions").status_code == 403


def test_dismiss_and_restore_suggestion(env):
    admin = make_client("admin", "admin")
    src = [{"manual_id": 1, "manual_name": "就業規則.pdf", "page": 3, "text": "x", "ref": None}]
    _hist(1, "残業の申請方法は?", "回答", src); _hist(1, "残業の申請方法は?", "回答", src)
    assert len(admin.get("/api/faqs/suggestions").json()) == 1
    # 表記ゆれ(全角・空白)でも同じ質問として除外される
    assert admin.post("/api/faqs/suggestions/dismiss", json={"question": " 残業の申請方法は? "}).status_code == 204
    assert admin.get("/api/faqs/suggestions").json() == []
    assert admin.post("/api/faqs/suggestions/dismiss", json={"question": "残業の申請方法は?"}).status_code == 204  # 2回目も可
    d = admin.get("/api/faqs/suggestions/dismissed").json()
    assert [x["question"] for x in d] == ["残業の申請方法は?"]
    assert admin.post("/api/faqs/suggestions/dismiss", json={"question": "  "}).status_code == 400
    assert admin.post("/api/faqs/suggestions/restore", json={"question": "残業の申請方法は?"}).status_code == 204
    assert len(admin.get("/api/faqs/suggestions").json()) == 1
    assert admin.post("/api/faqs/suggestions/restore", json={"question": "残業の申請方法は?"}).status_code == 404
    user = make_client("taro", "user")
    assert user.post("/api/faqs/suggestions/dismiss", json={"question": "x"}).status_code == 403
    assert user.get("/api/faqs/suggestions/dismissed").status_code == 403
