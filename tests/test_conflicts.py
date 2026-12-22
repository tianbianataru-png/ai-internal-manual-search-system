import json
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import conflict_service, manual_service
from tests.helpers import make_client

# 文章ごとにベクトルを決める(30文字以上にして、短文の除外に引っかからないようにする)
LEAVE5 = "年次有給休暇は入社6か月後に付与され、1年間に5日まで取得することができる。"
LEAVE5_COPY = "年次有給休暇は入社6か月後に付与され、1年間に5日まで取得することができる。"
LEAVE10 = "年次有給休暇は入社6か月後に付与され、1年間に10日まで取得することができる。"
TRAVEL = "出張の旅費は、出発の3営業日前までに経費システムで事前申請しなければならない。"
VECS = {LEAVE5: [1.0, 0.0, 0.0], LEAVE10: [0.9, 0.436, 0.0], TRAVEL: [0.0, 0.0, 1.0]}  # LEAVE5〜LEAVE10 の類似度は約0.90


class FakeClient:
    def __init__(self, verdicts=None, error=None, content=None):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self._verdicts, self._error, self._content = verdicts, error, content

    def _create(self, **kw):
        self.calls.append(kw)
        if self._error:
            raise self._error
        content = self._content or json.dumps({"results": self._verdicts})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=None)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(s, "openai_api_key", "")
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [VECS[t.split("\n", 1)[-1].strip()] if t.split("\n", 1)[-1].strip() in VECS else VECS[t.strip()] for t in texts])
    database.init_db()
    yield
    monkeypatch.setattr(vector_store, "_client", None)


def _upload(admin, name, text):
    r = admin.post("/api/manuals", files={"file": (name, text.encode())})
    assert r.status_code in (200, 201), r.text
    return r.json()


def _scan(admin, client, monkeypatch):
    monkeypatch.setattr(conflict_service, "OpenAI", lambda **kw: client)
    monkeypatch.setattr(get_settings(), "openai_api_key", "sk-test")
    r = admin.post("/api/conflicts/scan")
    assert r.status_code == 200, r.text
    return r.json()


def test_permissions(env):
    make_client("admin", "admin")
    user = make_client("user1", "user")
    for method, path in (("get", "/api/conflicts"), ("get", "/api/conflicts/count"), ("post", "/api/conflicts/scan"),
                         ("post", "/api/conflicts/1/dismiss"), ("post", "/api/conflicts/1/reopen")):
        assert getattr(user, method)(path).status_code == 403


def test_duplicates_found_without_ai(env):
    admin = make_client("admin", "admin")
    a = _upload(admin, "rule_a.txt", LEAVE5)
    b = _upload(admin, "rule_b.txt", LEAVE5_COPY)
    _upload(admin, "travel.txt", TRAVEL)
    res = admin.post("/api/conflicts/scan").json()  # APIキーなし=重複だけ
    assert res["duplicates"] == 1 and res["judged"] == 0
    items = admin.get("/api/conflicts").json()
    assert len(items) == 1 and items[0]["kind"] == "duplicate"
    assert {items[0]["manual_a"]["id"], items[0]["manual_b"]["id"]} == {a["id"], b["id"]}
    assert items[0]["matches"] == 1 and items[0]["overlap"] == 1.0
    assert admin.get("/api/conflicts/count").json()["open"] == 1


def test_conflict_judged_by_ai(env, monkeypatch):
    admin = make_client("admin", "admin")
    _upload(admin, "rule_a.txt", LEAVE5)
    _upload(admin, "rule_b.txt", LEAVE10)
    c = FakeClient([{"verdict": "conflict", "reason": "有給休暇の日数が5日と10日で食い違う"}])
    res = _scan(admin, c, monkeypatch)
    assert res["new_conflicts"] == 1 and res["duplicates"] == 0 and len(c.calls) == 1
    item = admin.get("/api/conflicts?kind=conflict").json()[0]
    assert "5日と10日" in item["reason"] and item["samples"][0]["a"] and item["samples"][0]["b"]
    # 同じ組は再判定しない(料金がかからない)
    c2 = FakeClient([])
    res = _scan(admin, c2, monkeypatch)
    assert c2.calls == [] and res["judged"] == 0
    assert len(admin.get("/api/conflicts").json()) == 1


def test_consistent_is_remembered_but_hidden(env, monkeypatch):
    admin = make_client("admin", "admin")
    _upload(admin, "rule_a.txt", LEAVE5)
    _upload(admin, "rule_b.txt", LEAVE10)
    c = FakeClient([{"verdict": "consistent", "reason": ""}])
    _scan(admin, c, monkeypatch)
    assert admin.get("/api/conflicts?status=all").json() == []
    c2 = FakeClient([])
    _scan(admin, c2, monkeypatch)
    assert c2.calls == []


@pytest.mark.parametrize("kw", [{"error": RuntimeError("boom")}, {"content": "not json"}, {"content": '{"results": []}'},
                                {"content": '{"results": [{"verdict": "maybe"}]}'}])
def test_ai_failure_is_retried_next_time(env, monkeypatch, kw):
    admin = make_client("admin", "admin")
    _upload(admin, "rule_a.txt", LEAVE5)
    _upload(admin, "rule_b.txt", LEAVE10)
    res = _scan(admin, FakeClient(**kw), monkeypatch)
    assert res["judged"] == 0 and res["unjudged"] == 1 and "失敗" in res["note"]
    assert admin.get("/api/conflicts").json() == []
    res = _scan(admin, FakeClient([{"verdict": "conflict", "reason": "x"}]), monkeypatch)  # 次の検査でやり直す
    assert res["new_conflicts"] == 1


def test_max_judge_limit(env, monkeypatch):
    admin = make_client("admin", "admin")
    monkeypatch.setattr(get_settings(), "conflict_max_judge", 0)
    _upload(admin, "rule_a.txt", LEAVE5)
    _upload(admin, "rule_b.txt", LEAVE10)
    c = FakeClient([])
    res = _scan(admin, c, monkeypatch)
    assert c.calls == [] and res["unjudged"] == 1


def test_dismiss_reopen_and_auto_resolve(env, monkeypatch):
    admin = make_client("admin", "admin")
    _upload(admin, "rule_a.txt", LEAVE5)
    b = _upload(admin, "rule_b.txt", LEAVE5_COPY)
    admin.post("/api/conflicts/scan")
    item = admin.get("/api/conflicts").json()[0]
    assert admin.post(f"/api/conflicts/{item['id']}/dismiss", json={"comment": "意図した重複"}).status_code == 200
    assert admin.get("/api/conflicts").json() == []
    d = admin.get("/api/conflicts?status=dismissed").json()[0]
    assert d["comment"] == "意図した重複" and d["decided_by"] == "admin"
    admin.post("/api/conflicts/scan")  # 問題なしにしたものは、変化がなければ未対応に戻らない
    assert admin.get("/api/conflicts").json() == []
    assert admin.post(f"/api/conflicts/{item['id']}/reopen").status_code == 200
    assert len(admin.get("/api/conflicts").json()) == 1
    # 片方を消したら、項目ごとなくなる(外部キーの連動削除)
    assert admin.delete(f"/api/manuals/{b['id']}").status_code == 204
    assert admin.get("/api/conflicts?status=all").json() == []
    assert admin.post("/api/conflicts/999/dismiss").status_code == 404


def test_fixed_manual_resolves_item(env, monkeypatch):
    admin = make_client("admin", "admin")
    _upload(admin, "rule_a.txt", LEAVE5)
    b = _upload(admin, "rule_b.txt", LEAVE5_COPY)
    admin.post("/api/conflicts/scan")
    assert len(admin.get("/api/conflicts").json()) == 1
    r = admin.put(f"/api/manuals/{b['id']}", files={"file": ("rule_b.txt", TRAVEL.encode())})
    assert r.status_code == 200, r.text
    res = admin.post("/api/conflicts/scan").json()
    assert res["resolved"] == 1
    assert admin.get("/api/conflicts").json() == []
    assert len(admin.get("/api/conflicts?status=resolved").json()) == 1


def test_same_manual_is_not_compared_and_short_text_ignored(env):
    admin = make_client("admin", "admin")
    _upload(admin, "only.txt", LEAVE5)
    res = admin.post("/api/conflicts/scan").json()
    assert res["duplicates"] == 0 and res["candidates"] == 0


def test_find_pairs_unit():
    import numpy as np
    chunks = [{"manual_id": 1, "vec": np.array([1.0, 0.0])}, {"manual_id": 2, "vec": np.array([1.0, 0.0])},
              {"manual_id": 2, "vec": np.array([1.0, 0.0])}, {"manual_id": 3, "vec": np.array([0.0, 1.0])}]
    pairs = conflict_service.find_pairs(chunks, 0.9)
    assert sorted((i, j) for i, j, _ in pairs) == [(0, 1), (0, 2)]  # 同じマニュアル(1,2)の組は除く


def test_bad_filters(env):
    admin = make_client("admin", "admin")
    assert admin.get("/api/conflicts?status=zzz").status_code == 400
    assert admin.get("/api/conflicts?kind=zzz").status_code == 400


def test_no_api_key_with_candidates_reports_note(env):
    admin = make_client("admin", "admin")
    _upload(admin, "rule_a.txt", LEAVE5)
    _upload(admin, "rule_b.txt", LEAVE10)
    res = admin.post("/api/conflicts/scan").json()
    assert res["judged"] == 0 and res["unjudged"] == 1 and "APIキー" in res["note"]
