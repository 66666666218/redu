"""采集健康度的查询次数、时间边界、同刻运行及原有响应字段。"""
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
from app.db.database import Base
from app.db.models import (
    BaiduHotItem,
    DouhotWord,
    FeishuAlert,
    RunRecord,
    User,
    UserCookie,
    WechatArticle,
    WechatBenchmark,
    WeiboHotItem,
    XianyuItem,
)
from app.services import admin_health, schedule_service

NOW = datetime.fromisoformat("2026-12-16T23:59:00")
FUTURE = NOW + timedelta(microseconds=1)
DAY = timedelta(days=1)


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(admin_health, "local_now", lambda: NOW)
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


@pytest.mark.parametrize("users", [0, 1, 40])
def test_fixed_read_budget_and_empty_platforms(db: Session, users: int) -> None:
    for uid in range(1, users + 1):
        db.add_all([RunRecord(user_id=uid, run_id=str(uid), kind="douhot", status="partial", started_at=NOW),
                    WechatBenchmark(user_id=uid), UserCookie(user_id=uid, platform="quark", cookie="")])
    db.commit()
    statements: list[str] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda _, __, sql, *args: statements.append(sql))
    out = admin.collection_health(db)
    assert len(statements) == 6 and all(s.startswith("SELECT") for s in statements)
    assert not any("wechat_articles.content" in s or "user_cookies.cookie" in s for s in statements)
    assert sum("my_pan_urls" in s for s in statements) == 1
    assert out["generated_at"] == NOW.isoformat()
    assert set(out["platforms"]) == {"weibo", "baidu", "douhot", "xianyu", "xianyu_deep", "wechat_listen"}
    assert out["platforms"]["douhot"]["runs_24h"] == users
    assert out["platforms"]["baidu"] == {
        "last_run": None, "last_status": None, "last_detail": None, "runs_24h": 0, "failed_24h": 0,
    }
    assert out["feishu"] == {"pushes_by_section": [], "last_push": None}
    assert set(out["data"].values()) == {None}
    monitor = out["wechat_monitor"]
    assert monitor["users"] == monitor["benchmarks"] == monitor["quark_cookie_users"] == users
    assert monitor["next_point"] == schedule_service.next_wechat_listen_at(NOW).isoformat(timespec="minutes")
    assert monitor["next_point"].startswith("2026-12-17")


def test_runs_count_all_statuses_and_latest_is_stable(db: Session) -> None:
    for id_, (kind, stamp, status) in enumerate([
        ("weibo", NOW - DAY, "failed"), ("weibo", NOW - DAY - timedelta(microseconds=1), "failed"),
        ("weibo", NOW, "running"), ("weibo", NOW, "partial"), ("weibo", FUTURE, "failed"),
        ("weibo", NOW - timedelta(hours=2), "success"), ("xianyu_deep", NOW - 2 * DAY, "failed"),
        ("other", NOW, "success"), ("douhot", FUTURE, "failed"), ("baidu", NOW, "success"),
    ], start=1):
        db.add(RunRecord(id=id_, user_id=id_, run_id=str(id_), kind=kind, status=status,
                         detail=f"第{id_}次" + "示" * 250, started_at=stamp))
    db.commit()
    platforms = admin.collection_health(db)["platforms"]
    assert platforms["weibo"] == {"last_run": NOW.isoformat(), "last_status": "partial",
                                   "last_detail": "第4次" + "示" * 197, "runs_24h": 4, "failed_24h": 1}
    assert platforms["baidu"]["runs_24h"] == 1
    assert platforms["xianyu_deep"]["last_status"] == "failed"
    assert platforms["xianyu_deep"]["failed_24h"] == platforms["xianyu_deep"]["runs_24h"] == 0
    assert platforms["douhot"]["last_run"] is None and "other" not in platforms


def test_article_counts_benchmarks_and_cookie_groups(db: Session) -> None:
    for idx, (created, link, mine) in enumerate([
        (NOW, "a", "https://pan.quark.cn/s/demo"), (NOW - DAY, "b", ""), (NOW, "", ""),
        (NOW - 30 * DAY, "c", "41031"), (NOW - 31 * DAY, "d", ""), (FUTURE, "e", ""),
        (NOW - 2 * DAY, "f", "other"), (NOW, "", "41031"),
    ]):
        db.add(WechatArticle(user_id=1, title=str(idx), created_at=created, pan_urls=link, my_pan_urls=mine))
    db.add_all([WechatBenchmark(user_id=1), WechatBenchmark(user_id=1), WechatBenchmark(user_id=2, active=False),
                UserCookie(user_id=1, platform="quark", cookie=""), UserCookie(user_id=2, platform="quark", cookie=""),
                UserCookie(user_id=1, platform="weibo", cookie="")])
    db.commit()
    out = admin.collection_health(db)
    assert out["cookies"] == {"quark": 2, "weibo": 1}
    assert out["data"]["wechat"] == NOW.isoformat()
    assert out["wechat_monitor"] == {
        "benchmarks": 2, "users": 1, "articles_24h": 4, "pan_30d": 4, "transferred_30d": 1,
        "pending_30d": 1, "dead_source_30d": 1, "quark_cookie_users": 2,
        "fixed_hours": schedule_service.wechat_fixed_hours(),
        "next_point": schedule_service.next_wechat_listen_at(NOW).isoformat(timespec="minutes"),
    }


def test_write_and_push_timestamps_use_the_same_cutoff(db: Session) -> None:
    db.add_all([WeiboHotItem(user_id=1, title="a", captured_at=NOW - DAY),
                WeiboHotItem(user_id=1, title="b", captured_at=FUTURE),
                BaiduHotItem(user_id=1, title="c", captured_at=NOW),
                XianyuItem(user_id=1, item_id="1", title="d", created_at=NOW),
                DouhotWord(user_id=1, title="e", created_at=FUTURE),
                WechatArticle(user_id=1, title="旧文章", created_at=NOW - 45 * DAY)])
    for i, (section, stamp) in enumerate([("weibo", NOW - DAY), ("weibo", NOW), ("baidu", NOW - DAY),
                                           ("baidu", FUTURE)]):
        db.add(FeishuAlert(user_id=1, section=section, title=str(i), alerted_at=stamp))
    db.commit()
    out = admin.collection_health(db)
    assert out["data"] == {"weibo": (NOW - DAY).isoformat(), "baidu": NOW.isoformat(),
                           "xianyu": NOW.isoformat(), "douhot": None, "wechat": (NOW - 45 * DAY).isoformat()}
    assert out["feishu"] == {"pushes_by_section": [{"section": "baidu", "count": 1},
                                                  {"section": "weibo", "count": 2}], "last_push": NOW.isoformat()}


def test_mysql_compilation_and_only_grouped_or_aggregated_fields(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = Mock(wraps=db.execute)
    monkeypatch.setattr(db, "execute", capture)
    admin.collection_health(db)
    statements = [str(call.args[0].compile(dialect=mysql.dialect())) for call in capture.call_args_list]
    assert len(statements) == 6
    assert "max(runs.started_at)" in statements[0] and "max(runs.id)" in statements[0]
    assert "substr(runs.detail" in statements[0] and "CASE WHEN" in statements[0]
    assert "max(feishu_alerts.alerted_at)" in statements[4]


def test_health_errors_are_standardized() -> None:
    db = Mock(spec=Session)
    db.execute.side_effect = SQLAlchemyError("模拟查询异常")
    with pytest.raises(HTTPException) as error:
        routes.admin_collection_health(user=User(id=1), db=db)
    assert error.value.status_code == 500 and error.value.detail == "读取采集健康度失败，请稍后重试"
    assert isinstance(error.value.__cause__, RuntimeError)
