"""管理后台采集健康度，所有时间窗口与定点都以同一次读时钟为准。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.db.admin_health_repository import RUN_KINDS, PlatformRun, read_health
from app.services.schedule_service import next_wechat_listen_at, wechat_fixed_hours
from app.utils.timeutil import local_now


def _platform(run: PlatformRun | None) -> dict:
    return {
        "last_run": run.started_at.isoformat() if run else None,
        "last_status": run.status if run else None,
        "last_detail": run.detail if run else None,
        "runs_24h": run.runs if run else 0,
        "failed_24h": run.failed if run else 0,
    }


def collection_health(db: Session) -> dict:
    now = local_now()
    rows = read_health(db, now)
    latest_push = max((stamp for _, _, stamp in rows.pushes), default=None)
    return {
        "generated_at": now.isoformat(),
        "platforms": {kind: _platform(rows.platforms.get(kind)) for kind in RUN_KINDS},
        "data": {key: stamp.isoformat() if stamp else None for key, stamp in rows.writes.items()},
        "wechat_monitor": {
            **rows.benchmarks, **rows.articles,
            "fixed_hours": wechat_fixed_hours(),
            "next_point": next_wechat_listen_at(now).isoformat(timespec="minutes"),
            "quark_cookie_users": rows.cookies.get("quark", 0),
        },
        "feishu": {
            "pushes_by_section": [{"section": key, "count": count} for key, count, _ in rows.pushes],
            "last_push": latest_push.isoformat() if latest_push else None,
        },
        "cookies": rows.cookies,
    }
