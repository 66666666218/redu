"""合成并发与临时 SQLite：观察连接池不应影响连接生命周期。"""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import QueuePool

from app.db import database, monitor_events, pool_monitor
from config.settings import Settings


@pytest.fixture
def engine(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> Iterator[Engine]:
    db = create_engine(f"sqlite:///{tmp_path / 'private_filename.db'}", pool_size=2, max_overflow=1, pool_timeout=0.05)
    caplog.set_level(logging.INFO, logger=pool_monitor.__name__)
    try:
        yield db
    finally:
        db.dispose()


def test_pressure_overflow_timeout_recovery_and_cooldown(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    clock = Mock(return_value=0)
    for _ in range(2):  # 34% 向上取整，第 2 条触发；重复安装不得重复记账。
        pool_monitor.install(engine, max_overflow=1, warn_percent=34, hold_ms=500, clock=clock)
    with engine.connect():
        assert not caplog.messages
        clock.return_value = 500_000_000
        with engine.connect(), engine.connect():
            with pytest.raises(PoolTimeout):
                engine.connect()
    assert caplog.messages == [
        "数据库连接池高占用 active=2 capacity=3 oldest_ms=500",
        "数据库连接池满载 active=3 capacity=3 oldest_ms=500",
        "数据库连接池占用恢复 active=1 capacity=3",
        "数据库连接长持有 held_ms=500 active=0 capacity=3",
    ]
    caplog.clear()
    with engine.connect(), engine.connect(), engine.connect():
        clock.return_value += 1_000_000_000
    assert not caplog.messages
    clock.return_value += 60_000_000_000
    with engine.connect(), engine.connect(), engine.connect():
        clock.return_value += 1_000_000_000
    assert len(caplog.messages) == 4
    assert "private_filename" not in caplog.text


@pytest.mark.parametrize("end", ["invalidate", "detach"])
def test_release_counted_once(engine: Engine, end: str, caplog: pytest.LogCaptureFixture) -> None:
    now = 0
    pool_monitor.install(engine, max_overflow=1, warn_percent=34, hold_ms=10, clock=lambda: now)
    with engine.connect(), engine.connect() as conn:
        now = 10_000_000
        getattr(conn, end)()
        assert "长持有 held_ms=10 active=1" in caplog.text
        assert "占用恢复 active=1" in caplog.text
    now += 60_000_000_000
    caplog.clear()
    with engine.connect():
        assert not caplog.messages


def test_engine_disposal_does_not_mix_loans(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    pool_monitor.install(engine, max_overflow=1, warn_percent=34, hold_ms=0)
    with engine.connect() as old:
        engine.dispose()
        with engine.connect():
            assert not caplog.messages
            with engine.connect():
                old.close()
                assert len(caplog.messages) == 1 and "active=2" in caplog.text
    assert len(caplog.messages) == 2 and "占用恢复 active=1" in caplog.text


def test_concurrent_checkout_and_return(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    pool_monitor.install(engine, max_overflow=1, warn_percent=50, hold_ms=0)
    barrier = threading.Barrier(3)

    def run() -> int:
        with engine.connect() as conn:
            barrier.wait(5)
            return conn.exec_driver_sql("SELECT 1").scalar_one()

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(run) for _ in range(3)]
        assert [f.result(timeout=10) for f in jobs] == [1, 1, 1]
    assert caplog.text.count("高占用") == caplog.text.count("满载") == caplog.text.count("占用恢复") == 1
    assert engine.pool.checkedout() == 0


def test_hold_only_resets_clock_on_reuse(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    now = 0
    pool_monitor.install(engine, max_overflow=1, warn_percent=0, hold_ms=100, clock=lambda: now)
    with engine.connect(), engine.connect(), engine.connect():
        now += 99_999_999
    now += 90_000_000_000
    with engine.connect():
        now += 100_000_000
    assert caplog.messages == ["数据库连接长持有 held_ms=100 active=0 capacity=3"]


def test_disabled_unbounded_and_thread_pools_install_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    register = Mock()
    monkeypatch.setattr(pool_monitor, "install_once", register)
    for options, overflow, percent in [({}, 0, 50), ({"pool_size": 0}, 0, 50),
                                       ({"pool_size": 1}, -1, 50), ({"pool_size": 1}, 1, 0)]:
        kwargs = dict(poolclass=QueuePool, max_overflow=overflow, **options) if options else {}
        db = create_engine("sqlite://", **kwargs)
        try:
            pool_monitor.install(db, max_overflow=overflow, warn_percent=percent, hold_ms=0)
        finally:
            db.dispose()
    register.assert_not_called()


def test_failed_install_rolls_back_and_can_retry(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    callback = Mock()
    monitor_events.install_once(engine, "demo", {"checkout": callback, "unknown_event": callback})
    with engine.connect():
        callback.assert_not_called()
    assert "监测未启用" in caplog.text
    monitor_events.install_once(engine, "demo", {"checkout": callback})
    with engine.connect():
        callback.assert_called_once()


def test_callback_failure_keeps_connection_usable(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    clock = Mock(side_effect=RuntimeError("private_detail"))
    pool_monitor.install(engine, max_overflow=1, warn_percent=50, hold_ms=0, clock=clock)
    for _ in range(2):
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT 42").scalar_one() == 42
    assert engine.pool.checkedout() == 0
    assert caplog.text.count("监测回调异常") == 1 and "private_detail" not in caplog.text


def test_settings_and_application_wiring(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, db_pool_warn_percent=101)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, db_pool_hold_warn_ms=-1)
    settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'demo.db'}", db_pool_warn_percent=1)
    db = database._create_configured_engine(settings)
    try:
        with db.connect():
            assert "高占用 active=1 capacity=35" in caplog.text
    finally:
        db.dispose()
