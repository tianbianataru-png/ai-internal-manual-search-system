"""週次レポートの自動送信。直近7日の利用状況・回答できなかった質問・見直し期限・料金などを、SlackやTeamsに要約して送る。

通知先は見直し期限の通知と同じWebhook(REVIEW_NOTIFY_*)。WEEKLY_REPORT_ENABLED=true で毎週 WEEKLY_REPORT_WEEKDAY 曜日の
WEEKLY_REPORT_HOUR 時以降に1回送る(0=月曜…6=日曜)。最後に送った日時はDBに残すので、再起動しても重複して送らない。
質問文などは含めるが、回答の本文は含めない。1つのプロセスで動かす前提。
"""
import logging
import threading
from datetime import datetime, timedelta

from app.config import get_settings
from app.db.database import get_connection
from app.services import approval_service, audit_service, dashboard_service, escalation_service, review_notify_service, slack_service

log = logging.getLogger(__name__)

STATE_KEY = "weekly_report_last_sent"
CHECK_INTERVAL_SECONDS = 1800
WEEKDAYS = "月火水木金土日"
MAX_TOP = 5


class ReportError(Exception):
    pass


def _get_last() -> datetime | None:
    with get_connection() as conn:
        row = conn.execute("SELECT value FROM app_state WHERE key=?", (STATE_KEY,)).fetchone()
    try:
        return datetime.fromisoformat(row["value"]) if row else None
    except ValueError:
        return None


def _set_last(now: datetime) -> None:
    with get_connection() as conn:
        conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (STATE_KEY, now.isoformat(timespec="seconds")))


def _schedule() -> tuple[int, int]:
    s = get_settings()
    return min(6, max(0, s.weekly_report_weekday)), min(23, max(0, s.weekly_report_hour))


def status() -> dict:
    last = _get_last()
    wd, hour = _schedule()
    return {
        "enabled": get_settings().weekly_report_enabled,
        "channels": list(review_notify_service._urls()),
        "schedule": f"毎週{WEEKDAYS[wd]}曜 {hour}時以降",
        "last_sent": last.strftime("%Y-%m-%d %H:%M") if last else None,
    }


def _diff(cur, prev, unit: str) -> str:
    if cur is None or prev is None:
        return ""
    d = round(cur - prev, 1)
    d = int(d) if d == int(d) else d
    return f"({'+' if d > 0 else ''}{d}{unit})" if d else "(変化なし)"


def build() -> tuple[str, list[str]]:
    """レポートの見出しと本文の行を作る(直近7日)。"""
    d = dashboard_service.summary(7)
    c, p = d["current"], d["previous"]
    end = datetime.now().date()
    start = end - timedelta(days=6)
    title = f"週次レポート({start:%m/%d}〜{end:%m/%d})"
    lines = [f"質問 {c['questions']}件{_diff(c['questions'], p['questions'], '件')}・利用者 {c['users']}人"]
    if c["answer_rate"] is not None:
        lines.append(f"資料から回答できた割合 {c['answer_rate']}%{_diff(c['answer_rate'], p['answer_rate'], 'ポイント')}"
                     f"(回答できなかった {c['unanswered']}件)")
    if c["good"] + c["bad"]:
        lines.append(f"「役に立った」の割合 {c['good_rate']}%(評価{c['good'] + c['bad']}件中){_diff(c['good_rate'], p['good_rate'], 'ポイント')}")
    if d["unanswered_top"]:
        top = "、".join(f"{g['question'][:40]}({g['count']}回)" for g in d["unanswered_top"][:MAX_TOP])
        lines.append(f"回答できなかった質問(多い順): {top}")
    m = d["manuals"]
    lines.append(f"マニュアル {m['total']}件 / 見直し期限切れ {m['overdue']}件・30日以内に期限 {m['soon']}件"
                 f" / 直近30日、出典にされていない {m['unused30']}件")
    pending = approval_service.pending_count()
    if pending:
        lines.append(f"承認待ちの回答 {pending}件")
    open_esc = len(escalation_service.list_all("open"))
    if open_esc:
        lines.append(f"担当者への転送で未対応 {open_esc}件")
    k = d["cost"]
    cost = f"今月のOpenAI料金の目安 {k['this_month_jpy']:,.0f}円(月末までの見込み {k['projected_jpy']:,.0f}円"
    cost += f"・予算 {k['budget_jpy']:,.0f}円)" if k["budget_jpy"] else ")"
    if k["over_budget"] or k["may_exceed_budget"]:
        cost += " ※予算を超えそうです" if not k["over_budget"] else " ※予算を超えています"
    lines.append(cost)
    return title, lines


def _slack_payload(title: str, lines: list[str]) -> dict:
    esc = slack_service._escape
    return {"text": "\n".join([f":bar_chart: *{esc(title)}*", *(f"• {esc(x)}" for x in lines)])}


def send(by: str = "システム", now: datetime | None = None) -> dict:
    """レポートを今すぐ送る。戻り値: {sent: 送れたチャンネル, failed: {チャンネル: 理由}}"""
    now = now or datetime.now()
    urls = review_notify_service._urls()
    if not urls:
        raise ReportError("通知先が設定されていません(.env の REVIEW_NOTIFY_SLACK_WEBHOOK_URL / REVIEW_NOTIFY_TEAMS_WEBHOOK_URL)。")
    title, lines = build()
    sent, failed = [], {}
    for channel, url in urls.items():
        if not url.lower().startswith("https://"):
            failed[channel] = "URLは https:// で始まる必要があります。"
            continue
        try:
            payload = _slack_payload(title, lines) if channel == "Slack" else review_notify_service._teams_payload(title, lines)
            review_notify_service._post(url, payload)
            sent.append(channel)
        except Exception as e:  # noqa: BLE001  URLには秘密が含まれるので、エラー本文だけ
            failed[channel] = f"{type(e).__name__}: {e}"[:150]
    if sent:
        _set_last(now)
    audit_service.record("weekly_report", username=by,
                         detail=f"送信: {'、'.join(sent) or 'なし'}" + (f" / 失敗: {'、'.join(failed)}" if failed else ""))
    return {"sent": sent, "failed": failed}


def due(now: datetime) -> bool:
    """今週の送信時刻(指定の曜日・時刻)を過ぎていて、まだ今週分を送っていなければ True。"""
    wd, hour = _schedule()
    slot = (now - timedelta(days=(now.weekday() - wd) % 7)).replace(hour=hour, minute=0, second=0, microsecond=0)
    if slot > now:  # 同じ曜日で時刻前なら、先週の枠
        slot -= timedelta(days=7)
    last = _get_last()
    if last is None:
        # 有効にした直後に、過去の枠の分をいきなり送らない(次の枠まで待つ)
        return False
    return last < slot


def tick(now: datetime | None = None) -> dict | None:
    """定期実行の1回分。送る時期なら送る。"""
    now = now or datetime.now()
    if not get_settings().weekly_report_enabled or not review_notify_service.enabled():
        return None
    if _get_last() is None:
        _set_last(now)  # 初回は今を基準にして、次の枠から送る
        return None
    if not due(now):
        return None
    return send(now=now)


_stop = threading.Event()
_thread: threading.Thread | None = None


def _loop() -> None:
    _stop.wait(45)
    while not _stop.is_set():
        try:
            tick()
        except Exception:  # noqa: BLE001
            log.exception("週次レポートで予期しないエラー")
        _stop.wait(CHECK_INTERVAL_SECONDS)


def start_background() -> None:
    global _thread
    if not get_settings().weekly_report_enabled or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="weekly-report", daemon=True)
    _thread.start()


def stop_background() -> None:
    _stop.set()
