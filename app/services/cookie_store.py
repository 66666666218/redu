"""用户 Cookie 存取服务:每用户每平台存一个,加密入库。

采集时按用户取其 Cookie 注入采集器;数据按 user_id 隔离。
自愈:行存在但用当前密钥解不开(JWT_SECRET 缺失时期进程用随机临时密钥加密,
重启即全部失读,2026-09-13 实战踩坑)→ 用该平台的全局配置/Cookie 文件以当前
密钥回写,避免"静默坏到采集报未配置"。
"""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import UserCookie
from app.security import decrypt_cookie, encrypt_cookie
from app.utils import get_logger

logger = get_logger(__name__)

PLATFORMS = ("weibo", "baidu", "douyin", "goofish", "weread", "baidupan", "quark",
             # douhot(2026-11-06):**抖音热点宝是独立 OAuth 站点**(`douhot.douyin.com`),
             # 抖音档案里没有它的会话 ⇒ 拿 `douyin` 那枚打榜单接口一律 `code=8 用户未登录`。
             # 两者**必须分开存**:`douyin` 是抖音搜索在生产里用的,不能被热点宝覆盖。
             # 取法见 `scripts/douhot_login.py`。
             "douhot",
             "zhihu",   # zhihu:跨平台同类资源号发现用(2026-10-01,带登录 Cookie 即可搜)
             "bilibili",  # bilibili:同上(2026-10-02,**匿名也能搜**,配了 Cookie 风控更宽松)
             "xunlei",  # xunlei:迅雷网盘(2026-10-02,搜口令→转存→分享)
             # xiaohongshu(2026-10-07):**纯协议采集**要一枚完整 cookie。
             # ⚠️ 它必须从**浏览器档案解密导出**(`tools/xhs_export_cookie.py`)——
             # 手抄那份实测**丢了 `id_token`**,站点回 `-101 无登录信息`。
             # 也就是:**纯协议的是"采集",不是"登录"**(登录仍要浏览器一次)。
             "xiaohongshu",
             "weread_app")  # weread_app:**微信读书 App 侧**凭据 JSON({accessToken, vid},
                            # 2026-10-05)。与 `weread`(网页 cookie)**是两套独立鉴权** ——
                            # 网页那枚在 App 接口上回 -2012,反之亦然,别互相替代。
                            # 它是目前**唯一还能拿到精确阅读数**的路
                            # (网页 /web/mp/articles 已被账号级拦截 -2041)。取法见
                            # `scripts/weread_app_login.py`。

# 平台 → 兜底源:env 全局 Cookie / 本机 Cookie 文件(settings 属性名)。
# 网盘类(baidupan/quark)故意不在内:自愈会把运营者的全局凭据明文写进
# 普通用户的 UserCookie 行,等于把他的盘/余额划到别人名下;这类回退只发生在读取时
# (见 wechat_monitor._quark_cookie),且用户自己配了就用他自己的。
# ⚠️⚠️ **`douyin` 不许指向热点宝文件**(2026-12-08 实测事故):曾经写的是
#   `{"douyin": "douhot_cookie_file"}` —— 而 `run_douhot` 在缺 `douhot` 行时回落读
#   `douyin` 键,热点宝鉴权一失败,自愈就把文件里的**匿名热点宝 cookie** 写进
#   `douyin` 键 ⇒ 抖音搜索登录态(UIFID/sessionid)被覆盖成匿名 cookie ⇒ 之后每轮
#   搜索都回 2483。远端库的 `douyin` 行正是这么被写成 1836 字符的匿名 cookie 的。
#   搜索登录态**没有文件源**:坏了只能人工重导,宁可报"无兜底源"也不许拿别的平台
#   cookie 顶上去(两个站点是两套鉴权,见 PLATFORMS 里 douhot 的注释)。
_FILE_FALLBACKS = {"goofish": "goofish_cookie_file", "douhot": "douhot_cookie_file"}
_ENV_FALLBACKS = {"weibo": "weibo_cookie", "weread": "weread_cookie"}


def _fallback_plain(platform: str, settings: object | None = None) -> str:
    attr = _ENV_FALLBACKS.get(platform) or _FILE_FALLBACKS.get(platform)
    if not attr:
        return ""
    if settings is None:
        from config.settings import get_settings

        settings = get_settings()
    value = (getattr(settings, attr, "") or "").strip()
    if value and platform in _FILE_FALLBACKS:
        # 文件源:值是路径
        try:
            return Path(value).read_text("utf-8").strip()
        except OSError:
            return ""
    return value


def _mask(cookie: str) -> str:
    """返回前缀用于界面展示,不暴露完整密钥。

    只留 8 字符:wr_skey=xxxx 这类 Cookie 前 24 字符往往已覆盖有效凭据本体。
    """
    return cookie[:8] + "…" if len(cookie) > 8 else cookie


def get_cookie(db: Session, user_id: int, platform: str) -> str | None:
    """解密取某用户某平台 Cookie;未配置返回 None。"""
    row = db.scalar(select(UserCookie).where(UserCookie.user_id == user_id, UserCookie.platform == platform))
    if not row:
        return None
    try:
        return decrypt_cookie(row.cookie)
    except Exception:  # noqa: BLE001 - 解密失败视为未配置
        logger.warning("user=%s 平台=%s Cookie 用当前密钥无法解密(视为未配置)", user_id, platform)
        return None


def douhot_cookie(db: Session, user_id: int, settings: object | None = None) -> str:
    """**热点宝凭据的唯一读口**:`douhot` 行 → `douyin` 老库(只读) → `DOUHOT_COOKIE_FILE`。

    ★★ 2026-12-08 为什么要单独开这个函数(实测事故):`run_douhot` 在缺 `douhot` 行时
    回落读 `douyin` 键,而热点宝鉴权一失败,自愈就把**文件里的热点宝 cookie** 写回
    它读到的那个键 ⇒ `douyin`(抖音搜索登录态,含 `UIFID`)被换成匿名 cookie ⇒
    之后每轮搜索都回 2483「请先登录」。远端库的 `douyin` 行就是这么变成 1836 字符的。

    ⇒ 纪律:凡是要打热点宝接口的代码(`run_douhot`/`douhot_window`/实时拉榜 API),
    **只准从这里取凭据**;写回(文件自愈)**只准写 `douhot` 键**。
    `douyin` 那个老键只在本函数里被**读**,永远不会被本链写。

    行缺失 → 返回空串(与 `get_cookies` 同一条纪律:缺失=用户从未配置,不代填,
    否则会把运营者的凭据复制给所有用户);行坏了(解密失败)→ 用文件源兜底**一次**,
    与 `get_cookies` 的自愈口径一致,但这里**只读不写回**(写回点只有 `run_douhot`)。
    """
    if settings is None:
        from config.settings import get_settings

        settings = get_settings()
    for key in ("douhot", "douyin"):
        row = db.scalar(select(UserCookie).where(
            UserCookie.user_id == user_id, UserCookie.platform == key))
        if row is None:
            continue
        try:
            plain = (decrypt_cookie(row.cookie) or "").strip()
        except Exception:  # noqa: BLE001 - 坏行:文件源兜底只读(见 docstring)
            return _fallback_plain("douhot", settings)
        if plain:
            return plain
    return ""


def get_cookies(db: Session, user_id: int, settings: object | None = None) -> dict[str, str]:
    """取该用户全部(平台->明文 Cookie);行损坏时用全局/文件源自愈回写。

    只自愈"行存在但解不开"的行——行缺失=用户从未配置,不代填,避免多用户
    场景把同一份全局 Cookie 复制给所有用户。
    """
    if settings is None:
        from config.settings import get_settings
        settings = get_settings()
    rows = db.scalars(select(UserCookie).where(UserCookie.user_id == user_id)).all()
    out: dict[str, str] = {}
    for row in rows:
        try:
            out[row.platform] = decrypt_cookie(row.cookie)
            continue
        except Exception:  # noqa: BLE001 - 密钥轮换/临时密钥时期的坏行
            pass
        fb = _fallback_plain(row.platform, settings)
        if fb:
            set_cookie(db, user_id, row.platform, fb)  # 以当前密钥回写,自愈
            out[row.platform] = fb
            logger.warning("user=%s 平台=%s Cookie 旧密钥失效,已从全局/文件源自愈回写", user_id, row.platform)
        else:
            logger.warning("user=%s 平台=%s Cookie 旧密钥失效且无兜底源,请在界面重新粘贴", user_id, row.platform)
    return out


def set_cookie(db: Session, user_id: int, platform: str, cookie: str) -> UserCookie:
    """保存该用户某平台 Cookie(加密;已存在则更新)。"""
    # ★ **多账号**(2026-10-14):允许 `xunlei#2` 这种"平台#序号"形态 ——
    #   网盘账号池要存第二个账号的凭据(见 `pan_accounts`)。
    #   ⚠️ 校验的是**基础平台名**:别把 `xunlei#2` 当成新平台,那会让 `PLATFORMS` 失去意义。
    if platform.split("#", 1)[0] not in PLATFORMS:
        raise ValueError(f"不支持的平台:{platform}")
    row = db.scalar(select(UserCookie).where(UserCookie.user_id == user_id, UserCookie.platform == platform))
    if row is None:
        row = UserCookie(user_id=user_id, platform=platform, cookie=encrypt_cookie(cookie))
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            # 判空与写入非原子:多 worker 同一(用户,平台)首次并发保存会撞
            # UniqueConstraint → 500。回滚后改走"更新已存在行"。
            db.rollback()
            row = db.scalar(select(UserCookie).where(
                UserCookie.user_id == user_id, UserCookie.platform == platform))
            row.cookie = encrypt_cookie(cookie)
            db.commit()
    else:
        row.cookie = encrypt_cookie(cookie)
        db.commit()
    if platform == "weread":
        _reset_weread_renewal_cooldown(db, user_id)
    db.refresh(row)
    return row


def _reset_weread_renewal_cooldown(db: Session, user_id: int) -> None:
    """换微信读书 Cookie 即解除续期冷却(`weread_renewal_cooldown_{uid}`)。

    冷却是为"同一份废凭据反复撞 renewal 会延长风控"设的;用户刚粘新 Cookie,旧冷却
    对它不成立,而续期门排在 Cookie 解析**之前**(wechat_monitor._renewal_cooldown_until),
    不清就留下"新 Cookie 已就位但 2h 内不续期"的窗口。
    """
    from app.db.models import SystemConfig

    row = db.scalar(select(SystemConfig).where(
        SystemConfig.key == f"weread_renewal_cooldown_{user_id}"))
    if row:
        db.delete(row)
        db.commit()


def delete_cookie(db: Session, user_id: int, platform: str) -> None:
    row = db.scalar(select(UserCookie).where(UserCookie.user_id == user_id, UserCookie.platform == platform))
    if row:
        db.delete(row)
        db.commit()


def list_cookies(db: Session, user_id: int) -> list[dict]:
    """界面展示:平台 + 是否已配置 + 前缀掩码。"""
    rows = db.scalars(select(UserCookie).where(UserCookie.user_id == user_id)).all()
    result = []
    for p in PLATFORMS:
        row = next((r for r in rows if r.platform == p), None)
        if row:
            try:
                plain = decrypt_cookie(row.cookie)
            except Exception:  # noqa: BLE001
                plain = ""
            result.append({"platform": p, "configured": bool(plain), "preview": _mask(plain), "updated_at": row.updated_at.isoformat()})
        else:
            result.append({"platform": p, "configured": False, "preview": "", "updated_at": None})
    return result
