"""台账读模型：仅用 SQLite 内存库和虚构的板块、文章编号。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, insert
from sqlalchemy.orm import Session

from app.db.models import PushLedger, WechatArticle
from app.services import push_ledger as ledger

START = datetime(2026, 12, 12)
END = START + timedelta(days=1)


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    PushLedger.__table__.create(engine)
    WechatArticle.__table__.create(engine)
    with Session(engine, autoflush=False) as session:
        yield session
    engine.dispose()


@pytest.fixture
def reads(db: Session) -> list[tuple[str, tuple]]:
    queries: list[tuple[str, tuple]] = []

    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def count(conn: object, cursor: object, sql: str, params: tuple, *args: object) -> None:
        if sql.lstrip().startswith("SELECT"):
            queries.append((sql, params))

    return queries


def test_only_wechat_can_query_articles(db: Session, reads: list) -> None:
    ledger.record(db, 1, "other", [{"key": "art42", "title": "非文章"}], when=START)
    item = ledger.window(db, 1, "other", START, END)["items"][0]
    assert item["src_pan_url"] == "" and len(reads) == 1


def test_only_valid_ids_and_current_user_are_queried(db: Session, reads: list) -> None:
    keys = ["art" + "9" * 50, "art²", "art9999999999999999999", "art42"]
    ledger.record(db, 7, "wechat", [{"key": k, "title": k} for k in keys], when=START)
    rows = ledger.window(db, 7, "wechat", START, END)["items"]
    assert len(rows) == 4 and len(reads) == 2
    assert reads[1][1] == (7, 42)


def test_backfill_only_visible_items_in_bounded_batches(db: Session, reads: list) -> None:
    db.execute(insert(PushLedger), [dict(user_id=1, section="wechat", item_key=f"art{i}",
                                        pushed_at=START, metrics='{"views": 5}' if i == 801 else "")
                                    for i in range(1, 802)])
    top = ledger.window(db, 1, "wechat", START, END, top=1)
    assert top["rows"] == top["resources"] == 801 and len(top["items"]) == 1
    assert top["items"][0]["item_key"] == "art801" and reads[-1][1] == (1, 801)
    reads.clear()
    full = ledger.window(db, 1, "wechat", START, END)
    assert [len(params) for _, params in reads[1:]] == [401, 401, 2]
    assert [item["item_key"] for item in full["items"][:2]] == ["art801", "art1"]


def test_missing_article_table_is_a_redacted_side_failure(caplog: pytest.LogCaptureFixture) -> None:
    engine = create_engine("sqlite://")
    PushLedger.__table__.create(engine)
    with Session(engine) as session:
        ledger.record(session, 1, "wechat", [{"key": "art7", "title": "文章"}], when=START)
        assert ledger.window(session, 1, "wechat", START, END)["items"][0]["src_pan_url"] == ""
    engine.dispose()
    assert "回连源链失败" in caplog.text and "SELECT" not in caplog.text


def test_summary_uses_sql_counts_and_filtered_projections(db: Session, reads: list) -> None:
    for uid, section, when in ((1, "a", START), (1, "a", START), (1, "b", START), (1, "c", END),
                               (1, "d", START - timedelta(seconds=1)), (2, "e", START)):
        db.add(PushLedger(user_id=uid, section=section, item_key="one", pan_id="p", pushed_at=when))
    db.flush()
    assert ledger.boards_with_content(db, 1, START, END) == {"a": 2, "b": 1}
    assert len(reads) == 1 and "GROUP BY" in reads[0][0]
    assert ledger.window(db, 1, "a", START, END)["repeats"] == 1
    report = ledger.cross_section_summary(db, 1, START, END)
    assert report["rows"] == report["cross_rows"] == 3 and report["cross_total"] == 1
    assert report["cross"][0]["sections"] == {"a": 2, "b": 1}
    assert len(reads) == 3 and "push_ledger.pan_id" not in reads[1][0]
    assert "push_ledger.metrics" not in reads[2][0] and "push_ledger.author" not in reads[2][0]
