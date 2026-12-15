"""调度器使用上海时间。外部配置为五段 Cron，星期按 0 或 7 为周日解析。"""
from __future__ import annotations

from apscheduler.triggers.cron import CronTrigger

from app.utils import get_logger
from config.settings import Settings

SCHEDULER_TIMEZONE = "Asia/Shanghai"
_WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_INVALID_CRON = (AttributeError, TypeError, ValueError, OverflowError)
logger = get_logger(__name__)


def _weekday(token: str) -> int:
    if token.isdecimal() and 0 <= int(token) <= 7:
        return int(token)
    return _WEEKDAYS.index(token)


def _weekday_range(piece: str) -> range:
    """先按外部星期编号展开，保留步进起点。允许 sun-tue 和 fri-sun。"""
    span, slash, step_text = piece.partition("/")
    if span == "*":
        start, end = 0, 6
    else:
        first, dash, last = span.partition("-")
        start = _weekday(first)
        if dash:
            end = 7 if last == "sun" and start > 0 else _weekday(last)
        else:
            end = 6 if slash else start
    if end < start:
        raise ValueError("星期范围倒序")
    if not slash:
        return range(start, end + 1)
    if not step_text.isdecimal() or not 1 <= int(step_text) <= end - start:
        raise ValueError("星期步进超出范围")
    return range(start, end + 1, int(step_text))


def _scheduler_weekdays(token: str) -> str:
    """将展开后的各天映射到 APScheduler 的周一 0 至周日 6。"""
    days = {(day - 1) % 7 for piece in token.lower().split(",") for day in _weekday_range(piece)}
    return "*" if len(days) == 7 else ",".join(map(str, sorted(days)))


def cron_trigger(expr: str, default: dict[str, object] | None = None) -> CronTrigger:
    """解析固定排期。兼容旧调用方传入的 APScheduler 格式回退参数。"""
    try:
        minute, hour, day, month, weekday = expr.split()
        return CronTrigger(minute=minute, hour=hour, day=day, month=month,
                           day_of_week=_scheduler_weekdays(weekday), timezone=SCHEDULER_TIMEZONE)
    except _INVALID_CRON:
        if default is None:
            raise
        return CronTrigger(**{"timezone": SCHEDULER_TIMEZONE, **default})


def configured_trigger(settings: Settings, field: str, *, allow_blank: bool = False) -> CronTrigger:
    """配置值和 Settings 内建默认值使用同一套星期和时区规则。"""
    expr = getattr(settings, field)
    try:
        return cron_trigger(expr)
    except _INVALID_CRON:
        default = Settings.model_fields[field].default
        if not allow_blank or str(expr or "").strip():
            logger.warning("调度配置 %s 无效，采用内建默认时间 %s", field, default)
        return cron_trigger(default)
