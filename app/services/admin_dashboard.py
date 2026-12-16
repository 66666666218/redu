"""工作台累计数、日历趋势和分板块告警。"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy.orm import Session

from app.db import admin_dashboard_repository as repo
from app.utils.timeutil import local_now


def _days(start: date, length: int) -> list[str]:
    return [(start + timedelta(days=i)).isoformat() for i in range(length)]


def dashboard(db: Session) -> dict:
    now = local_now()
    start = now.date() - timedelta(days=29)
    totals = repo.totals(db)
    runs, alerts, failed = repo.daily_activity(db, start, now)
    counts = {**totals.counts, "runs": sum(totals.runs_by_kind.values()),
              "alerts": sum(totals.alerts_by_section.values())}
    trend = [{"date": d, "runs": runs.get(d, 0), "alerts": alerts.get(d, 0)} for d in _days(start, 30)]
    return {
        "counts": counts, "today_runs": trend[-1]["runs"], "failed_runs": failed,
        "pending_users": max(counts["users"] - totals.configured_users, 0),
        "breakdown": {
            "runs_by_kind": [{"kind": k or "?", "count": v} for k, v in totals.runs_by_kind.items()],
            "alerts_by_section": [{"section": k or "?", "count": v} for k, v in totals.alerts_by_section.items()],
        },
        "trend": trend[-7:], "trend30": trend,
    }


def alert_trend(db: Session, days: int = 30) -> list[dict]:
    length = min(max(int(days or 30), 1), 365)
    end = local_now().date() + timedelta(days=1)
    start = end - timedelta(days=length)
    series: dict[str, dict[str, int]] = {d: {} for d in _days(start, length)}
    for day, section, count in repo.alert_counts(db, start, end):
        bucket = series[day]
        bucket[section] = bucket.get(section, 0) + count
    return [{"date": day, **row, "total": sum(row.values())} for day, row in series.items()]
