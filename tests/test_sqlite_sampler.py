"""写锁采样的并发、退出、重启、连接失效与数据库隔离。"""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import Connection, Engine, create_engine
from sqlalchemy.exc import OperationalError

from app.db import sqlite_watchdog
from app.db.sqlite_watchdog import WriteSampler, install


@pytest.fixture
def sampler() -> Iterator[WriteSampler]:
    service = WriteSampler(lambda: 60, period=0.01, idle=0.05)
    yield service
    worker = service.worker
    if worker is not None:
        worker.join(2)
        assert not worker.is_alive()
    assert not service.active


def _writer(stack: ExitStack, sampler: WriteSampler, path: Path | None = None) -> Connection:
    url = f"sqlite:///{path}" if path else "sqlite://"
    engine = create_engine(url, connect_args={"timeout": 0.01})
    stack.callback(engine.dispose)
    install(engine, sampler)
    conn = stack.enter_context(engine.connect())
    conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS example (id INTEGER)")
    return conn


def test_one_worker_for_multiple_engines_then_idle_and_restart(sampler: WriteSampler) -> None:
    with ExitStack() as stack:
        first, second = _writer(stack, sampler), _writer(stack, sampler)
        assert sampler.worker is None
        first.exec_driver_sql("INSERT INTO example VALUES (1)")
        original = sampler.snapshot(first.engine)[0]
        worker = sampler.worker
        assert worker is not None and worker.is_alive()
        first.exec_driver_sql("INSERT INTO example VALUES (2)")
        second.exec_driver_sql("INSERT INTO example VALUES (3)")
        assert sampler.worker is worker and len(sampler.active) == 2
        assert sampler.snapshot(first.engine) == [original]
        assert "INSERT INTO example" not in original.stack
        assert not sampler.snapshot(first.engine, first)
        first.commit()
        assert not sampler.snapshot(first.engine) and len(sampler.active) == 1
        second.rollback()
        worker.join(2)
        assert not worker.is_alive() and sampler.worker is None
        first.exec_driver_sql("INSERT INTO example VALUES (4)")
        assert sampler.worker is not None and sampler.worker is not worker
        first.invalidate()
        assert not sampler.active


def test_concurrent_first_writes_share_one_sampler(sampler: WriteSampler) -> None:
    count = 8
    gate = threading.Barrier(count)

    def write() -> threading.Thread | None:
        with ExitStack() as stack:
            conn = _writer(stack, sampler)
            gate.wait(5)
            conn.exec_driver_sql("INSERT INTO example VALUES (1)")
            gate.wait(5)
            return sampler.worker

    with ThreadPoolExecutor(max_workers=count) as pool:
        jobs = [pool.submit(write) for _ in range(count)]
        workers = [f.result(timeout=10) for f in jobs]
    assert workers[0] is not None and len(set(workers)) == 1
    assert not sampler.active


def test_same_database_only_for_lock_report(
    sampler: WriteSampler, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    def other_database(connection: Connection) -> None:
        connection.exec_driver_sql("INSERT INTO example VALUES (2)")

    def actual_holder(connection: Connection) -> None:
        connection.exec_driver_sql("INSERT INTO example VALUES (1)")

    with ExitStack() as stack:
        other = _writer(stack, sampler, tmp_path / "other.db")
        first = _writer(stack, sampler, tmp_path / "same.db")
        victim = _writer(stack, sampler, tmp_path / "same.db")
        other_database(other)
        actual_holder(first)
        assert len(sampler.snapshot(victim.engine, victim)) == 1
        with caplog.at_level(logging.ERROR, logger="app.db.database"), pytest.raises(OperationalError):
            victim.exec_driver_sql("INSERT INTO example VALUES (3)")
        assert "actual_holder" in caplog.text and "other_database" not in caplog.text
        assert victim not in sampler.active


def test_repeated_install_does_not_duplicate_listeners(sampler: WriteSampler) -> None:
    engine: Engine = create_engine("sqlite://")
    try:
        for _ in range(4):
            install(engine, sampler)
        assert len(engine.dispatch.after_cursor_execute) == 1
        assert len(engine.dispatch.rollback) == 1
        assert sampler.worker is None
    finally:
        engine.dispose()


def test_failed_monitoring_does_not_break_writes(sampler: WriteSampler, monkeypatch: pytest.MonkeyPatch) -> None:
    with ExitStack() as stack:
        conn = _writer(stack, sampler)
        with monkeypatch.context() as patch:
            patch.setattr(sqlite_watchdog.traceback, "extract_stack", Mock(side_effect=OSError("模拟诊断失败")))
            patch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("模拟线程启动失败")))
            conn.exec_driver_sql("INSERT INTO example VALUES (1)")
            assert "OSError" in sampler.snapshot(conn.engine)[0].stack
            conn.commit()
        assert not sampler.active
        conn.exec_driver_sql("INSERT INTO example VALUES (2)")
        assert sampler.worker is not None and sampler.worker.is_alive()
        conn.commit()
        assert conn.exec_driver_sql("SELECT count(*) FROM example").scalar_one() == 2
