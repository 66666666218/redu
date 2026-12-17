"""旧库升级：每列独立提交，数据回填完成后再单独核对各索引。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy import Connection, Engine, Index, inspect, text

from app.utils import get_logger

logger = get_logger(__name__)


def column_ddl(coldef: str) -> tuple[str, bool]:
    """把列定义改成 **MySQL 也吃得下**的形态。返回 `(列定义, 是否要把存量行补成空串)`。

    ⚠️ **为什么必须做**(2026-10-05 生产定位到根因):
    **MySQL 不允许 `TEXT`/`BLOB`/`JSON` 列带 `DEFAULT`**(报 `1101`),而本地 SQLite 允许。
    于是 `channels TEXT DEFAULT ''` 这条**在远程库上必失败** —— 而失败一列会把它**后面
    所有列**一起挡掉(原实现共用一个事务),**远程库就这样静默冻住**。

    这里把 TEXT 类的 `DEFAULT ...` 摘掉,并让调用方加完列后
    `UPDATE ... SET col='' WHERE col IS NULL` —— **语义与 `DEFAULT ''` 等价**
    (代码本来都按 `or ""` 读)。非 TEXT 类(VARCHAR/INTEGER/DATETIME)**原样返回**。
    """
    parts = coldef.split()
    # ⚠️ `coldef` 是 **`列名 类型 [DEFAULT ...]`**(如 `channels TEXT DEFAULT ''`),
    # **第一个词是列名不是类型** —— 我第一版就按第一个词判,结果全部原样返回、等于没改
    # (测试当场打出来才看见)。
    typ = parts[1].upper() if len(parts) > 1 else ""
    typ = typ.split("(")[0]        # `VARCHAR(500)` → `VARCHAR`
    if typ in ("TEXT", "LONGTEXT", "MEDIUMTEXT", "TINYTEXT", "BLOB", "JSON") and " DEFAULT " in coldef:
        return coldef.split(" DEFAULT ")[0].strip(), True
    return coldef, False


def _add_column(conn: Connection, table: str, definition: str) -> None:
    """表和列定义仅来自项目内置的 ADDITIONS。不要接受外部输入。"""
    ddl, fill_text = column_ddl(definition)
    column = ddl.split()[0]
    mark_history = (table, column) == ("wechat_articles", "pushed_at")
    # sqlite3 的旧事务模式不会为 DDL 开启事务。回填失败时必须能一并撤回加列。
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN")
    # 只标记升级前已存在的行，避免将升级期间刚入库的文章误判成已推送。
    last_id = conn.scalar(text("SELECT MAX(id) FROM wechat_articles")) if mark_history else None
    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))
    if mark_history and last_id is not None:
        conn.execute(text("UPDATE wechat_articles SET pushed_at = created_at "
                          "WHERE pushed_at IS NULL AND id <= :last_id"), {"last_id": last_id})
    elif fill_text:
        conn.execute(text(f"UPDATE {table} SET {column} = '' WHERE {column} IS NULL"))


def _add_missing_columns(engine: Engine, existing: set[str], additions: Mapping[str, Sequence[str]]) -> None:
    inspector = inspect(engine)
    for table, definitions in additions.items():
        if table not in existing:
            continue
        columns = {c["name"] for c in inspector.get_columns(table)}
        for definition in definitions:
            column = definition.split()[0]
            if column in columns:
                continue
            try:
                with engine.begin() as conn:
                    _add_column(conn, table, definition)
            except Exception:
                logger.exception("迁移跳过 %s.%s，请核对加列和回填结果，其余列继续", table, column)


def _ensure_indexes(engine: Engine, indexes: tuple[Index, ...]) -> None:
    """新表由 metadata 建索引。旧表在补列后逐个核对，单个索引失败不阻塞其余迁移。"""
    inspector = inspect(engine)
    for index in indexes:
        table = index.table.name
        try:
            if not inspector.has_table(table):
                continue
            if any(i["name"] == index.name for i in inspector.get_indexes(table)):
                continue
            columns = {c["name"] for c in inspector.get_columns(table)}
            if not set(index.columns.keys()).issubset(columns):
                logger.warning("缺少列，暂缓创建查询索引 %s", index.name)
                continue
            index.create(engine)
        except Exception:
            logger.exception("无法创建查询索引 %s，保留原查询路径", index.name)


def _retire_watch_index(engine: Engine) -> None:
    """跨板块同词允许共存。只移除该表旧版三列唯一索引，不能仅按名称删除。"""
    try:
        with engine.begin() as conn:
            indexes = inspect(conn).get_indexes("douhot_watch")
            old = next((item for item in indexes if item["name"] == "uq_watch"), None)
            if not old or not old["unique"] or old["column_names"] != ["user_id", "list_type", "keyword"]:
                return
            options = old.get("dialect_options") or {}
            if options.get("sqlite_where") is not None or options.get("mysql_length") is not None:
                return
            if conn.dialect.name == "mysql":
                conn.execute(text("DROP INDEX uq_watch ON douhot_watch"))
            elif conn.dialect.name == "sqlite":
                conn.execute(text("DROP INDEX IF EXISTS uq_watch"))
    except Exception:
        logger.exception("移除旧版关键词唯一索引失败，请核对跨板块同词关注")


def migrate(engine: Engine, additions: Mapping[str, Sequence[str]], indexes: tuple[Index, ...]) -> None:
    """反射、回填和补建索引不嵌套借连接，兼容单连接池与 SQLite 内存库。"""
    existing = set(inspect(engine).get_table_names())
    _add_missing_columns(engine, existing, additions)
    _ensure_indexes(engine, indexes)
    if "douhot_watch" in existing:
        _retire_watch_index(engine)
    if "user_schedules" in existing:
        with engine.begin() as conn:
            conn.execute(text("UPDATE user_schedules SET interval_minutes = 60 "
                              "WHERE section = 'wechat' AND interval_minutes = 360"))
