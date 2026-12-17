"""按引擎观察有界连接池的借用情况，不干预连接、事务或排队策略。"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable

from sqlalchemy import Engine
from sqlalchemy.pool import QueuePool

from app.db.monitor_events import install_once
from app.utils import get_logger

logger = get_logger(__name__)
_COOLDOWN_NS = 60_000_000_000


class _Loans:
    def __init__(self, capacity: int, warn_percent: int, hold_ms: int, clock: Callable[[], int]) -> None:
        self.capacity = capacity
        self.threshold = (capacity * warn_percent + 99) // 100
        self.hold_ms = hold_ms
        self.clock = clock
        self._lock = threading.Lock()
        # 不持有连接；同一个池槽失效重连或 detach 后再借出时，物理连接不同。
        self._started: dict[int, int] = {}
        self._next: dict[str, int] = {}
        self._alerted = False

    def _due(self, kind: str, now: int) -> bool:
        if now < self._next.get(kind, now):
            return False
        self._next[kind] = now + _COOLDOWN_NS
        return True

    def checkout(self, dbapi: object, _record: object, _proxy: object) -> None:
        with self._lock:
            now = self.clock()
            self._started[id(dbapi)] = now
            count = len(self._started)
            if not self.threshold or count < self.threshold:
                return
            kind = "满载" if count >= self.capacity else "高占用"
            if not self._due(kind, now):
                return
            self._alerted = True
            oldest = (now - min(self._started.values())) // 1_000_000
        logger.warning("数据库连接池%s active=%d capacity=%d oldest_ms=%d", kind, count, self.capacity, oldest)

    def finish(self, dbapi: object, _record: object, *_args: object) -> None:
        with self._lock:
            started = self._started.pop(id(dbapi), None)
            if started is None:  # 失效后还可能收到 checkin(None)，或来自已替换的旧池。
                return
            now = self.clock()
            count = len(self._started)
            held = (now - started) // 1_000_000
            slow = self.hold_ms and held >= self.hold_ms and self._due("长持有", now)
            recovered = self._alerted and count < self.threshold
            if recovered:
                self._alerted = False
        if slow:
            logger.warning("数据库连接长持有 held_ms=%d active=%d capacity=%d", held, count, self.capacity)
        if recovered:
            logger.info("数据库连接池占用恢复 active=%d capacity=%d", count, self.capacity)

    def reset(self, _engine: Engine) -> None:
        with self._lock:
            self._started.clear()
            self._next.clear()
            self._alerted = False


def install(engine: Engine, *, max_overflow: int, warn_percent: int, hold_ms: int,
            clock: Callable[[], int] = time.monotonic_ns) -> None:
    """容量使用建池时的溢出配置，不读取私有属性；无界池和内存线程池不参与。"""
    pool = engine.pool
    if not isinstance(pool, QueuePool) or pool.size() <= 0 or max_overflow < 0 or not (warn_percent or hold_ms):
        return
    loans = _Loans(pool.size() + max_overflow, warn_percent, hold_ms, clock)
    install_once(engine, "pool", {
        "checkout": loans.checkout, "checkin": loans.finish, "invalidate": loans.finish,
        "detach": loans.finish, "engine_disposed": loans.reset,
    })
