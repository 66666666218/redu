"""公众号板块路由:文章录入/列表 + 内容选题分析 + 对标号监听/同步。"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.db import get_db
from app.db.models import User, WechatArticle, WechatBenchmark
from app.services.weread_client import WereadAuthError, WereadError
from app.services.wechat_analyzer import analyze_articles
from app.services import wechat_monitor
from app.utils import get_logger
from app.utils.sql_order import desc_nulls_last

logger = get_logger(__name__)

router = APIRouter()


def _row_to_dict(r: WechatArticle) -> dict:
    return {"id": r.id, "author": r.author, "title": r.title, "content": r.content,
            "url": r.url, "publish_at": r.publish_at.isoformat() if r.publish_at else None,
            "source": r.source, "pan_types": r.pan_types,
            "pan_urls": r.pan_urls, "my_pan_urls": r.my_pan_urls,
            "benchmark_id": r.benchmark_id,
            "read_num": r.read_num, "zan_num": r.zan_num, "looking_num": r.looking_num,
            "share_num": r.share_num, "collect_num": r.collect_num,
            "comment_count": r.comment_count, "quality": r.quality,
            "traffic_at": r.traffic_at.isoformat(sep=" ", timespec="seconds") if r.traffic_at else None,
            "created_at": r.created_at.isoformat(sep=" ", timespec="seconds") if r.created_at else None}


@router.post("/api/wechat/articles")
def wechat_article_add(payload: dict, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """录入一篇公众号文章(供内容选题分析)。body: {author, title, content?, url?, publish_at?}。"""
    title = str(payload.get("title", "")).strip()
    if not title:
        raise HTTPException(400, "文章标题不能为空")
    pub = payload.get("publish_at")
    pub_dt = None
    if pub and not isinstance(pub, datetime):
        try:
            pub = datetime.fromisoformat(str(pub).replace("Z", "+00:00"))
        except ValueError:
            pub = None
    if isinstance(pub, datetime):
        # 统一到全库的"服务器本地 naive":aware 输入(含 ...Z)先转本地再去 tzinfo,
        # 否则 naive 列按 UTC 墙钟存,发布时段/近 N 天统计偏移一整时区。
        pub_dt = pub.astimezone().replace(tzinfo=None) if pub.tzinfo else pub
    # content 列是 SQLAlchemy Text()/MySQL TEXT(65535 字节);utf8mb4 中文最坏 3 字节/字符,
    # 旧 [:100000] 会打爆列宽 → DataError 1406。按 20000 字符封顶(≤ 60000 字节,留安全边界)。
    db.add(WechatArticle(user_id=user.id, author=str(payload.get("author", "")).strip()[:128],
                         title=title[:500], content=str(payload.get("content", ""))[:20000],
                         url=str(payload.get("url", "")).strip()[:500], publish_at=pub_dt,
                         source="manual"))
    db.commit()
    return {"ok": True, "title": title}


@router.get("/api/wechat/articles")
def wechat_article_list(limit: int = 100, offset: int = 0, has_pan: int | None = None,
                        benchmark_id: int | None = None, sort: str = "time",
                        keyword: str = "", user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    """文章列表(新→旧);has_pan=1 只看带网盘链接的,benchmark_id 过滤某对标号。"""
    q = select(WechatArticle).where(WechatArticle.user_id == user.id)
    if benchmark_id:
        q = q.where(WechatArticle.benchmark_id == benchmark_id)
    if has_pan:
        q = q.where(WechatArticle.pan_types != "")
    if keyword.strip():
        q = q.where(WechatArticle.title.contains(keyword.strip()))
    # 排序:time=发现时间新→旧(默认);reads=阅读量高→低(未采样的排后)
    from sqlalchemy import case, desc as sdesc
    if sort == "reads":
        # 加 id 次级键:阅读量相同/未采样(归 -1)的行众多,单键排序下 offset 翻页
        # 同序行两页间顺序不保证 → 重复或漏显。
        q = q.order_by(
            sdesc(case((WechatArticle.traffic_at.is_(None), -1), else_=WechatArticle.read_num)),
            WechatArticle.id.desc())
    else:
        q = q.order_by(WechatArticle.created_at.desc())
    # 与 app/api/alerts.py 同款钳制:旧 min(int(limit), 500) 遇 limit<0 会把负数
    # 透传给 SQL LIMIT,MySQL 8 报 "Incorrect arguments to LIMIT" → 500;
    # MySQL 5.7/SQLite 把负 LIMIT 当"不限" → 整表连 Text 字段一并载入打爆内存。
    rows = db.scalars(q.limit(min(max(int(limit or 100), 1), 500)).offset(max(int(offset), 0))).all()
    return {"count": len(rows), "items": [_row_to_dict(r) for r in rows]}


def _traffic_insights(rows: list) -> dict:
    """数据洞察:盘链偏好 / 类目×阅读 / 发布时段×阅读(纯聚合,零成本)。"""
    from collections import Counter, defaultdict
    pan_counter: Counter = Counter()
    cat_read: dict[str, list[int]] = defaultdict(list)
    hour_read: dict[int, list[int]] = defaultdict(list)
    for r in rows:
        for pt in (r.pan_types or "").split(","):
            if pt.strip():
                pan_counter[pt.strip()] += 1
        # 类目粗分(标题关键词)
        title = r.title or ""
        for cat, kws in (("教育学习", ("课程", "教辅", "PPT", "教案", "词汇", "试卷", "老师", "开学")),
                          ("软件工具", ("软件", "激活", "会员", "Office", "PS", "PR", "剪映")),
                          ("影视动漫", ("影视", "动漫", "纪录片", "电影", "剧集"))):
            if any(k in title for k in kws):
                cat_read[cat].append(r.read_num or 0)
                break
        else:
            cat_read["其他"].append(r.read_num or 0)
        h = r.publish_at.hour if r.publish_at else (r.created_at.hour if r.created_at else None)
        if h is not None:
            hour_read[h].append(r.read_num or 0)
    top_pan = [{"type": k, "count": v} for k, v in pan_counter.most_common(4)]
    cats = [{"category": k, "count": len(v), "avg_read": sum(v) // max(len(v), 1)}
            for k, v in cat_read.items() if v]
    cats.sort(key=lambda x: -x["avg_read"])
    best_hours = sorted(((h, sum(v) // max(len(v), 1)) for h, v in hour_read.items()),
                        key=lambda x: -x[1])[:3]
    return {"pan_preference": top_pan,
            "categories_by_read": cats,
            "best_publish_hours": [{"hour": h, "avg_read": a} for h, a in best_hours]}


@router.get("/api/wechat/analyze")
def wechat_analyze(limit: int = 200, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """对已录入的公众号文章跑内容选题分析,返回报告(含盘链偏好/类目阅读/最佳时段洞察)。"""
    rows = db.scalars(
        select(WechatArticle).where(WechatArticle.user_id == user.id)
        #: ⚠️ MySQL 8.0 没有 `NULLS LAST`(2026-12-09 云端 1064),
        #: 统一走 `desc_nulls_last`(见 app/utils/sql_order.py)。
        .order_by(*desc_nulls_last(WechatArticle.publish_at)).limit(min(max(int(limit or 200), 1), 500))
    ).all()
    articles = [{"title": r.title, "content": r.content, "author": r.author, "publish_at": r.publish_at} for r in rows]
    return {"articles": len(articles), "insights": _traffic_insights(rows),
            **analyze_articles(articles)}


# ---------------------------------------------------------------- 对标号:监听/同步
# ⚠️ **`PUT /api/wechat/keywords` 已删除**(2026-10-05):它**无条件 `raise 400`** ——
# 是一个"结构上永远做不到"的接口。它会出现在 `/openapi.json` 与 `doc/API.md` 里,
# **看着像能改关键词,实际每次都失败** —— 与"看起来成功实则失败"同族,只是方向反过来
# (它看起来能成功,实际必定失败)。而它**全仓无人调用**(前端/脚本/测试都没有)。
# 关键词只在服务器 `.env` 的 `KEYWORD_SEARCH_TERMS` 里配(改完要重启),GET 仍保留。
@router.get("/api/wechat/keywords")
def wechat_keywords_get(user: User = Depends(get_current_user)):
    """获取关键词文章监控搜索词(**只读**:改它要动服务器 `.env`,重启生效)。"""
    from config.settings import get_settings
    terms = get_settings().keyword_search_terms or ""
    return {"terms": [x.strip() for x in terms.split(",") if x.strip()]}


@router.get("/api/wechat/status")
def wechat_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """运行状态条:在监号数/近24h新文/盘链文/候选数(前端顶部一览)。"""
    from datetime import datetime, timedelta
    from sqlalchemy import func
    from app.db.models import WechatCandidate

    since = datetime.now() - timedelta(hours=24)
    bm = db.scalar(select(func.count()).select_from(WechatBenchmark).where(
        WechatBenchmark.user_id == user.id, WechatBenchmark.active.is_(True))) or 0
    new_art = db.scalar(select(func.count()).select_from(WechatArticle).where(
        WechatArticle.user_id == user.id, WechatArticle.created_at >= since)) or 0
    pan = db.scalar(select(func.count()).select_from(WechatArticle).where(
        WechatArticle.user_id == user.id, WechatArticle.pan_types != "")) or 0
    cand = db.scalar(select(func.count()).select_from(WechatCandidate).where(
        WechatCandidate.user_id == user.id, WechatCandidate.status == "new")) or 0
    burst = db.scalar(select(func.count()).select_from(WechatArticle).where(
        WechatArticle.user_id == user.id, WechatArticle.trend_flag == "爆点苗头")) or 0
    return {"benchmarks": bm, "new_24h": new_art, "pan_articles": pan,
            "candidates": cand, "burst": burst}


@router.get("/api/wechat/benchmarks")
def wechat_benchmark_list(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """对标账号列表(含活跃度/是否有文章)。"""
    items = wechat_monitor.list_benchmarks(db, user.id)
    return {"count": len(items), "items": items}


@router.post("/api/wechat/benchmarks")
def wechat_benchmark_add(payload: dict, background: BackgroundTasks,
                         user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """贴该号任意一篇**文章链接**即加号(body: {url, nickname?, note?});链接同时是监听锚点。"""
    try:
        row = wechat_monitor.add_benchmark(db, user.id, str(payload.get("url", "")),
                                           nickname=str(payload.get("nickname", "")),
                                           note=str(payload.get("note", "")))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if row.get("biz"):
        # WeRSS 里刚建的订阅要等它自己的定时才有文章;响应后催一次,新号当轮就能全推。
        # 放后台是因为那是同步抓取(十几秒),不能挂在用户的「添加」请求上。
        background.add_task(wechat_monitor.nudge_werss, row["biz"])
    return {"ok": True, **row}


@router.patch("/api/wechat/benchmarks/{benchmark_id}")
def wechat_benchmark_update(benchmark_id: int, payload: dict,
                            user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """更新对标号(当前支持 active 开关)。"""
    try:
        wechat_monitor.set_benchmark_active(db, user.id, benchmark_id, bool(payload.get("active", True)))
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    return {"ok": True}


@router.delete("/api/wechat/benchmarks/{benchmark_id}")
def wechat_benchmark_remove(benchmark_id: int, user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    """删除对标号(已同步的文章保留)。"""
    try:
        wechat_monitor.remove_benchmark(db, user.id, benchmark_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    return {"ok": True}


@router.post("/api/wechat/benchmarks/{benchmark_id}/sync")
def wechat_benchmark_sync(benchmark_id: int, max_pages: int | None = None,
                          user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """一键同步该号历史文章(history_by_ghid 翻页,¥0.14/页,默认 WECHAT_SYNC_MAX_PAGES 封顶)。"""
    try:
        return wechat_monitor.sync_wechat_account(db, user.id, benchmark_id, max_pages=max_pages)
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except WereadAuthError as exc:
        # 同步兜底走微信读书免费源(只能拿最新一篇),Cookie 一失效就从这里冒出来;
        # 不接住就是裸 500,前端只报"服务器开小差了",用户完全不知道该去换 Cookie。
        raise HTTPException(502, f"微信读书登录态已失效,同步取不到文章。请到「Cookie 管理」更新 weread Cookie"
                                f"(粘贴前确认含 wr_rt=),或在「公众号监听」页点续期后重试。({exc})")
    except WereadError as exc:
        raise HTTPException(502, f"微信读书请求失败,同步中断:{exc}")


@router.post("/api/wechat/benchmarks/import_shelf")
def wechat_benchmark_import_shelf(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """从微信读书书架一键导入对标号(免费):需在微信读书内先关注目标号 + 配置「weread」Cookie。"""
    from app.services.weread_client import WereadAuthError, WereadError

    try:
        return wechat_monitor.import_benchmarks_from_shelf(db, user.id)
    except WereadAuthError as exc:
        raise HTTPException(502, f"微信读书登录态已失效,请在「Cookie 管理」更新 weread Cookie 后重试({exc})")
    except WereadError as exc:
        raise HTTPException(502, f"微信读书请求失败:{exc}")


@router.get("/api/wechat/weread/shelf")
def wechat_weread_shelf(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """列出微信读书书架上的公众号(导入预览)。"""
    try:
        items = wechat_monitor.weread_shelf(db, user.id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001 - 会话失效/风控等
        raise HTTPException(502, f"微信读书书架获取失败:{exc}")
    return {"count": len(items), "items": items}


@router.post("/api/wechat/weread/refresh")
def wechat_weread_refresh(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """手动续期微信读书 Cookie(长效 wr_rt → 新短效 wr_skey,回写 Cookie 管理)。

    wr_skey 短效且轮换,续期成功后旧值失效——服务内部已自动回写,无需手动更新。
    每日另有调度作业自动续期(WEREAD_REFRESH_CRON,默认 07:50);本接口用于即时修复。
    """
    out = wechat_monitor.refresh_weread_cookie(db, user.id)
    if out["status"] == "failed":
        raise HTTPException(502, "微信读书续期失败(wr_rt 可能已失效),请重新扫码/复制完整 Cookie")
    out.pop("cookie", None)  # 完整 Cookie 不下发浏览器(服务端已回写存储)
    return out


@router.get("/api/wechat/candidates")
def wechat_candidate_list(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """候选对标号列表(新→旧);`imported`=该名已收录为正式对标号。"""
    items = wechat_monitor.list_candidates(db, user.id)
    return {"count": len(items), "items": items}


@router.post("/api/wechat/candidates/discover")
def wechat_candidate_discover(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """手动跑一轮候选对标号发现(标题画像词+配置词 → 搜狗搜文章 → 去重入库 + 推飞书)。"""
    return wechat_monitor.discover_candidates(db, user.id)


@router.get("/api/wechat/resources")
def wechat_resources(q: str = "", days: int = 90, limit: int = 30,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """资源库(v2.6.0 前端入口):q 空=高共振榜(需求被反复验证);有 q=关键词检索。"""
    from app.services.resource_library import library_summary, resonance_resources, search_resources

    days = max(1, min(int(days or 90), 365))
    limit = max(1, min(int(limit or 30), 100))
    summary = library_summary(db, user.id, days=days)
    if q.strip():
        items = search_resources(db, user.id, q.strip(), days=days, limit=limit)
    else:
        items = resonance_resources(db, user.id, days=days, min_accounts=2, limit=limit)
    return {"summary": summary, "query": q.strip(), "items": items}


@router.get("/api/wechat/resources/viral")
def wechat_viral_resources(hours: int = 24, user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    """爆款资源榜:近 N 小时被 ≥3 号新同发的盘链(爆款苗头,越早跟扩散越强)。"""
    from app.services.resource_library import detect_viral_resources

    hours = max(1, min(int(hours or 24), 24 * 30))
    return {"hours": hours, "items": detect_viral_resources(db, user.id, hours=hours)}


@router.get("/api/wechat/candidates/importable")
def wechat_candidate_importable(limit: int = 0, user: User = Depends(get_current_user),
                               db: Session = Depends(get_db)):
    """预览"符合自动收录标准"的候选(资源号 / 资源已被多号验证),供前端批量勾选。"""
    from app.services.wechat._candidates import select_importable

    picks = select_importable(db, user.id, limit=max(0, min(int(limit or 0), 200)))
    return {"count": len(picks), "items": [
        {"id": p["cand"].id, "name": p["cand"].name, "title": p["cand"].title,
         "term": p["cand"].term, "reason": p["reason"], "accounts": p["accounts"]}
        for p in picks]}


@router.post("/api/wechat/candidates/auto-import")
def wechat_candidate_auto_import(payload: dict | None = None,
                                 user: User = Depends(get_current_user),
                                 db: Session = Depends(get_db)):
    """按标准跑一轮自动收录(补进 WeRSS 订阅池);`limit` 省略或 ≤0 时用配置的闸门值。"""
    from app.services.wechat._candidates import auto_import_candidates

    limit = int((payload or {}).get("limit") or 0)
    return auto_import_candidates(db, user.id, limit=max(0, min(limit, 50)))


@router.post("/api/wechat/candidates/import-batch")
def wechat_candidate_import_batch(payload: dict, user: User = Depends(get_current_user),
                                  db: Session = Depends(get_db)):
    """批量收录勾选的候选(前端多选):逐个执行,单个失败不中断整批。"""
    from app.services.wechat._candidates import import_candidate

    ids = [int(i) for i in (payload.get("ids") or []) if str(i).lstrip("-").isdigit()][:100]
    items: list[dict] = []
    for cid in ids:
        try:
            r = import_candidate(db, user.id, cid)
        except Exception as exc:  # noqa: BLE001 - 单条失败不该让整批回滚
            db.rollback()
            logger.exception("候选批量收录失败 id=%s", cid)
            items.append({"id": cid, "status": "error", "hint": str(exc)[:120]})
            continue
        items.append({"id": cid, "status": r.get("status"), "nickname": r.get("nickname"),
                      "listenable": bool(r.get("listenable")), "hint": r.get("hint", "")})
    return {"count": len(items), "ok": sum(1 for x in items if x.get("status") == "ok"),
            "listenable": sum(1 for x in items if x.get("listenable")), "items": items}


@router.post("/api/wechat/candidates/dismiss-batch")
def wechat_candidate_dismiss_batch(payload: dict, user: User = Depends(get_current_user),
                                   db: Session = Depends(get_db)):
    """批量忽略勾选的候选(不再出现在待审列表,日后重新搜到仍可再发现)。"""
    ids = [int(i) for i in (payload.get("ids") or []) if str(i).lstrip("-").isdigit()][:500]
    done = 0
    for cid in ids:
        try:
            wechat_monitor.set_candidate_status(db, user.id, cid, "dismissed")
            done += 1
        except (KeyError, ValueError):
            continue
    return {"count": len(ids), "dismissed": done}


@router.post("/api/wechat/candidates/{candidate_id}/import")
def wechat_candidate_import(candidate_id: int, user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    """一键收录候选为对标号(v2.6.0):自动发现→人工审核→直接收录。"""
    from app.services.wechat._candidates import import_candidate

    out = import_candidate(db, user.id, candidate_id)
    if out.get("status") == "not_found":
        raise HTTPException(404, "候选不存在")
    if out.get("status") in ("no_url", "failed"):
        raise HTTPException(400, out.get("hint") or "收录失败")
    return out


@router.patch("/api/wechat/candidates/{candidate_id}")
def wechat_candidate_update(candidate_id: int, payload: dict,
                            user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """更新候选状态(body: {status: "dismissed"} 忽略;或回 "new")。"""
    try:
        wechat_monitor.set_candidate_status(db, user.id, candidate_id,
                                            str(payload.get("status", "dismissed")))
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


# ⚠️ **文章流量采样曲线接口已删除**(2026-10-03):原 `GET /api/wechat/articles/{id}/traffic`
# 读的是 `WechatTrafficSample`,而**全项目没有任何一处写入这张表**(只有本接口在读、
# `_source.py` 在删)—— 它**永远返回 `count: 0`**,前端也没人调(2026-10-03 全项目审查实测)。
# 根因:dajiala 付费阅读采样 2026-09-29 废弃(`scheduler.py` 的 `traffic_tick` 随之停用),
# 采样端没了,样本表就成了空壳。**效果评估改走方案B(人工拉新周录)**,见 `lead_settlement.py`。
# 表与模型**保留**(删表要走迁移、且有历史兼容行,收益为零);阅读/点赞的**现役来源**是
# 微信读书站内数,随监听免费入库到 `WechatArticle.read_num/zan_num`,不再有"采样"这一层。
# 同批被摘的还有前端那个调不存在路由的「刷新阅读量(¥0.06/篇)」按钮。
# 守卫:`scripts/check_frontend_routes.py`(api.js ↔ 后端路由)、`tests/test_api_doc_routes.py`。


@router.post("/api/wechat/articles/{article_id}/rewrite")
def wechat_article_rewrite(article_id: int, user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    """AI 改写:把监控文章改写为原创可发布稿(DeepSeek,≈¥0.01/篇)。

    返回 {title(新标题), content(纯文本正文)},可直接粘贴到公众号后台发布。
    """
    from config.settings import get_settings

    st = get_settings()
    if not st.deepseek_api_key:
        raise HTTPException(400, "未配置 DEEPSEEK_API_KEY,无法 AI 改写")
    from app.services.llm_client import rewrite_article

    row = db.scalar(select(WechatArticle).where(WechatArticle.id == article_id,
                                                WechatArticle.user_id == user.id))
    if row is None:
        raise HTTPException(404, "文章不存在")
    if not row.content or len(row.content) < 100:
        # 正文不足:尝试从微信读书补拉
        cookie = wechat_monitor._weread_cookie(db, user.id, st)
        bid = (db.scalar(select(WechatBenchmark).where(
            WechatBenchmark.user_id == user.id, WechatBenchmark.id == row.benchmark_id))
            if row.benchmark_id else None)
        if cookie and bid and bid.weread_book_id:
            try:
                # 从文章 URL 直接抓原文页(正文提取不依赖微信读书客户端)
                row.content = wechat_monitor.fetch_article_content(row.url) or row.content
            except Exception:  # noqa: BLE001  补拉失败走下方统一的"正文不足"报错
                logger.warning("改写前微信读书补拉正文失败 article=%s url=%s", article_id, row.url, exc_info=True)
    if not row.content or len(row.content) < 100:
        raise HTTPException(400, "文章正文不足(未抓到),暂不能 AI 改写")
    # 我的转存链优先 —— ★ 2026-11-24:已判死的链**不给**(改写稿里塞一条打不开的链,
    # 客户点开就是 41031)。判据只有一处(`resource_library.dead_links`)。
    from app.services.resource_library import dead_links

    _dead = dead_links(db, user.id)
    my_link = next((x.strip() for x in (row.my_pan_urls or "").splitlines()
                    if x.strip() and not _dead.is_dead(x.strip())), "")
    out = rewrite_article(st.deepseek_base_url, st.deepseek_api_key, st.deepseek_model,
                          row.title, row.content, my_link=my_link)
    if out is None:
        raise HTTPException(502, "AI 改写失败,请稍后重试")
    from app.db.models import WechatRewrite
    # out["content"] 是 LLM 生成的整段改写稿;Text 列 utf8mb4 上限 ≈ 65535 字节,
    # 中文 3 字节/字符 → 20000 字符封顶与 WechatArticle.content 同一咽喉。
    db.add(WechatRewrite(user_id=user.id, article_id=article_id,
                         title=out["title"][:255], content=out["content"][:20000]))
    db.commit()
    return {"ok": True, "article_id": article_id, "title": out["title"],
            "content": out["content"], "my_link": my_link or None}


@router.get("/api/wechat/articles/{article_id}/rewrites")
def wechat_rewrites_list(article_id: int, user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    """该文章的历史改写稿(新→旧)。"""
    from app.db.models import WechatRewrite
    rows = db.scalars(select(WechatRewrite).where(
        WechatRewrite.user_id == user.id, WechatRewrite.article_id == article_id)
        .order_by(WechatRewrite.id.desc())).all()
    return {"count": len(rows), "items": [{"id": r.id, "title": r.title,
            "content": r.content,
            "created_at": r.created_at.isoformat(sep=" ", timespec="seconds")} for r in rows]}


@router.post("/api/wechat/listen")
def wechat_listen(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """手动触发一轮监听(全部启用中的对标号各查一次"当天发文",新文入库+推公众号群)。

    新发文始终全量推飞书(不受免打扰时段限制,飞书是员工查看入口)。
    """
    #: ★★ **2026-11-23**:本实例不分管的板块**不许手动采**(与 `/api/collect/{platform}`
    #: 同一道护栏、同一个 409)。公众号监听依赖**本机的微信读书凭据与浏览器档案**,
    #: 在远程(hotspot)上被手点一次只会失败一次并留下失败记录,而那条记录会被
    #: `retry_failed_runs` 反复捞起来重跑 —— 这正是闲鱼那起事故的形状。
    from app.services.role_scope import section_allowed as _section_allowed
    from config.settings import get_settings

    settings = get_settings()
    if not _section_allowed("wechat", settings):
        raise HTTPException(
            409, f"本实例不采集[公众号](角色={settings.scheduler_role}),请到对应实例操作")
    return wechat_monitor.run_wechat_listen(db, user.id)
