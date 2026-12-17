"""在合成 SQLite 备份上验证只读计划和索引检查，离线核对 MySQL 绑定及计划格式。"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import Connection, create_engine, event, insert
from sqlalchemy.dialects.mysql import pymysql

from app.db.database import Base
from app.db.models import DouhotWord
from app.db.query_indexes import _mysql_index
from app.db.query_plans import _compile_plan, _queries, _summarize, check_plans
from app.db.readonly import read_only_connection, reader_engine
from scripts.check_query_plans import main


@pytest.fixture
def backup(tmp_path: Path) -> Path:
    path = tmp_path / "榜单 #1.db"
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as conn:
            Base.metadata.create_all(conn)
            conn.exec_driver_sql("CREATE INDEX ix_wa_user_created ON wechat_articles(user_id,created_at)")
            conn.execute(insert(DouhotWord), [{"user_id": 10001, "title": "不应输出", "score": i} for i in range(200)])
    finally:
        engine.dispose()
    return path


def test_file_read_only_and_plans_without_business_data(backup: Path, capsys: pytest.CaptureFixture) -> None:
    original = backup.read_bytes()
    for samples in (0, 3):
        assert main(["--sqlite", str(backup), "--user-id", "10001", "--timings", str(samples)]) == 0
        output = capsys.readouterr().out
        assert all(value not in output for value in ("不应输出", "10001", "SELECT ", str(backup)))
        data = json.loads(output)
        assert data["dialect"] == "sqlite" and data["samples"] == samples
        assert len(data["indexes"]) == 9 and set(data["indexes"].values()) == {"ok"}
        assert "ix_douhot_title_score" in data["plans"]["insights.hot_words"]["indexes"]
        assert len(data["plans"]) == 13
        for name, plan in data["plans"].items():
            assert (plan["median_ms"] is not None) == bool(samples and name.startswith("dashboard."))
        for name, expected in [("items", "ix_xianyu_user_rank"), ("words", "ix_douhot_user_score"),
                               ("articles", "ix_wa_user_created")]:
            plan = data["plans"][f"dashboard.{name}"]
            assert expected in plan["indexes"] and not plan["extra_sort"]
        for name, expected in [("weibo", "ix_weibo_user_captured"), ("baidu", "ix_baidu_user_captured"),
                               ("douhot", "ix_douhot_user_created"), ("xianyu", "ix_xianyu_user_date")]:
            plan = data["plans"][f"trend.{name}"]
            assert expected in plan["indexes"] and not plan["extra_sort"]
        assert "ix_watch_snap_series" in data["plans"]["watch.douhot"]["indexes"]
        assert backup.read_bytes() == original


def test_default_only_explains_and_reads_metadata(backup: Path) -> None:
    sql: list[str] = []
    with read_only_connection(reader_engine(backup, None)) as conn:
        event.listen(conn, "before_cursor_execute", lambda _, __, stmt, *a: sql.append(stmt))
        check_plans(conn, 1)
        assert sum(s.startswith("EXPLAIN QUERY PLAN SELECT") for s in sql) == 13
        assert all(s.startswith("EXPLAIN") or "pragma_index_" in s for s in sql)
        sql.clear()
        check_plans(conn, 1, 2)
        regular = [s for s in sql if s.startswith("SELECT") and "pragma_index_" not in s]
        assert len(regular) == 10 and all("LIMIT" in s or "count(" in s for s in regular)


def test_wrong_direction_partial_and_missing_are_distinct(backup: Path, capsys: pytest.CaptureFixture) -> None:
    engine = create_engine(f"sqlite:///{backup}")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP INDEX ix_douhot_user_score")
            conn.exec_driver_sql("CREATE INDEX ix_douhot_user_score ON douhot_words(user_id, score ASC, id ASC)")
            conn.exec_driver_sql("DROP INDEX ix_wa_user_created")
            conn.exec_driver_sql("DROP INDEX ix_douhot_title_score")
            conn.exec_driver_sql("DROP INDEX ix_baidu_user_captured")
            conn.exec_driver_sql("CREATE INDEX ix_baidu_user_captured ON baidu_hot_items(user_id,captured_at) WHERE user_id=1")
    finally:
        engine.dispose()
    before = backup.read_bytes()
    assert main(["--sqlite", str(backup), "--user-id", "1"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["indexes"]["ix_wa_user_created"] == data["indexes"]["ix_douhot_title_score"] == "missing"
    assert data["indexes"]["ix_douhot_user_score"] == data["indexes"]["ix_baidu_user_captured"] == "mismatch"
    assert data["plans"]["dashboard.words"]["extra_sort"]
    assert backup.read_bytes() == before


@pytest.mark.parametrize("style", ["format", "pyformat"])
def test_mysql_bound_plans_and_redacted_summary(style: str) -> None:
    for query in _queries(10001).values():
        sql, args = _compile_plan(query, pymysql.dialect(paramstyle=style))
        assert sql.startswith("EXPLAIN FORMAT=TRADITIONAL SELECT") and "10001" not in sql
        assert args and isinstance(args, tuple if style == "format" else dict)
        if style == "format":
            assert sql.count("%s") == len(args)
    plan = _summarize([
        {"type": "ALL", "rows": 3500, "Extra": "Using temporary; Using filesort", "key": None},
        {"type": "ref", "rows": 20, "Extra": None, "key": "ix_rank"},
        {"type": "index", "rows": None, "Extra": "业务内容", "key": "ix_rank"},
    ], "mysql")
    assert plan.estimated_rows == [3500, 20] and plan.indexes == ["ix_rank"]
    assert plan.extra_sort and plan.temporary and plan.scans == 2 and "业务内容" not in str(plan)


def test_mysql_index_directions_and_prefixes() -> None:
    conn = Mock(spec=Connection)
    rows = conn.execute.return_value.all
    rows.return_value = [("user_id", "A", None), ("score", "D", None)]
    assert _mysql_index(conn, "words", "ranking") == [("user_id", False), ("score", True)]
    rows.return_value = [("title", "A", 12)]
    assert _mysql_index(conn, "words", "ranking") == []
    rows.return_value = []
    assert _mysql_index(conn, "words", "ranking") is None


def test_missing_target_incomplete_schema_and_redacted_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    path = tmp_path / "未配置.db"
    args = ["--sqlite", str(path), "--user-id", "1"]
    assert main(args) == 2 and not path.exists()
    path.touch()
    assert main(args) == 2 and path.read_bytes() == b""
    monkeypatch.setenv("PLAN_CHECK", "invalid://user:must-hide@localhost/sample")
    assert main(["--mysql-env", "PLAN_CHECK", "--user-id", "1"]) == 2
    error = capsys.readouterr().err
    assert all(text not in error for text in ("未配置.db", "must-hide", "SELECT", "localhost"))
    for extra in (["--timings", "11"], ["--timings", "-1"], ["--user-id", "0"], ["--mysql-env", "PLAN_CHECK"]):
        with pytest.raises(SystemExit) as exc:
            main([*args, *extra])
        assert exc.value.code == 2
