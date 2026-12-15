"""検索精度の評価データの自動蓄積(高評価の回答から候補を作る)と、定期チェック。"""
import json

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import database, vector_store
from app.main import app
from app.services import eval_case_service, eval_run_service, review_notify_service, search_eval
from tests.helpers import make_client

TEXT = "経費精算は、毎月25日までに経理部へ申請してください。遅れた場合は翌月に処理します。"
SENT = "経費精算は、毎月25日までに経理部へ申請してください。"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(vector_store, "_client", None)
    database.init_db()
    vector_store.add_chunks(1, 1, [TEXT], [[1.0, 0.0]], [{"filename": "keihi.txt"}])
    yield
    monkeypatch.setattr(vector_store, "_client", None)


def _history(user_id, question="経費精算はいつまで?", sources=None, rating=None):
    if sources is None:
        s, e = 0, len(SENT)
        sources = [{"manual_id": 1, "manual_name": "keihi.txt", "page": None, "text": TEXT, "ref": 1, "highlights": [[s, e]]}]
    with database.get_connection() as c:
        return c.execute("INSERT INTO chat_history(user_id, question, answer, sources, rating) VALUES (?,?,?,?,?)",
                         (user_id, question, "25日までです[1]", json.dumps(sources, ensure_ascii=False), rating)).lastrowid


def _uid(client):
    return client.get("/api/auth/me").json()["id"]


def test_pick_phrase():
    assert eval_case_service.pick_phrase("短い。") is None
    p = eval_case_service.pick_phrase("経費精算は、毎月25日までに経理部へ申請してください。[1]")
    assert p == "毎月25日までに経理部へ申請してください"
    assert len(eval_case_service.pick_phrase("あ" * 100)) == eval_case_service.MAX_PHRASE


def test_good_rating_creates_candidate_once(env):
    taro = make_client("taro", "user")
    admin = make_client("admin", "admin")
    hid = _history(_uid(taro))
    assert admin.get("/api/eval/cases").json() == []
    assert taro.put(f"/api/history/{hid}/rating", json={"rating": "good"}).status_code == 204
    cases = admin.get("/api/eval/cases").json()
    assert len(cases) == 1 and cases[0]["status"] == "candidate"
    assert cases[0]["expect"] == ["毎月25日までに経理部へ申請してください"] and cases[0]["manual_name"] == "keihi.txt"
    # 評価し直しても増えない / 低評価では作らない
    taro.put(f"/api/history/{hid}/rating", json={"rating": "good"})
    h2 = _history(_uid(taro), "別の質問")
    taro.put(f"/api/history/{h2}/rating", json={"rating": "bad"})
    assert len(admin.get("/api/eval/cases").json()) == 1


def test_no_candidate_without_usable_source(env):
    taro = make_client("taro", "user")
    admin = make_client("admin", "admin")
    faq = [{"manual_id": None, "manual_name": "FAQ", "page": None, "text": "登録された質問: x", "ref": None}]
    no_hl = [{"manual_id": 1, "manual_name": "k", "page": None, "text": TEXT, "ref": 1, "highlights": []}]
    for q, src in (("FAQの質問", faq), ("強調なし", no_hl), ("出典なし", [])):
        hid = _history(_uid(taro), q, src)
        taro.put(f"/api/history/{hid}/rating", json={"rating": "good"})
    assert admin.get("/api/eval/cases").json() == []


def test_collect_sweeps_existing_ratings(env):
    taro = make_client("taro", "user")
    admin = make_client("admin", "admin")
    _history(_uid(taro), rating=1)  # 機能の追加前に評価されていた回答
    assert admin.post("/api/eval/collect").json() == {"added": 1}
    assert admin.post("/api/eval/collect").json() == {"added": 0}


def test_approve_reject_edit_and_validation(env):
    taro = make_client("taro", "user")
    admin = make_client("admin", "admin")
    hid = _history(_uid(taro))
    taro.put(f"/api/history/{hid}/rating", json={"rating": "good"})
    cid = admin.get("/api/eval/cases").json()[0]["id"]

    # 今のマニュアルにない文言では採用できない
    r = admin.post(f"/api/eval/cases/{cid}/approve", json={"expect": ["存在しない文言"]})
    assert r.status_code == 400 and "見つかりません" in r.json()["detail"]
    r = admin.post(f"/api/eval/cases/{cid}/approve", json={"expect": ["経理部", "翌月"]})
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["expect"] == ["経理部", "翌月"]
    assert admin.get("/api/eval/export.json").json() == [{"question": "経費精算はいつまで?", "expect": ["経理部", "翌月"]}]

    assert admin.post(f"/api/eval/cases/{cid}/reject").json()["status"] == "rejected"
    assert admin.get("/api/eval/export.json").json() == []
    assert admin.post(f"/api/eval/cases/{cid}/reset").json()["status"] == "candidate"
    # 不採用にした質問は、再集計しても作り直されない
    admin.post(f"/api/eval/cases/{cid}/reject")
    assert admin.post("/api/eval/collect").json() == {"added": 0}
    assert admin.delete(f"/api/eval/cases/{cid}").status_code == 204
    assert admin.delete(f"/api/eval/cases/{cid}").status_code == 404
    assert admin.get("/api/eval/cases?status=bogus").status_code == 400


def test_add_manual_case(env):
    admin = make_client("admin", "admin")
    r = admin.post("/api/eval/cases", json={"question": "社長の誕生日は?", "expect": []})
    assert r.status_code == 201 and r.json()["status"] == "approved"
    assert admin.post("/api/eval/cases", json={"question": "社長の誕生日は?", "expect": []}).status_code == 409
    assert admin.post("/api/eval/cases", json={"question": "x", "expect": ["ない文言"]}).status_code == 400
    assert admin.post("/api/eval/cases", json={"question": " ", "expect": []}).status_code == 400
    assert admin.get("/api/eval/status").json()["counts"]["approved_unanswerable"] == 1


def test_admin_only(env):
    taro = make_client("taro", "user")
    for method, path in (("get", "/api/eval/status"), ("get", "/api/eval/cases"), ("post", "/api/eval/collect"),
                         ("post", "/api/eval/run"), ("get", "/api/eval/export.json")):
        assert getattr(taro, method)(path).status_code == 403
        assert getattr(TestClient(app), method)(path).status_code == 401


def _approve_all(admin, n_ok, n_none=0):
    for i in range(n_ok):
        admin.post("/api/eval/cases", json={"question": f"経費の質問{i}", "expect": ["経理部"]})
    for i in range(n_none):
        admin.post("/api/eval/cases", json={"question": f"無関係{i}", "expect": []})


def test_run_sets_first_baseline_then_detects_regression(env, monkeypatch):
    monkeypatch.setattr(eval_run_service, "embed_query", lambda q: [1.0, 0.0])
    monkeypatch.setattr(eval_run_service, "embed_texts", lambda ts: [[1.0, 0.0] for _ in ts])
    admin = make_client("admin", "admin")
    assert admin.post("/api/eval/run").status_code == 400  # 評価データがない
    _approve_all(admin, 2)
    first = admin.post("/api/eval/run").json()
    assert first["regress"] == [] and first["answerable"] == 2
    assert any("基準値にしました" in n for n in first["notes"])
    st = admin.get("/api/eval/status").json()
    assert st["baseline"]["answerable"] == 2 and st["last"]["ran_at"]

    # 検索が壊れた(何も見つからない)状態にする → 基準値より悪化
    sent = []
    monkeypatch.setattr(review_notify_service, "_urls", lambda: {"Slack": "https://hooks.example/x"})
    monkeypatch.setattr(review_notify_service, "_post", lambda url, payload: sent.append(payload))
    monkeypatch.setattr(eval_run_service, "embed_query", lambda q: [0.0, 1.0])
    monkeypatch.setattr(get_settings(), "eval_run_tolerance", 0.05)
    bad = admin.post("/api/eval/run").json()
    assert bad["regress"] and bad["notified"] == ["Slack"] and len(sent) == 1
    assert "悪化" in sent[0]["text"]

    # 基準値を取り直すと、同じ結果では悪化しない
    assert admin.post("/api/eval/baseline").status_code == 200
    again = admin.post("/api/eval/run").json()
    assert again["regress"] == [] and len(sent) == 1


def test_auto_run_needs_enough_cases(env, monkeypatch):
    admin = make_client("admin", "admin")
    _approve_all(admin, 2)
    monkeypatch.setattr(get_settings(), "eval_run_min_cases", 5)
    with pytest.raises(eval_run_service.EvalRunError):
        eval_run_service.run(auto=True)


def test_cli_db_option_parsing():
    from app import eval_search
    assert eval_search._parse(["--db"])["db"] is True
    assert eval_search._parse(["x.json"])["path"] == "x.json"
    assert eval_search._parse(["x.json", "--db"]) is None
    assert eval_search._parse([]) is None
