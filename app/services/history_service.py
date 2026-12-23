"""質問履歴の一覧・詳細・削除。履歴は質問した本人(user_id)のものだけを扱う。"""
import json

from app.db.database import get_connection
from app.services import approval_service, escalation_service


class HistoryError(Exception):
    """利用者に見せてよいエラー。status_code は HTTP の応答コード。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


RATINGS = {"good": 1, "bad": -1}
_RATING_NAMES = {1: "good", -1: "bad"}


def _rating_name(value) -> str | None:
    return _RATING_NAMES.get(value)


def _load_sources(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def list_history(user_id: int, limit: int = 50, offset: int = 0,
                 keyword: str | None = None, rating: str | None = None) -> list[dict]:
    """新しい順。keyword は質問・回答の部分一致、rating は good / bad / none(未評価)で絞り込む。"""
    where, params = ["user_id = ?"], [user_id]
    keyword = (keyword or "").strip()
    if keyword:
        esc = keyword.replace("!", "!!").replace("%", "!%").replace("_", "!_")  # LIKEのワイルドカードを文字として扱う
        where.append(f"(question LIKE ? ESCAPE '!' OR (answer LIKE ? ESCAPE '!' AND {approval_service.VISIBLE_SQL}))")
        params += [f"%{esc}%", f"%{esc}%"]
    if rating:
        if rating == "none":
            where.append("rating IS NULL")
        elif rating in RATINGS:
            where.append("rating = ?")
            params.append(RATINGS[rating])
        else:
            raise HistoryError("評価の指定が正しくありません。", 400)
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, question, answer, sources, rating, created_at, approval_status, approval_comment FROM chat_history "
            f"WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    escalations = escalation_service.states(user_id)
    out = []
    for r in rows:
        answer, sources = approval_service.mask(r["approval_status"], r["approval_comment"], r["answer"], _load_sources(r["sources"]))
        out.append({
            "id": r["id"],
            "question": r["question"],
            "answer": answer,
            "source_count": len(sources),
            "rating": _rating_name(r["rating"]),
            "created_at": r["created_at"],
            "approval_status": r["approval_status"],
            "escalation_status": escalations.get(r["id"], {}).get("status"),
            "escalation_unread": escalations.get(r["id"], {}).get("unread", False),
        })
    return out


def get_history(history_id: int, user_id: int) -> dict:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, question, answer, sources, rating, created_at, approval_status, approval_comment FROM chat_history "
            "WHERE id = ? AND user_id = ?",
            (history_id, user_id),
        ).fetchone()
    if row is None:
        raise HistoryError("履歴が見つかりません。", 404)
    answer, sources = approval_service.mask(row["approval_status"], row["approval_comment"], row["answer"], _load_sources(row["sources"]))
    return {
        "id": row["id"],
        "question": row["question"],
        "answer": answer,
        "sources": sources,
        "rating": _rating_name(row["rating"]),
        "created_at": row["created_at"],
        "approval_status": row["approval_status"],
        "escalations": escalation_service.for_history(history_id, user_id),
    }


def delete_history(history_id: int, user_id: int) -> None:
    with get_connection() as conn:
        cur = conn.execute(
            "DELETE FROM chat_history WHERE id = ? AND user_id = ?", (history_id, user_id)
        )
        if cur.rowcount == 0:
            raise HistoryError("履歴が見つかりません。", 404)


def set_rating(history_id: int, user_id: int, rating: str | None) -> None:
    """回答の評価をつける。rating が None なら評価を取り消す。評価できるのは質問した本人だけ。"""
    if rating is not None and rating not in RATINGS:
        raise HistoryError("評価が正しくありません。")
    with get_connection() as conn:
        held = conn.execute("SELECT approval_status FROM chat_history WHERE id = ? AND user_id = ?", (history_id, user_id)).fetchone()
        if held and held["approval_status"] in ("pending", "rejected"):
            raise HistoryError("担当者の確認が済んでいない回答は、評価できません。", 409)
        cur = conn.execute(
            "UPDATE chat_history SET rating = ? WHERE id = ? AND user_id = ?",
            (RATINGS.get(rating), history_id, user_id),
        )
        if cur.rowcount == 0:
            raise HistoryError("履歴が見つかりません。", 404)
    if rating == "good":  # 「役に立った」の回答は、検索精度の評価データの候補にする
        from app.services import eval_case_service
        eval_case_service.collect_safely(history_id)


def _bad_item(row) -> dict:
    """「役に立たなかった」一覧の1件。出典は同じ資料・ページの重複を除いた表示名にする。"""
    names = []
    for s in _load_sources(row["sources"]):
        if not isinstance(s, dict):
            continue
        label = s.get("manual_name") or "不明"
        if s.get("page") is not None:
            label += f" p.{s['page']}"
        if label not in names:
            names.append(label)
    item = {k: row[k] for k in ("id", "question", "answer", "created_at", "username")}
    item["sources"] = names
    return item


def feedback_summary(bad_limit: int = 30) -> dict:
    """管理者向けの集計。全ユーザー分の評価の件数と、「役に立たなかった」回答の新しい順の一覧。"""
    with get_connection() as conn:
        counts = conn.execute(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(rating = 1), 0) AS good,"
            " COALESCE(SUM(rating = -1), 0) AS bad FROM chat_history"
        ).fetchone()
        bad_rows = conn.execute(
            "SELECT h.id, h.question, h.answer, h.created_at, h.sources, u.username FROM chat_history h "
            "JOIN users u ON u.id = h.user_id WHERE h.rating = -1 ORDER BY h.id DESC LIMIT ?",
            (bad_limit,),
        ).fetchall()
        rated_rows = conn.execute("SELECT sources, rating FROM chat_history WHERE rating IS NOT NULL").fetchall()
    total, good, bad = counts["total"], counts["good"], counts["bad"]
    return {
        "total": total,
        "good": good,
        "bad": bad,
        "unrated": total - good - bad,
        "recent_bad": [_bad_item(r) for r in bad_rows],
        "by_manual": _by_manual(rated_rows),
    }


def unanswered(limit: int = 50) -> dict:
    """管理者向け。資料が見つからず回答できなかった質問(全ユーザー分・新しい順)と、その件数。
    マニュアルの不足を見つける手がかりにする。"""
    from app.services.qa_service import NOT_FOUND  # 循環import回避のため関数内で読み込む

    with get_connection() as conn:
        total = conn.execute("SELECT COUNT(*) FROM chat_history WHERE answer = ?", (NOT_FOUND,)).fetchone()[0]
        rows = conn.execute(
            "SELECT h.id, h.question, h.created_at, u.username FROM chat_history h "
            "JOIN users u ON u.id = h.user_id WHERE h.answer = ? ORDER BY h.id DESC LIMIT ?",
            (NOT_FOUND, limit),
        ).fetchall()
    return {"total": total, "items": [dict(r) for r in rows]}


def _question_key(question: str) -> str:
    """同じ質問とみなすための表記ゆれの吸収(全角半角・大文字小文字・空白)。"""
    import unicodedata
    return " ".join(unicodedata.normalize("NFKC", question).lower().split())


def resolve_unanswered(question: str, user_id: int) -> str:
    """回答できなかった質問を「対応済み」にする。これ以後にまた回答できなかったときは、自動で一覧に戻る。"""
    q = (question or "").strip()
    key = _question_key(q)
    if not key or len(q) > 500:
        raise HistoryError("質問は1〜500文字で指定してください。")
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO unanswered_resolved(question_key, question, resolved_by) VALUES (?,?,?) "
            "ON CONFLICT(question_key) DO UPDATE SET question=excluded.question, resolved_by=excluded.resolved_by, "
            "resolved_at=datetime('now','localtime')", (key, q, user_id))
    return q


def resolved_unanswered() -> list[dict]:
    """対応済みにした質問の一覧(新しい順)。{question, resolved_at}。"""
    with get_connection() as conn:
        rows = conn.execute("SELECT question, resolved_at FROM unanswered_resolved ORDER BY resolved_at DESC, rowid DESC").fetchall()
    return [dict(r) for r in rows]


def restore_unanswered(question: str) -> str:
    """「対応済み」を取り消す(また一覧に出る)。"""
    q = (question or "").strip()
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM unanswered_resolved WHERE question_key=?", (_question_key(q),))
    if cur.rowcount == 0:
        raise HistoryError("対応済みの質問が見つかりません。", 404)
    return q


def unanswered_grouped(limit: int = 100) -> list[dict]:
    """管理者向け。回答できなかった質問を、同じ質問(全角半角・大文字小文字・空白の違いは同じとみなす)ごとにまとめ、
    聞かれた回数の多い順に返す。何度も聞かれているのに答えられていない質問=優先して補う内容。
    {question(最後に聞かれた表記), count, users(聞いた人の数), last_at}。"""
    from app.services.qa_service import NOT_FOUND  # 循環import回避のため関数内で読み込む

    with get_connection() as conn:
        rows = conn.execute(
            "SELECT question, user_id, created_at FROM chat_history WHERE answer = ? ORDER BY id DESC LIMIT 5000",
            (NOT_FOUND,),
        ).fetchall()
        resolved = {r["question_key"]: r["resolved_at"] for r in conn.execute("SELECT question_key, resolved_at FROM unanswered_resolved")}
    groups: dict[str, dict] = {}
    for r in rows:  # 新しい順なので、最初に見た表記・日時が「最後に聞かれたもの」
        key = _question_key(r["question"])
        if key in resolved and r["created_at"] <= resolved[key]:  # 対応済みにする前の分は数えない(あとから聞かれた分は数える)
            continue
        g = groups.setdefault(key, {"question": r["question"], "count": 0, "_users": set(), "last_at": r["created_at"]})
        g["count"] += 1
        g["_users"].add(r["user_id"])
    result = [
        {"question": g["question"], "count": g["count"], "users": len(g["_users"]), "last_at": g["last_at"]}
        for g in groups.values()
    ]
    result.sort(key=lambda x: x["last_at"], reverse=True)  # 同数なら新しい方を先に(次の安定ソートで順序が保たれる)
    result.sort(key=lambda x: (-x["count"], -x["users"]))
    return result[:limit]


def usage(days: int = 14) -> dict:
    """管理者向けの利用状況。質問数(全体・直近7日/30日)、直近30日の利用者数・回答できなかった数、日別、質問の多いユーザー。"""
    from app.services.qa_service import NOT_FOUND  # 循環import回避のため関数内で読み込む

    with get_connection() as conn:
        c = conn.execute(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(date(created_at) >= date('now','localtime','-6 days')), 0) AS last7,"
            " COALESCE(SUM(date(created_at) >= date('now','localtime','-29 days')), 0) AS last30,"
            " COUNT(DISTINCT CASE WHEN date(created_at) >= date('now','localtime','-29 days') THEN user_id END) AS users30,"
            " COALESCE(SUM(answer = ? AND date(created_at) >= date('now','localtime','-29 days')), 0) AS un30"
            " FROM chat_history",
            (NOT_FOUND,),
        ).fetchone()
        per_day = {
            r["d"]: r["n"]
            for r in conn.execute(
                "SELECT date(created_at) AS d, COUNT(*) AS n FROM chat_history "
                "WHERE date(created_at) >= date('now','localtime',?) GROUP BY d",
                (f"-{days - 1} days",),
            )
        }
        top = conn.execute(
            "SELECT u.username, COUNT(*) AS count FROM chat_history h JOIN users u ON u.id = h.user_id "
            "WHERE date(h.created_at) >= date('now','localtime','-29 days') "
            "GROUP BY h.user_id ORDER BY count DESC, u.username LIMIT 5"
        ).fetchall()
        dates = list(conn.execute(
            "SELECT " + ",".join(f"date('now','localtime','-{i} days')" for i in range(days - 1, -1, -1))
        ).fetchone())
    return {
        "total": c["total"], "last7": c["last7"], "last30": c["last30"],
        "active_users30": c["users30"], "unanswered30": c["un30"],
        "daily": [{"date": d, "count": per_day.get(d, 0)} for d in dates],
        "top_users": [dict(r) for r in top],
    }


def manual_usage() -> list[dict]:
    """管理者向け。登録中の全マニュアルが、回答の出典にされた回数(累計・直近30日・最後の日時)。
    1つの回答が同じマニュアルを複数回引用していても1回と数える。使われていないマニュアルも0件で出し、
    見直しの候補が分かるよう、直近30日の少ない順に並べる。"""
    with get_connection() as conn:
        manuals = conn.execute("SELECT id, filename, category FROM manuals").fetchall()
        rows = conn.execute(
            "SELECT sources, created_at, date(created_at) >= date('now','localtime','-29 days') AS recent "
            "FROM chat_history WHERE sources != '[]'"
        ).fetchall()
    stats = {m["id"]: {"total": 0, "last30": 0, "last": None} for m in manuals}
    for r in rows:
        ids = {s.get("manual_id") for s in _load_sources(r["sources"]) if isinstance(s, dict)}
        for mid in ids & stats.keys():
            st = stats[mid]
            st["total"] += 1
            st["last30"] += 1 if r["recent"] else 0
            if st["last"] is None or r["created_at"] > st["last"]:
                st["last"] = r["created_at"]
    result = [
        {"manual_id": m["id"], "manual_name": m["filename"], "category": m["category"] or "",
         "total": stats[m["id"]]["total"], "last30": stats[m["id"]]["last30"],
         "last_cited_at": stats[m["id"]]["last"]}
        for m in manuals
    ]
    result.sort(key=lambda x: (x["last30"], x["total"], x["manual_name"]))
    return result


NO_SOURCE_LABEL = "(出典なし・資料が見つからなかった回答)"


def _by_manual(rated_rows) -> list[dict]:
    """評価された回答を、出典にしたマニュアル別に数える。1つの回答が複数マニュアルを引用していれば、それぞれに数える。
    「役に立たなかった」の割合が高い順(同率は件数の多い順)に並べる。"""
    stats: dict[str, dict] = {}
    for r in rated_rows:
        names = {s.get("manual_name", "不明") for s in _load_sources(r["sources"]) if isinstance(s, dict)}
        for name in names or {NO_SOURCE_LABEL}:
            st = stats.setdefault(name, {"manual_name": name, "good": 0, "bad": 0})
            st["good" if r["rating"] == 1 else "bad"] += 1
    result = list(stats.values())
    result.sort(key=lambda x: (-x["bad"] / (x["good"] + x["bad"]), -x["bad"], x["manual_name"]))
    return result
