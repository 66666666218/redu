"""使用文件 SQLite 的真实写锁，分别覆盖自动 flush 和最终 COMMIT 冲突。"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import Engine, create_engine, insert, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.db.database import commit_with_lock_report
from app.db.models import SystemConfig


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{tmp_path / 'replay.db'}", connect_args={"timeout": 0.02})
    try:
        SystemConfig.__table__.create(engine)
        yield engine
    finally:
        engine.dispose()


def test_real_flush_failure_never_reports_success(engine: Engine) -> None:
    with Session(engine) as holder, Session(engine) as victim:
        holder.add(SystemConfig(key="hold", value="1"))
        holder.flush()
        victim.add(SystemConfig(key="lost", value="1"))
        with pytest.raises(OperationalError, match="database is locked"):
            commit_with_lock_report(victim)
        assert not victim.in_transaction()
        holder.rollback()
        assert victim.get(SystemConfig, "lost") is None
        victim.add(SystemConfig(key="after", value="1"))
        assert commit_with_lock_report(victim)
    with Session(engine) as check:
        assert check.scalars(select(SystemConfig.key)).one() == "after"


@pytest.mark.parametrize("direct_sql", [True, False])
def test_lock_at_commit_after_flush_or_direct_sql(engine: Engine, direct_sql: bool) -> None:
    # 回滚日志模式允许写入者先拿保留锁，已有读事务会阻塞它最后的 COMMIT。
    with engine.connect() as reader, Session(engine) as writer:
        reader.exec_driver_sql("BEGIN")
        reader.execute(select(SystemConfig.key)).all()
        if direct_sql:
            writer.execute(insert(SystemConfig).values(key="held", value="direct"))
        else:
            writer.add(SystemConfig(key="held", value="orm"))
            writer.flush()
        assert not (writer.new or writer.dirty or writer.deleted)
        with pytest.raises(OperationalError, match="database is locked"):
            commit_with_lock_report(writer)
        assert not writer.in_transaction()
        reader.rollback()
    with Session(engine) as check:
        assert check.get(SystemConfig, "held") is None


def test_redo_restores_the_actual_write_once(engine: Engine) -> None:
    with Session(engine) as holder, Session(engine) as db:
        holder.add(SystemConfig(key="lock"))
        holder.flush()
        db.add(SystemConfig(key="result", value="new"))

        def rebuild() -> None:
            assert not db.in_transaction()
            holder.rollback()
            db.add(SystemConfig(key="result", value="new"))

        redo = Mock(side_effect=rebuild)
        assert commit_with_lock_report(db, redo=redo)
        redo.assert_called_once_with()
        assert not db.in_transaction()
    with Session(engine) as check:
        assert check.scalars(select(SystemConfig.value)).one() == "new"


@pytest.mark.parametrize("partial", [True, False])
def test_incomplete_redo_ends_transaction(engine: Engine, partial: bool) -> None:
    with Session(engine) as holder, Session(engine) as db:
        holder.add(SystemConfig(key="lock"))
        holder.flush()
        db.add(SystemConfig(key="result"))

        def rebuild() -> None:
            holder.rollback()
            if partial:
                db.add(SystemConfig(key="incomplete"))
                db.flush()
                raise RuntimeError("重建中断")

        with pytest.raises(RuntimeError, match="重建中断" if partial else "未重建"):
            commit_with_lock_report(db, redo=rebuild)
        assert not db.in_transaction()
    with Session(engine) as check:
        assert check.scalar(select(SystemConfig)) is None


def test_sql_parameters_do_not_turn_integrity_error_into_busy(engine: Engine) -> None:
    redo = Mock()
    with Session(engine) as db:
        db.add(SystemConfig(key="existing"))
        db.commit()
        db.add(SystemConfig(key="existing", value="database is locked"))
        with pytest.raises(IntegrityError):
            commit_with_lock_report(db, redo=redo)
        redo.assert_not_called()
        assert not db.in_transaction()
