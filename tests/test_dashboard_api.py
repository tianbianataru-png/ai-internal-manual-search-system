import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import auth_service, faq_service, qa_service
from app.services.qa_service import NOT_FOUND
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(vector_store, "_client", None)
    database.init_db()
    yield make_client()
    monkeypatch.setattr(vector_store, "_client", None)


def _add(user_id=1, answer="回答", sources="[]", rating=None, channel="web", ago_days=0, question="質問"):
    with database.get_connection() as c:
        c.execute(
            "INSERT INTO chat_history(user_id, question, answer, sources, rating, channel, created_at) "
            "VALUES (?,?,?,?,?,?, datetime('now','localtime',?))",
            (user_id, question, answer, sources, rating, channel, f"-{ago_days} days"))


def test_requires_admin(env):
    user = make_client("taro", "user")
    assert user.get("/api/dashboard").status_code == 403


def test_empty_dashboard(env):
    d = env.get("/api/dashboard").json()
    assert d["days"] == 30 and d["current"]["questions"] == 0
    assert d["current"]["answer_rate"] is None and d["current"]["good_rate"] is None
    assert len(d["daily"]) == 30 and d["channels"] == [] and d["unanswered_top"] == []


def test_kpis_and_comparison_with_previous_period(env):
    _add(answer="a", rating=1)
    _add(answer="b", rating=-1, channel="slack")
    _add(answer=NOT_FOUND, question="聞かれたこと")
    _add(answer="FAQの回答", sources='[{"manual_name": "%s"}]' % faq_service.FAQ_SOURCE_NAME)
    _add(answer="c", ago_days=10)  # 直近7日の外 → 前の期間
    d7 = env.get("/api/dashboard?days=7").json()
    c = d7["current"]
    assert c["questions"] == 4 and c["unanswered"] == 1 and c["answer_rate"] == 75.0
    assert c["good"] == 1 and c["bad"] == 1 and c["good_rate"] == 50.0 and c["faq"] == 1
    assert d7["previous"]["questions"] == 1
    assert d7["daily"][-1] == {"date": d7["daily"][-1]["date"], "count": 4, "unanswered": 1}
    assert d7["unanswered_top"][0]["question"] == "聞かれたこと"
    assert {x["channel"]: x["count"] for x in d7["channels"]} == {"web": 3, "slack": 1}
    assert env.get("/api/dashboard?days=30").json()["current"]["questions"] == 5


def test_invalid_period_falls_back_to_30(env):
    assert env.get("/api/dashboard?days=5").json()["days"] == 30


def test_departments_breakdown(env):
    auth_service.create_user("taro", "password-123", "user")
    uid = next(u["id"] for u in env.get("/api/users").json() if u["username"] == "taro")
    with database.get_connection() as c:
        c.execute("INSERT INTO departments(id, name) VALUES (1, '経理')")
        c.execute("INSERT INTO user_departments(user_id, department_id) VALUES (?, 1)", (uid,))
    _add(user_id=uid)
    _add(user_id=uid)
    _add(user_id=1)  # 部署なしの管理者
    d = env.get("/api/dashboard").json()
    assert {x["name"]: x["count"] for x in d["departments"]} == {"経理": 2, "(部署なし)": 1}


def test_channel_is_recorded_for_chat_questions(env, monkeypatch):
    monkeypatch.setattr(qa_service, "embed_query", lambda q: [1.0, 0.0])
    r = env.post("/api/ask", json={"question": "何か"})
    assert r.status_code == 200
    with database.get_connection() as c:
        assert c.execute("SELECT channel FROM chat_history").fetchone()["channel"] == "web"
    from app.services import thread_service
    thread_service.ask("別の質問", 1, "slack:C1:1.1")
    with database.get_connection() as c:
        assert [r["channel"] for r in c.execute("SELECT channel FROM chat_history ORDER BY id")] == ["web", "slack"]
