"""検索精度の定期チェック。採用した評価データで検索精度を測り、基準値より悪化していたらSlack/Teamsに知らせる。

基準値は管理者が「今回の結果を基準値にする」で決める(最初の実行では、基準値がなければ自動で今回の結果を基準値にする)。
結果と基準値はDB(app_state)に残すので、再起動しても続く。1つのプロセスで動かす前提。
"""
import json
import logging
import threading
from datetime import datetime, timedelta

from app.config import get_settings
from app.db.database import get_connection
from app.services import audit_service, eval_case_service, review_notify_service, search_eval, slack_service
from app.services.embedding import EmbeddingError, embed_query, embed_texts
from app.services.qa_service import MAX_DISTANCE

log = logging.getLogger(__name__)

LAST_KEY = "eval_run_last"          # 直近の実行結果(JSON)
BASELINE_KEY = "eval_run_baseline"  # 基準値(JSON)
CHECK_INTERVAL_SECONDS = 3600
MAX_LISTED = 10
_lock = threading.Lock()


class EvalRunError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _get(key: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT value FROM app_state WHERE key=?", (key,)).fetchone()
    try:
        return json.loads(row["value"]) if row else None
    except ValueError:
        return None


def _set(key: str, value: dict) -> None:
    with get_connection() as conn:
        conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value, ensure_ascii=False)))


def status() -> dict:
    s = get_settings()
    base, last = _get(BASELINE_KEY), _get(LAST_KEY)
    return {
        "auto_enabled": s.eval_run_enabled,
        "interval_days": s.eval_run_interval_days,
        "min_cases": s.eval_run_min_cases,
        "tolerance": s.eval_run_tolerance,
        "notify_channels": list(review_notify_service._urls()),
        "counts": eval_case_service.counts(),
        "baseline": {"saved_at": base["saved_at"], "answerable": base["data"]["answerable"], "unanswerable": base["data"]["unanswerable"]} if base else None,
        "last": last,
    }


def _summary(scores: list[search_eval.Score]) -> list[dict]:
    """現在の設定の方式だけの要約(画面表示用)。"""
    out = []
    for sc in scores:
        out.append({"name": sc.name.strip(), "hit_rate": sc.hit_rate, "top1_rate": sc.top1_rate, "mrr": sc.mrr,
                    "fp_rate": sc.fp_rate if sc.unanswerable else None})
    return out


def run(now: datetime | None = None, auto: bool = False) -> dict:
    """評価を実行して結果を保存し、悪化していれば通知する。auto=True は定期実行(少なすぎる評価データでは何もしない)。"""
    now = now or datetime.now()
    s = get_settings()
    cases = eval_case_service.approved_cases()
    answerable = sum(1 for c in cases if c["expect"])
    if not answerable:
        raise EvalRunError("採用した「答えがある」評価データがありません。")
    if auto and answerable < s.eval_run_min_cases:
        raise EvalRunError(f"採用した評価データが少なすぎます({answerable}件 < {s.eval_run_min_cases}件)。")
    if not _lock.acquire(blocking=False):
        raise EvalRunError("すでに実行中です。", 409)
    try:
        try:
            scores = search_eval.evaluate(cases, embed_query, distances=(MAX_DISTANCE,), rerank=s.rerank_enabled,
                                          expand=s.query_expansion_enabled, embed_many=embed_texts)
        except EmbeddingError as e:
            raise EvalRunError(f"評価を実行できませんでした: {e}", 502)
        base = _get(BASELINE_KEY)
        new_data = search_eval.baseline_from_scores(scores)
        regress, notes = [], []
        if base is None:  # 最初の実行は、今回の結果を基準値にする
            _set(BASELINE_KEY, {"saved_at": now.strftime("%Y-%m-%d %H:%M"), "data": new_data})
            notes.append("基準値がなかったので、今回の結果を基準値にしました。")
        else:
            regress, notes = search_eval.compare_baseline(scores, base["data"], s.eval_run_tolerance)
        best = next((x for x in scores if x.name.startswith("ハイブリッド")), scores[0])
        result = {
            "ran_at": now.strftime("%Y-%m-%d %H:%M"), "auto": auto, "answerable": scores[0].answerable,
            "unanswerable": scores[0].unanswerable, "scores": _summary(scores), "regress": regress, "notes": notes,
            "misses": best.misses[:50], "data": new_data, "notified": [],
        }
        if regress:
            result["notified"] = _notify(regress, best.misses)
        _set(LAST_KEY, result)
    finally:
        _lock.release()
    audit_service.record("eval_run", username="システム" if auto else "管理者(手動)",
                         detail=f"答えがある{result['answerable']}件・{'悪化あり' if regress else '悪化なし'}")
    return result


def set_baseline() -> dict:
    """直近の実行結果を基準値にする。"""
    last = _get(LAST_KEY)
    if not last:
        raise EvalRunError("まだ評価を実行していません。先に実行してください。")
    saved = {"saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "data": last["data"]}
    _set(BASELINE_KEY, saved)
    return saved


def _notify(regress: list[str], misses: list[str]) -> list[str]:
    """悪化をSlack/Teamsに知らせる(送れたチャンネル名を返す)。通知先がなければ何もしない。"""
    urls = review_notify_service._urls()
    title = f"検索精度が基準値より悪化しています({len(regress)}項目)"
    lines = list(regress)
    if misses:
        lines.append(f"正解が見つからなかった質問 {len(misses)}件(例: {'、'.join(misses[:3])})")
    sent = []
    for channel, url in urls.items():
        if not url.lower().startswith("https://"):
            continue
        try:
            if channel == "Slack":
                esc = slack_service._escape
                payload = {"text": "\n".join([f":chart_with_downwards_trend: *{esc(title)}*", *(f"• {esc(x)}" for x in lines)])}
            else:
                payload = review_notify_service._teams_payload(title, lines)
            review_notify_service._post(url, payload)
            sent.append(channel)
        except Exception as e:  # noqa: BLE001  URLには秘密が含まれるので出さない
            log.warning("検索精度の通知に失敗(%s): %s", channel, type(e).__name__)
    return sent


# ---- 定期実行 ----
_stop = threading.Event()
_thread: threading.Thread | None = None


def _due(now: datetime) -> bool:
    last = _get(LAST_KEY)  # 手動で実行した場合も、直近の実行日時から間隔を数える
    if not last:
        return True
    try:
        return now - datetime.strptime(last["ran_at"], "%Y-%m-%d %H:%M") >= timedelta(days=max(1, get_settings().eval_run_interval_days))
    except (KeyError, ValueError):
        return True


def _loop() -> None:
    _stop.wait(60)
    while not _stop.is_set():
        try:
            if _due(datetime.now()):
                run(auto=True)
        except EvalRunError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("検索精度の定期チェックで予期しないエラー")
        _stop.wait(CHECK_INTERVAL_SECONDS)


def start_background() -> None:
    global _thread
    if not get_settings().eval_run_enabled or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="eval-run", daemon=True)
    _thread.start()


def stop_background() -> None:
    _stop.set()
