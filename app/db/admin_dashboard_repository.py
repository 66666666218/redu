"""管理工作台用固定次数的聚合读取累计量和日期窗口。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import Select, and_, case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import (
    AlertRecord,
    BaiduHotItem,
    DouhotWord,
    RunRecord,
    User,
    UserCookie,
    WechatArticle,
    WechatBenchmark,
    WeiboHotItem,
    XianyuItem,
)


class DashboardTotals(NamedTuple):
    counts: dict[str, int]
    configured_users: int
    runs_by_kind: dict[str, int]
    alerts_by_section: dict[str, int]


def _summary_query() -> Select:
    """各表独立计数，避免不同实体相连后发生行数相乘。"""
    models = {"weibo_items": WeiboHotItem, "xianyu_items": XianyuItem, "douhot_words": DouhotWord,
              "baidu_items": BaiduHotItem, "wechat_articles": WechatArticle}
    benchmarks = select(func.count(WechatBenchmark.id)).where(WechatBenchmark.active.is_(True))
    configured = (select(func.count(func.distinct(UserCookie.user_id))).join(User, User.id == UserCookie.user_id)
                  .where(UserCookie.platform == "goofish").correlate(None))
    return select(
        func.count(User.id).label("users"),
        func.count(case((User.enabled.is_(True), 1))).label("enabled_users"),
        func.count(case((User.role.in_(("admin", "operator")), 1))).label("admins"),
        *(select(func.count(model.id)).scalar_subquery().label(key) for key, model in models.items()),
        benchmarks.scalar_subquery().label("wechat_benchmarks"), configured.scalar_subquery().label("configured"),
    )


def totals(db: Session) -> DashboardTotals:
    try:
        counts = dict(db.execute(_summary_query()).mappings().one())
        runs = dict(db.execute(select(RunRecord.kind, func.count()).group_by(RunRecord.kind)).all())
        alerts = dict(db.execute(select(AlertRecord.section, func.count()).group_by(AlertRecord.section)).all())
    except SQLAlchemyError as exc:
        raise RuntimeError("读取工作台累计统计失败") from exc
    configured = counts.pop("configured")
    return DashboardTotals(counts, configured, runs, alerts)


def _day_key(value: date | str) -> str:
    """MySQL DATE() 可返回 date，SQLite 返回 ISO 字符串。"""
    return value.isoformat() if isinstance(value, date) else value


def daily_activity(db: Session, start: date, now: datetime) -> tuple[dict[str, int], dict[str, int], int]:
    end = now.date() + timedelta(days=1)
    failed = and_(RunRecord.status == "failed", RunRecord.started_at >= now - timedelta(hours=48),
                  RunRecord.started_at <= now)
    run_day = func.date(RunRecord.started_at)
    alert_day = func.date(AlertRecord.triggered_at)
    runs = (select(run_day, func.count(), func.count(case((failed, 1))))
            .where(RunRecord.started_at >= start, RunRecord.started_at < end).group_by(run_day))
    alerts = (select(alert_day, func.count())
              .where(AlertRecord.triggered_at >= start, AlertRecord.triggered_at < end).group_by(alert_day))
    try:
        rows = db.execute(runs).all()
        by_day = {_day_key(day): n for day, n, _ in rows}
        counts = {_day_key(day): n for day, n in db.execute(alerts)}
        return by_day, counts, sum(n for _, _, n in rows)
    except SQLAlchemyError as exc:
        raise RuntimeError("读取工作台每日统计失败") from exc


def alert_counts(db: Session, start: date, end: date) -> list[tuple[str, str, int]]:
    day = func.date(AlertRecord.triggered_at)
    stmt = (select(day, AlertRecord.section, func.count())
            .where(AlertRecord.triggered_at >= start, AlertRecord.triggered_at < end)
            .group_by(day, AlertRecord.section))
    try:
        return [(_day_key(d), section or "?", n) for d, section, n in db.execute(stmt)]
    except SQLAlchemyError as exc:
        raise RuntimeError("读取分板块告警统计失败") from exc
