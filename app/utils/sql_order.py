"""排序辅助:跨方言的「NULL 排最后」。

## 为什么要有它(2026-12-09 云端事故)
`ORDER BY x DESC NULLS LAST` 是 SQLite/PostgreSQL 的写法,**MySQL 8.0 及以前根本没有
`NULLS LAST` 语法** —— 隧道代理报的是 `pymysql.err.ProgrammingError: (1064, ...
near 'NULLS LAST, ...')`。云端 `douyin_leads_dagua_tick` 因此**每轮都炸**,
而本机 SQLite 上完全正常 ⇒ 只部署侧能看见。

## 等价写法
对 `DESC` 排序,MySQL 下「NULL 排最后」= 先按 `IS NULL` 升序(NULL=1 排后)、再按值降序:
`ORDER BY (x IS NULL) ASC, x DESC`。SQLite 与 MySQL 都认这个布尔表达式,
所以**统一走它**比按方言分叉更省心(分叉写法在测试里与生产走的是两条语句,长歪了看不出来)。

⚠️ 只支持 DESC 的场景。要 ASC 且 NULL 最后,得换成 `(x IS NOT NULL) ASC, x ASC` ——
现仓里没有这种用法,别照抄本函数去猜。
"""
from __future__ import annotations

from sqlalchemy import case
from sqlalchemy.sql import ColumnElement


def desc_nulls_last(col: ColumnElement) -> tuple[ColumnElement, ColumnElement]:
    """返回两个排序项:`(col IS NULL) ASC, col DESC`。

    用法:
        `.order_by(*desc_nulls_last(Model.msg_time), Model.id.desc())`
    """
    return case((col.is_(None), 1), else_=0), col.desc()
