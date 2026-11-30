"""**我方链存活闸**(2026-11-24)。

## 它守的是什么

当天实测:`quark`(夸克1号)**整号被平台封禁** —— 名下 6596 条分享**全部**回
`41031 分享者用户封禁链接查看受限`,而账号本身是好的(配额、列目录都正常)。
近 7 天 `push_ledger` 命中它 **901 次**、公众号 `my_pan_urls` **1477 条**
⇒ **客户点开的绝大多数是死链**。

代码里早有「`41031` = 终态」的判据,但它只加在**源链**侧(`wechat/_enrich.py`);
**没有任何一处看我们自己发的链**。这组用例守的就是补上的那半边:
判据怎么算死、死链怎么拦住、账号级封禁怎么归并、探活回来怎么自愈。

## 三条纪律(用例按它们分组)

1. **只认平台原话** —— 限流/超时/我们自己的配置问题一律不算死
   (`falsification-needs-control-variables`)
2. **读库失败 = 什么也不拦** —— 这是"别把死链给客户"的旁路,不许变成
   "库一抖就整站没链"的新故障源
3. **死链不算"已有"** —— 判"要不要再搬"时也不能拿死链当证据
   (否则会跳过转存、客户一条能点的都没有)
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import (PanLinkHealth, PanOwnedShare, SystemConfig,
                           WechatArticle, WechatPanLink)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


@pytest.fixture(autouse=True)
def _clear_dead_cache():
    """资源库的死链快照是**进程级缓存**,不清会让用例互相污染。"""
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()
    yield
    reset_dead_cache()


# ------------------------------------------------------------------ 判据

def test_分享链身份只取路径段() -> None:
    """带 `?pwd=` / `(自分享)` / 末尾标记的都要认出**同一条分享**。

    实测库里真存过 `https://pan.quark.cn/s/xxx (自分享)` —— 拿整条 URL 当键
    会把同一条分享登记成好几个身份。
    """
    from app.services.pan_link_health import share_key_of

    assert share_key_of("https://pan.quark.cn/s/abc123") == ("quark", "abc123")
    assert share_key_of("https://pan.quark.cn/s/abc123?pwd=8888") == ("quark", "abc123")
    assert share_key_of("https://pan.quark.cn/s/abc123 (自分享)") == ("quark", "abc123")
    assert share_key_of("https://pan.baidu.com/s/1Ab-c_D") == ("baidupan", "1Ab-c_D")
    assert share_key_of("https://pan.xunlei.com/s/VP42xyz") == ("xunlei", "VP42xyz")
    #: 认不出就**返回空**(不猜);空键永远不会命中死亡集合
    assert share_key_of("https://example.com/x") == ("", "")
    assert share_key_of("") == ("", "")


def test_账号级封禁的措辞() -> None:
    from app.services.pan_link_health import is_account_ban

    assert is_account_ban("夸克接口失败(41031): 分享者用户封禁链接查看受限")
    assert is_account_ban("get_share_user_banned")
    assert not is_account_ban("夸克接口失败(41011): 分享地址已失效")
    assert not is_account_ban("")


def test_只有平台原话才算终态死() -> None:
    """★ 3 条纪律的第 1 条:限流/超时/我们自己的配置问题**一律不算死**。

    拿"我们没看见"当"链坏了"会把好链判死(`absence-of-evidence-is-not-evidence-of-absence`)。
    """
    from app.services.pan_link_health import is_terminal_dead

    #: 平台明确表态 ⇒ 死
    for err in ("41031 分享者用户封禁链接查看受限", "41011 分享地址已失效",
                "share_status=EXPIRED", "SENSITIVE_RESOURCE", "分享已被删除"):
        assert is_terminal_dead(err), err
    #: 限流 / 超时 / 我们自己的问题 ⇒ **不算**(留活,等下一轮)
    for err in ("", "请求过于频繁(429)", "timeout", "解析不出 share_id",
                "未配置百度凭据", "网络错误"):
        assert not is_terminal_dead(err), err


# ------------------------------------------------------------------ 登记与自愈

def test_登记死链后快照能判死_复活后自愈(session) -> None:
    from app.services import pan_link_health as plh

    url = "https://pan.quark.cn/s/abc123"
    assert not plh.DeadLinks(session, 1).is_dead(url)

    assert plh.mark_dead(session, 1, url, "41031 分享者用户封禁", commit=True)
    assert plh.DeadLinks(session, 1).is_dead(url)
    #: 带提取码/标记的同一分享也要判死(身份取路径段)
    assert plh.DeadLinks(session, 1).is_dead(url + " (自分享)")
    #: 别的链不受影响
    assert not plh.DeadLinks(session, 1).is_dead("https://pan.quark.cn/s/other")

    #: 探活回来 ⇒ 自愈(申诉解封/重建分享后不必手工改库)
    assert plh.mark_alive(session, 1, url, commit=True)
    assert not plh.DeadLinks(session, 1).is_dead(url)


def test_同一分享被多个标题复用_只登记一行且不撞唯一约束() -> None:
    """★ 2026-11-26 修的真缺陷:同一条链在一轮体检里被判死多次,commit 时撞 UNIQUE。

    `get_session_local` 是 `autoflush=False` ⇒ `add()` 之后 `select()` **看不见**那一行。
    而一条分享挂过 68 个标题是常态 ⇒ 每次"查不到 → 新建" ⇒ commit 撞
    `UNIQUE(user_id, platform, share_key)` ⇒ **整批回滚、当天死链登记全丢**,
    日志里只有一条 WARN。实测 11-25 与 11-26 两天各丢了一整轮。

    ⚠️ 必须用 `autoflush=False` 建会话 —— 这正是生产的方言;默认 `autoflush=True`
    的替身会把这个缺陷**洗绿**(见 `test-double-drift-and-safe-editing`)。
    """
    from sqlalchemy import text

    from app.services import pan_link_health as plh

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False,
                      expire_on_commit=False)()

    url = "https://pan.quark.cn/s/multi_title"
    for _ in range(3):                       # 一条链 → 3 个标题
        assert plh.mark_dead(db, 1, url, "41031 分享者用户封禁") is True
    db.commit()                              # ← 修之前这里抛 IntegrityError
    assert db.execute(text("select count(*) from pan_link_health")).scalar() == 1
    assert db.execute(text("select reason from pan_link_health")).scalar() == "41031 分享者用户封禁"

    #: 第二轮(新一批标题复用同一条链)→ 更新同一行,不新增
    assert plh.mark_dead(db, 1, url, "41011 分享地址已失效") is True
    db.commit()
    assert db.execute(text("select count(*) from pan_link_health")).scalar() == 1
    assert db.execute(text("select reason from pan_link_health")).scalar() == "41011 分享地址已失效"


def test_自愈不给健康链新建行(session) -> None:
    """健康链是绝大多数 —— `mark_alive` 只清标记,不凭空写行(否则表白撑大)。"""
    from app.services import pan_link_health as plh

    before = session.query(PanLinkHealth).count()
    assert plh.mark_alive(session, 1, "https://pan.quark.cn/s/healthy", commit=True) is False
    assert session.query(PanLinkHealth).count() == before


def test_认不出的链不登记(session) -> None:
    from app.services import pan_link_health as plh

    assert plh.mark_dead(session, 1, "https://example.com/x", "whatever", commit=True) is False
    assert session.query(PanLinkHealth).count() == 0


# ------------------------------------------------------------------ 账号级封禁

def _pool(session, platform: str, items: list[dict]) -> None:
    import json

    session.add(SystemConfig(key="pan_account_pool",
                             value=json.dumps({platform: items}, ensure_ascii=False)))
    session.commit()


def test_停用账号名下的分享全算死_新分享也自动覆盖(session) -> None:
    """★★ 6596 条逐条登记既慢又漏 —— 归并查询让新分享**自动**算死。"""
    from app.services import pan_accounts as pa
    from app.services import pan_link_health as plh

    _pool(session, "quark", [
        {"label": "夸克1", "cookie_key": "quark", "user_id": 1},
        {"label": "夸克2", "cookie_key": "quark#2", "user_id": 1},
    ])
    #: 封禁**之前**建的分享(没有死亡登记行)
    session.add(PanOwnedShare(user_id=1, platform="quark", account_key="quark",
                              pwd_id="olddead"))
    session.add(PanOwnedShare(user_id=1, platform="quark", account_key="quark#2",
                              pwd_id="goodone"))
    session.add(PanOwnedShare(user_id=1, platform="quark", account_key="quark",
                              pwd_id="brandnew"))     # 封禁后新增的,同样该算死
    session.commit()

    assert not plh.DeadLinks(session, 1).is_dead("https://pan.quark.cn/s/olddead")

    assert pa.disable_account(session, "quark", "quark", why="链接体检:41031", user_id=1)

    dead = plh.DeadLinks(session, 1)
    assert dead.is_dead("https://pan.quark.cn/s/olddead")
    assert dead.is_dead("https://pan.quark.cn/s/brandnew"), "新分享必须自动算死"
    assert not dead.is_dead("https://pan.quark.cn/s/goodone"), "同盘的另一个号不受连累"


def test_停用的账号不再被选去转存_但全停用时仍原样返回(session) -> None:
    """★ 停用 = **不选它转存**,不是"池里没有它"。

    全停用时若返回空,调用方会把「账号被封」误诊成「没配账号」—— 这两种故障修法完全不同。
    """
    from app.services import pan_accounts as pa

    _pool(session, "quark", [
        {"label": "夸克1", "cookie_key": "quark", "user_id": 1, "last_ratio": 0.1},
        {"label": "夸克2", "cookie_key": "quark#2", "user_id": 1, "last_ratio": 0.9},
    ])
    assert [r.cookie_key for r in pa.ordered(session, "quark")] == ["quark", "quark#2"]

    assert pa.disable_account(session, "quark", "quark", why="41031", user_id=1)
    assert [r.cookie_key for r in pa.ordered(session, "quark")] == ["quark#2", "quark"]

    assert pa.disable_account(session, "quark", "quark#2", why="41031", user_id=1)
    #: 全停用 ⇒ `ordered` 两行都在(排最后但没消失)
    assert len(pa.ordered(session, "quark")) == 2
    assert pa.disabled_account_keys(session, "quark") == {"quark", "quark#2"}

    #: 恢复之后重新可用
    assert pa.enable_account(session, "quark", "quark", user_id=1)
    assert pa.disabled_account_keys(session, "quark") == {"quark#2"}


def test_没配池时拒绝停用_也不凭空写池(session) -> None:
    """单账号部署时池子是空的;凭空写一条"配置"会让人以为池配过了。

    ⚠️ 判据是「池里有没有这一条」而不是「key 像不像默认账号」—— 见下面那条用例。
    """
    from app.services import pan_accounts as pa

    assert pa.disable_account(session, "quark", "quark", why="41031") is False
    assert pa.disabled_account_keys(session, "quark") == set()
    assert session.query(SystemConfig).filter_by(key="pan_account_pool").count() == 0

    #: 池里配了、但这个 key 不在里面 ⇒ 同样拒绝(不新建条目)
    _pool(session, "quark", [{"label": "夸克2", "cookie_key": "quark#2", "user_id": 1}])
    assert pa.disable_account(session, "quark", "typo#9", why="41031") is False
    assert pa.disabled_account_keys(session, "quark") == set()


def test_key恰好等于平台名也能停用(session) -> None:
    """★★ **2026-11-24 本机的真实形状**:被封的那个号 `cookie_key` 就叫 `quark`。

    第一版守卫写的是 `cookie_key == default_cookie_key(platform)` ⇒ **拒绝停用**,
    而那正是这条护栏唯一的用武之地(6596 条分享全被封的就是它)。
    ⇒ 判据改成「池里有没有这一条」。
    """
    from app.services import pan_accounts as pa

    _pool(session, "quark", [{"label": "夸克1", "cookie_key": "quark", "user_id": 1}])
    assert pa.disable_account(session, "quark", "quark", why="链接体检:41031",
                              user_id=1) is True
    assert pa.disabled_account_keys(session, "quark") == {"quark"}


# ------------------------------------------------------------------ 出链口

def _mk_article(session, title: str, my_blob: str, pan_url: str) -> WechatArticle:
    a = WechatArticle(user_id=1, title=title, author="号A",
                      url=f"https://mp.weixin.qq.com/s/{abs(hash(title)) % 10000}",
                      pan_urls=pan_url, my_pan_urls=my_blob,
                      created_at=datetime.now() - timedelta(days=1))
    session.add(a)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=a.id, pan_url=pan_url))
    session.commit()
    return a


def test_资源库出链口不给死链(session) -> None:
    """★★ 最关键的一条:死链**不算"我们已有"**。

    回一条打不开的链比回"没有"更糟 —— 调用方会因此**跳过转存**,
    客户最终一条能点的都没有。
    """
    from app.services import pan_link_health as plh
    from app.services.resource_library import search_resources

    dead_url = "https://pan.quark.cn/s/deadone"
    live_url = "https://pan.quark.cn/s/liveone"
    _mk_article(session, "考公资料合集", dead_url + "\n" + live_url,
                "https://pan.quark.cn/s/src1")
    plh.mark_dead(session, 1, dead_url, "41031 分享者用户封禁", commit=True)

    rows = search_resources(session, 1, "考公资料合集")
    assert rows, "资源本身还在,条目必须留下"
    assert rows[0]["my_link"] == live_url, "死链要跳过,活链照给"

    #: 全部死掉 ⇒ my_link 为空(**不是**回一条死链)
    plh.mark_dead(session, 1, live_url, "41031 分享者用户封禁", commit=True)
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()
    assert search_resources(session, 1, "考公资料合集")[0]["my_link"] == ""


def test_已判死的链不算已有_要照常转存(session) -> None:
    """`already_have` 的决定是"**要不要再搬**";拿死链当证据会让人不再搬。"""
    from app.services import pan_link_health as plh
    from app.services.pan_discovery import already_have
    from app.services.resource_library import reset_dead_cache

    dead_url = "https://pan.quark.cn/s/deadone"
    _mk_article(session, "麦穗与羊全集", dead_url, "https://pan.quark.cn/s/src2")
    plh.mark_dead(session, 1, dead_url, "41031 分享者用户封禁", commit=True)
    reset_dead_cache()

    assert already_have(session, 1, "麦穗与羊全集") is None


def test_台账快照失败时什么也不拦(monkeypatch, session) -> None:
    """★ 3 条纪律的第 2 条:判据坏了 ≠ 整站没有链接。"""
    from app.services import pan_link_health as plh
    from app.services.resource_library import dead_links

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(plh, "dead_share_keys", boom)
    snap = dead_links(session, 1, fresh=True)
    assert not snap, "读不到就当没有"
    assert snap.is_dead("https://pan.quark.cn/s/anything") is False


def test_推送渲染跳过死链继续往后找(session) -> None:
    """`_live_my_entry`:一条死了就往下找,全死才返回空(调用方退源链/原文)。"""
    from app.services import pan_link_health as plh
    from app.services.wechat._listen import _live_my_entry

    dead_url = "https://pan.quark.cn/s/deadone"
    live_url = "https://pan.quark.cn/s/liveone"
    blob = f"{dead_url} (提取码 aaaa)\n{live_url} (提取码 bbbb) [百度]"
    plh.mark_dead(session, 1, dead_url, "41031", commit=True)
    dead = plh.DeadLinks(session, 1)

    #: 死链跳过,**提取码跟着活链一起给**(不能只回 URL 再解析 —— 码会丢)
    assert _live_my_entry(None, blob, dead) == (live_url, "bbbb")
    #: 本轮新转存的链优先于历史
    assert _live_my_entry([("src", "https://pan.quark.cn/s/fresh", "cccc")],
                          blob, dead) == ("https://pan.quark.cn/s/fresh", "cccc")
    #: 全死 ⇒ 空(不是"随便给一条")
    plh.mark_dead(session, 1, live_url, "41031", commit=True)
    assert _live_my_entry(None, blob, plh.DeadLinks(session, 1)) == ("", "")

# ------------------------------------------------------------------ 迅雷盘 dead 行并入快照

def test_迅雷盘标死的资源链并入死链快照(session) -> None:
    """★★ 2026-11-30:第三处死链来源 —— `xunlei_resources.status='dead'`。

    ## 它守的是什么

    这个标记由 `scripts/xunlei_relink.py` **一手探实**后写(源文件四号全 `not_found`,
    或建链被拒 `share_illegal_files`)。此前**只被它自己那张表的查询尊重**
    (`resource_library._xunlei_resources` 在 SQL 里跳过),同一条链经
    `discovered_pan_links.our_url` 被别的来源复用时快照里没有它 ⇒ 客户照样点开死链。

    实测:近 7 天 `push_ledger` **98 行**指向已标死的链;11-30 16:14 那张抖音卡
    **14/16 行**的链就是 `VP2uvmsS…`(`status='dead'`,一手探活 `share_status=EXPIRED`)。
    """
    from app.services.resource_library import dead_links, reset_dead_cache
    from app.db.models import XunleiResource

    dead_url = "https://pan.xunlei.com/s/VPdeadfolder01?pwd=abcd"
    live_url = "https://pan.xunlei.com/s/VPaliveitem02?pwd=wxyz"
    session.add(XunleiResource(user_id=1, fid="f-dead", name="白泽的梦",
                               kind="drive#folder", share_url=dead_url, status="dead"))
    session.add(XunleiResource(user_id=1, fid="f-live", name="右右玩软件",
                               kind="drive#folder", share_url=live_url, status=""))
    session.commit()
    reset_dead_cache()

    snap = dead_links(session, 1, fresh=True)
    assert snap.is_dead(dead_url), "标死的行必须进快照"
    assert not snap.is_dead(live_url), "空串 = 正常,不许被连累"
    #: 身份取路径段 ⇒ 同一分享带不同提取码也说死
    assert snap.is_dead("https://pan.xunlei.com/s/VPdeadfolder01?pwd=zzzz")

    #: 自愈那半边:重建成功会把 status 清回空串(`xunlei_relink --apply`),快照随之放开
    from sqlalchemy import update
    session.execute(update(XunleiResource).where(XunleiResource.fid == "f-dead")
                    .values(status=""))
    session.commit()
    reset_dead_cache()
    assert not dead_links(session, 1, fresh=True).is_dead(dead_url)


def test_迅雷盘dead表查不动时不牵连其它来源(session, monkeypatch) -> None:
    """三条纪律的第 2 条在这一处同样适用:新来源读不动,只是它这一档没有,别让整张快照空掉。"""
    from app.services import pan_link_health as plh

    plh.mark_dead(session, 1, "https://pan.quark.cn/s/stilldead", "41031", commit=True)

    #: 只让"读 XunleiResource"那一次炸掉(`dead_share_keys` 里前两档用的同样是 `session`)
    real = session.scalars

    def _scalars(stmt, *a, **k):
        if "xunlei_resources" in str(stmt):
            raise RuntimeError("table gone")
        return real(stmt, *a, **k)

    monkeypatch.setattr(session, "scalars", _scalars)
    keys = plh.dead_share_keys(session, 1)
    assert ("quark", "stilldead") in keys, "前两档的结果不许被第三档连坐"
