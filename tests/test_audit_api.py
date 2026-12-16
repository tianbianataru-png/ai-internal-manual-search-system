import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import database, vector_store
from app.main import app
from app.services import audit_service, auth_service, manual_service
from tests.helpers import PASSWORD, make_client


@pytest.fixture()
def env(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", tmp_path / "t.db")
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(vector_store, "_client", None)
    monkeypatch.setattr(manual_service, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts])
    database.init_db()
    yield
    monkeypatch.setattr(vector_store, "_client", None)


def _logs(admin, **params):
    r = admin.get("/api/audit", params=params)
    assert r.status_code == 200
    return r.json()


def _actions(admin):
    return [x["action"] for x in reversed(_logs(admin))]  # 古い順


def test_login_logout_and_failure_are_logged(env):
    admin = make_client("admin", "admin")
    c = TestClient(app)
    c.post("/api/auth/login", json={"username": "taro", "password": "wrong-password"})
    auth_service.create_user("taro", PASSWORD, "user")
    c.post("/api/auth/login", json={"username": "taro", "password": PASSWORD})
    c.post("/api/auth/logout")

    by_action = {x["action"]: x for x in _logs(admin)}
    assert by_action["login_failed"]["username"] == "taro" and by_action["login_failed"]["detail"]
    assert by_action["login"]["ip"] != ""
    assert _actions(admin) == ["login", "login_failed", "login", "logout"]


def test_password_is_never_logged(env):
    admin = make_client("admin", "admin")
    TestClient(app).post("/api/auth/login", json={"username": "admin", "password": "secret-wrong-pw"})
    admin.post("/api/users", json={"username": "taro", "password": "secret-new-user-pw"})
    text = str(_logs(admin))
    assert "secret-wrong-pw" not in text and "secret-new-user-pw" not in text


def test_user_and_password_actions_logged(env):
    admin = make_client("admin", "admin")
    r = admin.post("/api/users", json={"username": "taro", "password": PASSWORD, "role": "user"})
    uid = r.json()["id"]
    admin.put(f"/api/users/{uid}/password", json={"password": "new-password-1"})
    admin.put("/api/users/9999/password", json={"password": "new-password-1"})  # 失敗は記録しない
    admin.delete(f"/api/users/{uid}")

    logs = {x["action"]: x for x in _logs(admin)}
    assert logs["user_create"]["detail"] == "taro(user)" and logs["user_create"]["username"] == "admin"
    assert logs["password_reset"]["detail"] == "taro"
    assert logs["user_delete"]["detail"] == "taro"  # 削除後もユーザー名が残る
    assert _actions(admin).count("password_reset") == 1


def test_own_password_change_logged(env):
    me = make_client("taro", "user")
    me.put("/api/auth/password", json={"current_password": "wrong-pass-1", "new_password": "brand-new-pass"})
    ok = me.put("/api/auth/password", json={"current_password": PASSWORD, "new_password": "brand-new-pass"})
    assert ok.status_code == 204
    admin = make_client("admin", "admin")
    changes = [x for x in _logs(admin) if x["action"] == "password_change"]
    assert len(changes) == 1 and changes[0]["username"] == "taro"


def test_manual_upload_and_delete_logged(env):
    admin = make_client("admin", "admin")
    r = admin.post("/api/manuals", files={"file": ("rule.txt", "有給休暇は人事部に申請します。".encode())})
    assert r.status_code == 201
    assert admin.delete(f"/api/manuals/{r.json()['id']}").status_code == 204
    logs = {x["action"]: x for x in _logs(admin)}
    assert logs["manual_upload"]["detail"] == "rule.txt"
    assert logs["manual_delete"]["detail"] == "rule.txt"


def test_audit_admin_only_filter_and_paging(env):
    taro = make_client("taro", "user")
    assert taro.get("/api/audit").status_code == 403
    assert TestClient(app).get("/api/audit").status_code == 401

    admin = make_client("admin", "admin")
    for i in range(5):
        admin.post("/api/users", json={"username": f"u{i}", "password": PASSWORD})
    assert len(_logs(admin, action="user_create")) == 5
    assert all(x["action"] == "login" for x in _logs(admin, action="login"))
    ids = [x["id"] for x in _logs(admin)]
    assert ids == sorted(ids, reverse=True)  # 新しい順
    assert [x["id"] for x in _logs(admin, limit=2, offset=1)] == ids[1:3]
    assert admin.get("/api/audit", params={"action": "hack"}).status_code == 400
    assert admin.get("/api/audit", params={"limit": 0}).status_code == 422


def test_logging_failure_does_not_break_operation(env, monkeypatch):
    admin = make_client("admin", "admin")

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(audit_service, "get_connection", boom)
    r = admin.post("/api/users", json={"username": "taro", "password": PASSWORD})
    assert r.status_code == 201  # ログが書けなくても本来の操作は成功する


def test_audit_csv_export(env):
    admin = make_client("admin", "admin")
    admin.post("/api/users", json={"username": "=cmd", "password": PASSWORD, "role": "user"})
    r = admin.get("/api/audit/export.csv")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert r.text.startswith("\ufeff日時,操作,ユーザー")
    assert "user_create" in r.text and "'=cmd" in r.text
    only = admin.get("/api/audit/export.csv", params={"action": "login"}).text
    assert "user_create" not in only
    assert admin.get("/api/audit/export.csv", params={"action": "bogus"}).status_code == 400


def test_audit_csv_admin_only(env):
    admin = make_client("admin", "admin")
    admin.post("/api/users", json={"username": "taro", "password": PASSWORD, "role": "user"})
    user = TestClient(app)
    user.post("/api/auth/login", json={"username": "taro", "password": PASSWORD})
    assert user.get("/api/audit/export.csv").status_code == 403


def test_ask_is_logged_with_user_and_sources(env, monkeypatch):
    from app.services import qa_service
    monkeypatch.setattr(qa_service, "_search", lambda *a, **k: ("有給はいつから?", [{"metadata": {"manual_id": 1, "filename": "rule.pdf", "page": 1}, "text": "有給は6か月後。"}], []))
    monkeypatch.setattr(qa_service, "_generate_answer", lambda *a, **k: "6か月後です[1]")
    admin = make_client("admin", "admin")
    taro = make_client("taro", "user")
    assert taro.post("/api/ask", json={"question": "有給はいつから?"}).status_code == 200
    log = _logs(admin, action="ask")[0]
    assert log["username"] == "taro" and "有給はいつから?" in log["detail"] and "[web]" in log["detail"]


def test_ask_question_text_can_be_omitted(env, monkeypatch):
    from app.services import qa_service
    monkeypatch.setattr(get_settings(), "audit_log_questions", False)
    monkeypatch.setattr(qa_service, "_search", lambda *a, **k: ("秘密の質問", [], []))
    admin = make_client("admin", "admin")
    assert admin.post("/api/ask", json={"question": "秘密の質問"}).status_code == 200
    detail = _logs(admin, action="ask")[0]["detail"]
    assert "秘密の質問" not in detail and "出典なし" in detail


def test_manual_view_and_version_download_logged(env):
    admin = make_client("admin", "admin")
    taro = make_client("taro", "user")
    m = admin.post("/api/manuals", files={"file": ("rule.txt", "有給休暇は人事部に申請します。".encode())}).json()
    assert taro.get(f"/api/manuals/{m['id']}/file").status_code == 200
    assert taro.get(f"/api/manuals/{m['id']}/file", headers={"Range": "bytes=10-"}).status_code in (200, 206)  # 続き読み込みは記録しない
    admin.put(f"/api/manuals/{m['id']}", files={"file": ("rule.txt", "改訂版です。".encode())})  # 古い版(版1)ができる
    assert admin.get(f"/api/manuals/{m['id']}/versions/1/file").status_code == 200
    views = _logs(admin, action="manual_view")
    assert len(views) == 1 and views[0]["username"] == "taro" and views[0]["detail"] == "rule.txt"
    assert _logs(admin, action="manual_version_download")[0]["detail"] == "rule.txt(版1)"
    assert admin.get("/api/manuals/999/file").status_code == 404
    assert len(_logs(admin, action="manual_view")) == 1  # 失敗は記録しない


def test_filter_by_user_keyword_and_date(env):
    admin = make_client("admin", "admin")
    admin.post("/api/users", json={"username": "hanako", "password": PASSWORD})
    admin.post("/api/users", json={"username": "jiro", "password": PASSWORD})
    assert TestClient(app).post("/api/auth/login", json={"username": "hanako", "password": PASSWORD}).status_code == 200
    assert {x["username"] for x in _logs(admin, username="hana")} == {"hanako"}  # 操作した人で絞り込む(部分一致)
    assert len(_logs(admin, action="login", username="hana")) == 1
    assert len(_logs(admin, action="user_create", keyword="jiro")) == 1
    assert _logs(admin, keyword="%") == []  # ワイルドカードは文字として扱う
    today = _logs(admin)[0]["created_at"][:10]
    assert len(_logs(admin, date_from=today, date_to=today)) == len(_logs(admin))
    assert _logs(admin, date_from="2999-01-01") == []
    assert _logs(admin, date_to="2000-01-01") == []
    assert admin.get("/api/audit", params={"date_from": "2026/01/01"}).status_code == 400
    assert admin.get("/api/audit", params={"date_from": "2026-02-01", "date_to": "2026-01-01"}).status_code == 400
    csv_text = admin.get("/api/audit/export.csv", params={"username": "hana"}).text
    assert "hanako" in csv_text and "jiro" not in csv_text and "user_create" not in csv_text


def test_verify_detects_edit_delete_and_insert(env):
    admin = make_client("admin", "admin")
    for i in range(4):
        admin.post("/api/users", json={"username": f"u{i}", "password": PASSWORD})
    r = admin.get("/api/audit/verify").json()
    assert r["ok"] is True and r["checked"] >= 5 and r["legacy"] == 0
    ids = [x["id"] for x in reversed(_logs(admin))]

    def tamper(sql, *params):
        with database.get_connection() as c:
            c.execute(sql, params)

    tamper("UPDATE audit_log SET detail = 'x' WHERE id = ?", ids[2])  # 書き換え
    assert admin.get("/api/audit/verify").json() == {"ok": False, "checked": 2, "legacy": 0, "broken_id": ids[2]}
    tamper("UPDATE audit_log SET detail = (SELECT detail FROM audit_log WHERE id = ?) WHERE id = ?", ids[1], ids[2])  # 戻したつもり
    # (内容が元と違うままなので、検証は失敗のまま)
    assert admin.get("/api/audit/verify").json()["ok"] is False


def test_verify_detects_deleted_row_and_unhashed_insert(env):
    admin = make_client("admin", "admin")
    for i in range(3):
        admin.post("/api/users", json={"username": f"u{i}", "password": PASSWORD})
    ids = [x["id"] for x in reversed(_logs(admin))]
    with database.get_connection() as c:
        c.execute("DELETE FROM audit_log WHERE id = ?", (ids[2],))
    assert admin.get("/api/audit/verify").json()["broken_id"] == ids[3]
    with database.get_connection() as c:
        c.execute("INSERT INTO audit_log(username, action, detail) VALUES ('x','login','')")  # ハッシュなしの挿入
        c.execute("DELETE FROM audit_log WHERE id = ?", (ids[3],))
    assert admin.get("/api/audit/verify").json()["ok"] is False


def test_legacy_rows_without_hash_are_skipped_then_chain_continues(env):
    with database.get_connection() as c:
        c.execute("INSERT INTO audit_log(username, action, detail) VALUES ('old','login','')")  # 導入前の行
    admin = make_client("admin", "admin")
    r = admin.get("/api/audit/verify").json()
    assert r["ok"] is True and r["legacy"] == 1 and r["checked"] >= 1


def test_hmac_key_changes_hash_and_verify_requires_same_key(env, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_hmac_key", "secret-1")
    admin = make_client("admin", "admin")
    assert admin.get("/api/audit/verify").json()["ok"] is True
    monkeypatch.setattr(get_settings(), "audit_hmac_key", "secret-2")
    assert admin.get("/api/audit/verify").json()["ok"] is False


def test_verify_admin_only(env):
    taro = make_client("taro", "user")
    assert taro.get("/api/audit/verify").status_code == 403


def test_manual_draft_action_is_filterable(env):
    admin = make_client("admin", "admin")
    assert admin.get("/api/audit", params={"action": "manual_draft"}).status_code == 200
