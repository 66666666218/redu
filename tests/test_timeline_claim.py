"""推送时段的数据库抢占和发送边界。所有发送均由替身接管。"""
from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db import database
from app.db import push_task_repository as tasks
from app.db.config_repository import lock_config, read_value
from app.db.models import PushTask, SystemConfig
from app.services import push_timeline as pt

NOW = datetime.fromisoformat("2026-12-15 07:30:00")


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'timeline.db'}")
    try:
        SystemConfig.__table__.create(engine)
        PushTask.__table__.create(engine)
        factory = sessionmaker(engine, expire_on_commit=False, autoflush=False)
        monkeypatch.setattr("app.db.get_session_local", lambda: factory)
        monkeypatch.setattr(pt, "_instance_role", lambda: "all")
        monkeypatch.setattr(pt, "_run", lambda *args: pytest.fail("意外触发推送"))
        yield factory
    finally:
        engine.dispose()


def test_concurrent_first_tick(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    gate = Barrier(6, timeout=10)
    sent: list[str] = []
    monkeypatch.setattr(pt, "_run", lambda kind, settings: sent.append(kind) or 1)

    def run(index: int) -> list[str]:
        gate.wait()
        return pt.tick(when=NOW + timedelta(seconds=index))["ran"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(run, range(6)))
    assert results.count(["daily"]) == 1 and results.count([]) == 5
    assert sent == ["daily"]


def test_claim_committed_before_send_even_on_failure(sessions: sessionmaker[Session],
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    observations: list[object] = []
    with sessions() as db:
        def send(kind: str, settings: object) -> int:
            calls.append(kind)
            observations.append(db.in_transaction())
            if len(calls) == 1:
                with sessions() as other:
                    observations.append(read_value(other, pt._LAST_TICK_KEY))
                    observations.append(pt.tick(db=other, when=NOW))
            raise RuntimeError("模拟发送失败")

        monkeypatch.setattr(pt, "_run", send)
        assert pt.tick(db=db, when=NOW) == {"ran": [], "failed": ["daily"]}
        assert pt.tick(db=db, when=NOW) == {"ran": [], "failed": []}
    assert calls == ["daily"]
    assert observations == [False, "2026-12-15 07:30:00", {"ran": [], "failed": []}]


def test_old_session_and_late_tick_cannot_rewind(sessions: sessionmaker[Session],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(pt, "_run", lambda kind, settings: sent.append(kind) or 1)
    with sessions() as old:
        pt.tick(db=old, when=NOW - timedelta(minutes=2))
        snapshot = old.get(SystemConfig, pt._LAST_TICK_KEY)
        old.commit()
        assert pt.tick(when=NOW + timedelta(minutes=1))["ran"] == ["daily"]
        assert snapshot is not None and snapshot.value.endswith("07:28:00")
        assert pt.tick(db=old, when=NOW - timedelta(minutes=1))["ran"] == []
        assert pt.tick(db=old, when=NOW)["ran"] == []
        assert read_value(old, pt._LAST_TICK_KEY) == "2026-12-15 07:31:00"
    assert sent == ["daily"]


@pytest.mark.parametrize("stage", ["load", "commit"])
def test_claim_failure_releases_window(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
                                       stage: str) -> None:
    sent: list[str] = []
    monkeypatch.setattr(pt, "_run", lambda kind, settings: sent.append(kind) or 1)
    pt.tick(when=NOW - timedelta(minutes=1))
    with sessions() as db, monkeypatch.context() as patch:
        patch.setattr(pt if stage == "load" else db, stage, Mock(side_effect=SQLAlchemyError("写入失败")))
        with pytest.raises(SQLAlchemyError):
            pt.tick(db=db, when=NOW)
        assert not db.in_transaction()
    assert sent == []
    with sessions() as db:
        assert db.get(PushTask, (NOW, "daily")) is None
        assert read_value(db, pt._LAST_TICK_KEY) == "2026-12-15 07:29:00"
    assert pt.tick(when=NOW + timedelta(minutes=1))["ran"] == ["daily"]
    assert sent == ["daily"]


def test_timezone_backfill_across_weekday(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(pt, "_run", lambda kind, settings: sent.append(kind) or 1)
    with sessions() as db:
        pt.save(db, {"kinds": {"daily": {"times": ["00:00"], "days": [2]}}})
        db.add(SystemConfig(key=pt._LAST_TICK_KEY, value="2026-12-14T15:58:00+00:00"))
        db.commit()
        assert pt.tick(db=db, when=datetime.fromisoformat("2026-12-14T16:01:00+00:00"))["ran"] == ["daily"]
        assert read_value(db, pt._LAST_TICK_KEY) == "2026-12-15 00:01:00"
    assert sent == ["daily"]


def test_invalid_cursor_checks_only_current_minute(sessions: sessionmaker[Session]) -> None:
    with sessions() as db:
        db.add(SystemConfig(key=pt._LAST_TICK_KEY, value="异常时间"))
        db.commit()
        assert pt.tick(db=db, when=NOW + timedelta(minutes=1))["ran"] == []
        assert read_value(db, pt._LAST_TICK_KEY) == "2026-12-15 07:31:00"


def test_mysql_locks_config_and_reads_current_value() -> None:
    db = Mock(spec=Session)
    dialect = mysql.dialect()
    db.get_bind.return_value.dialect = dialect
    lock_config(db, pt._LAST_TICK_KEY)
    sql = str(db.execute.call_args.args[0].compile(dialect=dialect))
    assert "ON DUPLICATE KEY UPDATE" in sql
    stmt = db.scalars.call_args.args[0]
    assert str(stmt.compile(dialect=dialect)).endswith("FOR UPDATE")
    assert stmt.get_execution_options()["populate_existing"]


def test_config_save_rolls_back_on_failure(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    with sessions() as db:
        with monkeypatch.context() as patch:
            patch.setattr(db, "commit", Mock(side_effect=SQLAlchemyError("无法保存")))
            with pytest.raises(SQLAlchemyError):
                pt.save(db, {"kinds": {"daily": {"times": []}}})
        assert not db.in_transaction()
        assert read_value(db, pt._KEY) is None
        assert pt.save(db, {"kinds": {"daily": {"times": []}}})["kinds"]["daily"]["enabled"] is False


def _task(sessions: sessionmaker[Session], kind: str = "daily") -> PushTask:
    with sessions() as db:
        return db.scalars(select(PushTask).where(PushTask.scheduled_at == NOW, PushTask.kind == kind)).one()


@pytest.mark.parametrize("delay", [0, 9, 10])
def test_resume_after_committed_window(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
                                       delay: int) -> None:
    with sessions() as first:
        assert pt._claim_window(first, NOW, "all") == [tasks.TaskKey(NOW, "daily")]
        assert not first.in_transaction()
    pending = _task(sessions)
    assert pending.status == "pending" and pending.started_at is None and pending.created_at == NOW
    send = Mock(return_value=pt.JobResult(True, count=2))
    monkeypatch.setattr(pt, "_run", send)
    restart = NOW + timedelta(minutes=delay, seconds=23)
    out = pt.tick(when=restart)
    saved = _task(sessions)
    assert saved.finished_at == restart and saved.created_at == NOW
    if delay == 10:
        assert saved.status == "expired" and saved.started_at is None and saved.result_count is None
        send.assert_not_called()
        assert out == {"ran": [], "failed": []}
    else:
        assert saved.status == "succeeded" and saved.started_at == restart and saved.result_count == 2
        send.assert_called_once_with("daily", None)
        assert out == {"ran": ["daily"], "failed": []}


def test_crash_mid_batch_only_recovers_unstarted(sessions: sessionmaker[Session],
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(pt.PUSH_KINDS["hotrank"], "times", ["07:30"])
    send = Mock(side_effect=[SystemExit(), pt.JobResult(True, count=1)])
    monkeypatch.setattr(pt, "_run", send)
    with pytest.raises(SystemExit):
        pt.tick(when=NOW)
    assert _task(sessions).status == "running" and _task(sessions).finished_at is None
    assert _task(sessions, "hotrank").status == "pending"
    assert pt.tick(when=NOW)["ran"] == ["hotrank"]
    assert pt.tick(when=NOW + timedelta(hours=1)) == {"ran": [], "failed": []}
    assert [c.args[0] for c in send.call_args_list] == ["daily", "hotrank"]
    assert _task(sessions).status == "running" and _task(sessions, "hotrank").status == "succeeded"


def test_second_task_rechecks_schedule(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(pt.PUSH_KINDS["hotrank"], "times", ["07:30"])
    sent: list[str] = []

    def send(kind: str, settings: object) -> int:
        sent.append(kind)
        with sessions() as other:
            pt.save(other, {"kinds": {"hotrank": {"enabled": False}}})
        return 1

    monkeypatch.setattr(pt, "_run", send)
    assert pt.tick(when=NOW) == {"ran": ["daily"], "failed": []}
    assert sent == ["daily"]
    assert _task(sessions, "hotrank").status == "cancelled"
    assert _task(sessions, "hotrank").started_at is None


def test_stale_candidates_cannot_start(sessions: sessionmaker[Session]) -> None:
    with sessions() as db:
        key, = pt._claim_window(db, NOW, "all")
        assert not pt._start_task(db, key, "all", NOW + timedelta(minutes=10))
        assert not db.in_transaction()
    assert _task(sessions).status == "expired"


def test_recovery_respects_role_and_clock(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    with sessions() as db:
        pt._claim_window(db, NOW, "hotspot")
    send = Mock(return_value=1)
    monkeypatch.setattr(pt, "_run", send)
    monkeypatch.setattr(pt, "_instance_role", lambda: "wechat")
    assert pt.tick(when=NOW)["ran"] == []
    monkeypatch.setattr(pt, "_instance_role", lambda: "hotspot")
    assert pt.tick(when=NOW - timedelta(minutes=1))["ran"] == []
    assert _task(sessions).status == "pending"
    assert pt.tick(when=NOW)["ran"] == ["daily"]
    send.assert_called_once_with("daily", None)


@pytest.mark.parametrize(("result", "status", "count"), [
    (pt.JobResult(True, count=3), "succeeded", 3), (pt.JobResult(False, "出错", 2), "partial", 2),
    (pt.JobResult(False, "出错"), "failed", 0), (pt.JobResult(None), "skipped", 0),
    (RuntimeError("不应存入任务表"), "failed", None), (0, "skipped", 0), (None, "failed", None),
])
def test_rewind_preserves_results(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
                                  result: object, status: str, count: int | None) -> None:
    send = Mock(side_effect=[result])
    monkeypatch.setattr(pt, "_run", send)
    out = pt.tick(when=NOW)
    assert out["ran"] == (["daily"] if status == "succeeded" else [])
    assert out["failed"] == (["daily"] if status in ("failed", "partial") else [])
    with sessions.begin() as db:
        lock_config(db, pt._LAST_TICK_KEY).value = "2026-12-15 07:29:00"
    assert pt.tick(when=NOW + timedelta(minutes=1)) == {"ran": [], "failed": []}
    saved = _task(sessions)
    assert saved.status == status and saved.result_count == count and saved.finished_at == NOW
    send.assert_called_once_with("daily", None)


@pytest.mark.parametrize("fail_at", [2, 3])
def test_commit_error_isolated_per_task(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
                                        fail_at: int) -> None:
    monkeypatch.setitem(pt.PUSH_KINDS["hotrank"], "times", ["07:30"])
    send = Mock(return_value=1)
    monkeypatch.setattr(pt, "_run", send)
    with sessions() as db:
        original_commit = db.commit
        commits = 0

        def fail_once() -> None:
            nonlocal commits
            commits += 1
            if commits == fail_at:
                raise SQLAlchemyError("模拟提交失败")
            original_commit()

        monkeypatch.setattr(db, "commit", fail_once)
        assert pt.tick(db=db, when=NOW) == {"ran": ["hotrank"], "failed": ["daily"]}
        assert not db.in_transaction()
    assert _task(sessions).status == ("pending" if fail_at == 2 else "running")
    assert pt.tick(when=NOW)["ran"] == (["daily"] if fail_at == 2 else [])
    assert sorted(c.args[0] for c in send.call_args_list) == ["daily", "hotrank"]


def test_competing_workers_with_identical_pending_list(sessions: sessionmaker[Session],
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    gate = Barrier(6, timeout=10)
    send = Mock(return_value=1)
    monkeypatch.setattr(pt, "_run", send)

    def compete(_: int) -> str:
        with sessions() as db:
            key, = pt._claim_window(db, NOW, "all")
            gate.wait()
            return pt._dispatch(db, key, "all", None, NOW)

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(compete, range(6)))
    assert outcomes.count("succeeded") == 1 and outcomes.count("skipped") == 5
    assert _task(sessions).result_count == 1
    send.assert_called_once_with("daily", None)


def test_mysql_duplicate_does_not_reset_status() -> None:
    db = Mock(spec=Session)
    dialect = mysql.dialect()
    db.get_bind.return_value.dialect = dialect
    key = tasks.TaskKey(NOW, "daily")
    tasks.enqueue(db, key, NOW)
    sql = str(db.execute.call_args.args[0].compile(dialect=dialect))
    assert sql.split("ON DUPLICATE KEY UPDATE ")[1] == "kind = push_tasks.kind"
    db.execute.return_value.rowcount = 1
    assert tasks.claim_task(db, key, NOW)
    stmt = db.execute.call_args.args[0].compile(dialect=dialect)
    assert "push_tasks.status =" in str(stmt) and "pending" in stmt.params.values()
    tasks.finish_task(db, key, NOW, "succeeded", 1)
    assert "running" in db.execute.call_args.args[0].compile(dialect=dialect).params.values()


def test_init_db_adds_tasks_to_old_database(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    try:
        SystemConfig.__table__.create(engine)
        with Session(engine) as db:
            lock_config(db, pt._LAST_TICK_KEY).value = "2026-12-15 07:29:00"
            db.commit()
        database.init_db()
        database.init_db()
        assert inspect(engine).get_pk_constraint("push_tasks")["constrained_columns"] == ["scheduled_at", "kind"]
        with Session(engine) as db:
            assert read_value(db, pt._LAST_TICK_KEY) == "2026-12-15 07:29:00"
    finally:
        engine.dispose()


@pytest.mark.parametrize(("error", "committed"), [
    (OperationalError(None, None, RuntimeError("database is locked")), False),
    (OperationalError(None, None, RuntimeError(1205, "lock wait")), False),
    (OperationalError(None, None, RuntimeError(1213, "deadlock")), False),
    (OperationalError(None, None, RuntimeError("invalidated"), connection_invalidated=True), True),
])
def test_retry_only_final_write_or_recognize_lost_receipt(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, error: OperationalError, committed: bool,
) -> None:
    send = Mock(return_value=pt.JobResult(False, "部分失败", 2))
    monkeypatch.setattr(pt, "_run", send)
    finish = Mock(wraps=tasks.finish_task)
    monkeypatch.setattr(tasks, "finish_task", finish)
    with sessions() as db:
        commit = db.commit

        def check_released(_: float) -> None:
            assert not db.in_transaction()

        sleep = Mock(side_effect=check_released)
        monkeypatch.setattr(tasks, "sleep", sleep)

        def fail_on_result() -> None:
            if not finish.called or committed:
                commit()
            if finish.called:
                raise error

        monkeypatch.setattr(db, "commit", fail_on_result)
        assert pt.tick(db=db, when=NOW)["failed"] == ["daily"]
        assert not db.in_transaction()
    saved = _task(sessions)
    assert (saved.status, saved.result_count, saved.finished_at) == ("partial", 2, NOW)
    assert finish.call_count == (1 if committed else 2)
    assert pt.tick(when=NOW) == {"ran": [], "failed": []}
    sleep.assert_called_once()
    send.assert_called_once()


@pytest.mark.parametrize(("code", "tries"), [(1213, 2), (1054, 1)])
def test_bounded_result_write_failure_never_repeats_send(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, code: int, tries: int,
) -> None:
    send = Mock(return_value=1)
    monkeypatch.setattr(pt, "_run", send)
    monkeypatch.setattr(tasks, "sleep", Mock())
    finish = Mock(side_effect=OperationalError(None, None, RuntimeError(code, "模拟写入失败")))
    monkeypatch.setattr(tasks, "finish_task", finish)
    assert pt.tick(when=NOW)["failed"] == ["daily"]
    assert finish.call_count == tries
    assert _task(sessions).status == "running"
    assert pt.tick(when=NOW) == {"ran": [], "failed": []}
    send.assert_called_once()


def test_retry_cannot_overwrite_a_conflicting_result(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def conflict(_: float) -> None:
        with sessions.begin() as other:
            tasks.finish_task(other, tasks.TaskKey(NOW, "daily"), NOW, "partial", 4)

    monkeypatch.setattr(tasks, "sleep", conflict)
    with sessions() as db:
        key, = pt._claim_window(db, NOW, "all")
        assert pt._start_task(db, key, "all", NOW)
        monkeypatch.setattr(db, "commit", Mock(side_effect=OperationalError(None, None, RuntimeError(1213))))
        with pytest.raises(RuntimeError, match="状态已变化"):
            tasks.commit_result(db, key, NOW, "succeeded", 1)
        assert not db.in_transaction()
    assert _task(sessions).result_count == 4
