"""周录、报表和历史检查共用的自然周边界。"""
from datetime import date, datetime, timedelta


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def parse_day(raw: str) -> date:
    """只接受 YYYY-MM-DD，避免 ISO 周号和紧凑日期混入日历日期。"""
    day = date.fromisoformat(raw)
    if day.isoformat() != raw:
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return day


def stored_week(raw: object) -> str | None:
    """SQLite 取原始值，MySQL 驱动可能已转成 datetime。只接受可按日期前缀查询的记录。"""
    if isinstance(raw, datetime):
        return monday(raw.date()).isoformat()
    if isinstance(raw, date):
        return monday(raw).isoformat()
    if not isinstance(raw, str):
        return None
    try:
        day = datetime.fromisoformat(raw).date()
    except ValueError:
        return None
    if raw[:10] != day.isoformat() or (len(raw) > 10 and raw[10] not in " T"):
        return None
    return monday(day).isoformat()
