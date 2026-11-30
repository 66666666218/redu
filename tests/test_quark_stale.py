"""夸克「N 天内没检测到有人在发」清理判据(2026-11-30)。

**为什么单独立文件**:这条判据是**删除**的前置,判错会误删客户手上的资源。
用户口径里有三个容易各写一半的点,这里逐条钉住:
  · 集数不同 = 不同资源(`60集` / `40集` / `更新至20集` / `第二季` 各算各的);
  · 「没检测到」按**名字**匹配,短名不匹配 ⇒ 会低估,已明说;
  · 批量版(`grouped_hits`)与逐个版(`recent_hit`)必须**逐字一致**(剪枝用了两次实测翻车换来的)。

实测背景(2026-11-30,盘上 1558 个顶层条目 × 近 7 天 3814 条源标题):
  · 朴素逐个匹配 6 分钟以上;批量 + 可证必要条件剪枝后几秒;
  · 第一版按首字分桶剪枝 ⇒ 60 条探针 5 条与朴素版不同(短名字近似匹配可跨首字)⇒ 已撤掉;
  · 第一版 `numbers_of` 不剥 `_4K` ⇒ 盘名恒多一个数字 `4`,整批影视目录一条都不中;
  · 第一版 `same_stale_resource` 无条件退到 `resource_library.same_resource` ⇒
    `（2008）` vs `（2013）` 被判同一资源(那个函数把括号连同集数一起剥了)。
"""
import os
from datetime import datetime, timedelta

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.services import quark_stale as q  # noqa: E402


class TestNumberIdentity:
    def test_集数不同就是两个资源(self) -> None:
        assert not q.same_stale_resource("某剧（60集）", "某剧（40集）")

    def test_连载进度不豁免(self) -> None:
        """用户 2026-11-30 口径:不做"更新至"进度豁免。"""
        assert not q.same_stale_resource("某剧 更新至20集", "某剧 更新至40集")

    def test_年份不同就是两个资源(self) -> None:
        assert not q.same_stale_resource("恶作剧之吻（2008）", "恶作剧之吻（2013）")

    def test_季数不同就是两个资源(self) -> None:
        assert not q.same_stale_resource("某剧 第二季", "某剧 第四季")

    def test_只有一边有数字不算冲突(self) -> None:
        """裸名 vs 带集数的标题 —— 广泛存在于监控源里,必须认成同一个。"""
        assert q.same_stale_resource("恶作剧之吻", "恶作剧之吻（2013）")

    def test_数字一致就能匹配(self) -> None:
        assert q.same_stale_resource("35.婆婆，来吃瓜了（60集）", "婆婆来吃瓜了60集")

    def test_格式标注里的数字不是集数(self) -> None:
        """⚠️ 实测:`_4K` 的 `4` 若进身份档 ⇒ 盘名恒多一个数字,整批影视目录一条都不中。"""
        assert q.signature("某剧（60集）_4K") == q.signature("某剧（60集）")
        assert q.signature("某剧 2160P 第二季") == q.signature("某剧 第二季")


class TestCanon:
    def test_竖线排版与拉丁前缀剥干净(self) -> None:
        assert q.canon("Z_浙丨約丨量丨更丨新丨1627丨集_4K") == "浙约量更新1627集"

    def test_序号前缀只在短数字后剥(self) -> None:
        assert q.strip_seq_prefix("35.婆婆来吃瓜了") == "婆婆来吃瓜了"
        assert q.strip_seq_prefix("11.2 po") == "11.2 po"   #: `11` 不是编号

    def test_扩展名与副本后缀不是身份(self) -> None:
        assert q.canon("某剧完结.zip") == q.canon("某剧完结")
        assert q.canon("某剧完结_2") == q.canon("某剧完结")

    def test_canon_幂等(self) -> None:
        n = "Z_浙丨約丨量丨更丨新丨1627丨集_4K"
        once = q.canon(n)
        assert q.canon(once) == once


class TestBatchMatchesNaive:
    """批量版必须与逐个版**逐字一致** —— 剪枝只许用可证必要条件。"""

    def _sources(self):
        now = datetime(2026, 11, 30, 12, 0, 0)
        return [
            ("某剧（60集）更新至60集", now - timedelta(days=1)),
            ("浙约量更新1627集", now - timedelta(days=2)),
            ("短剧朝朝入梦", now - timedelta(days=3)),
            ("无关标题", None),
        ]

    def test_批量与逐个同结论(self) -> None:
        names = ["某剧（40集）", "Z_浙丨約丨量丨更丨新丨1627丨集_4K", "朝朝入梦", "完全没出现过的剧"]
        src = self._sources()
        batch = q.grouped_hits(names, src)
        for n in names:
            assert batch[n] == q.recent_hit(n, src), n

    def test_数字冲突的不许命中(self) -> None:
        src = self._sources()
        assert q.recent_hit("某剧（40集）", src) is None


class TestClassify:
    def test_匹配不到就删(self) -> None:
        """用户 2026-11-30 口径「也删(按字面)」。"""
        assert q.classify("某剧", is_dir=True, last_hit=None, weak=False) == (True, "")

    def test_窗口内有人发就留(self) -> None:
        ts = datetime(2026, 11, 29)
        d, why = q.classify("某剧", is_dir=True, last_hit=ts, weak=False)
        assert not d and "有人发" in why

    def test_单个文件不删(self) -> None:
        assert q.classify("封面.jpg", is_dir=False, last_hit=None, weak=False)[0] is False

    def test_弱模式名不删(self) -> None:
        assert q.classify("测试", is_dir=True, last_hit=None, weak=True)[0] is False
