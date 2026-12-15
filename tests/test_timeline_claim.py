"""推送时段的数据库抢占和发送边界。所有发送均由替身接管。"""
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
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db.config_repository import lock_config, read_value
from app.db.models import SystemConfig
from app.services import push_timeline as pt

NOW = datetime.fromisoformat("2026-12-15 07:30:00")


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'timeline.db'}")
    try:
        SystemConfig.__table__.create(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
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
