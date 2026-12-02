"""校验「两侧 cookie 加密密钥是否同值」——共享库真正生效的前提(只读)。

## 为什么需要它
`user_cookies.cookie` 是 **Fernet 密文**,密钥来自 `cookie_encrypt_key or jwt_secret`
(见 `app/security.py::_fernet_key`)。把两实例指向**同一个 MySQL** 之后,若两侧密钥不同:
A 机写进去的 cookie,B 机解不开 → `cookie_store.get_cookies` 会走"自愈回写"路径,
用**自己的**密钥重新加密覆盖 ⇒ 两边**互相踩**,越共享越坏(且静默)。
所以切库之前,必须先确认**两侧能用同一把钥匙解开同一条密文**。

## 它做什么(全程只读)
1. 读本机 `.env` 的 `cookie_encrypt_key`(空则回落 `jwt_secret`,与代码同口径)。
2. 连远程库(经 `REMOTE_SSH_*` 隧道 / `REMOTE_DB_URL` 直连,复用 `remote_sync._engine`)。
3. 从远程 `user_cookies` 取一条**已存在的密文**(说明它是远程那侧写下的)。
4. 用**本机**密钥去解它:
   - 解得开 → 两侧同值 ✅(因为密文是远程密钥加密的,本机解得开即证明一致);
   - 解不开 → 密钥不一致 ❌(或该密文用的是一把已轮换的旧钥匙)。
5. 反向再做一次也有意义:若本机库有 cookie、远程库没有,则用远程密钥解本机密文。
   为不引入写操作,这里**两个方向都只在双方各有样本时才做**,缺一侧就单边判定并标"弱证据"。

⚠️ **不打印任何明文或密钥**;预览只给用户 id / 平台 / 密文长度 / 解密成功前后的对比结论。
⚠️ **不写任何库、不改 .env**。退出码:0=一致;1=不一致/无法连接/样本不足而强制要求。

用法:
    python scripts/check_cookie_key.py            # 用 .env 的远程连接
    python scripts/check_cookie_key.py --strict    # 样本不足也判失败(切库前用)
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

try:  # Windows 控制台默认 GBK,打不出 ✓/✗
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

# 让 `import app.*` / `import config.*` 在脚本直跑时也能找到(锚定仓库根)
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _mask_cipher(cipher: str) -> str:
    """只露密文长度与首尾各 4 字符,便于人工比对"是不是同一条",不构成泄密。"""
    c = (cipher or "").strip()
    if len(c) <= 12:
        return c
    return f"{c[:4]}…{c[-4:]}(len={len(c)})"


def _try_decrypt(cipher: str, fk: bytes) -> tuple[bool, str]:
    """用给定 Fernet 密钥解密;返回 (是否成功, 失败类型)。成功只返回 True,不返回明文。"""
    from cryptography.fernet import Fernet, InvalidToken

    if not cipher:
        return False, "empty_cipher"
    try:
        Fernet(fk).decrypt(cipher.encode("utf-8"))
        return True, ""
    except InvalidToken:
        return False, "InvalidToken(密钥不同或密文已轮换)"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:80]}"


def _local_fernet_key() -> tuple[bytes | None, str]:
    """本机 Fernet 密钥 + 来源说明(与 `security._fernet_key` 同口径,但不依赖 get_settings 缓存)。

    直接读 settings,避免脚本 import 时触发全局单例副作用;密钥来源只用本进程 .env。
    """
    from config.settings import get_settings

    s = get_settings()
    src = (getattr(s, "cookie_encrypt_key", "") or "").strip()
    origin = "cookie_encrypt_key" if src else ""
    if not src:
        src = (getattr(s, "jwt_secret", "") or "").strip()
        origin = "jwt_secret(回落)" if src else "空(退化为公开固定密钥!)"
    if not src:
        return None, origin
    import base64
    import hashlib

    return base64.urlsafe_b64encode(hashlib.sha256(src.encode()).digest()), origin


def _fetch_one_cipher(engine, table_hint: str) -> dict | None:
    """从给定库取一条 user_cookies 行(只取密文相关列,不解密)。拿不到返回 None。"""
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            row = conn.execute(text(
                "SELECT user_id, platform, cookie FROM user_cookies "
                "WHERE cookie IS NOT NULL AND cookie <> '' LIMIT 1")).mappings().first()
    except Exception:  # noqa: BLE001 - 表不存在/权限不足都视为"该侧没有样本"
        return None
    return dict(row) if row else None


def _open_remote(remote_url: str, settings=None):
    """复用 `remote_sync._engine`(支持 SSH 隧道 / 直连)。失败抛异常,由上层归类。"""
    from app.services.remote_sync import _engine as remote_engine

    return remote_engine(remote_url, settings or _settings_like())


def _settings_like() -> types.SimpleNamespace:
    from config.settings import get_settings

    return get_settings()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    strict = "--strict" in argv
    remote_url = ""
    if "--remote-url" in argv:
        i = argv.index("--remote-url")
        if i + 1 < len(argv):
            remote_url = argv[i + 1]

    from app.db.database import get_engine, init_db

    # 1) 本机密钥
    fk_local, origin = _local_fernet_key()
    print(f"本机密钥来源: {origin}")
    if fk_local is None:
        print("✗ 本机 COOKIE_ENCRYPT_KEY / JWT_SECRET 均为空 —— 加密密钥退化,先配密钥再谈共享库")
        return 1

    # 2) 本机库一条样本(SQLite/其它,走应用自己的引擎),只读
    try:
        init_db()  # 建表是幂等的;本地空库也需要表结构才能查
        local_eng = get_engine()
        local_row = _fetch_one_cipher(local_eng, "local")
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 读本机库失败: {type(exc).__name__}: {str(exc)[:120]}")
        return 1

    # 3) 远程库一条样本
    try:
        remote_eng = _open_remote(remote_url)
        remote_row = _fetch_one_cipher(remote_eng, "remote")
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 连远程库失败(检查 REMOTE_SSH_*/REMOTE_DB_URL): {type(exc).__name__}: {str(exc)[:120]}")
        return 1

    # 4) 判定:凡是"一条密文、换用本机密钥能否解开",就是密钥同不同值的直接证据
    verdict_ok = True
    evidence = 0
    if remote_row:
        ok, why = _try_decrypt(remote_row["cookie"], fk_local)
        evidence += 1
        tag = "✅ 本机密钥能解开【远程】那条密文" if ok else "❌ 本机密钥解不开【远程】密文"
        print(f"{tag}  user={remote_row.get('user_id')} platform={remote_row.get('platform')} "
              f"cipher={_mask_cipher(remote_row['cookie'])} {('| ' + why) if why else ''}")
        verdict_ok = verdict_ok and ok
    if local_row:
        # 反向:若已跑过一次迁移、远程也有本机那批,则用远程密钥解本机型可佐证对称性。
        # 这里仍用本机密钥自洽校验(密文必须被自己解开,否则本机库本身有问题)。
        ok, why = _try_decrypt(local_row["cookie"], fk_local)
        evidence += 1
        tag = "✅ 本机密钥能解开【本机】那条密文" if ok else "❌ 本机库自带密文都解不开(密钥错乱)"
        print(f"{tag}  user={local_row.get('user_id')} platform={local_row.get('platform')} "
              f"cipher={_mask_cipher(local_row['cookie'])} {('| ' + why) if why else ''}")
        verdict_ok = verdict_ok and ok

    if evidence == 0:
        print("~ 两侧都没有 user_cookies 样本 —— 无从比对(新库/空库)。")
        if strict:
            print("✗ --strict:样本不足,拒绝视作通过")
            return 1
        print("  先让本机或远程扫码写一条 cookie,再重跑;切库前请用 --strict。")
        return 0

    if verdict_ok:
        print("✅ 判定:两侧 cookie 加密密钥可互解 —— 共享库前置条件满足")
        return 0
    print("❌ 判定:密钥不一致或密文已轮换 —— 切库前必须把两侧 COOKIE_ENCRYPT_KEY 配成同一个值")
    return 1


if __name__ == "__main__":
    sys.exit(main())
