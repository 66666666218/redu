"""周录的 API、命令行与报表使用同一周一基准。"""
import json
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from app.db.models import PanRecruitWeekly
from app.db.recruit_repository import week_rows


class WeekConflict(ValueError):
    """同一自然周有多条历史周录，需要核对。"""


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def record(db: Session, user_id: int, day: date, total: int, note: str | None,
           channels: dict[str, int] | None = None) -> PanRecruitWeekly:
    start = datetime.combine(monday(day), time.min)
    rows = week_rows(db, user_id, start)
    if len(rows) > 1:
        raise WeekConflict(f"{start.date()} 所在周有多条历史记录，请先核对周录")
    row = rows[0] if rows else PanRecruitWeekly(user_id=user_id)
    row.week_start = start
    row.recruits = sum(channels.values()) if channels else max(0, total)
    row.channels = json.dumps(channels, ensure_ascii=False) if channels else ""
    if note is not None:
        row.note = note[:255]
    db.add(row)
    db.flush()  # 命令行一次提交多条，同周后一次写入可以读取前一次
    return row
