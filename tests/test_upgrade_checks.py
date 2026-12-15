"""旧库检查使用独立 SQLite 文件，不能触发任何数据或结构修复。"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from app.db.models import EventMembership, PanRecruitWeekly
from app.db.upgrade_checks import check_upgrade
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
        assert not report["member_unique"] and len(report["warnings"]) == 2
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
        assert report.exit_code == 0 and report.member_unique and not report.warnings
        conn.exec_driver_sql("DROP TABLE event_memberships")
        conn.exec_driver_sql("CREATE TABLE event_memberships (id INT, user_id INT, event_id INT, board TEXT, norm_title TEXT)")
        conn.exec_driver_sql("CREATE UNIQUE INDEX partial_key ON event_memberships(user_id,event_id,board,norm_title) WHERE user_id=1")
        report = check_upgrade(conn)
        assert report.exit_code == 0 and not report.member_unique and report.warnings


def test_bad_config_is_redacted(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setenv("CHECK_DB_URL", "unsupported://user:example-password@invalid/db")
    assert main(["--mysql-env", "CHECK_DB_URL"]) == 2
    assert "example-password" not in capsys.readouterr().err
