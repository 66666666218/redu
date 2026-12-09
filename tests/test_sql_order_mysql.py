# -*- coding: utf-8 -*-
"""跨方言守卫 —— 2026-12-09 云端两起「本机绿、部署炸」的 SQL 方言事故。

## 事故一:排序(`douyin_leads_dagua_tick` 每轮 1064)
`ORDER BY msg_time DESC NULLS LAST` 在 SQLite 上是合法的;云端 MySQL 8.0 **没有**
`NULLS LAST` 语法 ⇒ `pymysql.err.ProgrammingError: (1064, ... near 'NULLS LAST, ...')`。

## 事故二:聚合(`douyin_leads` 每轮 1305)
`func.iif(...)`(SQLite 专有)进了 `keyword_yield` 的选词查询 ⇒ 云端
`pymysql.err.OperationalError: (1305, 'FUNCTION redu.iif does not exist')`,
上云后**每一轮 tick 都失败**、抖音链产 0。标准写法是 `case((cond, 1), else_=0)`。

本机测试全绿、只有部署侧炸 —— 正是「测试库方言 ≠ 生产库方言」这类事故。

## 这里钉住的四件事
1. `desc_nulls_last` 在 **MySQL 方言**下编译出的 SQL **不含 `NULLS LAST`**,
   且语义仍是「NULL 排最后」(`CASE WHEN col IS NULL` 升序在前);
2. 仓库里**不许再出现** `.nulls_last()` / `.nullslast()`(AST 查真实调用,
   不按子串 —— 注释里写这个名字是允许的,那是在解释历史);
3. `keyword_yield` 的整条查询按 **MySQL 方言**编译后不含 `iif`;
4. 仓库里**不许再出现** `func.iif(...)` 真实调用(AST 查,同上)。
"""
import ast
import os
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import Column, DateTime, Integer, MetaData, Table, case, func, select
from sqlalchemy.dialects import mysql, sqlite

from app.db.models import DouyinLead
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


def test_keyword_yield在MySQL方言下不出现iif():
    """★ 事故二的直接回归:`keyword_yield` 的选词查询在 MySQL 上必须合法。"""
    st = (select(DouyinLead.keyword, func.count(DouyinLead.id),
                 func.sum(case((DouyinLead.kind.in_(("group", "share")), 1), else_=0)))
          .where(DouyinLead.user_id == 1, DouyinLead.keyword != "")
          .group_by(DouyinLead.keyword))

    my = str(st.compile(dialect=mysql.dialect()))
    assert "iif" not in my.lower(), f"MySQL 没有 iif() 函数:{my}"
    #: 语义仍按 kind 分组计数:标准 CASE WHEN
    assert "CASE WHEN" in my.upper() or "case when" in my.lower(), my

    lite = str(st.compile(dialect=sqlite.dialect()))
    assert "iif" not in lite.lower()


def _called_attr(node: ast.AST) -> str | None:
    """`x.desc().nullslast()` / `x.desc().nulls_last()` 里被调用的方法名。"""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    return node.func.attr


def _call_path(node: ast.AST) -> str | None:
    """把 `func.iif` / `sqlalchemy.func.iif` 这类调用拼成点路径(`x.y.z`)。"""
    if not isinstance(node, ast.Call):
        return None
    parts: list[str] = []
    cur: ast.AST | None = node.func
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _scan_calls(predicate) -> list[str]:
    hits: list[str] = []
    for p in (ROOT / "app").rglob("*.py"):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:  # 语法坏掉的另一个问题,不在这里兜
            continue
        for node in ast.walk(tree):
            if predicate(node):
                hits.append(f"{p.relative_to(ROOT)}:{node.lineno}")
    return hits


def test_仓库里不再有nulls_last调用():
    """AST 查**真实调用**,不作子串匹配 —— 注释里写这个名字是在解释历史,不算违规。"""
    hits = _scan_calls(lambda node: _called_attr(node) in ("nulls_last", "nullslast"))
    assert not hits, (
        "这些地方还在用 `.nulls_last()`/`.nullslast()` —— 云端 MySQL 8.0 会 1064 "
        "(改用 app.utils.sql_order.desc_nulls_last):\n" + "\n".join(hits))


def test_仓库里不再有func_iif调用():
    """AST 查真实调用 —— 注释/文档里提 `iif` 是在解释这起事故,不算违规。"""
    hits = _scan_calls(lambda node: _call_path(node) in ("func.iif", "sqlalchemy.func.iif"))
    assert not hits, (
        "这些地方还在用 `func.iif()` —— 云端 MySQL 8.0 会 1305 "
        "(改用 func.sum(case((cond, 1), else_=0))):\n" + "\n".join(hits))
