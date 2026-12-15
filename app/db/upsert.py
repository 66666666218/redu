"""按主键原子写入。调用方负责事务边界，更新表达式直接引用库中的当前值。"""
from __future__ import annotations

from typing import Any

from sqlalchemy import Insert, Table
from sqlalchemy.dialects import mysql, sqlite


def upsert_statement(dialect: str, table: Table, values: dict[str, Any], updates: dict[str, Any]) -> Insert:
    """只用于主键为唯一冲突来源的表。MySQL 须保留赋值顺序，避免读取已更新的列。"""
    if dialect == "sqlite":
        stmt = sqlite.insert(table).values(values)
        return stmt.on_conflict_do_update(index_elements=list(table.primary_key), set_=updates)
    if dialect in ("mysql", "mariadb"):
        return mysql.insert(table).values(values).on_duplicate_key_update(list(updates.items()))
    raise ValueError(f"不支持的原子写入方言 {dialect}")
