import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import manual_service, qa_service
from tests.helpers import make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    monkeypatch.setattr(qa_service, "embed_query", lambda q: [1.0, 0.0])
    monkeypatch.setattr(qa_service, "_generate_answer", lambda q, hits, client=None, history=None: "答え[1]")
    database.init_db()
    yield tmp_path
    monkeypatch.setattr(vector_store, "_client", None)


def _upload(admin, name, dept_ids=""):
    r = admin.post("/api/manuals", files={"file": (name, f"{name}の本文です。".encode())}, data={"department_ids": dept_ids})
    assert r.status_code == 201, r.text
    return r.json()


def _dept(admin, name):
    r = admin.post("/api/departments", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _join(admin, user_name, dept_ids):
    uid = next(u["id"] for u in admin.get("/api/users").json() if u["username"] == user_name)
    assert admin.put(f"/api/users/{uid}/departments", json={"department_ids": dept_ids}).status_code == 204


def _setup(env):
    """経理だけが見られる acc.txt と、全員が見られる pub.txt。経理の花子と、人事の太郎。"""
    admin = make_client("admin", "admin")
    acc, hr = _dept(admin, "経理"), _dept(admin, "人事")
    m_acc = _upload(admin, "acc.txt", str(acc))
    m_pub = _upload(admin, "pub.txt")
    hanako, taro = make_client("hanako", "user"), make_client("taro", "user")
    _join(admin, "hanako", [acc])
    _join(admin, "taro", [hr])
    return admin, hanako, taro, m_acc, m_pub, acc, hr


def test_list_manuals_filtered_by_department(env):
    admin, hanako, taro, m_acc, m_pub, acc, _ = _setup(env)
    assert {m["filename"] for m in admin.get("/api/manuals").json()} == {"acc.txt", "pub.txt"}
    assert {m["filename"] for m in hanako.get("/api/manuals").json()} == {"acc.txt", "pub.txt"}
    assert {m["filename"] for m in taro.get("/api/manuals").json()} == {"pub.txt"}
    shown = {m["filename"]: m["departments"] for m in admin.get("/api/manuals").json()}
    assert shown["acc.txt"] == [{"id": acc, "name": "経理"}] and shown["pub.txt"] == []


def test_ask_only_searches_accessible_manuals(env):
    admin, hanako, taro, m_acc, m_pub, *_ = _setup(env)
    names = lambda c, **kw: {s["manual_name"] for s in c.post("/api/ask", json={"question": "本文", **kw}).json()["sources"]}
    # 答えの [1] は検索結果の先頭だけを引用するので、見られる資料の数で確かめる
    hits_taro = qa_service._search("本文", None, None, None, user_id=_uid(admin, "taro"))[1]
    hits_hanako = qa_service._search("本文", None, None, None, user_id=_uid(admin, "hanako"))[1]
    hits_admin = qa_service._search("本文", None, None, None, user_id=_uid(admin, "admin"))[1]
    assert {h["metadata"]["filename"] for h in hits_taro} == {"pub.txt"}
    assert {h["metadata"]["filename"] for h in hits_hanako} == {"acc.txt", "pub.txt"}
    assert {h["metadata"]["filename"] for h in hits_admin} == {"acc.txt", "pub.txt"}
    assert names(taro) <= {"pub.txt"}


def test_ask_for_forbidden_manual_finds_nothing(env):
    admin, hanako, taro, m_acc, *_ = _setup(env)
    body = taro.post("/api/ask", json={"question": "本文", "manual_id": m_acc["id"]}).json()
    assert body["answer"] == qa_service.NOT_FOUND and body["sources"] == [] and body["related"] == []


def test_file_download_is_protected(env):
    admin, hanako, taro, m_acc, m_pub, *_ = _setup(env)
    assert hanako.get(f"/api/manuals/{m_acc['id']}/file").status_code == 200
    assert admin.get(f"/api/manuals/{m_acc['id']}/file").status_code == 200
    assert taro.get(f"/api/manuals/{m_acc['id']}/file").status_code == 404
    assert taro.get(f"/api/manuals/{m_pub['id']}/file").status_code == 200


def test_changing_departments_takes_effect(env):
    admin, hanako, taro, m_acc, m_pub, acc, hr = _setup(env)
    assert admin.put(f"/api/manuals/{m_pub['id']}/departments", json={"department_ids": [hr]}).status_code == 204
    assert "pub.txt" in {m["filename"] for m in taro.get("/api/manuals").json()}
    assert "pub.txt" not in {m["filename"] for m in hanako.get("/api/manuals").json()}
    # 外せば全員に戻る
    assert admin.put(f"/api/manuals/{m_pub['id']}/departments", json={"department_ids": []}).status_code == 204
    assert "pub.txt" in {m["filename"] for m in hanako.get("/api/manuals").json()}
    assert admin.put(f"/api/manuals/{m_pub['id']}/departments", json={"department_ids": [999]}).status_code == 404
    assert admin.put("/api/manuals/999/departments", json={"department_ids": []}).status_code == 404


def test_update_keeps_departments(env):
    admin, hanako, taro, m_acc, *_ = _setup(env)
    r = admin.put(f"/api/manuals/{m_acc['id']}", files={"file": ("acc2.txt", "新しい本文".encode())})
    assert r.status_code == 200 and [d["name"] for d in r.json()["departments"]] == ["経理"]
    assert "acc2.txt" not in {m["filename"] for m in taro.get("/api/manuals").json()}


def test_upload_with_unknown_department_rejected_before_processing(env):
    admin = make_client("admin", "admin")
    r = admin.post("/api/manuals", files={"file": ("a.txt", "本文".encode())}, data={"department_ids": "999"})
    assert r.status_code == 404
    r = admin.post("/api/manuals", files={"file": ("a.txt", "本文".encode())}, data={"department_ids": "abc"})
    assert r.status_code == 400
    assert admin.get("/api/manuals").json() == []


def test_delete_department_blocked_while_in_use(env):
    admin, hanako, taro, m_acc, m_pub, acc, hr = _setup(env)
    r = admin.delete(f"/api/departments/{acc}")
    assert r.status_code == 409 and "公開" in r.json()["detail"]
    assert "acc.txt" not in {m["filename"] for m in taro.get("/api/manuals").json()}  # 公開されていない
    assert admin.delete(f"/api/departments/{hr}").status_code == 204  # マニュアルが付いていなければ消せる
    assert [d["name"] for d in admin.get("/api/departments").json()] == ["経理"]


def test_department_crud_and_counts(env):
    admin, hanako, taro, m_acc, m_pub, acc, hr = _setup(env)
    d = {x["name"]: x for x in admin.get("/api/departments").json()}
    assert d["経理"]["member_count"] == 1 and d["経理"]["manual_count"] == 1 and d["人事"]["manual_count"] == 0
    assert admin.post("/api/departments", json={"name": "経理"}).status_code == 409
    assert admin.post("/api/departments", json={"name": "  "}).status_code == 400
    assert admin.put(f"/api/departments/{acc}", json={"name": "財務"}).status_code == 204
    assert admin.put(f"/api/departments/{acc}", json={"name": "人事"}).status_code == 409
    assert admin.put("/api/departments/999", json={"name": "x"}).status_code == 404
    assert admin.delete("/api/departments/999").status_code == 404
    users = {u["username"]: u["departments"] for u in admin.get("/api/users").json()}
    assert users["hanako"] == [{"id": acc, "name": "財務"}]
    assert hanako.get("/api/auth/me").json()["departments"] == [{"id": acc, "name": "財務"}]


def test_admin_only(env):
    admin, hanako, taro, m_acc, m_pub, acc, hr = _setup(env)
    assert hanako.get("/api/departments").status_code == 403
    assert hanako.post("/api/departments", json={"name": "x"}).status_code == 403
    assert hanako.put(f"/api/manuals/{m_acc['id']}/departments", json={"department_ids": []}).status_code == 403
    uid = _uid(admin, "taro")
    assert hanako.put(f"/api/users/{uid}/departments", json={"department_ids": [acc]}).status_code == 403


def test_removed_user_cascade_and_unknown_user(env):
    admin, hanako, taro, m_acc, m_pub, acc, hr = _setup(env)
    uid = _uid(admin, "hanako")
    assert admin.put(f"/api/users/{uid}/departments", json={"department_ids": [acc, 999]}).status_code == 404
    assert admin.delete(f"/api/users/{uid}").status_code == 204
    assert next(d for d in admin.get("/api/departments").json() if d["id"] == acc)["member_count"] == 0
    from app.services import department_service
    ids = department_service.accessible_manual_ids(9999)  # 存在しないユーザーは、全員公開のものだけ
    assert ids == [m_pub["id"]]


def _uid(admin, name):
    return next(u["id"] for u in admin.get("/api/users").json() if u["username"] == name)
