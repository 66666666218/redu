"""临时库和可控时钟验证 SQL 诊断：不等待慢查询，不使用实际业务数据。"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from sqlalchemy import Connection, Engine, create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db import config_repository, database, query_monitor, sqlite_watchdog
from config.settings import Settings


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    db = create_engine(f"sqlite:///{tmp_path / 'not_for_logs.db'}")
    try:
        yield db
    finally:
        db.dispose()


def test_threshold_and_single_registration(engine: Engine, caplog: pytest.LogCaptureFixture,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Mock(side_effect=[0, 499_999_999, 1_000_000_000, 1_500_000_000])
    location = Mock(return_value="-")
    monkeypatch.setattr(query_monitor, "_location", location)
    for _ in range(2):
        query_monitor.install(engine, threshold_ms=500, clock=clock)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
        location.assert_not_called()
        assert not caplog.messages
        assert conn.exec_driver_sql("  select ? /* private_sql */", ("private_arg",)).scalar_one() == "private_arg"
    location.assert_called_once()
    assert clock.call_count == 4
    assert caplog.messages == ["慢 SQL op=SELECT result=ok duration_ms=500 batch=0 source=- suppressed=0"]


def test_failure_redacted_separate_from_success_and_reusable(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    clock = Mock(side_effect=[0, 2_000_000, 2_000_000, 5_000_000, 6_000_000, 10_000_000, 11_000_000, 11_000_001])
    query_monitor.install(engine, threshold_ms=1, clock=clock)
    with Session(engine) as session:
        with pytest.raises(OperationalError, match="no such table"):
            config_repository.read_value(session, "private_value")
        session.rollback()
        conn = session.connection()
        assert conn.exec_driver_sql("SELECT 'private_literal'").scalar_one() == "private_literal"
        with pytest.raises(OperationalError, match="syntax error"):
            conn.exec_driver_sql("PRIVATE_SYNTAX ?", ("private_arg",))
        assert conn.exec_driver_sql("SELECT 2").scalar_one() == 2
    assert len(caplog.messages) == 3
    assert "op=SELECT result=error duration_ms=2" in caplog.messages[0]
    assert "source=app.db.config_repository:" in caplog.messages[0]
    assert "op=SELECT result=ok duration_ms=3" in caplog.messages[1]
    assert "op=OTHER result=error duration_ms=4" in caplog.messages[2]
    for secret in ("private_", "not_for_logs", "no such table", "system_config", "syntax error", str(Path.cwd())):
        assert secret.lower() not in caplog.text.lower()
    assert all(record.exc_info is None for record in caplog.records)


def test_batch_and_cooldown_summary(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE data(value TEXT)")
    now = 0
    query_monitor.install(engine, threshold_ms=5, clock=lambda: now)

    @event.listens_for(engine, "before_cursor_execute")
    def advance(*_args: object) -> None:
        nonlocal now
        now += 5_000_000

    with engine.begin() as conn:
        for _ in range(3):
            conn.exec_driver_sql("INSERT INTO data VALUES (?)", [("private_a",), ("private_b",)])
        assert conn.exec_driver_sql("SELECT count(*) FROM data").scalar_one() == 6
        now = 60_000_000_000
        conn.exec_driver_sql("INSERT INTO data VALUES ('private_c')")
    assert len(caplog.messages) == 3
    assert "op=INSERT result=ok duration_ms=5 batch=1" in caplog.messages[0]
    assert "op=SELECT" in caplog.messages[1]
    assert "batch=0" in caplog.messages[2] and "suppressed=2" in caplog.messages[2]
    assert "private_" not in caplog.text


def test_nested_execution_has_separate_timer(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    clock = Mock(side_effect=[0, 1_000_000, 1_100_000, 9_000_000])
    query_monitor.install(engine, threshold_ms=1, clock=clock)

    @event.listens_for(engine, "before_cursor_execute")
    def nested(conn: Connection, _cursor: object, statement: str, *_args: object) -> None:
        if statement == "SELECT 1":
            assert conn.exec_driver_sql("SELECT 2").scalar_one() == 2

    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
    assert len(caplog.messages) == 1 and "duration_ms=9" in caplog.text


def test_concurrent_execution_per_context(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    state = threading.local()
    barrier = threading.Barrier(2)
    query_monitor.install(engine, threshold_ms=10, clock=lambda: state.now)

    @event.listens_for(engine, "before_cursor_execute")
    def rendezvous(*_args: object) -> None:
        barrier.wait(5)
        state.now += state.duration

    def run(slow: bool) -> int:
        state.now = 0 if slow else 99_000_000_000
        state.duration = 12_000_000 if slow else 1_000_000
        with engine.connect() as conn:
            return conn.exec_driver_sql("SELECT 1").scalar_one()

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run, slow) for slow in (True, False)]
        assert [f.result(timeout=10) for f in jobs] == [1, 1]
    assert len(caplog.messages) == 1 and "duration_ms=12" in caplog.text


def test_monitor_failure_cannot_change_db_result_or_exception(
    engine: Engine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Mock(side_effect=[0, 1_000_000, 2_000_000, 4_000_000])
    query_monitor.install(engine, threshold_ms=1, clock=clock)
    monkeypatch.setattr(query_monitor, "_location", Mock(side_effect=RuntimeError("private_detail")))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT 3").scalar_one() == 3
        with pytest.raises(OperationalError, match="no such table"):
            conn.exec_driver_sql("SELECT * FROM private_table")
    assert "监测回调异常" in caplog.text and "private" not in caplog.text


def test_slow_write_diagnostics_excluded_from_cursor_duration(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0
    install = query_monitor.install

    def sample_stack() -> str:
        nonlocal now
        now += 2_000_000_000
        return "demo"

    def timed_install(engine: Engine, *, threshold_ms: int) -> None:
        install(engine, threshold_ms=threshold_ms, clock=lambda: now)

    monkeypatch.setattr(query_monitor, "install", timed_install)
    monkeypatch.setattr(sqlite_watchdog, "_caller_stack", sample_stack)
    db = database._create_configured_engine(Settings(_env_file=None, database_url="sqlite://"))
    try:
        with db.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE demo(id INTEGER)")
            conn.exec_driver_sql("INSERT INTO demo VALUES (1)")
        assert now == 2_000_000_000 and "慢 SQL" not in caplog.text
    finally:
        db.dispose()


def test_settings_and_application_installation() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, db_slow_sql_ms=-1)
    for threshold in (0, 500):
        settings = Settings(_env_file=None, database_url="sqlite://", db_slow_sql_ms=threshold)
        db = database._create_configured_engine(settings)
        try:
            assert len(db.dispatch.before_cursor_execute) == int(bool(threshold))
            assert len(db.dispatch.after_cursor_execute) == 1 + int(bool(threshold))  # 原写锁监测始终保留。
        finally:
            db.dispose()
