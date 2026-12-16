"""关注分析的查询次数、边界、升级和接口错误契约。"""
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

from app import admin
from app.api import admin as admin_api
from app.api import collect
from app.db import database
from app.db.models import WATCH_SERIES_INDEX, DouhotWatch, DouhotWatchSnap, User
from app.db.watch_repository import _history_query, all_watch_histories, watch_histories
from app.services.keyword_watch import watch_analytics


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    try:
        database.Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _watch(keyword: str, **kwargs: object) -> DouhotWatch:
    return DouhotWatch(**({"user_id": 1, "list_type": "word", "keyword": keyword} | kwargs))


def _snap(keyword: str, score: float, **kwargs: object) -> DouhotWatchSnap:
    return DouhotWatchSnap(**({"user_id": 1, "list_type": "word", "keyword": keyword, "score": score} | kwargs))


def test_single_query_and_complete_groups(db: Session) -> None:
    db.add_all([_watch(str(n)) for n in range(100)])
    db.add_all([_snap("0", i) for i in range(1025)])
    db.add_all([_snap(str(i), i) for i in range(1, 99)])
    db.commit()
    statements: list[str] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda _, __, sql, *a: statements.append(sql))
    rows = watch_analytics("douhot", db, 1)
    assert len(statements) == 1
    assert [r["keyword"] for r in rows] == [str(i) for i in range(100)]
    assert rows[0]["series"] == list(range(1025))
    assert rows[98]["series"] == [98]
    assert rows[99]["points"] == 0 and rows[99]["series"] == []
    assert not db.identity_map


def test_watch_scope_and_shared_filters(db: Session) -> None:
    db.add_all([
        _watch("同词"), _watch("同词", list_type="topic", filter_keyword="甲", date_window=1),
        _watch("同词", list_type="topic", filter_keyword="乙", date_window=24),
        _watch("同词", section="baidu"), _watch("同词", user_id=2),
        _snap("同词", 15), _snap("同词", 23), _snap("同词", 80, user_id=2),
        _snap("同词", 90, list_type="search"), _snap("同词", 100, section="baidu"),
        _snap("同词", 3, list_type="topic", entry_title="主题", trend_growth=1.25),
        _snap("同词", 6, list_type="topic", entry_title="主题", trend_growth=0),
        _snap("同词", 2, list_type="topic", entry_title="新主题", trend_growth=1.5),
    ])
    db.commit()
    user = User(id=1)
    rows = collect.watch_analytics("douhot", user, db)
    assert rows == collect.douhot_watch_analytics(user, db)
    assert [row["filter_keyword"] for row in rows] == ["", "甲", "乙"]
    assert [row["date_window"] for row in rows] == [None, 1, 24]
    assert rows[0]["series"] == [15, 23]
    assert rows[1]["entries"] == rows[2]["entries"]
    assert [(e["title"], e["points"], e["growth"]) for e in rows[1]["entries"]] == [
        ("新主题", 1, 1.5), ("主题", 2, 0),
    ]
    assert rows[1]["trend_overview"] == "2主题 · 升1 · 新1"
    assert watch_analytics("baidu", db, 1)[0]["series"] == [100]
    assert watch_analytics("douhot", db, 2)[0]["series"] == [80]
    assert watch_analytics("douhot", db, 3) == []


def test_window_boundary_and_enabled_users(db: Session) -> None:
    start = datetime.fromisoformat("2026-12-09 08:00:00")
    db.add_all([
        User(id=1, username="one", password_hash="x"), User(id=2, username="two", password_hash="x", enabled=False),
        _watch("边界"), _watch("历史", list_type="video"), _watch("停用", user_id=2),
        _snap("边界", 8, captured_at=start), _snap("边界", 9, captured_at=start - timedelta(seconds=1)),
        _snap("历史", 7, list_type="video", captured_at=start - timedelta(seconds=1)),
    ])
    db.commit()
    rows = list(all_watch_histories(db, enabled_only=True, since=start))
    assert [(w.keyword, [p.score for p in points]) for w, points in rows] == [("边界", [8]), ("历史", [])]
    assert [w.user_id for w, _ in all_watch_histories(db, enabled_only=False)] == [1, 1, 2]
    assert [w.keyword for w, _ in watch_histories(db, 1, list_types=("topic", "video"))] == ["历史"]
    assert list(watch_histories(db, 1, list_types=())) == []


def test_admin_insights_do_not_merge_same_keyword_across_sections(db: Session) -> None:
    db.add_all([_watch("甲"), _watch("甲", section="weibo")])
    db.add_all([_snap("甲", v) for v in [1000, 1100, 1300, 1800, 2600]])
    db.add_all([_snap("甲", v, section="weibo") for v in [2000, 1500, 1000, 500]])
    db.commit()
    statements: list[str] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda _, __, sql, *a: statements.append(sql))
    result = admin.insights(db)
    assert sum("douhot_watch_snap" in s for s in statements) == 1
    assert result["stats"]["burst"] == 1
    assert result["burst"][0]["points"] == 5


def test_legacy_table_gets_index_in_first_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE douhot_watch_snap (id INTEGER PRIMARY KEY, user_id INTEGER, "
                                 "list_type VARCHAR(32), keyword VARCHAR(128))")
            conn.exec_driver_sql("INSERT INTO douhot_watch_snap VALUES (3, 1, 'word', '旧词')")
        for _ in range(2):
            database._migrate()
            indexes = inspect(engine).get_indexes("douhot_watch_snap")
            assert [(i["name"], i["column_names"]) for i in indexes] == [
                (WATCH_SERIES_INDEX.name, ["user_id", "section", "list_type", "keyword", "id"]),
            ]
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT section, keyword FROM douhot_watch_snap").one() == ("douhot", "旧词")
    finally:
        engine.dispose()


def test_watch_index_plan_and_mysql_compilation(db: Session) -> None:
    stmt = _history_query(None).where(DouhotWatch.user_id == 1, DouhotWatch.section == "douhot")
    sql = str(stmt.compile(db.get_bind(), compile_kwargs={"literal_binds": True}))
    plan = db.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + sql).all()
    assert any("ix_watch_snap_series" in row[-1] for row in plan)
    assert "LEFT OUTER JOIN" in str(stmt.compile(dialect=mysql.dialect()))
    assert "ix_watch_snap_series" in str(CreateIndex(WATCH_SERIES_INDEX).compile(dialect=mysql.dialect()))


@pytest.mark.parametrize("endpoint", ["douhot", "watch", "admin"])
def test_read_errors_have_stable_messages(endpoint: str) -> None:
    db = Mock(spec=Session)
    db.execute.side_effect = db.scalar.side_effect = OperationalError("private SQL", {}, RuntimeError("db"))
    user = User(id=1)
    with pytest.raises(HTTPException) as exc:
        if endpoint == "douhot":
            collect.douhot_watch_analytics(user, db)
        elif endpoint == "watch":
            collect.watch_analytics("weibo", user, db)
        else:
            admin_api.admin_insights(user, db)
    assert exc.value.status_code == 500
    assert exc.value.detail == ("读取智能体洞察失败，请稍后重试" if endpoint == "admin" else "读取关注趋势失败，请稍后重试")
