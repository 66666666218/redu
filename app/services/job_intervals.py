"""按每周重复的 Cron 计算相邻触发点的最短和最长间隔，供作业耗时与心跳体检使用。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import ceil
from typing import NamedTuple

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.cron.fields import BaseField

# 周一 00:00 的各时间字段都为零。这里只让 APScheduler 匹配字段，不做时区转换。
_MONDAY = datetime(2024, 1, 1, tzinfo=UTC)
_WEEK_SECONDS = 7 * 86400
# 从低位到高位分别给出字段名、单位秒数和可选值数量。
_UNITS = (("second", 1, 60), ("minute", 60, 60), ("hour", 3600, 24), ("day_of_week", 86400, 7))


class WeeklyGaps(NamedTuple):
    shortest: int
    longest: int


def _matching_values(field: BaseField, unit: int, size: int) -> list[int]:
    """使用触发器本身的字段规则，天然支持范围、列表、步进和重叠值。"""
    return [i for i in range(size) if field.get_next_value(_MONDAY + timedelta(seconds=i * unit)) == i]


def _weekly_gaps(fields: dict[str, BaseField]) -> WeeklyGaps | None:
    """每层只检查相邻值，最后补上周末到下周首个触发点的间隔。"""
    shortest = _WEEK_SECONDS
    longest = span = 0
    for name, unit, size in _UNITS:
        values = _matching_values(fields[name], unit, size)
        if not values:
            return None
        # 当前组末次到下一组首次的间隔，要扣除低位的首末跨度。
        # 例如 09:00、09:30、17:00、17:30 两组之间实际相隔 7.5 小时。
        for a, b in pairwise(values):
            gap = (b - a) * unit - span
            shortest = min(shortest, gap)
            longest = max(longest, gap)
        span += (values[-1] - values[0]) * unit
    wrap = _WEEK_SECONDS - span
    return WeeklyGaps(min(shortest, wrap), max(longest, wrap))


def weekly_gaps(trigger: object) -> WeeklyGaps | None:
    """返回每周相邻触发间隔的上下界（秒）。限定日历或含随机延迟的规则不推算。"""
    if not isinstance(trigger, CronTrigger):
        return None
    try:
        if trigger.jitter or trigger.start_date is not None or trigger.end_date is not None:
            return None
        fields = {field.name: field for field in trigger.fields}
        if any(str(fields[name]) != "*" for name in ("year", "month", "day", "week")):
            return None
        return _weekly_gaps(fields)
    except Exception:  # noqa: BLE001 - 外部触发器字段异常不能阻止作业注册或其他作业体检。
        # 慢作业沿用配置上限，心跳体检标出本项未判断超期。
        return None


def trigger_interval_seconds(trigger: object) -> float | None:
    """心跳超期只看最长间隔，以免把周末或夜间的正常空档报成漏跑。"""
    gaps = weekly_gaps(trigger)
    return float(gaps.longest) if gaps else None


def format_gap(seconds: float) -> str:
    """按秒显示体检时长，避免短周期被舍入成 0.0 小时。"""
    days, rest = divmod(ceil(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = ((days, "天"), (hours, "小时"), (minutes, "分钟"), (secs, "秒"))
    return "".join(f"{value}{unit}" for value, unit in parts if value) or "0秒"
