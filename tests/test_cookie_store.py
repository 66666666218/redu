"""cookie_store 单测:旧密钥坏行的自愈回写(2026-09-13 实战故障回归)。"""
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.models import Base, UserCookie
from app.services import cookie_store as cs


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _old_key() -> bytes:
    """模拟'当年'的另一把密钥(JWT_SECRET 轮换前)。"""
    return Fernet.generate_key()


def test_broken_row_heals_from_env_fallback(monkeypatch):
    db = _session()
    old = Fernet(_old_key())
    cipher = old.encrypt("微博旧Cookie".encode()).decode()
    db.add(UserCookie(user_id=1, platform="weibo", cookie=cipher))
    db.commit()

    class _St:
        weibo_cookie = "微博新Cookie来自env"

    out = cs.get_cookies(db, 1, settings=_St())
    assert out["weibo"] == "微博新Cookie来自env"
    # 行已用当前密钥重写(自愈),再次读取直接成功
    row = db.scalar(select(UserCookie).where(UserCookie.user_id == 1, UserCookie.platform == "weibo"))
    assert cs.decrypt_cookie(row.cookie) == "微博新Cookie来自env"


def test_broken_row_without_fallback_warns_and_skips(monkeypatch):
    db = _session()
    old = Fernet(_old_key())
    db.add(UserCookie(user_id=1, platform="goofish", cookie=old.encrypt(b"x").decode()))
    db.commit()

    class _St:
        goofish_cookie_file = "data/__不存在__.txt"

    out = cs.get_cookies(db, 1, settings=_St())
    assert "goofish" not in out  # 无兜底源:保持缺失,提示人工重贴


def test_missing_row_not_backfilled(monkeypatch):
    """行缺失=用户从未配置,不代填(避免多用户复制同一份全局 Cookie)。"""
    db = _session()

    class _St:
        weibo_cookie = "全局env的Cookie"

    out = cs.get_cookies(db, 1, settings=_St())
    assert "weibo" not in out


def test_get_cookie_broken_returns_none():
    db = _session()
    old = Fernet(_old_key())
    db.add(UserCookie(user_id=1, platform="weread", cookie=old.encrypt(b"x").decode()))
    db.commit()
    assert cs.get_cookie(db, 1, "weread") is None


# ---------------------------------------------------------------------------
# 2026-12-08 事故守卫:热点宝凭据不许把抖音搜索登录态当成自己的兜底源
# ---------------------------------------------------------------------------
def test_douyin_无文件兜底_绝不指向热点宝文件():
    """★ `_FILE_FALLBACKS` 里 `douyin` 若指向 `douhot_cookie_file`,就是事故的配方:

    `run_douhot` 在缺 `douhot` 行时回落到 `douyin` 键读凭据,热点宝鉴权失败后自愈把
    文件里的**匿名热点宝 cookie** 写回它读到的键 ⇒ `douyin`(抖音搜索登录态,含 UIFID)
    被覆盖成匿名 cookie ⇒ 之后每轮搜索回 2483。远端库的 `douyin` 行正是这么坏掉的。
    两个站点是两套鉴权,搜索那枚**没有文件源**,坏了只能人工重导。
    """
    assert "douyin" not in cs._FILE_FALLBACKS
    assert "douyin" not in cs._ENV_FALLBACKS
    #: 文件源只属于热点宝自己:自愈写回时也只写这个键(见 test_platform 那条)
    assert cs._FILE_FALLBACKS.get("douhot") == "douhot_cookie_file"


def test_douhot_cookie_只读不写_且缺行不代填(tmp_path):
    """`douhot_cookie` 的唯一读口语义:

    ① 老库只有 `douyin` 行 ⇒ 只读它给热点宝用(**不写任何行**);
    ② 两行都没有 ⇒ 空串(与 `get_cookies` 同一条纪律:缺失=没配置,不代填,
       否则会把运营者凭据复制给所有用户)。
    """
    from sqlalchemy import func

    db = _session()
    cs.set_cookie(db, 1, "douyin", "SEARCH-LOGIN-COOKIE")
    n_before = db.scalar(select(func.count()).select_from(UserCookie))

    class _St:
        douhot_cookie_file = str(tmp_path / "douhot_cookie.txt")

    assert cs.douhot_cookie(db, 1, settings=_St()) == "SEARCH-LOGIN-COOKIE"
    #: 读口**一个写都没有**(写回点只有 `run_douhot`,且只写 `douhot` 键)
    assert db.scalar(select(func.count()).select_from(UserCookie)) == n_before
    assert cs.get_cookie(db, 1, "douhot") is None

    #: 没有任何行 ⇒ 空串,不拿文件代填
    (tmp_path / "douhot_cookie.txt").write_text("FILE-ANON-COOKIE", encoding="utf-8")
    assert cs.douhot_cookie(db, 2, settings=_St()) == ""
