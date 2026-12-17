"""慢 SQL 诊断：只计游标执行阶段，不记录语句、参数、异常文本或行内容。"""
from __future__ import annotations

import threading
import time
import traceback
from collections.abc import Callable
from itertools import islice

from sqlalchemy import Engine
from sqlalchemy.engine import ExceptionContext, ExecutionContext

from app.db import monitor_events
from app.utils import get_logger

logger = get_logger(__name__)
_STARTED = "_redian_cursor_started_ns"
_OPERATIONS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "REPLACE", "WITH", "CREATE", "ALTER", "DROP"})
_COOLDOWN_NS = 60_000_000_000


def _operation(statement: str | None) -> str:
    # 只认固定首词；注释、方言语句、非法 SQL 等绝不原样输出。
    parts = (statement or "")[:32].split(maxsplit=1)
    first = parts[0].upper() if parts else ""
    return first if first in _OPERATIONS else "OTHER"


def _location() -> str:
    """只在实际告警时找最近的应用模块和行号，不读取源码或绝对路径。"""
    for frame, lineno in islice(traceback.walk_stack(None), 64):
        module = frame.f_globals.get("__name__", "")
        if module.startswith("app.") and module not in {__name__, monitor_events.__name__}:
            return f"{module}:{lineno}"
    return "-"


class _Queries:
    def __init__(self, threshold_ms: int, clock: Callable[[], int]) -> None:
        self.threshold_ns = threshold_ms * 1_000_000
        self.clock = clock
        self._lock = threading.Lock()
        # 有界键集：仅按首词白名单与执行结果分组，失败不会被成功日志限流。
        self._windows: dict[tuple[str, str], tuple[int, int]] = {}

    def before(self, _conn: object, _cursor: object, _sql: object, _params: object,
               context: ExecutionContext | None, _many: bool) -> None:
        if context is not None:
            setattr(context, _STARTED, self.clock())

    def after(self, _conn: object, _cursor: object, sql: str, _params: object,
              context: ExecutionContext | None, many: bool) -> None:
        self._finish(context, sql, many, "ok")

    def failed(self, error: ExceptionContext) -> None:
        context = error.execution_context
        if context is not None:  # 建连、预检等错误不属于游标执行。
            self._finish(context, error.statement, context.executemany, "error")

    def _finish(self, context: ExecutionContext | None, sql: str | None, many: bool, result: str) -> None:
        started = getattr(context, _STARTED, None)
        if started is None:
            return
        delattr(context, _STARTED)
        now = self.clock()
        duration = now - started
        if duration < self.threshold_ns:
            return
        operation = _operation(sql)
        key = (operation, result)
        with self._lock:
            until, skipped = self._windows.get(key, (now, 0))
            if now < until:
                self._windows[key] = (until, skipped + 1)
                return
            self._windows[key] = (now + _COOLDOWN_NS, 0)
        logger.warning("慢 SQL op=%s result=%s duration_ms=%d batch=%d source=%s suppressed=%d",
                       operation, result, duration // 1_000_000, int(many), _location(), skipped)


def install(engine: Engine, *, threshold_ms: int, clock: Callable[[], int] = time.monotonic_ns) -> None:
    if threshold_ms <= 0:
        return
    queries = _Queries(threshold_ms, clock)
    monitor_events.install_once(engine, "query", {
        "before_cursor_execute": queries.before,
        "after_cursor_execute": queries.after,
        "handle_error": queries.failed,
    })
