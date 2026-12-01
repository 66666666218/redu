"""资源库单测(v2.4.0):检索/共振榜/画像/我方链检测。"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import WechatArticle, WechatPanLink


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def _mk(session, title, author, pan_url, days_ago=1, my=""):
    a = WechatArticle(user_id=1, title=title, author=author, url=f"https://mp.weixin.qq.com/s/{title[:6]}",
                      pan_urls=pan_url, my_pan_urls=my,
                      created_at=datetime.now() - timedelta(days=days_ago))
    session.add(a)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=a.id, pan_url=pan_url))
    session.commit()
    return a


def test_search_and_resonance(session) -> None:
    from app.services.resource_library import resonance_resources, search_resources

    # 同一链被 3 个号同发(金矿) + 一条单号
    _mk(session, "花少2人格测试入口", "号A", "https://pan.quark.cn/s/gold", my="https://pan.quark.cn/s/mine1")
    _mk(session, "花少2测试最新链接", "号B", "https://pan.quark.cn/s/gold")
    _mk(session, "花少2测试直达", "号C", "https://pan.quark.cn/s/gold")
    _mk(session, "无关资源", "号D", "https://pan.quark.cn/s/other")

    rows = search_resources(session, 1, "花少")
    assert len(rows) == 1  # 聚合到链级
    r = rows[0]
    assert r["accounts"] == 3 and r["pan_type"] == "夸克"
    assert "mine1" in r["my_link"]  # 我方链已复用到位

    hot = resonance_resources(session, 1, days=30, min_accounts=2)
    assert len(hot) == 1 and hot[0]["accounts"] == 3
    assert resonance_resources(session, 1, days=30, min_accounts=4) == []

    # 过短查询词不检索(防噪声)
    assert search_resources(session, 1, "花") == []


def test_resource_profile_and_summary(session) -> None:
    from app.services.resource_library import library_summary, resource_profile

    _mk(session, "资源一", "号A", "https://pan.baidu.com/s/xyz")
    p = resource_profile(session, 1, "https://pan.baidu.com/s/xyz")
    assert p and p["pan_type"] == "百度" and p["accounts"] == 1
    assert resource_profile(session, 1, "https://pan.quark.cn/s/none") is None
    s = library_summary(session, 1)
    assert s["total_links"] == 1


def test_detect_viral_resources(session) -> None:
    """资源级爆款检测:近窗口内多号新同发的链才算(全历史老共振不算);号数排序。"""
    from app.services.resource_library import detect_viral_resources

    # 近 24h 三号同发(爆款) + 30 天前的三号同发(老共振,窗口外)
    _mk(session, "花少2人格测试入口", "号A", "https://pan.quark.cn/s/viral", days_ago=0)
    _mk(session, "花少2测试最新", "号B", "https://pan.quark.cn/s/viral", days_ago=0)
    _mk(session, "花少2测试直达", "号C", "https://pan.quark.cn/s/viral", days_ago=0)
    _mk(session, "老资源", "号A", "https://pan.quark.cn/s/old", days_ago=30)
    _mk(session, "老资源2", "号B", "https://pan.quark.cn/s/old", days_ago=30)
    _mk(session, "老资源3", "号C", "https://pan.quark.cn/s/old", days_ago=30)

    v = detect_viral_resources(session, 1, hours=24, min_accounts=3)
    assert len(v) == 1 and v[0]["accounts"] == 3 and "viral" in v[0]["pan_url"]
    # 窗口对齐:全历史视角(90 天)两条都算
    v2 = detect_viral_resources(session, 1, hours=24 * 90, min_accounts=3)
    assert len(v2) == 2


# ---------------------------------------------------------------- 并入"公开平台发现"的链(2026-10-02)

def _mk_discovered(session, title, pan_url, our="", platform="zhihu", author="作者甲", days_ago=0):
    from app.db.models import DiscoveredPanLink

    session.add(DiscoveredPanLink(user_id=1, platform=platform, origin_url=pan_url,
                                  title=title, author=author, our_url=our,
                                  status="ok" if our else "pending",
                                  found_at=datetime.now() - timedelta(days=days_ago)))
    session.commit()


def test_search_resources_includes_discovered_links(session) -> None:
    """**公开平台发现的链要能在资源库里搜到** —— 用户口径:"加进资源库"。

    它的键(别人的原链)与公众号链是同一类,所以能天然合并展示;来源要标出来,
    别和公众号的"多少号同发"混为一谈。
    """
    from app.services.resource_library import search_resources

    _mk_discovered(session, "最近爆火的花少2人格测试", "https://pan.quark.cn/s/AAA",
                   our="https://pan.quark.cn/s/OUR")
    out = search_resources(session, 1, "花少2")
    assert len(out) == 1
    assert out[0]["pan_url"] == "https://pan.quark.cn/s/AAA"
    assert out[0]["source"] == "知乎" and out[0]["author"] == "作者甲"
    assert out[0]["my_link"] == "https://pan.quark.cn/s/OUR"     # 已有我方链要带出来


def test_search_resources_wechat_wins_on_same_url(session) -> None:
    """同一条链**两处都有**时只出一条,且以**公众号**为准(它带"多少号同发"这个更强信号)。"""
    from app.services.resource_library import search_resources

    _mk(session, "花少2人格测试", "号甲", "https://pan.quark.cn/s/SAME")
    _mk(session, "花少2人格测试", "号乙", "https://pan.quark.cn/s/SAME")
    _mk_discovered(session, "花少2人格测试", "https://pan.quark.cn/s/SAME")
    out = search_resources(session, 1, "花少2")
    assert len(out) == 1
    assert out[0]["accounts"] == 2 and out[0]["source"] == "公众号"


def test_resource_profile_falls_back_to_discovered(session) -> None:
    """画像也要认发现链(公众号里没有时)。"""
    from app.services.resource_library import resource_profile

    _mk_discovered(session, "某资源", "https://pan.quark.cn/s/BBB", our="OUR")
    p = resource_profile(session, 1, "https://pan.quark.cn/s/BBB")
    assert p and p["source"] == "知乎" and p["my_link"] == "OUR"


def test_library_summary_counts_discovered(session) -> None:
    """概览带上"发现"数,否则前端同屏两个数字会让人以为库变小了。"""
    from app.services.resource_library import library_summary

    _mk(session, "甲资源", "号甲", "https://pan.quark.cn/s/W1")
    _mk_discovered(session, "乙资源", "https://pan.quark.cn/s/D1")
    s = library_summary(session, 1)
    assert s["total_links"] == 1 and s["discovered"] == 1


def test_my_link_strips_trailing_text(session) -> None:
    """⚠️ 历史数据里我方链带过尾巴(`…fa (自分享)`)—— 整行拿去当链接**点不开**,
    取用端必须抠出干净的 URL(2026-10-02 跨平台热度卡片里发现)。"""
    from app.services.resource_library import _clean_link, _my_link_of

    assert _clean_link("https://pan.quark.cn/s/abc (自分享)") == "https://pan.quark.cn/s/abc"
    assert _clean_link("https://pan.quark.cn/s/abc（自分享）") == "https://pan.quark.cn/s/abc"
    assert _clean_link("不是链接") == ""

    _mk(session, "某资源", "号甲", "https://pan.quark.cn/s/abc",
        my="https://pan.quark.cn/s/abc (自分享)")
    assert _my_link_of(session, 1, "https://pan.quark.cn/s/abc") == "https://pan.quark.cn/s/abc"


# ---------------------------------------------------------------- 迅雷盘资源出口(2026-10-03)

def _mk_xl(session, name, share_url, days_ago=1, parent="最全文件"):
    from app.db.models import XunleiResource

    session.add(XunleiResource(user_id=1, fid=f"fid-{name}", name=name,
                               kind="drive#folder", parent_name=parent,
                               share_url=share_url, pass_code="abcd",
                               synced_at=datetime.now() - timedelta(days=days_ago)))


def test_xunlei_resources_are_searchable(session) -> None:
    """⚠️ **我方迅雷盘里的资源必须有出口**(2026-10-03 修)。

    此前 `xunlei_resources` **写入 2 处(口令转存 + 扫盘)、读取 0 处** —— 抖音口令搬进来的、
    扫盘扫出来的资源,**进了库谁也看不见、presence 也匹配不到**,等于白搬。
    """
    from app.services.resource_library import search_resources

    _mk_xl(session, "手机警报器", "https://pan.xunlei.com/s/OUR1?pwd=abcd")
    session.commit()
    rs = search_resources(session, 1, "手机警报器", days=365, limit=10)
    assert len(rs) == 1
    assert rs[0]["source"] == "迅雷盘"
    # 盘里的东西本来就是我们的 → pan_url 与 my_link 同一条链(与公众号那种"别人的原链"不同)
    assert rs[0]["my_link"] == rs[0]["pan_url"] == "https://pan.xunlei.com/s/OUR1?pwd=abcd"


def test_xunlei_resources_skips_rows_without_share_url(session) -> None:
    """没有分享链的行**不进库** —— 库的用途是"给出可用链",没链的放进来只会干扰。"""
    from app.services.resource_library import search_resources

    _mk_xl(session, "没链的资源", "")
    session.commit()
    assert search_resources(session, 1, "没链的资源", days=365, limit=10) == []


def test_xunlei_resources_skips_dead_rows(session) -> None:
    """⚠️ **`status='dead'` 的行不进库**(2026-11-16)。

    那批是已实测"源文件不在盘上、链也重建不了"的。留着它们 = 资源库会回答
    **一条必然打不开的链**,比回答"没有"更糟 —— 会让人以为已有、不再去搬。
    """
    from app.db.models import XunleiResource
    from app.services.resource_library import search_resources

    _mk_xl(session, "已死的资源", "https://pan.xunlei.com/s/DEAD?pwd=x")
    session.add(XunleiResource(user_id=1, fid="fid-dead", name="已死的资源2",
                               kind="drive#folder", share_url="https://pan.xunlei.com/s/DEAD2",
                               pass_code="x", status="dead",
                               synced_at=datetime.now() - timedelta(days=1)))
    session.commit()
    assert search_resources(session, 1, "已死的资源2", days=365, limit=10) == []
    #: 对照组:同一批里活着的那条**照旧能搜到** —— 否则这条测试可能只是"什么都没搜到"
    assert len(search_resources(session, 1, "已死的资源", days=365, limit=10)) == 1


def test_search_dedupes_across_sources(session) -> None:
    """同一条链既在公众号、又在我们迅雷盘里 → **只出一次**(公众号优先,它带"多少号同发")。"""
    from app.services.resource_library import search_resources

    url = "https://pan.xunlei.com/s/SAME?pwd=x"
    _mk(session, "某资源分享", "号甲", url)
    _mk_xl(session, "某资源分享", url)
    session.commit()
    rs = search_resources(session, 1, "某资源分享", days=365, limit=10)
    assert len(rs) == 1 and rs[0]["source"] == "公众号"


def _mk_group(session, title, our_url, days_ago=0, share_id="s1", status="ok"):
    from app.db.models import XunleiGroupShare

    session.add(XunleiGroupShare(
        user_id=1, group_id="g1", group_name="全网游戏软件大全", share_id=share_id,
        origin_url="https://pan.xunlei.com/s/OTHER", title=title, status=status,
        our_url=our_url, synced_at=datetime.now() - timedelta(days=days_ago)))


def test_xunlei_group_shares_are_searchable(session) -> None:
    """⚠️ **群分享转存进来的资源也必须有出口**(2026-10-05 补)。

    实测本地库 `xunlei_group_shares` **60 条里 40 条已有 `our_url`**(群分享→转存→我方链
    全链跑通),而 `xunlei_resources` 只有 **8** 条 —— 也就是说 **40 条"我们已经拥有的资源"
    在资源库里查不到**。后果与 `xunlei_resources` 那次一模一样:
    ① 选题 Agent 的 `_library_evidence` 判成「待搬」而不是「已有链」;
    ② `pan_discovery.already_have` 判成"没有" ⇒ **去别的盘重复搬一份**,白占空间。
    """
    from app.services.resource_library import search_resources

    _mk_group(session, "日乙安卓直装", "https://pan.xunlei.com/s/G1?pwd=aa")
    session.commit()
    rs = search_resources(session, 1, "日乙安卓直装", days=365, limit=10)
    assert len(rs) == 1
    assert rs[0]["source"] == "迅雷群"
    assert rs[0]["my_link"] == rs[0]["pan_url"] == "https://pan.xunlei.com/s/G1?pwd=aa"


def test_xunlei_group_skips_rows_without_our_url(session) -> None:
    """**还没转存**的群分享(没有我方链)不进库 —— 库要的是"可用链"。"""
    from app.services.resource_library import search_resources

    _mk_group(session, "还没搬的资源", "", status="pending")
    session.commit()
    assert search_resources(session, 1, "还没搬的资源", days=365, limit=10) == []


def test_group_and_pan_share_the_same_url_only_once(session) -> None:
    """同一条链既在 `xunlei_resources`(扫盘)又在群分享里 → 只出一次。"""
    from app.services.resource_library import search_resources

    url = "https://pan.xunlei.com/s/BOTH?pwd=x"
    _mk_xl(session, "同一个资源", url)
    _mk_group(session, "同一个资源", url, share_id="s9")
    session.commit()
    rs = search_resources(session, 1, "同一个资源", days=365, limit=10)
    assert len(rs) == 1, f"同链应当只出一次,实际 {[r['source'] for r in rs]}"


# ---------------------------------------------------------------------------
# ★ 2026-10-08:回库匹配必须和「造词」用同一套归一化
# ---------------------------------------------------------------------------


def test_查询词被剥过括号_回库匹配也要剥(session) -> None:
    """★★ 对着用户报的那个 bug 加的 —— 快手热度卡片上同一份资源「**一个有一个没有**」。

    形状:查询词由 `library_search_word` 造出,而它**会剥掉括号标注**;
    可回库匹配却拿**原始标题**做子串比较 ⇒ 标题只要**中间**夹一处 `【…】`,
    就永远匹配不回去:

        标题   `伪装直男【更至19】(1)等2个文件`
        查询词 `伪装直男等2个文件`(括号已被剥掉)   → `contains` 为 **False**

    用户看到的:同一份资源的两行,一行「▶ 打开」、一行「—(库内暂无链)」。
    而本模块早先那句注释还写着「词就是资源库取的,所以必然能检索回去」——
    **那个假设正是被"造词时剥括号"打破的**。
    """
    from app.db.models import XunleiGroupShare
    from app.services.resource_library import search_resources

    session.add(XunleiGroupShare(user_id=1, group_id="g1", share_id="s1",
                                 title="伪装直男【更至19】(1)等2个文件",
                                 our_url="https://pan.xunlei.com/s/GROUP1",
                                 synced_at=datetime.now()))
    session.add(XunleiGroupShare(user_id=1, group_id="g1", share_id="s2",
                                 title="伪装直男【更至19】(1)",
                                 our_url="https://pan.xunlei.com/s/GROUP2",
                                 synced_at=datetime.now()))
    session.commit()

    rows = search_resources(session, 1, "伪装直男等2个文件")
    assert rows, "带括号标注的标题必须能匹配回库(否则卡片那一行是「—(库内暂无链)」)"
    links = [r["my_link"] for r in rows]
    assert any("GROUP1" in u for u in links), rows
    # ⚠️ 这两条断言 2026-10-08 **改过**:原来要求"只捞 GROUP1、不许把另一个变体捞进来"。
    # 加了盘商尾巴剥离(`等N个文件`)之后查询词归一成 `伪装直男`,
    # 于是**两个变体都该被配上** —— 那更好(同一份资源的两条链都能用)。
    assert any("GROUP2" in u for u in links), "同一资源的另一个变体也该配上"

    # 反向:另一个变体也照样配得上(它本来就是连续子串,这条是防回归)
    assert search_resources(session, 1, "伪装直男"), "裸名必须仍然能配上"


def test_文章标题中间夹括号也要能匹配回库(session) -> None:
    """同一条缝在公众号那条链上一样存在(`title.contains`)——一并堵住。"""
    from app.services.resource_library import search_resources

    _mk(session, "伪装直男【更至19】等2个文件", "号A", "https://pan.quark.cn/s/x",
        my="https://pan.quark.cn/s/mine")
    rows = search_resources(session, 1, "伪装直男等2个文件")
    assert rows and "mine" in rows[0]["my_link"], rows


def test_match_key_剥括号去标点() -> None:
    from app.services.resource_library import match_key

    assert match_key("伪装直男【更至19】(1)等2个文件") == "伪装直男"
    assert match_key("伪装直男等2个文件") == "伪装直男"
    assert match_key("《花少2》人格测试 直达入口｜最新") == "花少2人格测试直达入口最新"
    assert match_key("") == ""


def test_剥盘商自动尾巴() -> None:
    """★ `等N个文件` 是**盘商保存多文件分享时的自动命名**,不是资源名的一部分。

    它的存在让同一份资源在库里有两个名字(`伪装直男` / `伪装直男等2个文件`),
    卡片上就出两行 —— 用户 2026-10-08 报的正是这个。
    """
    from app.services.resource_library import strip_vendor_suffix

    assert strip_vendor_suffix("伪装直男【更至19】(1)等2个文件") == "伪装直男【更至19】(1)"
    assert strip_vendor_suffix("某某资源等 12 个文件") == "某某资源"
    assert strip_vendor_suffix("某某等3个压缩包") == "某某"
    assert strip_vendor_suffix("伪装直男") == "伪装直男", "没有尾巴的不许动"
    # ⚠️ 不能把资源名里的"等"误伤:那不是结尾的 `等N个文件`
    assert strip_vendor_suffix("等待戈多等资源") == "等待戈多等资源"


def test_同一份资源的命名变体归到同一个身份() -> None:
    from app.services.resource_library import resource_key

    a = resource_key("伪装直男")
    b = resource_key("伪装直男【更至19】(1)等2个文件")
    assert a == b == "伪装直男", (a, b)
    assert resource_key("完全不相干的另一个资源") != a


class Test匹配链要按盘种类配对:
    """★★ 2026-10-17:用户报「搬运的很多重复」,顺查发现 `discovered_pan_links` 里 **39 行
    共用同一条我方链**,而且同一天新增的两行**匹配的是两条不同的百度链、却都被贴上了同一个
    迅雷链** ⇒ **错链**(比多搬一份严重得多)。

    根因:`_my_link_of` 取的是**整篇文章的第一条**我方链 —— 而一篇文章可以有 6 条原链、
    3 条我方链(实测),**根本不是位置对应**;于是「第一条」只对第一类盘恰好正确,其余全张冠李戴,
    抄错一次之后「复用」还会把错值继续传下去(越滚越错)。
    """

    def _art(self, session, pan_urls: list[str], my: str):
        a = _mk(session, "多链文章", "号甲", pan_urls[0], my=my)
        for u in pan_urls[1:]:
            session.add(WechatPanLink(user_id=1, article_id=a.id, pan_url=u))
        session.commit()
        return a

    def test_百度原链要配百度我方链_不许拿夸克的顶(self, session) -> None:
        from app.services.resource_library import _my_link_of

        self._art(session, ["https://pan.quark.cn/s/qui", "https://pan.baidu.com/s/baidu"],
                  "https://pan.quark.cn/s/OURQ\nhttps://pan.baidu.com/s/OURB")
        assert _my_link_of(session, 1, "https://pan.baidu.com/s/baidu") == "https://pan.baidu.com/s/OURB"
        assert _my_link_of(session, 1, "https://pan.quark.cn/s/qui") == "https://pan.quark.cn/s/OURQ"

    def test_同盘多条就交白卷_不许猜(self, session) -> None:
        """6 条原链 → 3 条我方链是**真实数据**;哪条对应哪条无从得知 ⇒ **不给总比给错好**。"""
        from app.services.resource_library import _my_link_of

        self._art(session, ["https://pan.quark.cn/s/a1", "https://pan.quark.cn/s/a2"],
                  "https://pan.quark.cn/s/OUR1\nhttps://pan.quark.cn/s/OUR2")
        assert _my_link_of(session, 1, "https://pan.quark.cn/s/a1") == "", \
            "同盘多条还硬指一条 = 错链(那 39 行就是这么来的)"

    def test_整篇只有一对时_跨盘也认(self, session) -> None:
        """⚠️ **别把判据收得比数据还紧**:整篇只有 1 条原链、1 条我方链时,映射是**唯一确定**的
        —— 哪怕盘种类不同(实测存在:原链是百度、我们搬进的是夸克)。

        这条是既有用例 `test_真名字对得上时照样复用` 把我第一次的改法打红之后补的
        (它构造的正是"百度原链 + 夸克我方链")。
        """
        from app.services.resource_library import _my_link_of

        self._art(session, ["https://pan.baidu.com/s/baidu"], "https://pan.quark.cn/s/OURQ")
        assert _my_link_of(session, 1, "https://pan.baidu.com/s/baidu") == "https://pan.quark.cn/s/OURQ"


class Test同一资源的宽松判据:
    """★ 2026-10-17 用户口径:「**有些资源是同一个资源,但是名字可能有繁体字或者多音字写的**;
    很多可能是**标题字数上就个别不一样**但是是同一个资源」。

    没有这一档,同一份资源会被**反复搬**(精确匹配对不上),而这正是客户抱怨的那部分重复。
    ⚠️ 判据只用于「要不要再搬」,**不用于给客户展示链**。
    """

    def test_繁简与个别字要认成一个(self) -> None:
        from app.services.resource_library import same_resource

        assert same_resource("偽裝直男", "伪装直男"), "繁简"
        assert same_resource("伪装Z男", "伪装直男"), "个别字不同(实测数据里就有)"
        assert same_resource("後宮", "后宫"), "繁简"
        assert same_resource("伪装 直男", "伪装直男"), "空格"

    def test_集数不同不许合并(self) -> None:
        """⚠️ `第三季`/`第四季`、`更20集`/`更22集` 只差一个字符却是**两个资源**。"""
        from app.services.resource_library import same_resource

        assert not same_resource("第三季", "第四季")
        assert not same_resource("更20集", "更22集")

    def test_裸名要能在带装饰的标题里认出来(self) -> None:
        """库里的标题是**带装饰**的(带剧名号/前缀/集数后缀),拿整条比距离永远差很多。"""
        from app.services.resource_library import same_resource

        assert same_resource("伪装直男", "AI漫剧《伪装直男》全集22集无雾")
        assert same_resource("AI漫剧《伪装直男》全集22集无雾", "伪装直男")

    def test_完全不同的不许合并(self) -> None:
        from app.services.resource_library import same_resource

        assert not same_resource("伪装直男", "穿成短命炮灰")
        assert not same_resource("伪装直男", "伪装")


class Test同构品牌名不许合并:
    """★★ 2026-11-30 生产事变:有一整族资源叫 `X的梦` —— 白羊/白泽/白菜/白茶/江叙/江南

    归一后它们**互相只差一个字**,`limit=1` 那条近似档正好放行 ⇒ 六个**不同资源**
    全部互相判「同一个」。实际后果:一条 `白羊的梦` 的抖音线索被挂上了库里
    `白泽的梦` 那条迅雷链(该链实测 `share_status=EXPIRED`,是死链),
    随后 14 个推手被当成「都在推白羊的梦」报进管理群。

    判据:近似档**不适用于「等长且差异字全是 CJK」**(`_is_cjk_swap`)。理由 ——
    繁简在 `match_key` 那一层就归一了(`偽裝直男`≡`伪装直男`),能活到这里的
    同位置换字就是**名字本身是另一个**,不是写法不同。
    """

    def test_同构品牌名不算同一资源(self) -> None:
        from app.services.resource_library import claims_resource, same_resource

        for a, b in (("白羊的梦", "白泽的梦"), ("白羊的梦", "白菜的梦"),
                     ("白羊的梦", "白茶的梦"), ("江叙的梦", "江南的梦")):
            assert not same_resource(a, b), f"「{a}」与「{b}」是两个资源"
            assert not claims_resource(a, b), f"「{a}」不能声称是「{b}」"
            assert not same_resource(b, a), "对称"

    def test_英文单字母不同照旧放行(self) -> None:
        """★ `伪装Z男`(实测数据里就有)的差异字是**拉丁字母** —— 不在这条判据里,
        它仍靠编辑距离认成一个。`後宮`/`偽裝直男` 的繁简在 `match_key` 已归一,也不受影响。"""
        from app.services.resource_library import same_resource

        assert same_resource("伪装Z男", "伪装直男"), "拉丁字母换字仍走编辑距离"
        assert same_resource("偽裝直男", "伪装直男"), "繁简"
        assert same_resource("後宮", "后宫"), "繁简"

    def test_多一字或少一字照旧放行(self) -> None:
        """等长**且**有 CJK 换字才收紧 —— 「白羊的梦」vs「白羊梦」是少一个字,不算。"""
        from app.services.resource_library import claims_resource, same_resource

        assert same_resource("白羊的梦", "白羊梦")
        assert claims_resource("白羊的梦", "白羊梦")
        assert same_resource("白羊的梦", "白羊的梦"), "完全相同"

    def test_书名号里精确点名仍放行(self) -> None:
        """《…》【…】里**精确**写着它 —— 那是标题明确在说这个资源,不该被近似档的新判据拦住。"""
        from app.services.resource_library import claims_resource

        assert claims_resource("《白羊的梦》 网盘下载", "白羊的梦")
        assert claims_resource("【白羊的梦】全集", "白羊的梦")


def test_匹配键会把繁体字折成简体() -> None:
    """`match_key` 是**所有匹配**的入口 ⇒ 繁简在那一层就归一,下游不必各写一遍。"""
    from app.services.resource_library import match_key

    assert match_key("偽裝直男") == match_key("伪装直男")
    assert match_key("後宮") == match_key("后宫")


class Test近似名必须真的点名:
    """★★ 2026-11-25:**`fuzzy_have` 返回的链会被写进 `my_pan_urls` 给客户点**,
    所以只过 `same_resource`(「要不要再搬」的宽松口径)不够 —— 还要它**真的在说这个资源**。

    ## 实测证据(生产库只读)
    拿 120 条真实公众号标题重放,`fuzzy_have` 命中 **220** 次,其中 **74 次**是错配:

        「直接打印」   → 《读心吃瓜我在古代主持正义第四季完结篇》(标题里含「可直接打印」)
        「近期很火的」 → 《高性价人生指南》《捉迷藏图画书》《七宗罪测试》**三条不相干**
        「线条画电子版」→ 迅雷盘里一个叫「电脑版」的目录

    后果:`_enrich` 把这串链写进 `my_pan_urls` ⇒ **客户点三条不同标题进同一份文件**
    (实测一条我方链挂 8 个不同源链、175 行)。这是**内容事故**,比"没链"严重得多。
    """

    def test_描述短语不算点名(self) -> None:
        from app.services.resource_library import claims_resource

        assert not claims_resource(
            "读心吃瓜我在古代主持正义第四季完结篇 全集短剧网盘下载 ? "
            "《读心吃瓜我在古代主持正义第四季完结篇》全 180 集已完结", "直接打印")
        assert not claims_resource(
            "佳作最近很火的《高性价人生指南》 吧友们都看看", "近期很火的")
        #: ⚠️ 这条最值得留:**看着像名字**,但库里那条标题的主题是「电脑版」
        assert not claims_resource("电脑版", "线条画电子版")
        assert not claims_resource(
            "我用夸克网盘给你分享了「2026一年级语...卷(1)」等6项", "可爱学生姓名贴模板")

    def test_开头相同或书名号点名仍然放行(self) -> None:
        from app.services.resource_library import claims_resource

        #: 开头就是它(最常见的正当情形)
        assert claims_resource(
            "2026幼儿园儿童涂色简笔画线稿模版（电子版） A4纸可直接打印 填色画100张", "2026幼儿园儿童涂色简笔画线稿模版")
        assert claims_resource("伪装直男全集22集无雾", "伪装直男")
        #: 《…》/【…】点名(标题主体是别的东西,但明确点到了它)
        assert claims_resource("?《左道陈家村》1-68集【AI漫剧】", "左道陈家村")
        assert claims_resource("【冥界司机】全集 更至88集", "冥界司机")

    def test_繁简与个别字不同仍然放行(self) -> None:
        """★ 这道闸**不能**把「繁简/异体/个别字不同」那类正当匹配一起挡掉
        —— 那正是 `fuzzy_have` 存在的理由(用户 2026-10-17 口径)。"""
        from app.services.resource_library import claims_resource

        assert claims_resource("高性价人生指南PDF电子版", "高性价比人生指南"), "少一个字"
        assert claims_resource("偽裝直男全集22集", "伪装直男"), "繁简"

    def test_fuzzy_have_不给错配的链(self, session) -> None:
        """端到端:库里存着一份不相干资源的我方链,`fuzzy_have` **不许**把它交出去。"""
        from app.services.resource_library import fuzzy_have

        _mk(session, "读心吃瓜我在古代主持正义第四季完结篇 全集短剧网盘下载 ? "
                     "《读心吃瓜我在古代主持正义第四季完结篇》全 180 集已完结",
            "某号", "https://pan.xunlei.com/s/VP4_fGrzuDdR4mKa1YozC7ALA1",
            my="https://pan.xunlei.com/s/VP4_fGrzuDdR4mKa1YozC7ALA1")
        #: 「可直接打印」这句描述会经 `same_resource` 的近似片段档命中上面那条
        assert fuzzy_have(session, 1, ["直接打印"]) is None, "错配的链不许交出去"

    def test_fuzzy_have_正当匹配照常返回(self, session) -> None:
        from app.services.resource_library import fuzzy_have

        _mk(session, "AI漫剧《伪装直男》全集22集无雾", "某号",
            "https://pan.quark.cn/s/aaa111",
            my="https://pan.quark.cn/s/aaa111")
        hit = fuzzy_have(session, 1, ["伪装直男"])
        assert hit and hit["my_link"] == "https://pan.quark.cn/s/aaa111"


class Test近似片段也不许跨品牌合并:
    """★★ 2026-12-01:上一批(`_is_cjk_swap`)只挡住了**等长**那一档。

    实测残留:`same_resource('白羊的梦', '白泽的梦合集')` 等五个长度不等的变体
    **仍然全 True** —— 它们走不进 ④(整名等长),而是 ⑤ 在长标题里找到了
    **等长片段** `白泽的梦`、距离 1 ⇒ 判「同一个」。

    为什么必须一起修:`same_resource` 不只在"要不要再搬"上用 ——
    `push_ledger._same_resource_title`(台账判重)、`douyin_leads._fold_by_resource`
    (线索折叠)、`quark_stale.grouped_hits`、`hotspot_agent._article_has_same_resource`
    都拿它当判据 ⇒ 折叠/判重这一层仍会把白羊/白泽认成一份。

    ⚠️ 边界:只有**等长的命中片段**才排除。插入/删除一个字(`白羊的梦` vs `白羊梦`)
    与精确命中(装饰标题 `AI漫剧《伪装直男》全集`)一律照旧 —— 见 `Test同一资源的宽松判据`。
    """

    def test_长度不等的变体也不许跨品牌合并(self) -> None:
        from app.services.resource_library import same_resource

        for b in ("白泽的梦合集", "这是一个白泽的梦的合集", "《白泽的梦》全集",
                  "白泽的梦 未删减", "白泽的梦同步更新"):
            assert not same_resource("白羊的梦", b), f"「白羊的梦」不能并成「{b}」"
            assert not same_resource(b, "白羊的梦"), "对称"

    def test_另一族同样收紧(self) -> None:
        from app.services.resource_library import same_resource

        assert not same_resource("江叙的梦", "江南的梦合集")
        assert not same_resource("白菜的梦", "白茶的梦合集")

    def test_短名被长标题点名仍要放行(self) -> None:
        """⚠️ 这条修法**不许**把 2026-10-17 那条正当需求收掉:库里的标题是带装饰的。"""
        from app.services.resource_library import same_resource

        assert same_resource("伪装直男", "AI漫剧《伪装直男》全集22集无雾")
        assert same_resource("白羊的梦", "白羊的梦"), "完全相同"
