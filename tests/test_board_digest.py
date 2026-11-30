"""板块日结/周结单测(2026-10-16)。

用户口径四条(见 `board_digest` 头注):各板块客户群 / 每天 08:30 与周一 09:00 /
**只讲「有什么」** / 数据源是推送台账。这份测试就是**把这四条钉住**。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import json
from datetime import datetime, time, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import SystemConfig, User
from app.services import board_digest as bd
from app.services import push_ledger as pl


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="u1", email="u1@b.c", password_hash="x", enabled=True))
    db.add(User(id=2, username="u2", email="u2@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


class _S:
    feishu_webhook = ""                       #: 主群留空 ⇒ "没群"这件事测得出来
    feishu_secret = ""
    brand_name = "念飞思雪"
    feishu_webhook_xiaohongshu = "https://example.com/xhs"
    feishu_webhook_kuaishou = "https://example.com/ks"
    board_digest_enabled = True
    board_digest_top = 8
    board_digest_boards = ""
    board_digest_weekly_cron = "3 9 * * 1"      #: 周一 = 周结日(那天不发日结)
    #: ⚠️ **默认关掉「周结日跳过日结」**(2026-10-26 实测踩到):不关的话,
    #: 这些验"日结怎么发"的用例**每逢周一必红** —— 因为今天正好是周一,
    #: `_is_weekly_day()` 为真 ⇒ 日结全跳过。**时间相关的判据必须在用例里钉死**,
    #: 否则它测的不是代码,是日历。要验跳过逻辑的用例自己打开。
    board_digest_daily_skip_on_weekly = False


def _yesterday() -> datetime:
    """窗口是**本地零点**;取昨天的中午 = 稳稳落在窗口里。"""
    return datetime.combine((datetime.now() - timedelta(days=1)).date(), time(12, 0))


def _seed(session, section, title, *, when=None, user_id=1, **kw):
    item = {"title": title}
    item.update(kw)
    return pl.record(session, user_id, section, [item], when=when or _yesterday())


class Test窗口:
    def test_日结看昨天整天(self) -> None:
        since, until, tag = bd.window_of("daily")
        today = datetime.now().date()
        assert until == datetime.combine(today, time.min), "到今天零点为止"
        assert since == until - timedelta(days=1), "整整一天"
        assert tag.startswith(today.isoformat()) and tag.endswith("daily")

    def test_周结看过去_7_天(self) -> None:
        since, until, tag = bd.window_of("weekly")
        assert (until - since).days == 7
        assert tag.endswith("weekly")

    def test_不认识的期名退回日结(self) -> None:
        """⚠️ 别让一个拼错的名字变成"抛异常 ⇒ 整轮不发"。"""
        assert bd.window_of("w33k")[2].endswith("daily")


class Test卡片口径:
    def _card(self, session, section="xiaohongshu", period="daily", top=8) -> str:
        since, until, _ = bd.window_of(period)
        data = bd.build(session, 1, section, since, until, top=top)
        return json.dumps(bd.render_card(data, period, top=top), ensure_ascii=False)

    def test_资源_作品_热度三处都在(self, session) -> None:
        _seed(session, "xiaohongshu", "花少2人格测试",
              url="https://www.xiaohongshu.com/explore/abc",
              our_url="https://pan.quark.cn/s/OUR", metrics={"liked_count": 12000})
        blob = self._card(session)
        assert "花少2人格测试" in blob
        assert "https://pan.quark.cn/s/OUR" in blob and "🔴夸克" in blob
        assert "https://www.xiaohongshu.com/explore/abc" in blob and "看作品" in blob
        assert "♥12000" in blob, "热度要进卡(客户看的就是这个)"

    def test_反复推的要有次数标记(self, session) -> None:
        for h in (9, 13, 17):
            _seed(session, "xiaohongshu", "反复推的资源",
                  when=datetime.combine(_yesterday().date(), time(h, 0)))
        blob = self._card(session)
        assert "🔁3次" in blob, "客户抱怨的就是同一条反复出现 ⇒ 次数要写在脸上"

    def test_只讲有什么_不许出现内部话(self, session) -> None:
        """★ **用户口径 ③ 的守卫**:客户群里出现的只能是"有什么"。

        失败率/覆盖率/限流/风控/登录态都是**我们自己的运维状态**;
        「我方链」三个字还会暴露运营方身份(本仓 2026-10-04 就为这两个字改过口径)。
        """
        _seed(session, "xiaohongshu", "某资源", our_url="https://pan.quark.cn/s/A")
        since, until, _ = bd.window_of("daily")
        data = bd.build(session, 1, "xiaohongshu", since, until)
        #: 把可能的脏东西塞进去,验证渲染**不会**把它们带出来
        data["items"][0]["metrics"] = {}
        blob = json.dumps(bd.render_card(data, "daily"), ensure_ascii=False)
        for bad in ("失败", "覆盖率", "限流", "风控", "未登录", "我方链", "采集", "重试"):
            assert bad not in blob, f"客户口径的卡片里不该出现「{bad}」:{blob[-300:]}"

    def test_混合清单里没链的那条要留破折号(self, session) -> None:
        """★ 2026-10-27:整块都没链时改「线索」表(见下一条),但**混合**清单里那条没链的
        仍要留「· —」—— 否则会被读成"我们忘了给它配链"。"""
        _seed(session, "xiaohongshu", "有链的资源", pan_url="https://pan.quark.cn/s/X")
        _seed(session, "xiaohongshu", "没找到链的资源")
        blob = self._card(session)
        assert "没找到链的资源 · —" in blob, blob[-400:]

    def test_超过_top_要说明还有多少(self, session) -> None:
        for i in range(5):
            _seed(session, "xiaohongshu", f"资源{i}")
        blob = self._card(session, top=3)
        assert "还有 2 个资源" in blob, "别让'只剩 3 个'与'总共就 3 个'同形"

    def test_剩下的数按资源算不按推送行数算(self, session) -> None:
        """★ 2026-10-16 预览时抓到的:同一个资源推 2 次 = 2 行,
        拿**行数**去减会算出「还有 1 条」这种鬼话(客户要的是"还有几个**资源**")。"""
        _seed(session, "xiaohongshu", "推两次的资源",
              when=datetime.combine(_yesterday().date(), time(9)))
        _seed(session, "xiaohongshu", "推两次的资源",
              when=datetime.combine(_yesterday().date(), time(19)))
        blob = self._card(session, top=1)
        assert "还有" not in blob, f"只有一个资源,不该说'还有':{blob[-300:]}"

    def test_对标作品那条链来自_sample_urls(self, session) -> None:
        """★ 那条链的原帖链在 `sample_urls`(list)里 —— 不认它,这一列恒 `—`。

        ⚠️ 这里面还带着"**空串要跳过**"那一半:`sample_urls` 里源没给链时是空串,
        取到空串等于这一列还是点不动。
        """
        _seed(session, "xiaohongshu", "某资源",
              sample_urls=["", "https://www.xiaohongshu.com/explore/xyz"])
        since, until, _ = bd.window_of("daily")
        card = bd.render_card(bd.build(session, 1, "xiaohongshu", since, until), "daily")
        cells = [c["elements"][0]["text"]["content"]
                 for row in card["elements"] if row.get("tag") == "column_set"
                 for c in row["columns"]]
        assert "[▶ 看作品](https://www.xiaohongshu.com/explore/xyz)" in cells

    def test_公众号死链不许进日结卡(self, session) -> None:
        """★ 2026-11-25:**日结卡是第四条客户可见出口**,也要过 `is_usable_mp_url`。

        公众号 App 路的 `originalId` 拼成 75 字符 token,打开是微信「参数错误」页。
        台账里那行 `url` 就是它 ⇒ 日结「▶ 看作品」原样发出去,等于每份日结都在
        把客户往错误页送。判据只认 `mp.weixin.qq.com/s/`,别的板块(小红书/抖音)
        的链**不许**被波及 —— 下面两条正反样本分别钉住这两半。
        """
        _seed(session, "wechat", "好链文", url="https://mp.weixin.qq.com/s/FZd_K4FKBiDA3u1Q9XIrsg")
        _seed(session, "wechat", "死链文", url="https://mp.weixin.qq.com/s/" + "WR1" + "x" * 72)
        since, until, _ = bd.window_of("daily")
        card = bd.render_card(bd.build(session, 1, "wechat", since, until), "daily")
        cells = [c["elements"][0]["text"]["content"]
                 for row in card["elements"] if row.get("tag") == "column_set"
                 for c in row["columns"]]
        assert "[▶ 看作品](https://mp.weixin.qq.com/s/FZd_K4FKBiDA3u1Q9XIrsg)" in cells
        assert not any("WR1" in c for c in cells), f"死链不许出现在卡里:{cells}"

    def test_没登记的板块名也用自己发得出去(self, session) -> None:
        """新板块**没登记进 `BOARD_LABELS`** 时,不许因此发不出去(宁可名字是原键)。"""
        _seed(session, "newboard", "某资源")
        assert bd.board_label("newboard") == "newboard"
        assert "某资源" in self._card(session, section="newboard")

    def test_周结标题与日结不同(self, session) -> None:
        _seed(session, "xiaohongshu", "某资源")
        assert "昨日汇总" in self._card(session, period="daily")
        assert "本周汇总" in self._card(session, period="weekly")


class Test完整发送:
    """★★ 2026-10-25 用户口径改判:「**每日总结发完整的,不要再省略了**」。

    2026-10-16 定的是「列 top 个 + 一句『还有 N 个资源』」(当时抱怨信息太多)。
    现在反过来:**宁可长,不许缺**。所以这里钉三件事 ——
      ① `board_digest_top=0` 真的等于"全部",**不会被 `or 8` 吃掉**(那是本仓的老坑);
      ② 一个板块塞不下一张卡时**分成多张**,但内容一条不少;
      ③ 分卡时**全部发成功才打标**,否则客户会收到「第 1/3 部分」后再也等不到后两张。
    """

    def _rows(self, card) -> list[str]:
        """卡片里**数据行**的第一列原始文本(含序号前缀)。表头那一行也要剔掉。"""
        out = [c["elements"][0]["text"]["content"]
               for row in card["elements"] if row.get("tag") == "column_set"
               for c in row["columns"][:1]]
        return [x for x in out if x not in ("**资源**", "**线索**")]


    def test_top_0_等于全部_而且不会被_or_8_吃掉(self, session, monkeypatch) -> None:
        from app.services import feishu_client

        box: list[dict] = []

        class _C:
            def __init__(self, webhook, secret):
                pass

            def send_card(self, card):
                box.append(card)
                return True

        class _S0(_S):
            board_digest_top = 0          #: ★ 就是这一行 —— 旧代码 `or 8` 会把它变成 8

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        for i in range(12):
            _seed(session, "xiaohongshu", f"资源{i}")
        bd.run_board_digest_all_users("daily", settings=_S0(), session=session)
        assert len(box) == 1, f"12 个资源该在一张卡里发完,实际 {len(box)} 张"
        names = self._rows(box[0])
        assert len(names) == 12, f"只发了 {len(names)} 条 ⇒ 又被截断了:{names}"
        blob = json.dumps(box[0], ensure_ascii=False)
        assert "还有" not in blob, "完整发送时不该再说「还有 N 个资源」"

    def test_卡片按热度排序并带序号(self, session) -> None:
        """★ 2026-10-26 用户口径:「每日总结里按热度排序,让用户更好的观看」。

        ① 热的那条排第一(哪怕它只被推过一次);② 每行带序号,读起来像榜单;
        ③ 排序规则**写在脸上**(不然"排后面"会被读成"不重要")。
        """
        _seed(session, "xiaohongshu", "很火的资源", metrics={"liked_count": 100000})
        _seed(session, "xiaohongshu", "没人看的资源")
        since, until, _ = bd.window_of("daily")
        card = bd.render_card(bd.build(session, 1, "xiaohongshu", since, until),
                              "daily", top=0)
        blob = json.dumps(card, ensure_ascii=False)
        assert "按热度排序" in blob, "排序规则必须写在卡片上"
        rows = self._rows(card)
        assert rows[0].startswith("**1.**") and "很火的资源" in rows[0], rows
        assert rows[1].startswith("**2.**") and "没人看的资源" in rows[1], rows

    def test_分卡时序号要接着上一张走(self, session, monkeypatch) -> None:
        """分 3 张卡时序号应是 1-4 / 5-8 / 9-12,而不是每张都从 1 开始
        (否则客户会以为有三份不同的榜单)。"""
        from app.services import feishu_client

        cards: list[dict] = []

        class _C:
            def __init__(self, webhook, secret):
                pass

            def send_card(self, card):
                cards.append(card)
                return True

        class _S2(_S):
            board_digest_top = 0
            board_digest_max_rows_per_card = 5

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        for i in range(12):
            _seed(session, "xiaohongshu", f"资源{i}")
        bd.run_board_digest_all_users("daily", settings=_S2(), session=session)
        assert len(cards) == 3, len(cards)
        firsts = [self._rows(c)[0].split(".")[0].strip("*") for c in cards]
        assert firsts == ["1", "5", "9"], firsts

    def test_超过每卡行数就分多张_但一条不少(self, session, monkeypatch) -> None:
        from app.services import feishu_client

        box: list[dict] = []

        class _C:
            def __init__(self, webhook, secret):
                pass

            def send_card(self, card):
                box.append(card)
                return True

        class _S2(_S):
            board_digest_top = 0
            board_digest_max_rows_per_card = 5

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        for i in range(12):
            _seed(session, "xiaohongshu", f"资源{i}")
        assert bd.run_board_digest_all_users("daily", settings=_S2(), session=session) == 1
        assert len(box) == 3, f"12 条 / 每卡 5 条 ⇒ 该分 3 张,实际 {len(box)}"
        names = [n for card in box for n in self._rows(card)]
        assert len(names) == 12 and len(set(names)) == 12, f"分卡后内容缺了/重了:{names}"
        heads = [json.dumps(card, ensure_ascii=False) for card in box]
        assert all("第 " in h and "部分" in h for h in heads), "分卡必须在标题上写清第几部分"
        assert "还有" not in "".join(heads), "分卡不等于省略,不许出现「还有 N 个」"

    def test_分卡中途失败就不打标_下次整期重发(self, session, monkeypatch) -> None:
        from app.services import feishu_client

        calls = {"n": 0}

        class _C:
            def __init__(self, webhook, secret):
                pass

            def send_card(self, card):
                calls["n"] += 1
                return calls["n"] < 2          #: 第 2 张失败

        class _S2(_S):
            board_digest_top = 0
            board_digest_max_rows_per_card = 5

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        for i in range(12):
            _seed(session, "xiaohongshu", f"资源{i}")
        assert bd.send_digest(session, 1, "xiaohongshu", "daily", _S2()) is False
        assert session.get(SystemConfig, "bd_sent_daily_xiaohongshu") is None, (
            "只发了第 1/3 部分就打标 ⇒ 客户永远收不到后两张")


class Test零盘链板块用线索表:
    """★ 2026-10-27 用户口径:「一个有内容一个无内容的」。

    实测:`douyin_peer` 昨日 61 条 / 本周 285 条,**有盘链 0 条** —— 而 `weibo_peer` 是
    82% / 69%。用「资源表」渲染它,资源列就是一整列「· —」,客户看到的是**一张空卡**。
    ⇒ 整块都没有盘链时,表头改「线索」、行里不挂破折号、并明说「暂无盘链、点看作品」。
    """

    def _blob(self, session, section="douyin_peer") -> str:
        since, until, _ = bd.window_of("daily")
        card = bd.render_card(bd.build(session, 1, section, since, until), "daily", top=0)
        return json.dumps(card, ensure_ascii=False)

    def test_整块没盘链就改成线索表(self, session) -> None:
        _seed(session, "douyin_peer", "某剧的推广视频", url="https://www.douyin.com/video/1")
        _seed(session, "douyin_peer", "另一个推广视频", url="https://www.douyin.com/video/2")
        blob = self._blob(session)
        assert "**线索**" in blob, "表头必须是「线索」而不是「资源」"
        assert "个线索" in blob, "头部计数也要跟着改"
        assert "本板块本轮是线索" in blob and "暂无盘链" in blob, blob[:400]
        assert "· —" not in blob, "整列破折号正是「看起来没内容」的来源"

    def test_有盘链的板块仍然用资源表(self, session) -> None:
        _seed(session, "douyin_peer", "带链的资源", pan_url="https://pan.quark.cn/s/A")
        blob = self._blob(session)
        assert "**资源**" in blob and "个线索" not in blob


class Test转存断档期仍按资源渲染:
    """★★ 2026-11-30(P0-2):盘满三天,`pan_url` 恒空 —— 但条目本身**带着源链**。

    旧判据只看 `pan_url` ⇒ 那种板块被当成「线索表」,资源列只剩名字,
    客户看到的像"这批没有资源",而同期实测 76% 的文章有源盘链。
    ⇒ 判据补上 `src_pan_url`,行里把源链给出去并标「⏳未转存」。
    """

    def _blob(self, session, section="wechat") -> str:
        since, until, _ = bd.window_of("daily")
        card = bd.render_card(bd.build(session, 1, section, since, until), "daily", top=0)
        return json.dumps(card, ensure_ascii=False)

    def test_只有源链的板块仍算资源(self, session) -> None:
        _seed(session, "wechat", "某剧全集",
              src_pan_url="https://pan.quark.cn/s/SRC_ONLY")
        blob = self._blob(session)
        assert "**资源**" in blob, "有源链就是有资源,不许退成线索表"
        assert "个线索" not in blob and "本板块本轮是线索" not in blob

    def test_源链要可点并标未转存(self, session) -> None:
        _seed(session, "wechat", "某剧全集",
              src_pan_url="https://pan.quark.cn/s/SRC_ONLY")
        blob = self._blob(session)
        assert "[某剧全集](https://pan.quark.cn/s/SRC_ONLY)" in blob, \
            "客户手上唯一能点的就是这条链,点不动等于没给"
        assert "⏳未转存" in blob, "要说清'还没转好',别让客户以为是我们的转存链"
        assert "· —" not in blob, "有链还挂破折号 = 前后自相矛盾"

    def test_我方链优先_源链不抢位(self, session) -> None:
        """有转存链时资源列仍是它(🔴),源链只在**没有**我方链时顶上。"""
        _seed(session, "wechat", "某剧全集",
              pan_url="https://pan.quark.cn/s/OUR_A",
              src_pan_url="https://pan.quark.cn/s/SRC_ONLY")
        blob = self._blob(session)
        assert "https://pan.quark.cn/s/OUR_A" in blob and "🔴夸克" in blob
        assert "https://pan.quark.cn/s/SRC_ONLY" not in blob, \
            "两个链同时出现,客户不知道该点哪个"

    def test_客户口径里不许出现源链这两个内部字(self, session) -> None:
        _seed(session, "wechat", "某剧全集",
              src_pan_url="https://pan.quark.cn/s/SRC_ONLY")
        blob = self._blob(session)
        for bad in ("源链", "我方链", "转存率"):
            assert bad not in blob, f"客户群里的卡片不该出现「{bad}」:{blob[-300:]}"



class Test发送与幂等:
    @pytest.fixture
    def sent(self, monkeypatch):
        """打桩飞书:记下 (webhook, card),`fail_hooks` 里的 hook 返回失败。"""
        from app.services import feishu_client

        box = {"calls": [], "fail_hooks": set()}

        class _C:
            def __init__(self, webhook, secret):
                self.hook = webhook

            def send_card(self, card):
                box["calls"].append((self.hook, card))
                return self.hook not in box["fail_hooks"]

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        return box

    def test_空窗口不发(self, session, sent) -> None:
        """纪律 1:那个板块昨天没内容 ⇒ **不发空卡**。"""
        assert bd.send_digest(session, 1, "xiaohongshu", "daily", _S()) is False
        assert sent["calls"] == []

    def test_没配群的不发(self, session, sent) -> None:
        _seed(session, "zhihu", "知乎那边发现的资源")   # `_S` 里没有 zhihu 的 webhook
        assert bd.send_digest(session, 1, "zhihu", "daily", _S()) is False
        assert sent["calls"] == []

    def test_同一期同一个群只发一次(self, session, sent) -> None:
        _seed(session, "xiaohongshu", "某资源")
        assert bd.send_digest(session, 1, "xiaohongshu", "daily", _S()) is True
        assert bd.send_digest(session, 1, "xiaohongshu", "daily", _S()) is False
        assert len(sent["calls"]) == 1, "重启/补跑不许把汇总重发一遍"

    def test_发送失败_不打标_下次还能补(self, session, sent) -> None:
        """★ 失败就标"已发"= 那个群**这一天永远收不到**汇总(静默丢一整天)。"""
        _seed(session, "xiaohongshu", "某资源")
        sent["fail_hooks"].add("https://example.com/xhs")
        assert bd.send_digest(session, 1, "xiaohongshu", "daily", _S()) is False
        assert session.get(SystemConfig, "bd_sent_daily_xiaohongshu") is None
        sent["fail_hooks"].clear()
        assert bd.send_digest(session, 1, "xiaohongshu", "daily", _S()) is True

    def test_日结与周结各自记各自的(self, session, sent) -> None:
        _seed(session, "xiaohongshu", "某资源")
        assert bd.send_digest(session, 1, "xiaohongshu", "daily", _S()) is True
        assert bd.send_digest(session, 1, "xiaohongshu", "weekly", _S()) is True
        assert len(sent["calls"]) == 2


class Test作业入口:
    def test_只给有台账且有群的板块发(self, session, monkeypatch) -> None:
        from app.services import feishu_client

        calls: list[str] = []

        class _C:
            def __init__(self, webhook, secret):
                self.hook = webhook

            def send_card(self, card):
                calls.append(self.hook)
                return True

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        _seed(session, "xiaohongshu", "小红书那边的")
        _seed(session, "kuaishou", "快手那边的")
        _seed(session, "zhihu", "知乎那边的")          # 没配群 ⇒ 不发
        n = bd.run_board_digest_all_users("daily", settings=_S(), session=session)
        assert n == 2 and sorted(calls) == ["https://example.com/ks", "https://example.com/xhs"]
        note = session.query(models.RunRecord).filter_by(kind="board_digest_daily", user_id=1).one().detail
        assert "已发:kuaishou,xiaohongshu" in note and "zhihu(无群)" in note
        #: ★ 台账行数必须写出来:「一个群都没发」可能是"真没内容",也可能是"台账没在记" ——
        #: 带上这个数,后一种才有机会被发现(本仓母题:别让两种情况同形)。
        assert "台账3行" in note

    def test_没发成功的要在运行记录里显形(self, session, monkeypatch) -> None:
        """⚠️ 与「这个板块本来就没内容」必须分得开(本仓母题:没做成 ≠ 没做)。"""
        from app.services import feishu_client

        class _C:
            def __init__(self, webhook, secret):
                self.hook = webhook

            def send_card(self, card):
                return self.hook != "https://example.com/ks"

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        _seed(session, "xiaohongshu", "成")
        _seed(session, "kuaishou", "败")
        assert bd.run_board_digest_all_users("daily", settings=_S(), session=session) == 1
        note = session.query(models.RunRecord).filter_by(kind="board_digest_daily", user_id=1).one().detail
        assert "**未发:kuaishou**" in note

    def test_白名单生效(self, session, monkeypatch) -> None:
        from app.services import feishu_client

        calls: list[str] = []

        class _C:
            def __init__(self, webhook, secret):
                self.hook = webhook

            def send_card(self, card):
                calls.append(self.hook)
                return True

        class _S2(_S):
            board_digest_boards = "kuaishou"

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        _seed(session, "xiaohongshu", "不该发")
        _seed(session, "kuaishou", "该发")
        bd.run_board_digest_all_users("daily", settings=_S2(), session=session)
        assert calls == ["https://example.com/ks"]

    def test_总开关关掉就一条都不发(self, session, monkeypatch) -> None:
        from app.services import feishu_client

        monkeypatch.setattr(feishu_client, "FeishuClient",
                            lambda *a, **k: pytest.fail("关掉了就不该建客户端"))

        class _S3(_S):
            board_digest_enabled = False

        _seed(session, "xiaohongshu", "某资源")
        assert bd.run_board_digest_all_users("daily", settings=_S3(), session=session) == 0

    def test_只给启用用户发(self, session, monkeypatch) -> None:
        from app.services import feishu_client

        class _C:
            def __init__(self, webhook, secret):
                pass

            def send_card(self, card):
                return True

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        session.get(User, 2).enabled = False
        session.commit()
        _seed(session, "xiaohongshu", "u1 的", user_id=1)
        _seed(session, "xiaohongshu", "u2 的", user_id=2)
        assert bd.run_board_digest_all_users("daily", settings=_S(), session=session) == 1


def _patch_send(monkeypatch, fail_hooks=()) -> list[str]:
    """打桩飞书,返回被调到的 webhook 列表(`fail_hooks` 里的返回失败)。"""
    from app.services import feishu_client

    calls: list[str] = []

    class _C:
        def __init__(self, webhook, secret):
            self.hook = webhook

        def send_card(self, card):
            calls.append(self.hook)
            return self.hook not in fail_hooks

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    return calls


class Test周结日不发日结:
    """★ 用户口径(2026-10-16)「**可以按照你的建议来进行**」:周结日**不发**日结 ——
    周结的窗口(过去 7 天)已经包含昨天 ⇒ 那天两张卡是把同一批资源说两遍,
    而客户抱怨的恰恰是消息太多。
    """

    MON = datetime(2026, 10, 19, 8, 32)     # 2026-10-19 是周一(周结日)
    TUE = datetime(2026, 10, 20, 8, 32)
    SUN = datetime(2026, 10, 18, 12, 0)

    def test_星期从周结的_cron_读_不写死周一(self) -> None:
        """⚠️ 判据只能有一处:改 cron 就等于改行为,别再抄一份"周一"常量。"""
        class _S1(_S):
            board_digest_weekly_cron = "3 9 * * 1"

        class _S2(_S):
            board_digest_weekly_cron = "3 9 * * sun"

        assert bd._weekly_dow(_S1()) == 0
        assert bd._weekly_dow(_S2()) == 6
        assert bd._is_weekly_day(_S1(), self.MON) is True
        assert bd._is_weekly_day(_S1(), self.TUE) is False

    def test_cron_读不出来就照常发_不许静默停掉日结(self) -> None:
        """⚠️ 宁可多发一条消息,也不要因为一行 cron 被改写就把日结**静默停掉**。"""
        class _S4(_S):
            board_digest_weekly_cron = "写坏了"

        assert bd._weekly_dow(_S4()) is None
        assert bd._is_weekly_day(_S4(), self.MON) is False

    def test_周一日结不发_但要留下原因(self, session, monkeypatch) -> None:
        calls = _patch_send(monkeypatch)

        class _Skip(_S):
            #: 本用例验的就是"周结日跳过日结"这条开关 —— 显式打开(`_S` 默认已关)
            board_digest_daily_skip_on_weekly = True

        pl.record(session, 1, "xiaohongshu", [{"title": "周日的资源"}], when=self.SUN)
        assert bd.run_board_digest_all_users("daily", settings=_Skip(), session=session,
                                             now=self.MON) == 0
        assert calls == []
        note = session.query(models.RunRecord).filter_by(
            kind="board_digest_daily", user_id=1).one().detail
        assert "周结日" in note, f"「没日结」必须与「日结坏了」分得开:{note}"

    def test_周二日结照常发(self, session, monkeypatch) -> None:
        calls = _patch_send(monkeypatch)
        pl.record(session, 1, "xiaohongshu", [{"title": "周一的资源"}],
                  when=datetime(2026, 10, 19, 12))
        assert bd.run_board_digest_all_users("daily", settings=_S(), session=session,
                                             now=self.TUE) == 1
        assert calls == ["https://example.com/xhs"]

    def test_周结日那天周结自己照发(self, session, monkeypatch) -> None:
        calls = _patch_send(monkeypatch)
        pl.record(session, 1, "xiaohongshu", [{"title": "周日的资源"}], when=self.SUN)
        assert bd.run_board_digest_all_users("weekly", settings=_S(), session=session,
                                             now=self.MON) == 1
        assert calls == ["https://example.com/xhs"]

    def test_开关关掉就回到天天发(self, session, monkeypatch) -> None:
        """可回退:不想"周一少一条"就把它改 False。"""
        class _S5(_S):
            board_digest_daily_skip_on_weekly = False

        calls = _patch_send(monkeypatch)
        pl.record(session, 1, "xiaohongshu", [{"title": "周日的资源"}], when=self.SUN)
        assert bd.run_board_digest_all_users("daily", settings=_S5(), session=session,
                                            now=self.MON) == 1
        assert calls == ["https://example.com/xhs"]


def test_digest_groups_rows_by_niche(session) -> None:
    """★ 2026-10-30 用户「日结也按赛道分组」:漫剧/短剧不能把资料软件淹掉。"""
    _seed(session, "douyin_peer", "《某剧》第2集")
    _seed(session, "douyin_peer", "四级真题 pdf")
    since, until, _ = bd.window_of("daily", datetime.now())
    data = bd.build(session, 1, "douyin_peer", since, until, top=0)
    card = bd.render_card(data, "daily", top=0)
    blob = json.dumps(card, ensure_ascii=False)
    assert "**赛道**" in blob, "卡头要写赛道构成"
    assert "**▍" in blob, "每组要有小标题(div,不是 column_set)"
    #: 序号连续,不因分组重来
    assert "**1.**" in blob and "**2.**" in blob


# ---------------------------------------------------------------------------
# 板块去向:管理群板块 / 中文名(2026-11-24)
#
# ⚠️ 钉的是**一次已经发生的错发**:`demand_watch` 的四张卡(需求名/最新大瓜/求1型/
# 新名字)按用户口径「先收集数据**发到管理群**」走 `webhook_for(settings, "admin")`,
# 但它们记的台账 `section='douyin'` —— 而 `board_digest._hook_for` 只查
# `_SECTION_WEBHOOK`(没有 `douyin`)⇒ `platform_webhook` 回空 ⇒ **回落主群 = 客户群**。
# 2026-11-24 08:32 的运行记录:`已发:…,douyin,…` 那一张就是发进客户群的内部大瓜汇总。
# ---------------------------------------------------------------------------

class Test板块去向:
    def test_管理群板块的日结也去管理群(self) -> None:
        """`douyin`(大瓜)的内容卡发管理群 ⇒ 日结必须同样去管理群,不许回落主群。"""
        class _SAdmin(_S):
            feishu_webhook = "https://example.com/main"          #: 客户主群:**已配**
            feishu_webhook_admin = "https://example.com/admin"

        assert bd._hook_for(_SAdmin(), "douyin") == "https://example.com/admin"
        #: 不是管理群的板块照旧按专属群 / 主群解析 —— 别把整条规则改成"全都发管理群"
        assert bd._hook_for(_SAdmin(), "xiaohongshu") == "https://example.com/xhs"
        assert bd._hook_for(_SAdmin(), "zhihu") == "https://example.com/main"

    def test_管理群没配时才回落主群(self) -> None:
        """管理群没配 = 老行为(宁可发错群,也别静默丢掉一整天的汇总)。"""
        class _SNoAdmin(_S):
            feishu_webhook = "https://example.com/main"
            feishu_webhook_admin = ""

        assert bd._hook_for(_SNoAdmin(), "douyin") == "https://example.com/main"

    def test_大瓜日结不落主群(self, session, monkeypatch) -> None:
        """端到端:台账里只有 `douyin` 时,被调到的 webhook 只能是管理群。"""
        class _SAdmin(_S):
            feishu_webhook = "https://example.com/main"
            feishu_webhook_admin = "https://example.com/admin"

        calls = _patch_send(monkeypatch)
        _seed(session, "douyin", "终于见到网恋男友了 #白虎喵")
        assert bd.run_board_digest_all_users("daily", settings=_SAdmin(), session=session) == 1
        assert calls == ["https://example.com/admin"], "内部大瓜汇总发进了客户主群"

    def test_大瓜板块有中文名(self) -> None:
        """⚠️ 没登记时标题直接显示英文 `douyin`(实测 08:32 那张)。"""
        assert bd.board_label("douyin") == "抖音大瓜"
        assert bd.board_label("xunlei_group") == "迅雷群资源"
        #: 相邻的同行群板块名不许被挤掉
        assert bd.board_label("douyin_peer") == "抖音"

    def test_大瓜与同行群不是同一条(self, session) -> None:
        """`douyin`(大瓜,管理群)与 `douyin_peer`(同行资源,客户群)**两个 section**,
        日结各自一张、各自打标 —— 别合并成一张发给一个群。"""
        _seed(session, "douyin", "求1型大瓜")
        _seed(session, "douyin_peer", "《某剧》第2集")
        since, until, _ = bd.window_of("daily")
        a = bd.build(session, 1, "douyin", since, until)
        b = bd.build(session, 1, "douyin_peer", since, until)
        assert a["label"] == "抖音大瓜" and b["label"] == "抖音"
        assert a["resources"] == 1 and b["resources"] == 1
