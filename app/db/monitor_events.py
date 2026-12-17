"""可选数据库诊断的注册与故障隔离，独立于影响事务语义的监听器。"""
from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import suppress
from weakref import WeakKeyDictionary

from sqlalchemy import Engine, event

from app.utils import get_logger

logger = get_logger(__name__)
_lock = threading.Lock()
_installed: WeakKeyDictionary[Engine, set[str]] = WeakKeyDictionary()
Listener = Callable[..., None]


def _guarded(name: str, callback: Listener) -> Listener:
    """即使监测或日志处理器失败，也不改变数据库返回值或原始异常。"""
    reported = False

    def listen(*args: object) -> None:
        nonlocal reported
        try:
            callback(*args)
        except Exception:
            if not reported:
                reported = True
                with suppress(Exception):
                    logger.warning("数据库监测回调异常，已忽略 monitor=%s", name)

    return listen


def install_once(engine: Engine, name: str, listeners: dict[str, Listener]) -> None:
    """只在引擎公开前安装。某个事件不可用时撤销本组，不影响其他组。"""
    with _lock:
        groups = _installed.setdefault(engine, set())
        if name in groups:
            return
        added: list[tuple[str, Listener]] = []
        try:
            for key, callback in listeners.items():
                listener = _guarded(name, callback)
                event.listen(engine, key, listener)
                added.append((key, listener))
        except Exception:
            for key, listener in reversed(added):
                with suppress(Exception):
                    event.remove(engine, key, listener)
        else:
            groups.add(name)
            return
    with suppress(Exception):
        logger.warning("数据库监测未启用 monitor=%s", name)
