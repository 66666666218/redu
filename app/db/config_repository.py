"""系统配置的标量读取和事务内加锁读取。"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import SystemConfig
from app.db.upsert import upsert_statement


def read_value(db: Session, key: str) -> str | None:
    """只查当前值，避免复用长会话中旧的 ORM 对象。"""
    return db.scalar(select(SystemConfig.value).where(SystemConfig.key == key))


def lock_config(db: Session, key: str, default: str = "") -> SystemConfig:
    """先确保行存在并取得写锁，再读取当前值。调用方负责尽快提交或回滚。

    SQLite 以第一条写语句串行化写入。MySQL 在重复键时锁定已有行，
    后续锁定读跳过旧快照。显式刷新还会绕过会话里缓存的旧值。
    """
    table = SystemConfig.__table__
    db.execute(upsert_statement(db.get_bind().dialect.name, table, {"key": key, "value": default},
                                {"key": table.c.key}))
    stmt = select(SystemConfig).where(SystemConfig.key == key).with_for_update()
    return db.scalars(stmt.execution_options(populate_existing=True)).one()
