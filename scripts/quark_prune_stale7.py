# -*- coding: utf-8 -*-
"""按「**N 天内没检测到有人在发**」清理夸克(2026-11-30,用户口径)。

## 用户口径(原话)

> 清理夸克里面的,内存(盘内)7 天内没检测到有人发过的全部删了,**影视注意审题集数**

四个选择(用户 2026-11-30 在对话里逐条确认):
1. 盘里**匹配不到任何监控源**(即"从没检测到有人发")的 ⇒ **也删**(按字面);
2. 我方**已发出分享链**指向的资源 ⇒ **也删**(客户手上的链接会失效,可捞回);
3. 影视**集数不同 = 不同资源**(`60集` / `更新至40集` / `1628集` / `第二季` 各算各的);
4. **全部家都清**(包含现用家)。

判据在 `app/services/quark_stale.py`(纯函数 + 可离线测),本脚本只做编排。

## 安全边界

* **删除永远进回收站**(`to_recycle=True` 硬编码),SVIP 40 天内可捞回;
  ⚠️ **进回收站不释放配额**(见 `quark-recycle-bin-eats-quota`)—— 本脚本**不解决空间问题**;
* 只删**家下面的资源目录**;家本身、简介目录(`监听宣传`/`监控简介`)及其**内部文件**、
  单个文件(封面/零散件)、弱模式名(测试/截图…)都不进候选;
* 计划**先落盘**(`data/quark_stale_plan.<account>.json`),`--yes` 才真删;
* 删完按账号回报数 —— 不写台账、不改 `pan_owned_shares`。

⚠️ **停用账号默认不扫**(2026-11-30):`A.refs_for` 会滤掉 `disabled` 的号 ——
   「夸克1」因 41031(分享者封禁)被停用,但**它盘上的 19 个家照样占配额**,
   而"列目录/删目录"这两种只读+回收站操作在停用号上**实测可用**(只有分享链查看受限)。
   ⇒ 要清停用号必须显式传 `--include-disabled`,**默认不碰**,免得把"被封"误当成"能正常用"。

用法::

    PYTHONIOENCODING=utf-8 python scripts/quark_prune_stale7.py                 # 只出计划
    PYTHONIOENCODING=utf-8 python scripts/quark_prune_stale7.py --days 3        # 改窗口
    PYTHONIOENCODING=utf-8 python scripts/quark_prune_stale7.py --homes redian监听_0913
    PYTHONIOENCODING=utf-8 python scripts/quark_prune_stale7.py --include-disabled  # 连停用号一起扫
    PYTHONIOENCODING=utf-8 python scripts/quark_prune_stale7.py --yes           # 真删(进回收站)
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import get_session_local                                 # noqa: E402
from app.services import pan_accounts as A                          # noqa: E402
from app.services import quark_dup                                   # noqa: E402
from app.services import quark_stale                                 # noqa: E402
from app.services.quark_transfer import QuarkTransfer                # noqa: E402

#: 功能件目录名 —— **按字面名**匹配,不用 `pan_intro_quark_dir` 的路径。
#: ⚠️ 2026-11-30 实测:Git Bash 会把配置 `/监听宣传` 改写成
#: `C:/Program Files/Git/监听宣传`(见记忆 `git-bash-msys-rewrites-path-config`),
#: 生产 cmd 下正常。脚本只取**最后一段**并叠加写死的几个名字,两边都不吃亏。
_INTRO_NAMES = ("监听宣传", "监控简介", "简介")


def _is_weak(name: str) -> bool:
    """弱模式名的**单一出处**:`pan_retention._is_weak`(测试/截图/副本…)。"""
    from app.services.pan_retention import _is_weak as _weak

    return _weak(name)


def _intro_names() -> set[str]:
    from config.settings import get_settings

    s = get_settings()
    out = set(_INTRO_NAMES)
    for key in ("pan_intro_quark_dir", "pan_intro_baidu_dir", "pan_intro_xunlei_dir"):
        v = str(getattr(s, key, "") or "").strip().strip("/")
        if v:
            out.add(v.split("/")[-1].replace("\\", "/").split("/")[-1])
    return {n for n in out if n}


def _intro_guard(qt, names: set[str], home_fids: list[tuple[str, str]] | None = None,
                 *, label: str) -> tuple[set[str], set[str], list[str]]:
    """简介目录**里面的文件** → `(fids, names, 错误)`。只读。

    ⚠️ 即使"目录名不在候选里",目录里的文件也会被**其他**目录复制一份
    (实测简介被复制进每个资源)⇒ 必须按名字保护;拿不到就**记日志**(不阻断,
    但本轮会把"简介保护未生效"打进计划里,让人看见)。

    ❗**两条路都要走**(2026-11-30 实测):简介目录实测挂在**根目录**(`pdir_fid == "0"`),
    不在任何「家」里面 —— 但那是当前形态,不是保证。第一版只走
    `resolve_named_dir`(全盘搜索)时夸克2 三个名字全报"目录不存在"(保护等于没开);
    ⇒ 先按「家」列顶层找一次(防哪天被搬进去),再全盘搜索兜底(当前实际命中这条)。
    """
    fids: set[str] = set()
    file_names: set[str] = set()
    errors: list[str] = []
    #: 每个家**只列一次** —— 家 19 个 × 名字 3 个 = 57 次 `list_dir`,纯浪费。
    found: dict[str, list[str]] = {}
    for home, hfid in (home_fids or []):
        try:
            items = qt.list_dir(hfid)
        except Exception as exc:                    # noqa: BLE001 - 单个家列不动不影响其余
            errors.append(f"{home}:{type(exc).__name__}")
            continue
        for it in items:
            nm = str(it.get("file_name") or "")
            if it.get("dir") and nm in names and it.get("fid"):
                found.setdefault(nm, []).append(str(it["fid"]))
    for d in sorted(names):
        if d not in found:
            try:
                fid = qt.resolve_named_dir(d)        #: 退路:全盘搜索(跨家复制的那份)
            except Exception as exc:                # noqa: BLE001
                errors.append(f"{d}:{type(exc).__name__}")
                fid = ""
            if fid:
                found[d] = [fid]
        if d not in found:
            errors.append(f"{d}:目录不存在")
    hit_dirs = 0
    for d, dir_fids in found.items():
        hit_dirs += len(dir_fids)
        for fid in dir_fids:
            try:
                for it in qt.list_dir(fid):
                    nm = str(it.get("file_name") or "")
                    if nm and not it.get("dir"):
                        file_names.add(nm)
                        if it.get("fid"):
                            fids.add(str(it["fid"]))
            except Exception as exc:                # noqa: BLE001
                errors.append(f"{d}:列目录失败:{type(exc).__name__}")
    print(f"  简介保护({label}):{hit_dirs} 个目录 / {len(file_names)} 个文件名"
          + (f",错误 {errors}" if errors else ""), flush=True)
    return fids, file_names, errors


def _pool(db, *, include_disabled: bool) -> list[tuple]:
    """账号池 → `[(AccountRef, cookie, disabled)]`(统一三元组,调用方一处解包)。

    默认走 `A.refs_for`(它滤掉停用的号,并顺带做了"去重 + 空凭据剔除");
    `include_disabled=True` 时改走 `A.accounts` —— 那条路**不过滤 disabled**,
    因为停用号的盘内内容照样占配额,而"列目录 / 删到回收站"这两种操作实测可用
    (夸克1 只是**分享链查看**受限,41031)。
    """
    from app.services.cookie_store import get_cookie

    if not include_disabled:
        return [(r, ck, False) for r, ck in A.refs_for(db, "quark", user_id=1)]
    out: list[tuple] = []
    seen: set[str] = set()
    for r in A.accounts(db, "quark", user_id=1):
        ck = str(get_cookie(db, r.user_id or 1, r.cookie_key) or "").strip()
        if not ck or ck in seen:
            continue
        seen.add(ck)
        out.append((r, ck, bool(r.disabled)))
    return out


def _scan_account(db, ref, ck: str, *, days: int, want_homes: set[str],
                  include_current: bool, now: datetime,
                  sources: list[tuple[str, datetime | None]]) -> dict:
    """扫一个账号 → `{plan, stats, errors}`。**只读**,零删除。"""
    key = str(ref.cookie_key or "quark")
    qt = QuarkTransfer(ck)
    homes = quark_dup.list_homes(qt, "redian监听")
    if not homes:
        return {"account": key, "label": ref.label, "plan": [], "stats": {},
                "errors": ["没有家目录"]}
    newest = str(homes[0].get("file_name") or "")
    intro_names = _intro_names()
    home_fids = [(str(h.get("file_name") or ""), str(h.get("fid") or ""))
                 for h in homes if h.get("fid")]
    intro_fids, intro_files, intro_errs = _intro_guard(
        qt, intro_names, home_fids, label=f"{key}/{ref.label}")

    plan: list[dict] = []
    by_home: list[dict] = []
    skipped_weak = skipped_file = kept_hit = 0
    skipped_intro = 0
    no_hit = 0
    for h in homes:
        nm = str(h.get("file_name") or "")
        if want_homes and nm not in want_homes:
            continue
        if not want_homes and not include_current and nm == newest:
            by_home.append({"home": nm, "skipped": "现用家(--include-current-home 才清)"})
            continue
        try:
            items = qt.list_dir(str(h.get("fid") or ""))
        except Exception as exc:                    # noqa: BLE001 - 单个家列不动不影响其余
            by_home.append({"home": nm, "error": f"{type(exc).__name__}:{str(exc)[:60]}"})
            continue
        #: 简介目录本身:留在候选里判,但它的名字直接保留(整目录不算资源)
        cand: list[dict] = []
        for it in items:
            name = str(it.get("file_name") or "")
            fid = str(it.get("fid") or "")
            if not name or not fid:
                continue
            if name in intro_names:
                continue                            # 功能件目录,不参与
            #: ⚠️ 简介目录里的文件会被**其他**目录复制一份(实测简介被复制进每个资源)
            #: ⇒ 名字/大小对上 `intro_files` 的一律不进候选。fid 对不上(每个副本各有
            #: 自己的 fid),只能按名字 —— 这是**有意**的宽松档,保护多几份的代价远小于删错。
            if name in intro_files:
                skipped_intro += 1
                continue
            cand.append({"name": name, "fid": fid, "dir": bool(it.get("dir")),
                         "size": int(it.get("size") or 0),
                         "ts": int(it.get("updated_at") or it.get("created_at") or 0)})
        names = [c["name"] for c in cand]
        hits = quark_stale.grouped_hits(names, sources) if names else {}
        kept = drop = 0
        reasons: dict[str, int] = {}
        for c in cand:
            last = hits.get(c["name"])
            if last is not None:
                kept_hit += 1
            else:
                no_hit += 1
            #: 弱模式(测试/截图/副本/未命名)沿用 `pan_retention._is_weak` —— **单一出处**,
            #: 别在这里自己再写一份名字清单(两个地方各修一半是本仓最常见的坑)。
            delete, why = quark_stale.classify(
                c["name"], is_dir=c["dir"], last_hit=last,
                weak=_is_weak(c["name"]))
            #: 引流件(别人的广告)不删——它们是**垃圾里有用的靶子**:留着让人工顺手清掉。
            if quark_dup.is_promo_name(c["name"]):
                delete, why = False, "引流件(留给人工)"
            if delete:
                drop += 1
                age = ((now - datetime.fromtimestamp(c["ts"] / 1000)).days if c["ts"] else None)
                plan.append({"account": key, "home": nm, "name": c["name"], "fid": c["fid"],
                             "size": c["size"], "age_days": age,
                             "date": (datetime.fromtimestamp(c["ts"] / 1000).strftime("%Y-%m-%d")
                                      if c["ts"] else "")})
            else:
                kept += 1
                if not c["dir"]:
                    skipped_file += 1
                elif "弱模式" in why:
                    skipped_weak += 1
                k = why.split("(")[0]
                reasons[k] = reasons.get(k, 0) + 1
        by_home.append({"home": nm, "top": len(items), "kept": kept, "drop": drop,
                        "reasons": reasons})
        print(f"  [{nm}] 顶层 {len(items)} ⇒ 保留 {kept} / **待删 {drop}**", flush=True)
        for k, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
            print(f"     保留原因:{k} × {n}", flush=True)
    return {"account": key, "label": ref.label, "plan": plan,
            "stats": {"homes": len(by_home), "by_home": by_home,
                      "kept_by_source": kept_hit, "no_source_hit": no_hit,
                      "skipped_file": skipped_file, "skipped_weak": skipped_weak,
                      "skipped_intro": skipped_intro,
                      "intro_files": len(intro_files),
                      "intro_protect_unavailable": bool(intro_errs)},
            "errors": intro_errs, "_intro_fids": intro_fids, "_intro_names": intro_files}


def _share_impact(db, account_key: str, plan: list[dict]) -> dict:
    """删这些目录会**让多少条我方分享链失效** —— 只读统计,用来在计划里**如实告知**。

    ⚠️ 只按 `first_fid` 比:分享链指向的是**它转发的那一个** fid,而目录被删后
    链失效是"确定性"的;名字档(标题)比对会把同名的号外链也数进来,只做参考。
    """
    from sqlalchemy import text

    fids = {p["fid"] for p in plan}
    names = {p["name"] for p in plan}
    try:
        rows = db.execute(text(
            "select title, first_fid from pan_owned_shares "
            "where platform='quark' and status=1 and account_key=:k"),
            {"k": account_key}).all()
    except Exception as exc:                        # noqa: BLE001 - 统计失败不该挡住计划
        return {"error": f"{type(exc).__name__}:{str(exc)[:60]}"}
    return {"by_first_fid": sum(1 for _t, f in rows if str(f or "") in fids),
            "by_title": sum(1 for t, _f in rows if str(t or "").strip() in names),
            "shares_total": len(rows)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="真删(默认只出计划)")
    ap.add_argument("--days", type=int, default=7, help="窗口天数(默认 7)")
    ap.add_argument("--homes", default="", help="只看这些家(逗号分隔;空=全部)")
    ap.add_argument("--include-current-home", action="store_true",
                    help="连**现用家**(名字里最新的那个)一起清;默认跳过")
    ap.add_argument("--accounts", default="", help="只处理这些 cookie_key(逗号分隔;空=池里全部)")
    ap.add_argument("--include-disabled", action="store_true",
                    help="连**已停用**的账号一起扫(夸克1 因 41031 停用,但盘内内容仍占配额)")
    ap.add_argument("--plan-dir", default="data")
    args = ap.parse_args()

    db = get_session_local()()
    cookies: dict[str, str] = {}
    try:
        pool = _pool(db, include_disabled=args.include_disabled)
        if not pool:
            print("池里没有(可用的)夸克账号")
            return 1
        want_accounts = {s.strip() for s in args.accounts.split(",") if s.strip()}
        want_homes = {s.strip() for s in args.homes.split(",") if s.strip()}
        now = datetime.now()
        sources = quark_stale.source_entries(db, 1, window_days=args.days, now=now)
        print(f"窗口 {args.days} 天,监控源标题 {len(sources)} 条")
        results = []
        for ref, ck, was_disabled in pool:
            key = str(ref.cookie_key or "quark")
            if want_accounts and key not in want_accounts:
                continue
            tag = "(停用号)" if was_disabled else ""
            print(f"\n=== {key} / {ref.label} {tag}", flush=True)
            cookies[key] = ck
            try:
                r = _scan_account(db, ref, ck, days=args.days, want_homes=want_homes,
                                  include_current=args.include_current_home,
                                  now=now, sources=sources)
            except Exception as exc:                # noqa: BLE001 - 单个账号失败不挡其余
                print(f"  {key} 扫描失败:{type(exc).__name__}: {str(exc)[:100]}", flush=True)
                r = {"account": key, "label": ref.label, "plan": [], "stats": {},
                     "errors": [f"{type(exc).__name__}:{str(exc)[:80]}"]}
            r["disabled"] = was_disabled
            r["share_impact"] = _share_impact(db, key, r["plan"])
            results.append(r)
    finally:
        db.close()

    plan_dir = Path(args.plan_dir)
    for r in results:
        out = {"generated_at": now.isoformat(timespec="seconds"),
               "window_days": args.days,
               "homes_scope": args.homes or "(全部分家)",
               "n": len(r["plan"]), "items": r["plan"], "stats": r["stats"],
               "errors": r["errors"], "share_impact": r["share_impact"]}
        path = plan_dir / f"quark_stale_plan.{r['account']}.json"
        path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n[{r['account']}] 计划 {len(r['plan'])} 个目录 → {path}")
        print(f"  统计:{r['stats']}")
        print(f"  我方分享受影响:{r['share_impact']}")

    total = sum(len(r["plan"]) for r in results)
    if not args.yes:
        print(f"\n合计待删 {total} 个目录(dry-run,未删除;--yes 才真删,删除进回收站)")
        for r in results:
            for p in sorted(r["plan"], key=lambda x: -(x.get("age_days") or 0))[:40]:
                print(f"  {str(p.get('age_days')):>4}天 {p.get('date','')} "
                      f"[{p['home']:18s}] {p['name'][:56]}")
        return 0
    if not results:
        return 0

    deleted = errors = 0
    for r in results:
        items = r["plan"]
        if not items:
            continue
        #: ⚠️ 凭据必须用**扫描时那一份**(`cookies`),不能再走 `refs_for` ——
        #: 它会滤掉停用号,`--include-disabled` 扫出来的计划在这里就执行不掉了。
        ck = cookies.get(r["account"])
        if not ck:
            print(f"  {r['account']}:没凭据,跳过")
            continue
        qt = QuarkTransfer(ck)
        for i in range(0, len(items), 50):
            chunk = items[i:i + 50]
            try:
                res = qt.delete_files([c["fid"] for c in chunk], to_recycle=True)
                n = int((res or {}).get("count") or 0)
                if (res or {}).get("ok"):
                    deleted += n
                    print(f"  {r['account']}:已删 {n} 个目录(进回收站)", flush=True)
                else:
                    errors += 1
                    print(f"  {r['account']}:这批失败 {str((res or {}).get('message'))[:80]}",
                          flush=True)
            except Exception as exc:                # noqa: BLE001 - 单批失败不中断
                errors += 1
                print(f"  {r['account']}:这批异常 {type(exc).__name__}:{str(exc)[:70]}",
                      flush=True)
    print(f"\n实际删除 {deleted} 个目录" + (f",失败 {errors} 批" if errors else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
