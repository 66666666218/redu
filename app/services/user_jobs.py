"""多用户调度作业的公共执行与结果汇总。"""
from collections.abc import Callable

from sqlalchemy.orm import Session

from app.db.repository import enabled_user_ids
from app.services.job_result import JobResult
from app.utils import get_logger

logger = get_logger(__name__)


def run_user_job(label: str, task: Callable[[Session, int], JobResult]) -> JobResult:
    """单用户自行提交，异常回滚后继续。部分失败仍保留成功完成的业务数量。"""
    from app.db import get_session_local

    done = failed = count = 0
    first_error = ""
    with get_session_local()() as db:
        for uid in enabled_user_ids(db):
            try:
                outcome = task(db, uid)
            except Exception as exc:
                db.rollback()
                logger.exception("%s失败 user=%s", label, uid)
                outcome = JobResult(False, type(exc).__name__)
            count += outcome.count
            if outcome.ok is False:
                if db.in_transaction():
                    db.rollback()
                failed += 1
                first_error = first_error or f"user={uid} {outcome.error}"
            elif outcome.ok:
                done += 1
    if failed:
        return JobResult(False, f"{label} 失败 {failed}/{done + failed}，{first_error}"[:255], count)
    return JobResult(True if done else None, count=count)
