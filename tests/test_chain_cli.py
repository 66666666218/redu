"""命令行与定时报告共用调度路径；用替身阻断真实探测、数据库连接与消息发送。"""
from __future__ import annotations

import json
from typing import NamedTuple
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from app.services import chain_health as health
from config.settings import Settings


class _Stubs(NamedTuple):
    factory: Mock
    session: Mock
    collect: Mock
    channel: Mock
    client: Mock


@pytest.fixture
def stubs(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> _Stubs:
    session = Mock(spec=Session)
    factory = Mock(return_value=session)
    for path in ("app.db.get_session_local", "app.db.database.get_session_local"):
        monkeypatch.setattr(path, lambda: factory)
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    collect = Mock(return_value=[("合成", [{"name": "样例", "level": health.GREEN, "detail": "正常"}])])
    monkeypatch.setattr(health, "collect_sections", collect)
    channel = Mock(return_value="offline")
    client = Mock()
    monkeypatch.setattr("app.services.feishu_client.webhook_for", channel)
    monkeypatch.setattr("app.services.feishu_client.FeishuClient", client)
    return _Stubs(factory, session, collect, channel, client)


@pytest.mark.parametrize("delivered", [True, False])
def test_push_collects_exactly_once_and_releases_session_before_delivery(
    stubs: _Stubs, settings: Settings, capsys: pytest.CaptureFixture[str], delivered: bool,
) -> None:
    def send(text: str) -> bool:
        stubs.session.close.assert_called_once_with()
        assert "链路体检" in text and "样例" in text
        return delivered

    stubs.client.return_value.send.side_effect = send
    assert health.main(["--push"]) == 0
    stubs.channel.assert_called_once_with(settings, "admin")
    stubs.factory.assert_called_once_with()
    stubs.collect.assert_called_once_with(stubs.session, settings)
    stubs.client.return_value.send.assert_called_once()
    assert capsys.readouterr().out.strip() == f"已推送: {int(delivered)}"


def test_no_channel_never_starts_probes(stubs: _Stubs, capsys: pytest.CaptureFixture[str]) -> None:
    stubs.channel.return_value = ""
    assert health.main(["--push"]) == 0
    assert capsys.readouterr().out.strip() == "已推送: 0"
    stubs.factory.assert_not_called()
    stubs.collect.assert_not_called()
    stubs.client.assert_not_called()


@pytest.mark.parametrize("args", [[], ["--json"], ["--json", "--push"], ["--push", "--json"]])
def test_text_and_json_never_send(stubs: _Stubs, capsys: pytest.CaptureFixture[str], args: list[str]) -> None:
    assert health.main(args) == 0
    text = capsys.readouterr().out
    if args:
        assert json.loads(text) == dict(stubs.collect.return_value)
    else:
        assert "【合成】" in text and "小结:" in text
    stubs.collect.assert_called_once()
    stubs.session.close.assert_called_once_with()
    stubs.channel.assert_not_called()
    stubs.client.assert_not_called()


@pytest.mark.parametrize("args", [[], ["--json"], ["--push"]])
def test_cli_masks_internal_errors_and_closes_session(
    stubs: _Stubs, capsys: pytest.CaptureFixture[str], args: list[str],
) -> None:
    stubs.collect.side_effect = RuntimeError("仅内部可见的诊断文本")
    assert health.main(args) == 1
    output = capsys.readouterr()
    assert not output.out and "RuntimeError" in output.err and "仅内部" not in output.err
    stubs.session.close.assert_called_once_with()
    stubs.client.assert_not_called()


def test_sender_error_is_not_retried_or_exposed(stubs: _Stubs, capsys: pytest.CaptureFixture[str]) -> None:
    stubs.client.return_value.send.side_effect = ValueError("内部渠道详情")
    assert health.main(["--push"]) == 1
    output = capsys.readouterr()
    assert "发送报告失败" in output.err and "ValueError" in output.err and "内部渠道" not in output.err
    assert not output.out
    stubs.collect.assert_called_once()
    stubs.session.close.assert_called_once_with()
    stubs.client.return_value.send.assert_called_once()


def test_scheduler_still_sees_collection_failures(stubs: _Stubs, settings: Settings) -> None:
    stubs.collect.side_effect = ValueError("内部原因")
    with pytest.raises(RuntimeError, match="生成报告失败") as error:
        health.chain_report_tick(settings)
    assert "内部原因" not in str(error.value)
    stubs.session.close.assert_called_once_with()
    stubs.client.assert_not_called()
