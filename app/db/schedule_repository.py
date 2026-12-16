"""并发登记默认采集设置与领取到期时段。"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app.db.models import User, UserSchedule


def _missing(db: Session, defaults: Mapping[str, int]) -> list[UserSchedule]:
    stmt = select(User.id, UserSchedule.section).outerjoin(
        UserSchedule, UserSchedule.user_id == User.id,
    ).order_by(User.id)
    configured: dict[int, set[str]] = {}
    for uid, section in db.execute(stmt):
        sections = configured.setdefault(uid, set())
        if section is not None:
            sections.add(section)
    return [UserSchedule(user_id=uid, section=section, interval_minutes=minutes, enabled=True)
            for uid, sections in configured.items() for section, minutes in defaults.items()
            if section not in sections]


def ensure_defaults(db: Session, defaults: Mapping[str, int]) -> int:
    """首次登记并发冲突时回滚并重新计算缺项，保留另一进程已写的用户偏好。"""
    retried = False
    while True:
        try:
            missing = _missing(db, defaults)
            if missing:
                db.add_all(missing)
                db.commit()
            return len(missing)
        except IntegrityError:
            db.rollback()
            if retried:
                raise
            retried = True
        except SQLAlchemyError:
            db.rollback()
            raise


def claim(db: Session, row: UserSchedule, now: datetime, *, slot: datetime | None) -> bool:
    """同一条 UPDATE 复核候选身份、开关、归属用户和间隔，定点任务仅比较时段。"""
    schedule = UserSchedule
    disabled = select(User.id).where(User.enabled.is_(False))
    try:
        stmt = update(schedule).where(
            schedule.id == row.id, schedule.user_id == row.user_id, schedule.section == row.section,
            schedule.enabled.is_(True), schedule.user_id.notin_(disabled),
        )
        if slot is not None:
            due = schedule.last_run_at < slot
        else:
            stmt = stmt.where(schedule.interval_minutes == row.interval_minutes)
            due = schedule.last_run_at <= now - timedelta(minutes=row.interval_minutes or 1)
        stmt = stmt.where(schedule.last_run_at.is_(None) | due).values(last_run_at=now)
        # MySQL 上 fetch 需要额外预查，直接按实际受影响的行数同步当前对象。
        result = db.execute(stmt.execution_options(synchronize_session=False))
        acquired = result.rowcount == 1
        db.commit()
        if acquired:
            set_committed_value(row, "last_run_at", now)
        return acquired
    except SQLAlchemyError:
        db.rollback()
        raise
