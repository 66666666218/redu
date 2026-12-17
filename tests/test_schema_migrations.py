"""升级旧库时隔离建索引、补列和一次性文章回填。"""
from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, Engine, create_engine, event, inspect
from sqlalchemy.pool import QueuePool

from app.db import database


@pytest.fixture(params=["memory", "single"])
def legacy(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    options = {} if request.param == "memory" else {
        "poolclass": QueuePool, "pool_size": 1, "max_overflow": 0, "pool_timeout": 0.1,
    }
    engine = create_engine("sqlite://", **options)
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE wechat_articles (id INTEGER PRIMARY KEY, user_id INTEGER, "
                                 "created_at DATETIME, url VARCHAR(500))")
            conn.exec_driver_sql("INSERT INTO wechat_articles VALUES (1, 1, '2026-12-15 12:00:00', 'a')")
        yield engine
    finally:
        engine.dispose()


def _articles(engine: Engine) -> list[tuple]:
    with engine.connect() as conn:
        return [tuple(row) for row in conn.exec_driver_sql(
            "SELECT id, pushed_at FROM wechat_articles ORDER BY id")]


def test_first_upgrade_backfills_only_legacy_articles(legacy: Engine) -> None:
    database._migrate()
    assert _articles(legacy) == [(1, "2026-12-15 12:00:00")]
    indexes = {i["name"] for i in inspect(legacy).get_indexes("wechat_articles")}
    assert {"ix_wa_user_created", "ix_wa_user_url", "ix_wa_user_pushed"} <= indexes
    with legacy.begin() as conn:
        conn.exec_driver_sql("INSERT INTO wechat_articles (id, user_id, created_at) "
                             "VALUES (2, 2, '2026-12-16 12:00:00')")
    database._migrate()
    assert _articles(legacy) == [(1, "2026-12-15 12:00:00"), (2, None)]


def test_backfill_excludes_new_ids_and_preserves_recorded_receipts(legacy: Engine) -> None:
    def insert_during_upgrade(conn: Connection, _cursor: object, sql: str, *_args: object) -> None:
        if sql.startswith("ALTER TABLE wechat_articles ADD COLUMN pushed_at "):
            conn.exec_driver_sql("INSERT INTO wechat_articles (id, user_id, created_at) "
                                 "VALUES (2, 2, '2026-12-16 12:00:00')")
            conn.exec_driver_sql("UPDATE wechat_articles SET pushed_at = '2026-12-15 13:00:00' WHERE id = 1")

    event.listen(legacy, "after_cursor_execute", insert_during_upgrade)
    try:
        database._migrate()
    finally:
        event.remove(legacy, "after_cursor_execute", insert_during_upgrade)
    assert _articles(legacy) == [(1, "2026-12-15 13:00:00"), (2, None)]


def test_failed_backfill_rolls_back_sqlite_column_for_retry(legacy: Engine) -> None:
    with legacy.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail_backfill BEFORE UPDATE ON wechat_articles "
                             "BEGIN SELECT RAISE(ABORT, 'test'); END")
    database._migrate()
    columns = {col["name"] for col in inspect(legacy).get_columns("wechat_articles")}
    assert "pushed_at" not in columns and "ai_skipped_at" in columns
    with legacy.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER fail_backfill")
    database._migrate()
    assert _articles(legacy) == [(1, "2026-12-15 12:00:00")]


def test_failed_legacy_index_does_not_undo_backfill_or_stop_other_indexes(legacy: Engine) -> None:
    def fail_one(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        if sql.startswith("CREATE INDEX ix_wa_user_url "):
            raise RuntimeError("模拟建索引失败")

    event.listen(legacy, "before_cursor_execute", fail_one)
    try:
        database._migrate()
    finally:
        event.remove(legacy, "before_cursor_execute", fail_one)
    assert _articles(legacy) == [(1, "2026-12-15 12:00:00")]
    indexes = {i["name"] for i in inspect(legacy).get_indexes("wechat_articles")}
    assert "ix_wa_user_url" not in indexes and "ix_wa_user_pushed" in indexes
    database._migrate()
    assert "ix_wa_user_url" in {i["name"] for i in inspect(legacy).get_indexes("wechat_articles")}


@pytest.mark.parametrize("kind", ["legacy", "other_table", "other_columns", "non_unique", "partial"])
def test_only_original_watch_unique_index_is_retired(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    table = "other" if kind == "other_table" else "douhot_watch"
    cols = "keyword" if kind == "other_columns" else "user_id, list_type, keyword"
    unique = "" if kind == "non_unique" else "UNIQUE"
    where = " WHERE user_id > 1" if kind == "partial" else ""
    try:
        with engine.begin() as conn:
            for name in ("douhot_watch", "other"):
                conn.exec_driver_sql(f"CREATE TABLE {name} (user_id INT, list_type TEXT, keyword TEXT)")
            conn.exec_driver_sql(f"CREATE {unique} INDEX uq_watch ON {table}({cols}){where}")
        database._migrate()
        names = {idx["name"] for idx in inspect(engine).get_indexes(table)}
        assert ("uq_watch" not in names) == (kind == "legacy")
    finally:
        engine.dispose()
