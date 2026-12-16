"""仪表盘查询预算、租户隔离、排序边界和公众号统计口径。"""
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
from app.db import database, repository
from app.db.models import (
    DASHBOARD_INDEXES,
    DouhotWord,
    User,
    WechatArticle,
    WechatBenchmark,
    WeiboTrend,
    XianyuItem,
)
from app.services import tenant

NOW = datetime.fromisoformat("2026-12-16 08:00:00")


@pytest.fixture
def db() -> Iterator[Session]:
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
    def record(_conn: object, _cur: object, stmt: str, params: tuple, *_: object) -> None:
        if stmt.startswith("SELECT"):
            queries.append((stmt, params))

    return queries


def test_dashboard_is_tenant_scoped_and_only_reads_display_fields(db: Session, reads: list) -> None:
    for uid in (1, 2):
        db.add_all([
            WeiboTrend(user_id=uid, keyword=f"微博{uid}", source="weibo", growth=0.5, slope=2, decided_at=NOW),
            XianyuItem(user_id=uid, item_id=str(uid), title=f"教程{uid}", hit_keywords=3, best_rank=1, price="5"),
            DouhotWord(user_id=uid, title=f"抖音{uid}", score=9, trend_delta=3),
            WechatArticle(user_id=uid, title=f"文章{uid}", content="长正文" * 10000, pan_types="夸克",
                          read_num=80, my_pan_urls="\n  \n  link-1  \r\nlink-2", trend_flag="爆点苗头"),
            WechatBenchmark(user_id=uid, active=True), WechatBenchmark(user_id=uid, active=False),
        ])
    db.commit()
    assert routes.dashboard(User(id=1), db) == {
        "weibo_trends": [{"keyword": "微博1", "growth": 0.5, "slope": 2, "decided_at": NOW.isoformat()}],
        "xianyu_hot": [{"item_id": "1", "title": "教程1", "price": "5", "hit_keywords": 3, "best_rank": 1}],
        "douhot_words": [{"title": "抖音1", "score": 9, "trend_delta": 3}],
        "wechat_overview": {
            "benchmarks": 1, "burst": 1, "pan_articles": 1,
            "top_pan": [{"title": "文章1", "pan_types": "夸克", "read_num": 80,
                         "my_link": "link-1", "trend_flag": "爆点苗头"}],
        },
    }
    assert len(reads) == 5
    assert all("user_id =" in sql for sql, _ in reads)
    sql = " ".join(query for query, _ in reads)
    for field in ("wechat_articles.content", "wechat_articles.url", "wechat_articles.pan_urls",
                  "xianyu_items.seller", "xianyu_items.pic", "douhot_words.query_day", "weibo_trends.source"):
        assert field not in sql
    assert tenant.dashboard(db, 3) == {
        "weibo_trends": [], "xianyu_hot": [], "douhot_words": [],
        "wechat_overview": {"benchmarks": 0, "burst": 0, "pan_articles": 0, "top_pan": []},
    }


def test_trend_and_word_limits_with_tied_scores(db: Session) -> None:
    db.add_all(WeiboTrend(user_id=1, keyword=str(i), source="weibo") for i in range(21))
    db.add_all(DouhotWord(user_id=1, title=str(i), score=5) for i in range(101))
    db.add(DouhotWord(user_id=1, title="第一", score=6))
    db.commit()
    result = tenant.dashboard(db, 1)
    assert [r["keyword"] for r in result["weibo_trends"]] == [str(i) for i in range(20, 0, -1)]
    expected = ["第一", *(str(i) for i in range(99))]
    assert [r["title"] for r in result["douhot_words"]] == expected
    assert [r.title for r in repository.douhot_top_words(db, 1)] == expected


def test_xianyu_dedupes_after_selecting_120_and_keeps_top_30(db: Session) -> None:
    db.add_all([
        XianyuItem(user_id=1, item_id="old", title="摄影教程秒发", hit_keywords=9, best_rank=2),
        XianyuItem(user_id=1, item_id="winner", title="摄影教程", hit_keywords=9, best_rank=1,
                   created_at=NOW - timedelta(days=8)),
        XianyuItem(user_id=1, item_id="other", title="绘画教程", hit_keywords=9, best_rank=1),
    ])
    db.add_all(XianyuItem(user_id=1, item_id=str(i), title="摄影教程", hit_keywords=8) for i in range(116))
    db.add_all(XianyuItem(user_id=1, item_id=f"i{i}", title=f"课程{i}", hit_keywords=7) for i in range(40))
    db.commit()
    items = tenant.dashboard(db, 1)["xianyu_hot"]
    assert [r["item_id"] for r in items] == ["winner", "other", "i0"]
    assert [r.item_id for r in repository.xianyu_items(db, 1, 3)] == ["winner", "other", "old"]
    db.add_all(XianyuItem(user_id=1, item_id=str(i), title=f"素材{i}", hit_keywords=10) for i in range(31))
    db.commit()
    assert [r["item_id"] for r in tenant.dashboard(db, 1)["xianyu_hot"]] == [str(i) for i in range(30)]


def test_wechat_window_precedes_pan_filter_and_read_ranking(db: Session) -> None:
    # 最老两篇同一时刻入库，只保留 ID 较大的那篇。无盘链爆点也计入 burst。
    db.add_all([
        WechatArticle(user_id=1, title="窗口外", created_at=NOW, read_num=99999, pan_types="夸克", trend_flag="爆点苗头"),
        WechatArticle(user_id=1, title="边界", created_at=NOW, read_num=999, pan_types="夸克"),
    ])
    db.add_all(WechatArticle(user_id=1, title=str(i), created_at=NOW + timedelta(minutes=i),
                             pan_types="夸克" if i <= 6 else "", read_num=8 if i <= 6 else 500,
                             trend_flag="爆点苗头" if i in (1, 59) else "") for i in range(1, 60))
    db.commit()
    overview = tenant.dashboard(db, 1)["wechat_overview"]
    assert (overview["burst"], overview["pan_articles"]) == (2, 7)
    assert [r["title"] for r in overview["top_pan"]] == ["边界", "6", "5", "4", "3"]
    assert all(r["my_link"] == "" for r in overview["top_pan"])


def test_dashboard_indexes_upgrade_and_remove_temporary_sort(
    db: Session, reads: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = db.get_bind()
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    for index in DASHBOARD_INDEXES:
        index.drop(engine)
        ddl = str(CreateIndex(index).compile(dialect=mysql.dialect()))
        assert " DESC" in ddl and "id ASC" in ddl
    database._migrate()
    database._migrate()
    reads.clear()
    tenant.dashboard(db, 1)
    for index in DASHBOARD_INDEXES:
        table = index.table.name
        columns = [i["column_names"] for i in inspect(engine).get_indexes(table) if i["name"] == index.name]
        assert columns == [list(index.columns.keys())]
        sql, params = next((stmt, args) for stmt, args in reads if f"FROM {table} " in stmt)
        plan = db.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
        details = " ".join(row[-1] for row in plan)
        assert index.name in details and "TEMP B-TREE" not in details


def test_dashboard_mysql_queries_compile(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    execute = Mock(wraps=db.execute)
    scalar = Mock(wraps=db.scalar)
    monkeypatch.setattr(db, "execute", execute)
    monkeypatch.setattr(db, "scalar", scalar)
    tenant.dashboard(db, 1)
    for call in [*execute.call_args_list, scalar.call_args]:
        stmt = call.args[0]
        sql = str(stmt.compile(dialect=mysql.dialect()))
        assert "user_id =" in sql
        if "count(" not in sql:
            assert "ORDER BY" in sql and "LIMIT" in sql


@pytest.mark.parametrize("failed_method", ["execute", "scalar"])
def test_dashboard_returns_standard_error_on_read_failure(
    db: Session, failed_method: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = OperationalError("driver details", {}, ValueError())
    monkeypatch.setattr(db, failed_method, Mock(side_effect=failure))
    with pytest.raises(HTTPException) as error:
        routes.dashboard(User(id=1), db)
    assert error.value.status_code == 500
    assert error.value.detail == "读取用户仪表盘失败，请稍后重试"
    assert isinstance(error.value.__cause__, RuntimeError)
