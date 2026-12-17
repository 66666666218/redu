"""SQLite 写事务监测：成功写入后登记，进程内共享一个按需采样的线程。"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import traceback
from collections.abc import Callable
from typing import NamedTuple
from weakref import WeakKeyDictionary, WeakSet, ref

from sqlalchemy import Connection, Engine, event
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.pool import ConnectionPoolEntry

from app.utils import get_logger

logger = get_logger("app.db.database")  # 保留现有日志分类和告警订阅。
_INSTALL_LOCK = threading.Lock()
_OWNER = "redian_write_owner"
_WRITE_HEADS = ("insert", "update", "delete", "replace")


class Write(NamedTuple):
    started: float
    stack: str
    thread: str


def is_busy(exc: BaseException) -> bool:
    """优先识别 SQLite 错误码，不按 SQL 绑定值判断。"""
    original = getattr(exc, "orig", exc)
    code = getattr(original, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) == sqlite3.SQLITE_BUSY
    return "database is locked" in str(original).lower()


def _caller_stack() -> str:
    # ORM flush 可能隔着十几层框架调用。只保留业务帧的位置，避免把源码内容写入日志。
    try:
        frames = traceback.extract_stack(limit=60)
    except Exception as exc:  # noqa: BLE001 - 调用栈诊断不能中断已成功的写入
        return f"调用位置不可用({type(exc).__name__})"
    return "\n".join(f'  File "{f.filename}", line {f.lineno}, in {f.name}' for f in frames
                     if "site-packages" not in f.filename and f.filename != __file__)


def _database(engine: Engine) -> str | int:
    name = engine.url.database
    return id(engine) if not name or name == ":memory:" else os.path.normcase(os.path.abspath(name))


class WriteSampler:
    """锁只用于登记、摘除与快照；不在锁内访问数据库或写日志。"""

    def __init__(self, threshold: Callable[[], float], *, period: float = 5, idle: float = 30) -> None:
        self.threshold = threshold
        self.period = period
        self.idle = idle
        self.active: WeakKeyDictionary[Connection, Write] = WeakKeyDictionary()
        self._warned: WeakSet[Connection] = WeakSet()
        self._changed = threading.Condition()
        self.worker: threading.Thread | None = None

    def record(self, conn: Connection, _cursor: object, statement: str, *_args: object) -> None:
        """仅 after_cursor_execute 成功后登记，不把还在等待写锁的连接算成持有者。"""
        if not statement.lstrip()[:8].lower().startswith(_WRITE_HEADS):
            return
        with self._changed:
            if conn in self.active:
                return
        entry = Write(time.monotonic(), _caller_stack(), threading.current_thread().name)
        conn.info[_OWNER] = ref(conn)
        try:
            with self._changed:
                self.active[conn] = entry
                if self.worker is None or not self.worker.is_alive():
                    worker = threading.Thread(target=self._run, daemon=True, name="sqlite-tx-sampler")
                    worker.start()
                    self.worker = worker
                self._changed.notify()
        except RuntimeError:
            logger.exception("SQLite 写事务采样线程未能启动，保留提交和回滚时的检查")

    def finish(self, conn: Connection, how: str) -> None:
        with self._changed:
            entry = self.active.pop(conn, None)
            self._warned.discard(conn)
        if entry is None:
            return
        held = time.monotonic() - entry.started
        if held >= self.threshold():
            logger.warning("SQLite 写事务**持有 %.1fs** 才 %s，开在:\n%s", held, how, entry.stack)

    def invalidate(self, _dbapi: object, record: ConnectionPoolEntry, _error: BaseException | None) -> None:
        owner = record.info.pop(_OWNER, None)
        conn = owner() if owner is not None else None
        if conn is not None:
            self.finish(conn, "连接失效")

    def snapshot(self, engine: Engine | None, victim: Connection | None = None) -> list[Write]:
        with self._changed:
            entries = list(self.active.items())
        target = _database(engine) if engine is not None else None
        return sorted((item for conn, item in entries if conn is not victim
                       and (target is None or _database(conn.engine) == target)), key=lambda item: item.started)

    def _overdue(self, now: float) -> list[Write]:
        with self._changed:
            due = [(conn, item) for conn, item in self.active.items()
                   if now - item.started >= self.threshold() and conn not in self._warned]
            self._warned.update(conn for conn, _ in due)
            return [item for _, item in due]

    def _run(self) -> None:
        tick = threading.Event()
        while True:
            with self._changed:
                if not self._changed.wait_for(lambda: bool(self.active), timeout=self.idle):
                    self.worker = None  # 与 record 共用锁，避免刚登记的新事务无人采样。
                    return
            tick.wait(self.period)
            now = time.monotonic()
            for entry in self._overdue(now):
                logger.warning("SQLite 写事务**已经持有 %.0fs 还没提交**(线程 %s)，开在:\n%s",
                               now - entry.started, entry.thread, "\n".join(entry.stack.splitlines()[-5:]))


def _report_lock(sampler: WriteSampler, context: ExceptionContext) -> None:
    if not is_busy(context.original_exception):
        return
    holders = sampler.snapshot(context.engine, context.connection)
    if not holders:
        logger.error("SQLite 撞锁(`database is locked`)—— 同库未发现其他登记写事务，请核对未登记连接和别的进程")
        return
    now = time.monotonic()
    parts = [f"  持有 {now - item.started:.1f}s(线程 {item.thread}),开在:\n"
             + "\n".join(item.stack.splitlines()[-4:]) for item in holders[:3]]
    logger.error("SQLite 撞锁(`database is locked`)—— 当前开着的写事务:\n%s", "\n".join(parts))


def install(engine: Engine, sampler: WriteSampler) -> None:
    """同一引擎不重复注册；空闲引擎无需启动采样线程。"""
    with _INSTALL_LOCK:
        if event.contains(engine, "after_cursor_execute", sampler.record):
            return
        event.listen(engine, "after_cursor_execute", sampler.record)
        event.listen(engine, "commit", lambda conn: sampler.finish(conn, "commit"))
        event.listen(engine, "rollback", lambda conn: sampler.finish(conn, "rollback"))
        event.listen(engine, "invalidate", sampler.invalidate)
        event.listen(engine, "handle_error", lambda ctx: _report_lock(sampler, ctx))
    try:
        with engine.connect() as conn:
            timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
            mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
        logger.info("SQLite 写事务看门狗已装(阈值 %.0fs);实测 busy_timeout=%sms, journal_mode=%s",
                    sampler.threshold(), timeout, mode)
    except Exception:  # noqa: BLE001 - 参数探测失败不应阻止启动
        logger.info("SQLite 写事务看门狗已装(阈值 %.0fs)，暂时无法读取连接参数", sampler.threshold())
