"""用真实事务验证心跳写入，多会话不共享 ORM 缓存。"""
from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Session, sessionmaker

from app.db import database
from app.db.heartbeat_repository import record_heartbeat, register_heartbeat
from app.db.models import JobHeartbeat
from app.services import scheduler

NOW = datetime.fromisoformat("2026-12-15 10:00:00")


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'heartbeats.db'}")
    try:
        JobHeartbeat.__table__.create(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "get_session_local", lambda: factory)
        yield factory
    finally:
        engine.dispose()


def test_concurrent_first_writes_and_registration(sessions: sessionmaker[Session]) -> None:
    barrier = Barrier(8, timeout=10)

    def worker(index: int) -> None:
        barrier.wait()
        if index < 2:
            scheduler._register_beat("job")
        else:
            for _ in range(4):
                scheduler._beat("job", index % 2 == 0, "失败", index)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))
    with sessions() as db:
        row = db.get(JobHeartbeat, "job")
        assert row is not None and row.first_seen_at is not None
        assert (row.run_count, row.error_count) == (24, 12)
        assert row.last_ok_at is not None and row.last_run_at >= row.last_ok_at


def test_stale_session_cannot_overwrite_counters(sessions: sessionmaker[Session],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler._beat("job", False, "首次")
    with sessions() as old:
        snapshot = old.get(JobHeartbeat, "job")
        old.commit()
        scheduler._beat("job", False, "第二次")
        assert snapshot is not None and snapshot.run_count == 1
        monkeypatch.setattr(database, "get_session_local", lambda: lambda: old)
        scheduler._beat("job", False, "第三次")
    with sessions() as db:
        row = db.get(JobHeartbeat, "job")
        assert row is not None and (row.run_count, row.error_count) == (3, 3)


def test_out_of_order_and_skipped_runs(sessions: sessionmaker[Session]) -> None:
    earlier = NOW - timedelta(minutes=1)
    later = NOW + timedelta(minutes=1)
    with sessions.begin() as db:
        register_heartbeat(db, "job", earlier)
        record_heartbeat(db, "job", NOW, False, "错" * 300, 0)
        record_heartbeat(db, "job", earlier, True, duration_ms=100)
        register_heartbeat(db, "job", later)
        record_heartbeat(db, "job", later, None)
    with sessions.begin() as db:
        row = db.get(JobHeartbeat, "job")
        assert row is not None and row.first_seen_at == earlier
        assert (row.run_count, row.error_count) == (3, 1)
        assert (row.last_ok_at, row.last_run_at) == (earlier, later)
        assert row.last_error == "错" * 255 and row.last_duration_ms == 0
        record_heartbeat(db, "job", later, True, duration_ms=1)
        record_heartbeat(db, "job", NOW, False, "迟到", 10)
        record_heartbeat(db, "job", earlier, True)
    with sessions() as db:
        row = db.get(JobHeartbeat, "job")
        assert row is not None and row.last_ok_at == row.last_run_at == later
        assert row.last_error == "" and row.last_duration_ms == 1
        assert (row.run_count, row.error_count) == (6, 2)


def test_registration_after_execution(sessions: sessionmaker[Session]) -> None:
    with sessions.begin() as db:
        record_heartbeat(db, "job", NOW, True)
        register_heartbeat(db, "job", NOW + timedelta(hours=1))
    with sessions() as db:
        row = db.get(JobHeartbeat, "job")
        assert row is not None and row.first_seen_at == NOW
        assert row.run_count == 1 and row.last_ok_at == NOW


def test_mysql_uses_original_run_time_before_assigning_it() -> None:
    db = Mock(spec=Session)
    dialect = mysql.dialect()
    db.get_bind.return_value.dialect = dialect
    record_heartbeat(db, "job", NOW, True, duration_ms=0)
    sql = str(db.execute.call_args.args[0].compile(dialect=dialect))
    update = sql.split("ON DUPLICATE KEY UPDATE ")[1]
    assert update.index("last_error =") < update.index("last_run_at =")
    assert update.index("last_duration_ms =") < update.index("last_run_at =")
    register_heartbeat(db, "job", NOW)
    sql = str(db.execute.call_args.args[0].compile(dialect=dialect))
    assert "ON DUPLICATE KEY UPDATE first_seen_at = coalesce(" in sql
