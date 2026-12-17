"""判重命中的依据也必须是比较涨幅的依据。所有链接均为本地样本。"""
from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import PushLedger
from app.services import push_ledger as ledger

SOURCE = "https://example.test/s/source"
DISPLAY = "https://example.test/s/display"
OTHER = "https://example.test/s/other"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(ledger, "_dead_snapshot", lambda *_: None)
    engine = create_engine("sqlite://")
    PushLedger.__table__.create(engine)
    with Session(engine, autoflush=False) as session:
        yield session
    engine.dispose()


def article(key: str, source: str, display: str, reads: int, title: str = "同一份资源") -> dict:
    return {"key": key, "src_pan_url": source, "pan_url": display, "read_num": reads, "title": title}


def filter_rising(db: Session, item: dict) -> tuple[list[dict], int]:
    return ledger.drop_recent(db, 1, "wechat", [item], hours=24, pan_hours=72,
                              hot_of=lambda it: it.get("read_num"), hot_min=1,
                              hot_rise_only=True, in_batch=False)


@pytest.mark.parametrize("display", [OTHER, "", DISPLAY, SOURCE])
def test_source_hit_uses_source_heat_even_without_a_display_url(db: Session, display: str) -> None:
    ledger.record(db, 1, "wechat", [article("art1", SOURCE, DISPLAY, 100)])
    item = article("art2", SOURCE, display, 150)
    assert filter_rising(db, item) == ([item], 0)
    assert item["_dedupe_hot"] is True


def test_explicit_source_is_recognized_when_it_becomes_the_display_link(db: Session) -> None:
    ledger.record(db, 1, "wechat", [article("art1", SOURCE, DISPLAY, 100)])
    assert filter_rising(db, article("art2", SOURCE, SOURCE, 149)) == ([], 1)


def test_display_and_title_hit_uses_display_heat_not_a_different_source(db: Session) -> None:
    ledger.record(db, 1, "wechat", [article("art1", SOURCE, DISPLAY, 100)])
    item = article("art2", OTHER, DISPLAY, 150)
    assert filter_rising(db, item) == ([item], 0)
    assert item["_dedupe_hot"] is True
    assert filter_rising(db, article("art3", OTHER, DISPLAY, 149)) == ([], 1)


def test_content_first_then_source_then_display(db: Session) -> None:
    ledger.record(db, 1, "wechat", [article("old", "", "", 500),
                                   article("origin", SOURCE, OTHER, 200),
                                   article("mine", OTHER, DISPLAY, 10)])
    assert filter_rising(db, article("old", SOURCE, DISPLAY, 300)) == ([], 1)
    assert filter_rising(db, article("new", SOURCE, DISPLAY, 160)) == ([], 1)
    item = article("new", SOURCE, DISPLAY, 260)
    assert filter_rising(db, item) == ([item], 0) and item["_dedupe_hot"] is True


def test_missing_source_heat_cannot_borrow_unrelated_display_heat(db: Session) -> None:
    ledger.record(db, 1, "wechat", [article("origin", SOURCE, OTHER, 0), article("mine", "", DISPLAY, 10)])
    assert filter_rising(db, article("new", SOURCE, DISPLAY, 300)) == ([], 1)


def test_empty_content_key_is_not_evidence_of_a_duplicate(db: Session) -> None:
    ledger.record(db, 1, "other", [{"pan_url": SOURCE}])
    different = {"pan_url": DISPLAY}
    assert ledger.drop_recent(db, 1, "other", [different, {"pan_url": SOURCE}]) == ([different], 1)


def test_guarded_folder_remembers_more_than_its_first_resource() -> None:
    a = {"pan_url": DISPLAY, "title": "公考真题资料"}
    b = {"pan_url": DISPLAY, "title": "儿童涂色模板"}
    c = {"pan_url": DISPLAY, "title": "儿童涂色模板 #活动"}
    kept, dropped = ledger.drop_recent(None, 1, "folder", [a, b, c], chain_title_guard=True)
    assert kept == [a, b] and kept[0] is a and kept[1] is b and dropped == 1
    assert ledger.drop_recent(None, 1, "folder", [a, b, c], in_batch=False) == ([a, b, c], 0)


@pytest.mark.parametrize("invalid", ["NaN", float("inf"), "-inf", "1e9999"])
def test_nonfinite_heat_does_not_bypass_dedupe(db: Session, invalid: object) -> None:
    ledger.record(db, 1, "wechat", [article("art1", SOURCE, DISPLAY, 100)])
    item = {"key": "art1", "read_num": invalid}
    assert filter_rising(db, item) == ([], 1)
    assert ledger.drop_recent(db, 1, "wechat", [item], hot_of=lambda it: it["read_num"], hot_min=1) == ([], 1)
    assert "_dedupe_hot" not in item


def test_bad_or_missing_latest_metrics_do_not_revive_an_older_baseline(db: Session) -> None:
    ledger.record(db, 1, "wechat", [article("old", SOURCE, OTHER, 50)])
    db.add(PushLedger(user_id=1, section="wechat", item_key="newer", pan_id=ledger.pan_key(SOURCE),
                      metrics="[100]"))
    db.flush()
    assert filter_rising(db, article("new", SOURCE, OTHER, 500)) == ([], 1)


def test_dead_and_rejected_items_do_not_consume_batch_slots(
    db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Dead:
        def is_dead(self, url: str) -> bool:
            return url == DISPLAY

    monkeypatch.setattr(ledger, "_dead_snapshot", lambda *_: Dead())
    ledger.record(db, 1, "wechat", [article("seen", "", "", 10)])
    a, b, c = (article("dead", SOURCE, DISPLAY, 1000), article("seen", SOURCE, OTHER, 10),
               article("new", SOURCE, OTHER, 10))
    stats = {"extra": 1}
    kept, dropped = ledger.drop_recent(db, 1, "wechat", [a, b, c], stats=stats,
                                       hot_of=lambda it: it["read_num"], hot_min=100)
    assert kept == [c] and dropped == 2 and stats == {"extra": 1, "dead": 1, "dropped": 2}
    assert "_dedupe_hot" not in a
