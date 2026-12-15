"""热点建议路由:一键标记「已发」+ 结算 + 拉新周录(预测→下注→结算闭环的 API 面)。"""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.db import get_db, suggestion_repository
from app.db.models import HotspotSuggestion, User
from app.db.recruit_repository import recent_rows
from app.services import hotspot_agent, recruit_week
from app.utils.calendar_week import parse_day

router = APIRouter()


def _hot_item(r, now: datetime) -> dict:
    """把一行热榜条目转成**前端/分析用**的字典。

    ⚠️ 2026-10-10 起多给两样东西,原因是"**`captured_at` 不等于新鲜度**":
    同一个老帖被我们每小时反复扫到,`captured_at` 照样是"刚刚",看着像新热点。
    `published_at` 才是**内容自己的发布时刻**,`age_hours` 是**由它算出的"内容有多旧"**。
    ⇒ 判定"是不是新东西"要**看 `age_hours`,不要看 `captured_at`**。
    源不给时间时 `published_at` 为空串、`age_hours` 为 `null`(**不知道**,不是 0)。
    """
    pub = getattr(r, "published_at", None)
    return {
        "rank": r.rank, "title": r.title, "url": r.url, "extra": r.extra,
        "published_at": pub.isoformat(sep=" ", timespec="seconds") if pub else "",
        "age_hours": round((now - pub).total_seconds() / 3600, 1) if pub else None,
    }


class ActedIn(BaseModel):
    acted: bool = True


class RecruitIn(BaseModel):
    week_start: str          # 所在周任意日期 YYYY-MM-DD，按周一归档
    recruits: int
    # **分渠道明细**(2026-10-03 用户口径:"我只能给你我的",且要分渠道):
    # 如 `{"douyin": 42, "wechat": 18}`。只有分开录,才能分别对账两条链;
    # 给了明细就以**明细之和**为准(免得总数和明细打架)。
    channels: dict[str, int] = {}
    note: str = ""


@router.post("/api/hotspot/suggestions/{sid}/acted")
def mark_acted(sid: int, payload: ActedIn | None = None,
               user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """一键标记某条建议「已发」(下注)。

    只有 acted 的建议 + **结算信号**,才构成 Agent 的"预测→结算"学习样本;
    没执行的建议不进样本(否则把"没发"误学成"发了没效果")。
    ⚠️ 结算信号 2026-09-29 起是 **`repost_gain`(盘链扩散)**,不再是夸克 save_pv
    (夸克不提供链接级转存数,采集链已休眠、端点 2026-10-03 删除)。见 `settle_suggestions`。
    """
    row = db.scalar(select(HotspotSuggestion).where(
        HotspotSuggestion.id == sid, HotspotSuggestion.user_id == user.id))
    if row is None:
        raise HTTPException(404, "建议不存在")
    acted = bool(payload.acted) if payload else True
    row.acted = acted
    row.acted_at = datetime.now() if acted else None
    db.commit()
    return {"status": "ok", "id": row.id, "keyword": row.keyword, "acted": row.acted}


@router.post("/api/hotspot/suggestions/{sid}/draft")
def suggestion_draft(sid: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """生成并保存建议文案，返回与回看列表一致的文本。"""
    out = hotspot_agent.generate_draft(db, user.id, sid)
    if out.get("status") == "not_found":
        raise HTTPException(404, "建议不存在")
    if out.get("status") == "no_llm_key":
        raise HTTPException(400, "未配置 DEEPSEEK_API_KEY,无法生成文案")
    if out.get("status") == "failed":
        raise HTTPException(502, "AI 文案生成失败,请稍后重试")
    if out.get("status") == "read_failed":
        raise HTTPException(503, "建议读取失败，请稍后重试")
    if out.get("status") == "save_failed":
        raise HTTPException(503, "文案保存失败，请先刷新列表确认结果")
    return out


@router.get("/api/hotspot/hot-rank")
def hot_rank(per: int = 10, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """多平台热榜(v2.10.0 前端入口):各源最新一轮 top N(B站/豆瓣自研 + newsnow 长尾)。"""
    from sqlalchemy import func, select

    from app.db.models import HotSourceItem
    from app.services.hot_sources import _PLAT_LABEL

    per = max(1, min(int(per or 10), 30))
    latest = db.execute(
        select(HotSourceItem.source, func.max(HotSourceItem.captured_at))
        .where(HotSourceItem.user_id == user.id)
        .group_by(HotSourceItem.source)).all()
    now = datetime.now()
    out = []
    for src, ts in latest:
        rows = db.scalars(select(HotSourceItem).where(
            HotSourceItem.user_id == user.id, HotSourceItem.source == src,
            HotSourceItem.captured_at == ts).order_by(HotSourceItem.rank).limit(per)).all()
        out.append({
            "source": str(src), "label": _PLAT_LABEL.get(str(src), str(src)),
            "captured_at": ts.isoformat(sep=" ", timespec="seconds") if ts else "",
            "items": [_hot_item(r, now) for r in rows],
        })
    # 自研优先(B站/豆瓣)在前,其余按平台名
    out.sort(key=lambda p: (p["source"] not in ("bilibili", "douban"), p["source"]))
    return {"platforms": out, "count": len(out)}


@router.get("/api/hotspot/suggestions")
def list_suggestions(limit: int = 50, acted: bool | None = None,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """按时间倒序回看建议，含已保存的发布文案。"""
    try:
        rows = suggestion_repository.recent_for_user(db, user.id, max(0, min(limit, 200)), acted)
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(503, "建议列表读取失败，请稍后重试") from exc
    return {"total": len(rows), "list": [{
        "id": r.id, "keyword": r.keyword, "kind": r.kind, "growth": r.growth,
        "platforms": r.platforms, "opportunity": r.opportunity,
        "resource_title": r.resource_title, "link": r.link, "plan": r.plan, "draft": r.draft or "",
        "saves": r.saves, "saves_at": r.saves_at.isoformat() if r.saves_at else None,
        "acted": r.acted, "acted_at": r.acted_at.isoformat() if r.acted_at else None,
        "article_id": r.article_id,
        # 保留数值字段以兼容旧客户端。未结算时不声明口径，不能把默认值当成真实零。
        "repost_gain": r.repost_gain,
        "repost_version": r.repost_version if r.settled_at is not None else None,
        "settled_at": r.settled_at.isoformat() if r.settled_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]}


@router.post("/api/hotspot/settle")
def settle(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """结算带链建议的后续引用作者数，每日 22:04 自动运行，也可手动补跑。"""
    try:
        return hotspot_agent.settle_suggestions(db, user.id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"结算失败:{type(exc).__name__}") from exc


@router.post("/api/hotspot/recruits")
def upsert_recruit(payload: RecruitIn, user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> dict:
    """录入/更新夸克官方拉新后台的周度拉新数(方案B 总账,人工周录)。

    给了 `channels` 就**以明细之和为准**(避免总数与明细对不上,后面没法对账)。
    """
    try:
        week = parse_day(payload.week_start)
    except ValueError as exc:
        raise HTTPException(400, "week_start 需为 YYYY-MM-DD") from exc
    chans = {str(k)[:16]: max(0, int(v)) for k, v in (payload.channels or {}).items()}
    try:
        row = recruit_week.record(db, user.id, week, payload.recruits, payload.note, chans)
        result = {"status": "ok", "id": row.id, "week_start": row.week_start.date().isoformat(),
                  "recruits": row.recruits, "channels": chans}
        db.commit()
        return result
    except recruit_week.WeekConflict as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, TypeError) as exc:
        db.rollback()
        raise HTTPException(409, "周录日期异常，请先核对历史数据") from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "周录发生冲突，请刷新后重试") from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(500, "周录保存失败") from exc


@router.get("/api/hotspot/recruits")
def list_recruits(limit: int = 12, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)) -> dict:
    """拉新周录列表(最近在前),供与建议侧信号对账。"""
    try:
        rows = recent_rows(db, user.id, limit)
    except (SQLAlchemyError, ValueError, TypeError) as exc:
        db.rollback()
        raise HTTPException(503, "周录读取失败，请检查数据库及历史日期") from exc
    return {"total": len(rows), "list": [{
        "id": r.id,
        "week_start": r.week_start.strftime("%Y-%m-%d"), "recruits": r.recruits,
        "channels": _channels_json(r.channels),
        "note": r.note,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]}


def _channels_json(raw: str) -> dict:
    """周录的分渠道明细(老行没有 → 空表,前端据此显示"未分渠道")。"""
    if not raw:
        return {}
    try:
        d = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return {str(k): v for k, v in d.items()} if isinstance(d, dict) else {}


@router.get("/api/hotspot/suppliers")
def hotspot_suppliers(days: int = 30, user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    """**供应商(对标号)评分**:近 N 天 产出资源数 × 盘链被全网转载次数。

    用于「**优质号加密监控 / 劣质号降权**」—— 产出多、且链被别人反复转载的号,
    说明它在持续供**被验证过的**资源。

    ⚠️ **这个函数此前写了但没有任何调用方**(2026-10-03 全项目审查发现,属"白写了"那一类)——
    现在接出来可查,而不是删掉它(它算的是真数据:`WechatArticle` × `WechatPanLink`)。
    """
    from app.services import hotspot_agent

    return {"days": days,
            "list": hotspot_agent.supplier_scores(db, user.id, days=max(1, min(int(days), 180)))}


@router.get("/api/hotspot/leads/settlement")
def leads_settlement(weeks: int = 8, user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)) -> dict:
    """**线索结算对账**:系统侧(线索数/转发量)与人工周录真值,按周并排。

    ⚠️ 两边**不同源**(转发量是别人视频的,周录是我们自己号的拉新)——
    只看趋势是否同步,**别拿它们相除当转化率**(见 `lead_settlement` 的模块说明)。
    """
    from app.services import lead_settlement

    try:
        return lead_settlement.weekly_report(db, user.id, weeks=max(1, min(int(weeks), 26)))
    except (SQLAlchemyError, ValueError, TypeError) as exc:
        db.rollback()
        raise HTTPException(503, "对账读取失败，请检查数据库及历史数据") from exc
