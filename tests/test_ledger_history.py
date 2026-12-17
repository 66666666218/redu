"""推送历史快照：查询预算、排序、分窗、隔离与故障语义。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.models import PushLedger
from app.services import push_ledger as ledger

NOW = datetime(2026, 12, 17, 9, 30)
PAN = "https://example.test/s/test"


class Clock(datetime):
    @classmethod
    def now(cls, *args: Any, **kwargs: Any) -> datetime:
        return NOW


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(ledger, "datetime", Clock)
    monkeypatch.setattr(ledger, "_dead_snapshot", lambda *_: None)
    engine = create_engine("sqlite://")
    PushLedger.__table__.create(engine)
    with Session(engine, autoflush=False) as session:
        yield session
    engine.dispose()


@pytest.fixture
def queries(db: Session) -> list[str]:
    statements: list[str] = []

    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def count(conn: object, cursor: object, sql: str, *args: object) -> None:
        if "FROM push_ledger" in sql:
            statements.append(sql)

    return statements


def seed(db: Session, key: str, age: timedelta, *, board: str = "a", uid: int = 1,
         title: str = "示例", pan: str = PAN, value: int = 100) -> None:
    db.add(PushLedger(user_id=uid, section=board, item_key=key, title=title, pan_url=pan,
                      metrics=f'{{"num": {value}}}', pushed_at=NOW - age))
    db.flush()


def test_both_windows_share_one_projection_and_keep_independent_boundaries(
    db: Session, queries: list[str],
) -> None:
    seed(db, "old", timedelta(hours=72))
    seed(db, "edge", timedelta(hours=24), pan="")
    seed(db, "outside", timedelta(hours=24, microseconds=1), pan="")
    seed(db, "other-user", timedelta(), uid=2, pan="", value=200)
    seed(db, "other-board", timedelta(), board="b", pan="", value=200)
    items = [{"key": key} for key in ("old", "edge", "outside", "other-user", "other-board")]
    items.extend([{"key": "pan", "pan_url": PAN, "num": 129}, {"key": "edge", "num": 130}])
    kept, n = ledger.drop_recent(db, 1, "a", items, hours=24, pan_hours=72,
                                 hot_of=lambda it: it.get("num", 0), hot_min=1, hot_rise_only=True)
    assert kept == [items[i] for i in (0, 2, 3, 4, 6)] and n == 2
    assert kept[-1]["_dedupe_hot"] is True
    assert len(queries) == 1
    assert "push_ledger.metrics" in queries[0] and "push_ledger.author" not in queries[0]
    assert "push_ledger.src_pan_url" not in queries[0]


def test_latest_title_and_heat_across_sections_use_time_then_id(db: Session) -> None:
    seed(db, "k", timedelta(hours=1), title="新标题", value=222)
    seed(db, "k", timedelta(hours=8), board="z", title="旧标题", value=111)
    scope = ("a", "z")
    key = ledger.pan_key(PAN)
    assert ledger.recent_pan_map(db, 1, "a", sections=scope) == ({key}, {key: "新标题"})
    seed(db, "k", timedelta(hours=1), title="同秒后写", value=333)
    assert ledger.recent_pan_map(db, 1, "a", sections=scope)[1] == {key: "同秒后写"}
    assert ledger.last_metrics(db, 1, "a", sections=scope) == {"k": {"num": 333}}
    assert ledger.last_pan_hot(db, 1, "a", 24, scope, lambda it: it["num"]) == {key: 333.0}


@pytest.mark.parametrize("hours,pan_hours", [(0, 0), (24, 0), (0, 72), (24, 72)])
def test_disabled_checks_do_not_fetch_unused_fields(
    db: Session, queries: list[str], hours: int, pan_hours: int,
) -> None:
    seed(db, "x", timedelta(hours=1))
    ledger.drop_recent(db, 1, "a", [{"key": "x"}], hours=hours, pan_hours=pan_hours,
                       hot_rise_only=True, hot_of=lambda it: it.get("num", 0), hot_min=0)
    assert len(queries) == int(bool(hours or pan_hours))
    if queries:
        assert "push_ledger.metrics" not in queries[0]
        assert ("push_ledger.pan_url" in queries[0]) == bool(pan_hours)
        assert ("push_ledger.item_key" in queries[0]) == bool(hours)


@pytest.mark.parametrize("hours,pan_hours", [(0, 0), (24, 0), (24, 5)])
def test_batch_growth_keeps_a_longer_baseline_but_not_an_extra_dedupe_window(
    db: Session, queries: list[str], hours: int, pan_hours: int,
) -> None:
    seed(db, "old", timedelta(hours=12))
    first = {"key": "first", "pan_url": PAN, "num": 101}
    repeat = {"key": "repeat", "pan_url": PAN, "num": 160}
    kept, n = ledger.drop_recent(db, 1, "a", [first, repeat], hours=hours, pan_hours=pan_hours,
                                 hot_rise_only=True, hot_of=lambda it: it.get("num", 0), hot_min=1)
    assert kept == [first, repeat] and n == 0 and len(queries) == 1
    assert "_dedupe_hot" not in first and repeat["_dedupe_hot"] is True


def test_same_session_flush_policy_is_respected(db: Session) -> None:
    db.add(PushLedger(user_id=1, section="a", item_key="pending", pushed_at=NOW))
    assert not ledger.recent_keys(db, 1, "a") and db.new
    db.autoflush = True
    assert ledger.recent_keys(db, 1, "a") == {"pending"} and not db.new
    db.rollback()
    assert not ledger.recent_keys(db, 1, "a")


def test_read_failure_is_not_an_empty_history(db: Session) -> None:
    from app.db.push_ledger_repository import LedgerReadError

    PushLedger.__table__.drop(db.get_bind())
    with pytest.raises(LedgerReadError, match="读取推送台账失败"):
        ledger.drop_recent(db, 1, "a", [{"key": "a"}])


def test_cross_section_without_usable_links_skips_the_query(db: Session, queries: list[str]) -> None:
    items = [{"title": "只含标题"}, {"pan_url": "not-a-link"}, {"link": {"src_pan_url": ""}}]
    assert ledger.cross_section_seen(db, 1, "a", items) == {}
    assert queries == []


def test_cross_section_excludes_self_and_group_and_orders_by_first_hit(
    db: Session, queries: list[str],
) -> None:
    seed(db, "self", timedelta(hours=2))
    seed(db, "group", timedelta(hours=3), board="b")
    seed(db, "other-user", timedelta(hours=3), uid=2, board="c")
    seed(db, "expired", timedelta(hours=72, seconds=1), board="d")
    seed(db, "last", timedelta(hours=5), board="e")
    seed(db, "earlier", timedelta(hours=72), board="f")
    seed(db, "again", timedelta(hours=6), board="f")
    seed(db, "unrelated", timedelta(hours=3), board="g", pan="https://example.test/other")
    seen = ledger.cross_section_seen(db, 1, "a", [{"link": {"my_link": PAN}}], sections=("b",))
    assert seen == {ledger.pan_key(PAN): ["f", "e"]} and len(queries) == 1


def test_annotations_are_replaced_not_accumulated_when_reusing_items() -> None:
    item = {"src_pan_url": PAN, "pan_url": PAN, "title": "本轮"}
    seen = {ledger.pan_key(PAN): ["a", "b"]}
    assert ledger.annotate_cross_section([item], seen) == 1
    assert item["_cross_sections"] == ["a", "b"]
    assert ledger.annotate_cross_section([item], {}) == 0
    assert "_cross_sections" not in item and item["title"] == "本轮"
