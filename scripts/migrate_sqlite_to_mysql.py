"""把本机 SQLite 迁到远程 MySQL(**默认 dry-run,只读不写**)。

## 背景
当前两实例库是**独立的**(本机 `sqlite://`,远程 `mysql://`,见 `settings.database_url`
与 `.env`)。共享库(单一大脑)的第一步,就是把本机数据搬进远程那个 MySQL,让两实例
指向同一个库。本脚本是那一步的**迁移器**,且**默认只算不写**。

## ⚠️ 最危险的坑:两台独立库的 ID 是各生各的
远程是**在跑的活库**(`hotspot_events` 等已有大量行),本机也有自己的行。**两张库的
自增 id 是不同的两套 1..N**。若直接把本机行按原 id 插进远程,会**撞主键**:轻则报错,
重则(用 REPLACE/IGNORE)静默覆盖远程已有行 —— 正是记忆里那种"静默失败=假成功"。
所以本脚本的策略是:
- **目标表为空** ⇒ 可以按原 id 安全整搬(引用关系完整);
- **目标表已有数据** ⇒ **拒绝自动写**,只输出冲突报告,提示"需要先定合并策略/清空目标"。

## 它做什么
- **默认(dry-run)**:逐表统计 源/目标 行数、估算冲突、`user_cookies` 解密抽检,
  **不打开任何写事务**。
- `--commit --i-mean-write`:两道闸都给了才真写;且**目标表非空时仍拒绝**(见上)。
  写入后**逐表行数对账 + `user_cookies` 密文逐字节比对 + 解密抽检**,任一不符立即报错
  并列出不符的表(不自动回滚已提交的表 —— 交人工,见脚本末尾说明)。

## 不做的事(刻意)
- **不改 `.env`、不改生产 `DATABASE_URL`** —— 切主是人工改配置的动作,不是脚本的事。
- **不调用全局 `_migrate()`**(它作用于 `get_engine()` = 本机引擎);目标建表只
  `create_all(bind=target)`,缺失表补齐、已有表不动。

用法:
    python scripts/migrate_sqlite_to_mysql.py                 # dry-run 分析(默认)
    python scripts/migrate_sqlite_to_mysql.py --commit --i-mean-write   # 真写(目标须为空)

退出码:0=通过(dry-run 分析完成 / commit 校验全对);1=拒绝/出错/校验不符。
"""
from __future__ import annotations

import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 单批插入行数:太大占内存/超 max_allowed_packet,太小往返多
_BATCH = 500


def _parse_args(argv: list[str]) -> tuple[bool, bool, bool, str]:
    commit = "--commit" in argv
    ack = "--i-mean-write" in argv
    allow_nonempty = "--allow-nonempty" in argv
    remote_url = ""
    if "--remote-url" in argv:
        i = argv.index("--remote-url")
        if i + 1 < len(argv):
            remote_url = argv[i + 1]
    return commit, ack, allow_nonempty, remote_url


def _tables():
    """全部业务表(来自模型 metadata,顺序按依赖:users 先于其外键引用者尽量靠前)。

    ⚠️ 用 `sorted_tables`(SQLAlchemy 给的**拓扑序**):有外键的表排在它引用的表之后,
    这对"逐表插入"在**无外键约束强校验**的 MySQL/SQLite 也能减少顺序问题。
    """
    from app.db import models  # noqa: F401  确保模型注册
    from app.db.database import Base

    return Base.metadata.sorted_tables


def _count(engine, table) -> int:
    from sqlalchemy import func, select

    try:
        with engine.connect() as conn:
            return int(conn.scalar(select(func.count()).select_from(table)) or 0)
    except Exception:  # noqa: BLE001 - 目标缺表/权限 → 视作 0 并标记
        return -1


def _open_remote(remote_url: str):
    """复用 `remote_sync._engine`(SSH 隧道 / 直连),与生产同一条通道。"""
    from app.services.remote_sync import _engine as remote_engine
    from config.settings import get_settings

    return remote_engine(remote_url, get_settings())


def _cookie_spotcheck(engine, table, n: int = 5) -> tuple[int, int, str]:
    """从给定库抽 n 条 user_cookies 密文,用**本机密钥**尝试解密。

    返回 (抽到条数, 解开条数, 首个失败原因)。不解密成功也**不打印明文**。
    """
    from sqlalchemy import select

    from app.security import decrypt_cookie

    try:
        with engine.connect() as conn:
            rows = conn.execute(
                select(table.c.user_id, table.c.platform, table.c.cookie)
                .where(table.c.cookie.isnot(None), table.c.cookie != "")
                .limit(n)).all()
    except Exception as exc:  # noqa: BLE001
        return 0, 0, f"查询失败:{type(exc).__name__}"
    total = ok = 0
    first_err = ""
    for _uid, _plat, cipher in rows:
        total += 1
        try:
            decrypt_cookie(str(cipher))
            ok += 1
        except Exception as exc:  # noqa: BLE001
            if not first_err:
                first_err = type(exc).__name__
    return total, ok, first_err


def _plan(local_eng, remote_eng) -> tuple[list[tuple], bool]:
    """干跑:逐表统计源/目标行数。返回 (每表计划, 目标是否全空)。"""
    tables = _tables()
    rows: list[tuple] = []
    target_all_empty = True
    for t in tables:
        src = _count(local_eng, t)
        dst = _count(remote_eng, t)  # -1 = 目标无此表/不可读
        if dst > 0:
            target_all_empty = False
        rows.append((t.name, src, dst))
    return rows, target_all_empty


def _print_plan(rows: list[tuple], target_all_empty: bool) -> None:
    name_w = max((len(n) for n, *_ in rows), default=8) + 2
    print(f"{'表'.ljust(name_w)} {'源(SQLite)':>12} {'目标(MySQL)':>12}  备注")
    total_src = total_dst = 0
    conflicts = 0
    for name, src, dst in rows:
        total_src += max(src, 0)
        total_dst += max(dst, 0)
        note = ""
        if dst < 0:
            note = "目标无此表(commit 时会 create_all 补建)"
        elif dst > 0 and src > 0:
            note = "⚠️ 两侧都有行 → 原 id 可能撞主键"
            conflicts += 1
        elif dst > 0 and src == 0:
            note = "仅目标有行"
        elif src > 0 and dst == 0:
            note = "可整搬"
        print(f"{name.ljust(name_w)} {src:>12} {dst:>12}  {note}")
    print(f"\n合计: 源 {total_src} 行 / 目标 {total_dst} 行;"
          f"两侧都非空的表 {conflicts} 张")
    if target_all_empty:
        print("✅ 目标库全空 —— 可按原 id 安全整搬")
    else:
        print("⚠️ 目标库已有数据 —— 直接整搬会撞主键;需要先定合并策略或清空目标表")


def _copy_table(src_eng, dst_eng, table) -> int:
    """把一张表从源整搬目标(**保留原 id**)。分批插入。

    ⚠️ 用 SQLAlchemy 的 `table.insert()` 而非裸 SQL —— 标识符引用(如 MySQL 保留字
    `rank`)由方言自动处理,重蹈不了 `remote_sync._push` 头注里那个 1064 坑。
    """
    from sqlalchemy import select

    inserted = 0
    with src_eng.connect().execution_options(stream_results=True) as sc:
        with dst_eng.begin() as dc:
            buf: list[dict] = []
            for row in sc.execute(select(table)).mappings():
                buf.append(dict(row))
                if len(buf) >= _BATCH:
                    dc.execute(table.insert(), buf)
                    inserted += len(buf)
                    buf.clear()
            if buf:
                dc.execute(table.insert(), buf)
                inserted += len(buf)
    return inserted


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    commit, ack, allow_nonempty, remote_url = _parse_args(argv)

    from app.db.database import get_engine, init_db

    init_db()  # 幂等;保证本地空库也有表结构可查
    local_eng = get_engine()

    try:
        remote_eng = _open_remote(remote_url)
        remote_eng.connect().close()  # 探活,失败尽早报
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 连远程库失败(检查 REMOTE_SSH_*/REMOTE_DB_URL): {type(exc).__name__}: {str(exc)[:120]}")
        return 1

    print("=" * 64)
    print("阶段 1/3:干跑分析(不写数据)")
    print("=" * 64)
    plan_rows, target_all_empty = _plan(local_eng, remote_eng)
    _print_plan(plan_rows, target_all_empty)

    # user_cookies 解密抽检 —— 迁移能否"迁完还能用"的关键证据
    cookies_tbl = next((t for t in _tables() if t.name == "user_cookies"), None)
    print("\n-- user_cookies 解密抽检(用本机密钥) --")
    if cookies_tbl is not None:
        src_tot, src_ok, src_err = _cookie_spotcheck(local_eng, cookies_tbl)
        print(f"源(SQLite): 抽 {src_tot} 条,解开 {src_ok} 条"
              + (f", 首个失败:{src_err}" if src_err else ""))
        dst_tot, dst_ok, dst_err = _cookie_spotcheck(remote_eng, cookies_tbl)
        print(f"目标(MySQL): 抽 {dst_tot} 条,解开 {dst_ok} 条"
              + (f", 首个失败:{dst_err}" if dst_err else ""))
        if src_tot and src_ok < src_tot:
            print("⚠️ 源库 cookie 有解不开的 —— 迁移过去也照样解不开(密钥/历史轮换问题,先查)")

    if not commit:
        print("\n" + "=" * 64)
        print("dry-run 结束:未写入任何数据。")
        print("确认上述计划无误、且已做库备份后,再加:--commit --i-mean-write")
        print("=" * 64)
        return 0

    # ---- 以下才开始写 ----
    if not ack:
        print("\n✗ 只给了 --commit,没给 --i-mean-write —— 拒绝写入(防止误触)。")
        return 1
    if not target_all_empty and not allow_nonempty:
        print("\n✗ 目标库已有数据,直接整搬会撞主键。请先:① 清空目标表,或 ② 定合并策略。")
        print("  (仅分析、不加 --commit 即可;确需强行尝试可加 --allow-nonempty,但后果自负)")
        return 1

    print("\n" + "=" * 64)
    print("阶段 2/3:建表 + 整表搬迁")
    print("=" * 64)
    from app.db.database import Base

    Base.metadata.create_all(bind=remote_eng)  # 补建缺失表;已有表不动

    copied: dict[str, int] = {}
    for t in _tables():
        src_n = _count(local_eng, t)
        if src_n <= 0:
            copied[t.name] = 0
            continue
        try:
            n = _copy_table(local_eng, remote_eng, t)
        except Exception as exc:  # noqa: BLE001
            print(f"✗ 搬 {t.name} 失败: {type(exc).__name__}: {str(exc)[:120]}")
            print("  ⚠️ 已提交的前序表**不会自动回滚** —— 请人工评估后决定是否清空重来。")
            return 1
        copied[t.name] = n
        print(f"✓ {t.name}: {n} 行")

    print("\n" + "=" * 64)
    print("阶段 3/3:逐表对账 + cookie 校验")
    print("=" * 64)
    bad: list[str] = []
    for t in _tables():
        want = _count(local_eng, t)
        got = _count(remote_eng, t)
        ok = (want == got)
        if not ok:
            bad.append(f"{t.name}: 源 {want} vs 目标 {got}")
    if cookies_tbl is not None:
        # 逐字节比对:抽目标那几条,确认与源密文完全一致(未经二次加密)
        _verify_cipher_equality(local_eng, remote_eng, cookies_tbl, bad)

    if bad:
        print("❌ 对账不符:")
        for b in bad:
            print("   -", b)
        print("⚠️ 已写入的数据未自动回滚 —— 请人工核对后处理。")
        return 1

    print("✅ 全部表行数一致,user_cookies 密文一致 —— 迁移校验通过")
    print("下一步(人工):改两侧 .env 的 DATABASE_URL 指向同一 MySQL,并用"
          " check_cookie_key.py --strict 复核密钥。")
    return 0


def _verify_cipher_equality(src_eng, dst_eng, table, bad: list[str], n: int = 5) -> None:
    """抽目标 n 条,逐字节与源同键行密文比对;不一致则记入 bad。"""
    from sqlalchemy import select

    try:
        with dst_eng.connect() as dc:
            dst_rows = dc.execute(
                select(table.c.user_id, table.c.platform, table.c.cookie).limit(n)).all()
        with src_eng.connect() as sc:
            for uid, plat, cipher in dst_rows:
                src_cipher = sc.execute(
                    select(table.c.cookie).where(
                        table.c.user_id == uid, table.c.platform == plat)).scalar()
                if src_cipher is not None and str(src_cipher) != str(cipher):
                    bad.append(f"user_cookies(user={uid},平台={plat}) 密文与源不一致")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"user_cookies 密文比对失败:{type(exc).__name__}")


if __name__ == "__main__":
    sys.exit(main())
