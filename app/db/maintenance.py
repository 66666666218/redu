"""数据保留治理:清理超过保留期的快照/运行/告警/日志(控制库体积)。

背景:每次采集都会往快照表追加(内容词 top100 每轮 ×100 条、微博 ~50 条、闲鱼 ~100 条、
关键词快照每词每轮 1 条),另外运行/告警/日志表只增不删。长期不清理会持续膨胀。

**保留期语义**:删除 `created_at/captured_at/...` 早于 `now - DATA_RETENTION_DAYS` 的记录。
保留期内数据足够支撑 判涨(取最近 200/500 条)与智能体预测(近 30 天序列)。
"""
from __future__ import annotations

import glob
import logging
import os
import sqlite3
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import Session

from config.settings import Settings, get_settings
from app.db import get_session_local
from app.db.models import (
    AdminLog,
    AlertRecord,
    BaiduHotItem,
    DouhotAlerted,
    DouhotWatchSnap,
    DouhotWindowSnap,
    DouhotWord,
    EventMembership,
    HotspotEvent,
    LoginLog,
    NotificationLog,
    RunRecord,
    HotSourceItem,
    WeiboHotItem,
    WeiboTrend,
    FeishuAlert,
    WechatArticle,
    WechatCandidate,
    WechatPanLink,
    WechatRewrite,
    WechatTrafficSample,
    PushLedger,
    PushTask,
    AgentPush,
    AgentStage,
    XianyuDaily,
    XianyuItem,
)

logger = logging.getLogger(__name__)

# (模型, 时间列, 是否字符串日期) —— 字段名需在模型里存在
_TABLES = [
    (DouhotWord, "created_at", False),
    (WeiboHotItem, "captured_at", False),
    (BaiduHotItem, "captured_at", False),
    (DouhotWatchSnap, "captured_at", False),
    (DouhotWindowSnap, "captured_at", False),  # 多窗口快照:与单窗口同类的时间序列,漏加会无限膨胀
    (HotSourceItem, "captured_at", False),   # 多平台热榜(2026-10-01):290 条/小时,漏加 30 天膨胀 20 万条
    (WeiboTrend, "decided_at", False),
    (XianyuItem, "created_at", False),
    (XianyuDaily, "snap_date", True),      # YYYY-MM-DD 字符串
    (RunRecord, "started_at", False),
    (AlertRecord, "triggered_at", False),
    (LoginLog, "created_at", False),
    (AdminLog, "created_at", False),
    (WechatTrafficSample, "sampled_at", False),
    (FeishuAlert, "alerted_at", False),      # 冷却记录本体 6~24h 有效,清理只是防无限增长
    (AgentStage, "updated_at", False),       # Agent 阶段记忆(陈旧状态自然失效)
    (AgentPush, "pushed_at", False),         # 推送样本(学习标签用;与数据集保留期一致)
    (WechatCandidate, "discovered_at", False),  # 候选号(dismissed 的也清理,防无限增长)
    # 以下 5 类此前不在清理清单,均"只增不删"→ 线性膨胀(2026-09-22 审计):
    (NotificationLog, "created_at", False),   # 每次事件告警一行
    (DouhotAlerted, "alerted_at", False),     # 每个飙升词一行,tenant 只更新不删
    (EventMembership, "last_seen", False),
    (WechatRewrite, "created_at", False),     # 每次改写插一行,单篇最多 2 万字符 Text
    # 推送台账(2026-10-16):每次推送**每条内容一行** ⇒ 只增不删必然膨胀。
    # ⚠️ 保留期**必须 ≥ 8 天**:周结看的是"过去 7 天",而默认 30 天已经够宽
    # (清理按 `data_retention_days` 统一走,这里不需要单独一档)。
    (PushLedger, "pushed_at", False),
    (PushTask, "finished_at", False),  # 仅清理已结束任务，待执行及结果未确认的记录为 NULL
]


def _verify_sqlite_snapshot(path: str) -> None:
    """校验快照可用:非空 + `quick_check` 通过。不合格则删掉残留文件再抛错。

    留着 0 字节/损坏的"备份"比没有备份更危险——出事后才发现恢复不了。
    """
    try:
        if os.path.getsize(path) == 0:
            raise ValueError("快照为 0 字节")
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            verdict = con.execute("PRAGMA quick_check").fetchone()
        finally:
            con.close()
        if not verdict or verdict[0] != "ok":
            raise ValueError(f"快照完整性校验未通过:{verdict}")
    except Exception:
        _remove_quietly(path)
        raise


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def snapshot_sqlite(source_url: str, keep: int = 7, now: datetime | None = None) -> dict:
    """对 SQLite 库做**在线一致性快照**,保留最近 `keep` 份。返回 `{"path","bytes"}`。

    两个必须守住的点(此前的实现两条都踩了,导致备份从未成功过):

    1. **必须传真正的 `sqlite3.Connection`**。`engine.raw_connection()` 返回的是
       SQLAlchemy 的 `_ConnectionFairy` **代理**,而 `Connection.backup()` 是 C 实现,
       会对 target 做类型检查,传代理直接抛
       `TypeError: backup() argument 'target' must be sqlite3.Connection, not _ConnectionFairy`。
    2. **必须走备份 API,不能直接拷文件**。直拷在库正被写入时会拷到撕裂的中间状态;
       备份 API 由 SQLite 自己保证一致性,且不需要停写。

    任何一步失败都不留残骸——半成品文件比没有备份更误导人。
    """
    db_path = source_url.split("sqlite:///")[-1]
    if not db_path or not os.path.exists(db_path):
        raise FileNotFoundError(f"SQLite 库不存在:{db_path}")

    bak_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")
    os.makedirs(bak_dir, exist_ok=True)
    snap = os.path.join(bak_dir, f"platform_{(now or datetime.now()):%Y%m%d}.db")

    try:
        src = sqlite3.connect(db_path)
        try:
            dst = sqlite3.connect(snap)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()
        _verify_sqlite_snapshot(snap)
    except Exception:
        # 连接/备份/校验任一环节失败,都可能已经在磁盘上建出了 0 字节的半成品
        _remove_quietly(snap)
        logger.exception("SQLite 快照失败,已丢弃半成品:%s", snap)
        raise

    # 轮转:文件名按日期排序,保留最近 keep 份
    for old in sorted(glob.glob(os.path.join(bak_dir, "platform_*.db")))[:-keep]:
        os.remove(old)
    return {"path": snap, "bytes": os.path.getsize(snap)}


def _delete_families(db: Session, parent: type, condition: object, children: tuple,
                     counts: dict[str, int], batch_size: int = 400) -> int:
    """限制单条 SQL 的规模。父子记录同事务删除，外键开启时也无需悬空引用。"""
    total = 0
    while True:
        ids = list(db.scalars(select(parent.id).where(condition).order_by(parent.id).limit(batch_size)))
        if not ids:
            return total
        for model, foreign_key, key in children:
            deleted = db.execute(delete(model).where(foreign_key.in_(ids))).rowcount
            if deleted:
                counts[key] = counts.get(key, 0) + deleted
        deleted = db.execute(delete(parent).where(parent.id.in_(ids))).rowcount
        if deleted != len(ids):
            raise RuntimeError(f"{parent.__tablename__} 清理期间发生并发变更")
        total += deleted


def _clean_articles(db: Session, counts: dict[str, int]) -> None:
    now = datetime.now()
    no_pan = or_(WechatArticle.pan_urls.is_(None), WechatArticle.pan_urls == "")
    expired = or_(WechatArticle.created_at < now - timedelta(days=180),
                  and_(no_pan, WechatArticle.created_at < now - timedelta(days=60)))
    children = (
        (WechatPanLink, WechatPanLink.article_id, "wechat_pan_links_orphan"),
        (WechatRewrite, WechatRewrite.article_id, "wechat_rewrites_orphan"),
        (WechatTrafficSample, WechatTrafficSample.article_id, "wechat_traffic_samples"),
    )
    count = _delete_families(db, WechatArticle, expired, children, counts)
    if count:
        counts["wechat_articles_tiered"] = count
    # 兼容未开启外键的旧库中已经存在的孤儿行。
    for model, fk, key in children:
        orphaned = db.execute(delete(model).where(fk.not_in(select(WechatArticle.id)))
                              .execution_options(synchronize_session=False)).rowcount
        if orphaned:
            counts[key] = counts.get(key, 0) + orphaned


def cleanup_old_data(settings: Settings | None = None, db: Session | None = None) -> dict:
    """删除超过 `DATA_RETENTION_DAYS` 的旧数据,返回各表删除条数。`db` 供测试注入。"""
    settings = settings or get_settings()
    days = max(getattr(settings, "data_retention_days", 30), 1)
    cutoff = datetime.now() - timedelta(days=days)
    own_session = db is None
    db = db or get_session_local()()
    result: dict[str, int] = {}
    try:
        for model, col, is_date in _TABLES:
            col_attr = getattr(model, col)
            threshold: object = cutoff.date().isoformat() if is_date else cutoff
            result[model.__tablename__] = db.execute(delete(model).where(col_attr < threshold)).rowcount
        result["hotspot_events"] = _delete_families(
            db, HotspotEvent, HotspotEvent.last_seen < cutoff,
            ((EventMembership, EventMembership.event_id, "event_memberships"),), result)
        _clean_articles(db, result)

        # ---- 2026-10 新增的资源/线索表:按**性质分档**,不是一律用 30 天(2026-10-03 审计) ----
        # 这 7 张表此前**全都不在清理清单**(与 2026-09-22 审计补的那批同型问题复发)。
        # ⚠️ **但不能一刀切**:里面既有**历史日志**(可按时间清),也有**资产**
        # (`xunlei_resources` 是我方资源清单、`cross_platform_accounts` 是收录的对标号)——
        # 对资产按时间删 = 系统"忘了自己有什么",那是自毁,不是清理。
        try:
            from app.db.models import (CrossPlatformAccount, DouyinLead, DiscoveredPanLink,
                                       HotspotSuggestion, QuarkShareStat, XunleiGroupShare)

            # ① 历史类:保留 180 天(比默认 30 天长) —— 它们是**结算/复盘**的底料,
            #    对账要跨月看,30 天会把刚攒起来的对照数据清掉。
            cutoff180 = datetime.now() - timedelta(days=180)
            for model, col in ((HotspotSuggestion, "created_at"), (DouyinLead, "found_at"),
                               (DiscoveredPanLink, "found_at"), (QuarkShareStat, "captured_at")):
                n = db.execute(delete(model).where(getattr(model, col) < cutoff180)).rowcount
                if n:
                    result[model.__tablename__] = n

            # ② 群分享:**只清"从没转存成功过"且过期很久的**(pending/失败)。
            #    转存成功的行要留 —— 它们是我方资源的来源凭证(`our_url`/`fid` 在别处被引用)。
            cutoff60 = datetime.now() - timedelta(days=60)
            no_own = or_(XunleiGroupShare.our_url.is_(None), XunleiGroupShare.our_url == "")
            n_gs = db.execute(delete(XunleiGroupShare).where(
                no_own, XunleiGroupShare.msg_time < cutoff60)).rowcount
            if n_gs:
                result["xunlei_group_shares_stale"] = n_gs

            # ③ 对标号:**资产,不按时间删**;只清明确被否掉的(`status='dismissed'`)。
            n_ca = db.execute(delete(CrossPlatformAccount).where(
                CrossPlatformAccount.status == "dismissed")).rowcount
            if n_ca:
                result["cross_platform_accounts_dismissed"] = n_ca

            # (`xunlei_resources` 明确**不动** —— 它是我方盘里资源的清单,是资产。
            #  资源从盘上删掉时,对应行由 `xunlei_cleanup` 一并删除,见那边的注释。)
        except Exception:  # noqa: BLE001 - 新表清理失败不阻塞其余
            logger.exception("资源/线索表清理失败")

        db.commit()
        total = sum(result.values())
        if total:
            logger.info("数据清理:保留 %s 天,删除 %s 条(%s)", days, total, result)
        # SQLite 快照备份(每日一次,保留最近 7 份;MySQL 部署由 backup.sh 负责)。
        # 用已解析的 settings(而非再调 get_settings):注入 settings 的测试不该去动生产库。
        # 备份结果写回 result:备份此前是**静默失败**的(except 吞掉 + 留下 0 字节假文件),
        # 调用方/日志至少能从这里看出"今天到底有没有备份成功"。
        try:
            if settings.database_url.startswith("sqlite"):
                info = snapshot_sqlite(settings.database_url)
                logger.info("SQLite 快照备份完成:%s(%.1f KB)", info["path"], info["bytes"] / 1024)
                result["sqlite_backup"] = info["path"]
        except Exception as exc:  # noqa: BLE001 - 备份失败不阻塞清理
            logger.exception("SQLite 快照备份失败")
            result["sqlite_backup_error"] = f"{type(exc).__name__}: {exc}"
            # ⚠️ **失败必须喊出来**(2026-10-03):此前这里只写日志 —— 而"备份静默失败"是最骗人的
            # 故障:**每天看着有文件、真要用时才发现全是空的/根本没有**。而且本机快照一断,
            # 随后的异地备份也整条跟着断。推管理员群(运维告警,本就该去那儿)。
            try:
                from app.db.models import User
                from app.services import alert_service

                uid = db.scalar(select(User.id).where(User.enabled.is_(True)).order_by(User.id))
                if uid:
                    alert_service.notify_incident(
                        db, int(uid), "ops", "⚠️ 本机 SQLite 快照备份失败",
                        f"{type(exc).__name__}: {str(exc)[:160]} —— 异地备份也会跟着断",
                        settings=settings, push_feishu=True)
            except Exception:  # noqa: BLE001 - 告警本身失败不该再抛
                logger.exception("备份失败告警推送失败")
        result["retention_days"] = days
        return result
    except Exception:
        db.rollback()
        logger.exception("数据清理失败，已回滚未提交的更改")
        raise
    finally:
        if own_session:
            db.close()
