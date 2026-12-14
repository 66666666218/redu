"""用户周录的自然周查询，兼容旧记录中的非周一日期。"""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import PanRecruitWeekly


def week_rows(db: Session, user_id: int, start: datetime) -> list[PanRecruitWeekly]:
    return list(db.scalars(select(PanRecruitWeekly).where(
        PanRecruitWeekly.user_id == user_id, PanRecruitWeekly.week_start >= start,
        PanRecruitWeekly.week_start < start + timedelta(days=7)).limit(2)))
