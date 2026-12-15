"""旧库检查使用独立 SQLite 文件，不能触发任何数据或结构修复。"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from app.db.models import EventMembership, PanRecruitWeekly
from app.db.upgrade_checks import _has_unique, check_upgrade
from scripts.check_upgrade import _engine, main


def _legacy(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE event_memberships (id INTEGER PRIMARY KEY, user_id INT, event_id INT,
                                            board TEXT, norm_title TEXT);
            INSERT INTO event_memberships VALUES (1,1,5,'a','甲'), (2,1,5,'a','甲'), (3,1,5,'a','甲'),
                 (4,2,5,'a','甲'), (5,1,5,'b','甲'), (6,1,6,'a','甲'), (7,1,5,'a','乙'), (8,1,5,'a','乙');
            CREATE TABLE pan_recruit_weekly (id INTEGER PRIMARY KEY, user_id INT, week_start DATETIME);
            INSERT INTO pan_recruit_weekly VALUES (1,1,'2025-12-29'), (2,1,'2026-01-04 23:59:59'),
                 (3,1,'2026-01-05'), (4,2,'2026-01-04');
            CREATE TABLE hotspot_suggestions (id INTEGER PRIMARY KEY);
        """)


def test_report_does_not_modify_legacy_file(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    path = tmp_path / "历史 #1.db"
    _legacy(path)
    before = path.read_bytes()
    for limit in (1, 0):
        assert main(["--sqlite", str(path), "--limit", str(limit)]) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["members"]["groups"] == 2 and report["members"]["excess_rows"] == 3
        assert report["weeks"]["groups"] == report["weeks"]["excess_rows"] == 1
        assert len(report["members"]["samples"]) == len(report["weeks"]["samples"]) == limit
        if limit:
            assert report["weeks"]["samples"][0]["week_start"] == "2025-12-29"
            assert report["members"]["samples"][0]["rows"] == 3
        assert not report["member_unique"] and not report["week_unique"]
        warnings = " ".join(report["warnings"])
        for name in ("事件成员业务唯一约束", "周录", "recruits", "pan_recruit_weekly.channels",
                     "hotspot_suggestions.repost_version", "hotspot_suggestions.draft"):
            assert name in warnings
        assert report["invalid_channels"]["rows"] == report["invalid_totals"]["rows"] == 0
        assert path.read_bytes() == before
    engine = _engine(path, None)
    with engine.connect() as conn, pytest.raises(OperationalError, match="readonly"):
        conn.exec_driver_sql("CREATE TABLE unexpected (id INT)")
    engine.dispose()


def test_missing_targets_are_not_created(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    path = tmp_path / "missing.db"
    assert main(["--sqlite", str(path)]) == 2
    assert not path.exists()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE event_memberships (id INT)")
    assert main(["--sqlite", str(path)]) == 2
    assert len(json.loads(capsys.readouterr().out)["incomplete"]) == 2


def test_current_tables_and_partial_index() -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        EventMembership.__table__.create(conn)
        PanRecruitWeekly.__table__.create(conn)
        report = check_upgrade(conn)
        assert report.exit_code == 0 and report.member_unique and report.week_unique and not report.warnings
        conn.exec_driver_sql("DROP TABLE event_memberships")
        conn.exec_driver_sql("CREATE TABLE event_memberships (id INT, user_id INT, event_id INT, board TEXT, norm_title TEXT)")
        conn.exec_driver_sql("CREATE UNIQUE INDEX partial_key ON event_memberships(user_id,event_id,board,norm_title) WHERE user_id=1")
        report = check_upgrade(conn)
        assert report.exit_code == 0 and not report.member_unique and report.warnings


def test_bad_config_is_redacted(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setenv("CHECK_DB_URL", "unsupported://user:example-password@invalid/db")
    assert main(["--mysql-env", "CHECK_DB_URL"]) == 2
    assert "example-password" not in capsys.readouterr().err


@pytest.mark.parametrize("limit", [0, 1, 5])
def test_invalid_dates_do_not_hide_valid_conflicts(tmp_path: Path, capsys: pytest.CaptureFixture, limit: int) -> None:
    path = tmp_path / "旧库.db"
    _legacy(path)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            ALTER TABLE pan_recruit_weekly ADD COLUMN recruits INT DEFAULT 3;
            ALTER TABLE pan_recruit_weekly ADD COLUMN channels TEXT DEFAULT '';
            ALTER TABLE pan_recruit_weekly ADD COLUMN note TEXT DEFAULT '隐藏备注';
            INSERT INTO pan_recruit_weekly(id,user_id,week_start,recruits,channels) VALUES
                (5,1,'2025-12-30 坏日期',-1,'隐藏渠道'), (6,1,NULL,0,'{}'),
                (7,1,'2026-01-11T23:59:59.500000',2,'{"do":1}'), (8,2,'20260105',2,'null'),
                (9,2,'2026-02-29',4,'{"do":4}');
            CREATE TABLE hotspot_events (id INTEGER PRIMARY KEY);
        """)
    before = path.read_bytes()
    assert main(["--sqlite", str(path), "--limit", str(limit)]) == 2
    output = capsys.readouterr().out
    assert "隐藏" not in output and "坏日期" not in output
    report = json.loads(output)
    assert report["incomplete"] and report["members"]["groups"] == 2
    # 坏日期夹在同组两条记录中间，分组不能提前结束。
    assert report["weeks"]["groups"] == report["weeks"]["excess_rows"] == 2
    assert report["invalid_dates"]["rows"] == 4
    assert report["invalid_channels"]["rows"] == 3
    assert report["invalid_totals"]["rows"] == 1
    for key in ("invalid_dates", "invalid_totals", "invalid_channels"):
        assert len(report[key]["samples"]) == min(limit, report[key]["rows"])
    if limit == 5:
        assert {r["id"] for r in report["invalid_dates"]["samples"]} == {5, 6, 8, 9}
        assert {r["reason"] for r in report["invalid_channels"]["samples"]} == {"invalid_channels", "total_mismatch"}
        assert report["invalid_totals"]["samples"] == [{"user_id": 1, "id": 5, "reason": "invalid_total"}]
    assert "hotspot_events.last_growth" in " ".join(report["warnings"])
    assert path.read_bytes() == before


@pytest.mark.parametrize(("total", "details", "expected"), [
    (0, '{"douyin":0}', 0), (0, "{}", 0), (1, '{"douyin":2}', 1),
    (-3, "", 1), (3.5, "", 1), (2147483648, "", 1), (0, "[]", 1),
])
def test_invalid_figures_affect_exit_without_duplicates(total: float, details: str, expected: int) -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        EventMembership.__table__.create(conn)
        PanRecruitWeekly.__table__.create(conn)
        conn.exec_driver_sql("INSERT INTO pan_recruit_weekly VALUES (1,1,'2026-01-05',?,?,'','2026-01-05')",
                             (total, details))
        report = check_upgrade(conn, limit=0)
        assert report.exit_code == expected
        assert not report.incomplete and not report.members.groups and not report.weeks.groups
        assert report.invalid_channels.rows + report.invalid_totals.rows == expected
        assert not report.invalid_channels.samples and not report.invalid_totals.samples


def test_week_index_cannot_replace_natural_week_check() -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        EventMembership.__table__.create(conn)
        conn.exec_driver_sql("CREATE TABLE pan_recruit_weekly (id INT, user_id INT, week_start DATETIME, recruits INT)")
        conn.exec_driver_sql("CREATE UNIQUE INDEX partial_week ON pan_recruit_weekly(user_id,week_start) WHERE user_id=1")
        conn.exec_driver_sql("INSERT INTO pan_recruit_weekly VALUES (1,1,'2026-01-05',0),(2,1,'2026-01-05 00:00:00',0)")
        assert not check_upgrade(conn).week_unique
        conn.exec_driver_sql("CREATE UNIQUE INDEX full_week ON pan_recruit_weekly(week_start,user_id)")
        report = check_upgrade(conn)
        assert report.week_unique and report.weeks.groups == 1 and report.exit_code == 1


def test_mysql_prefix_unique_may_be_reflected_twice() -> None:
    inspector = Mock()
    inspector.get_pk_constraint.return_value = {"constrained_columns": ["id"]}
    key = {"name": "uq", "column_names": ["user_id", "week_start"]}
    inspector.get_indexes.return_value = [dict(key, unique=True, dialect_options={"mysql_length": {"week_start": 10}})]
    inspector.get_unique_constraints.return_value = [dict(key, duplicates_index="uq")]
    assert not _has_unique(inspector, "pan_recruit_weekly", ("user_id", "week_start"))


def test_batch_boundary_preserves_groups_and_exact_counts() -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        EventMembership.__table__.create(conn)
        conn.exec_driver_sql("CREATE TABLE pan_recruit_weekly (id INT, user_id INT, week_start DATETIME, channels TEXT)")
        conn.exec_driver_sql("INSERT INTO pan_recruit_weekly VALUES (?,1,'2025-12-29',?)",
                             [(i, '{"douyin":1}' if i == 1 else '[]') for i in range(1, 1003)])
        report = check_upgrade(conn, 2)
        assert report.weeks.groups == 1 and report.weeks.excess_rows == 1001
        assert report.weeks.samples[0]["first_id"] == 1 and report.weeks.samples[0]["last_id"] == 1002
        assert report.invalid_channels.rows == 1001 and len(report.invalid_channels.samples) == 2
        assert not report.invalid_totals.rows and report.exit_code == 1


def test_legacy_composite_primary_key_counts_as_unique() -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        EventMembership.__table__.create(conn)
        conn.exec_driver_sql("CREATE TABLE pan_recruit_weekly (id INT, user_id INT, week_start DATETIME, "
                             "recruits INT, PRIMARY KEY(user_id,week_start))")
        report = check_upgrade(conn)
        assert report.week_unique and report.exit_code == 0
