# -*- coding: utf-8 -*-
"""跨方言排序守卫 —— 2026-12-09 云端 `douyin_leads_dagua_tick` 每轮 1064 事故。

## 事故形状
`ORDER BY msg_time DESC NULLS LAST` 在 SQLite 上是合法的;云端 MySQL 8.0 **没有**
`NULLS LAST` 语法 ⇒ `pymysql.err.ProgrammingError: (1064, ... near 'NULLS LAST, ...')`。
本机测试全绿、只有部署侧炸 —— 正是「测试库方言 ≠ 生产库方言」这类事故。

## 这里钉住的两件事
1. `desc_nulls_last` 在 **MySQL 方言**下编译出的 SQL **不含 `NULLS LAST`**,
   且语义仍是「NULL 排最后」(`CASE WHEN col IS NULL` 升序在前);
2. 仓库里**不许再出现** `.nulls_last()` / `.nullslast()`(AST 查真实调用,
   不按子串 —— 注释里写这个名字是允许的,那是在解释历史)。
"""
import ast
import os
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import Column, DateTime, Integer, MetaData, Table, select
from sqlalchemy.dialects import mysql, sqlite

from app.utils.sql_order import desc_nulls_last

ROOT = Path(__file__).resolve().parent.parent


def test_desc_nulls_last_在MySQL方言下不出现NULLS_LAST():
    """★ 事故的直接回归:同一个 `order_by` 在 MySQL 上必须编译成合法 SQL。"""
    m = MetaData()
    t = Table("x", m, Column("msg_time", DateTime), Column("id", Integer))
    st = select(t.c.id).order_by(*desc_nulls_last(t.c.msg_time), t.c.id.desc())

    my = str(st.compile(dialect=mysql.dialect()))
    assert "NULLS LAST" not in my.upper(), f"MySQL 不接受 NULLS LAST:{my}"
    #: 语义:先按「是不是 NULL」升序(有值在前),再按值降序
    assert "IS NULL" in my, f"没有按 IS NULL 分组,MySQL 下 NULL 会排到最前:{my}"

    #: SQLite 侧同样合法(两个方言走同一句,长短歪了才看得出来)
    lite = str(st.compile(dialect=sqlite.dialect()))
    assert "NULLS LAST" not in lite.upper()


def _called_attr(node: ast.AST) -> str | None:
    """`x.desc().nullslast()` / `x.desc().nulls_last()` 里被调用的方法名。"""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    return node.func.attr


def test_仓库里不再有nulls_last调用():
    """AST 查**真实调用**,不作子串匹配 —— 注释里写这个名字是在解释历史,不算违规。"""
    hits: list[str] = []
    for p in (ROOT / "app").rglob("*.py"):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:  # 语法坏掉的另一个问题,不在这里兜
            continue
        for node in ast.walk(tree):
            name = _called_attr(node)
            if name in ("nulls_last", "nullslast"):
                hits.append(f"{p.relative_to(ROOT)}:{node.lineno}")
    assert not hits, (
        "这些地方还在用 `.nulls_last()`/`.nullslast()` —— 云端 MySQL 8.0 会 1064 "
        "(改用 app.utils.sql_order.desc_nulls_last):\n" + "\n".join(hits))
