import pytest

from app.config import get_settings
from app.db import database, vector_store
from app.services import diff_service, manual_service
from tests.helpers import make_client
from tests.test_manual_update_api import _update, _upload, env  # noqa: F401


def _diff(client, mid, a, b):
    return client.get(f"/api/manuals/{mid}/diff", params={"from_version": a, "to_version": b})


def test_diff_between_versions(env):
    admin = make_client("admin", "admin")
    m = _upload(admin, content="共通の一文です。\n有給休暇は人事部に申請します。\n最後の一文です。")
    assert _update(admin, m["id"], content="共通の一文です。\n有給休暇は勤怠システムから申請します。\n最後の一文です。\n新しい一文です。").status_code == 200
    r = _diff(admin, m["id"], 1, 2)
    assert r.status_code == 200
    d = r.json()
    assert d["changed"] and d["added"] == 2 and d["removed"] == 1
    kinds = [x["kind"] for x in d["rows"]]
    assert "add" in kinds and "del" in kinds
    dele = next(x for x in d["rows"] if x["kind"] == "del")
    assert dele["text"] == "有給休暇は人事部に申請します。"
    assert any(s["changed"] for s in dele["segments"]) and any(not s["changed"] for s in dele["segments"])
    assert any(x["kind"] == "add" and x["text"] == "新しい一文です。" for x in d["rows"])


def test_diff_same_content(env):
    admin = make_client("admin", "admin")
    m = _upload(admin, content="同じ内容です。")
    _update(admin, m["id"], name="same.txt", content="同じ内容です。")
    d = _diff(admin, m["id"], 1, 2).json()
    assert d["changed"] is False and d["added"] == 0 and d["removed"] == 0


def test_diff_collapses_unchanged(env):
    admin = make_client("admin", "admin")
    lines = [f"行{i}です。" for i in range(30)]
    m = _upload(admin, content="\n".join(lines))
    lines[15] = "行15を変えました。"
    _update(admin, m["id"], content="\n".join(lines))
    rows = _diff(admin, m["id"], 1, 2).json()["rows"]
    assert sum(1 for x in rows if x["kind"] == "skip") == 2
    assert len(rows) < 12


def test_diff_errors_and_permission(env):
    admin = make_client("admin", "admin")
    m = _upload(admin)
    assert _diff(admin, m["id"], 1, 9).status_code == 404
    assert _diff(admin, 999, 1, 2).status_code == 404
    user = make_client("user1", "user")
    assert _diff(user, m["id"], 1, 1).status_code == 403
