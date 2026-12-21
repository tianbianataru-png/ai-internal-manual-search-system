import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import approval_service, manual_service, qa_service, review_notify_service, weekly_report_service
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(s, "review_notify_slack_webhook_url", "https://hooks.slack.test/x")
    monkeypatch.setattr(s, "review_notify_teams_webhook_url", "")
    monkeypatch.setattr(s, "rerank_enabled", False)
    monkeypatch.setattr(s, "query_expansion_enabled", False, raising=False)
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    monkeypatch.setattr(qa_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    monkeypatch.setattr(qa_service, "embed_query", lambda text: [1.0, 0.0])
    monkeypatch.setattr(qa_service.query_expansion, "expand", lambda text: [])
    monkeypatch.setattr(qa_service, "_generate_answer", lambda q, hits, client=None, history=None: "休暇は5日までです。[1]")
    monkeypatch.setattr(qa_service, "_generate_answer_stream",
                        lambda q, hits, client=None, history=None: iter(["休暇は", "5日までです。[1]"]))
    database.init_db()
    sent = []
    monkeypatch.setattr(review_notify_service, "_post", lambda url, payload: sent.append(payload))
    monkeypatch.setattr(approval_service, "_run_background", lambda fn: fn())
    yield sent
    monkeypatch.setattr(vector_store, "_client", None)


def _setup(admin, approval=True, name="rule.txt"):
    m = admin.post("/api/manuals", files={"file": (name, "休暇は5日までです。".encode())}).json()
    if approval:
        assert admin.put(f"/api/manuals/{m['id']}/requires-approval", json={"requires_approval": True}).status_code == 204
    return m


def _ask(client, q="休暇は何日?", **kw):
    r = client.post("/api/ask", json={"question": q, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_flag_and_permission(env):
    admin = make_client("admin", "admin")
    m = _setup(admin)
    assert next(x for x in admin.get("/api/manuals").json() if x["id"] == m["id"])["requires_approval"] is True
    user = make_client("user1", "user")
    assert user.put(f"/api/manuals/{m['id']}/requires-approval", json={"requires_approval": False}).status_code == 403
    assert admin.put("/api/manuals/999/requires-approval", json={"requires_approval": True}).status_code == 404
    assert user.get("/api/approvals").status_code == 403


def test_normal_manual_is_not_held(env):
    admin = make_client("admin", "admin")
    _setup(admin, approval=False)
    user = make_client("user1", "user")
    r = _ask(user)
    assert r["answer"].startswith("休暇は5日") and r["sources"] and not r["pending"]
    assert admin.get("/api/approvals").json() == []


def test_held_answer_hidden_until_approved(env):
    admin = make_client("admin", "admin")
    _setup(admin)
    user = make_client("user1", "user")
    r = _ask(user)
    assert r["pending"] and r["sources"] == [] and "5日" not in r["answer"] and "確認" in r["answer"]
    hid = r["id"]
    # 履歴でも本物の回答は見えない(詳細・一覧・キーワード検索)
    d = user.get(f"/api/history/{hid}").json()
    assert d["approval_status"] == "pending" and "5日" not in d["answer"] and d["sources"] == []
    assert "5日" not in user.get("/api/history").json()[0]["answer"]
    assert user.get("/api/history", params={"q": "5日"}).json() == []
    assert "5日" not in user.get("/api/history/export.csv").text
    # 評価はできない
    assert user.put(f"/api/history/{hid}/rating", json={"rating": "good"}).status_code == 409
    # 会話の続きにも使われない
    assert qa_service.load_conversation([hid], 2) == []
    # 管理者には本物の回答が見え、通知も飛ぶ
    items = admin.get("/api/approvals").json()
    assert len(items) == 1 and "5日" in items[0]["answer"] and items[0]["sources"][0]["manual_name"] == "rule.txt"
    assert admin.get("/api/approvals/count").json() == {"pending": 1}
    assert any("承認待ち" in p["text"] for p in env)
    # 承認すると見える
    assert admin.post(f"/api/approvals/{hid}/approve", json={}).status_code == 200
    d = user.get(f"/api/history/{hid}").json()
    assert d["approval_status"] == "approved" and "5日" in d["answer"] and d["sources"]
    assert user.put(f"/api/history/{hid}/rating", json={"rating": "good"}).status_code == 204
    assert admin.post(f"/api/approvals/{hid}/approve", json={}).status_code == 409  # 二重の判断はできない


def test_reject_shows_comment_only(env):
    admin = make_client("admin", "admin")
    _setup(admin)
    user = make_client("user1", "user")
    hid = _ask(user)["id"]
    assert admin.post(f"/api/approvals/{hid}/reject", json={}).status_code == 400  # コメント必須
    assert admin.post(f"/api/approvals/{hid}/reject", json={"comment": "規則が改定中です。人事に確認してください。"}).status_code == 200
    d = user.get(f"/api/history/{hid}").json()
    assert d["approval_status"] == "rejected" and "公開されませんでした" in d["answer"] and "人事に確認" in d["answer"]
    assert "5日" not in d["answer"] and d["sources"] == []
    assert user.put(f"/api/history/{hid}/rating", json={"rating": "good"}).status_code == 409
    assert admin.get("/api/approvals", params={"status": "rejected"}).json()[0]["comment"].startswith("規則が")
    assert admin.get("/api/approvals/count").json() == {"pending": 0}


def test_stream_does_not_leak(env):
    admin = make_client("admin", "admin")
    _setup(admin)
    user = make_client("user1", "user")
    r = user.post("/api/ask/stream", json={"question": "休暇は何日?"})
    assert r.status_code == 200
    assert "event: delta" not in r.text and "event: done" in r.text and '"pending": true' in r.text


def test_decide_unknown_and_weekly_report(env):
    admin = make_client("admin", "admin")
    assert admin.post("/api/approvals/999/approve", json={}).status_code == 404
    _setup(admin)
    _ask(make_client("user1", "user"))
    assert any("承認待ちの回答 1件" in x for x in weekly_report_service.build()[1])
