"""共享库**合并分析器**(只读):把"能不能整搬"变成"每张表该怎么处理"。

## 为什么必须先分析再动手(而非直接搬)
远程是**在跑的活库**(952 万行),本机 SQLite 58 万行。两台库的**自增 id 各生各的**,
且 —— 更致命 —— **`user_id` 语义两者不同**:
    本机  user_id=1 = `admin`(开发账号)
    远程  user_id=1 = `李天一`(真实运营号)
所以「按 user_id 合并」会把本机运营员的 cookie 错挂到远程别人名下。本分析器**只读**,
把这件事连同每张表的处理建议一起摆出来,供人拍板;它**不写任何库、不改 .env**。

## 输出三段
1. **用户对齐体检**(头号阻塞):两侧 users 并排 + 角色/启用状态,结论"需人工定映射"。
2. **逐表分类**:每张表 源/目标行数 + 业务键(优先取模型 UniqueConstraint,其次人工提示)+
   **建议角色**(见 ROLE_CATALOG,注明理由)。
3. **重叠预演**:对两侧都有数据的表,在业务键上去掉 user_id 后算「跨侧同键值数」——
   ⚠️ 这是**参考值、不是结论**:真正的判重必须先完成用户映射。

角色含义:
- `LOCAL_ONLY_MOVE`   —— 远程为空/仅本机有;用户映射后可整搬。
- `SHARED_UPSERT`     —— 两侧是**同一批逻辑实体**;用户映射后按业务键 UPSERT(不覆盖)。
- `REMOTE_AUTH`       —— 远程是权威(热榜/事件层);本机那份是镜像/派生,**不搬**,改同库直读。
- `OPS_KEEP_BOTH`     —— 各实例各自的运行/告警日志;不合并,共存即可。
- `EMPTY_SKIP`        —— 两侧都空/仅几条噪声;忽略。
- `SPECIAL_USERS`     —— `users` 本身;必须先人工定 id 映射,其余表全靠它。

用法:
    python scripts/analyze_merge_plan.py           # 人读报告
    python scripts/analyze_merge_plan.py --json plan.json   # 结构化输出供后续生成计划
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

#: 重叠计算的安全上限:两侧任一侧超过它就不算(避免对 hot_source 400 万行拉全键)
_OVERLAP_MAX = 50000

# ---------------------------------------------------------------------------
# 建议角色目录(proposal,可人工改)。每条形如 `表名: (角色, 理由)`。
# 未列出者落到 `UNCLASSIFIED` 供 review,而不是瞎猜。
# ---------------------------------------------------------------------------
ROLE_CATALOG: dict[str, tuple[str, str]] = {
    # —— 用户与共享配置(低量、两侧都写、必须用户映射后 UPSERT)——
    "users": ("SPECIAL_USERS", "两侧 id 语义不同,必须人工定映射(头号阻塞)"),
    "user_cookies": ("SHARED_UPSERT", "每(用户,平台)一枚凭据;本机持真实运营号 cookie,远程缺 xunlei#2-4/weread_app/xiaohongshu 等"),
    "user_schedules": ("SHARED_UPSERT", "每(用户,板块)频率配置;按 user_id+section"),
    "system_config": ("SHARED_UPSERT", "键值配置;按 `key` 合并,⚠️部分 key 带 _<uid> 后缀"),
    "alert_rules": ("EMPTY_SKIP", "两侧皆空"),
    # —— 公众号内容(本机是权威,远程已由 remote_sync 同步一份)——
    "wechat_articles": ("SHARED_UPSERT", "本机权威;按文章 url 判重"),
    "wechat_benchmarks": ("SHARED_UPSERT", "对标号;按 biz/ghid 判重"),
    "wechat_candidates": ("SHARED_UPSERT", "候选号;按 url/name 判重"),
    "wechat_pan_links": ("SHARED_UPSERT", "文内盘链;key 含 article_id(本地自增,需重映射)"),
    "wechat_rewrites": ("EMPTY_SKIP", "两侧皆空"),
    "wechat_traffic_samples": ("EMPTY_SKIP", "两侧皆空"),
    # —— 网盘资源资产(只本机有,wechat 侧产)——
    "pan_owned_shares": ("LOCAL_ONLY_MOVE", "我方自有分享登记,远程 0 —— 云端需这份归属库"),
    "xunlei_resources": ("LOCAL_ONLY_MOVE", "迅雷盘资源清单,远程 0"),
    "xunlei_group_shares": ("LOCAL_ONLY_MOVE", "迅雷群分享流,远程 0"),
    "quark_share_stats": ("LOCAL_ONLY_MOVE", "夸克分享统计,远程 0"),
    "pan_link_health": ("LOCAL_ONLY_MOVE", "我方链探活记录,远程 0"),
    "pan_recruit_weekly": ("LOCAL_ONLY_MOVE", "拉新周录(本机也 0)"),
    "push_ledger": ("LOCAL_ONLY_MOVE", "推送台账,远程 0 —— 所有日结/突增/预判的唯一数据源"),
    "discovered_pan_links": ("SHARED_UPSERT", "发现盘链;按 origin_url 判重,两侧都有"),
    # —— 抖音/需求(wechat 侧)——
    "douyin_leads": ("SHARED_UPSERT", "抖音线索;按 (user,aweme_id) 判重(两侧计数恰好同)"),
    "douyin_peer_works": ("LOCAL_ONLY_MOVE", "对标号作品,远程 0"),
    "demand_names": ("LOCAL_ONLY_MOVE", "评论区被求名,远程 0"),
    "demand_scans": ("LOCAL_ONLY_MOVE", "求名扫描,远程 0"),
    "name_lexicon": ("LOCAL_ONLY_MOVE", "名字词库,远程 0"),
    "hot_word_seen": ("LOCAL_ONLY_MOVE", "已见词台账,远程 0"),
    "ai_filter_decisions": ("LOCAL_ONLY_MOVE", "AI 判定记录(本机侧产),远程 0"),
    "forecast_reviews": ("LOCAL_ONLY_MOVE", "预判回验,远程 0"),
    "cross_platform_accounts": ("SHARED_UPSERT", "跨平台资源号;按 (user,平台,uid)"),
    # —— 闲鱼(wechat 侧权威;远程有少量旧/测试)——
    "xianyu_items": ("SHARED_UPSERT", "闲鱼商品;按 item_id(本机权威)"),
    "xianyu_daily": ("SHARED_UPSERT", "闲鱼日快照;按 (user,item_id,snap_date)"),
    # —— 热榜/事件层:远程权威,本机是镜像/派生 → 不搬 ——
    "hot_source_items": ("REMOTE_AUTH", "热榜原表,远程 413 万权威;本机仅 bili-pan 子集且已 remote_sync 上去 ⇒ 本机不搬"),
    "weibo_hot_items": ("REMOTE_AUTH", "微博热搜,远程权威"),
    "baidu_hot_items": ("REMOTE_AUTH", "百度热搜,远程权威"),
    "weibo_trends": ("REMOTE_AUTH", "微博趋势(本机 0)"),
    "douhot_alerted": ("REMOTE_AUTH", "热点宝已告警(远程权威)"),
    "douhot_watch": ("REMOTE_AUTH", "热点宝监控词(远程权威)"),
    "douhot_watch_snap": ("REMOTE_AUTH", "热点宝快照(远程 87 万权威)"),
    "douhot_window_snap": ("REMOTE_AUTH", "热点宝窗口快照(远程 364 万权威)"),
    "douhot_words": ("REMOTE_AUTH", "热点宝词(远程 18 万权威)"),
    "hotspot_events": ("REMOTE_AUTH", "事件归并(远程权威,remote_pull 已镜像事件层到本机)"),
    "event_memberships": ("REMOTE_AUTH", "事件成员(远程权威)"),
    "hotspot_suggestions": ("REMOTE_AUTH", "选题建议(远程权威,远程 2162)"),
    # —— 运行/告警日志:各实例各一份,不合并 ——
    "runs": ("OPS_KEEP_BOTH", "运行记录按实例各记,合并无益"),
    "job_heartbeats": ("OPS_KEEP_BOTH", "作业心跳按实例"),
    "feishu_alerts": ("OPS_KEEP_BOTH", "告警冷却门按实例"),
    "notification_logs": ("OPS_KEEP_BOTH", "通知日志"),
    "admin_logs": ("OPS_KEEP_BOTH", "管理操作日志"),
    "login_logs": ("OPS_KEEP_BOTH", "登录日志"),
    "alerts": ("OPS_KEEP_BOTH", "告警记录"),
    "agent_pushes": ("OPS_KEEP_BOTH", "Agent 推送记录,两侧各算各的"),
    "agent_stages": ("OPS_KEEP_BOTH", "Agent 阶段,两侧各算"),
    "group_members": ("EMPTY_SKIP", "两侧皆空"),
}

#: 无 UniqueConstraint 但需要业务键判重的表 → 人工提示(从业务语义来)。
#: ⚠️ 带 `ARTICLE_ID` 类自增外键的不能真判重(那列两侧编号不同),只作参考。
KEY_HINTS: dict[str, tuple[str, ...]] = {
    "wechat_articles": ("url",),
    "wechat_benchmarks": ("biz",),
    "wechat_candidates": ("url", "name"),
    "xianyu_items": ("item_id",),
    "douyin_leads": ("aweme_id",),
    "cross_platform_accounts": ("user_id", "platform", "uid"),
}


def _tables():
    from app.db import models  # noqa: F401  注册模型
    from app.db.database import Base

    return Base.metadata.sorted_tables


def _count(engine, table) -> int:
    from sqlalchemy import func, select

    try:
        with engine.connect() as conn:
            return int(conn.scalar(select(func.count()).select_from(table)) or 0)
    except Exception:  # noqa: BLE001 - 目标缺表/权限
        return -1


def _unique_key(table) -> tuple[str, ...] | None:
    """取模型里第一条**非主键**的 UniqueConstraint 列;没有则回落到 KEY_HINTS。"""
    from sqlalchemy import UniqueConstraint

    for c in table.constraints:
        if isinstance(c, UniqueConstraint):
            cols = tuple(col.name for col in c.columns if col.name != "id")
            if cols:
                return cols
    return KEY_HINTS.get(table.name)


def _distinct_values(engine, table, cols: tuple[str, ...]) -> tuple[int, int, set] | None:
    """返回 (拉到的不同键元组数, 总行数, 键集合);超过 _OVERLAP_MAX 行则放弃。"""
    from sqlalchemy import select

    cnt = _count(engine, table)
    if cnt < 0 or cnt > _OVERLAP_MAX or not cols:
        return None
    colobjs = [table.c[c] for c in cols if c in table.c]
    if len(colobjs) != len(cols):
        return None  # 有列名不存在
    try:
        with engine.connect() as conn:
            rows = conn.execute(select(*colobjs)).all()
    except Exception:  # noqa: BLE001
        return None
    keys = {tuple(r) for r in rows}
    return len(keys), len(rows), keys


def _open_remote(remote_url: str):
    from config.settings import get_settings
    from app.services.remote_sync import _engine as remote_engine

    return remote_engine(remote_url, get_settings())


def _user_section(local_eng, remote_eng) -> dict:
    """用户对齐体检(头号阻塞)。"""
    from sqlalchemy import text

    def _rows(eng):
        try:
            with eng.connect() as c:
                return [dict(r._mapping) for r in c.execute(
                    text("SELECT id, username, role, enabled FROM users ORDER BY id"))]
        except Exception as exc:  # noqa: BLE001
            return [{"error": f"{type(exc).__name__}: {str(exc)[:80]}"}]

    lo = _rows(local_eng)
    re = _rows(remote_eng)
    lo_names = {u.get("username") for u in lo if "username" in u}
    re_names = {u.get("username") for u in re if "username" in u}
    common = lo_names & re_names
    return {
        "local": lo,
        "remote": re,
        "name_overlap": sorted(common),
        "verdict": ("两侧无同名用户 —— user_id 语义几乎必然不同,必须先人工定映射"
                    if not common else f"存在同名用户 {sorted(common)}(仍不能假设 id 相同,逐个核对)"),
    }


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    remote_url = ""
    if "--remote-url" in argv:
        i = argv.index("--remote-url")
        if i + 1 < len(argv):
            remote_url = argv[i + 1]
    json_out = ""
    if "--json" in argv:
        i = argv.index("--json")
        if i + 1 < len(argv):
            json_out = argv[i + 1]

    from app.db.database import get_engine, init_db

    init_db()
    local_eng = get_engine()
    try:
        remote_eng = _open_remote(remote_url)
        remote_eng.connect().close()
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 连远程库失败(检查 REMOTE_SSH_*/REMOTE_DB_URL): {type(exc).__name__}: {str(exc)[:120]}")
        return 1

    tables = _tables()
    report: dict = {"users": _user_section(local_eng, remote_eng), "tables": []}

    # ---- 段1:用户对齐 ----
    print("=" * 72)
    print("段 1/3:用户对齐体检(头号阻塞 —— 决定其余一切)")
    print("=" * 72)
    u = report["users"]
    print(f"{'本机(SQLite)':<34} {'远程(MySQL)':<34}")
    maxn = max(len(u["local"]), len(u["remote"]))
    for k in range(maxn):
        l = u["local"][k] if k < len(u["local"]) else {}
        r = u["remote"][k] if k < len(u["remote"]) else {}
        ls = f"id={l.get('id')} {l.get('username','')}({l.get('role','')})" if l else ""
        rs = f"id={r.get('id')} {r.get('username','')}({r.get('role','')})" if r else ""
        print(f"{ls:<34} {rs:<34}")
    print(f"\n⚠️ {u['verdict']}")

    # ---- 段2:逐表分类 ----
    print("\n" + "=" * 72)
    print("段 2/3:逐表分类(业务键 + 建议角色)")
    print("=" * 72)
    name_w = max((len(t.name) for t in tables), default=8) + 1
    role_w = 16
    print(f"{'表'.ljust(name_w)} {'源':>8} {'目标':>8}  {'建议角色':<{role_w}} 业务键")
    counts: dict[str, tuple[int, int]] = {}
    for t in tables:
        src = _count(local_eng, t)
        dst = _count(remote_eng, t)
        counts[t.name] = (src, dst)
        role, why = ROLE_CATALOG.get(t.name, ("UNCLASSIFIED", "未登记,需人工判断"))
        key = _unique_key(t)
        key_s = ",".join(key) if key else "—"
        # 自动纠偏:目标为空且源非空 ⇒ 无论如何都可整搬(角色不影响这次动作)
        if role == "UNCLASSIFIED" and src > 0 and dst == 0:
            role = "LOCAL_ONLY_MOVE"
            why = "自动:目标空、源非空 ⇒ 可整搬"
        entry = {"table": t.name, "src": src, "dst": dst, "role": role,
                 "why": why, "business_key": list(key) if key else None,
                 "overlap": None}
        report["tables"].append(entry)
        print(f"{t.name.ljust(name_w)} {src:>8} {dst:>8}  {role:<{role_w}} {key_s}")

    # ---- 段3:重叠预演(仅两侧都有数据的表)----
    print("\n" + "=" * 72)
    print("段 3/3:跨侧同键值重叠(去 user_id;⚠️参考值,真正判重需先定用户映射)")
    print("=" * 72)
    rows_any = False
    for entry in report["tables"]:
        t = next(x for x in tables if x.name == entry["table"])
        src_n, dst_n = counts[t.name]
        if src_n <= 0 or dst_n <= 0:
            continue
        key = _unique_key(t)
        if not key:
            print(f"{t.name}: 无业务键 → 无法自动重叠(需人工)")
            continue
        # 去掉 user_id 算跨侧同键值(纯参考,因为两侧 user_id 语义不同)
        raw_key = tuple(k for k in key if k != "user_id")
        if not raw_key:
            print(f"{t.name}: 业务键仅 user_id → 必须先定用户映射,无法自动重叠")
            continue
        ld = _distinct_values(local_eng, t, raw_key)
        rd = _distinct_values(remote_eng, t, raw_key)
        if ld is None or rd is None:
            print(f"{t.name}: 超 _OVERLAP_MAX({_OVERLAP_MAX})或无列 → 跳过重叠(仅看行数)")
            continue
        common = ld[2] & rd[2]
        rows_any = True
        entry["overlap"] = {"key": list(raw_key), "local_distinct": ld[0],
                            "remote_distinct": rd[0], "common": len(common)}
        print(f"{t.name}: 键({','.join(raw_key)}) 本机唯一 {ld[0]} / 远程唯一 {rd[0]} "
              f"→ 同键值 {len(common)}"
              + ("  (≈全部重叠,可能本就同源)" if len(common) and len(common) >= min(ld[0], rd[0]) * 0.95 else ""))
    if not rows_any:
        print("(无可安全重叠的表)")

    # ---- 结论 ----
    print("\n" + "=" * 72)
    print("结论")
    print("=" * 72)
    by_role: dict[str, list[str]] = {}
    for e in report["tables"]:
        by_role.setdefault(e["role"], []).append(e["table"])
    for r in ("SPECIAL_USERS", "SHARED_UPSERT", "LOCAL_ONLY_MOVE", "REMOTE_AUTH",
              "OPS_KEEP_BOTH", "EMPTY_SKIP", "UNCLASSIFIED"):
        if r in by_role:
            print(f"- {r:<16} {len(by_role[r]):>2} 张: {', '.join(by_role[r])}")
    print("\n下一步(人工拍板):")
    print("  1) 先定 **users id 映射**(本机 admin ⇄ 远程哪个 id);这是所有 UPSERT 的前提。")
    print("  2) SHARED_UPSERT 表:用户映射后按业务键 UPSERT(不覆盖远程)。")
    print("  3) LOCAL_ONLY_MOVE 表:用户映射后整搬(目标为空,安全)。")
    print("  4) REMOTE_AUTH 表:本机那份不搬;切库后改同库直读,local 侧镜像作业可退役。")
    print("  5) OPS_KEEP_BOTH:不处理,单库下自然共存。")

    if json_out:
        Path(json_out).write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
        print(f"\n结构化结果已写:{json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
