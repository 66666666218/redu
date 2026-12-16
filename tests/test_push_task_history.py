"""推送记录的权限、展示状态和只读边界。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import admin as permissions
from app.api import admin
from app.auth import get_current_user
from app.db import push_task_repository as tasks
from app.db.models import PushTask, SystemConfig, User
from app.services import push_task_history as history
from app.services import push_timeline as pt

URL = "/api/admin/push-tasks"
NOW = datetime.fromisoformat("2026-12-16 08:00:00")


@pytest.fixture
def sessions() -> Iterator[sessionmaker[Session]]:
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    try:
        PushTask.__table__.create(engine)
        SystemConfig.__table__.create(engine)
        yield sessionmaker(engine, expire_on_commit=False, autoflush=False)
    finally:
        engine.dispose()


@pytest.fixture
def http(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    def get_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[admin.get_db] = get_db
    app.dependency_overrides[get_current_user] = lambda: User(id=1, role="operator")
    monkeypatch.setattr(history, "local_time", lambda when: NOW)
    with TestClient(app) as client:
        yield client


def test_requires_log_permission(http: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert http.get(URL).json() == {"items": [], "as_of": "2026-12-16T08:00:00", "has_more": False}
    monkeypatch.setitem(permissions.PERMS, "operator", {"dashboard.view"})
    assert http.get(URL).status_code == 403
    http.app.dependency_overrides[get_current_user] = lambda: User(id=1, role="admin")
    assert http.get(URL).status_code == 200
    http.app.dependency_overrides[get_current_user] = lambda: User(id=1, role="user")
    assert http.get(URL).status_code == 403
    del http.app.dependency_overrides[get_current_user]
    assert http.get(URL).status_code == 401


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"limit": "x"}, {"attention_only": "x"}])
def test_bad_query(http: TestClient, params: dict) -> None:
    assert http.get(URL, params=params).status_code == 422


def test_history_reflects_job_result_without_private_text(http: TestClient, sessions: sessionmaker[Session],
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pt, "_instance_role", lambda: "all")
    send = Mock(return_value=pt.JobResult(False, "渠道异常的内部详情", count=2))
    monkeypatch.setattr(pt, "_run", send)
    with sessions() as db:
        assert pt.tick(db=db, when=NOW - timedelta(minutes=30))["failed"] == ["daily"]
    response = http.get(URL, params={"attention_only": True})
    assert response.status_code == 200
    assert response.json()["items"] == [{
        "kind": "daily", "label": "热点日报", "status": "partial", "unit": "条消息", "result_count": 2,
        "scheduled_at": "2026-12-16T07:30:00", "created_at": "2026-12-16T07:30:00",
        "started_at": "2026-12-16T07:30:00", "finished_at": "2026-12-16T07:30:00",
    }]
    send.assert_called_once_with("daily", None)


def test_filter_before_limit_and_stable_order(http: TestClient, sessions: sessionmaker[Session]) -> None:
    with sessions.begin() as db:
        for idx, state in enumerate(["succeeded", "skipped", "cancelled", "failed", "partial", "expired"]):
            moment = NOW - timedelta(minutes=idx)
            db.add(PushTask(kind="daily", created_at=moment, status=state, scheduled_at=moment))
        db.add(PushTask(kind="weekly", created_at=NOW, status="succeeded", scheduled_at=NOW))
    page = http.get(URL, params={"limit": 2}).json()
    assert page["has_more"] and [i["kind"] for i in page["items"]] == ["weekly", "daily"]
    assert page["items"][0]["unit"] == "封邮件"
    filtered = http.get(URL, params={"limit": 2, "attention_only": True}).json()
    assert filtered["has_more"] and [i["status"] for i in filtered["items"]] == ["failed", "partial"]
    full = http.get(URL, params={"limit": 3, "attention_only": True}).json()
    assert len(full["items"]) == 3 and not full["has_more"]


def test_timeouts_are_read_only_and_late_completion_allowed(http: TestClient, sessions: sessionmaker[Session]) -> None:
    started = NOW - timedelta(minutes=30)
    key = tasks.TaskKey(started, "agent")
    with sessions.begin() as db:
        for kind, offset in [("agent", 30), ("review", 29), ("daily", 10), ("hotrank", 9)]:
            at = NOW - timedelta(minutes=offset)
            tasks.enqueue(db, tasks.TaskKey(at, kind), at)
            if offset > 10:
                assert tasks.claim_task(db, tasks.TaskKey(at, kind), at)
    data = http.get(URL).json()["items"]
    assert [row["status"] for row in data] == ["pending", "expired", "running", "unknown"]
    alerts = http.get(URL, params={"attention_only": True}).json()["items"]
    assert [row["kind"] for row in alerts] == ["daily", "agent"]
    assert all(row["finished_at"] is None and row["result_count"] is None for row in alerts)
    with sessions.begin() as db:
        assert db.get(PushTask, (NOW - timedelta(minutes=10), "daily")).status == "pending"
        assert db.get(PushTask, key).status == "running"
        tasks.finish_task(db, key, NOW, "succeeded", 2)
    item = http.get(URL).json()["items"][-1]
    assert item["status"] == "succeeded" and item["result_count"] == 2 and item["unit"] == "位用户"


def test_query_error_is_generic(http: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history, "recent_tasks", Mock(side_effect=SQLAlchemyError("内部错误")))
    res = http.get(URL)
    assert res.status_code == 500 and res.json() == {"detail": "读取推送执行记录失败，请稍后重试"}


def test_attention_filter_compiles_for_mysql() -> None:
    db = Mock(spec=Session)
    db.execute.return_value = []
    tasks.recent_tasks(db, limit=11, attention_only=True, expired_before=NOW, unconfirmed_before=NOW)
    sql = str(db.execute.call_args.args[0].compile(dialect=mysql.dialect()))
    assert "WHERE CASE" in sql and "ORDER BY push_tasks.scheduled_at DESC, push_tasks.kind DESC" in sql
    assert "LIMIT" in sql
