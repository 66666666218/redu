"""周录的 API、命令行与报表使用同一周一基准。"""
import json
from datetime import date, datetime, time

from sqlalchemy.orm import Session

from app.db.models import PanRecruitWeekly
from app.db.recruit_repository import recent_rows, week_rows
from app.utils.calendar_week import monday
from app.utils.recruit_channels import InvalidRecruit, checked_total, read_counts


class WeekConflict(ValueError):
    """同一自然周有多条历史周录，需要核对。"""


def record(db: Session, user_id: int, day: date, total: int, note: str | None,
           channels: dict[str, int] | None = None) -> PanRecruitWeekly:
    amount = checked_total(total, {} if channels is None else channels)
    if note is not None and len(note) > 255:
        raise InvalidRecruit("备注不能超过 255 个字符")
    start = datetime.combine(monday(day), time.min)
    rows = week_rows(db, user_id, start)
    if len(rows) > 1:
        raise WeekConflict(f"{start.date()} 所在周有多条历史记录，请先核对周录")
    row = rows[0] if rows else PanRecruitWeekly(user_id=user_id)
    row.week_start = start
    row.recruits = amount
    row.channels = json.dumps(channels, ensure_ascii=False) if channels else ""
    if note is not None:
        row.note = note
    db.add(row)
    db.flush()  # 命令行一次提交多条，同周后一次写入可以读取前一次
    return row


def recent(db: Session, user_id: int, limit: int) -> dict:
    items = []
    for row in recent_rows(db, user_id, limit):
        counts = read_counts(row.recruits, row.channels)
        items.append({
            "id": row.id, "week_start": row.week_start.date().isoformat(),
            "recruits": counts.total, "channels": counts.channels, **counts.flags,
            "note": row.note, "created_at": row.created_at.isoformat() if row.created_at else None,
        })
    return {"total": len(items), "list": items}
