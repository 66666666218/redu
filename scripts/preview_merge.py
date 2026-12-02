"""合并**预演器**(只读,一行不写):模拟"本机数据并入远程共享库"会发生什么。

## 与 analyze_merge_plan.py 的分工
`analyze` 回答"这张表**属于哪一类**"(角色/业务键);本脚本回答"按角色执行后,
**每张表实际新增多少、因同键重复跳过多少、需要人工择一多少**"。仍然**只读**:
- 只 SELECT,不 INSERT/UPDATE/DELETE;
- 不改 .env、不改 DATABASE_URL。

## 用户映射(已按你的决定钉死)
这套系统只有你自己一人用。本机 `id=1(admin)` 与 `id=2(normal,测试)` **都并入**
目标运营号 —— 远程 `id=1(李天一)`。即:
    本机 user_id 1 → 目标 1
    本机 user_id 2 → 目标 1
所以凡业务键含 `user_id` 的判重,**先按此改写再比对**(否则"同一个人"会被拆成两条)。

## 三类计数(按角色)
- LOCAL_ONLY_MOVE:目标空 ⇒ 新增 = 本机行数。
- SHARED_UPSERT:按业务键(去 `user_id` 后,因已并入同一人)比对本机 vs 远程:
    `新增` = 本机的键、远程没有;`跳过` = 远程已有同键(不覆盖)。
    ⚠️ 若某表同键但值不同(典型 `user_cookies` 同平台两台各扫一份)= **需择一**,单列。
- REMOTE_AUTH / OPS_KEEP_BOTH / EMPTY_SKIP:不搬,不计数。

## 外键重映射(单独标注)
`wechat_pan_links` 用 `article_id`(两侧自增编号不同)关联文章,无法直接按编号判重。
执行阶段须先建 `wechat_articles.url → 目标id` 映射;本脚本对它只给行数与提示,不给精确计数。

用法:
    python scripts/preview_merge.py
    python scripts/preview_merge.py --json preview.json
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
_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

# 复用分析器已定的角色目录与业务键逻辑 —— 单一事实源,别抄第二份。
import analyze_merge_plan as amp  # noqa: E402

#: 目标运营号(远程 id=1 李天一)。本机 id=1、id=2 都并入它。
TARGET_UID = 1
#: 本机 user_id → 目标 user_id 映射(未列出的原样保留,但本机只有 1、2)。
UID_MAP = {1: TARGET_UID, 2: TARGET_UID}

#: 精确计数的安全上限(读全表算键);超过则只给行数估算。
#: 2026-12-02 从 50000 提到 100000:`xianyu_daily` 本机 5.5 万(闲鱼权威、日期快照),
#: 旧上限把它排除在精确计算外,导致预演汇总漏算 5.5 万行(与执行器口径不一致)。
_CAP = 100000

#: 需要"同键择一"的表:同键但两侧值不同,不能简单跳过,须定保留哪份。
#: `user_cookies`:同一平台两台机器各扫各的 cookie,值必然不同。
PICK_ONE_TABLES = {"user_cookies"}


def _rewrite_uid(v) -> int:
    try:
        return UID_MAP.get(int(v), int(v))
    except (TypeError, ValueError):
        return v  # type: ignore[return-value]


def _count(engine, table) -> int:
    from sqlalchemy import func, select

    try:
        with engine.connect() as conn:
            return int(conn.scalar(select(func.count()).select_from(table)) or 0)
    except Exception:  # noqa: BLE001
        return -1


def _load_keys(engine, table, key: tuple[str, ...], *, rewrite_uid: bool) -> tuple[int, set] | None:
    """读全表 key 列,返回 (行数, 键集合)。超 _CAP / 缺列 → None。

    `rewrite_uid=True` 时把 `user_id` 列换成目标值(体现"并入同一人")。
    """
    from sqlalchemy import select

    n = _count(engine, table)
    if n < 0 or n > _CAP:
        return None
    if not all(c in table.c for c in key):
        return None
    colobjs = [table.c[c] for c in key]
    try:
        with engine.connect() as conn:
            rows = conn.execute(select(*colobjs)).all()
    except Exception:  # noqa: BLE001
        return None
    keys: set = set()
    for r in rows:
        tup = []
        for c, v in zip(key, r):
            tup.append(_rewrite_uid(v) if (rewrite_uid and c == "user_id") else v)
        keys.add(tuple(tup))
    return n, keys


def _distinct_uid(engine, table) -> dict:
    """远程各 user_id 行数 —— 用来提示"判重是否混入测试号 id=2-5"。"""
    from sqlalchemy import func, select

    if "user_id" not in table.c:
        return {}
    try:
        with engine.connect() as conn:
            rows = conn.execute(select(table.c.user_id, func.count())).all()
        return {int(r[0]): int(r[1]) for r in rows if r[0] is not None}
    except Exception:  # noqa: BLE001
        return {}


def _preview_one(local_eng, remote_eng, table, role: str) -> dict:
    """对一张表给出预演计数(dict)。"""
    name = table.name
    entry: dict = {"table": name, "role": role, "src": _count(local_eng, table),
                   "dst": _count(remote_eng, table), "new": 0, "dup": 0,
                   "pick_one": 0, "note": "", "remote_uids": {}}

    if role in ("REMOTE_AUTH", "OPS_KEEP_BOTH", "EMPTY_SKIP", "SPECIAL_USERS", "UNCLASSIFIED"):
        entry["note"] = "不搬(见角色)"
        return entry

    if role == "LOCAL_ONLY_MOVE":
        entry["new"] = max(entry["src"], 0)
        entry["note"] = "目标空 ⇒ 全部新增(执行时 user_id 改写后插入)"
        return entry

    if role == "SHARED_UPSERT":
        key = amp._unique_key(table)
        if name == "wechat_pan_links":
            entry["note"] = "⚠️ 靠 article_id(两侧编号不同)关联 ⇒ 需先建 article url→id 映射,精确计数留执行阶段"
            entry["pick_one"] = -1  # 标记:特殊
            return entry
        if not key:
            entry["note"] = "无业务键 ⇒ 需人工定判重规则"
            return entry
        # 同一个人已并入 ⇒ 判重去掉 user_id 维度
        cmp_key = tuple(c for c in key if c != "user_id")
        if not cmp_key:
            entry["note"] = "业务键仅 user_id ⇒ 无其它维度可判重,需人工"
            return entry
        ld = _load_keys(local_eng, table, cmp_key, rewrite_uid=True)
        rd = _load_keys(remote_eng, table, cmp_key, rewrite_uid=False)
        if ld is None or rd is None:
            entry["note"] = f"超 _CAP({_CAP})或缺列 ⇒ 仅给行数,精确计数留执行阶段"
            return entry
        local_keys, remote_keys = ld[1], rd[1]
        new_keys = local_keys - remote_keys
        dup_keys = local_keys & remote_keys
        entry["new"] = len(new_keys)
        entry["dup"] = len(dup_keys)
        if name in PICK_ONE_TABLES:
            entry["pick_one"] = len(dup_keys)  # 同键但值不同 ⇒ 需择一
            entry["note"] = "同平台两侧各扫一份 ⇒ 同键需择一(择 newer/更全)"
        else:
            entry["note"] = f"键({','.join(cmp_key)})"
        if name in ("user_cookies", "xianyu_daily", "discovered_pan_links", "douyin_leads"):
            entry["remote_uids"] = _distinct_uid(remote_eng, table)
        return entry

    entry["note"] = "未处理角色"
    return entry


def _open_remote(remote_url: str):
    from config.settings import get_settings
    from app.services.remote_sync import _engine as remote_engine

    return remote_engine(remote_url, get_settings())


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
        print(f"✗ 连远程库失败: {type(exc).__name__}: {str(exc)[:120]}")
        return 1

    tables = amp._tables()

    print("=" * 78)
    print("段 1:用户映射(已按『系统只有你一人』钉死)")
    print("=" * 78)
    print(f"本机 id=1(admin) → 目标 {TARGET_UID};本机 id=2(normal,测试) → 目标 {TARGET_UID}")
    print(f"目标运营号 = 远程 users.id={TARGET_UID}(李天一)")

    print("\n" + "=" * 78)
    print("段 2:逐表预演(只读;NEW=新增,DUP=同键跳过,PICK=需择一)")
    print("=" * 78)
    name_w = max((len(t.name) for t in tables), default=8) + 1
    print(f"{'表'.ljust(name_w)} {'角色':<15} {'本机':>7} {'目标':>8} {'NEW':>7} {'DUP':>7} {'PICK':>6}  备注")
    entries: list[dict] = []
    for t in tables:
        role = amp.ROLE_CATALOG.get(t.name, ("UNCLASSIFIED", ""))[0]
        e = _preview_one(local_eng, remote_eng, t, role)
        entries.append(e)
        pick = "—" if e["pick_one"] <= 0 else str(e["pick_one"])
        print(f"{t.name.ljust(name_w)} {e['role']:<15} {e['src']:>7} {e['dst']:>8} "
              f"{e['new']:>7} {e['dup']:>7} {pick:>6}  {e['note']}")

    # ---- 段3:特判明细 ----
    print("\n" + "=" * 78)
    print("段 3:需人工处理的两处硬骨头")
    print("=" * 78)
    cookies = next((e for e in entries if e["table"] == "user_cookies"), None)
    if cookies:
        print("【user_cookies】本机独有的平台(远程没有)⇒ 直接新增;同平台(两侧都有)⇒ 需择一:")
        print(f"  本机平台数={cookies['src']}  远程平台数={cookies['dst']}  "
              f"新增={cookies['new']}  需择一={cookies['pick_one']}")
        if cookies.get("remote_uids"):
            print(f"  远程行 user_id 分布={cookies['remote_uids']}(若含 2-5,是测试号扫的,择一时可弃)")
    print("\n【wechat_pan_links】本机/远程行数见上表;靠 article_id 关联,执行前须:")
    print("  ① 用 wechat_articles.url 建 本机article_id → 目标article_id 映射;")
    print("  ② 再按 (目标article_id, pan_url) 判重插入。否则盘链会挂错文章。")

    # ---- 段4:汇总 ----
    print("\n" + "=" * 78)
    print("段 4:汇总 —— 预演执行后目标库预计变化")
    print("=" * 78)
    tot_new = sum(e["new"] for e in entries if e["role"] in ("LOCAL_ONLY_MOVE", "SHARED_UPSERT") and e["new"] > 0)
    tot_dup = sum(e["dup"] for e in entries if e["dup"] > 0)
    tot_pick = sum(e["pick_one"] for e in entries if e["pick_one"] > 0)
    move_tables = [e for e in entries if e["role"] == "LOCAL_ONLY_MOVE" and e["src"] > 0]
    upsert_tables = [e for e in entries if e["role"] == "SHARED_UPSERT"]
    print(f"- LOCAL_ONLY_MOVE 可搬表: {len(move_tables)} 张, 合计 {sum(e['src'] for e in move_tables)} 行")
    print(f"- SHARED_UPSERT 表: {len(upsert_tables)} 张")
    print(f"- 预计总新增(NEW): {tot_new} 行")
    print(f"- 预计同键跳过(DUP): {tot_dup} 行")
    print(f"- 需人工择一(PICK): {tot_pick} 行(主要是 user_cookies 同平台)")
    print("- REMOTE_AUTH 表(热榜/事件 约 950 万行主体):不搬,切库后同库直读")

    print("\n下一步(仍未写任何数据):")
    print("  1) 你看完本预演数字无误后,我把执行器(带 --commit,默认 dry-run)写出来。")
    print("  2) 执行器顺序:users 先对齐 → LOCAL_ONLY_MOVE 整搬 → SHARED_UPSERT 按键 UPSERT")
    print("     (user_cookies 按择一策略)→ wechat_pan_links 走 article 重映射。")
    print("  3) 全程可回滚:执行前对远程库做 mysqldump 快照(脚本会提示,不自动跑)。")

    if json_out:
        Path(json_out).write_text(json.dumps(
            {"target_uid": TARGET_UID, "uid_map": UID_MAP, "tables": entries},
            ensure_ascii=False, indent=2), "utf-8")
        print(f"\n结构化结果已写:{json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
