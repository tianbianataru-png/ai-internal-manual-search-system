"""管理者向けの利用状況ダッシュボード: 質問数・回答できた割合・評価・経路・部署別・足りないマニュアルなどを1か所に集める。

期間(7/30/90日)ごとの数字と、その直前の同じ長さの期間との比較を返す。
"""
from app.db.database import get_connection
from app.services import faq_service, history_service, manual_service, usage_service
from app.services.qa_service import NOT_FOUND

PERIODS = (7, 30, 90)
CHANNEL_LABELS = {"web": "Web画面", "slack": "Slack", "teams": "Teams"}
NO_DEPARTMENT = "(部署なし)"


def _kpis(rows: list) -> dict:
    total = len(rows)
    answered = sum(1 for r in rows if r["answer"] != NOT_FOUND)
    good = sum(1 for r in rows if r["rating"] == 1)
    bad = sum(1 for r in rows if r["rating"] == -1)
    faq = sum(1 for r in rows if faq_service.FAQ_SOURCE_NAME in (r["sources"] or ""))
    return {
        "questions": total,
        "users": len({r["user_id"] for r in rows}),
        "answered": answered,
        "unanswered": total - answered,
        "answer_rate": round(answered / total * 100, 1) if total else None,  # 資料から回答できた割合(%)
        "faq": faq,
        "good": good,
        "bad": bad,
        "good_rate": round(good / (good + bad) * 100, 1) if good + bad else None,  # 評価された回答のうち「役に立った」の割合(%)
    }


def summary(days: int = 30) -> dict:
    if days not in PERIODS:
        days = 30
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT user_id, answer, sources, rating, channel, date(created_at) AS d FROM chat_history "
            "WHERE date(created_at) >= date('now','localtime',?)", (f"-{days * 2 - 1} days",)).fetchall()
        dates = list(conn.execute(
            "SELECT " + ",".join(f"date('now','localtime','-{i} days')" for i in range(days * 2 - 1, -1, -1))).fetchone())
        dept_rows = conn.execute(
            "SELECT ud.user_id, d.name FROM user_departments ud JOIN departments d ON d.id = ud.department_id").fetchall()
    this_dates, prev_dates = set(dates[days:]), set(dates[:days])
    cur = [r for r in rows if r["d"] in this_dates]
    prev = [r for r in rows if r["d"] in prev_dates]

    per_day: dict[str, list[int]] = {d: [0, 0] for d in dates[days:]}
    for r in cur:
        per_day[r["d"]][0] += 1
        per_day[r["d"]][1] += 1 if r["answer"] == NOT_FOUND else 0
    channels: dict[str, int] = {}
    for r in cur:
        channels[r["channel"]] = channels.get(r["channel"], 0) + 1
    user_depts: dict[int, list[str]] = {}
    for r in dept_rows:
        user_depts.setdefault(r["user_id"], []).append(r["name"])
    depts: dict[str, int] = {}
    for r in cur:
        for name in user_depts.get(r["user_id"], [NO_DEPARTMENT]):  # 複数の部署に入っている人は、それぞれに数える
            depts[name] = depts.get(name, 0) + 1

    mu = history_service.manual_usage()
    alerts = manual_service.review_alerts()
    cost = usage_service.summary()
    return {
        "days": days,
        "current": _kpis(cur),
        "previous": _kpis(prev),
        "daily": [{"date": d, "count": c, "unanswered": u} for d, (c, u) in per_day.items()],
        "channels": sorted(({"channel": k, "label": CHANNEL_LABELS.get(k, k), "count": v} for k, v in channels.items()),
                           key=lambda x: -x["count"]),
        "departments": sorted(({"name": k, "count": v} for k, v in depts.items()), key=lambda x: (-x["count"], x["name"])),
        "unanswered_top": history_service.unanswered_grouped(limit=5),
        "manuals": {
            "total": len(mu),
            "unused30": sum(1 for m in mu if m["last30"] == 0),  # 直近30日、一度も出典にされていないマニュアル
            "unused_list": [m["manual_name"] for m in mu if m["last30"] == 0][:5],
            "overdue": len(alerts["overdue"]),
            "soon": len(alerts["soon"]),
        },
        "cost": {"this_month_jpy": cost["this_month"]["cost_jpy"], "projected_jpy": cost["projected_jpy"],
                 "budget_jpy": cost["budget_jpy"], "over_budget": cost["over_budget"],
                 "may_exceed_budget": cost["may_exceed_budget"]},
    }
