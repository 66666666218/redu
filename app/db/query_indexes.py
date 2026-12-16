"""核对计划依赖的索引名、列顺序、排序方向和完整性。"""
from __future__ import annotations

from sqlalchemy import Connection, text
from sqlalchemy.sql.operators import desc_op

from app.db.models import DASHBOARD_INDEXES, TREND_WINDOW_INDEXES, WATCH_SERIES_INDEX

ColumnOrder = tuple[str, bool]


def _expected() -> dict[tuple[str, str], list[ColumnOrder]]:
    indexes = (WATCH_SERIES_INDEX, *TREND_WINDOW_INDEXES, *DASHBOARD_INDEXES)
    expected = {
        (index.table.name, str(index.name)): [
            (column.name, getattr(expr, "modifier", None) is desc_op)
            for column, expr in zip(index.columns, index.expressions, strict=True)
        ] for index in indexes
    }
    # 公众号历史索引由启动迁移创建，没有绑定在模型上。
    expected["wechat_articles", "ix_wa_user_created"] = [("user_id", False), ("created_at", False)]
    return expected


def _sqlite_index(conn: Connection, table: str, name: str) -> list[ColumnOrder] | None:
    stmt = text("SELECT partial FROM pragma_index_list(:tbl) WHERE name = :idx")
    partial = conn.scalar(stmt, {"tbl": table, "idx": name})
    if partial is None:
        return None
    if partial:
        return []
    columns = text('SELECT name, "desc" FROM pragma_index_xinfo(:idx) WHERE "key" = 1 ORDER BY seqno')
    return [(column, bool(desc)) for column, desc in conn.execute(columns, {"idx": name})]


def _mysql_index(conn: Connection, table: str, name: str) -> list[ColumnOrder] | None:
    stmt = text("SELECT COLUMN_NAME, COLLATION, SUB_PART FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :tbl AND INDEX_NAME = :idx ORDER BY SEQ_IN_INDEX")
    rows = conn.execute(stmt, {"tbl": table, "idx": name}).all()
    if not rows:
        return None
    if any(prefix is not None or direction not in ("A", "D") for _, direction, prefix in rows):
        return []
    return [(column, direction == "D") for column, direction, _ in rows]


def index_status(conn: Connection) -> dict[str, str]:
    read = _sqlite_index if conn.dialect.name == "sqlite" else _mysql_index
    result = {}
    for (table, name), expected in _expected().items():
        actual = read(conn, table, name)
        result[name] = "missing" if actual is None else ("ok" if actual == expected else "mismatch")
    return result
