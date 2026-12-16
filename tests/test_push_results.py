"""用本地会话和渠道替身验证调度结果及原有整数接口。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.db.database import Base
from app.db.models import HotSourceItem, User, WechatArticle
from app.services import feishu, feishu_client, hot_sources, push_timeline, tenant
from app.services.feishu import _jobs
from app.services.job_result import JobResult
from app.services.notifier import NullNotifier
from config.settings import Settings


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine("sqlite://")
    factory = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr("app.db.get_session_local", lambda: factory)
    try:
        Base.metadata.create_all(engine)
        with factory.begin() as db:
            db.add(User(id=1, username="one", email="one@example.test", password_hash="x", enabled=True))
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> Mock:
    client = Mock()
    client.send.return_value = False
    client.send_card.return_value = True
    for module in (feishu, feishu_client):
        monkeypatch.setattr(module, "FeishuClient", Mock(return_value=client))
    monkeypatch.setattr(tenant, "get_user_notifier", Mock(return_value=client))
    monkeypatch.setattr(tenant, "build_weekly_summary", Mock(return_value="周报"))
    return client


@pytest.mark.parametrize("kind", ["daily", "analysis", "insight", "hotrank", "weekly"])
def test_no_channel_skips_without_a_failure(sessions: sessionmaker[Session], channel: Mock,
                                          monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    monkeypatch.setattr(tenant, "get_user_notifier", Mock(return_value=NullNotifier()))
    assert push_timeline._run(kind, Settings(_env_file=None)) == JobResult(None)
    channel.send.assert_not_called()
    channel.send_card.assert_not_called()


@pytest.mark.parametrize("kind", ["hotrank", "analysis", "insight", "weekly"])
def test_channel_rejection_and_success(sessions: sessionmaker[Session], channel: Mock, kind: str) -> None:
    settings = Settings(_env_file=None, feishu_webhook="mock", feishu_webhook_wechat="mock")
    if kind in {"hotrank", "analysis"}:
        assert push_timeline._run(kind, settings) == JobResult(None)
        channel.send.assert_not_called()
    with sessions.begin() as db:
        db.add(HotSourceItem(user_id=1, source="hupu", title="头条", rank=1))
        db.add(WechatArticle(user_id=1, title="副业教程", content="副业 AI 教程", author="科技",
                             url="https://example.test/article", publish_at=datetime.fromisoformat("2026-12-15 07:30")))
    assert push_timeline._run(kind, settings) == JobResult(False, "渠道调用失败 1/1")
    channel.send.return_value = True
    assert push_timeline._run(kind, settings) == JobResult(True, count=1)
    assert channel.send.call_count == 2


def test_daily_partial_failure_keeps_success_count(sessions: sessionmaker[Session], channel: Mock,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None, feishu_webhook="mock")
    monkeypatch.setattr(_jobs, "time", Mock())
    monkeypatch.setattr(_jobs, "build_daily", Mock(return_value="日报"))
    monkeypatch.setattr(_jobs, "build_keyword_card", Mock(return_value={"title": "关键词"}))
    channel.send.side_effect = RuntimeError("模拟发送异常")
    assert push_timeline._run("daily", settings) == JobResult(False, "渠道调用失败 1/2", 1)
    assert feishu.run_feishu_daily(settings) == 1
    assert channel.send.call_count == channel.send_card.call_count == 2


def test_legacy_numbers(sessions: sessionmaker[Session], channel: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None, feishu_webhook="mock")
    monkeypatch.setattr(tenant, "get_settings", lambda: settings)
    channel.send.return_value = True
    assert feishu.run_feishu_insight_digest(settings) == 1
    assert tenant.run_weekly_summary() == 1
    assert hot_sources.push_hot_rank_card_all_users(settings) == 0
    assert feishu.run_feishu_wechat_analysis(settings) == 0


def test_weekly_continues_after_preparation_and_channel_failure(
    sessions: sessionmaker[Session], channel: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sessions.begin() as db:
        for uid in range(2, 6):
            db.add(User(id=uid, username=str(uid), password_hash="x", enabled=uid != 4,
                        email=f"{uid}@example.test" if uid != 5 else None))
    prepared: list[tuple[int, Session]] = []
    active: list[bool] = []

    def prepare(db: Session, uid: int, _: Settings) -> str:
        prepared.append((uid, db))
        if uid == 1:
            raise ValueError("模拟准备失败")
        return str(uid)

    def deliver(_subject: str, body: str) -> bool:
        active.append(any(db.in_transaction() for _, db in prepared))
        return body == "3"

    monkeypatch.setattr(tenant, "build_weekly_summary", prepare)
    channel.send.side_effect = deliver
    outcome = tenant.weekly_summary_job(Settings(_env_file=None))
    assert outcome == JobResult(False, "周报准备失败 1，渠道调用失败 1/2", 1)
    assert [uid for uid, _ in prepared] == [1, 2, 3]
    assert active == [False, False]


def test_weekly_rechecks_recipient_and_handles_list_failure(
    sessions: sessionmaker[Session], channel: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sessions.begin() as db:
        db.add(User(id=2, username="two", password_hash="x", enabled=False, email="two@example.test"))
    monkeypatch.setattr(tenant.repository, "weekly_recipient_ids", Mock(return_value=[2, 3]))
    assert tenant.weekly_summary_job(Settings(_env_file=None)) == JobResult(None)
    monkeypatch.setattr(tenant.repository, "weekly_recipient_ids", Mock(side_effect=RuntimeError("模拟异常")))
    assert tenant.weekly_summary_job(Settings(_env_file=None)) == JobResult(False, "读取周报收件人失败")
    channel.send.assert_not_called()
