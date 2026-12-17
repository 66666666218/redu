"""实际作业清单、链路体检和命令行均只能读取已有心跳。"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import JobHeartbeat, RunRecord
from app.services import chain_health, job_liveness, scheduler
from config.settings import Settings


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> Iterator[Session]:
    engine = create_engine("sqlite://")
    JobHeartbeat.__table__.create(engine)
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    monkeypatch.setattr("app.db.database.get_session_local", lambda: sessionmaker(bind=engine))
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.mark.parametrize(("role", "count"), [("all", 64), ("wechat", 48), ("hotspot", 28)])
def test_audit_never_registers_jobs(db: Session, settings: Settings, role: str, count: int,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    settings.scheduler_role = role
    factory = Mock(return_value=sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr("app.db.database.get_session_local", factory)
    report = job_liveness.audit(db)
    assert len(report["jobs"]) == count
    assert {j.id for j in report["jobs"]} == {
        s.id for s in scheduler.job_specs() if role == "all" or s.role in {role, "both"}}
    assert db.scalars(select(JobHeartbeat)).all() == []
    factory.assert_not_called()
    assert report["baseline"] is None and len(report["never"]) == count
    assert chain_health.check_job_liveness(db)[0]["level"] == chain_health.YELLOW
    factory.assert_not_called()


def test_audit_distinguishes_missing_from_not_yet_due(db: Session, settings: Settings) -> None:
    settings.scheduler_role = "wechat"
    # 以宿主本地的无时区时间记录心跳，排期按上海时间。周一 10:15 已到，10:40 未到。
    settings.disk_guard_cron = "40 10 * * *"
    now = datetime(2026, 12, 14, 2, 16, tzinfo=UTC).astimezone().replace(tzinfo=None)
    baseline = now - timedelta(minutes=10)
    db.add_all([JobHeartbeat(job_id="collect_tick", last_run_at=baseline),
                JobHeartbeat(job_id="recruit_reminder", first_seen_at=baseline),
                JobHeartbeat(job_id="hot_source", last_run_at=baseline - timedelta(days=9), last_duration_ms=10000)])
    db.commit()
    statements: list[str] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda conn, cursor, sql, *args: statements.append(sql))
    pending = JobHeartbeat(job_id="unrelated_pending")
    db.add(pending)
    for _ in range(2):
        result = job_liveness.audit(db, now=now)
        assert "chain_ordering" in result["never"]
        assert {"disk_guard", "recruit_reminder"} <= set(result["not_yet"])
        assert result["baseline"] == baseline
        assert set(result["beats"]) == {"collect_tick", "recruit_reminder"}
        summary = job_liveness.summarize_durations(result, settings.scheduler_slow_job_ms)
        assert not summary.slow and summary.unavailable == len(result["jobs"])
    assert pending in db.new
    assert all(sql.lstrip().upper().startswith(("SELECT", "PRAGMA")) for sql in statements)
    assert len([s for s in statements if s.startswith("SELECT")]) == 2


def test_failed_audit_reports_error_without_database_text(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job_liveness, "audit", Mock(side_effect=RuntimeError("内部连接详情")))
    item = chain_health.check_job_liveness(db)[0]
    assert item["level"] == chain_health.YELLOW
    assert "对账本身失败" in item["detail"] and "内部连接详情" not in item["detail"]


def test_cli_can_read_legacy_table_without_migration(tmp_path: Path, settings: Settings,
                                                       monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    from scripts.job_liveness import main

    path = tmp_path / "心跳 #1.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE job_heartbeats (job_id TEXT PRIMARY KEY, last_run_at DATETIME, run_count INT, error_count INT);
            INSERT INTO job_heartbeats VALUES ('collect_tick', '2025-01-01 08:00:00', 11, 2);
        """)
    before = path.read_bytes()
    settings.scheduler_role = "hotspot"
    settings.database_url = f"sqlite:///{path}"
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    assert main([]) == 0
    assert main(["--strict"]) == 1
    out = capsys.readouterr().out
    assert "collect_tick" in out and "01-01 08:00" in out
    assert "wechat_collect_tick" not in out
    assert main(["--slow", "--strict"]) == 1
    assert "有耗时 0 个，无可用耗时 28 个" in capsys.readouterr().out
    assert path.read_bytes() == before
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("job_heartbeats",)]


def test_slow_cli_reuses_owned_snapshot_and_keeps_strict_semantics(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts.job_liveness import main

    path = tmp_path / "slow.db"
    settings.database_url = f"sqlite:///{path}"
    settings.scheduler_role = "hotspot"
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    durations = {"data_cleanup": 320_000, "collect_tick": 60_000, "push_timeline": 61_000, "alert_fixed_time": None}
    owned = {job.id for job in scheduler.expected_jobs(settings)}
    assert durations.keys() <= owned and "wechat_collect_tick" not in owned
    engine = create_engine(settings.database_url)
    try:
        JobHeartbeat.__table__.create(engine)
        with Session(engine) as session, session.begin():
            now = datetime.now()
            session.add_all(JobHeartbeat(job_id=key, last_run_at=now, last_duration_ms=durations.get(key, 0))
                            for key in owned)
            session.add(JobHeartbeat(job_id="wechat_collect_tick", last_run_at=now, last_duration_ms=900_000))
    finally:
        engine.dispose()
    before = path.read_bytes()
    assert main(["--slow", "--strict"]) == 0
    out = capsys.readouterr().out
    assert "达到当前阈值 3 个；有耗时 27 个，无可用耗时 1 个，已关闭 0 个" in out
    assert out.index("data_cleanup") < out.index("push_timeline") < out.index("collect_tick")
    assert "duration_ms=60000 threshold_ms=60000" in out
    assert "wechat_collect_tick" not in out and "alert_fixed_time" not in out
    settings.scheduler_slow_job_ms = 0
    assert main(["--slow", "--strict"]) == 0
    out = capsys.readouterr().out
    assert "达到当前阈值 1 个；有耗时 1 个，无可用耗时 1 个，已关闭 26 个" in out
    assert "push_timeline" in out and "collect_tick" not in out
    assert path.read_bytes() == before


def test_cli_missing_file_and_table_return_incomplete(tmp_path: Path, settings: Settings,
                                                        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    from scripts.job_liveness import main

    path = tmp_path / "不存在.db"
    settings.database_url = f"sqlite:///{path}"
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    assert main([]) == 2
    assert not path.exists()
    path.touch()
    assert main(["--strict"]) == 2
    assert not path.read_bytes()
    err = capsys.readouterr().err
    assert "未完成" in err and str(path) not in err


def test_audit_keeps_pending_and_finished_jobs_separate(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 14, 2, 16, tzinfo=UTC)
    local = now.astimezone().replace(tzinfo=None)
    db.add_all([JobHeartbeat(job_id="collect_tick", last_run_at=local),
                JobHeartbeat(job_id="chain_ordering", first_seen_at=local)])
    db.commit()
    jobs = [s for s in scheduler.job_specs() if s.id in {"collect_tick", "chain_ordering"}]
    monkeypatch.setattr(scheduler, "expected_jobs", lambda settings: jobs)
    report = job_liveness.audit(db, now=now)
    assert report["not_yet"] == ["chain_ordering"] and not report["never"] and not report["stale"]
    monkeypatch.setattr(job_liveness, "audit", lambda db, **kwargs: report)
    item = chain_health.check_job_liveness(db)[0]
    assert item["level"] == chain_health.GREEN
    assert "1 个已有执行记录" in item["detail"] and "1 个未到首次触发时间" in item["detail"]


def test_liveness_report_orders_alerts_and_keeps_only_three_durations(db: Session) -> None:
    from app.db.heartbeat_repository import HeartbeatSnapshot
    from app.services.chain_report import liveness_rows

    now = datetime(2026, 12, 14, 12)
    report = job_liveness.audit(db, now=now)
    report["baseline"] = now - timedelta(days=1)
    report["beats"] = {name: HeartbeatSnapshot(name, now, 1, 0, now, ms)
                       for name, ms in (("alpha", 1500), ("beta", 3500), ("gamma", 3200), ("delta", 900))}
    report["never"] = ["missing"]
    report["unchecked"] = ["monthly"]
    report["stale"] = [{"job_id": "overdue", "expect_s": 60, "over_s": 361,
                         "last_run_at": now - timedelta(seconds=361)}]
    rows = liveness_rows(report)
    assert [row["level"] for row in rows] == [chain_health.GREEN, chain_health.RED,
                                             chain_health.YELLOW, chain_health.RED]
    assert rows[0]["detail"] == "耗时最慢的作业为 beta 3.5s、gamma 3.2s、alpha 1.5s"
    assert "missing" in rows[1]["detail"] and "monthly" in rows[2]["detail"]
    assert "overdue" in rows[3]["detail"] and "6分钟1秒" in rows[3]["detail"]
    report["never"], report["unchecked"], report["stale"] = [], [], []
    healthy = liveness_rows(report)
    assert len(healthy) == 1 and healthy[0]["detail"].endswith("未发现超期。" + rows[0]["detail"])


def test_mysql_audit_starts_read_only_transaction_and_closes_on_failure() -> None:
    from app.db.readonly import read_only_connection

    engine = MagicMock()
    engine.dialect.name = "mysql"
    with pytest.raises(RuntimeError, match="模拟查询失败"), read_only_connection(engine) as conn:
        conn.exec_driver_sql.assert_called_once_with("START TRANSACTION READ ONLY")
        raise RuntimeError("模拟查询失败")
    engine.connect.return_value.__exit__.assert_called_once()
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("role", ["wechat", "hotspot", "all"])
def test_health_reads_only_owned_chains(
    settings: Settings, role: str, db: Session,
) -> None:
    """按实际作业 ID、板块或推送时段归属独立核对报告中的每条链。"""
    from app.services.push_timeline import PUSH_KINDS
    from app.services.role_scope import KIND_SECTION, SECTION_ROLE

    owners = {spec.id: spec.role for spec in scheduler.job_specs(settings)}
    owners["hotspot_agent"] = PUSH_KINDS["agent"]["role"]
    local: set[str] = set()
    remote: set[str] = set()
    for name, kind, *_ in chain_health.CHAINS:
        owner = owners.get(kind) or SECTION_ROLE[KIND_SECTION[kind]]
        if role == "all" or role == owner:
            local.add(kind)
        else:
            remote.add(name)
    settings.scheduler_role = role
    RunRecord.__table__.create(db.get_bind())
    # 直接核对发往数据库的参数，不能先把远端历史读回来再丢掉。
    queries: list[tuple[object, ...]] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda conn, cur, sql, args, ctx, many: queries.append(args))
    rows = chain_health.check_chains(db, settings=settings)
    assert len(queries) == 1
    assert {value for value in queries[0] if isinstance(value, str)} == local
    assert [row["name"] for row in rows] == [entry[0] for entry in chain_health.CHAINS]
    assert {row["name"] for row in rows if row["level"] == chain_health.YELLOW} == remote
    assert all(row["level"] == chain_health.RED for row in rows if row["name"] not in remote)


def test_report_uses_explicit_settings_for_schedule_and_role(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.scheduler_role = "wechat"
    other = settings.model_copy(update={"scheduler_role": "hotspot", "douhot_window_cron": "7 12 * * *"})
    for name in ("check_dependencies", "check_leaked_browsers", "check_credentials", "check_list_sources",
                 "check_chains", "check_read_num_coverage", "check_weread_list_rotation", "check_streak_failures"):
        monkeypatch.setattr(chain_health, name, lambda *args, **kwargs: [])
    results = chain_health.collect_sections(db, other)
    assert "预期 28 个作业" in results[-1][1][0]["detail"]
    result = job_liveness.audit(db, settings=other)
    jobs = {j.id: j.trigger for j in result["jobs"]}
    assert "wechat_collect_tick" not in jobs
    assert jobs["douhot_window_tick"].get_next_fire_time(None, datetime(2026, 12, 13, tzinfo=UTC)) == datetime(
        2026, 12, 13, 4, 7, tzinfo=UTC)
