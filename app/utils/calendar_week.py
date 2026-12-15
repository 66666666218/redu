"""周录、报表和历史检查共用的自然周边界。"""
from datetime import date, timedelta


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())
