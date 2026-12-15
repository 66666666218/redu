"""每用户采集频率设置(见 doc/dev.md §6)。

用户可为 微博/闲鱼/抖音 三个板块**分别**设置采集间隔(分钟),或单独关掉某个板块。
本模块只管"频率的读写与到期判定",实际执行在 `app/services/scheduler.py`。

为什么用"间隔 + 上次运行时间"而不是每人一条 Cron:
用户改设置后无需重建调度作业(调度器每分钟读库判定),且天然避开了
"API 进程改配置、调度进程不知道"的跨进程同步问题。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import User, UserCookie, UserSchedule
from app.utils import get_logger

logger = get_logger(__name__)

SECTIONS = ("weibo", "xianyu", "douhot", "baidu", "wechat")
SECTION_LABELS = {"weibo": "微博热搜", "xianyu": "闲鱼热榜", "douhot": "抖音热点", "baidu": "百度热搜",
                  "wechat": "公众号监听"}
# 板块 → 必需的 Cookie 平台(三个板块的 runner 都要求用户配好自己的 Cookie)
SECTION_COOKIE = {"weibo": "weibo", "xianyu": "goofish", "douhot": "douyin"}
# 可选档位(分钟);闲鱼/抖音是登录态接口,过于频繁有风控与 Cookie 失效风险
INTERVAL_CHOICES = (10, 30, 60, 120, 180, 360, 720, 1440)
MIN_INTERVAL = 10
MAX_INTERVAL = 1440
# 默认采集间隔(分钟):运营商/登录态接口过于频繁易触发风控或 Cookie 失效,故默认 2 小时;
# 公众号监听走微信读书免费源(cover 稳定,2s 限速已内置),默认 60 分钟逼近实时
# (App 端是推送式秒级同步,轮询 60 分钟 = 最坏延迟 1h、平均 30min,对网盘推广足够)
DEFAULT_INTERVAL = 120
DEFAULT_INTERVALS = {"wechat": 60}
# 公众号监听的定点时刻(服务器本地时区小时)。
# 单一事实源:scheduler 的 CronTrigger 与界面"下次预计"都读它,免得改一处漏一处。
#
# ★ 2026-11-17 加 **10 点**(4:00/8:00/**10:00**/14:00/20:00)—— 依据是**当天时效**的实测:
#   近 7 天 1642 篇「发布小时 × 入库轮次」的交叉表显示,公众号发文是 **07 点(340 篇)/
#   08 点(328 篇)双峰**,占全部 41%。而 08:02 那轮只捞到其中 **170 篇(延迟中位 1.0h)**,
#   另 **169 篇要拖到 14:02(延迟中位 7.1h)** —— 因为书架信号 `lastChapterCreateTime`
#   滞后:08:00 刚发的文,08:02 的书架还没反映,该号被粗筛 `skip` 掉,只能等下一轮。
#   ⇒ 08→14 之间空 6 小时正是这个滞后吃掉的;插一轮 10:00 把那 169 篇的延迟压到 ~2h。
#
# ⚠️ **不要指望靠它多要列表额度**:网页 `/web/mp/articles` 的会话额度实测 ≈29 是
#   **整个会话共享**的,04 点那轮就打掉 21 发(`ok=21`),到 14 点恒 `ok=0`。
#   新加这轮捞新文靠的是 **cover(每号一次、不占列表额度)**,它才是凌晨那轮
#   `new=172.8`(列表只问 28.5 个号)的真正来源。加轮次不等于加列表请求。
WECHAT_LISTEN_HOURS = (4, 8, 10, 14, 20)
WECHAT_LISTEN_MINUTE = 2


def wechat_fixed_hours() -> str:
    return " / ".join(f"{h:02d}:{WECHAT_LISTEN_MINUTE:02d}" for h in sorted(WECHAT_LISTEN_HOURS))


def _wechat_slot(now: datetime) -> datetime:
    """最近已到的定点。延迟执行仍归到同一个时段，午夜前后按前日末轮处理。"""
    for hour in sorted(WECHAT_LISTEN_HOURS, reverse=True):
        point = now.replace(hour=hour, minute=WECHAT_LISTEN_MINUTE, second=0, microsecond=0)
        if point <= now:
            return point
    return (now - timedelta(days=1)).replace(hour=max(WECHAT_LISTEN_HOURS), minute=WECHAT_LISTEN_MINUTE,
                                             second=0, microsecond=0)


def next_wechat_listen_at(now: datetime | None = None) -> datetime:
    """下一个监听定点:今天尚未到的最早定点,都没有则明天最早那个。"""
    now = now or datetime.now()
    for hour in sorted(WECHAT_LISTEN_HOURS):
        cand = now.replace(hour=hour, minute=WECHAT_LISTEN_MINUTE, second=0, microsecond=0)
        if cand > now:
            return cand
    first = min(WECHAT_LISTEN_HOURS)
    return (now + timedelta(days=1)).replace(hour=first, minute=WECHAT_LISTEN_MINUTE, second=0, microsecond=0)


def wechat_listen_gap_hours() -> float:
    """定点之间最大的空档(小时)——健康页判"数据停滞"的基准。

    定点是不均匀分布的(20:02→次日 04:02 空 8h),用用户 interval_minutes(默认 60)
    会把正常的夜间空档算成"停滞 8.8h"而误标 DEGRADED。
    """
    hours = sorted(WECHAT_LISTEN_HOURS)
    gaps = [b - a for a, b in zip(hours, hours[1:])] + [24 - hours[-1] + hours[0]]
    return float(max(gaps))


def section_default_interval(section: str) -> int:
    return DEFAULT_INTERVALS.get(section, DEFAULT_INTERVAL)


class ScheduleError(ValueError):
    """频率设置非法。"""


def normalize_interval(minutes: object) -> int:
    """校验采集间隔:必须是整数分钟,且不低于 `MIN_INTERVAL`(防止打爆三方接口)。"""
    try:
        value = int(minutes)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ScheduleError(f"采集间隔必须是整数分钟,收到:{minutes!r}") from exc
    if value < MIN_INTERVAL:
        raise ScheduleError(f"采集间隔不能小于 {MIN_INTERVAL} 分钟(防止触发平台风控)")
    if value > MAX_INTERVAL:
        raise ScheduleError(f"采集间隔不能大于 {MAX_INTERVAL} 分钟(1 天)")
    return value


def _to_dict(db: Session, row: UserSchedule) -> dict:
    return {
        "section": row.section,
        "label": SECTION_LABELS.get(row.section, row.section),
        "interval_minutes": row.interval_minutes,
        "enabled": bool(row.enabled),
        # 没配 Cookie 的板块会被调度器跳过,前端据此提示用户去配,免得"设了频率却没数据"
        "cookie_ready": not missing_cookie(db, row.user_id, row.section),
        "last_run_at": row.last_run_at.isoformat(sep=" ", timespec="seconds") if row.last_run_at else None,
        "next_run_at": _next_run(row).isoformat(sep=" ", timespec="seconds") if row.enabled else None,
        # 定点板块(公众号)不理会 interval:前端据此说明"改间隔不影响它"
        "fixed_hours": wechat_fixed_hours() \
            if row.section == "wechat" else "",
    }


def _next_run(row: UserSchedule) -> datetime:
    """下次预计运行时间;从未跑过则视为立即。

    公众号监听是定点作业(interval 被 claim_schedule(force=True)无视),
    按"上次 + 间隔"估会把人骗到"还要等 60 分钟",这里直接报下一个定点。
    """
    if row.section == "wechat":
        return next_wechat_listen_at()
    if row.last_run_at is None:
        return datetime.now()
    return row.last_run_at + timedelta(minutes=row.interval_minutes)


def get_or_create(db: Session, user_id: int, section: str) -> UserSchedule:
    """取该用户该板块的频率设置,不存在则按默认值建一条。"""
    if section not in SECTIONS:
        raise ScheduleError(f"不支持的板块:{section}")
    row = db.scalar(select(UserSchedule).where(UserSchedule.user_id == user_id, UserSchedule.section == section))
    if row is None:
        row = UserSchedule(user_id=user_id, section=section, interval_minutes=section_default_interval(section), enabled=True)
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            # 判空与写入非原子:并发首次访问同一 (用户,板块) 撞唯一约束 → 回滚后取已存在行。
            db.rollback()
            row = db.scalar(select(UserSchedule).where(
                UserSchedule.user_id == user_id, UserSchedule.section == section))
    return row


def list_schedules(db: Session, user_id: int) -> dict:
    """列出该用户三个板块的频率(缺失的按默认值补齐)。"""
    return {
        "choices": list(INTERVAL_CHOICES),
        "min_interval": MIN_INTERVAL,
        "items": [_to_dict(db, get_or_create(db, user_id, section)) for section in SECTIONS],
    }


def set_schedule(
    db: Session,
    user_id: int,
    section: str,
    interval_minutes: object | None = None,
    enabled: bool | None = None,
) -> dict:
    """设置某板块的采集间隔/开关(两者均可单独更新)。"""
    row = get_or_create(db, user_id, section)
    if interval_minutes is not None:
        row.interval_minutes = normalize_interval(interval_minutes)
    if enabled is not None:
        row.enabled = bool(enabled)
    db.commit()
    logger.info("用户 %s 的 %s 频率更新为 %s 分钟(启用=%s)", user_id, section, row.interval_minutes, row.enabled)
    return _to_dict(db, row)


def ensure_all_users(db: Session) -> int:
    """为所有用户补齐三个板块的频率记录,返回新建条数。

    调度器每轮开头调用:新注册用户、以及本功能上线前的老用户,都能自动纳入定时采集,
    不必等他们打开一次设置页。

    ⚠️ **2026-11-23**:这里**故意不按角色关掉**不归本实例的板块。本实例跑不跑,
    判据在 `scheduler._section_allowed`(`collect_tick`)与 `_kind_allowed`
    (重试/手动采集/失败告警),那才是唯一事实源。此处若也按角色把 `enabled` 写死,
    一旦部署换角色(或本机手工放开某板块),旧行永远停在 `enabled=0`,反而更难查。
    """
    user_ids = db.scalars(select(User.id)).all()
    existing = {tuple(r) for r in db.execute(select(UserSchedule.user_id, UserSchedule.section)).all()}
    created = 0
    for uid in user_ids:
        for section in SECTIONS:
            if (uid, section) not in existing:
                db.add(UserSchedule(user_id=uid, section=section, interval_minutes=section_default_interval(section), enabled=True))
                created += 1
    if created:
        db.commit()
        logger.info("为用户补齐采集频率记录 %s 条", created)
    return created


def missing_cookie(db: Session, user_id: int, section: str) -> bool:
    """该板块是否因缺少 Cookie 而跑不了(跑了只会刷一堆失败记录)。

    行不存在 → 缺;行存在但明文为空串 → 缺(空 Cookie 每轮撞 ValueError);
    行存在但解密失败(密钥轮换) → 不算缺,让采集报出真实错误而非静默跳过。
    """
    platform = SECTION_COOKIE.get(section)
    if not platform:
        return False
    from app.security import decrypt_cookie

    rows = db.scalars(select(UserCookie.cookie).where(
        UserCookie.user_id == user_id, UserCookie.platform == platform)).all()
    if not rows:
        return True
    for cipher in rows:
        try:
            if (decrypt_cookie(cipher) or "").strip():
                return False
        except Exception:  # noqa: BLE001 - 坏行不算缺,交给采集路径暴露问题
            return False
    return True  # 全是空串


def due_schedules(db: Session, now: datetime | None = None) -> list[UserSchedule]:
    """扫描所有到期(该跑)的设置:该板块已启用、所属用户未被停用,且距上次运行已满间隔(或从未跑过)。

    必须排除被管理员停用(`User.enabled=False`)的用户:停用时其 `UserSchedule.enabled` 仍为 True,
    若不剔除,collect_tick/wechat_collect_tick 会继续每分钟为其采集并向飞书推实时提醒——
    与 scheduler 里 douhot_window_tick/_agent_learn_all/agent_tick_all_users 的 User.enabled 过滤一致。
    用"不在停用用户集合"而非内联 User JOIN:无对应 User 行的孤儿频率记录维持旧行为(仍到期),
    只精确剔除显式停用者,避免依赖 FK 也便于既有单测(以 user_id 建频率、不建 User 行)。
    """
    now = now or datetime.now()
    disabled_ids = select(User.id).where(User.enabled.is_(False))
    rows = db.scalars(
        select(UserSchedule)
        .where(UserSchedule.enabled.is_(True), UserSchedule.user_id.notin_(disabled_ids))
        .order_by(UserSchedule.id)
    ).all()
    return [r for r in rows if r.last_run_at is None or now - r.last_run_at >= timedelta(minutes=r.interval_minutes)]


def enabled_section_schedules(db: Session, section: str) -> list[UserSchedule]:
    """某板块所有"已启用 + 用户未停用"的采集设置,**无视用户间隔**。

    供公众号定点作业用:这类作业的触发时刻由 CronTrigger 决定,
    本身就代表调度意图;若复用 due_schedules 的间隔判定,设了 ≥360 分钟间隔的用户
    会在某些定点(如 4:00→8:00 仅隔 4h)永久不被选入候选,静默丢轮且无失败记录。
    并发防重交给调用方的 claim_schedule(force=True)按时段原子更新,不靠这里的间隔。
    与 due_schedules 同口径用 `notin_(停用 id)` 精确剔除显式停用者(孤儿频率记录维持旧行为)。
    """
    disabled_ids = select(User.id).where(User.enabled.is_(False))
    return list(db.scalars(
        select(UserSchedule)
        .where(UserSchedule.enabled.is_(True),
               UserSchedule.section == section,
               UserSchedule.user_id.notin_(disabled_ids))
        .order_by(UserSchedule.id)
    ).all())


def claim_schedule(db: Session, row: UserSchedule, now: datetime | None = None,
                   force: bool = False) -> bool:
    """原子抢占:仅当该设置仍处于"到期未跑"状态时,把 last_run_at 置为 now。

    条件 UPDATE:SELECT 到执行完成的间隙里,另一个进程可能已抢跑同一任务并
    刷新了 last_run_at——以 `last_run_at <= now - interval`(与 due_schedules
    同一到期判定)为条件即可把竞态挡住:对方抢跑后 last_run_at≈now,必然 > now-interval。
    rowcount=0 = 已被抢占,调用方必须跳过。执行前抢占同时天然实现 mark_ran 的
    "无论成败都标记"(失败重试仍由 retry_failed_runs 负责)。
    """
    from datetime import timedelta
    from sqlalchemy import update

    now = now or datetime.now()
    if force:
        # 每个用户/板块一行。由数据库比较时段起点，即使另一个进程重新读到了新值也不能重复领取。
        slot = _wechat_slot(now)
        guard = UserSchedule.last_run_at.is_(None) | (UserSchedule.last_run_at < slot)
    else:
        expiry = now - timedelta(minutes=row.interval_minutes or 1)
        guard = (UserSchedule.last_run_at.is_(None)) | (UserSchedule.last_run_at <= expiry)
    result = db.execute(
        update(UserSchedule)
        .where(UserSchedule.id == row.id, UserSchedule.enabled.is_(True), guard)
        .values(last_run_at=now)
    )
    db.commit()
    return result.rowcount > 0


def mark_ran(db: Session, row: UserSchedule, now: datetime | None = None) -> None:
    """标记本轮已执行。

    **无论成败都要标记**:否则失败的任务会每分钟重试一次,把三方接口打爆;
    失败重试交给 `app/admin.py::retry_failed_runs`(每 30 分钟、限 3 次)。
    """
    row.last_run_at = now or datetime.now()
    db.commit()
