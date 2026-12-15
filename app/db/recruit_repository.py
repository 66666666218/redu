"""周录按用户和自然日范围查询，写入、对账、提醒共用边界。"""
from datetime import date, datetime, time, timedelta

from sqlalchemy import ColumnElement, String, and_, select, type_coerce
from sqlalchemy.orm import Session

from app.db.models import PanRecruitWeekly, User


def _in_range(db: Session, start: date, end: date | None) -> ColumnElement[bool]:
    """按 [start, end) 查询，不在索引列上调用日期函数。"""
    sqlite = db.get_bind().dialect.name == "sqlite"

    def boundary(day: date) -> str | datetime:
        # SQLite 旧行可能只存日期或精确到秒，带微秒的午夜字面值会排在它们之后。
        return day.isoformat() if sqlite else datetime.combine(day, time.min)

    w = PanRecruitWeekly
    condition = w.week_start >= boundary(start)
    if end is not None:
        condition = and_(condition, w.week_start < boundary(end))
    return condition


def week_rows(db: Session, user_id: int, start: datetime) -> list[PanRecruitWeekly]:
    """写入前只需区分零条、一条与冲突。日历最后一周没有可表示的下周一。"""
    day = start.date()
    end = day + timedelta(days=7) if (date.max - day).days >= 7 else None
    w = PanRecruitWeekly
    stmt = select(w).where(w.user_id == user_id, _in_range(db, day, end)).limit(2)
    return list(db.scalars(stmt))


def rows_between(db: Session, user_id: int, start: date, end: date) -> list[PanRecruitWeekly]:
    w = PanRecruitWeekly
    return list(db.scalars(select(w).where(w.user_id == user_id, _in_range(db, start, end))))


def enabled_week_dates(db: Session, start: date, end: date,
                       user_id: int | None = None) -> list[tuple[int, object]]:
    """提醒只读用户 ID 和原始日期。将范围放在联接条件内，保留从未录入的账号。"""
    w = PanRecruitWeekly
    stmt = (select(User.id, type_coerce(w.week_start, String)).select_from(User)
            .outerjoin(w, and_(w.user_id == User.id, _in_range(db, start, end)))
            .where(User.enabled.is_(True)).order_by(User.id, w.week_start))
    if user_id is not None:
        stmt = stmt.where(User.id == user_id)
    return [(uid, raw) for uid, raw in db.execute(stmt)]


def recent_rows(db: Session, user_id: int, limit: int) -> list[PanRecruitWeekly]:
    w = PanRecruitWeekly
    stmt = (select(w).where(w.user_id == user_id)
            .order_by(w.week_start.desc(), w.id.desc()).limit(max(0, min(limit, 52))))
    return list(db.scalars(stmt))
