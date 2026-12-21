"""FAQ(定型回答)。管理者が「この質問にはこの回答」と登録しておくと、近い質問が来たときAIを使わずその回答を返す。

- 質問と言い換えをベクトル化して持ち、質問とのコサイン距離が FAQ_MAX_DISTANCE 以内なら一致とみなす(一番近いもの)。
- 無効のFAQ・見られない部署のFAQは使わない。部署のルールはマニュアルと同じ(部署なしは全員、付ければその部署と管理者だけ)。
- 一致の判定はFAQを登録した管理者の責任なので、回答には「FAQ」の出典を付けて、AIの回答と区別できるようにする。
"""
import json
import sqlite3
import unicodedata

import numpy as np

from app.config import get_settings
from app.db.database import get_connection
from app.services import department_service
from app.services.embedding import embed_query, embed_texts

MAX_QUESTION = 500
MAX_ANSWER = 3000
MAX_VARIANTS = 5
FAQ_SOURCE_NAME = "FAQ(よくある質問)"


class FaqError(Exception):
    """利用者に見せてよいエラー。status_code は HTTP の応答コード。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _clean(question: str, answer: str, variants: list[str]) -> tuple[str, str, list[str]]:
    q, a = (question or "").strip(), (answer or "").strip()
    if not q or len(q) > MAX_QUESTION:
        raise FaqError(f"質問は1〜{MAX_QUESTION}文字で入力してください。")
    if not a or len(a) > MAX_ANSWER:
        raise FaqError(f"回答は1〜{MAX_ANSWER}文字で入力してください。")
    vs: list[str] = []
    for v in variants or []:
        v = (v or "").strip()
        if not v or v == q or v in vs:
            continue
        if len(v) > MAX_QUESTION:
            raise FaqError(f"言い換えは{MAX_QUESTION}文字以内で入力してください。")
        vs.append(v)
    if len(vs) > MAX_VARIANTS:
        raise FaqError(f"言い換えは{MAX_VARIANTS}個までです。")
    return q, a, vs


def _row(r: sqlite3.Row) -> dict:
    return {"id": r["id"], "question": r["question"], "variants": json.loads(r["variants"]), "answer": r["answer"],
            "enabled": bool(r["enabled"]), "hit_count": r["hit_count"], "last_hit_at": r["last_hit_at"],
            "created_at": r["created_at"], "updated_at": r["updated_at"]}


def _attach_departments(faqs: list[dict]) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT fd.faq_id, d.id, d.name FROM faq_departments fd JOIN departments d ON d.id = fd.department_id"
            " ORDER BY d.name COLLATE NOCASE").fetchall()
    by: dict[int, list[dict]] = {}
    for r in rows:
        by.setdefault(r["faq_id"], []).append({"id": r["id"], "name": r["name"]})
    for f in faqs:
        f["departments"] = by.get(f["id"], [])
    return faqs


def list_faqs() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM faqs ORDER BY id DESC").fetchall()
    return _attach_departments([_row(r) for r in rows])


def _get(faq_id: int) -> dict:
    with get_connection() as conn:
        r = conn.execute("SELECT * FROM faqs WHERE id=?", (faq_id,)).fetchone()
    if r is None:
        raise FaqError("FAQが見つかりません。", 404)
    return _attach_departments([_row(r)])[0]


def _set_departments(conn: sqlite3.Connection, faq_id: int, ids: list[int]) -> None:
    conn.execute("DELETE FROM faq_departments WHERE faq_id=?", (faq_id,))
    conn.executemany("INSERT INTO faq_departments(faq_id, department_id) VALUES (?,?)", [(faq_id, d) for d in ids])


def create_faq(question: str, answer: str, variants: list[str], department_ids: list[int], user_id: int) -> dict:
    """FAQを登録する。ベクトル化に失敗したら登録しない(EmbeddingError)。"""
    q, a, vs = _clean(question, answer, variants)
    ids = _check_departments(department_ids)
    vectors = embed_texts([q, *vs])
    with get_connection() as conn:
        fid = conn.execute(
            "INSERT INTO faqs(question, variants, answer, embeddings, created_by) VALUES (?,?,?,?,?)",
            (q, json.dumps(vs, ensure_ascii=False), a, json.dumps(vectors), user_id)).lastrowid
        _set_departments(conn, fid, ids)
    return _get(fid)


def update_faq(faq_id: int, question: str, answer: str, variants: list[str], department_ids: list[int]) -> dict:
    """FAQを変更する。質問・言い換えが変わったときだけ、ベクトル化し直す。"""
    q, a, vs = _clean(question, answer, variants)
    ids = _check_departments(department_ids)
    old = _get(faq_id)
    vectors = None
    if q != old["question"] or vs != old["variants"]:
        vectors = embed_texts([q, *vs])
    with get_connection() as conn:
        conn.execute("UPDATE faqs SET question=?, variants=?, answer=?, updated_at=datetime('now','localtime') WHERE id=?",
                     (q, json.dumps(vs, ensure_ascii=False), a, faq_id))
        if vectors is not None:
            conn.execute("UPDATE faqs SET embeddings=? WHERE id=?", (json.dumps(vectors), faq_id))
        _set_departments(conn, faq_id, ids)
    return _get(faq_id)


def _check_departments(ids: list[int]) -> list[int]:
    try:
        return department_service.check_ids(ids)
    except department_service.DepartmentError as e:
        raise FaqError(str(e), e.status_code)


def set_enabled(faq_id: int, enabled: bool) -> str:
    with get_connection() as conn:
        r = conn.execute("SELECT question FROM faqs WHERE id=?", (faq_id,)).fetchone()
        if r is None:
            raise FaqError("FAQが見つかりません。", 404)
        conn.execute("UPDATE faqs SET enabled=? WHERE id=?", (1 if enabled else 0, faq_id))
    return r["question"]


def delete_faq(faq_id: int) -> str:
    with get_connection() as conn:
        r = conn.execute("SELECT question FROM faqs WHERE id=?", (faq_id,)).fetchone()
        if r is None:
            raise FaqError("FAQが見つかりません。", 404)
        conn.execute("DELETE FROM faqs WHERE id=?", (faq_id,))
    return r["question"]


def _distances(query_vec: list[float], rows: list[sqlite3.Row]) -> list[tuple[float, sqlite3.Row]]:
    """各FAQについて、質問・言い換えのうち一番近いもののコサイン距離を求める(近い順)。"""
    q = np.asarray(query_vec, dtype=np.float64)
    qn = np.linalg.norm(q)
    out = []
    for r in rows:
        vecs = np.asarray(json.loads(r["embeddings"]), dtype=np.float64)
        if vecs.ndim != 2 or vecs.shape[1] != q.shape[0] or not qn:
            continue  # ベクトルの次元が違う(Embeddingモデルを変えた後など)FAQは使わない
        norms = np.linalg.norm(vecs, axis=1) * qn
        norms[norms == 0] = np.inf
        out.append((float(1.0 - np.max(vecs @ q / norms)), r))
    out.sort(key=lambda x: x[0])
    return out


def _visible_rows(conn: sqlite3.Connection, user_id: int | None, only_enabled: bool) -> list[sqlite3.Row]:
    sql = "SELECT * FROM faqs f WHERE 1=1" + (" AND f.enabled=1" if only_enabled else "")
    params: list = []
    if user_id is not None and not department_service.is_admin(user_id):  # 管理者以外は部署で絞る
        sql += (" AND (NOT EXISTS (SELECT 1 FROM faq_departments fd WHERE fd.faq_id = f.id)"
                " OR EXISTS (SELECT 1 FROM faq_departments fd JOIN user_departments ud ON ud.department_id = fd.department_id"
                " WHERE fd.faq_id = f.id AND ud.user_id = ?))")
        params.append(user_id)
    return conn.execute(sql, params).fetchall()


def match(question: str, user_id: int) -> dict | None:
    """質問に一致するFAQ({id, question, answer})を返す。なければ None。使われた回数も記録する。
    有効で見られるFAQが1件もなければ、ベクトル化(料金)もしない。"""
    with get_connection() as conn:
        rows = _visible_rows(conn, user_id, only_enabled=True)
    if not rows:
        return None
    dists = _distances(embed_query(question), rows)
    if not dists or dists[0][0] > get_settings().faq_max_distance:
        return None
    best = dists[0][1]
    with get_connection() as conn:
        conn.execute("UPDATE faqs SET hit_count = hit_count + 1, last_hit_at = datetime('now','localtime') WHERE id=?",
                     (best["id"],))
    return {"id": best["id"], "question": best["question"], "answer": best["answer"]}


def test_match(question: str, limit: int = 5) -> list[dict]:
    """管理者向け。質問に近いFAQ(無効も含む)を距離つきで返す。今の設定で使われるかも示す。"""
    question = (question or "").strip()
    if not question:
        raise FaqError("質問を入力してください。")
    with get_connection() as conn:
        rows = _visible_rows(conn, None, only_enabled=False)
    threshold = get_settings().faq_max_distance
    return [{"id": r["id"], "question": r["question"], "enabled": bool(r["enabled"]), "distance": round(d, 4),
             "matches": bool(r["enabled"]) and d <= threshold}
            for d, r in _distances(embed_query(question), rows)[:limit]]


def _norm(text: str) -> str:
    """質問の同一判定用。全角半角・大文字小文字・空白の違いを同じとみなす。"""
    return " ".join(unicodedata.normalize("NFKC", text or "").lower().split())


def suggestions(min_count: int = 2, limit: int = 20) -> list[dict]:
    """管理者向け。FAQにするとよい質問の候補。AIが資料から答えた質問のうち、同じ質問が何度も聞かれているもの
    (聞かれた回数の多い順)。すでにFAQにある質問(言い換え含む)・「FAQにしない」と除外した質問・FAQで答えた質問・回答できなかった質問は除く。
    案の回答は、「役に立った」と評価された最新の回答、なければ未評価の最新の回答(「役に立たなかった」は使わない)。
    ベクトル化はしないので料金はかからない(同じ質問=表記ゆれを除いて同一、の判定)。
    {question, count, users, last_at, good, bad, answer, sources(資料名), history_id}。"""
    from app.services.qa_service import NOT_FOUND  # 循環import回避のため関数内で読み込む

    with get_connection() as conn:
        existing = {r["question_key"] for r in conn.execute("SELECT question_key FROM faq_dismissed")}  # 除外した質問
        for r in conn.execute("SELECT question, variants FROM faqs").fetchall():
            existing.add(_norm(r["question"]))
            existing.update(_norm(v) for v in json.loads(r["variants"]))
        rows = conn.execute(
            "SELECT id, question, answer, sources, rating, user_id, created_at FROM chat_history"
            " WHERE answer != ? AND sources != '[]' AND (approval_status IS NULL OR approval_status = 'approved')"
            " ORDER BY id DESC LIMIT 5000", (NOT_FOUND,)).fetchall()
    groups: dict[str, dict] = {}
    for r in rows:  # 新しい順
        try:
            srcs = [x for x in json.loads(r["sources"]) if isinstance(x, dict)]
        except ValueError:
            continue
        if any(x.get("manual_id") is None for x in srcs):  # FAQの回答
            continue
        key = _norm(r["question"])
        if not key or key in existing:
            continue
        g = groups.setdefault(key, {"question": r["question"], "count": 0, "_users": set(), "last_at": r["created_at"],
                                    "good": 0, "bad": 0, "_good": None, "_plain": None})
        g["count"] += 1
        g["_users"].add(r["user_id"])
        if r["rating"] == 1:
            g["good"] += 1
            g["_good"] = g["_good"] or (r, srcs)
        elif r["rating"] == -1:
            g["bad"] += 1
        else:
            g["_plain"] = g["_plain"] or (r, srcs)
    out = []
    for g in groups.values():
        pick = g["_good"] or g["_plain"]
        if g["count"] < min_count or pick is None:
            continue
        r, srcs = pick
        names = []
        for x in srcs:
            n = x.get("manual_name") or "不明"
            if n not in names:
                names.append(n)
        out.append({"question": g["question"], "count": g["count"], "users": len(g["_users"]), "last_at": g["last_at"],
                    "good": g["good"], "bad": g["bad"], "answer": r["answer"][:MAX_ANSWER], "sources": names,
                    "history_id": r["id"]})
    out.sort(key=lambda x: x["last_at"], reverse=True)
    out.sort(key=lambda x: (-x["count"], -x["users"]))
    return out[:limit]


def dismiss_suggestion(question: str, user_id: int) -> str:
    """候補の質問を「FAQにしない」として除外する(同じ質問は、以後候補に出ない)。"""
    q = (question or "").strip()
    key = _norm(q)
    if not key or len(q) > MAX_QUESTION:
        raise FaqError(f"質問は1〜{MAX_QUESTION}文字で指定してください。")
    with get_connection() as conn:
        conn.execute("INSERT OR IGNORE INTO faq_dismissed(question_key, question, dismissed_by) VALUES (?,?,?)",
                     (key, q, user_id))
    return q


def dismissed_suggestions() -> list[dict]:
    """除外した質問の一覧(新しい順)。{question, dismissed_at}。"""
    with get_connection() as conn:
        rows = conn.execute("SELECT question, dismissed_at FROM faq_dismissed ORDER BY rowid DESC").fetchall()
    return [dict(r) for r in rows]


def restore_suggestion(question: str) -> str:
    """除外を取り消す(また候補に出る)。"""
    q = (question or "").strip()
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM faq_dismissed WHERE question_key=?", (_norm(q),))
    if cur.rowcount == 0:
        raise FaqError("除外した質問が見つかりません。", 404)
    return q
