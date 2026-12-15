"""周录、报表和历史检查共用的自然周边界。"""
from datetime import date, timedelta


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def parse_day(raw: str) -> date:
    """只接受 YYYY-MM-DD，避免 ISO 周号和紧凑日期混入日历日期。"""
    day = date.fromisoformat(raw)
    if day.isoformat() != raw:
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return day
