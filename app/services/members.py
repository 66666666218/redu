"""付费群会员管理:按入群时间+周期生成"该收续费/该踢"名单,推飞书提醒运营者。

自动化边界(设计预留):当前只做"提醒运营者人工处理";自动私信/踢人需接
微信个人号机器人(封号风险),后续接入时把 notify 的名单转给执行器即可。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import Settings, get_settings
from app.db.models import GroupMember
from app.utils import get_logger

logger = get_logger(__name__)

GRACE_HOURS = 24  # 到期后宽限:24h 内=该私信收续费,超 24h=该踢出群聊


def _cycle_anchor(m: GroupMember) -> datetime:
    """周期锚点:续费过从最近一次续费起算,否则从入群起算。"""
    return m.last_renewed_at or m.joined_at


def member_state(m: GroupMember, now: datetime | None = None) -> dict:
    """计算单成员的到期信息:due_date / 剩余天数 / 当前应处状态(due|overdue|ok)。"""
    now = now or datetime.now()
    # 防御性钳制:即便 API 层已限制 joined_at 区间,历史脏数据仍可能撞 datetime
    # 上限(joined_at + timedelta(days=cycle_days) → OverflowError);单成员异常
    # 会连带击穿 GET /api/members 与每日 renewal_tick(后者跨租户全表遍历)。
    try:
        due = _cycle_anchor(m) + timedelta(days=m.cycle_days or 30)
    except OverflowError:
        due = datetime.max
    remaining = (due - now).total_seconds() / 86400
    if m.status in ("kicked", "exempt"):
        state = m.status
    elif remaining <= 0:
        state = "overdue" if remaining <= -GRACE_HOURS / 24 else "due"
    else:
        state = "ok"
    return {"due_date": due, "remaining_days": round(remaining, 1), "state": state}


def list_members(db: Session, user_id: int) -> list[dict]:
    rows = db.scalars(select(GroupMember).where(
        GroupMember.user_id == user_id).order_by(GroupMember.id)).all()
    now = datetime.now()
    out = []
    for m in rows:
        info = member_state(m, now)
        out.append({
            "id": m.id, "group_name": m.group_name, "nickname": m.nickname,
            "wechat_id": m.wechat_id,
            "joined_at": m.joined_at.isoformat(sep=" ", timespec="seconds"),
            "cycle_days": m.cycle_days,
            "last_renewed_at": m.last_renewed_at.isoformat(sep=" ", timespec="seconds")
            if m.last_renewed_at else None,
            "status": m.status, "note": m.note,
            "due_date": info["due_date"].isoformat(sep=" ", timespec="seconds"),
            "remaining_days": info["remaining_days"], "state": info["state"],
        })
    return out


def add_member(db: Session, user_id: int, nickname: str, joined_at: datetime,
               group_name: str = "", wechat_id: str = "", cycle_days: int = 30,
               note: str = "") -> GroupMember:
    m = GroupMember(user_id=user_id, nickname=(nickname or "").strip()[:128],
                    joined_at=joined_at, group_name=(group_name or "").strip()[:128],
                    wechat_id=(wechat_id or "").strip()[:128],
                    cycle_days=max(1, min(int(cycle_days or 30), 3650)), note=(note or "")[:255])
    db.add(m)
    db.commit()
    return m


def renew(db: Session, user_id: int, member_id: int) -> bool:
    """续费:刷新 last_renewed_at(回到新周期起点)。"""
    m = db.scalar(select(GroupMember).where(
        GroupMember.id == member_id, GroupMember.user_id == user_id))
    if m is None:
        return False
    m.last_renewed_at = datetime.now()
    m.status = "active"
    db.commit()
    return True


def set_status(db: Session, user_id: int, member_id: int, status: str) -> bool:
    if status not in ("active", "kicked", "exempt"):
        return False
    m = db.scalar(select(GroupMember).where(
        GroupMember.id == member_id, GroupMember.user_id == user_id))
    if m is None:
        return False
    m.status = status
    db.commit()
    return True


def delete_member(db: Session, user_id: int, member_id: int) -> bool:
    m = db.scalar(select(GroupMember).where(
        GroupMember.id == member_id, GroupMember.user_id == user_id))
    if m is None:
        return False
    db.delete(m)
    db.commit()
    return True


def _renewal_digest(due_list: list[GroupMember], overdue_list: list[GroupMember], now: datetime) -> str:
    lines: list[str] = []
    if due_list:
        lines.append("📞 今日该收续费(到期 24h 内):")
        for m in due_list:
            days_in = (now - m.joined_at).days
            lines.append(f"  · {m.nickname}"
                         + (f"({m.wechat_id})" if m.wechat_id else "")
                         + f"  群[{m.group_name or '默认'}] 入群第 {days_in} 天,已到期")
    if overdue_list:
        lines.append("❌ 超 24h 未续费,该踢出群聊:")
        for m in overdue_list:
            days_in = (now - m.joined_at).days
            lines.append(f"  · {m.nickname}"
                         + (f"({m.wechat_id})" if m.wechat_id else "")
                         + f"  群[{m.group_name or '默认'}] 入群第 {days_in} 天,超期未续")
    lines.append("(私信/踢群请手动处理;续费后在平台「会员」页点续费刷新周期)")
    return "\n".join(lines)


def _send_renewal(db: Session, settings: Settings, webhook: str, uid: int,
                  detail: str, message: str) -> bool | None:
    from app.services.alert_service import feishu_alert_gate
    from app.services.feishu_client import FeishuClient

    # 外层保存点跨越发送。SQLite 在首次写入为保存点时可能随 RELEASE 提前落库。
    with db.begin_nested() as gate:
        if not feishu_alert_gate(db, uid, "member_renewal", "daily_renewal_digest", 24, detail):
            return None
        if not FeishuClient(webhook, settings.feishu_secret).send(message):
            gate.rollback()
            return False
    db.commit()
    return True


def renewal_tick(settings: Settings | None = None, db: Session | None = None) -> dict:
    """每日检查:到期成员 → 飞书推运营者"该私信收续费";超 24h → "该踢出群聊"。

    每成员每天最多提醒一次(feishu_alert_gate 冷却);返回 {due: n, overdue: n}。
    """
    settings = settings or get_settings()
    from app.services.feishu import webhook_for

    wh = webhook_for(settings, "wechat") or settings.feishu_webhook
    own_session = db is None
    if own_session:
        from app.db import get_session_local
        db = get_session_local()()
    due_list: list[GroupMember] = []
    overdue_list: list[GroupMember] = []
    failed = 0
    try:
        now = datetime.now()
        rows = db.scalars(select(GroupMember).where(GroupMember.status == "active")
                          .order_by(GroupMember.id)).all()
        for m in rows:
            # 单成员兜底 try:joined_at/cycle_days 组合触发 OverflowError 或其它异常时
            # 只跳过该成员并记日志,不让整条每日续费提醒作业被一行脏数据打断
            # (renewal_tick 跨租户全表遍历,历史上任一行炸掉=所有租户都收不到提醒)。
            try:
                st = member_state(m, now)
            except Exception:  # noqa: BLE001
                failed += 1
                logger.exception("会员状态计算失败,已跳过 member_id=%s user_id=%s", m.id, m.user_id)
                continue
            if st["state"] == "due":
                due_list.append(m)
            elif st["state"] == "overdue":
                overdue_list.append(m)
        result = {"due": len(due_list), "overdue": len(overdue_list), "notified": False,
                  "failed": failed, "status": "partial" if failed else "skipped"}
        if not (due_list or overdue_list) or not wh:
            return result

        owner = (due_list or overdue_list)[0].user_id
        sent = _send_renewal(db, settings, wh, owner,
                             f"due={len(due_list)} overdue={len(overdue_list)}",
                             _renewal_digest(due_list, overdue_list, now))
        if sent:
            result.update(notified=True, status="partial" if failed else "success")
            logger.info("会员续费提醒已推送:due=%s overdue=%s", len(due_list), len(overdue_list))
        elif sent is False:
            result.update(status="failed", reason="续费通知未送达", failed=failed + 1)
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        if own_session:
            db.close()
