"""按启用账号核对最近已结束的自然周。仅发送管理员群汇总。"""
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.db.recruit_repository import enabled_week_dates
from app.services import feishu_client
from app.services.job_result import JobResult
from app.utils import get_logger
from app.utils.calendar_week import monday, stored_week
from config.settings import Settings, get_settings

logger = get_logger(__name__)
_USERS_PER_MESSAGE = 50


@dataclass
class ReminderPlan:
    latest: str
    missing: dict[int, list[str]] = field(default_factory=dict)
    invalid_users: set[int] = field(default_factory=set)


def build_plan(db: Session, weeks: int = 4, user_id: int | None = None) -> ReminderPlan:
    """一条查询覆盖窗口内所有账号。某账号日期异常时留待核对，其他账号继续。"""
    end = monday(datetime.now().astimezone().date())
    wanted = [(end - timedelta(weeks=i)).isoformat() for i in range(1, weeks + 1)]
    plan = ReminderPlan(wanted[0] if wanted else "")
    done: dict[int, set[str]] = {}
    for uid, raw in enabled_week_dates(db, end - timedelta(weeks=weeks), end, user_id):
        seen = done.setdefault(uid, set())
        if raw is None:  # 外联接未命中，用户整个窗口都没有周录。
            continue
        start = stored_week(raw)
        if start is None:
            plan.invalid_users.add(uid)
        else:
            seen.add(start)
    for uid, recorded in done.items():
        missing = [start for start in wanted if start not in recorded]
        if missing and uid not in plan.invalid_users:
            plan.missing[uid] = missing
    return plan


def _messages(plan: ReminderPlan) -> Iterator[str]:
    users = list(plan.missing.items())
    for i in range(0, len(users), _USERS_PER_MESSAGE):
        page = users[i:i + _USERS_PER_MESSAGE]
        last_missing = any(plan.latest in dates for _, dates in page)
        title = "该录上周拉新了" if last_missing else "请补录历史周拉新"
        lines = [f"📝 {title}", "请在「热点建议」页填写分渠道拉新数。以下日期为待录周的周一。"]
        lines.extend(f"用户 #{uid}　{'、'.join(dates)}" for uid, dates in page)
        yield "\n".join(lines)


def _deliver(plan: ReminderPlan, client: feishu_client.FeishuClient) -> JobResult:
    sent = failed = 0
    for message in _messages(plan):
        try:
            delivered = client.send(message)
        except Exception as exc:  # noqa: BLE001 - 单批失败不影响后续批次，避免记录外部异常正文。
            logger.warning("周录提醒请求异常 %s", type(exc).__name__)
            delivered = False
        if delivered:
            sent += 1
        else:
            failed += 1
    errors = []
    if failed:
        errors.append(f"周录提醒未送达 {failed}/{sent + failed} 批")
    if plan.invalid_users:
        errors.append(f"{len(plan.invalid_users)} 个账号的周录日期异常，请运行升级检查")
    if errors:
        detail = "，".join(errors)
        logger.warning("%s", detail)
        return JobResult(False, detail, sent)
    if sent:
        logger.info("周录提醒已送达 %d 批，共 %d 个账号", sent, len(plan.missing))
    return JobResult(True if sent else None, count=sent)


def recruit_reminder_job(settings: Settings | None = None) -> JobResult:
    """退出读会话后再通知，未配置管理员群时保持静默。"""
    from app.db import get_session_local

    st = settings or get_settings()
    webhook = (st.feishu_webhook_admin or "").strip()
    if not st.recruit_reminder_enabled or not webhook:
        return JobResult(None)
    try:
        with get_session_local()() as db:
            plan = build_plan(db)
    except Exception as exc:  # noqa: BLE001 - 任务边界只记录异常类型。
        logger.warning("周录提醒读取失败 %s", type(exc).__name__)
        return JobResult(False, "周录提醒读取失败")
    if not plan.missing and not plan.invalid_users:
        return JobResult(None)
    return _deliver(plan, feishu_client.FeishuClient(webhook, st.feishu_secret or ""))
