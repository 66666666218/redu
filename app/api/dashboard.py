"""用户数据与采集频率路由:dashboard / platform-agent / xianyu / schedules / push-timeline。"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import ScheduleIn
from app.auth import get_current_user
from app.db import get_db
from app.db.models import User
from app.services import schedule_service, tenant
from app.utils import get_logger

logger = get_logger(__name__)

router = APIRouter()


@router.get("/api/dashboard")
def dashboard(user: Annotated[User, Depends(get_current_user)],
              db: Annotated[Session, Depends(get_db)]) -> dict:
    """当前用户的热榜和公众号概览。"""
    try:
        return tenant.dashboard(db, user.id)
    except Exception as exc:
        logger.exception("读取用户仪表盘失败")
        raise HTTPException(500, "读取用户仪表盘失败，请稍后重试") from exc


@router.get("/api/platform-agent")
def platform_agent(user: Annotated[User, Depends(get_current_user)],
                   db: Annotated[Session, Depends(get_db)]) -> dict:
    """微博和闲鱼热点趋势预测。"""
    try:
        return tenant.platform_agent(db, user.id)
    except Exception as exc:
        logger.exception("读取多平台预测失败")
        raise HTTPException(500, "读取多平台预测失败，请稍后重试") from exc


@router.get("/api/platform/{platform}")
def platform_view(platform: str, user: Annotated[User, Depends(get_current_user)],
                  db: Annotated[Session, Depends(get_db)]) -> dict:
    """某板块独立页数据:最新榜单 + 每词智能体趋势/预测。"""
    if platform not in ("weibo", "xianyu", "douhot", "baidu"):
        raise HTTPException(400, "不支持的平台")
    from app.services.keyword_watch import platform_view as _view

    try:
        return _view(db, user.id, platform)
    except Exception as exc:
        logger.exception("读取板块趋势失败 platform=%s", platform)
        raise HTTPException(500, "读取板块趋势失败，请稍后重试") from exc


@router.get("/api/cross/rising")
def cross_rising(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """跨平台共同上升(≥2板块)关键词 + 各板块预测。"""
    from app.services.cross_platform import rising_across

    return rising_across(db, user.id, min_platforms=2)


@router.get("/api/xianyu/daily")
def xianyu_daily(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return tenant.xianyu_daily(db, user.id)


@router.get("/api/xianyu/analytics")
def xianyu_analytics(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return tenant.xianyu_analytics(db, user.id)


@router.get("/api/xianyu/market")
def xianyu_market(days: int = 30, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """价位行情:价格=供给热度(红海程度),想要数=需求热度,供需比才是真热度。"""
    return tenant.xianyu_market(db, user.id, days=max(1, min(int(days), 365)))


@router.get("/api/schedules")
def schedules_list(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return schedule_service.list_schedules(db, user.id)


@router.put("/api/schedules/{section}")
def schedules_set(section: str, body: ScheduleIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return schedule_service.set_schedule(db, user.id, section, body.interval_minutes, body.enabled)
    except schedule_service.ScheduleError as exc:
        raise HTTPException(400, str(exc)) from exc


def _timeline_response(cfg: dict) -> dict:
    from app.services.timeline_config import timeline_revision

    return {"kinds": [{"key": k, **v} for k, v in cfg["kinds"].items()], "revision": timeline_revision(cfg)}


@router.get("/api/push-timeline")
def push_timeline_get(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """推送时段表:各推送类型的发送时刻(HH:MM)与生效星期(0=周日…6=周六)。

    取代原先写死在 settings 里的 7 条推送 cron(见 app/services/push_timeline.py)。
    """
    from app.services import push_timeline

    try:
        cfg = push_timeline.load(db)
    except Exception as exc:
        logger.exception("读取推送时段失败")
        raise HTTPException(500, "读取推送时段失败，请稍后重试") from exc
    return _timeline_response(cfg)


@router.put("/api/push-timeline")
def push_timeline_put(body: dict, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """保存推送时段(整表覆盖)。

    body: `{"kinds":[{"key":"daily","times":["08:00"],"days":[1,2,3,4,5],"enabled":true}, ...]}`
    非法时刻/星期会被丢弃而非整表报废;`times` 清空等价于关掉该类推送。
    """
    from app.services import push_timeline
    from app.services.timeline_config import (
        TimelineConflictError,
        TimelineInputError,
        expected_revision,
        parse_kinds,
    )

    try:
        payload = parse_kinds(body.get("kinds"))
        cfg = push_timeline.save(db, {"kinds": payload}, revision=expected_revision(body))
    except TimelineConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except TimelineInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logger.exception("保存推送时段失败")
        raise HTTPException(500, "保存推送时段失败，请稍后重试") from exc
    return _timeline_response(cfg)
