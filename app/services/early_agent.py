"""早期苗头 Agent v2:全板块 感知→联想→评估→决策→行动 自主预测闭环(带生命周期记忆)。

业务目标:在热点刚起势(苗头期)就提醒用户跟进网盘推广,避开高峰/衰败期。

信号(每板块按各自序列计算,加权融合为 0~100 分):
- ① 增速:相邻两轮环比(≥50% +30 / ≥100% +40)
- ② 加速:增速比再升 ≥20 个百分点(+20)——起势最早的标志
- ③ 新上榜:近 24h 首次出现且样本 ≤2(+25)
- ④ 反复:连续出现 ≥3 轮(+15)
- ⑤ 量级:最新值 ≥200(+15)
- ⑥ 跨板块共振:同名/包含关键词出现在 ≥2 板块(各 +30)

决策(生命周期状态机,agent_stages 表持久化"思维记忆"):
- 阶段映射:苗头(≥threshold)→ 上升(≥70)→ 爆发(≥85);增速 ≤-30% → 回落
- 仅在**阶段跃迁**时推送(苗头→上升→爆发逐级升级;从上升/爆发跌入回落提醒止损)
- 每阶段带网盘推广行动建议;卡片展示跟踪时长与信号分解
与既有系统分工:focus_alert 管"出现型",实时阈值推送管"已爆发",本模块管"正在起势与演化"。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import Settings, get_settings
from app.db import repository
from app.db.models import AgentPush, AgentStage, BaiduHotItem, WeiboHotItem
from app.services.feishu import _col_set_row
from app.services.job_result import JobResult
from app.services.user_jobs import run_user_job
from app.utils import get_logger

logger = get_logger(__name__)

SECTION_LABELS = {"weibo": "微博", "xianyu": "闲鱼", "douhot": "抖音", "baidu": "百度"}
_JUNK_RE = re.compile(r"^[\d\s#.@" + chr(0x1F300) + "-" + chr(0x1FAFF) + r"\-—・·]+$")
STAGE_ORDER = {"回落": 0, "苗头": 1, "上升": 2, "爆发": 3}
STAGE_ADVICE = {
    "苗头": "准备素材与标题,持续观察确认",
    "上升": "立即改写发布,抢占流量窗口",
    "爆发": "流量高峰,全力推广 + 多渠道分发",
    "回落": "需求衰退,停止跟进,等待下一个苗头",
}


def _norm(title: str) -> str:
    # AgentStage.norm 列宽 String(128);闲鱼 XianyuDaily.title 常是关键词堆长
    # (150-400 字),不截断在 MySQL 8 STRICT_TRANS_TABLES 下抛 1406 且会连带
    # rollback 打断整轮 run_feishu_realtime/cross_platform/focus_alert 链路。
    return re.sub(r"\s+", "", title or "").lower()[:128]


def _to_dt(ts) -> datetime | None:
    """序列时间戳容错转换(微博/百度=datetime,闲鱼=snap_date 字符串)。"""
    if isinstance(ts, datetime):
        return ts
    try:
        return datetime.fromisoformat(str(ts))
    except ValueError:
        return None


def _board_series(db: Session, user_id: int) -> dict[str, dict[str, list[tuple]]]:
    return {
        "weibo": repository.weibo_heat_series(db, user_id),
        "xianyu": repository.xianyu_want_series(db, user_id),
        "douhot": repository.douhot_score_series(db, user_id),
        "baidu": repository.baidu_heat_series(db, user_id),
    }


def _md_safe_light(text: str) -> str:
    return (text or "").replace("[", "【").replace("]", "】")


def _rank_series(db: Session, user_id: int) -> dict[str, dict[str, list[int]]]:
    """微博/百度近 24h 的排名序列:{norm: [rank 旧→新]}——排名比热度对"起势"更敏感。"""
    since = datetime.now() - timedelta(hours=24)
    out: dict[str, dict[str, list[int]]] = {"weibo": {}, "baidu": {}}
    for r in db.scalars(select(WeiboHotItem).where(
            WeiboHotItem.user_id == user_id, WeiboHotItem.captured_at >= since)).all():
        n = _norm(r.title)
        if n:
            out["weibo"].setdefault(n, []).append(r.rank)
    for r in db.scalars(select(BaiduHotItem).where(
            BaiduHotItem.user_id == user_id, BaiduHotItem.captured_at >= since)).all():
        n = _norm(r.title)
        if n:
            out["baidu"].setdefault(n, []).append(r.rank)
    return {sec: {n: ranks for n, ranks in per.items() if len(ranks) >= 2}
            for sec, per in out.items()}


# 增速两档的比例:原硬编码是 30(≥50%)/ 40(≥100%)。权重表里只有 `velocity` 一个键
# (它对应"满分档"),温和档按这个比例折算 —— 保持两档的相对关系**不随学习漂移**
# (否则学习只调了满分档,温和档还是常数,两档会越走越近甚至反超)。
_VELOCITY_MILD_RATIO = 0.75


def detect_signals(db: Session, user_id: int, settings: Settings) -> list[dict]:
    """全板块信号评分(纯函数式,可单测)。返回 [{board, kw, norm, score, parts, latest}] 按分排序。

    ⚠️ **分值是"可学习权重",不是写死的常数**(2026-10-03 修)。
    每一项都从 `agent_learning.load_weights()` 取(读 `system_config` 中的 `agent_weights:{user_id}`,
    没有记录/键缺失时回落 `DEFAULT_WEIGHTS`)。此前这里硬编码 40/30/20/25/15/15/30 ——
    而 `agent_learning` 每天回测、把调好的权重**存进库却没有任何消费者**,
    于是"自学习"名不副实(**学而不改**):权重算了、落库了,打分永远用常数。
    现在权重真正参与打分 —— 命中率高的信号分值上调、低的下调(幅度 ±30%,见 agent_learning)。
    """
    from app.services.agent_learning import load_weights

    w = load_weights(db, user_id)
    signals: list[dict] = []
    for sec, series in _board_series(db, user_id).items():
        for kw, pts in series.items():
            n = _norm(kw)
            if not n or len(n) < 4 or _JUNK_RE.match(n):
                continue
            values = [float(v) for _, v in pts]
            if not values:
                continue
            latest = values[-1]
            prev = values[-2] if len(values) >= 2 else None
            # 掉榜回榜防护:末拍间隔远超序列自身的中位间隔时,[-2] 不能当"上期"
            # (与 tenant.recent_growth 同型问题——隔三天的两拍环比会造出假苗头推飞书)
            if prev is not None and len(pts) >= 3:
                _ts = [_to_dt(p[0]) for p in pts]
                if all(_ts):
                    _gaps = sorted(
                        (_ts[i] - _ts[i - 1]).total_seconds()
                        for i in range(1, len(_ts)) if _ts[i] > _ts[i - 1])
                    if _gaps:
                        _med = _gaps[len(_gaps) // 2]
                        if (_ts[-1] - _ts[-2]).total_seconds() > _med * 2.5:
                            prev = None  # 间隔异常:不算增速/加速,只看量级/新上榜/共振
            parts: list[str] = []
            score = 0
            v_now = None
            if prev is not None and prev > 0:
                v_now = (latest - prev) / prev * 100
                if v_now >= 100:
                    parts.append(f"{prev:.0f}→{latest:.0f}(+{v_now:.0f}%)")
                    score += w["velocity"]
                elif v_now >= 50:
                    parts.append(f"{prev:.0f}→{latest:.0f}(+{v_now:.0f}%)")
                    score += round(w["velocity"] * _VELOCITY_MILD_RATIO)
                elif v_now <= -30:
                    parts.append(f"回落{v_now:.0f}%({prev:.0f}→{latest:.0f})")
            # ② 加速:增速比再升 ≥20 个百分点(起势最早的标志)
            if len(values) >= 3 and values[-3] > 0:
                v_prev = (prev - values[-3]) / values[-3] * 100 if prev is not None else 0
                if v_now is not None and v_now - v_prev >= 20 and v_now >= 20:
                    parts.append("加速上涨")
                    score += w["accel"]
            # ③ 新上榜:近 24h 首次出现且样本 ≤2(兼容 datetime/字符串时间戳)
            first_ts = _to_dt(pts[0][0])
            if len(values) <= 2 and first_ts and datetime.now() - first_ts <= timedelta(hours=24):
                parts.append("新上榜")
                score += w["new_entry"]
            # ④ 反复:连续出现 ≥3 轮
            if len(values) >= 3:
                parts.append(f"连续{len(values)}轮")
                score += w["repeat"]
            # ⑤ 量级
            if latest >= 200:
                parts.append(f"量级{latest:.0f}")
                score += w["volume"]
            if not parts:
                continue
            signals.append({"board": sec, "kw": kw, "norm": n, "score": min(score, 100),
                            "parts": parts, "latest": latest})

    # ⑤b 排名速度(微博/百度):排名比热度对"起势"更敏感,跳升 ≥3 名 +15
    rank_series = _rank_series(db, user_id)
    for s in signals:
        ranks = rank_series.get(s["board"], {}).get(s["norm"])
        if not ranks:
            continue
        jump = ranks[-2] - ranks[-1]  # 名次前移为正
        if jump >= 3:
            s["parts"].append(f"排名↑{jump}")
            s["score"] = min(100, s["score"] + w["rank_jump"])

    # ⑥ 跨板块联想:同名/包含出现在 ≥2 板块 → 共振加成 +30
    for i, s1 in enumerate(signals):
        for s2 in signals[i + 1:]:
            if s1["board"] == s2["board"]:
                continue
            short, long_ = (s1["norm"], s2["norm"]) if len(s1["norm"]) <= len(s2["norm"]) else (s2["norm"], s1["norm"])
            if len(short) >= settings.focus_min_len and short in long_:
                for s in (s1, s2):
                    if "共振" not in s["parts"]:
                        s["parts"].append("共振")
                        s["score"] = min(100, s["score"] + w["resonance"])
                        s["boards"] = sorted({s1["board"], s2["board"]})

    # ⑦ **跨平台同资源共振**(2026-10-07 新增,用户口径「多平台共振」)。
    # ⚠️ **与 ⑥ 不是一回事,别合并**:
    #   ⑥ = 同一个**词**在多个**板块**冒头(板块 = 微博/百度那些热榜);
    #   ⑦ = 同一份**资源**在多个**平台**被人推(平台 = 公众号/微博/贴吧/知乎/抖音)。
    # ⑦ 更接近"**有人已经在靠它拉新,而且不止一处**"这个事实 —— 所以它**单独成一个信号**
    # (`cross_resonance`),能被 `agent_learning` 独立回测、独立调权,而不是混进 ⑥ 里。
    # 身份用的是 `resource_library.cross_platform_resonance` 的**核心资源名**
    # (盘链跨不了平台:每个推广号自己建链,实测两表零交集)。
    try:
        from app.services.resource_library import cross_platform_resonance

        hot_res = cross_platform_resonance(db, user_id, days=90, min_platforms=2,
                                           min_accounts=2, limit=40)
    except Exception:  # noqa: BLE001 - 共振榜取不到不能拖垮信号检测
        logger.exception("跨平台共振榜取数失败(本轮跳过该信号)")
        hot_res = []
    for s in signals:
        if "跨平台共振" in s["parts"] or len(s["norm"]) < settings.focus_min_len:
            continue
        for r in hot_res:
            nm = str(r.get("name") or "")
            if len(nm) < settings.focus_min_len:
                continue
            short, long_ = (s["norm"], nm) if len(s["norm"]) <= len(nm) else (nm, s["norm"])
            if short in long_:          # 与 ⑥ 同一条包含判据(短的在长的里面)
                s["parts"].append(f"跨平台共振({r['platform_count']}平台/{r['account_count']}号)")
                s["score"] = min(100, s["score"] + w["cross_resonance"])
                break
    return sorted(signals, key=lambda x: -x["score"])


def _stage_of(score: int, parts: list[str], settings: Settings) -> str:
    if any(p.startswith("回落") for p in parts):
        return "回落"
    if score >= 85:
        return "爆发"
    if score >= 70:
        return "上升"
    if score >= settings.agent_score_threshold:
        return "苗头"
    return "观察"


def _stage_changes(db: Session, user_id: int, settings: Settings) -> list[dict]:
    signals = detect_signals(db, user_id, settings)
    tracked = {(s.board, s.norm): s for s in db.scalars(select(AgentStage).where(
        AgentStage.user_id == user_id)).all()}
    now = datetime.now()
    # 陈旧记忆清理:记忆行超 72h 未更新(期间未被无跃迁分支刷新=词掉榜/被静默)
    # 即退场,日后二次起势走 escalated(首次进入)重新提醒——否则 old_stage 停留在
    # "爆发",老词再涨到苗头时 upgraded(1>3)=False 恰好被静默,而老词二次起势
    # 恰恰最值得关注。在榜词每轮都刷新 updated_at,永不误删。
    stale_cutoff = now - timedelta(hours=72)
    for key in [k for k, st in tracked.items()
                if st.updated_at and st.updated_at < stale_cutoff]:
        db.delete(tracked.pop(key))
    to_push: list[dict] = []
    stage_rows: list[AgentStage] = []

    for s in signals[: settings.focus_max_items * 2]:
        key = (s["board"], s["norm"])
        st = tracked.get(key)
        new_stage = _stage_of(s["score"], s["parts"], settings)
        old_stage = st.stage if st else None

        # 决策:首次进入苗头以上、阶段跃迁(升级)、或跌入回落 → 行动
        escalated = st is None and STAGE_ORDER.get(new_stage, 0) >= 1
        upgraded = st is not None and STAGE_ORDER.get(new_stage, 0) > STAGE_ORDER.get(old_stage, 0)
        crashed = st is not None and new_stage == "回落" and old_stage in ("苗头", "上升", "爆发")
        if not (escalated or upgraded or crashed):
            # 无阶段变化:仅刷新记忆
            if st:
                st.score, st.parts, st.updated_at = s["score"], " ".join(s["parts"])[:255], now
            continue

        if st is None:
            st = AgentStage(user_id=user_id, board=s["board"], norm=s["norm"], kw=s["kw"][:255],
                            stage=new_stage, score=s["score"],
                            parts=" ".join(s["parts"])[:255], first_seen=now, updated_at=now)
            tracked[key] = st
            db.add(st)
        else:
            st.stage, st.score, st.parts, st.kw, st.updated_at = (
                new_stage, s["score"], " ".join(s["parts"])[:255], s["kw"][:255], now)
        s.update({"stage": new_stage, "old_stage": old_stage, "advice": STAGE_ADVICE[new_stage],
                  "tracked_h": int((now - st.first_seen).total_seconds() // 3600), "_st": st})
        to_push.append(s)
        stage_rows.append(st)

    try:
        db.commit()
    except IntegrityError:
        # 并发的另一条调度路径(collect_tick 内联/每 30min 独立作业)已建过同键阶段行:
        # 回滚后按已有记忆刷新,不丢本次评分
        db.rollback()
        for st in stage_rows:
            merged = db.scalar(select(AgentStage).where(
                AgentStage.user_id == user_id, AgentStage.board == st.board,
                AgentStage.norm == st.norm))
            if merged is not None:
                merged.stage, merged.score, merged.updated_at = st.stage, st.score, now
        db.commit()
    return to_push


def _send_cards(to_push: list[dict], settings: Settings) -> tuple[int, int]:
    from app.services.feishu_client import FeishuClient, webhook_for

    attempted = 0
    client_cache: dict[str, FeishuClient] = {}

    def _client(webhook: str) -> FeishuClient:
        if webhook not in client_cache:
            client_cache[webhook] = FeishuClient(webhook, settings.feishu_secret)
        return client_cache[webhook]

    def _card(items: list[dict], title: str) -> dict:
        elements = [_col_set_row([("**板块**", 2), ("**关键词**", 4), ("**阶段·信号**", 4), ("**分**", 2)], grey=True)]
        for s in items:
            label = SECTION_LABELS.get(s["board"], s["board"])
            if len(s.get("boards", [])) >= 2:
                label = "+".join(SECTION_LABELS.get(b, b) for b in s["boards"])
            badge = {"苗头": "🌱", "上升": "📈", "爆发": "🚀", "回落": "📉"}.get(s["stage"], "")
            advice = f"<br/>建议:{s['advice']}"
            track = f" · 已跟踪 {s['tracked_h']}h" if s.get("tracked_h") else ""
            elements.append(_col_set_row([
                (label + track, 2),
                (f"🔴 **{_md_safe_light(s['kw'])[:18]}**", 4),
                (f"{badge}{s['stage']} · " + " · ".join(s["parts"]) + advice, 4),
                (f"**{s['score']}**", 2)]))
        return {"config": {"wide_screen_mode": True},
                "header": {"template": "red", "title": {"tag": "plain_text", "content": title}},
                "elements": elements}

    groups: dict[str, list[dict]] = {}
    for item in to_push:
        section = "" if len(item.get("boards", [])) >= 2 else item["board"]
        groups.setdefault(section, []).append(item)
    pushed = 0
    for section, items in groups.items():
        webhook = webhook_for(settings, section) if section else settings.feishu_webhook
        if not webhook:
            continue
        attempted += len(items)
        label = SECTION_LABELS.get(section, section) if section else "跨板块"
        try:
            sent = _client(webhook).send_card(_card(items, f"🧠 苗头 Agent · {label}({len(items)})"))
        except Exception:
            logger.exception("苗头卡片推送失败 板块=%s", label)
            continue
        if sent:
            pushed += len(items)
            for item in items:
                item["_sent"] = True

    return pushed, attempted


def _restore_unsent(db: Session, to_push: list[dict]) -> None:
    # 推送补偿:阶段跃迁已在上面提交,若某条没送达飞书(send_card 失败/该板块无 webhook),
    # 下一轮 upgraded(新阶段>回退前旧阶段)=False 会永久沉默。回退未送达项的阶段记忆,
    # 让下一轮重新判为"待提醒":新建行直接删除(下轮重新 escalated),老行还原 old_stage。
    reverted = False
    for s in to_push:
        if s.get("_sent"):
            continue
        st = s.get("_st")
        if st is None:
            continue
        if s["old_stage"] is None:
            db.delete(st)
        else:
            st.stage = s["old_stage"]
        reverted = True
    if reverted:
        db.commit()



def _save_pushes(db: Session, user_id: int, to_push: list[dict]) -> bool:
    # ★ 推送样本落库(2026-11-28):学习要的是「**推送那一刻**这个词带了哪些信号」。
    #   只写 `AgentStage.parts` 不够 —— 它是原地升级的,下一轮就被覆盖;实测这正是
    #   `agent_learning` 每个信号只能攒到 1~4 条、权重自 10-14 冻结的根因。
    #   ⚠️ 只记**送达成功**的;失败/无 webhook 的已在上面回退阶段,不能算样本。
    try:
        sent_at = datetime.now()
        for s in to_push:
            if not s.get("_sent"):
                continue
            db.add(AgentPush(user_id=user_id, board=s["board"], norm=s["norm"],
                             kw=str(s["kw"] or "")[:255], stage=s["stage"],
                             signals=" ".join(s["parts"])[:255],
                             score=int(s["score"]), pushed_at=sent_at))
        db.commit()
    except Exception:  # noqa: BLE001 - 样本落库失败不能影响**已经送达**的推送
        db.rollback()
        logger.warning("Agent 推送样本落库失败(本轮学习样本缺失)", exc_info=True)
        return False
    return True


def _agent_tick_result(db: Session, user_id: int, settings: Settings) -> JobResult:
    if not settings.agent_enabled:
        return JobResult(None)
    changes = _stage_changes(db, user_id, settings)
    if not changes:
        return JobResult(None)
    pushed, attempted = _send_cards(changes, settings)
    _restore_unsent(db, changes)
    if pushed and not _save_pushes(db, user_id, changes):
        return JobResult(False, "推送样本保存失败", pushed)
    if attempted > pushed:
        return JobResult(False, "苗头卡片未全部送达", pushed)
    return JobResult(True if pushed else None, count=pushed)


def agent_tick(db: Session, user_id: int, settings: Settings | None = None) -> int:
    """保留手工调用与采集内联调用的推送条数。"""
    return _agent_tick_result(db, user_id, settings or get_settings()).count


def early_agent_job(settings: Settings | None = None) -> JobResult:
    settings = settings or get_settings()
    if not settings.agent_enabled:
        return JobResult(None)
    return run_user_job("苗头 Agent", lambda db, uid: _agent_tick_result(db, uid, settings))


def agent_tick_all_users(settings: Settings | None = None) -> int:
    return early_agent_job(settings).count
