"""管理工作台跨方言日期键、统计口径、查询次数和错误出口。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import admin
from app.api import admin as routes
from app.db import admin_dashboard_repository as repo
from app.db.database import Base
from app.db.models import AlertRecord, RunRecord, User, UserCookie, WechatBenchmark
from app.services import admin_dashboard

NOW = datetime.fromisoformat("2026-12-16T10:30:00")


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(admin_dashboard, "local_now", lambda: NOW)
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def test_dashboard_counts_and_rolling_cutoff(db: Session) -> None:
    db.add_all([User(id=1, username="a", password_hash="x", role="operator"),
                User(id=2, username="b", password_hash="x", enabled=False),
                WechatBenchmark(user_id=1), WechatBenchmark(user_id=2, active=False)])
    for uid in (1, 7):
        db.add(UserCookie(user_id=uid, platform="goofish", cookie=""))
    for i, offset in enumerate([0, 3, 48, 48.01, 49, 24*29, 24*30]):
        db.add(RunRecord(run_id=str(i), user_id=1, kind="weibo", started_at=NOW - timedelta(hours=offset),
                         status="success" if i == 1 else "failed"))
    db.add_all([AlertRecord(user_id=1, section="wechat", keyword="示例", triggered_at=NOW - timedelta(days=n))
                for n in (0, 2, 6, 7, 29, 30)])
    db.commit()
    reads: list[str] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda _, __, sql, *a: reads.append(sql))
    result = admin.dashboard(db)
    assert len(reads) == 5 and all(sql.startswith("SELECT") for sql in reads)
    assert result["counts"] == {"users": 2, "admins": 1, "enabled_users": 1, "runs": 7, "alerts": 6,
                                "wechat_benchmarks": 1, "wechat_articles": 0, "weibo_items": 0,
                                "xianyu_items": 0, "douhot_words": 0, "baidu_items": 0}
    assert result["failed_runs"] == result["today_runs"] == 2 and result["pending_users"] == 1
    assert result["breakdown"]["runs_by_kind"] == [{"kind": "weibo", "count": 7}]
    assert len(result["trend30"]) == 30 and result["trend"] == result["trend30"][-7:]
    assert result["trend30"][0] == {"date": "2026-11-17", "runs": 1, "alerts": 1}
    assert result["trend"][-1] == {"date": "2026-12-16", "runs": 2, "alerts": 1}
    assert sum(t["alerts"] for t in result["trend"]) == 3


def test_empty_dashboard_and_alert_bounds(db: Session) -> None:
    result = admin.dashboard(db)
    assert not any(result["counts"].values()) and result["today_runs"] == 0
    assert len(admin.alert_trend(db, 0)) == 30 and len(admin.alert_trend(db, 10**9)) == 365
    assert admin.alert_trend(db, -1) == [{"date": "2026-12-16", "total": 0}]
    for section in ("wechat", "baidu", "", "?"):
        db.add(AlertRecord(user_id=1, section=section, keyword="示例", triggered_at=NOW))
    db.add(AlertRecord(user_id=1, section="bad", keyword="示例", triggered_at=NOW + timedelta(days=1)))
    db.commit()
    assert admin.alert_trend(db, 2) == [
        {"date": "2026-12-15", "total": 0},
        {"date": "2026-12-16", "total": 4, "wechat": 1, "baidu": 1, "?": 2},
    ]


def test_mysql_date_keys_and_compilation(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = Mock(wraps=db.execute)
    monkeypatch.setattr(db, "execute", capture)
    admin.dashboard(db)
    admin.alert_trend(db)
    statements = [str(call.args[0].compile(dialect=mysql.dialect())) for call in capture.call_args_list]
    assert len(statements) == 6 and all("SELECT" in sql for sql in statements)
    assert all("WHERE date(" not in sql for sql in statements)
    assert "JOIN users" in statements[0] and "CASE WHEN" in statements[3]
    day = NOW.date()
    capture.side_effect = [Mock(all=lambda: [(day, 7, 2)]), [(day, 4)], [(day, "wechat", 4)]]
    assert repo.daily_activity(db, day, NOW) == ({"2026-12-16": 7}, {"2026-12-16": 4}, 2)
    assert admin.alert_trend(db, 1) == [{"date": "2026-12-16", "wechat": 4, "total": 4}]


@pytest.mark.parametrize("handler", ["admin_dashboard", "admin_alert_trend"])
def test_dashboard_errors_are_standardized(handler: str) -> None:
    db = Mock(spec=Session)
    db.execute.side_effect = SQLAlchemyError("模拟数据库异常")
    with pytest.raises(HTTPException) as exc:
        getattr(routes, handler)(user=User(id=1), db=db)
    assert exc.value.status_code == 500 and "模拟" not in exc.value.detail
    assert isinstance(exc.value.__cause__, RuntimeError)
