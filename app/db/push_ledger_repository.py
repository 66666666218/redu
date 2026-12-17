"""推送台账数据访问：复用调用者的 Session，不提交或回滚外层事务。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.db.models import PushLedger


class LedgerWriteError(RuntimeError):
    """包含保存点建立、写入及释放在内的记账失败。"""


def append_rows(session: Session, user_id: int, when: datetime, rows: list[dict[str, str]]) -> None:
    if not rows:
        return
    try:
        # SQLite 旧事务模式下首条 SAVEPOINT 会自成事务，RELEASE 后外层 rollback 无效。
        conn = session.connection(bind_arguments={"mapper": PushLedger})
        if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN")
        # 必须检查 RELEASE 的结果。忽略释放错误会让调用方把未确认的批次算作已记账。
        with session.begin_nested():
            session.add_all([PushLedger(user_id=user_id, pushed_at=when, **row) for row in rows])
            session.flush()
    except Exception as exc:  # 包括数据库驱动和保存点事件的异常，交由服务统一记录
        raise LedgerWriteError("推送台账批量写入失败") from exc
