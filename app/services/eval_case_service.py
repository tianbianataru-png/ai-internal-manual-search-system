"""検索精度の評価データ(評価セット)の自動蓄積と管理。

「役に立った」と評価された回答から、評価の候補(質問 + 正解に含まれるべき文言)を自動で作る。
文言は、回答の根拠としてハイライトされた出典の文から取り出す(AIは使わない)。
管理者が内容を確認して「採用」したものだけが、評価(定期チェック・python -m app.eval_search --db)に使われる。
"""
import json
import re

from app.db import vector_store
from app.db.database import get_connection
from app.services import history_service, search_service

STATUSES = ("candidate", "approved", "rejected")
MIN_PHRASE = 5  # 文言の最小の長さ(短いと偶然どこにでも一致する)
MAX_PHRASE = 24  # 文言の最大の長さ(チャンクの区切りが変わっても残りやすい長さ)
MAX_EXPECT = 5
_DELIM = re.compile(r"[、。,.;:：；（）()「」『』\[\]\s!?！？]+")


class EvalCaseError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _clean_expect(expect: list[str]) -> list[str]:
    out = []
    for e in expect:
        e = (e or "").strip()
        if e and e not in out:
            out.append(e)
    return out


def pick_phrase(sentence: str) -> str | None:
    """文から、評価に使う文言(区切りを含まない、いちばん長い部分。長すぎるときは先頭から切る)を選ぶ。"""
    sentence = re.sub(r"\[\d+\]", "", sentence)
    best = max((p for p in _DELIM.split(sentence) if p), key=len, default="")
    best = best[:MAX_PHRASE]
    return best if len(best) >= MIN_PHRASE else None


def extract_from_sources(sources: list[dict]) -> dict | None:
    """回答の出典から、評価の元になる {expect, manual_id, manual_name, context} を作る。作れなければ None。
    根拠としてハイライトされた文がある出典のうち、先頭のものを使う(FAQ回答など、出典が資料でないものは対象外)。"""
    for s in sources:
        if not isinstance(s, dict) or s.get("manual_id") is None:
            continue
        text = s.get("text") or ""
        for start, end in s.get("highlights") or []:
            sentence = text[start:end].strip()
            phrase = pick_phrase(sentence)
            if phrase and phrase in text:
                return {"expect": [phrase], "manual_id": s["manual_id"],
                        "manual_name": s.get("manual_name") or "", "context": sentence[:300]}
    return None


def _insert(conn, question: str, expect: list[str], origin: str, status: str, history_id=None,
            manual_id=None, manual_name="", context="") -> bool:
    cur = conn.execute(
        "INSERT OR IGNORE INTO eval_cases(question, question_key, expect, manual_id, manual_name, context, origin, status, history_id, decided_at) "
        "VALUES (?,?,?,?,?,?,?,?,?, CASE WHEN ? = 'candidate' THEN NULL ELSE datetime('now','localtime') END)",
        (question, history_service._question_key(question), json.dumps(expect, ensure_ascii=False),
         manual_id, manual_name, context, origin, status, history_id, status),
    )
    return cur.rowcount > 0


def collect(history_id: int | None = None) -> int:
    """「役に立った」の回答から評価の候補を作る(同じ質問は1件だけ・すでに採用/不採用にした質問は作り直さない)。
    history_id を指定するとその回答だけ、省略すると評価済みの回答すべてを調べる。追加した件数を返す。"""
    sql = "SELECT id, question, sources FROM chat_history WHERE rating = 1"
    params: tuple = ()
    if history_id is not None:
        sql += " AND id = ?"
        params = (history_id,)
    added = 0
    with get_connection() as conn:
        rows = conn.execute(sql + " ORDER BY id DESC", params).fetchall()
        for r in rows:
            found = extract_from_sources(history_service._load_sources(r["sources"]))
            if not found:
                continue
            added += _insert(conn, r["question"].strip(), found["expect"], "rating", "candidate", r["id"],
                             found["manual_id"], found["manual_name"], found["context"])
    return added


def collect_safely(history_id: int) -> None:
    """評価をつけた直後に呼ぶ。失敗しても、評価そのものは止めない。"""
    try:
        collect(history_id)
    except Exception:  # noqa: BLE001
        pass


def _item(r) -> dict:
    d = dict(r)
    d["expect"] = json.loads(d["expect"])
    return d


def list_cases(status: str | None = None) -> list[dict]:
    if status is not None and status not in STATUSES:
        raise EvalCaseError("状態の指定が正しくありません。")
    where, params = ("WHERE status = ?", (status,)) if status else ("", ())
    with get_connection() as conn:
        rows = conn.execute(f"SELECT * FROM eval_cases {where} ORDER BY id DESC", params).fetchall()
    return [_item(r) for r in rows]


def counts() -> dict:
    with get_connection() as conn:
        rows = conn.execute("SELECT status, expect = '[]' AS empty, COUNT(*) AS n FROM eval_cases GROUP BY status, empty").fetchall()
    out = {"candidate": 0, "approved": 0, "rejected": 0, "approved_unanswerable": 0}
    for r in rows:
        out[r["status"]] += r["n"]
        if r["status"] == "approved" and r["empty"]:
            out["approved_unanswerable"] += r["n"]
    return out


def _get(case_id: int) -> dict:
    with get_connection() as conn:
        r = conn.execute("SELECT * FROM eval_cases WHERE id = ?", (case_id,)).fetchone()
    if r is None:
        raise EvalCaseError("評価データが見つかりません。", 404)
    return _item(r)


def _in_index(expect: list[str]) -> bool:
    """expect の文言を全部含むチャンクが、今の検索データにあるか。"""
    if not expect:
        return True
    for c in vector_store.get_all():
        text = search_service._normalize(c["text"])
        if all(search_service._normalize(e) in text for e in expect):
            return True
    return False


def approve(case_id: int, expect: list[str] | None = None) -> dict:
    """評価に使う(採用)。expect を渡すと書き換える。答えがある質問は、その文言が今のマニュアルにあることを確かめる。"""
    case = _get(case_id)
    new = _clean_expect(expect) if expect is not None else case["expect"]
    if len(new) > MAX_EXPECT or any(len(e) > 100 for e in new):
        raise EvalCaseError(f"文言は{MAX_EXPECT}個まで・1つ100文字までです。")
    if new and not _in_index(new):
        raise EvalCaseError("この文言を全部含む資料の文章が、今のマニュアルに見つかりません。文言を直してください。")
    with get_connection() as conn:
        conn.execute("UPDATE eval_cases SET status='approved', expect=?, decided_at=datetime('now','localtime') WHERE id=?",
                     (json.dumps(new, ensure_ascii=False), case_id))
    return _get(case_id)


def set_status(case_id: int, status: str) -> dict:
    if status not in ("candidate", "rejected"):
        raise EvalCaseError("状態が正しくありません。")
    _get(case_id)
    with get_connection() as conn:
        conn.execute("UPDATE eval_cases SET status=?, decided_at=datetime('now','localtime') WHERE id=?", (status, case_id))
    return _get(case_id)


def delete(case_id: int) -> None:
    _get(case_id)
    with get_connection() as conn:
        conn.execute("DELETE FROM eval_cases WHERE id=?", (case_id,))


def add_manual(question: str, expect: list[str]) -> dict:
    """管理者が自分で追加する(すぐ採用)。expect が空なら「資料にない質問」(何も返らなければ正解)。"""
    question = (question or "").strip()
    if not question or len(question) > 500:
        raise EvalCaseError("質問は1〜500文字で入力してください。")
    expect = _clean_expect(expect)
    if len(expect) > MAX_EXPECT or any(len(e) > 100 for e in expect):
        raise EvalCaseError(f"文言は{MAX_EXPECT}個まで・1つ100文字までです。")
    if expect and not _in_index(expect):
        raise EvalCaseError("この文言を全部含む資料の文章が、今のマニュアルに見つかりません。文言を直してください。")
    with get_connection() as conn:
        if not _insert(conn, question, expect, "manual", "approved"):
            raise EvalCaseError("同じ質問がすでに登録されています。", 409)
        row = conn.execute("SELECT * FROM eval_cases WHERE question_key = ?", (history_service._question_key(question),)).fetchone()
    return _item(row)


def approved_cases() -> list[dict]:
    """評価に使う形(search_eval.load_cases と同じ)の、採用した評価データ。"""
    return [{"question": c["question"], "expect": c["expect"]} for c in reversed(list_cases("approved"))]
