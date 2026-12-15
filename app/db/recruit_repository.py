"""周录按用户和自然日范围查询，写入、对账、提醒共用边界。"""
from datetime import date, datetime, time, timedelta

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.db.models import PanRecruitWeekly


def _range_query(db: Session, user_id: int, start: date, end: date | None) -> Select[tuple[PanRecruitWeekly]]:
    """按 [start, end) 查询，不在索引列上调用日期函数。"""
    sqlite = db.get_bind().dialect.name == "sqlite"

    def boundary(day: date) -> str | datetime:
        # SQLite 旧行可能只存日期或精确到秒，带微秒的午夜字面值会排在它们之后。
        return day.isoformat() if sqlite else datetime.combine(day, time.min)

    w = PanRecruitWeekly
    stmt = select(w).where(w.user_id == user_id, w.week_start >= boundary(start))
    if end is not None:
        stmt = stmt.where(w.week_start < boundary(end))
    return stmt


def week_rows(db: Session, user_id: int, start: datetime) -> list[PanRecruitWeekly]:
    """写入前只需区分零条、一条与冲突。日历最后一周没有可表示的下周一。"""
    day = start.date()
    end = day + timedelta(days=7) if (date.max - day).days >= 7 else None
    return list(db.scalars(_range_query(db, user_id, day, end).limit(2)))


def rows_between(db: Session, user_id: int, start: date, end: date) -> list[PanRecruitWeekly]:
    return list(db.scalars(_range_query(db, user_id, start, end)))


def recent_rows(db: Session, user_id: int, limit: int) -> list[PanRecruitWeekly]:
    w = PanRecruitWeekly
    stmt = (select(w).where(w.user_id == user_id)
            .order_by(w.week_start.desc(), w.id.desc()).limit(max(0, min(limit, 52))))
    return list(db.scalars(stmt))
