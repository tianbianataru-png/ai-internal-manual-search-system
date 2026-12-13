"""回答時の「古い可能性」の注意・見直し完了・回答できなかった質問の対応済み/再チェック。"""
from datetime import date, timedelta

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import manual_service, qa_service
from app.services.qa_service import NOT_FOUND
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(qa_service, "embed_query", lambda q: [1.0, 0.0])
    monkeypatch.setattr(qa_service, "_generate_answer", lambda q, hits, client=None, history=None: "6か月後です。[1]")
    database.init_db()
    yield
    monkeypatch.setattr(vector_store, "_client", None)


def _d(days):
    return (date.today() + timedelta(days=days)).isoformat()


def _manual(name, due):
    with database.get_connection() as c:
        mid = c.execute("INSERT INTO manuals(user_id, filename, stored_path, file_type, status, review_due) "
                        "VALUES (1, ?, 'x', 'txt', 'ready', ?)", (name, due)).lastrowid
    vector_store.add_chunks(mid, 1, ["有給休暇は入社6か月後から。"], [[1.0, 0.0]], [{"filename": name}])
    return mid


def test_answer_warns_when_source_is_past_review_due(env):
    _manual("old.txt", _d(-5))
    body = make_client("taro", "user").post("/api/ask", json={"question": "有給はいつから?"}).json()
    assert body["stale"] == [{"manual_id": 1, "manual_name": "old.txt", "review_due": _d(-5)}]


@pytest.mark.parametrize("due", [None, _d(0), _d(30)])  # 期限なし・当日・先は警告しない
def test_no_warning_when_not_overdue(env, due):
    _manual("ok.txt", due)
    body = make_client("taro", "user").post("/api/ask", json={"question": "有給はいつから?"}).json()
    assert body["stale"] == []


def test_stale_in_stream_and_chat_replies(env):
    from app.services import slack_service, teams_service

    _manual("old.txt", _d(-1))
    result = make_client("taro", "user").post("/api/ask", json={"question": "有給はいつから?"}).json()
    assert "old.txt" in slack_service.format_reply(result) and "古い可能性" in slack_service.format_reply(result)
    assert "古い可能性" in teams_service.format_reply(result)
    ok = {**result, "stale": []}
    assert "古い可能性" not in slack_service.format_reply(ok)


def test_mark_reviewed_sets_due_and_is_admin_only(env):
    mid = _manual("a.txt", _d(-10))
    admin = make_client("admin", "admin")
    r = admin.post(f"/api/manuals/{mid}/review-done", json={"months": 6})
    assert r.status_code == 200
    assert r.json()["review_due"] == manual_service._add_months(date.today(), 6).isoformat()
    assert admin.get("/api/manuals/review-alerts").json()["overdue"] == []
    assert admin.post(f"/api/manuals/{mid}/review-done", json={"months": 0}).status_code == 422
    assert admin.post("/api/manuals/999/review-done", json={"months": 1}).status_code == 404
    assert admin.post(f"/api/manuals/{mid}/review-done", json={}).json()["review_due"]  # 既定は12か月
    assert make_client("taro", "user").post(f"/api/manuals/{mid}/review-done", json={"months": 1}).status_code == 403


def test_add_months_clamps_to_month_end():
    assert manual_service._add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert manual_service._add_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert manual_service._add_months(date(2026, 11, 15), 3) == date(2027, 2, 15)
    assert manual_service._add_months(date(2026, 12, 31), 12) == date(2027, 12, 31)


def _insert(user_id, question, answer=NOT_FOUND, created_at=None):
    with database.get_connection() as c:
        if created_at:
            c.execute("INSERT INTO chat_history(user_id, question, answer, created_at) VALUES (?,?,?,?)",
                      (user_id, question, answer, created_at))
        else:
            c.execute("INSERT INTO chat_history(user_id, question, answer) VALUES (?,?,?)", (user_id, question, answer))


def test_resolve_hides_question_until_asked_again(env):
    admin = make_client("admin", "admin")
    taro = make_client("taro", "user")
    uid = taro.get("/api/auth/me").json()["id"]
    _insert(uid, "経費精算の期限は?")
    _insert(uid, "別の質問")
    assert len(admin.get("/api/feedback/unanswered/grouped").json()) == 2

    r = admin.post("/api/feedback/unanswered/resolve", json={"question": "経費精算の期限は?  "})  # 表記ゆれがあっても同じ質問
    assert r.status_code == 204
    assert [g["question"] for g in admin.get("/api/feedback/unanswered/grouped").json()] == ["別の質問"]
    assert [x["question"] for x in admin.get("/api/feedback/unanswered/resolved").json()] == ["経費精算の期限は?"]
    assert admin.get("/api/feedback/unanswered").json()["total"] == 2  # 平のログは消さない

    _insert(uid, "経費精算の期限は?", created_at="2999-01-01 00:00:00")  # 対応済みのあとに、また答えられなかった
    g = {x["question"]: x for x in admin.get("/api/feedback/unanswered/grouped").json()}
    assert g["経費精算の期限は?"]["count"] == 1  # 対応済みにする前の分は数えない


def test_restore_resolved_and_validation_and_permissions(env):
    admin = make_client("admin", "admin")
    taro = make_client("taro", "user")
    _insert(taro.get("/api/auth/me").json()["id"], "質問A")
    assert admin.post("/api/feedback/unanswered/resolve", json={"question": "質問A"}).status_code == 204
    assert admin.post("/api/feedback/unanswered/restore", json={"question": "質問A"}).status_code == 204
    assert [g["question"] for g in admin.get("/api/feedback/unanswered/grouped").json()] == ["質問A"]
    assert admin.post("/api/feedback/unanswered/restore", json={"question": "質問A"}).status_code == 404
    assert admin.post("/api/feedback/unanswered/resolve", json={"question": "  "}).status_code == 400
    for path in ("resolve", "restore", "recheck"):
        assert taro.post(f"/api/feedback/unanswered/{path}", json={"question": "質問A"}).status_code == 403
    assert taro.get("/api/feedback/unanswered/resolved").status_code == 403
    actions = {r["action"] for r in admin.get("/api/audit").json()}
    assert {"unanswered_resolve", "unanswered_restore"} <= actions


def test_recheck_finds_material_without_creating_history(env):
    admin = make_client("admin", "admin")
    assert admin.post("/api/feedback/unanswered/recheck", json={"question": "有給はいつから?"}).json() == {"found": False, "sources": []}
    _manual("rule.txt", None)
    r = admin.post("/api/feedback/unanswered/recheck", json={"question": "有給はいつから?"}).json()
    assert r["found"] is True and r["sources"][0]["manual_name"] == "rule.txt"
    assert admin.post("/api/feedback/unanswered/recheck", json={"question": ""}).status_code == 400
    with database.get_connection() as c:
        assert c.execute("SELECT COUNT(*) FROM chat_history").fetchone()[0] == 0  # 履歴・回答生成は行わない
