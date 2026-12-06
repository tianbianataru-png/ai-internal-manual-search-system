"""部署(閲覧権限のグループ)。

ルール:
- 管理者は、すべてのマニュアルを見られる。
- マニュアルに部署が1つも付いていなければ、全員が見られる(これまで通り)。
- 部署が付いているマニュアルは、そのどれかの部署に所属するユーザーと管理者だけが見られる。
- 見られないマニュアルは、一覧・検索・回答の出典・ファイル取得のどれにも出ない(存在も分からないよう「見つかりません」と返す)。
"""
import sqlite3

from app.db.database import get_connection

MAX_NAME = 30


class DepartmentError(Exception):
    """利用者に見せてよいエラー。status_code は HTTP の応答コード。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _normalize(name: str | None) -> str:
    n = (name or "").strip()
    if not (1 <= len(n) <= MAX_NAME):
        raise DepartmentError(f"部署名は1〜{MAX_NAME}文字で入力してください。")
    return n


def list_departments() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT d.id, d.name,"
            " (SELECT COUNT(*) FROM user_departments ud WHERE ud.department_id = d.id) AS member_count,"
            " (SELECT COUNT(*) FROM manual_departments md WHERE md.department_id = d.id) AS manual_count,"
            " (SELECT COUNT(*) FROM faq_departments fd WHERE fd.department_id = d.id) AS faq_count"
            " FROM departments d ORDER BY d.name COLLATE NOCASE, d.id").fetchall()
    return [dict(r) for r in rows]


def create_department(name: str) -> dict:
    name = _normalize(name)
    try:
        with get_connection() as conn:
            did = conn.execute("INSERT INTO departments(name) VALUES (?)", (name,)).lastrowid
    except sqlite3.IntegrityError:
        raise DepartmentError("その部署名はすでに使われています。", 409)
    return {"id": did, "name": name, "member_count": 0, "manual_count": 0, "faq_count": 0}


def rename_department(department_id: int, name: str) -> tuple[str, str]:
    """部署名を変更する。戻り値は (変更前, 変更後)。"""
    name = _normalize(name)
    try:
        with get_connection() as conn:
            row = conn.execute("SELECT name FROM departments WHERE id=?", (department_id,)).fetchone()
            if row is None:
                raise DepartmentError("部署が見つかりません。", 404)
            conn.execute("UPDATE departments SET name=? WHERE id=?", (name, department_id))
    except sqlite3.IntegrityError:
        raise DepartmentError("その部署名はすでに使われています。", 409)
    return row["name"], name


def delete_department(department_id: int) -> str:
    """部署を削除する。マニュアルが付いている部署は消せない(消すと、そのマニュアルが全員に公開されてしまうため)。"""
    with get_connection() as conn:
        row = conn.execute("SELECT name FROM departments WHERE id=?", (department_id,)).fetchone()
        if row is None:
            raise DepartmentError("部署が見つかりません。", 404)
        n = conn.execute("SELECT COUNT(*) FROM manual_departments WHERE department_id=?", (department_id,)).fetchone()[0]
        f = conn.execute("SELECT COUNT(*) FROM faq_departments WHERE department_id=?", (department_id,)).fetchone()[0]
        if n or f:
            used = "・".join(x for x in (f"マニュアル{n}件" if n else "", f"FAQ{f}件" if f else "") if x)
            raise DepartmentError(
                f"この部署は{used}の閲覧範囲に使われています。先にその部署を外してください"
                "(部署を消すと、そのマニュアル・FAQが全員に公開されてしまうため)。", 409)
        conn.execute("DELETE FROM departments WHERE id=?", (department_id,))
    return row["name"]


def parse_ids(text: str | None) -> list[int]:
    """「1,3」のようなカンマ区切りの部署IDを数のリストにする(アップロード用)。"""
    out: list[int] = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise DepartmentError("部署の指定が正しくありません。")
        out.append(int(part))
    return list(dict.fromkeys(out))


def check_ids(department_ids: list[int]) -> list[int]:
    """全部が実在する部署か確認し、重複を除いたリストを返す。"""
    ids = list(dict.fromkeys(department_ids))
    if not ids:
        return ids
    with get_connection() as conn:
        found = {r["id"] for r in conn.execute(
            f"SELECT id FROM departments WHERE id IN ({','.join('?' * len(ids))})", ids)}
    if len(found) != len(ids):
        raise DepartmentError("存在しない部署が指定されています。", 404)
    return ids


def set_user_departments(user_id: int, department_ids: list[int]) -> tuple[str, list[str]]:
    """ユーザーの所属部署を丸ごと入れ替える。戻り値は (ユーザー名, 部署名のリスト)。"""
    ids = check_ids(department_ids)
    with get_connection() as conn:
        row = conn.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            raise DepartmentError("ユーザーが見つかりません。", 404)
        conn.execute("DELETE FROM user_departments WHERE user_id=?", (user_id,))
        conn.executemany("INSERT INTO user_departments(user_id, department_id) VALUES (?,?)", [(user_id, d) for d in ids])
        names = _names(conn, ids)
    return row["username"], names


def set_manual_departments(manual_id: int, department_ids: list[int]) -> tuple[str, list[str]]:
    """マニュアルの閲覧できる部署を丸ごと入れ替える(空なら全員に公開)。戻り値は (ファイル名, 部署名のリスト)。"""
    ids = check_ids(department_ids)
    with get_connection() as conn:
        row = conn.execute("SELECT filename FROM manuals WHERE id=?", (manual_id,)).fetchone()
        if row is None:
            raise DepartmentError("マニュアルが見つかりません。", 404)
        conn.execute("DELETE FROM manual_departments WHERE manual_id=?", (manual_id,))
        conn.executemany("INSERT INTO manual_departments(manual_id, department_id) VALUES (?,?)", [(manual_id, d) for d in ids])
        names = _names(conn, ids)
    return row["filename"], names


def _names(conn: sqlite3.Connection, ids: list[int]) -> list[str]:
    if not ids:
        return []
    rows = conn.execute(f"SELECT name FROM departments WHERE id IN ({','.join('?' * len(ids))}) ORDER BY name", ids)
    return [r["name"] for r in rows]


def of_user(user_id: int) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT d.id, d.name FROM user_departments ud JOIN departments d ON d.id = ud.department_id"
            " WHERE ud.user_id=? ORDER BY d.name COLLATE NOCASE", (user_id,)).fetchall()
    return [dict(r) for r in rows]


def attach_to_users(users: list[dict]) -> list[dict]:
    """各ユーザーの dict に departments を付ける。"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT ud.user_id, d.id, d.name FROM user_departments ud JOIN departments d ON d.id = ud.department_id"
            " ORDER BY d.name COLLATE NOCASE").fetchall()
    by: dict[int, list[dict]] = {}
    for r in rows:
        by.setdefault(r["user_id"], []).append({"id": r["id"], "name": r["name"]})
    for u in users:
        u["departments"] = by.get(u["id"], [])
    return users


def attach_to_manuals(manuals: list[dict]) -> list[dict]:
    """各マニュアルの dict に departments(閲覧できる部署。空なら全員に公開)を付ける。"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT md.manual_id, d.id, d.name FROM manual_departments md JOIN departments d ON d.id = md.department_id"
            " ORDER BY d.name COLLATE NOCASE").fetchall()
    by: dict[int, list[dict]] = {}
    for r in rows:
        by.setdefault(r["manual_id"], []).append({"id": r["id"], "name": r["name"]})
    for m in manuals:
        m["departments"] = by.get(m["id"], [])
    return manuals


_VISIBLE_SQL = (
    "NOT EXISTS (SELECT 1 FROM manual_departments md WHERE md.manual_id = m.id)"
    " OR EXISTS (SELECT 1 FROM manual_departments md JOIN user_departments ud ON ud.department_id = md.department_id"
    " WHERE md.manual_id = m.id AND ud.user_id = ?)"
)


def _is_admin(conn: sqlite3.Connection, user_id: int) -> bool:
    row = conn.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
    return bool(row and row["role"] == "admin")


def is_admin(user_id: int) -> bool:
    with get_connection() as conn:
        return _is_admin(conn, user_id)


def accessible_manual_ids(user_id: int) -> list[int] | None:
    """そのユーザーが見られるマニュアルIDのリスト。管理者は制限なし(None)。
    ユーザーが見つからない場合は、全員公開のマニュアルだけになる(安全側)。"""
    with get_connection() as conn:
        if _is_admin(conn, user_id):
            return None
        rows = conn.execute(f"SELECT m.id FROM manuals m WHERE {_VISIBLE_SQL}", (user_id,)).fetchall()
    return [r["id"] for r in rows]


def can_access(user_id: int, manual_id: int) -> bool:
    ids = accessible_manual_ids(user_id)
    return ids is None or manual_id in ids
