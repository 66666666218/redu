"""独立检查命令使用的只读连接，避开应用启动时的建表、迁移与 SQLite 写入配置。"""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import URL, Connection, Engine, create_engine, make_url


def sqlite_reader(path: Path) -> Engine:
    if not path.is_file():
        raise FileNotFoundError
    uri = path.resolve().as_uri() + "?mode=ro"
    return create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))


def mysql_reader(url: URL) -> Engine:
    if url.drivername not in {"mysql", "mysql+pymysql"} or not url.database:
        raise ValueError("需要 MySQL 数据库地址")
    return create_engine(url.set(drivername="mysql+pymysql"))


def reader_engine(path: Path | None, mysql_env: str | None) -> Engine:
    """两个只读命令都必须显式指定唯一的数据来源。"""
    if (path is None) == (mysql_env is None):
        raise ValueError("只允许指定一个目标")
    if path is not None:
        return sqlite_reader(path)
    return mysql_reader(make_url(os.environ[mysql_env or ""]))


@contextmanager
def read_only_connection(engine: Engine) -> Iterator[Connection]:
    """独立命令使用一次性引擎。异常由命令统一转成退出码和可公开的错误信息。"""
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("BEGIN" if engine.dialect.name == "sqlite" else "START TRANSACTION READ ONLY")
            yield conn
    finally:
        engine.dispose()
