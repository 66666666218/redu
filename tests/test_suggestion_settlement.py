"""结算查询预算与事务回滚，使用默认提交过期策略暴露逐条重载。"""
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.db.database import Base
from app.db.models import HotspotSuggestion, WechatArticle, WechatPanLink
from app.services.hotspot_agent import settle_suggestions


def _sample(db: Session, size: int) -> None:
    now = datetime.now()
    for i in range(size):
        source, own = f"source-{i}", f"own-{i}"
        db.add(HotspotSuggestion(user_id=1, keyword=f"主题{i}", kind="match", link=own,
                                 acted=True, acted_at=now - timedelta(days=3)))
        db.add(WechatArticle(id=i + 1, user_id=1, title="原文", author="甲", pan_urls=source, my_pan_urls=own,
                             read_num=100, created_at=now - timedelta(days=2)))
        db.add(WechatArticle(id=10000 + i, user_id=1, title="引用", author="乙", pan_urls=source,
                             created_at=now - timedelta(days=1)))
        db.add(WechatPanLink(user_id=1, article_id=10000 + i, pan_url=source, created_at=now))
    db.commit()


def measure(size: int, expire: bool) -> int:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False, expire_on_commit=expire) as db:
        _sample(db, size)
        queries = []

        @event.listens_for(engine, "before_cursor_execute")
        def track(conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                queries.append(statement)

        report = settle_suggestions(db, 1)
        assert report["settled"] == report["attributed"] == size
        assert report["by_category"]["未分类"] == {"n": size, "repost_gain": size, "reads_gain": 30 * size}
    engine.dispose()
    return len(queries)


@pytest.mark.parametrize("expire", [False, True])
def test_queries_are_batched(expire: bool) -> None:
    assert measure(40, expire) == measure(1, expire) <= 6
    assert measure(405, expire) <= 9


def test_history_pairs_are_direct_unambiguous_and_user_scoped() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime.now()
    with Session(engine, autoflush=False) as db:
        for uid, days, source, owned in [(1, 100, "source", "owned"), (1, 91, "owned", "indirect"),
                                         (2, 70, "source", "other"), (1, 181, "source", "expired"),
                                         (1, 60, "source\nextra", "ambiguous")]:
            db.add(WechatArticle(user_id=uid, title="历史", pan_urls=source, my_pan_urls=owned,
                                 created_at=now - timedelta(days=days)))
        for url in ("owned", "other", "expired", "ambiguous", "indirect", "sour"):
            db.add(HotspotSuggestion(user_id=1, keyword=url, link=url, created_at=now - timedelta(days=2)))
        db.add(WechatArticle(user_id=1, title="新文", pan_urls="source", created_at=now - timedelta(days=1)))
        db.commit()
        result = settle_suggestions(db, 1)
        assert result["auto_acted"] == result["settled"] == 1
        assert db.scalar(select(HotspotSuggestion.link).where(HotspotSuggestion.acted.is_(True))) == "owned"


def test_shared_link_keeps_per_suggestion_baselines() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime.now()
    with Session(engine, autoflush=False) as db:
        for days in (4, 1):
            db.add(HotspotSuggestion(user_id=1, keyword=str(days), link="a", acted=True, article_id=1,
                                     acted_at=now - timedelta(days=days)))
        db.add(WechatArticle(id=1, user_id=1, title="原文", author="甲", pan_urls="a", my_pan_urls="b",
                             created_at=now - timedelta(days=3)))
        for aid, author, uid, link_uid, age, link_age in [
            (2, "乙", 1, 1, 2, 2), (3, " 乙 ", 1, 1, 2, 2), (4, "丙", 1, 1, 0, 0),
            (5, "甲", 1, 1, 0, 0), (6, " ", 1, 1, 0, 0), (7, "旧文补链", 1, 1, 5, 0),
            (8, "链太早", 1, 1, 0, 5), (9, "其他文章", 2, 1, 0, 0), (10, "其他链接", 1, 2, 0, 0),
        ]:
            db.add(WechatArticle(id=aid, user_id=uid, title="转载", author=author,
                                 created_at=now - timedelta(days=age)))
            for url in ("a", "b"):
                db.add(WechatPanLink(user_id=link_uid, article_id=aid, pan_url=url,
                                     created_at=now - timedelta(days=link_age)))
        db.commit()
        settle_suggestions(db, 1)
        assert list(db.scalars(select(HotspotSuggestion.repost_gain).order_by(HotspotSuggestion.id))) == [2, 1]


def test_failure_rolls_back_automatic_execution_and_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import suggestion_settlement as service

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as db:
        _sample(db, 1)
        sug = db.scalars(select(HotspotSuggestion)).one()
        sug.acted, sug.acted_at, sug.created_at = False, None, datetime.now() - timedelta(days=3)
        db.commit()

        def fail(*args: Any) -> dict:
            db.flush()
            raise RuntimeError("模拟汇总失败")

        with monkeypatch.context() as patch:
            patch.setattr(service, "_summary", fail)
            with pytest.raises(RuntimeError, match="模拟汇总失败"):
                settle_suggestions(db, 1)
        assert not sug.acted and sug.article_id is None and sug.settled_at is None and sug.repost_version == 1
        assert settle_suggestions(db, 1)["auto_acted"] == 1
        assert sug.repost_gain == 1 and sug.reads_gain == 30
