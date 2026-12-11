"""跨平台同类资源号发现单测(2026-10-01):知乎解析、盘链筛选、去重。"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import CrossPlatformAccount, User
from app.services import cross_accounts as cp


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    """限速(_REQ_GAP)是给线上防封用的,测试里不该真等——每个请求省 4 秒。"""
    monkeypatch.setattr(cp, "_REQ_GAP", 0)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    # autoflush=False **与生产一致**(app/db/database.py 就是这么配的)。默认 True 会让
    # `select` 前先 flush pending,从而**掩盖"同一轮里重复 add 撞唯一键"这类 bug**——
    # 2026-10-02 实跑就在生产配置上撞到了(cross_platform_accounts 唯一键冲突)。
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="admin", email="a@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


def test_search_zhihu_skips_non_account_items_and_reads_pan_link(monkeypatch) -> None:
    """知乎返回里混着 hot_timing/ring_box 这类非账号条目,要跳过;
    盘链从标题+正文里判(用户口径:确认是推广网盘的才收)。"""
    class _R:
        status_code = 200                       # 现在非 200 会被判成硬失败(见 SearchSourceError)

        def json(self):
            return {"data": [
                {"type": "hot_timing", "object": {}},                       # 非账号条目
                {"type": "search_result", "object": {
                    "author": {"name": "亚楼", "url_token": "ya-lou-1"},
                    "title": "资源整理", "content": "夸克 https://pan.quark.cn/s/abc 自取"}},
                {"type": "search_result", "object": {
                    "author": {"name": "路人", "url_token": "lu-ren"},
                    "title": "聊聊资源", "content": "大家平时用什么网盘?"}},   # 无盘链
            ]}

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _R())
    hits = cp._search_zhihu("ck", "网盘资源")
    assert len(hits) == 2                       # 非账号条目被跳过
    assert hits[0]["uid"] == "ya-lou-1" and hits[0]["name"] == "亚楼"
    assert hits[0]["pan_link"].startswith("https://pan.quark.cn")
    assert hits[1]["pan_link"] == ""            # 光聊资源的没有链


def test_discover_keeps_only_accounts_with_pan_link(session, monkeypatch) -> None:
    """核心口径:只收录**内容里真含网盘链**的号,光聊资源的不算。"""
    monkeypatch.setattr(cp, "SEARCHERS", {"zhihu": lambda ck, kw, limit=20: [
        {"uid": "u1", "name": "资源号", "url": "https://www.zhihu.com/people/u1",
         "snippet": "x", "pan_link": "https://pan.quark.cn/s/real"},
        {"uid": "u2", "name": "路人", "url": "", "snippet": "y", "pan_link": ""},
    ]})
    monkeypatch.setattr("app.services.cookie_store.get_cookies",
                        lambda s, u: {"zhihu": "ck"})
    out = cp.discover_cross_accounts(session, 1, keywords=["测试词"])
    assert out["found"] == 1 and out["new"] == 1     # found 统计的是"带链"的命中(2 条里 1 条)
    rows = session.scalars(select(CrossPlatformAccount)).all()
    assert [r.name for r in rows] == ["资源号"]
    assert rows[0].hit_keyword == "测试词"


def test_discover_dedupes_by_platform_uid(session, monkeypatch) -> None:
    """同一账号重复发现不重复入库(唯一键 user+platform+uid)。"""
    monkeypatch.setattr(cp, "SEARCHERS", {"zhihu": lambda ck, kw, limit=20: [
        {"uid": "u1", "name": "资源号", "url": "", "snippet": "", "pan_link": "https://pan.quark.cn/s/a"},
    ]})
    monkeypatch.setattr("app.services.cookie_store.get_cookies", lambda s, u: {"zhihu": "ck"})
    assert cp.discover_cross_accounts(session, 1, keywords=["词A"])["new"] == 1
    assert cp.discover_cross_accounts(session, 1, keywords=["词B"])["new"] == 0
    assert len(session.scalars(select(CrossPlatformAccount)).all()) == 1


def test_search_bilibili_reads_user_search_and_flags_pan_account(monkeypatch) -> None:
    """B站走**搜用户**:拿 mid/uname/usign;号名或签名含网盘词 → looks_like_pan 置位。

    走搜用户而非搜视频的原因(2026-10-02 实测):视频搜索的 `description` 是空的
    (接口不返回视频简介),捞不到链;而搜用户能把**名字里就写着"网盘资源"**的号直接捞出。
    """
    class _Nav:
        def json(self):
            return {"code": -101, "data": {"wbi_img": {      # 未登录也照给 wbi_img
                "img_url": "https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png"}}}

    class _Search:
        def json(self):
            return {"code": 0, "data": {"result": [
                {"mid": 123, "uname": "网盘资源商行", "usign": "持续更新，加我QQ:12345"},
                {"mid": 456, "uname": "老王的日常", "usign": "记录生活"},        # 与网盘无关
                {"mid": 789, "uname": "小站", "usign": "夸克 https://pan.quark.cn/s/xyz"},
            ]}}

    import requests
    monkeypatch.setattr(requests, "get", lambda url, **k: _Nav() if "nav" in url else _Search())
    monkeypatch.setattr(cp, "_bili_mixin_cache", {"key": "", "ts": 0.0})   # 清缓存以强制走 nav

    hits = cp._search_bilibili("", "网盘资源")
    assert len(hits) == 3
    assert hits[0]["uid"] == "123" and hits[0]["url"] == "https://space.bilibili.com/123"
    assert hits[0]["looks_like_pan"] is True                # 号名明写网盘
    assert hits[1]["looks_like_pan"] is False               # 生活号,不受影响
    assert hits[2]["pan_link"].startswith("https://pan.quark.cn")   # 签名里有真链


def test_pan_account_hints_ignore_generic_word() -> None:
    """"资源"是泛词**不算**(会收进一大堆无关号);须命中"网盘"或具体网盘品牌。"""
    assert not any(h in "资源分享家" for h in cp._PAN_ACCOUNT_HINTS)
    assert any(h in "夸克网盘资源" for h in cp._PAN_ACCOUNT_HINTS)


def test_discover_keeps_bili_account_flagged_by_name(session, monkeypatch) -> None:
    """B站口径:号名/签名明写网盘就收(该平台搜索层给不出链),泛词不算。"""
    monkeypatch.setattr(cp, "SEARCHERS", {"bilibili": lambda ck, kw, limit=20: [
        {"uid": "m1", "name": "网盘资源商行", "url": "", "snippet": "",
         "pan_link": "", "looks_like_pan": True},
        {"uid": "m2", "name": "资源分享家", "url": "", "snippet": "",
         "pan_link": "", "looks_like_pan": False},      # 只含"资源"不算
    ]})
    monkeypatch.setattr("app.services.cookie_store.get_cookies", lambda s, u: {})
    out = cp.discover_cross_accounts(session, 1, keywords=["测试词"])
    assert out["new"] == 1
    rows = session.scalars(select(CrossPlatformAccount)).all()
    assert [r.name for r in rows] == ["网盘资源商行"]


def test_bili_mixin_is_cached(monkeypatch) -> None:
    """wbi mixin 要缓存:一轮里多次搜索不该反复打 nav(访问频率是红线)。"""
    calls = []

    class _Nav:
        def json(self):
            return {"data": {"wbi_img": {
                "img_url": "https://x/" + "a" * 32 + ".png",
                "sub_url": "https://x/" + "b" * 32 + ".png"}}}

    import requests
    monkeypatch.setattr(requests, "get", lambda url, **k: (calls.append(url), _Nav())[1])
    monkeypatch.setattr(cp, "_bili_mixin_cache", {"key": "", "ts": 0.0})
    first = cp._bili_mixin()
    second = cp._bili_mixin()
    assert first and first == second
    assert len(calls) == 1                                  # 第二次命中缓存,没有再请求


def test_discover_without_cookie_still_runs_anon_platforms(session, monkeypatch) -> None:
    """没配 Cookie 时:免 Cookie 的平台(B站)照跑,需要登录态的平台(知乎)跳过。"""
    called = []

    def _zhihu(ck, kw, limit=20):
        called.append("zhihu")          # 不该被调用
        return []

    monkeypatch.setattr(cp, "SEARCHERS", {
        "bilibili": lambda ck, kw, limit=20: [
            {"uid": "m1", "name": "UP主", "url": "", "snippet": "",
             "pan_link": "https://pan.quark.cn/s/b"}],
        "zhihu": _zhihu,
    })
    monkeypatch.setattr("app.services.cookie_store.get_cookies", lambda s, u: {})
    out = cp.discover_cross_accounts(session, 1, keywords=["测试词"])
    assert out["platforms"] == ["bilibili"] and out["new"] == 1
    assert called == []                 # 没 Cookie 就不去撞知乎的风控


def test_discover_dedupes_across_keywords_in_one_round(session, monkeypatch) -> None:
    """同一轮内**多个搜索词命中同一个号**不能撞唯一键。

    这是 2026-10-02 真实跑出来的 bug:三个行业词各搜一次,"夸克网盘资源"这类号会在
    "网盘资源"和"夸克网盘"两次搜索里**都出现**;`_save` 查重时前一次 add 还在 pending
    (生产 session 是 `autoflush=False`),于是重复 add → commit 时 IntegrityError →
    异常冒泡使**整轮白跑**。所以 fixture 特意配成 autoflush=False 才抓得住。
    """
    monkeypatch.setattr(cp, "SEARCHERS", {"bilibili": lambda ck, kw, limit=20: [
        {"uid": "same", "name": "网盘资源商行", "url": "", "snippet": "",
         "pan_link": "", "looks_like_pan": True},
    ]})
    monkeypatch.setattr(cp, "_account_keywords", lambda *a, **k: ["词A", "词B", "词C"])
    monkeypatch.setattr("app.services.cookie_store.get_cookies", lambda s, u: {})
    out = cp.discover_cross_accounts(session, 1, keywords=["占位"])
    assert out["found"] == 3                # 三次搜索都命中
    assert out["new"] == 1                  # 但入库只一次
    assert len(session.scalars(select(CrossPlatformAccount)).all()) == 1


def test_discover_noop_when_no_usable_platform(session, monkeypatch) -> None:
    """连免 Cookie 的平台都没有时才 no_cookie。"""
    monkeypatch.setattr(cp, "SEARCHERS", {})
    monkeypatch.setattr("app.services.cookie_store.get_cookies", lambda s, u: {})
    out = cp.discover_cross_accounts(session, 1, keywords=["测试词"])
    assert out["status"] == "no_cookie" and out["new"] == 0


# ---------------------------------------------------------------- 资源库搜索词清洗

def test_library_search_word_strips_parenthetical_before_budget() -> None:
    """括号里的补充说明**先剥掉**,否则它会吃掉预算、把资源名切半。

    实测(2026-10-03):`霸王茶姬杯贴自定义入口链接直达（附教程）0919` 硬切 12 字只到
    `…入口链`(资源名断在半截),剥括号后整名才进得来。
    """
    assert cp.library_search_word("霸王茶姬杯贴自定义入口链接直达（附教程）0919") == \
        "霸王茶姬杯贴自定义入口链接直达"


def test_library_search_word_cuts_at_separator_not_mid_phrase() -> None:
    """分隔符之后多是补充说明 → 从第一个(位置 ≥6 的)分隔符切断,别留一条竖线在词里。"""
    assert cp.library_search_word("花少2人格测试直达入口｜最新测试（附链接）") == "花少2人格测试直达入口"
    assert cp.library_search_word("𝐢𝐩𝐚𝐝平板高清动态壁纸｜200张+8k横屏动漫壁纸") == "𝐢𝐩𝐚𝐝平板高清动态壁纸"


def test_library_search_word_keeps_late_separator_phrase_intact() -> None:
    """⚠️ 阈值 6 的由来:分隔符**太靠前**时不能切 —— 会把「七宗罪、七美德…」砍成「七宗罪」(3 字)。

    这正是它**不能**复用 `douyin_leads._to_search_word` 的原因(那条按分隔符取首段),
    实测库里 8 条资源照搬会丢 3 条。
    """
    assert cp.library_search_word("七宗罪、七美德测试免费入口直达（附最新链接）") == \
        "七宗罪、七美德测试免费入口直达"


def test_library_search_word_strips_leading_noise_and_version() -> None:
    """开头口水词(紧跟标点时)与版本尾串都要剥;`亲测！` 留着搜不出东西。"""
    assert cp.library_search_word("亲测！苹果ios共享id，测试可用 10月1最新免费入口") == "苹果ios共享id"
    assert cp.library_search_word("手机警报器（警笛模拟器）2.0版") == "手机警报器"


def test_library_search_word_does_not_cut_mid_ascii_word() -> None:
    """硬切时别切在英文词中间(`pdf` 被切成 `pd`)。"""
    assert cp.library_search_word("github高性价比人生指南pdf") == "github高性价比人生指南"


def test_library_search_word_drops_generic_and_short() -> None:
    """泛化大包名(与群那条路**共用**同一份词表)与过短的都丢掉 —— 搜出来全是噪音。"""
    assert cp.library_search_word("最全文件") == ""
    assert cp.library_search_word("短的") == ""
    assert cp.library_search_word("") == ""


def test_library_search_word_drops_solicit_titles() -> None:
    """★ 招揽话术**绝不能**变成搜索词(2026-11-25 事故)。

    根因链:群里的广告帖被真转存 ⇒ 进 `recent_source_names` 词表 ⇒ 这里把它当资源名
    ⇒ presence 五板块 + 抖音线索 + 知乎**一起拿它去搜** ⇒ 搜回广告本身 ⇒ 推给客户。
    闸门放在这里 = 全部消费方**一次全挡**(它们都经这个函数出词)。
    判据与转存闸门同源(`xunlei_group.is_solicit_title`)。
    """
    assert cp.library_search_word("视频帮发，壹天三位数") == ""
    assert cp.library_search_word("注意！避免和谐看这里") == ""
    assert cp.library_search_word("🔥防失联 加群") == ""
    # 真资源照旧出词(闸门不能把正常资源也挡死)
    assert cp.library_search_word("高分韩剧《末路兼职》")


def test_library_search_word_strips_group_category_prefix() -> None:
    """群标题为排序加的**单字母分类前缀**(实测近 500 条群标题 ~19% 带)`D-` `S ` `Z《` 都不能进词。

    `AI`/`BG`/`BL` 紧贴中文时保留(可能是名字的一部分);`A`/`B` 单字母例外(疑似名字开头)。
    """
    assert cp.library_search_word("Z《主神追猎》17+露营") == "主神追猎"
    assert cp.library_search_word("S 兽王掌心宝（近20个番外）") == "兽王掌心宝"
    assert cp.library_search_word("N-那家伙是傻子（第二季03）+第一季全") == "那家伙是傻子"
    assert cp.library_search_word("C-春风渡第二季 31【第一季全🥩➕先转存✅】") == "春风渡第二季"


def test_library_search_word_strips_mid_episode_number() -> None:
    """中段集号(`顶级训犬大师14+花房18`)是进度不是名字;但**开头的 4 位年份不是集号**。

    回归(2026-12-11):`^(.{2,}?)` 版把 `2027年…` 的 `20` 当集号,切完只剩 `20` ⇒ 整条出空。
    """
    assert cp.library_search_word("D 顶级训犬大师14+花房18+卧室22+浴室19") == "顶级训犬大师"
    assert cp.library_search_word("2027年日历带农历节假日，每月一张A4可打印，2027年高清日历表（可打印）") == \
        "2027年日历带农历节假日"
    assert cp.library_search_word("最新2027年全年日历（可以免费下载保存）") == "最新2027年全年日历"


def test_library_search_word_strips_hype_and_plus_separator() -> None:
    """`➕` 必须在 emoji 剥离**之前**换成 `+`(`_EMOJI_RE` 的 `☀-➿` 区间包含 ➕)。

    且口水词要**循环剥**(`超级火闭眼` 连挂两个,只剥一次会剩 `侵蚀闭眼`)。
    这是真资源,出空是因为名字只有 2 字(长度闸),不是清洗错。
    """
    assert cp.library_search_word("侵蚀【第一季全➕第二季03】超级火闭眼👀🔥") == ""
    assert cp.library_search_word("侵蚀➕超级火闭眼") == ""   # 剥干净就是 2 字名 ⇒ 长度闸
    # 悬空 `+` 必须收掉(`_PUNCT + "＋➕+"`:ASCII 加号在 ➕→+ 之后才出现,以前漏列)
    assert cp.library_search_word("伪装直男➕超级火") == "伪装直男"


def test_library_search_word_takes_name_from_bookmark_head() -> None:
    """`《X》+长尾巴`:名字在书名号里,`》` 之后 ≥6 字的尾巴是集数/花絮说明,只取书名号内。

    旧行为只在**整名恰好是 `《…》`** 时才剥;带尾巴的整串会被留在词里
    (`《失恋歌牌》全8集高清完整版` 搜索时召不回来)。
    `高分韩剧《末路兼职》` 不以 `《` 开头 ⇒ 不受影响(见上一条)。
    """
    assert cp.library_search_word("后劲太大《失恋歌牌》全8集高清完整版") == "失恋歌牌"
    assert cp.library_search_word("《顶级训犬大师》狗哥花房18分钟") == "顶级训犬大师"


def test_library_search_word_split_editorial_pipe() -> None:
    """编辑性竖线两侧是两件事 —— 整串带 `｜` 去搜召回极差,按「左半≥3 字取左,否则取右」拆。

    ⚠️ 与 `test_library_search_word_cuts_at_separator_not_mid_phrase` 不冲突:那条的竖线
    在位置 ≥6 之后按「补充说明」切;这条是**剥完尾巴后仍整串带竖线**的最后兜底。
    """
    assert cp.library_search_word("计划日历｜2027年全年日历表打印版竖版（可下载打印）") == "计划日历"
    # 左半不足 3 字时取右半(`2026｜50款英文四线三格纸模板` 与年份前缀规则同向)
    assert cp.library_search_word("周报｜50款英文四线三格纸模板") == "50款英文四线三格纸模板"


def test_library_search_word_drops_news_headline() -> None:
    """★ 新闻/资讯标题不是资源名(2026-12-11 实测共振榜第一词就是它)。

    「东北师范大学宣布:明年将放109天超长暑假」在公众号里顺手挂了资料包盘链 ⇒ 进了资源榜;
    拿它去搜小红书/抖音只会召回新闻本身。判据:`：` + ≥20 字 + 无书名号 + 无资源信号 + 新闻动词。
    """
    assert cp.library_search_word("东北师范大学宣布：明年将放109天“超长暑假”") == ""
    # 同长度带资源信号词的(日历/模板)照旧出词 —— 闸门必须窄
    assert cp.library_search_word("2027年日历带农历节假日，每月一张A4可打印，2027年高清日历表") == \
        "2027年日历带农历节假日"


def test_library_search_word_keeps_three_char_names() -> None:
    """3 个汉字的名字(`下厨房`)是能搜的真资源 —— 以前 <4 一律丢(2026-12-11 改正)。"""
    assert cp.library_search_word("《下厨房》1-23") == "下厨房"
    assert cp.library_search_word("短的") == ""  # 2 字仍丢,口径不变


def test_library_search_word_drops_pasted_promo_and_date_titles() -> None:
    """整段粘贴的搬运话术(带 URL/话题标签/课程路径)与纯日期占位**都不出词**。

    实测 1260 条源名里这两类各占一撮:`所有资料定期更新，需要资料请登录：…`(×7)、
    `11.14🍜`(群里的每日更新占位)。判据是**样板句**,不是"含链接"——
    很多真资源标题里也带盘链(`走马上任更25 夸 http://… #走马上任#` 应出 `走马上任`)。
    """
    assert cp.library_search_word("所有资料定期更新，需要资料请登录： 🔗xm.mulupan.cn 课程路径:首页") == ""
    assert cp.library_search_word("11.14🍜") == ""
    assert cp.library_search_word("11.15（深夜🍚）") == ""
    # 带 URL/话题标签但主体是真资源 ⇒ 剥掉噪声仍出词
    assert cp.library_search_word("🔥走马上任 更25 夸 http://t.cn/AXYQvDJe #走马上任##综艺更新#") == "走马上任"


def test_library_search_word_strips_trailing_progress_before_digits() -> None:
    """`恶女得宠 1-100+番外` 剥 `+番外` 后剩 `恶女得宠1-`,必须先收末尾标点再读数字。

    否则数字规则看不见尾巴(`-`),后面再 strip 只去 `-` 留下 `1` ⇒ 出词 `恶女得宠1`(实测)。
    """
    assert cp.library_search_word("E-恶女得宠 1-100+ 番外（先转存再观看）") == "恶女得宠"


def test_library_search_word_takes_bookmark_name_after_short_comment() -> None:
    """软文把短评语挂在书名号前面(`AI漫剧推荐《玻璃房子》-17集连载`):名字在书名号里。

    判据收紧:恰好一对书名号、左前缀 ≤6 字、`》` 后还有尾巴。
    """
    assert cp.library_search_word("完成度极高《活佛济公之降龙现世》全22集4K完整版百度网盘资源") == \
        "活佛济公之降龙现世"
    assert cp.library_search_word("《三皇子来啦bg【穿成短命炮灰】更5 ? 三皇子来啦?bg") in (
        "三皇子来啦bg", "三皇子来啦bg更")  # 该源标题本身残缺(尾部 `更`),两种收法都可接受


def test_search_zhihu_raises_on_rate_limit_instead_of_empty(monkeypatch) -> None:
    """⚠️ 被限流必须**抛**,不能返回空列表冒充"没有结果"。

    否则下游 `pan_discovery.sync()` 会把"被挡住"记成 `success(候选0)`,链路看着健康、
    其实早停了(与闲鱼那次"假成功"同一类)。实测踩过:同一批词单跑能捞到链,整轮 sync 却是 0。
    """
    class _R:
        status_code = 403
        text = ""

        def json(self):
            return {}

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _R())
    with pytest.raises(cp.SearchSourceError) as ei:
        cp._search_zhihu("ck", "网盘资源")
    assert "403" in str(ei.value) and "限流" in str(ei.value)


def test_search_zhihu_raises_when_payload_has_no_data(monkeypatch) -> None:
    """知乎限流时回的是 `{"error": …}` —— 那不是"没有结果",同样是硬失败。"""
    class _R:
        status_code = 200

        def json(self):
            return {"error": {"code": 403, "message": "请求过于频繁"}}

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _R())
    with pytest.raises(cp.SearchSourceError):
        cp._search_zhihu("ck", "网盘资源")


def test_search_zhihu_empty_data_is_not_an_error(monkeypatch) -> None:
    """真的搜到 0 条(`{"data": []}`)是**正常**结果,不能抛 —— 否则每轮都误报失败。"""
    class _R:
        status_code = 200

        def json(self):
            return {"data": []}

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _R())
    assert cp._search_zhihu("ck", "网盘资源") == []


def test_微博ok为负带登录页跳转_判登录态失效(monkeypatch) -> None:
    """★★ **2026-11-18**:同一个坑在两条链上各踩一次。

    `app/services/weibo_search.py:139` 那边 2026-10-13 就把 `ok=-100` 拆成了
    「登录态失效」vs「疑似风控」两种;但 `pan_discovery` 走的**是这一份**
    (`cross_accounts._search_weibo`),当时没同步 ⇒ 一直落到兜底的
    `返回体无 statuses` 上。

    实测 11-14 起累计 **118 次**全是这个码(cookie 是 11-06 存的,早已失效),
    而那句兜底话让排查方向直接跑偏到「微博接口改版了」——
    **判据的措辞会决定下一步去修什么**。
    """
    class _R:
        status_code = 200
        text = ""

        def json(self):
            return {"ok": -100,
                    "url": "https://passport.weibo.com/sso/signin?entry=wapsso&source=wapssowb"}

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _R())
    with pytest.raises(cp.SearchSourceError) as ei:
        cp._search_weibo("ck", "网盘资源")
    msg = str(ei.value)
    assert "登录态失效" in msg, msg
    assert "Cookie" in msg, f"要说清修法是换 Cookie:{msg}"
    assert "返回体无 statuses" not in msg, "别退回那句含糊话"


def test_微博ok为负但没有登录页跳转_说疑似风控(monkeypatch) -> None:
    """反例:同样 `ok=-100` 但没有跳登录页 ⇒ **不能**说成登录态失效(会让人白重登一次)。"""
    class _R:
        status_code = 200
        text = ""

        def json(self):
            return {"ok": -100, "msg": "系统繁忙"}

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _R())
    with pytest.raises(cp.SearchSourceError) as ei:
        cp._search_weibo("ck", "网盘资源")
    msg = str(ei.value)
    assert "风控" in msg, msg
    assert "系统繁忙" in msg, "接口给的 msg 要带出来(不许吞)"
    assert "登录态失效" not in msg, f"没有证据别把它说成登录问题:{msg}"


# ---------------------------------------------------------------- B站搜视频(名字型用)

def test_search_bilibili_videos_strips_em_and_keeps_keyword(monkeypatch) -> None:
    """B站**搜视频**给名字型用:标题要剥掉 `<em>` 高亮,且**必须带 `keyword`**。

    少了 `keyword`,`resource_presence.probe` 就归不了组 → **永远是 0 条**(静默归零,
    2026-10-03 单测抓到过)。
    """
    class _R:
        def json(self):
            return {"code": 0, "data": {"result": [
                {"bvid": "BV1", "title": '<em class="keyword">网盘资源</em>火影忍者720集',
                 "author": "4K超清臻享版", "pubdate": 1759800000}]}}

    import requests
    monkeypatch.setattr(cp, "_bili_signed_get", lambda *a, **k: _R().json())
    out = cp.search_bilibili_videos("网盘资源")
    assert len(out) == 1
    assert "<em" not in out[0]["snippet"] and "火影忍者" in out[0]["snippet"]
    assert out[0]["keyword"] == "网盘资源"
    assert out[0]["url"] == "https://www.bilibili.com/video/BV1"
    #: ★ 2026-10-29:发布时间要带出来 —— 推送侧的新鲜度闸门靠它
    assert out[0]["publish_at"] == 1759800000


def test_search_bilibili_videos_reading_all_metrics(monkeypatch) -> None:
    """★ **能拿的拿**(2026-11-26):B站搜索响应里一直有 `like`,此前没读。

    `play`/`review`/`favorites`/`like` 四项同一个响应就给全了 ⇒ 全收;
    `danmaku`(弹幕)**不收** —— `metrics_md` 没有它的图标位,收了也是静默丢掉。
    """
    payload = {"code": 0, "data": {"result": [
        {"bvid": "BV2", "title": "资源", "author": "某人", "pubdate": 1759800000,
         "play": 12000, "review": 34, "favorites": 210, "like": 560,
         "danmaku": 99}]}}
    monkeypatch.setattr(cp, "_bili_signed_get", lambda *a, **k: payload)
    m = cp.search_bilibili_videos("资源")[0]["metrics"]
    assert m == {"play_count": 12000, "comment_count": 34,
                 "collected_count": 210, "liked_count": 560}, m
    assert "danmaku" not in m


def test_search_bilibili_videos_tolerates_dash_metrics(monkeypatch) -> None:
    """★ B站对个别条会把计数写成 `"--"` —— 裸 `int()` 会抛,把**整次搜索**打挂。"""
    payload = {"code": 0, "data": {"result": [
        {"bvid": "BV3", "title": "资源", "author": "某人",
         "play": 7, "review": "--", "favorites": None, "like": "--"}]}}
    monkeypatch.setattr(cp, "_bili_signed_get", lambda *a, **k: payload)
    assert cp.search_bilibili_videos("资源")[0]["metrics"] == {"play_count": 7}


def test_search_bilibili_videos_raises_on_risk_control(monkeypatch) -> None:
    """风控 `code=-412` 必须**抛**,不能返回空列表 —— 否则"被拦"会被当成"这资源没人推"。"""
    monkeypatch.setattr(cp, "_bili_signed_get",
                        lambda *a, **k: {"code": -412, "message": "请求被拦截"})
    with pytest.raises(cp.SearchSourceError) as ei:
        cp.search_bilibili_videos("网盘资源")
    assert "-412" in str(ei.value)


# ---------------------------------------------------------------- 静默失败修复(2026-10-03)

def test_search_bilibili_raises_on_risk_control(monkeypatch) -> None:
    """B站 `code=-412`(风控)必须**抛**,不能返回空列表。

    否则"被拦"与"真没新号"在运行记录里长得一模一样 —— 与已修的 `_search_zhihu` 对齐。
    """
    monkeypatch.setattr(cp, "_bili_signed_get",
                        lambda *a, **k: {"code": -412, "message": "请求被拦截"})
    with pytest.raises(cp.SearchSourceError) as ei:
        cp._search_bilibili("", "网盘资源")
    assert "-412" in str(ei.value)


def test_discover_raises_when_every_search_fails(session, monkeypatch) -> None:
    """⚠️ **全部搜索都失败 → 抛**,不能返回 `ok(新增0)`(2026-10-03 修)。

    被限流/登录失效时,`ok(新增0)` 与"真的没有新号"完全无法区分 —— 账号发现会静默停摆。
    """
    def _boom(ck, kw, limit=20):
        raise cp.SearchSourceError("B站返回 code=-412 请求被拦截")

    monkeypatch.setattr(cp, "SEARCHERS", {"bilibili": _boom})
    monkeypatch.setattr(cp, "_account_keywords", lambda *a, **k: ["词A", "词B"])
    monkeypatch.setattr("app.services.cookie_store.get_cookies", lambda s, u: {})
    with pytest.raises(cp.SearchSourceError) as ei:
        cp.discover_cross_accounts(session, 1, keywords=["占位"])
    assert "全部失败" in str(ei.value)


def test_discover_keeps_going_when_some_searches_fail(session, monkeypatch) -> None:
    """**部分**失败要保住其余产出(限速是常态,不能一失败就整轮白跑),并把失败数报出来。"""
    calls = {"n": 0}

    def _flaky(ck, kw, limit=20):
        calls["n"] += 1
        if calls["n"] == 1:
            raise cp.SearchSourceError("超时")
        return [{"uid": f"u{calls['n']}", "name": "网盘资源商行", "url": "",
                 "snippet": "", "pan_link": "", "looks_like_pan": True}]

    monkeypatch.setattr(cp, "SEARCHERS", {"bilibili": _flaky})
    monkeypatch.setattr(cp, "_account_keywords", lambda *a, **k: ["词A", "词B", "词C"])
    monkeypatch.setattr("app.services.cookie_store.get_cookies", lambda s, u: {})
    out = cp.discover_cross_accounts(session, 1, keywords=["占位"])
    assert out["status"] == "ok" and out["failed"] == 1 and out["new"] == 2


def test_cross_account_tick_records_run(session, monkeypatch) -> None:
    """⚠️ 这个作业**此前根本不写运行记录** —— 于是"它到底跑没跑"在系统里查不到。

    与 `xunlei_sync` 同型的可见性缺口(2026-10-03 一起补)。
    """
    from sqlalchemy import select
    from app.db.models import RunRecord
    import app.db as db_mod

    monkeypatch.setattr(db_mod, "get_session_local", lambda: (lambda: session))
    monkeypatch.setattr(cp, "discover_cross_accounts",
                        lambda *a, **k: {"status": "ok", "found": 3, "new": 2, "failed": 0})
    cp.cross_account_tick()
    runs = session.scalars(select(RunRecord).where(RunRecord.kind == "cross_account_discover")).all()
    assert len(runs) == 1 and runs[0].status == "success" and "新增2" in runs[0].detail


def test_cross_account_tick_records_failure(session, monkeypatch) -> None:
    """全失败(现在会抛 `SearchSourceError`)必须在运行记录里体现为 `failed`。"""
    from sqlalchemy import select
    from app.db.models import RunRecord
    import app.db as db_mod

    monkeypatch.setattr(db_mod, "get_session_local", lambda: (lambda: session))

    def _boom(*a, **k):
        raise cp.SearchSourceError("2 次搜索全部失败:B站 code=-412")

    monkeypatch.setattr(cp, "discover_cross_accounts", _boom)
    cp.cross_account_tick()
    runs = session.scalars(select(RunRecord).where(RunRecord.kind == "cross_account_discover")).all()
    assert len(runs) == 1 and runs[0].status == "failed" and "-412" in runs[0].detail


def test_兜底词表必须与_settings_默认一致() -> None:
    """★ **防漂移守卫**(2026-10-05)。

    `discover_cross_accounts` 的 `settings` 参数**没有默认值**,而调用方(含大量测试)
    常常不传 ⇒ `_account_keywords` 里那份 `_DEFAULT_BILI_KEYWORDS` **必须有,且得对**。
    ⚠️ 这条链原来就靠这个兜底工作 —— 2026-10-05 我改成轮转时**顺手去掉了它**,
    当场被 5 条测试打红(`bili_keywords` 变空 ⇒ 一个平台都没搜)。
    两处默认值飘了就会重现那种"静默什么都不做"。
    """
    from config.settings import Settings

    from app.services import cross_accounts as cp

    assert cp._DEFAULT_BILI_KEYWORDS == Settings.model_fields["cross_bili_keywords"].default, (
        "两处默认词表飘了 —— 改一处必须改另一处")
    # 窗口必须**严格小于**池子,否则没有轮转可言(每轮都用全部词 ⇒ 发现饱和)
    pool = [k.strip() for k in cp._DEFAULT_BILI_KEYWORDS.split(",") if k.strip()]
    assert cp._BILI_WINDOW < len(pool), "词池必须大于窗口,否则'轮转'是假的"


def test_settings_为_None_时也要出词() -> None:
    """反向:把兜底再去掉一次,这条必须红。"""
    from app.services import cross_accounts as cp

    assert cp._account_keywords(None, None, 3) == ["网盘资源", "夸克网盘", "百度网盘"]


class TestQueuePanLink:
    """发现到的**真盘链**必须同时进转存队列(2026-10-05)。

    ⚠️ 此前它**只被抄在账号行上**(`cross_platform_accounts.pan_link`),而那张列
    **除了本模块自己没有任何消费者** —— 于是"发现时顺手抓到的链"要么靠 `pan_discovery`
    用**另一套关键词**再搜一遍撞上,要么就永久躺在账号行里。这不是"偶尔漏",是**结构性的**:
    账号发现与资源转存是两条独立的路,唯一的交汇点纯属巧合。
    """

    def test_有盘链就入队且状态是pending(self, session) -> None:
        from app.db.models import DiscoveredPanLink
        from app.services import cross_accounts as cp

        hit = {"uid": "u1", "name": "作者甲", "url": "https://zhihu.com/a",
               "snippet": "最近爆火的<em>花少2人格测试</em>来啦",
               "pan_link": "https://pan.quark.cn/s/abc"}
        assert cp._save(session, 1, "zhihu", hit, "花少2") is True

        rows = session.scalars(select(DiscoveredPanLink)).all()
        assert len(rows) == 1, "账号入库时,它带的真盘链也要进转存队列"
        assert rows[0].origin_url == "https://pan.quark.cn/s/abc"
        assert rows[0].status == "pending", "必须是 pending,`pan_discovery` 的 backlog 才会重试它"
        assert rows[0].platform == "zhihu" and rows[0].author == "作者甲"
        # 标题要用**内容摘要**(含资源名),`already_have` 是按标题里抽的资源名去查库的;
        # 而且 HTML 高亮标签要剥掉
        assert "花少2人格测试" in rows[0].title and "<em>" not in rows[0].title

    def test_重复发现同一条链不重复入队(self, session) -> None:
        from app.db.models import DiscoveredPanLink
        from app.services import cross_accounts as cp

        hit = {"uid": "u1", "pan_link": "https://pan.quark.cn/s/abc", "name": "甲",
               "url": "u", "snippet": "s"}
        cp._save(session, 1, "zhihu", hit, "kw")
        # 换一个号、同一条链(不同回答贴了同一资源)—— 不该再插一条
        cp._save(session, 1, "zhihu", dict(hit, uid="u2"), "kw")
        assert len(session.scalars(select(DiscoveredPanLink)).all()) == 1

    def test_没有盘链就不入队(self, session) -> None:
        from app.db.models import DiscoveredPanLink
        from app.services import cross_accounts as cp

        # B站那种"号名明写网盘、但内容里没有链"的号:账号要收,但队列里不该凭空多一条
        hit = {"uid": "60000", "name": "网盘资源商行", "url": "b",
               "snippet": "网盘资源商行 多多支持", "pan_link": ""}
        assert cp._save(session, 1, "bilibili", hit, "网盘资源") is True
        assert session.scalars(select(DiscoveredPanLink)).all() == []


# ---------------------------------------------------------------------------
# ★ 2026-10-08:造词侧也要剥盘商自动尾巴(用户口径"扩展到每个盘")
# ---------------------------------------------------------------------------


def test_造词先剥盘商自动尾巴() -> None:
    """★ 在**源头**剥掉 `等N个文件`,下游就不必各自打补丁。

    不剥的后果:同一份资源造出两个搜索词(`伪装直男` / `伪装直男等2个文件`)
    ⇒ **爬两遍**(浪费一倍)、卡片上出两行、两行的链还可能一个有一个没有。
    用户口径:「并不只是这一个资源,你应该扩展到每个盘都避免这种情况」。
    """
    from app.services.cross_accounts import library_search_word

    assert library_search_word("伪装直男【更至19】(1)等2个文件") == "伪装直男"
    assert library_search_word("某某资源等2个文件") == "某某资源"
    # 裸名照旧
    assert library_search_word("伪装直男") == "伪装直男"
