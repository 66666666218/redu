"""进程内的数据库引擎与会话工厂只发布一次，不暴露未初始化的连接池。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.db import database
from config.settings import Settings


@pytest.fixture
def url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    uri = f"sqlite:///{tmp_path / 'startup.db'}"
    settings = Settings(_env_file=None, database_url=uri)
    monkeypatch.setattr(database, "get_settings", lambda: settings)
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)
    return uri


def test_concurrent_startup_publishes_one_ready_engine_and_factory(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    pool_count = 8
    gate = threading.Barrier(pool_count)
    installing = threading.Event()
    resume = threading.Event()
    created: list[Engine] = []

    def create(uri: str, **kwargs: object) -> Engine:
        assert uri == url
        engine = create_engine(uri, **kwargs)
        created.append(engine)
        return engine

    def install(_engine: Engine) -> None:
        installing.set()
        assert resume.wait(5)

    def worker(i: int) -> tuple[Engine, sessionmaker[Session]]:
        gate.wait(5)
        if i % 2:
            return database.get_engine(), database.get_session_local()
        factory = database.get_session_local()
        return database.get_engine(), factory

    hook = Mock(side_effect=install)
    monkeypatch.setattr(database, "create_engine", create)
    monkeypatch.setattr(database, "_install_write_tx_watchdog", hook)
    try:
        with ThreadPoolExecutor(max_workers=pool_count) as pool:
            work = [pool.submit(worker, i) for i in range(pool_count)]
            try:
                assert installing.wait(5)
                assert database._engine is None and database._SessionLocal is None
            finally:
                resume.set()
            results = [f.result(timeout=5) for f in work]
        engine, factory = results[0]
        assert created == [engine]
        hook.assert_called_once_with(engine)
        assert all(e is engine and f is factory for e, f in results)
        with factory() as session:
            assert session.get_bind() is engine
            assert session.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 30000
            assert session.connection().exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
    finally:
        for item in created:
            item.dispose()


def test_failed_initialization_disposes_unpublished_pool_and_allows_retry(
    url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = create_engine(url)
    ready = create_engine(url)
    dispose = Mock(wraps=failed.dispose)
    monkeypatch.setattr(failed, "dispose", dispose)
    monkeypatch.setattr(database, "create_engine", Mock(side_effect=[failed, ready]))
    monkeypatch.setattr(database, "_install_write_tx_watchdog", Mock(side_effect=[RuntimeError("模拟失败"), None]))
    try:
        with pytest.raises(RuntimeError, match="模拟失败"):
            database.get_session_local()
        assert database._engine is None and database._SessionLocal is None
        dispose.assert_called_once_with()
        with database.get_session_local()() as session:
            assert session.get_bind() is ready
    finally:
        ready.dispose()
