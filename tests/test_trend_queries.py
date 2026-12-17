"""板块趋势和热度榜单的时间范围、读取列、名次和查询预算。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex

from app.api import dashboard as routes
from app.db import database, repository, trend_repository
from app.db.models import (
    TREND_WINDOW_INDEXES,
    BaiduHotItem,
    DouhotWord,
    User,
    WeiboHotItem,
    XianyuDaily,
    XianyuItem,
)
from app.services import keyword_agent, keyword_watch

TODAY = datetime.fromisoformat("2026-12-16 08:00:00")
BOARDS = {
    "weibo": (WeiboHotItem, "captured_at", "heat", repository.weibo_heat_series),
    "baidu": (BaiduHotItem, "captured_at", "heat", repository.baidu_heat_series),
    "douhot": (DouhotWord, "created_at", "score", repository.douhot_score_series),
}


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(trend_repository, "_cutoff", lambda days: TODAY - timedelta(days=days))
    engine = create_engine("sqlite://")
    try:
        database.Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


@pytest.fixture
def reads(db: Session) -> list[tuple[str, tuple]]:
    queries: list[tuple[str, tuple]] = []

    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def _record(_conn: object, _cur: object, stmt: str, params: tuple, *_: object) -> None:
        if stmt.startswith("SELECT"):
            queries.append((stmt, params))

    return queries


@pytest.mark.parametrize("platform", BOARDS)
def test_window_boundary_order_and_projected_columns(db: Session, reads: list[tuple[str, tuple]], platform: str) -> None:
    model, ts, metric, load = BOARDS[platform]
    cutoff = TODAY - timedelta(days=7)
    for uid, title, score, at in [(1, "甲", 10, TODAY), (1, "乙", 25, TODAY), (2, "甲", 60, TODAY),
                                  (1, "甲", 20, cutoff), (1, "甲", 99, cutoff - timedelta(seconds=1))]:
        db.add(model(user_id=uid, title=title, **{metric: score, ts: at}))
    db.commit()
    assert load(db, 1, titles=[]) == {} and not reads
    assert load(db, 1, titles=["甲", "甲"]) == {"甲": [(TODAY, 10), (cutoff, 20)]}
    assert len(reads) == 1 and reads[0][1].count("甲") == 1
    assert len(reads[0][0].split("FROM")[0].split(",")) == 3
    assert list(load(db, 1)) == ["甲", "乙"]
    assert list(load(db, 1, days=1)["甲"]) == [(TODAY, 10)]
    assert not db.identity_map


@pytest.mark.parametrize("platform", BOARDS)
def test_full_window_keeps_insert_order_and_rechecks_backfills(
    db: Session, reads: list[tuple[str, tuple]], platform: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, ts, metric, load = BOARDS[platform]
    since = TODAY - timedelta(days=7)
    earlier = since - timedelta(microseconds=1)
    records = [(2, "他人", 10, TODAY), (1, "过期", 1, earlier), (1, "甲", 2, TODAY),
               (1, "回填旧数据", 3, earlier), (2, "甲", 4, TODAY), (1, "乙", 5, since),
               (1, "甲", 6, since), (1, "乙", 7, since)]
    for uid, title, score, at in records:
        db.add(model(user_id=uid, title=title, **{ts: at, metric: score}))
    db.commit()
    cutoff = Mock(return_value=since)
    monkeypatch.setattr(trend_repository, "_cutoff", cutoff)
    series = load(db, 1)
    assert list(series.items()) == [("甲", [(TODAY, 2), (since, 6)]), ("乙", [(since, 5), (since, 7)])]
    cutoff.assert_called_once_with(7)
    assert len(reads) == 1 and "min(" in reads[0][0].lower()
    assert load(db, 3) == {}
    assert load(db, 1, titles=["甲"]) == {"甲": series["甲"]}
    assert len(reads) == 3 and "min(" not in reads[-1][0].lower()


@pytest.mark.parametrize("platform", BOARDS)
def test_leaderboard_does_not_load_offscreen_titles(db: Session, reads: list[tuple[str, tuple]],
                                                    platform: str, monkeypatch: pytest.MonkeyPatch) -> None:
    model, ts, metric, _ = BOARDS[platform]
    for name, value in [("甲", 10), ("未上榜", 60), ("乙", 30), ("甲", 20), ("甲", 35)]:
        db.add(model(user_id=1, title=name, **{metric: value, ts: TODAY}))
    db.add(model(user_id=2, title="甲", **{metric: 1000, ts: TODAY}))
    db.commit()
    analyze = Mock(wraps=keyword_agent.analyze)
    monkeypatch.setattr(keyword_agent, "analyze", analyze)
    result = keyword_watch.platform_view(db, 1, platform, top_n=3)
    assert len(reads) == 2 and " IN (" in reads[1][0] and set(reads[1][1][-2:]) == {"甲", "乙"}
    assert analyze.call_count == 2
    assert [(r["name"], r["points"], r["rank"], r["score"]) for r in result["items"]] == [
        ("甲", 3, 1, 35), ("甲", 3, 2, 20), ("乙", 1, 3, 30),
    ]
    assert keyword_watch.platform_view(db, 3, platform) == {"platform": platform, "items": [], "count": 0}
    assert len(reads) == 3
    assert keyword_watch.platform_view(db, 1, platform, 0)["items"] == []
    assert len(reads) == 3


def test_daily_order_empty_titles_and_resource_deduplication(db: Session, reads: list[tuple[str, tuple]]) -> None:
    for i, (item_id, title) in enumerate([("a", "课程教程"), ("b", "课程教程秒发"), ("c", "")]):
        db.add(XianyuItem(user_id=1, item_id=item_id, title=title, hit_keywords=5-i))
    for item_id, title, day, value in [("c", "", 0, 30), ("c", "", 30, 10), ("c", "", 31, 1),
                                        ("a", "课程教程", 0, 3), ("d", "课程教程", 0, 8),
                                        ("x", " ", 0, 4), ("b", "课程教程秒发", 1, 9)]:
        db.add(XianyuDaily(user_id=1, item_id=item_id, title=title, want_count=value,
                           snap_date=(TODAY - timedelta(days=day)).date().isoformat()))
    db.commit()
    result = keyword_watch.platform_view(db, 1, "xianyu", 2)
    assert len(reads) == 2 and set(reads[1][1][-2:]) == {"课程教程", "c"}
    assert [(item["name"], item["points"]) for item in result["items"]] == [("课程教程", 2), ("c", 2)]
    data = repository.xianyu_want_series(db, 1)
    assert data["c"] == [("2026-11-16", 10), ("2026-12-16", 30)]
    assert data["课程教程"] == [("2026-12-16", 3), ("2026-12-16", 8)]
    assert " " in data and "课程教程秒发" in data
    assert repository.xianyu_want_series(db, 1, titles=[]) == {}
    assert len(reads) == 3


def test_full_platform_agent_keeps_stable_ties_and_all_samples(db: Session) -> None:
    for name in ["先出现", "后出现", "第三名"]:
        db.add_all([WeiboHotItem(user_id=1, title=name, captured_at=TODAY, heat=i) for i in (10, 20)])
    db.add(WeiboHotItem(user_id=1, title="只有一个点", captured_at=TODAY, heat=500))
    db.commit()
    items = keyword_watch.platform_agent(db, 1, 2)["weibo"]
    assert [item["title"] for item in items] == ["先出现", "后出现"]
    assert all(item["series"] == [10, 20] for item in items)


def test_legacy_indexes_idempotent_and_independent(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = db.get_bind()
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    for index in TREND_WINDOW_INDEXES:
        index.drop(engine)
        assert index.name in str(CreateIndex(index).compile(dialect=mysql.dialect()))
    with monkeypatch.context() as patch:
        patch.setattr(TREND_WINDOW_INDEXES[0], "create", Mock(side_effect=RuntimeError("模拟建索引失败")))
        database._migrate()
        assert all(index.name in {i["name"] for i in inspect(engine).get_indexes(index.table.name)}
                   for index in TREND_WINDOW_INDEXES[1:])
    database._migrate()
    database._migrate()
    for index in TREND_WINDOW_INDEXES:
        matches = [i for i in inspect(engine).get_indexes(index.table.name) if i["name"] == index.name]
        assert [i["column_names"] for i in matches] == [list(index.columns.keys())]


def test_mysql_series_queries_compile(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    call = Mock(wraps=db.execute)
    monkeypatch.setattr(db, "execute", call)
    for loader in (repository.weibo_heat_series, repository.baidu_heat_series, repository.douhot_score_series,
                   repository.xianyu_want_series):
        assert loader(db, 1, titles=["甲"]) == {}
        stmt = call.call_args.args[0]
        sql = str(stmt.compile(dialect=mysql.dialect(), compile_kwargs={"render_postcompile": True}))
        assert " IN (" in sql and "user_id =" in sql
        assert stmt.get_execution_options()["yield_per"] > 0


def test_errors_and_invalid_platform_remain_distinct() -> None:
    db = Mock(spec=Session)
    db.scalars.side_effect = db.execute.side_effect = OperationalError("driver details", {}, ValueError())
    user = User(id=1)
    with pytest.raises(HTTPException) as invalid:
        routes.platform_view("invalid", user, db)
    assert invalid.value.status_code == 400
    db.execute.assert_not_called()
    with pytest.raises(HTTPException) as error:
        routes.platform_view("weibo", user, db)
    assert error.value.status_code == 500 and error.value.detail == "读取板块趋势失败，请稍后重试"
    with pytest.raises(HTTPException) as error:
        routes.platform_agent(user, db)
    assert error.value.status_code == 500 and error.value.detail == "读取多平台预测失败，请稍后重试"
