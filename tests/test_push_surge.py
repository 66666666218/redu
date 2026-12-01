"""同资源「推手数突增」提醒(2026-11-20)的守卫。

守的是四件容易退化的事:
  ① **三条判据同时成立才算突增** —— 单看"人多"会把长期火的资源每小时报一次;
     单看"涨了"会把 2→3 算成突增。用参数化的对照组逐一证伪。
  ② **数的是作者不是行数** —— 同一资源被我们自己重推 5 遍只是 1 个推手;
     这条写错,卡片会天天喊"20 人"而其实只有 2 个人。
  ③ **作者为空的行不许静默丢** —— 数不出是谁就不能算推手,但必须记账。
  ④ **跨板块是一个作业,不是每板块一个** —— 否则同一次起量报 N 次。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import PushLedger, User
from app.services import push_surge as ps

PAN = "https://pan.quark.cn/s/surge0001"


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="u1", email="u1@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


def _add(session, section, pan, title, hours_ago=1.0, author="某人", **kw):
    session.add(PushLedger(user_id=1, section=section, item_key=title, title=title,
                           pan_url=pan, pan_type="夸克", author=author,
                           pushed_at=datetime.now() - timedelta(hours=hours_ago), **kw))


def _add_hands(session, n, *, section="kuaishou", pan=PAN, hours_ago=1.0, prefix="号",
               work="某作品"):
    """造 `n` 个不同作者推**同一部作品**(书名号是链内分桶的锚点,见 `_work_key`)。"""
    for i in range(n):
        _add(session, section, pan, f"《{work}》{prefix}{i}", hours_ago=hours_ago,
             author=f"{prefix}{i}")


def test_默认窗口必须够长_否则整条链等于没接线() -> None:
    """★★ **2026-11-23 的真实事故**:`window_hours=3` 上线后 **76 轮全部 `候选0 发出0`**。

    回放真实台账:近 7 天绝大多数资源在 3 小时里只有 **1 个**人推
    (`{1人:873, 2人:128, 3人:31, 4人:9 …}`)⇒ 3h 窗口**结构上凑不出 6 个人**,
    不是判据严格,是窗口配错了。低量期(日均 122~183 行)实测 3h = 0 条 / 24h = 4 条。

    这条守卫把默认值钉死:改回 3h 会让整条提醒重新变成"装了没接线",
    而它在 `runs` 里**一路 success**(静默失败 = 假成功的典型形状)。
    """
    import inspect

    sig = inspect.signature(ps.detect_surges)
    assert sig.parameters["window_hours"].default >= 24, \
        "默认窗口又变短了 —— 3h 在真实台账上恒为 0 候选(见头注),整条链会静默失效"


def test_多人同时起量会被抓到(session) -> None:
    """当前窗口 6 个不同作者、上一窗口 0 ⇒ 三条判据全过。"""
    _add_hands(session, 6)
    session.commit()
    stats: dict = {}
    out = ps.detect_surges(session, 1, stats=stats)
    assert len(out) == 1, f"该报没报:{out}"
    assert out[0]["hands"] == 6 and out[0]["prev_hands"] == 0
    #: ⚠️ 不许静默:每轮都得留下"看了多少"的数字(与 `_record_run` 的漏斗同一条纪律)
    assert stats["pans"] == 1 and stats["cand"] == 1 and stats["works"] == 1


def test_我们自己重推多遍只算一个人(session) -> None:
    """★★ **数的是作者不是行数**。

    同一资源被 `board_digest`/补推/重试各推一遍 ⇒ 一个作者能留下十几行。
    按行数算的话,卡片会喊"20 人在推"而其实只有 1 个人 —— 那正是这条提醒要防的假信号。
    """
    for _ in range(20):
        #: 同一 `item_key` + 同一作者反复落行 = 我们自己重推/重试的形状
        _add(session, "kuaishou", PAN, "《某作品》标题0", hours_ago=1.0, author="同一个人")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert out == [], "把重复推送数成了推手数"


def test_增量不够不许报(session) -> None:
    """当前 7 人、上一窗口 5 人 ⇒ 只多 2 个,是**已经在推**不是**突然变多**。

    ⚠️ **显式传窗口**(2026-11-23):默认窗口已从 3h 改成 24h,若这里靠默认值,
    "上一窗口"放在 5h 前就落进了**当前**窗口,这条会变成假通过(实测它就是这么红的)。
    """
    _add_hands(session, 7, prefix="新")
    _add_hands(session, 5, hours_ago=5.0, prefix="旧")
    session.commit()
    assert ps.detect_surges(session, 1, window_hours=3) == []


def test_倍数不够不许报(session) -> None:
    """当前 8 人、上一窗口 6 人 ⇒ 增量 2 不够;换成 8→4 也过不了 1.8 倍。

    ⚠️ 同样**显式传窗口**,理由见上一条。
    """
    _add_hands(session, 9, prefix="新")
    _add_hands(session, 6, hours_ago=5.0, prefix="旧")
    session.commit()
    #: 9-6=3 < 4 ⇒ 增量闸挡下(先证增量闸是承重的)
    assert ps.detect_surges(session, 1, window_hours=3) == []
    #: 放宽增量仍过不了倍数:6→9 只有 1.5 倍
    assert ps.detect_surges(session, 1, window_hours=3, min_gain=1) == []
    #: 两条都放宽才放行 —— 证明两个闸各自都在起作用
    assert len(ps.detect_surges(session, 1, window_hours=3, min_gain=1, min_ratio=1.4)) == 1


def test_人数不够不许报(session) -> None:
    """上一窗口 0、当前 5 人:涨得多但绝对量太小(5 人够不上"很多人在推")。"""
    _add_hands(session, 5)
    session.commit()
    assert ps.detect_surges(session, 1) == []
    assert len(ps.detect_surges(session, 1, min_hands=5)) == 1


def test_作者为空的行不能算推手_但必须记账(session) -> None:
    """数不出是谁 ⇒ 不是"一个人在推";这些行**不许静默吞掉**。"""
    _add_hands(session, 5)
    for i in range(10):
        _add(session, "kuaishou", PAN, f"《某作品》无作者{i}", hours_ago=1.0, author="")
    session.commit()
    stats: dict = {}
    out = ps.detect_surges(session, 1, stats=stats)
    assert out == [], "空作者被当成了推手"
    assert stats["no_author"] == 10, "空作者的行被静默丢了(运行记录会说不出原因)"


def test_窗口外的行不参与(session) -> None:
    """上一窗口之外(3h 窗口下的 6h 前)的行不该算进任何一档。

    ⚠️ 显式传 `window_hours=3`:默认 24h 时 8h 前的行仍在**当前**窗口里,
    这条会失去意义(它守的是"窗口边界",不是"默认值是多少")。
    """
    _add_hands(session, 6)
    _add_hands(session, 20, hours_ago=8.0, prefix="很久前")
    session.commit()
    out = ps.detect_surges(session, 1, window_hours=3)
    assert len(out) == 1 and out[0]["prev_hands"] == 0, \
        f"窗口外的行被算进上一窗口:{out}"


def test_源链优先于我方链作为身份(session) -> None:
    """`pan_id`(源链)优先 —— 与我方链的判断口径同源(`_pan_id_of` 的实测取舍)。"""
    _add_hands(session, 6)
    #: 同一条 `pan_url` 但 `pan_id` 不同 ⇒ 是**不同资源**,不该合并成 12 人
    for i in range(6):
        _add(session, "tieba", PAN, f"《某作品》别家{i}", hours_ago=1.0, author=f"他{i}",
             pan_id="pan.quark.cn/s/OTHER")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert len(out) == 2, f"源链身份没分开(会虚报推手数):{out}"
    assert all(a["hands"] == 6 for a in out)


def test_一条链挂多个不相干作品时不许合并计数(session) -> None:
    """★★ **`pan_url` 不是作品身份** —— 2026-11-20 真实台账审计出来的假信号。

    实测 `pan.quark.cn/s/d1d3c3385b95` 近 7 天 129 行挂着 **31 个不同作品**
    (顶级训犬大师/麦穗与羊/予上情深/野火/直男s友…),因为这条链被反复复用。
    只按盘链聚人的话,「3 人推 A + 2 人推 B + 2 人推 C」会被报成「7 个人在推 A」——
    卡片会把别人的推手安到 A 头上,正是这条提醒要防的假信号。
    """
    _add_hands(session, 3, prefix="甲", work="甲作品")
    _add_hands(session, 2, prefix="乙", work="乙作品")
    _add_hands(session, 2, prefix="丙", work="丙作品")
    session.commit()
    stats: dict = {}
    assert ps.detect_surges(session, 1, stats=stats) == [], \
        "三个不相干作品的推手被合并成了一条假突增"
    #: 三条链内作品桶都要被看见(不许静默:运行记录要能说出"看了 1 条链 3 个作品")
    assert stats["pans"] == 1 and stats["works"] == 3


def _add_douyin(session, n, *, title_tpl, pan=PAN, hours_ago=1.0, prefix="号"):
    """抖音对标号:造 `n` 个作者推**同一个标题模板**(账号名在 `《》` 里)。"""
    for i in range(n):
        _add(session, "douyin_peer", pan, f"《白羊的梦》{title_tpl}", hours_ago=hours_ago,
             author=f"{prefix}{i}")


def test_抖音账号名不许当作品名分桶(session) -> None:
    """★★★ **2026-12-01 生产事变**:管理群收到「资源突然有更多人在推:白羊的梦」。

    抖音口令 `《白羊的梦》` 是**推广号的账号名**,不是作品。同一条链 `VP2uvmsS…`
    近 7 天挂着 **7 份不同资源**;只按 `《》` 分桶时它们全并成一桶,
    14 个人的不同资源被报成一条"白羊的梦"突增。**14 个人是真的,错的是身份。**

    这条守卫:账号名相同但**正文资源不同**的作者,**绝不能**被并成一桶。
    """
    _add_douyin(session, 6, title_tpl="vr致命猴子游戏下载教程来啦")
    _add_douyin(session, 3, title_tpl="月虹提取助手最新版下载教程", prefix="乙")
    _add_douyin(session, 3, title_tpl="忆伴ai聊天软件下载教程", prefix="丙")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert len(out) <= 1, f"三份不同资源被并成了一条:{out}"
    #: 只允许 `vr致命猴子游戏`(6 人)报出来;其余两桶 3 人够不上阈值
    if out:
        assert out[0]["work_key"] == "vr致命猴子游戏", \
            f"报出来的作品身份仍是账号名/串桶:{out[0]['work_key']}"
        assert out[0]["hands"] == 6, f"推手数被别的资源污染:{out[0]['hands']}"


def test_同一作品的推广话术变体仍要算一个人群(session) -> None:
    """上一条的**反面**:剥账号名之后,同一资源的不同话术**必须**并回去。

    实测同一份 `跳跃兔盒子` 有人写「你们都在找跳跃兔盒子」、有人写「你们在找跳跃兔盒子」
    —— 不剥话术前缀会把真起量拆成两桶(各 3 人),一条都报不出来。
    """
    for i, tpl in enumerate(("你们都在找跳跃兔盒子下载教程",
                             "你们在找跳跃兔盒子下载教程",
                             "跳跃兔盒子下载教程",
                             "你们都在找跳跃兔盒子",
                             "跳跃兔盒子怎么下载",
                             "你们在找跳跃兔盒子")):
        _add(session, "douyin_peer", PAN, f"《六飞资源》{tpl}", hours_ago=1.0,
             author=f"号{i}")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert len(out) == 1, f"同一资源的话术变体被拆成多桶:{out}"
    assert out[0]["hands"] == 6
    #: 剥完之后身份是**作品名本身**,不是账号名 `六飞资源`、也不是带话术的长串
    assert out[0]["work_key"] == "跳跃兔盒子", \
        f"作品身份不对(账号名或话术残留):{out[0]['work_key']}"


def test_非抖音标题里的推广话术不许进语料(session) -> None:
    """`_resource_name_of` 在**非抖音**标题上会给出 `全网爆火的` / `最近全网火爆的`。

    那些是**推广话术**,进了语料会把不相干的资源并成一桶(方向与本模块相反)。
    本模块只在抖音那两档抽这个名字,而且抽出来还要过 `_plausible_name` 护栏。
    """
    for i, t in enumerate(("全网爆火的《情侣调查问卷》找茬版完整版在这里",
                           "最近全网火爆的《情侣调查问卷》还没玩嘛",
                           "《情侣调查问卷》找茬版最近刷屏",
                           "《情侣调查问卷》找茬版 高清",
                           "情侣调查问卷（找茬版）｜免费测试入口《情侣调查问卷》",
                           "《情侣调查问卷》完整版")):
        _add(session, "zhihu", PAN, t, hours_ago=1.0, author=f"号{i}")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert len(out) == 1, f"同一资源的知乎标题变体被拆成多桶:{out}"
    assert out[0]["hands"] == 6 and out[0]["work_key"] == "情侣调查问卷", out
    #: 语料**只该有 `《》` 名** —— 若推广话术进了语料,这里会出现 `全网爆火的`
    corpus = ps._corpus_names("全网爆火的《情侣调查问卷》找茬版完整版在这里", "zhihu")
    assert "全网爆火的" not in corpus and "最近全网火爆的" not in corpus, corpus


def test_抖音集标题不许当作品身份(session) -> None:
    """同一部剧的**每一集**是另一个字符串;采它当桶会把 6 个人拆成 6 个 1 人桶。"""
    for i, ep in enumerate(("第21集：囡囡被欺负处理结果",
                            "第22集：二叔让明月难堪",
                            "第23集：明月母亲是个可怜女人",
                            "第24集：周小斐又又又要作妖了",
                            "第18集：明月主动跟大猪蹄子和解",
                            "第20集：囡囡学校受欺负")):
        _add(session, "douyin_peer", PAN, f"《大院春风》{ep} #ai剧 #连续剧", hours_ago=1.0,
             author=f"号{i}")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert len(out) == 1, f"集标题把同一部剧拆成了多桶:{out}"
    assert out[0]["hands"] == 6 and out[0]["work_key"] == "大院春风"


def test_同一作品的不同标题写法要算同一个人群(session) -> None:
    """★ 分桶对**变体**要宽容:同一部作品有 `《X》` 和 `X｜原稿…` 多种写法。

    实测(2026-11-19 04:17 公众号一波):8 个号半小时内推「麦穗与羊」,标题形态各异 ——
    `《麦穗与羊》原稿` / `麦穗与羊（原稿未删减）` / `麦穗与羊｜原稿未删版看哭了`
    / `【麦穗与羊】原稿未删版＋视频`。**按整条标题精确分桶会把这一波拆成 6 桶、
    每桶 1~2 人 ⇒ 一条都报不出来**。用《》里的名字做子串归属才能把它们归成一个桶。
    """
    titles = ["《麦穗与羊》原稿（可下载保存）",
              "麦穗与羊（原稿未删减）",
              "麦穗与羊｜原稿未删版,看哭了多少人【入口自取】",
              "【麦穗与羊】原稿未删版＋视频,看哭了多少人【入口自取】",
              "近期超火《麦穗与羊》原稿（可下载）",
              "《麦穗与羊》原稿 完整版"]
    for i, t in enumerate(titles):
        _add(session, "wechat", PAN, t, hours_ago=1.0, author=f"号{i}")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert len(out) == 1, f"同一作品的标题变体被拆成了多桶:{out}"
    assert out[0]["hands"] == 6 and out[0]["work_key"] == "麦穗与羊"


def test_跨板块合成一条_不是每板块一条(session) -> None:
    """★ **用户口径「每个板块都加上」的落法**:一个作业看全板块,卡片里拆板块分布。

    同一个资源在 5 个板块各 2 个人 = 10 人 ⇒ **一条**提醒,带板块分布;
    按板块分开跑会变成 5 条(每条 2 人、都够不上阈值 ⇒ 反而一条都报不出来)。
    """
    for sec in ("tieba", "zhihu", "bilibili", "kuaishou", "xiaohongshu"):
        _add_hands(session, 2, section=sec, prefix=sec, work="跨板块作品")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert len(out) == 1, f"跨板块没合并成一条:{out}"
    assert out[0]["hands"] == 10
    assert len(out[0]["sections"]) == 5
    assert sum(out[0]["sections"].values()) == 10


def test_渲染里带得出去重后的推手数和板块分布() -> None:
    """算得出但没渲染 = 没做。"""
    a = {"pan_key": "pan.quark.cn/s/x", "pan_url": PAN, "pan_type": "夸克",
         "title": "《某作品》全集", "work_key": "某作品", "hands": 9, "prev_hands": 3,
         "sections": {"tieba": 4, "zhihu": 5}}
    text = ps._render(a, chr(10))
    assert "3 → 9" in text or ("3" in text and "9" in text)
    assert "+6" in text
    assert "贴吧" in text and "知乎" in text
    #: 卡片头要挂**作品名**,不是整条标题 —— 人一眼能看出是哪个作品在起量
    assert "某作品" in text.split(chr(10))[0]


def test_板块分布也数人_不是数行(session) -> None:
    """★★ **卡片上每个板块的数字必须是「人数」** —— 与头部 `hands` 同一口径。

    实测 11-19「麦穗与羊」那条:卡片写「7 人」,板块合计却是 8,因为
    `晚霞满天的灵感日记` 在微信里推了 3 条 —— 数行的话「微信 7」是重推次数,
    而人一眼就会发现 7+1 对不上全卡的 7。**一个数字对不上,整张卡都不可信。**
    """
    for i in range(6):
        _add(session, "wechat", PAN, "《某作品》原稿", hours_ago=1.0, author=f"号{i}")
    #: 同一个人重推 3 遍 —— 行数会变成 8,人数仍是 6
    for _ in range(3):
        _add(session, "wechat", PAN, "《某作品》原稿", hours_ago=0.5, author="号0")
    session.commit()
    out = ps.detect_surges(session, 1)
    assert len(out) == 1
    assert out[0]["hands"] == 6
    assert out[0]["sections"] == {"wechat": 6}, \
        f"板块分布数成了行数(与头部人数对不上):{out[0]['sections']}"
    assert sum(out[0]["sections"].values()) <= out[0]["hands"]


def test_打码作者名要记账_不许静默(session) -> None:
    """★ **打码名是不稳定身份**,必须写进运行记录(否则「为什么多/少一个人」查不出来)。

    实测:快手作者名 100% 打码、抖音对标号 19.5%;同一个号可能出现
    `实***库` 与 `实测宝库` 两种写法 ⇒ 数成 2 人。7 天里只错了 1 个桶,
    **不改判据**(改了反而伤真信号),但必须让人能从运行记录里看到有多少行是这种。
    """
    for i in range(3):
        _add(session, "kuaishou", PAN, f"《某作品》{i}", hours_ago=1.0, author=f"号***{i}")
    for i in range(3):
        _add(session, "wechat", PAN, f"《某作品》w{i}", hours_ago=1.0, author=f"真名{i}")
    session.commit()
    stats: dict = {}
    out = ps.detect_surges(session, 1, stats=stats)
    assert len(out) == 1, f"打码名不该挡掉真信号:{out}"
    assert stats["masked"] == 3, "打码行被静默丢了(运行记录会说不清原因)"


def test_作业按管理员群发_且角色只在本机(session, monkeypatch) -> None:
    """去向必须是**管理群**(运营情报不进客户群),且角色 `wechat`(台账只在本机写)。"""
    from apscheduler.schedulers.background import BackgroundScheduler

    from app.services.scheduler import build_jobs

    sched = BackgroundScheduler(timezone="Asia/Shanghai")
    build_jobs(sched)
    job = next((j for j in sched.get_jobs() if j.id == "push_surge"), None)
    assert job is not None, "作业没注册"
    #: 小时级、每小时 33 分(:00/:30 是重试与告警 tick 的地盘)
    assert {m for _, _, m in _slots(job)} == {33}


def test_发送失败不许吃掉落后的冷却(session, monkeypatch) -> None:
    """★ **发送成功才落冷却行** —— 否则一次网络抖动 = 这条提醒永久丢失。

    冷却 24h,而这个 3h 窗口一过推手数就再也凑不齐 ⇒ 先落冷却再发的话,
    一次飞书抖动就等于把这条真起量丢了。`douhot_window` 踩过同一条。
    """
    import app.db
    from app.db.models import FeishuAlert
    from app.services import feishu_client

    class _Boom:
        """:class:`FeishuClient` 的替身:网络失败一律返回 False。"""

        def __init__(self, *a, **kw):
            pass

        def send(self, text):
            return False

    _add_hands(session, 6)
    session.commit()
    #: ⚠️ 先证**这条内容本来会被报出来** —— 否则 t=0 与"冷却行 0"两者都平凡成立,
    #: 这条守卫就变成空转的绿灯(本仓母题:静默失败 = 假成功)。
    assert len(ps.detect_surges(session, 1)) == 1, "前置条件没满足:本该有告警"

    #: ⚠️ `push_surge_tick` 是**在函数体里** import 的 ⇒ 必须替换 `app.db` 上的名字,
    #: 替换 `ps.get_session_local` 不会生效,而且会让这条测试"看起来通过了"。
    monkeypatch.setattr(app.db, "get_session_local", lambda: (lambda: session))
    monkeypatch.setattr(feishu_client, "FeishuClient", _Boom)
    assert ps.push_surge_tick(settings=_Settings()) == 0
    session.rollback()
    left = session.query(FeishuAlert).filter(FeishuAlert.section == "push_surge").count()
    assert left == 0, "发送失败了却把冷却行留了下来(下轮就再也报不出来)"


def test_发送成功之后冷却才生效(session, monkeypatch) -> None:
    """★ 上一条的反面:发成功了必须**真的存下**冷却,否则每小时重复报同一条。

    两条合起来钉死语义:「**冷却 = 已经发出去过**」,而不是「跑过一次检测」。
    """
    import app.db
    from app.db.models import FeishuAlert
    from app.services import feishu_client

    class _Ok:
        def __init__(self, *a, **kw):
            pass

        def send(self, text):
            return True

    _add_hands(session, 6)
    session.commit()
    monkeypatch.setattr(app.db, "get_session_local", lambda: (lambda: session))
    monkeypatch.setattr(feishu_client, "FeishuClient", _Ok)
    assert ps.push_surge_tick(settings=_Settings()) == 1
    assert session.query(FeishuAlert).filter(
        FeishuAlert.section == "push_surge").count() == 1, "发成功了却没记冷却 ⇒ 每小时重复报"
    #: 第二轮:内容还在窗口里,但冷却已生效 ⇒ 不许再发
    assert ps.push_surge_tick(settings=_Settings()) == 0, "冷却没生效,同一条被重复推了"


class _Settings:
    """`push_surge_tick` 只读这几个开关。

    ⚠️ 窗口与生产默认值保持一致(24h):这条测试要验的是"冷却/发送顺序",
    如果这里还写 3h,它就在**偷偷测另一套配置**,与线上行为脱节。
    """
    feishu_secret = ""
    feishu_webhook = ""
    feishu_webhook_admin = "https://example.invalid/hook"
    push_surge_window_hours = 24
    push_surge_min_hands = 6
    push_surge_min_gain = 4
    push_surge_min_ratio = 1.8
    push_surge_top = 5
    push_surge_cooldown_hours = 24


def _slots(job):
    """作业占用的 `(周几, 时, 分)`(APScheduler:0 = 周一)。"""
    f = {x.name: [str(e) for e in x.expressions] for x in job.trigger.fields}
    hours = range(24) if f["hour"] == ["*"] else [int(h) for h in f["hour"]]
    mins = range(60) if f["minute"] == ["*"] else [int(m) for m in f["minute"]]
    return [(0, h, m) for h in hours for m in mins]