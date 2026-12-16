"""汇总一次推送任务的渠道返回值，未调用渠道时保留空轮语义。"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import ParamSpec

from app.services.job_result import JobResult

_P = ParamSpec("_P")
logger = logging.getLogger(__name__)


@dataclass
class PushTally:
    sent: int = 0
    failed: int = 0

    def send(self, deliver: Callable[_P, bool], /, *args: _P.args, **kwargs: _P.kwargs) -> None:
        """单条发送异常也记入失败，继续下一条。日志不包含消息或渠道地址。"""
        try:
            accepted = deliver(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 隔离不同渠道客户端的发送异常
            logger.warning("推送渠道调用异常 %s", type(exc).__name__)
            accepted = False
        if accepted:
            self.sent += 1
        else:
            self.failed += 1

    def result(self) -> JobResult:
        if self.failed:
            return JobResult(False, f"渠道调用失败 {self.failed}/{self.sent + self.failed}", self.sent)
        return JobResult(True if self.sent else None, count=self.sent)
