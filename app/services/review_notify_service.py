"""見直し期限の通知。期限切れ・もうすぐ期限のマニュアルを、SlackやTeamsのチャンネルへ定期的に知らせる。

設定は .env の REVIEW_NOTIFY_SLACK_WEBHOOK_URL / REVIEW_NOTIFY_TEAMS_WEBHOOK_URL(受信Webhook)。
該当するマニュアルがなければ送らない。送る間隔は REVIEW_NOTIFY_INTERVAL_DAYS(既定7日)。
最後に送った日時はDBに残すので、サーバーを再起動しても重複して送らない。1つのプロセスで動かす前提。
"""
import json
import logging
import threading
import urllib.request
from datetime import datetime, timedelta

from app.config import get_settings
from app.db.database import get_connection
from app.services import audit_service, manual_service, slack_service

log = logging.getLogger(__name__)

HTTP_TIMEOUT = 15
MAX_LISTED = 20  # 1回の通知に載せるマニュアルの最大数(多いと読めないので、残りは件数だけ)
STATE_KEY = "review_notify_last_sent"
CHECK_INTERVAL_SECONDS = 3600  # 送る時期かどうかを調べる間隔


class NotifyError(Exception):
    pass


def _urls() -> dict[str, str]:
    s = get_settings()
    urls = {"Slack": (s.review_notify_slack_webhook_url or "").strip(), "Teams": (s.review_notify_teams_webhook_url or "").strip()}
    return {k: v for k, v in urls.items() if v}


def enabled() -> bool:
    return bool(_urls())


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


def status() -> dict:
    s = get_settings()
    last = _get_last()
    return {
        "enabled": enabled(),
        "channels": list(_urls()),
        "interval_days": s.review_notify_interval_days,
        "last_sent": last.strftime("%Y-%m-%d %H:%M") if last else None,
    }


def _lines(alerts: dict) -> tuple[str, list[str]]:
    """通知の見出しと、本文の行(マニュアル名は未加工)を作る。"""
    over, soon = alerts["overdue"], alerts["soon"]
    title = f"見直しが必要なマニュアルがあります(期限切れ {len(over)}件・{alerts['alert_days']}日以内に期限 {len(soon)}件)"
    lines: list[str] = []
    shown = 0
    for label, items in (("期限切れ", over), ("もうすぐ期限", soon)):
        for m in items:
            if shown >= MAX_LISTED:
                break
            d = m["days_left"]
            when = f"{-d}日超過" if d < 0 else "今日" if d == 0 else f"あと{d}日"
            lines.append(f"[{label}] {m['filename']}(期限 {m['review_due']}・{when})")
            shown += 1
    rest = len(over) + len(soon) - shown
    if rest > 0:
        lines.append(f"ほか {rest}件")
    return title, lines


def _post(url: str, payload: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as res:
        res.read()


def _slack_payload(title: str, lines: list[str]) -> dict:
    esc = slack_service._escape  # @チャンネル宛ての通知などを勝手に起こさない
    return {"text": "\n".join([f":warning: *{esc(title)}*", *(f"• {esc(x)}" for x in lines)])}


def _teams_payload(title: str, lines: list[str]) -> dict:
    """Teamsの「Webhook要求を受信したとき」(Workflows)で受けられる、アダプティブカード形式。"""
    body = [{"type": "TextBlock", "text": title, "weight": "Bolder", "wrap": True},
            *({"type": "TextBlock", "text": f"• {x}", "wrap": True} for x in lines)]
    return {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None,
        "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
                    "version": "1.4", "body": body}}]}


def notify(force: bool = False, now: datetime | None = None) -> dict:
    """通知を送る。force=False なら、前回から間隔がたっていないとき・該当がないときは送らない。

    戻り値: {sent: 送れたチャンネル, failed: {チャンネル: 理由}, skipped: 送らなかった理由(送ったときは空)}
    """
    now = now or datetime.now()
    urls = _urls()
    if not urls:
        raise NotifyError("通知先が設定されていません(.env の REVIEW_NOTIFY_SLACK_WEBHOOK_URL / REVIEW_NOTIFY_TEAMS_WEBHOOK_URL)。")
    if not force:
        last = _get_last()
        if last and now - last < timedelta(days=max(1, get_settings().review_notify_interval_days)):
            return {"sent": [], "failed": {}, "skipped": "前回の通知から間隔がたっていません。"}
    alerts = manual_service.review_alerts(now.date())
    if not alerts["overdue"] and not alerts["soon"]:
        return {"sent": [], "failed": {}, "skipped": "見直しが必要なマニュアルはありません。"}
    title, lines = _lines(alerts)
    sent, failed = [], {}
    for channel, url in urls.items():
        if not url.lower().startswith("https://"):
            failed[channel] = "URLは https:// で始まる必要があります。"
            continue
        try:
            _post(url, _slack_payload(title, lines) if channel == "Slack" else _teams_payload(title, lines))
            sent.append(channel)
        except Exception as e:  # noqa: BLE001  URLには秘密が含まれるので、エラー本文だけ(URLは出さない)
            failed[channel] = f"{type(e).__name__}: {e}"[:150]
    if sent:
        _set_last(now)  # 1か所でも送れたら、次の時期まで送らない(失敗したチャンネルは次回の手動送信で)
    if sent or force:  # 自動で失敗し続けても、操作ログを毎時間埋めない
        audit_service.record("review_notify", username="システム" if not force else "管理者(手動)",
                             detail=f"送信: {'、'.join(sent) or 'なし'}" + (f" / 失敗: {'、'.join(failed)}" if failed else "")
                             + f" / {len(alerts['overdue'])}件期限切れ・{len(alerts['soon'])}件もうすぐ")
    return {"sent": sent, "failed": failed, "skipped": ""}


# ---- 定期実行 ----
_stop = threading.Event()
_thread: threading.Thread | None = None


def _loop() -> None:
    _stop.wait(30)  # 起動直後は少し待つ
    while not _stop.is_set():
        try:
            notify()
        except NotifyError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("見直し期限の通知で予期しないエラー")
        _stop.wait(CHECK_INTERVAL_SECONDS)


def start_background() -> None:
    """通知先が設定されていれば、定期的に調べるスレッドを始める(1プロセスだけで動かすこと)。"""
    global _thread
    if not enabled() or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="review-notify", daemon=True)
    _thread.start()


def stop_background() -> None:
    _stop.set()
