"""时段配置 HTTP 往返与历史异常配置兼容。"""
from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import dashboard
from app.db.models import SystemConfig, User
from app.services import push_timeline as pt
from app.services.timeline_config import merge_config

URL = "/api/push-timeline"


@pytest.fixture
def client() -> Iterator[TestClient]:
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    SystemConfig.__table__.create(engine)

    def session() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    app = FastAPI()
    app.include_router(dashboard.router)
    app.dependency_overrides[dashboard.get_db] = session
    app.dependency_overrides[dashboard.get_current_user] = lambda: User(id=1)
    try:
        with TestClient(app) as http:
            yield http
    finally:
        engine.dispose()


def test_normalized_values_match_the_scheduler(client: TestClient) -> None:
    spec = {"key": "daily", "times": [" 7:30 ", "17:30", "07:30", "25:00", "7:1", None, {}],
            "days": ["--1", " 2 ", 1, 2, True, -1, "²", {}, []], "role": "wechat", "enabled": "true"}
    response = client.put(URL, json={"kinds": [spec]})
    assert response.status_code == 200 and client.get(URL).json() == response.json()
    kinds = {item["key"]: item for item in response.json()["kinds"]}
    assert set(kinds) == set(pt.PUSH_KINDS)
    daily = kinds["daily"]
    assert daily["times"] == ["07:30", "17:30"] and daily["days"] == [1, 2]
    assert daily["enabled"] and daily["role"] == "hotspot"
    assert pt.due_kinds(datetime.fromisoformat("2026-12-15 07:30"), {"kinds": kinds}, "hotspot") == ["daily"]


@pytest.mark.parametrize("changes", [{"enabled": "false"}, {"enabled": "0"}, {"days": []},
                                     {"times": []}, {"days": [8, [], "--1"]}])
def test_disabled_states_are_explicit(client: TestClient, changes: dict) -> None:
    saved = client.put(URL, json={"kinds": [{"key": "daily", **changes}]})
    assert saved.status_code == 200 and client.get(URL).json() == saved.json()
    daily = next(k for k in saved.json()["kinds"] if k["key"] == "daily")
    assert daily["enabled"] is False


@pytest.mark.parametrize("items", [None, {}, [3], [{"key": "other"}], [{"key": "daily", "times": "7:30"}],
                                   [{"key": "daily", "days": 4}], [{"key": "daily", "enabled": "bad"}],
                                   [{"key": "daily"}, {"key": "daily"}]])
def test_invalid_write_preserves_current_config(client: TestClient, items: object) -> None:
    saved = client.put(URL, json={"kinds": [{"key": "daily", "times": ["21:00"]}]})
    assert saved.status_code == 200
    rejected = client.put(URL, json={"kinds": items})
    assert rejected.status_code == 400 and rejected.json()["detail"]
    assert client.get(URL).json() == saved.json()


@pytest.mark.parametrize("method", ["get", "put"])
def test_storage_failure_returns_stable_message(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                                method: str) -> None:
    monkeypatch.setattr(pt, "load" if method == "get" else "save", Mock(side_effect=RuntimeError("存储内部原因")))
    response = client.get(URL) if method == "get" else client.put(URL, json={"kinds": []})
    assert response.status_code == 500 and "存储内部原因" not in response.text
    assert "推送时段失败" in response.json()["detail"]


def test_invalid_legacy_kinds_are_isolated() -> None:
    engine = create_engine("sqlite://")
    try:
        SystemConfig.__table__.create(engine)
        with Session(engine) as db:
            legacy = {"kinds": {"daily": 1, "agent": {"days": {}}, "insight": {"times": False},
                                "hotrank": {"enabled": "false"}, "analysis": {"times": [" 9:30 "]}}}
            db.add(SystemConfig(key="push_timeline", value=json.dumps(legacy)))
            db.commit()
            kinds = pt.load(db)["kinds"]
            assert all(not kinds[k]["enabled"] for k in ["daily", "agent", "insight", "hotrank"])
            assert kinds["analysis"]["times"] == ["09:30"] and kinds["analysis"]["enabled"]
            assert kinds["weekly"]["enabled"]
            assert merge_config(["bad"]) == merge_config({"kinds": 1}) == merge_config(None)
    finally:
        engine.dispose()
