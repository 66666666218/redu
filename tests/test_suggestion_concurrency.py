"""模型生成期间允许其他会话先提交，落库时必须按最新冷却和监控额度复核。"""
from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import AlertRecord, DouhotWatch, HotspotSuggestion, SystemConfig
from app.services import hotspot_agent as agent
from app.services.hotspot_selection import Plan
from config.settings import Settings


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'suggestions.db'}")
    try:
        for model in (SystemConfig, HotspotSuggestion, AlertRecord, DouhotWatch):
            model.__table__.create(engine)
        for name in ("_resonance", "_library_evidence", "_cross_platform_evidence", "_opportunity"):
            monkeypatch.setattr(agent, name, lambda *a: None)
        monkeypatch.setattr(agent, "_supply_articles", lambda *a: [])
        monkeypatch.setattr("app.services.niche_fit.assess_many", lambda pool: pool)
        monkeypatch.setattr("app.services.resource_library.dead_links",
                            lambda *a: SimpleNamespace(is_dead=lambda url: False))
        monkeypatch.setattr(agent.requests, "post", lambda *a, **kw: pytest.fail("测试不得请求外部模型"))
        yield sessionmaker(engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()


def _settings() -> Settings:
    return Settings(_env_file=None, is_dev=True, hotspot_agent_enabled=True, deepseek_api_key="test",
                    hotspot_agent_llm_top=5, hotspot_agent_top_n=5)


def _plans(fresh: list[dict], prefix: str = "") -> list[Plan]:
    return [Plan(h, {"resource": h["keyword"] + "教程", "keywords": [prefix + h["keyword"]]}) for h in fresh]


def _memory(db: Session, key: str) -> set[str]:
    state = db.get(SystemConfig, key)
    assert state is not None
    return set(json.loads(state.value))


@pytest.mark.parametrize("existing", [False, True])
def test_burst_merges_concurrent_results(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
                                        existing: bool) -> None:
    key = "hotspot_agent_burst_1"
    settings = _settings()
    if existing:
        with sessions.begin() as seed:
            seed.add(SystemConfig(key=key, value="{}"))
    calls: list[str] = []

    def model(db: Session, uid: int, st: Settings, fresh: list[dict], supply: list, *, burst: bool) -> list[Plan]:
        calls.append(fresh[0]["keyword"])
        if len(calls) == 1:
            with sessions() as other:
                agent.burst_plan(other, uid, ["录音入门", "ps图层"], st, notify=True)
        return _plans(fresh)

    monkeypatch.setattr(agent, "_model_choices", model)
    with sessions() as db:
        old = db.get(SystemConfig, key)
        detail = agent.burst_plan(db, 1, ["PS 图层", "图像调色"], settings, notify=True)
        assert detail and "图像调色" in detail and "图层" not in detail
        assert calls == ["PS 图层", "录音入门"]
        if old is not None:
            assert "录音入门" in old.value
        assert not db.in_transaction()
    with sessions() as check:
        assert _memory(check, key) == {"ps图层", "录音入门", "图像调色"}
        assert list(check.scalars(select(HotspotSuggestion.keyword).order_by(HotspotSuggestion.id))) == [
            "录音入门", "ps图层", "图像调色"]
        first, second = check.scalars(select(AlertRecord).order_by(AlertRecord.id))
        assert "等2个" in first.keyword and "图像调色" in second.keyword and "等2个" not in second.keyword
        assert second.reason == detail


def test_simultaneous_first_burst_writes_once(sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    gate = Barrier(2, timeout=10)
    settings = _settings()

    def model(db: Session, uid: int, st: Settings, fresh: list[dict], supply: list, *, burst: bool) -> list[Plan]:
        gate.wait()
        return _plans(fresh)

    def run() -> str | None:
        with sessions() as db:
            result = agent.burst_plan(db, 1, ["摄影构图"], settings, notify=True)
            assert not db.in_transaction()
            return result

    monkeypatch.setattr(agent, "_model_choices", model)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(run) for _ in range(2)]
        assert sum(bool(f.result()) for f in results) == 1
    with sessions() as db:
        assert db.scalars(select(HotspotSuggestion.keyword)).one() == "摄影构图"
        assert "摄影构图" in db.scalars(select(AlertRecord.keyword)).one()
        assert _memory(db, "hotspot_agent_burst_1") == {"摄影构图"}


@pytest.mark.parametrize("overlap", [True, False])
def test_scheduled_round_filters_watches_and_notices(sessions: sessionmaker[Session],
                                                    monkeypatch: pytest.MonkeyPatch, overlap: bool) -> None:
    settings = _settings()
    topics = ["构图指南", "录音入门"]
    second = ["构图指南", "图像调色", "剪辑入门"] if overlap else topics
    pools = iter([second, topics])
    monkeypatch.setattr(agent, "_candidate_pool", lambda *a: ([{"keyword": k} for k in next(pools)], {}, {}))
    today = datetime.now().astimezone().date().isoformat()
    key = "hotspot_agent_watchday_1"
    with sessions.begin() as seed:
        seed.add(SystemConfig(key=key, value=f"{today}|0"))

    def choose(db: Session, uid: int, st: Settings, fresh: list[dict], supply: list) -> list[Plan]:
        if db is outer:
            with sessions() as other:
                first = agent.run_hotspot_agent(other, uid, st)
                assert first["notified"] == 2
            return _plans(fresh, "后到")
        return _plans(fresh, "先到")

    monkeypatch.setattr(agent, "_choose_suggestions", choose)
    with sessions() as outer:
        stale = outer.get(SystemConfig, key)
        out = agent.run_hotspot_agent(outer, 1, settings)
        assert stale is not None and not outer.in_transaction()
    with sessions() as db:
        notices = list(db.scalars(select(AlertRecord).order_by(AlertRecord.id)))
        watches = set(db.scalars(select(DouhotWatch.keyword)))
        assert _memory(db, "hotspot_agent_last_1") == set(topics + second)
        assert db.scalars(select(SystemConfig.value).where(SystemConfig.key == key)).one() == f"{today}|{len(watches)}"
        if overlap:
            assert out["notified"] == out["plans"] == 2 and out["hotspots"] == 3
            assert len(notices) == 2 and "构图指南" not in notices[1].reason
            assert "2 条拉新选题" in notices[1].keyword
            assert watches == {"先到构图指南", "先到录音入门", "后到图像调色"}
        else:
            assert out["status"] == "all_duplicated" and len(notices) == 1
            assert watches == {"先到构图指南", "先到录音入门"}


def test_render_failure_releases_lock_and_separates_users_and_modes(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    monkeypatch.setattr(agent, "_candidate_pool", lambda *a: ([{"keyword": "调色"}], {}, {}))
    monkeypatch.setattr(agent, "_choose_suggestions", lambda db, uid, st, fresh, supply: _plans(fresh))
    monkeypatch.setattr(agent, "_model_choices", lambda db, uid, st, fresh, supply, **kw: _plans(fresh))
    with sessions() as db, monkeypatch.context() as patch:
        patch.setattr(agent.hotspot_output, "digest", Mock(side_effect=ValueError("渲染失败")))
        with pytest.raises(ValueError, match="渲染失败"):
            agent.run_hotspot_agent(db, 1, settings)
        assert not db.in_transaction()
        assert db.scalar(select(SystemConfig)) is None and db.scalar(select(HotspotSuggestion)) is None
        assert db.scalar(select(DouhotWatch)) is None
    with sessions() as db:
        assert agent.run_hotspot_agent(db, 1, settings)["notified"] == 1
        assert agent.burst_plan(db, 1, ["调色"], settings)
        assert agent.burst_plan(db, 2, ["调色"], settings)
        assert len(list(db.scalars(select(HotspotSuggestion)))) == 3
        assert len(list(db.scalars(select(AlertRecord)))) == 1
