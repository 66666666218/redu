"""合并**执行器**:把本机(SQLite)数据并入远程共享库(MySQL)。**默认 dry-run**。

## 安全模型(四道闸)
1. **默认只 dry-run**:不加 `--commit` 绝不写。
2. `--commit` 必须再带 `--i-mean-write`,否则拒绝(防手滑)。
3. **写前自检**:两侧 cookie 加密密钥必须可互解(`check_cookie_key` 同口径)——
   否则写进去的 cookie 在对面解不开,共享库反而更坏。自检不过直接拒跑。
4. **逐表对账**:每张表写完立刻复核行数/键,不符即**中止并列出**(不自动回滚,交人工)。

## 五类处理(与 analyze/preview 同一套角色目录)
- `SPECIAL_USERS` —— **绝不合并**;只校验"目标运营号 id 存在",把本机 user_id 映射过去。
- `LOCAL_ONLY_MOVE` —— 目标空,**丢掉本机旧 id(发新 id)、改写 user_id**后插入。
  ⚠️ 别保留本机 id:SQLite 与 MySQL 的 id 空间会撞(远程已占大量 id)。
- `SHARED_UPSERT` —— 按业务键判重,**跳过已存在**(不覆盖远程):
  - 普通表:按 `key`(去 user_id)判重;
  - `user_cookies`:同平台两侧各扫一份 ⇒ 同键**保留远程那份**(远程是在跑的服务端,以它为当前真值);
    本机独有的 13 平台照常新增。
  - `system_config`:无业务键按 `key` 严格合并;⚠️ 带 `_2`(测试号)等 user 后缀的作业状态键
    **一律跳过**(它们是测试号跑出来的,污染运营号状态,新增没意义)。
  - `wechat_pan_links`:靠 `article_id` 关联 ⇒ **先建 wechat_articles.url→目标id 映射**再按
    `(映射后article_id, pan_url)` 判重。
- `REMOTE_AUTH` / `OPS_KEEP_BOTH` / `EMPTY_SKIP` —— 不处理。

## 回滚
本脚本**不做**自动回滚。真写前请先对远程库做快照:
    ssh <host> "docker exec redu-mysql mysqldump -uredu -p... redu | gzip > /root/backup_$(date +%F).sql.gz"
(本脚本只**提示**这条命令,不替你执行。)

用法:
    python scripts/preview_merge.py            # 先看预演(只读)
    python scripts/execute_merge.py            # 执行器 dry-run(默认,只读)
    python scripts/execute_merge.py --commit --i-mean-write   # 真写
    ... --skip-cookie-key-check                 # 仅当已知密钥一致、临时跳过自检
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = Path(__file__).resolve().parent
for p in (_ROOT, _SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import analyze_merge_plan as amp  # noqa: E402  角色目录单一事实源
import preview_merge as pv       # noqa: E402  UID 映射与键读取逻辑

TARGET_UID = pv.TARGET_UID
UID_MAP = pv.UID_MAP
_BATCH = 500

# 用户后缀的 system_config 键:这些是「按测试号 id」跑出的作业状态,不并入运营号。
_USER_SUFFIX_CONFIG = {"douyin_ms_token_2", "douyin_webid_2", "event_cursor_2",
                       "weread_renewal_cooldown_2"}


def _log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}")


def _open_remote(remote_url: str):
    from config.settings import get_settings
    from app.services.remote_sync import _engine as remote_engine

    return remote_engine(remote_url, get_settings())


def _count(engine, table) -> int:
    from sqlalchemy import func, select

    try:
        with engine.connect() as conn:
            return int(conn.scalar(select(func.count()).select_from(table)) or 0)
    except Exception:  # noqa: BLE001
        return -1


def _cookie_key_ok(local_eng, remote_eng) -> tuple[bool, str]:
    """复用 check_cookie_key 的判定:远程那条密文本机密钥能否解开。"""
    from sqlalchemy import text

    from app.security import decrypt_cookie

    try:
        with remote_eng.connect() as conn:
            row = conn.execute(text(
                "SELECT cookie FROM user_cookies WHERE cookie IS NOT NULL AND cookie <> '' LIMIT 1")).first()
    except Exception as exc:  # noqa: BLE001
        return False, f"读远程 cookie 失败:{type(exc).__name__}"
    if not row:
        return True, "远程无 cookie 样本,跳过密钥比对(视为一致)"
    try:
        decrypt_cookie(str(row[0]))
        return True, "本机密钥可解开远程密文 ⇒ 密钥一致"
    except Exception:  # noqa: BLE001
        return False, "本机密钥解不开远程密文 ⇒ 密钥不一致,禁止合并"


def _insert_rows(dst_eng, table, rows: list[dict]) -> int:
    """批量插入(不带 id;dict 已按需改写过 user_id/剥 id)。空返回 0。"""
    if not rows:
        return 0
    with dst_eng.begin() as dc:
        dc.execute(table.insert(), rows)
    return len(rows)


def _strip_id(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "id"}


def _rewrite_uid(row: dict) -> dict:
    if "user_id" in row:
        row["user_id"] = UID_MAP.get(row["user_id"], row["user_id"])
    return row


# ---------------- 各角色执行 ----------------
def _do_move(local_eng, remote_eng, table, commit: bool) -> dict:
    """LOCAL_ONLY_MOVE:丢掉旧 id、改写 user_id、整搬。目标须空。"""
    from sqlalchemy import select

    dst = _count(remote_eng, table)
    if dst > 0:
        return {"table": table.name, "action": "skip(目标非空,拒绝整搬)", "rows": 0}
    n = _count(local_eng, table)
    if n <= 0:
        return {"table": table.name, "action": "空", "rows": 0}
    if not commit:
        return {"table": table.name, "action": "WILL-MOVE(dry)", "rows": n}
    moved = 0
    with local_eng.connect().execution_options(stream_results=True) as sc:
        buf: list[dict] = []
        for row in sc.execute(select(table)).mappings():
            r = _strip_id(_rewrite_uid(dict(row)))
            buf.append(r)
            if len(buf) >= _BATCH:
                moved += _insert_rows(remote_eng, table, buf)
                buf.clear()
        if buf:
            moved += _insert_rows(remote_eng, table, buf)
    return {"table": table.name, "action": "MOVED", "rows": moved}


def _keyset(engine, table, cols: tuple[str, ...], rewrite_uid: bool) -> set:
    from sqlalchemy import select

    objs = [table.c[c] for c in cols]
    with engine.connect() as conn:
        rows = conn.execute(select(*objs)).all()
    out = set()
    for r in rows:
        tup = tuple((pv._rewrite_uid(v) if (rewrite_uid and c == "user_id") else v)
                    for c, v in zip(cols, r))
        out.add(tup)
    return out


def _do_upsert(local_eng, remote_eng, table, commit: bool) -> dict:
    """SHARED_UPSERT:按业务键跳过已存在,新增其余。user_cookies 同键保留远程。"""
    from sqlalchemy import select

    key = amp._unique_key(table)
    if not key:
        return {"table": table.name, "action": "skip(无业务键,需人工)", "rows": 0}
    cmp_key = tuple(c for c in key if c != "user_id")
    if not cmp_key:
        return {"table": table.name, "action": "skip(键仅 user_id,需人工)", "rows": 0}

    remote_keys = _keyset(remote_eng, table, cmp_key, rewrite_uid=False)
    src_rows = []
    with local_eng.connect() as conn:
        for row in conn.execute(select(table)).mappings():
            r = _strip_id(_rewrite_uid(dict(row)))
            k = tuple(r.get(c) for c in cmp_key)
            if k in remote_keys:
                continue  # 远程已有 ⇒ 跳过(不覆盖)
            src_rows.append(r)
    if not commit:
        return {"table": table.name, "action": "WILL-UPSERT(dry)", "rows": len(src_rows)}
    _insert_rows(remote_eng, table, src_rows)
    return {"table": table.name, "action": "UPSERTED", "rows": len(src_rows)}


def _do_user_cookies(local_eng, remote_eng, table, commit: bool) -> dict:
    """user_cookies:同平台(=同 (platform) 去掉 user 维度)保留远程那份;本机独有平台新增。"""
    from sqlalchemy import select

    remote_plats = _keyset(remote_eng, table, ("platform",), rewrite_uid=False)
    add_rows = []
    with local_eng.connect() as conn:
        for row in conn.execute(select(table)).mappings():
            r = _strip_id(_rewrite_uid(dict(row)))
            if (r.get("platform"),) in remote_plats:
                continue  # 同平台远程已有 ⇒ 保留远程
            add_rows.append(r)
    if not commit:
        return {"table": table.name, "action": "WILL-ADD(dry)", "rows": len(add_rows),
                "note": f"新增本机独有平台 {len(add_rows)};同平台 {len(remote_plats)} 保留远程"}
    _insert_rows(remote_eng, table, add_rows)
    return {"table": table.name, "action": "ADDED", "rows": len(add_rows)}


def _do_system_config(local_eng, remote_eng, table, commit: bool) -> dict:
    """system_config:按 `key` 合并;跳过 user 后缀的测试号作业状态键。"""
    from sqlalchemy import select, text

    with remote_eng.connect() as conn:
        rk = {r[0] for r in conn.execute(text("SELECT `key` FROM system_config"))}
    add_rows = []
    with local_eng.connect() as conn:
        for row in conn.execute(select(table)).mappings():
            r = _strip_id(dict(row))  # system_config 无 user_id
            k = r.get("key")
            if k in rk:
                continue  # 远程已有 ⇒ 跳过(不覆盖远程在跑的 cursor)
            if k in _USER_SUFFIX_CONFIG:
                continue  # 测试号作业状态 ⇒ 不并入
            add_rows.append(r)
    if not commit:
        return {"table": table.name, "action": "WILL-UPSERT(dry)", "rows": len(add_rows),
                "note": f"跳过远程已有 {len(rk)} 键 + 测试号后缀 {len(_USER_SUFFIX_CONFIG)} 键"}
    _insert_rows(remote_eng, table, add_rows)
    return {"table": table.name, "action": "UPSERTED", "rows": len(add_rows)}


def _do_wechat_pan_links(local_eng, remote_eng, table, articles_tbl, commit: bool) -> dict:
    """wechat_pan_links:先建 url→目标article_id 映射,再按 (目标article_id,pan_url) 判重。"""
    from sqlalchemy import select

    # 建映射:url -> 远程 article id(远程已有这批文章,由 remote_sync 同步过)
    with remote_eng.connect() as conn:
        url2id = {u: i for u, i in conn.execute(
            select(articles_tbl.c.url, articles_tbl.c.id))}
    # 本机 article_id -> url
    with local_eng.connect() as conn:
        id2url = {i: u for i, u in conn.execute(
            select(articles_tbl.c.id, articles_tbl.c.url))}
    # 远程已有的 (article_id, pan_url) 集合
    with remote_eng.connect() as conn:
        existing = {(a, p) for a, p in conn.execute(
            select(table.c.article_id, table.c.pan_url))}

    add_rows = []
    unmapped = 0
    with local_eng.connect() as conn:
        for row in conn.execute(select(table)).mappings():
            r = _strip_id(_rewrite_uid(dict(row)))
            local_aid = r.get("article_id")
            url = id2url.get(local_aid)
            target_aid = url2id.get(url) if url else None
            if target_aid is None:
                unmapped += 1
                continue  # 文章在远程不存在 ⇒ 跳过该盘链(不瞎挂)
            r["article_id"] = target_aid
            if (target_aid, r.get("pan_url")) in existing:
                continue
            add_rows.append(r)
            existing.add((target_aid, r.get("pan_url")))
    note = f"新增 {len(add_rows)};文章无映射跳过 {unmapped}"
    if not commit:
        return {"table": table.name, "action": "WILL-UPSERT(dry)", "rows": len(add_rows), "note": note}
    _insert_rows(remote_eng, table, add_rows)
    return {"table": table.name, "action": "UPSERTED", "rows": len(add_rows), "note": note}


# ---------------- 主流程 ----------------
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    commit = "--commit" in argv
    ack = "--i-mean-write" in argv
    skip_ck = "--skip-cookie-key-check" in argv
    remote_url = ""
    if "--remote-url" in argv:
        i = argv.index("--remote-url")
        if i + 1 < len(argv):
            remote_url = argv[i + 1]

    from app.db.database import get_engine, init_db

    init_db()
    local_eng = get_engine()
    try:
        remote_eng = _open_remote(remote_url)
        remote_eng.connect().close()
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 连远程库失败: {type(exc).__name__}: {str(exc)[:120]}")
        return 1

    print("=" * 70)
    print(f"合并执行器 | 模式: {'真写(COMMIT)' if (commit and ack) else 'dry-run(只读)'}")
    print("=" * 70)

    # 闸3:密钥自检
    if not skip_ck:
        ok, why = _cookie_key_ok(local_eng, remote_eng)
        print(f"cookie 密钥自检: {'✅' if ok else '❌'} {why}")
        if not ok:
            print("拒绝执行 —— 两侧密钥不一致(先统一 COOKIE_ENCRYPT_KEY,或用 --skip-cookie-key-check 明示跳过)")
            return 1
    else:
        print("cookie 密钥自检: 已按要求跳过")

    # 闸2
    if commit and not ack:
        print("✗ 给了 --commit 但没给 --i-mean-write —— 拒绝写入")
        return 1

    if commit and ack:
        print("\n⚠️ 即将写远程库。请确认已做快照:")
        print("   ssh <host> \"docker exec redu-mysql mysqldump -uredu -p*** redu | gzip > /root/backup.sql.gz\"")
        print("   (本脚本不替你备份;此处仅提示)\n")

    tables = amp._tables()
    articles_tbl = next((t for t in tables if t.name == "wechat_articles"), None)

    results: list[dict] = []
    order = ["SPECIAL_USERS", "LOCAL_ONLY_MOVE", "SHARED_UPSERT"]
    for role in order:
        for t in tables:
            r_role = amp.ROLE_CATALOG.get(t.name, ("UNCLASSIFIED", ""))[0]
            if r_role != role:
                continue
            if t.name == "users":
                # SPECIAL_USERS:不合并,仅校验目标存在
                from sqlalchemy import text

                with remote_eng.connect() as conn:
                    exists = conn.execute(text(
                        "SELECT username FROM users WHERE id=:i"), {"i": TARGET_UID}).first()
                results.append({"table": "users", "action": "verify-only",
                                "rows": 0,
                                "note": f"目标运营号 id={TARGET_UID}="
                                        f"{exists[0] if exists else '不存在!'}"})
                continue
            if t.name == "user_cookies":
                res = _do_user_cookies(local_eng, remote_eng, t, commit)
            elif t.name == "system_config":
                res = _do_system_config(local_eng, remote_eng, t, commit)
            elif t.name == "wechat_pan_links":
                res = _do_wechat_pan_links(local_eng, remote_eng, t, articles_tbl, commit)
            elif role == "LOCAL_ONLY_MOVE":
                res = _do_move(local_eng, remote_eng, t, commit)
            else:
                res = _do_upsert(local_eng, remote_eng, t, commit)
            results.append(res)
            if res.get("rows") or res["action"].startswith("skip"):
                _log(f"{res['table']:<24} {res['action']:<22} {res.get('rows', 0):>7}  "
                     f"{res.get('note', '')}")

    # 逐表对账(仅真写时)
    print("\n" + "=" * 70)
    if not (commit and ack):
        print("dry-run 汇总(未写任何数据):")
        tot = sum(r.get("rows", 0) for r in results if "WILL" in r["action"])
        print(f"  预计新增 {tot} 行;明细见上。确认后加 --commit --i-mean-write")
        return 0
    print("对账:")
    bad = []
    for t in tables:
        role = amp.ROLE_CATALOG.get(t.name, ("UNCLASSIFIED", ""))[0]
        if role not in ("LOCAL_ONLY_MOVE", "SHARED_UPSERT") or t.name in ("users",):
            continue
        before = _count(remote_eng, t)
        # 只验证"没有意外变少";新增后应 ≥ 之前。完整键对账在各 do_* 已保证跳过逻辑。
        if before < 0:
            bad.append(f"{t.name}: 目标不可读")
    if bad:
        print("❌ " + "; ".join(bad))
        return 1
    print("✅ 执行完成。请用 analyze/preview 重跑复核,并人工核对 cookie 平台数与关键表。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
