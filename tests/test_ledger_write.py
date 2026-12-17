"""只用内存库核对台账的字段、事务及失败边界。"""
from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.db.models import PushLedger, RunRecord
from app.services import push_ledger as ledger


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(ledger, "_dead_snapshot", lambda *_: None)
    engine = create_engine("sqlite://")
    PushLedger.__table__.create(engine)
    RunRecord.__table__.create(engine)
    with Session(engine, autoflush=False) as session:
        yield session
    engine.dispose()


@pytest.mark.parametrize("item", [
    {"sample_urls": [None, " ", "https://example.test/a"]},
    {"link": {"origin_url": " https://example.test/b "}},
    {"sample_urls": ["https://example.test/c"], "link": {"url": "https://example.test/d"}},
])
def test_content_key_matches_recorded_fallback_url(db: Session, item: dict) -> None:
    assert ledger.record(db, 7, "board", [item]) == 1
    row = db.scalars(select(PushLedger)).one()
    assert row.item_key == row.url != ""
    assert ledger.drop_recent(db, 7, "board", [item], pan_hours=0) == ([], 1)


def test_long_metrics_keep_complete_fields_and_remain_readable(db: Session) -> None:
    metrics = {"长" * 300: 1, **{f"样本{i}": i for i in range(1, 50)}, "liked_count": 90}
    item = {"title": "样本", "metrics": metrics, "read_num": 19, "liked_count": 9}
    assert ledger.record(db, 7, "board", [item]) == 1
    raw = db.scalars(select(PushLedger.metrics)).one()
    assert 0 < len(raw) <= 255
    saved = json.loads(raw)
    assert saved["read_num"] == 19 and saved["liked_count"] == 90 and saved["样本1"] == 1
    assert ledger.last_metrics(db, 7, "board") == {"样本": saved}


def test_nonfinite_metrics_do_not_discard_the_row(db: Session) -> None:
    item = {"title": "样本", "metrics": {"bad": float("nan"), "num": 8}, "read_num": float("inf")}
    assert ledger.record(db, 7, "board", [item]) == 1
    assert ledger.last_metrics(db, 7, "board") == {"样本": {"num": 8}}


def test_first_write_respects_the_callers_rollback(db: Session) -> None:
    assert ledger.record(db, 7, "board", [{"title": "sample"}]) == 1
    assert ledger.recent_keys(db, 7, "board") == {"sample"}
    db.rollback()
    assert ledger.recent_keys(db, 7, "board") == set()


def test_sql_failure_rolls_back_only_the_ledger_and_redacts_input(
    db: Session, caplog: pytest.LogCaptureFixture,
) -> None:
    db.add(RunRecord(user_id=7, run_id="previous", kind="k", status="success"))
    db.flush()
    db.connection().exec_driver_sql(
        "CREATE TRIGGER reject_bad BEFORE INSERT ON push_ledger WHEN NEW.title='private-sample' "
        "BEGIN SELECT RAISE(ABORT, 'private-db-error'); END"
    )
    assert ledger.record(db, 7, "board", [{"title": "first"}, {"title": "private-sample"}]) == 0
    assert "推送台账写入失败" in caplog.text and "private-" not in caplog.text
    assert db.is_active and not db.in_nested_transaction()
    db.commit()
    assert db.scalar(select(RunRecord.run_id)) == "previous"
    assert db.scalar(select(PushLedger.id)) is None


def test_release_failure_is_not_reported_as_success(db: Session, caplog: pytest.LogCaptureFixture) -> None:
    @event.listens_for(db.get_bind(), "release_savepoint")
    def fail_release(*args: object) -> None:
        raise RuntimeError("private-release-error")

    assert ledger.record(db, 7, "board", [{"title": "sample"}]) == 0
    assert "推送台账写入失败" in caplog.text and "private-release-error" not in caplog.text
    db.rollback()


def test_bad_input_warning_does_not_echo_the_item(db: Session, caplog: pytest.LogCaptureFixture) -> None:
    class BadTitle:
        def __str__(self) -> str:
            raise ValueError("private-title")

    assert ledger.record(db, 7, "board", [{"title": BadTitle()}, {"title": "ok"}]) == 1
    assert "解析失败" in caplog.text and "private-title" not in caplog.text
