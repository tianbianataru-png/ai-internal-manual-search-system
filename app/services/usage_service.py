"""OpenAI APIの使用量(トークン数)を記録し、料金の目安を集計する。

料金は「記録したトークン数 × .env の単価」で計算した概算です(請求額そのものではありません)。
記録に失敗しても、質問・登録の処理は止めません。
"""
import logging

from app.config import get_settings
from app.db.database import get_connection

log = logging.getLogger(__name__)

KINDS = ("chat", "embedding", "ocr")
KIND_LABELS = {"chat": "回答の生成", "embedding": "ベクトル化(登録・検索)", "ocr": "画像の文字の読み取り(OCR)"}


def record(kind: str, model: str, input_tokens: int = 0, output_tokens: int = 0) -> None:
    """API呼び出し1回分の使用量を記録する(失敗しても例外は出さない)。"""
    try:
        with get_connection() as conn:
            conn.execute(
                "INSERT INTO api_usage(kind, model, input_tokens, output_tokens) VALUES (?,?,?,?)",
                (kind, model or "", max(0, int(input_tokens or 0)), max(0, int(output_tokens or 0))),
            )
    except Exception:  # 記録の失敗で本来の処理を止めない
        log.exception("API使用量の記録に失敗しました")


def record_from_response(kind: str, model: str, usage) -> None:
    """OpenAIの応答の usage(prompt_tokens/completion_tokens/total_tokens)から記録する。usage が無ければ何もしない。"""
    if usage is None:
        return
    inp = getattr(usage, "prompt_tokens", None)
    if inp is None:
        inp = getattr(usage, "total_tokens", 0)  # embeddings は prompt_tokens と total_tokens のみ
    record(kind, model, inp or 0, getattr(usage, "completion_tokens", 0) or 0)


def _prices(kind: str) -> tuple[float, float]:
    """(入力, 出力) の単価(米ドル/100万トークン)。"""
    s = get_settings()
    if kind == "embedding":
        return s.price_embedding, 0.0
    if kind == "ocr":
        return (s.price_ocr_input if s.price_ocr_input >= 0 else s.price_chat_input,
                s.price_ocr_output if s.price_ocr_output >= 0 else s.price_chat_output)
    return s.price_chat_input, s.price_chat_output


def cost_usd(kind: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = _prices(kind)
    return (input_tokens * pin + output_tokens * pout) / 1_000_000


def _summarize(rows) -> dict:
    """kind ごとの行(kind, calls, input_tokens, output_tokens)から、種類別と合計を作る。"""
    s = get_settings()
    by_kind = {k: {"kind": k, "label": KIND_LABELS[k], "calls": 0, "input_tokens": 0, "output_tokens": 0} for k in KINDS}
    for r in rows:
        if r["kind"] in by_kind:
            by_kind[r["kind"]].update(calls=r["calls"], input_tokens=r["input_tokens"], output_tokens=r["output_tokens"])
    total_usd = 0.0
    for d in by_kind.values():
        d["cost_usd"] = cost_usd(d["kind"], d["input_tokens"], d["output_tokens"])
        d["cost_jpy"] = round(d["cost_usd"] * s.usd_jpy)
        total_usd += d["cost_usd"]
    return {"by_kind": list(by_kind.values()), "cost_usd": total_usd, "cost_jpy": round(total_usd * s.usd_jpy)}


_GROUP = "SELECT kind, COUNT(*) AS calls, SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens FROM api_usage"


def summary(months: int = 6) -> dict:
    """管理者向け。今月・累計の料金の目安(種類別)と、月ごとの推移(新しい月が先)。"""
    s = get_settings()
    with get_connection() as conn:
        this_month = conn.execute(f"{_GROUP} WHERE strftime('%Y-%m', created_at) = strftime('%Y-%m', 'now', 'localtime') GROUP BY kind").fetchall()
        overall = conn.execute(f"{_GROUP} GROUP BY kind").fetchall()
        monthly_rows = conn.execute(
            "SELECT strftime('%Y-%m', created_at) AS month, kind, COUNT(*) AS calls, "
            "SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens FROM api_usage "
            "GROUP BY month, kind ORDER BY month DESC"
        ).fetchall()
        day = conn.execute("SELECT CAST(strftime('%d', 'now', 'localtime') AS INTEGER) AS d, "
                           "CAST(strftime('%d', 'now', 'localtime', 'start of month', '+1 month', '-1 day') AS INTEGER) AS n").fetchone()
    months_map: dict[str, list] = {}
    for r in monthly_rows:
        months_map.setdefault(r["month"], []).append(r)
    monthly = []
    for m in list(months_map)[:months]:
        t = _summarize(months_map[m])
        monthly.append({"month": m, "cost_usd": t["cost_usd"], "cost_jpy": t["cost_jpy"],
                        "calls": sum(r["calls"] for r in months_map[m])})
    cur = _summarize(this_month)
    # 月末までの見込み: 今月の経過日数で日割りして伸ばす(月の初めは大きくぶれるので目安)
    projected = round(cur["cost_jpy"] / day["d"] * day["n"]) if day["d"] else 0
    budget = s.monthly_budget_jpy
    return {
        "this_month": cur,
        "overall": _summarize(overall),
        "monthly": monthly,
        "projected_jpy": projected,
        "budget_jpy": budget,
        "over_budget": bool(budget and cur["cost_jpy"] >= budget),
        "may_exceed_budget": bool(budget and projected >= budget),
        "usd_jpy": s.usd_jpy,
    }
