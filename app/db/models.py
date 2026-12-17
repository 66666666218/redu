"""多租户 ORM 模型(数据均以 `user_id` 隔离)。

- `User` / `UserCookie`:用户与用户自行配置的各平台 Cookie。
- 监控数据表(WeiboHotItem / WeiboTrend / XianyuItem / XianyuDaily /
  DouhotWord / DouhotAlerted / AlertRecord / RunRecord)全部带 `user_id`。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    and_,
    text,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement

from app.db.database import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(128), unique=True, index=True, nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16), default="user")   # admin/operator/user
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    smtp_host: Mapped[str | None] = mapped_column(String(128), nullable=True)   # 用户自定义SMTP(可选)
    smtp_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    smtp_user: Mapped[str | None] = mapped_column(String(128), nullable=True)
    smtp_pass: Mapped[str | None] = mapped_column(String(255), nullable=True)
    smtp_from: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reset_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reset_expires: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    cookies: Mapped[list[UserCookie]] = relationship(back_populates="user", cascade="all, delete-orphan")


class UserCookie(Base):
    __tablename__ = "user_cookies"
    __table_args__ = (UniqueConstraint("user_id", "platform", name="uq_user_platform"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(32))  # weibo/baidu/douyin/goofish
    cookie: Mapped[str] = mapped_column(Text())        # 加密存储
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)

    user: Mapped[User] = relationship(back_populates="cookies")


class HotSourceItem(Base):
    """多平台热榜统一表(v2.2.0 命门自持热榜源体系;bilibili/douban 自研 + newsnow 长尾)。

    每轮全量快照(同 weibo_hot_items 模式),retention 治理(cleanup_old_data)覆盖。
    """

    __tablename__ = "hot_source_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)   # bilibili/douban/zhihu/...
    rank: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(500))
    url: Mapped[str] = mapped_column(String(700), default="")
    extra: Mapped[str] = mapped_column(String(200), default="")
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    # **内容自身的发布时间**(2026-10-06)。⚠️ 与 `captured_at`(我们抓到的时刻)是两个东西:
    # 只有它才是新鲜度的真依据 —— 老帖被反复扫到时,`captured_at` 照样是"刚刚"。
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WeiboHotItem(Base):
    __tablename__ = "weibo_hot_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(500))
    heat: Mapped[int] = mapped_column(Integer, default=0)
    rank: Mapped[int] = mapped_column(Integer, default=0)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class BaiduHotItem(Base):
    """百度热搜条目(多租户,按 user 隔离;见 doc/dev.md §5.2b)。"""

    __tablename__ = "baidu_hot_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(500))
    heat: Mapped[int] = mapped_column(Integer, default=0)   # 热度值
    rank: Mapped[int] = mapped_column(Integer, default=0)
    url: Mapped[str] = mapped_column(String(500), default="")
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class WeiboTrend(Base):
    __tablename__ = "weibo_trends"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    keyword: Mapped[str] = mapped_column(String(500))
    source: Mapped[str] = mapped_column(String(32))
    growth: Mapped[float | None] = mapped_column(Float, nullable=True)
    slope: Mapped[float | None] = mapped_column(Float, nullable=True)
    rising: Mapped[bool] = mapped_column(Boolean, default=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class XianyuItem(Base):
    __tablename__ = "xianyu_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    item_id: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(500))
    price: Mapped[str] = mapped_column(String(64), default="")
    seller: Mapped[str] = mapped_column(String(128), default="")
    pic: Mapped[str] = mapped_column(String(500), default="")
    hit_keywords: Mapped[int] = mapped_column(Integer, default=0)
    best_rank: Mapped[int] = mapped_column(Integer, default=0)
    keywords: Mapped[str] = mapped_column(String(500), default="")
    # 行情三件套:**搜索响应自带**(2026-10-03 发现于 fishTags),不必打详情接口 → 绕开滑块
    want_count: Mapped[int] = mapped_column(Integer, default=0)   # 想要数(需求端热度)
    sold_price: Mapped[str] = mapped_column(String(32), default="")  # 到手价(价位行情用,好解析)
    tags: Mapped[str] = mapped_column(String(255), default="")     # 其他标签(降价%/发货速度…)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class DouhotWord(Base):
    __tablename__ = "douhot_words"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(128))
    score: Mapped[float] = mapped_column(Float, default=0)
    rising_ratio: Mapped[float] = mapped_column(Float, default=0)
    rising_speed: Mapped[str] = mapped_column(String(64), default="")
    trend_len: Mapped[int] = mapped_column(Integer, default=0)
    latest_value: Mapped[float] = mapped_column(Float, default=0)
    trend_delta: Mapped[float] = mapped_column(Float, default=0)
    query_day: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class DouhotAlerted(Base):
    __tablename__ = "douhot_alerted"
    __table_args__ = (UniqueConstraint("user_id", "title", name="uq_douhot_user_title"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(128))
    alerted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class HotWordSeen(Base):
    """「形态词探针」见过的**搜索词**(2026-11-10)。

    用途只有一个:**差分** —— 新事件必须靠"这个词我们以前没见过"认出来。
    没有这张表,每轮扫到的 200+ 个词会原样重推,4 小时一轮就是一天 6 次。

    ⚠️ 为什么不用 `douhot_words`:那张表存的是**榜内**内容词日快照(`query_day` 日级),
    而这里的词绝大多数**从没进过榜**(实测「只忍」系列一直在榜外),两者语义不同。

    ⚠️ **保留期由调用方控制**(按 `seen_at` 删旧行),这张表会持续变大。
    """

    __tablename__ = "hot_word_seen"
    __table_args__ = (UniqueConstraint("user_id", "word", name="uq_hot_word_seen_user_word"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    word: Mapped[str] = mapped_column(String(128), index=True)
    #: 第一次见到它的时刻 = **这个事件的发现时间**(不是它的发布时间)。
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    #: 最近一次见到(用来判"它还活着吗",以及清理)。
    last_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    #: 第一次见到时的峰值量,便于回看"当时多大"。
    peak: Mapped[float] = mapped_column(Float, default=0)
    #: 靠哪个形态词捞到的(`后续`/`回应`…),可回溯。
    carrier: Mapped[str] = mapped_column(String(32), default="")
    #: ★ **拿去过 `douyin_leads` 当搜索词的时刻**(2026-11-12)。NULL = 还没喂过搜索。
    #: 没有 它,"探针词喂搜索"就分不清"喂过没产出"与"从没喂过"—— 而这两者的下一步
    #: 完全不同(前者是换词,后者是接线没生效)。
    fed_search_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AlertRecord(Base):
    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    section: Mapped[str] = mapped_column(String(32), default="")   # weibo/xianyu/douhot
    keyword: Mapped[str] = mapped_column(String(500))
    reason: Mapped[str] = mapped_column(Text(), default="")
    triggered_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class RunRecord(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    run_id: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(32))      # weibo/xianyu/douhot
    status: Mapped[str] = mapped_column(String(16), default="running")
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    # ⚠️⚠️ **这一列从来没被写过(2026-10-07 实测全表 100% 为 NULL)**,也**没有任何读取方** ——
    # `_record_run` 是在作业**跑完之后**才被调用的,它只写 `started_at`(= 落记录的时刻,
    # 严格说是**结束**时刻,名字也是错的)。所以「这次跑了多久」这个维度**结构上就缺失**,
    # 想量侵占风险(比如"模拟器作业占着库多久")时拿不到数。
    # ⇒ **别查 `finished_at`**(你会得到一片 NULL,还以为是"没跑完");
    #   作业级时长看 `JobHeartbeat.last_duration_ms`(由 `scheduler._safe` 计时写入)。
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    detail: Mapped[str] = mapped_column(Text(), default="")


class UserSchedule(Base):
    """每用户每板块的采集频率(见 doc/dev.md §6)。

    调度器每分钟扫一次:`enabled` 且距 `last_run_at` 已满 `interval_minutes` 的就跑。
    改频率后下一分钟即生效(读的是库,不需要重建调度作业)。
    """

    __tablename__ = "user_schedules"
    __table_args__ = (UniqueConstraint("user_id", "section", name="uq_schedule_user_section"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    section: Mapped[str] = mapped_column(String(32))   # weibo/xianyu/douhot
    interval_minutes: Mapped[int] = mapped_column(Integer, default=30)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class XianyuDaily(Base):
    """闲鱼商品每日快照:想要数/浏览量/类目等,用于今日vs昨日与类目分布。"""

    __tablename__ = "xianyu_daily"
    __table_args__ = (UniqueConstraint("user_id", "item_id", "snap_date", name="uq_xy_item_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    item_id: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(500))
    category: Mapped[str] = mapped_column(String(64), default="")
    price: Mapped[str] = mapped_column(String(64), default="")
    want_count: Mapped[int] = mapped_column(Integer, default=0)   # 想要数
    collect_count: Mapped[int] = mapped_column(Integer, default=0)  # 收藏数
    sold_count: Mapped[int] = mapped_column(Integer, default=0)   # 已售/出单量
    view_count: Mapped[int] = mapped_column(Integer, default=0)  # 浏览量
    seller_fans: Mapped[int] = mapped_column(Integer, default=0)  # 卖家粉丝
    # 这行的来源:`search` = 每轮搜索免费带回来的热度(想要数,95% 覆盖);
    # `detail` = 深采详情接口补全的(含收藏/出单/浏览量,但受滑块限制)。
    # 同日同商品只有一行(唯一约束),靠它判优先级:**detail 不被 search 覆盖**。
    source: Mapped[str] = mapped_column(String(16), default="detail")
    tags: Mapped[str] = mapped_column(String(255), default="")
    snap_date: Mapped[str] = mapped_column(String(16))            # YYYY-MM-DD
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


# 与各板块的时间窗口、最近两批榜单和每日快照查询共用。主键索引仍用于取最近记录。
TREND_WINDOW_INDEXES = (
    Index("ix_weibo_user_captured", WeiboHotItem.user_id, WeiboHotItem.captured_at),
    Index("ix_baidu_user_captured", BaiduHotItem.user_id, BaiduHotItem.captured_at),
    Index("ix_douhot_user_created", DouhotWord.user_id, DouhotWord.created_at),
    Index("ix_xianyu_user_date", XianyuDaily.user_id, XianyuDaily.snap_date),
)


# 榜单查询和索引使用相同的排序规则，同分时保留先入库的记录在前。
DOUHOT_SCORE_ORDER = (DouhotWord.score.desc(), DouhotWord.id.asc())
XIANYU_HOT_ORDER = (XianyuItem.hit_keywords.desc(), XianyuItem.best_rank.asc(), XianyuItem.id.asc())
DASHBOARD_INDEXES = (
    Index("ix_douhot_user_score", DouhotWord.user_id, *DOUHOT_SCORE_ORDER),
    Index("ix_xianyu_user_rank", XianyuItem.user_id, *XIANYU_HOT_ORDER),
)


class DouhotWatch(Base):
    """关键词监控:用户自选板块 + 榜单类型 + 关键词(微博/闲鱼/抖音/百度通用)。

    不加数据库唯一约束:同一关键词可在不同板块同时监控,去重靠 `get_watch`。
    历史表曾有 `(user_id, list_type, keyword)` 唯一约束,已在 _migrate 中去除
    (否则跨板块同词会 UNIQUE 冲突)。
    """

    __tablename__ = "douhot_watch"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    section: Mapped[str] = mapped_column(String(16), default="douhot")  # weibo/xianyu/douhot/baidu
    list_type: Mapped[str] = mapped_column(String(32))  # word(内容词)/search(搜索榜);微博/闲鱼/百度固定 word
    keyword: Mapped[str] = mapped_column(String(128))
    filter_keyword: Mapped[str] = mapped_column(String(64), default="")  # 只监控标题含该词的主题(每个关键词独立,默认空=不过滤)
    date_window: Mapped[int | None] = mapped_column(Integer, default=None)  # 监控时段(小时):1/24/72/168=近1h/近1天/近3天/近7天;None=按榜单默认
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class DouhotWatchSnap(Base):
    """关键词监控快照(每次采集的记录)。

    `entry_title` 用于**榜单定向搜索**类关注(搜索/视频/话题):一次采集会把搜出的
    多个相关主题各存一条(每条 entry_title=该主题标题),从而逐条追踪趋势;
    内容词(word)类单值,entry_title 留空。
    """

    __tablename__ = "douhot_watch_snap"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    section: Mapped[str] = mapped_column(String(16), default="douhot")
    list_type: Mapped[str] = mapped_column(String(32))
    keyword: Mapped[str] = mapped_column(String(128), index=True)
    entry_title: Mapped[str] = mapped_column(String(255), default="")  # 命中条目标题(榜单搜索类每条一记录;内容词留空)
    score: Mapped[float] = mapped_column(Float, default=0)   # 该榜中的得分
    rank_now: Mapped[int] = mapped_column(Integer, default=0)  # 当前排名(0=未上榜)
    trend_growth: Mapped[float] = mapped_column(Float, default=0)  # 该主题(窗口)趋势增长,由 trends 序列算出
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


WATCH_SERIES_INDEX = Index(
    "ix_watch_snap_series", DouhotWatchSnap.user_id, DouhotWatchSnap.section,
    DouhotWatchSnap.list_type, DouhotWatchSnap.keyword, DouhotWatchSnap.id,
)


# 全站内容词先按标题取最高分。新表用复合索引的首列支持按标题查找，旧表保留原索引。
HOT_WORD_INDEX = Index("ix_douhot_title_score", DouhotWord.title, DouhotWord.score)


class FeishuAlert(Base):
    """飞书实时提醒去重记录:同一 (用户, 板块, 话题) 在冷却期内只推一次,防刷屏。"""

    __tablename__ = "feishu_alerts"
    __table_args__ = (UniqueConstraint("user_id", "section", "title", name="uq_feishu_alert"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    section: Mapped[str] = mapped_column(String(32))   # weibo/xianyu/douhot
    title: Mapped[str] = mapped_column(String(500))
    reason: Mapped[str] = mapped_column(String(255), default="")
    alerted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class DouhotWindowSnap(Base):
    """抖音关键词**多窗口**热度快照(与 DouhotWatchSnap 单窗口互补,独立表零侵入)。

    每个监控词每轮采集**同时**拉多个时间窗(默认近1h=1 + 近1天=24,见 DOUHOT_WINDOW_WINDOWS),
    各窗一条快照 → 同一关键词跨窗口对比找趋势(1h 激增=爆发 / 1h 降温=回落 / 1天冷1h起=新起势)。

    `entry_title`=该窗口命中条目标题(内容词留空);`captured_at` 同一轮共享一批时间戳。
    """

    __tablename__ = "douhot_window_snap"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    list_type: Mapped[str] = mapped_column(String(32), default="word")
    keyword: Mapped[str] = mapped_column(String(128), index=True)
    entry_title: Mapped[str] = mapped_column(String(255), default="")
    window: Mapped[int] = mapped_column(Integer, default=24)   # 小时:1=近1h, 24=近1天
    score: Mapped[float] = mapped_column(Float, default=0)
    rank_now: Mapped[int] = mapped_column(Integer, default=0)
    trend_growth: Mapped[float] = mapped_column(Float, default=0)  # 该窗口由 trends 序列算的增长率
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class WechatArticle(Base):
    """公众号文章(暂供内容选题分析;等接入带流量的 API 后扩展流量字段)。"""

    __tablename__ = "wechat_articles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    author: Mapped[str] = mapped_column(String(128), default="")   # 公众号名(对标号)
    title: Mapped[str] = mapped_column(String(500))
    content: Mapped[str] = mapped_column(Text(), default="")
    url: Mapped[str] = mapped_column(String(500), default="")
    publish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    # ---- 监听/同步扩展(2026-09-07)----
    source: Mapped[str] = mapped_column(String(16), default="manual")     # manual/listen/sync
    benchmark_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 来自哪个对标号
    pan_types: Mapped[str] = mapped_column(String(128), default="")       # 命中的网盘类型,逗号分隔
    pan_urls: Mapped[str] = mapped_column(Text(), default="")             # 命中的分享链接(换行分隔)
    my_pan_urls: Mapped[str] = mapped_column(Text(), default="")          # 转存后自己的分享链接(换行分隔)             # 提取到的分享链接(换行分隔)
    # ---- 流量数据(dajiala read_zan_pro 采样,¥0.06/篇/次)----
    read_num: Mapped[int] = mapped_column(Integer, default=0)
    zan_num: Mapped[int] = mapped_column(Integer, default=0)
    looking_num: Mapped[int] = mapped_column(Integer, default=0)
    share_num: Mapped[int] = mapped_column(Integer, default=0)
    collect_num: Mapped[int] = mapped_column(Integer, default=0)
    comment_count: Mapped[int] = mapped_column(Integer, default=0)
    traffic_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 最近一次采样时间
    # ⚠️ **历史**:这一组列原本是 dajiala(`read_zan_pro`,¥0.06/篇/次)采样的产物,
    # 那个源摘除后整条链废置,**实测全库非空数 = 0**(`feishu/_cards.py` 曾用它过滤出一行
    # "已采样阅读 N 篇",而那个 N **结构上永远是 0**)。
    # ★ **2026-10-10 起重新启用**:精确阅读数已改由**微信读书 App 接口**免费拿
    # (`i.weread.qq.com/book/articles`,纯 HTTP、无需模拟器,见 `weread_app_token`)。
    # ⇒ 判"这篇有没有读数"仍用 **`read_num > 0`**(不要拿 `traffic_at` 当存在性判据);
    #    `traffic_at` 的语义回归它本来的用处:**最近一次采到读数的时刻**。
    sample_count: Mapped[int] = mapped_column(Integer, default=0)         # 已采样次数
    first_read_num: Mapped[int] = mapped_column(Integer, default=0)     # 首采样阅读数(基线对比)
    #: **基线时刻**(2026-10-10 加):只有 `first_read_num` 而没有它的时刻,就算不出
    #: **增速** —— 而增速才是"这篇文章正在起量"的信号(绝对值是累计量,系统性偏向老文章,
    #: 与 `DouyinLead.share_count` 一模一样的 confound)。判读见 `wechat/read_trend.py`。
    first_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    trend_flag: Mapped[str] = mapped_column(String(16), default="")     # 爆点苗头 / 回落 / 空
    #: ★ **AI 筛选挡掉的时刻**(2026-10-29)。挡掉 ≠ 推过 —— 所以**不能**塞进 `pushed_at`:
    #: 后者是「真的到过飞书」(补推逻辑/日结都读它)。`repush_unpushed` 要把这一列非空的排除,
    #: 否则被 AI 挡掉的文章会**每轮重判、永远补推**(既烧 token 又永远补不完)。
    ai_skipped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    quality: Mapped[int] = mapped_column(Integer, default=0)            # 内容质量分 0~10
    # 成功进过飞书卡片的时间。NULL = 采到却从未推出去(飞书抖动/超时/进程被杀),
    # 由 `repush_unpushed` 在下一轮监听开头补推——"近24h全推"是铁律,静默少推不能存在。
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# 迁移与只读计划检查共用索引定义。按 URL 去重和待补推索引仅参与建表与升级。
ARTICLE_TIME_INDEX = Index("ix_wa_user_created", WechatArticle.user_id, WechatArticle.created_at)
QUERY_INDEXES = (WATCH_SERIES_INDEX, *TREND_WINDOW_INDEXES, *DASHBOARD_INDEXES, HOT_WORD_INDEX, ARTICLE_TIME_INDEX)
MIGRATION_INDEXES = (
    *QUERY_INDEXES,
    Index("ix_wa_user_url", WechatArticle.user_id, WechatArticle.url),
    Index("ix_wa_user_pushed", WechatArticle.user_id, WechatArticle.pushed_at),
)


class HotspotSuggestion(Base):
    """热点→网盘拉新建议(hotspot_agent 产出):落表以便回看与效果回填。

    kind: match=热点已有现成资源(供应商已发) / llm=无资源由 LLM 生成选题。
    按盘链归因原文，结算结果的含义由 repost_version 标识。
    """

    __tablename__ = "hotspot_suggestions"
    REPOST_VERSION = 2  # 监测范围内后续引用同一资源的其他作者人数

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    keyword: Mapped[str] = mapped_column(String(128), index=True)
    growth: Mapped[float] = mapped_column(Float, default=0)
    kind: Mapped[str] = mapped_column(String(16), default="llm")  # match / llm
    resource_title: Mapped[str] = mapped_column(String(255), default="")
    link: Mapped[str] = mapped_column(String(500), default="")
    plan: Mapped[str] = mapped_column(String(500), default="")
    draft: Mapped[str] = mapped_column(Text, default="")  # AI 生成的发布文案(v2.5.0,按需生成)
    saves: Mapped[int] = mapped_column(Integer, default=0)     # 夸克 App 分享页读到的保存人数(人工回填)
    saves_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 最近一次回填时间
    platforms: Mapped[str] = mapped_column(String(64), default="")  # 热点来源平台(douyin/weibo/baidu,+号连接);共振热点=多平台同现
    category: Mapped[str] = mapped_column(String(16), default="")   # 验证品类(资料/影视/漫剧/问卷/大瓜/软件);结算归因按它聚合"哪类真赚"(2026-10-01)
    opportunity: Mapped[float] = mapped_column(Float, default=0)  # 机会分=需求×竞争稀疏度×窗口因子;排序与取舍依据(2026-09-29 v5)
    acted: Mapped[bool] = mapped_column(Boolean, default=False)   # 已发货标记(下注):只有 acted 的建议才构成"预测→结算"学习样本
    acted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 标记已发时间
    article_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 结算归因的发文(按盘链精确匹配)
    reads_gain: Mapped[int] = mapped_column(Integer, default=0)   # 阅读数×30%**预估拉新量**(2026-10-04 复活:
                                                                  # 微信读书列表接口带精确 readNum;需求侧预估,非实收)
    repost_gain: Mapped[int] = mapped_column(Integer, default=0)
    # 未显式标记的存量和导入数据按旧口径处理。只有成功重算才升级版本。
    repost_version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 最近一次结算时间
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    @hybrid_property
    def has_current_settlement(self) -> bool:
        """回测、品类权重与报表只使用已执行、带链且已按现行口径结算的建议。"""
        return bool(self.acted and self.link and self.settled_at is not None
                    and self.repost_version == self.REPOST_VERSION)

    @has_current_settlement.expression
    def has_current_settlement(cls) -> ColumnElement[bool]:
        return and_(cls.acted.is_(True), cls.link != "", cls.settled_at.is_not(None),
                    cls.repost_version == cls.REPOST_VERSION)


class PanRecruitWeekly(Base):
    """夸克官方拉新后台的周度拉新总数(人工录入,总账校准用)。

    链接级转存统计夸克不开放(2026-09-29 确认),逐条建议走发文阅读增量结算;
    本表是人工粗颗粒兜底:每周从拉新活动后台抄一次总数,与建议侧信号对账。
    """

    __tablename__ = "pan_recruit_weekly"
    __table_args__ = (UniqueConstraint("user_id", "week_start", name="uq_prw_user_week"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    week_start: Mapped[datetime] = mapped_column(DateTime)   # 统计周期起始日(默认周一)
    recruits: Mapped[int] = mapped_column(Integer, default=0)
    # **分渠道明细**(2026-10-03):JSON 如 `{"douyin": 42, "wechat": 18}`。
    # 用户口径:"我只能给你我的"且要**分渠道**给 —— 只有分开录,才能分别对账两个渠道
    # (总账一个数没法回答"哪条链在起作用")。用 JSON 列而不是给唯一键加 channel:
    # 加 channel 要重建 `(user_id, week_start)` 唯一约束(SQLite 得整表重建),
    # 而每周每用户本来就只有一行,嵌套进去最省事。
    channels: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class DouyinLead(Base):
    """抖音推广线索(2026-10-03):标题带《口令》的推广视频 → 落库,供**结算归因**。

    **为什么必须落库**:结算要用**转发量**当线索级的强弱代理(链接级真实转存数在夸克侧
    不可得,2026-09-29 定案),而 `share_count` 只在**抓取那一次**有效 —— 不存下来,
    一周后就再也算不出"本周发现的线索总量级"了。

    ⚠️ **口径要说清**(免得自己骗自己):`share_count` 是**别人视频**的转发量,它衡量的是
    **"这个资源在抖音有多热"**,不等于**我们自己发文带来的转化**。所以它只用于
    ① 线索强弱排序、② 与人工周录的真值做**趋势对账**;在拿到几周真实偏差之前,
    **不用它自动调权重**(见 `lead_settlement` 的说明)。

    `aweme_id` 当去重键:同一个视频会被多个搜索词命中,也只该算一次。
    """

    __tablename__ = "douyin_leads"
    __table_args__ = (UniqueConstraint("user_id", "aweme_id", name="uq_douyin_lead"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    aweme_id: Mapped[str] = mapped_column(String(64), index=True)   # 抖音视频 id(去重键)
    mark: Mapped[str] = mapped_column(String(64), default="")       # 《》里的口令
    title: Mapped[str] = mapped_column(String(255), default="")
    author: Mapped[str] = mapped_column(String(64), default="")     # 工具脱敏过的账号名
    #: ★ **作者的 sec_uid**(2026-11-25)。`author` 那条**不可靠**:MediaCrawler 那条路
    #: 给的是脱敏名(`贝***💫`),同名号也一大堆 ⇒ 拿名字当身份会认错人。
    #: 这条链**本来就能拿到** sec_uid(`douyin_protocol_source` 从 `author.sec_uid` 取),
    #: 只是一直没落库 —— 于是"这个推广号还发过什么"事后查不出来。
    #: 用途:**对标号池的自动生长**(见 `douyin_peer_scan.grow_pool_from_leads`)。
    #: ⚠️ **存量行留空** = 当时没记,补不出来(不许拿 `author` 反查,那要出网且不可靠)。
    #: ⚠️ 写入前必须校验形态(`MS4wLjABAAAA…`):CDP 那条路的 `uid` 字段装的是**视频 id**,
    #: 不过滤就会把 vid 当成 sec_uid 塞进来,池子立刻全是假号(见 `_SEC_UID_RE`)。
    author_uid: Mapped[str] = mapped_column(String(128), default="", index=True)
    url: Mapped[str] = mapped_column(String(500), default="")
    keyword: Mapped[str] = mapped_column(String(64), default="")    # 搜哪个词搜出来的
    share_count: Mapped[int] = mapped_column(Integer, default=0)    # **转发量**(转化代理)
    #: ★ **这一行的 `share_count` 是不是真量出来的**(2026-11-30)。
    #: 背景:CDP 路的搜索卡**只有点赞、没有转发数**(实测 `metrics == {"liked_count"}`,见
    #: `douyin_cdp_source._rows_of`),而 `collect_leads` 过去把"缺字段"直接写成 0 ——
    #: 于是 11-30 的 21 天窗口里 **619 条判定只有 80 条(13%)有真标签**,校准时
    #: 539 条被系统性记成「不热」,热率被稀释成 6.5%(真值在可得样本里是 51%)。
    #: 语义:`True` = 取数层明确给了转发数(**包含真 0**);`False` = 这一轮没这个字段;
    #: `None` = 存量行(上线前没记,读取端按「`share_count > 0` 就是真值」推断 ——
    #: 实测正数只可能来自真给了字段的那条路)。
    share_known: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default="")       # 口令解析结果(share/group/none/error)
    # **这条线索搬成了哪条链**(2026-10-04 补,计划里第 12 项):
    # ⚠️ 原来**落库时丢了** —— 于是"这个口令到底搬没搬成、搬成了哪条链"**事后查不出来**,
    # 只能去翻当时的飞书卡片。当天整理本轮线索时正是卡在这里(要为卡片做"条数/资源身份"
    # 都拿不到链)。`share` 类型成功时填**我方分享链**;群口令填群号不填这里。
    our_url: Mapped[str] = mapped_column(String(500), default="")
    found_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    found_date: Mapped[str] = mapped_column(String(16), index=True, default="")  # YYYY-MM-DD
    # 夸克口令那条链**是否已经试过**(2026-10-06):失败也要落痕 ——
    # 否则每轮都会拿同一批"App 匹配不了"的迅雷型线索去烧模拟器时间。
    kouling_tried_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # **首次搬成**的时刻(2026-10-07)。与 `our_url` 配套,但**不是同一件事**:
    # `our_url` 只回答"搬成了哪条链",回答不了"**从看到到搬成花了多久**"——
    # 而后者才是"够不够及时"的真指标(抖音最先看到 80 小时,如果搬成又要 3 天,那提前量是白给的)。
    # ⚠️ **存量行为 NULL** —— 那批当时没记,补不出来(拿 found_at 顶 = 编数据)。
    # 读取端必须把 NULL 当"**没记**"而不是"没搬成"(见 chain_delivery 的 `no_ts` 计数)。
    moved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # **最近一次夸克口令失败的原因**(2026-10-07 补)。为什么必须有它:运行记录里只有
    # "失败 7" 这个**数字**,而 `resolve()` 其实每次都返回了很具体的原因
    # (超时 / 没保存成 / 读不出结果 / 空文本 …)—— 那些只进了 `logger.info`,
    # 而**日志不落盘**,于是"为什么失败"事后一律查不出来,只能靠猜。
    # 搬成时清空(它记的是"**最近一次**"),所以它同时是"这条现在什么状态"的答案。
    last_error: Mapped[str] = mapped_column(String(200), default="")
    # **"真的试过"几次**(2026-10-07)。为什么需要它:原来只看 `kouling_tried_at` 有没有值 ——
    # 那就是"**试过一次就永久判死**"。而实测发现失败是**偶发**的:
    #   ① 同一个口令(mark)出现过"一次成一次败"(2 组重复口令里 2 组都混杂);
    #   ② 9 条失败里只有 4 条带《》/迅雷标记 ⇒ "失败都是迅雷型口令"这个解释**数据不支持**。
    # 既然偶发,重试就可能成 —— 于是改成"**试够 N 次才放弃**"(`quark_kouling_max_tries`)。
    # ⚠️ 与 `kouling_tried_at` 的分工:`kouling_tried_at` = 最后一次**真的**试过的时刻
    #    (环境故障会置回 None),`kouling_tries` = 真的试过的**次数**。两者同进同退。
    kouling_tries: Mapped[int] = mapped_column(Integer, default=0)
    # **帖子发布时间**(2026-10-06):新鲜度的**唯一真依据**。
    # 没有它时只能拿 `found_at`(我们发现的时刻)当新鲜度 —— 那是**假的新鲜度**:
    # 老帖被推广号反复推时照样"刚发现",于是搬回来的大半是已有的老资源。
    publish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AiFilterDecision(Base):
    """**AI 筛选的每次判定**(2026-10-29)—— 用来把「分数」和「真实结果」对起来校准分数线。

    为什么必须落库:AI 分数本身没有对错,**只有"高分的那批是不是真的更容易搬成/更值得推"
    能检验**。不存分数,下一次调整阈值就还是拍脑袋。

    `item_key` = 该条在来源系统里的身份:`douyin` 用 `aweme_id`(能和
    `douyin_leads.aweme_id` 直接 join 出"搬成没搬成");其它板块用标题哈希(暂时没有结果标签)。

    ⚠️ 只记**模型真的判过**的(`source="llm"`);失败降级/没配 key 的一律不记 ——
    否则"没筛过"会被当成"筛过且低分"。
    """

    __tablename__ = "ai_filter_decisions"
    __table_args__ = (UniqueConstraint("user_id", "section", "item_key",
                                       name="uq_ai_decision"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    section: Mapped[str] = mapped_column(String(32), index=True)
    item_key: Mapped[str] = mapped_column(String(128), index=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    score: Mapped[int] = mapped_column(Integer, default=0)
    keep: Mapped[bool] = mapped_column(Boolean, default=False)
    why: Mapped[str] = mapped_column(String(64), default="")
    decided_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    #: 结果标签(`moved` 搬成 / `hot` 放行且热 / `missed` 被挡掉却热(=假阴) /
    #: `quiet` 没搬成也不热;`""` = 未回验)—— 由 `ai_calibration.backfill_outcomes`
    #: 按来源表回填,写过就不再改。
    outcome: Mapped[str] = mapped_column(String(16), default="")
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ForecastReview(Base):
    """**预判命中回验**(2026-11-25)—— 每条预警发出 72h 后,回查"后来真的变成带盘资源了吗"。

    ## 为什么必须单独一张表,不能塞进 `feishu_alerts`

    `feishu_alerts` 是**冷却门**:它的 `title` 是冷却键(截断到 200 字符)、
    被 `feishu_alert_gate` 读写刷新 `alerted_at` —— 把回验结果写回去,
    下一次冷却判定就会读到一个被我们改过的时刻。两者共表 = 冷却与结果互相污染。

    更要紧的是**样本身份**:冷却键会被 `[:200]` 截断,而回验要拿完整作品名去库里匹配。
    截断只发生一次(`feishu_alerts.title` 落盘的就是截断后的),**补不回来**。

    ## `evidence` 为什么分档(不是 0/1)

    三条链问的是"后来有没有**人真的在推这份带盘资源**",而库里有三个强弱不同的证据:

      · `peer`  —— `push_ledger`/`wechat_articles` 里**别人**推了同名且**带盘链**(最强:
                   这就是"变成网盘资源"的定义);
      · `douyin`—— `douyin_leads` 里出现同名且 `kind='share'`(有人在发口令/转存链);
      · `pan`   —— `discovered_pan_links` 里出现同名盘链(**最弱**)。

    ⚠️ `pan` 档**必须单独算,不能和另外两档并成一个"命中"**:贴吧那条源是
    **专门的资源灌水农场**(实测同一批漫剧合集贴被反复重发,"青蛇"能匹配到
    《青蛇传-前世今生》)。把它和"同行真在推"混在一起,命中率会**系统性虚高**。
    报表必须**分档报**,别只报合计。

    ## `outcome` 的取值

    `hit` / `miss` / `unknown`。`unknown` = 到期了但**库内查不到任何同名内容** ——
    它不等于 miss:可能那个作品根本不在我们采样的平台矩阵里(游戏预告尤其如此)。
    这也是为什么 `hot_breakout` 的命中率要**分源**看(IT之家 vs 知乎)。
    """

    __tablename__ = "forecast_reviews"
    __table_args__ = (UniqueConstraint("user_id", "section", "key",
                                       name="uq_forecast_review"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    #: `promo_forecast` / `hot_breakout` / `hot_forecast`
    section: Mapped[str] = mapped_column(String(32), index=True)
    #: **完整**的预警身份(不截断;`feishu_alerts.title` 那条是截断过的冷却键)
    key: Mapped[str] = mapped_column(String(255))
    #: 被预判的那个作品/资源名(匹配用语料就是它)
    title: Mapped[str] = mapped_column(String(255), default="")
    #: 预警发出时刻 —— **回验窗口的起点**,不是 `decided_at`
    alerted_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    #: 原卡片上那行判据(`6 人/24h` / `起势档/0人/IT之家#15` / `42名/4616 万/39x`),
    #: 用来事后分源/分档看命中率
    reason: Mapped[str] = mapped_column(String(255), default="")
    outcome: Mapped[str] = mapped_column(String(16), default="")
    #: 最强的那一档证据(`peer` > `douyin` > `pan` > 空)
    evidence: Mapped[str] = mapped_column(String(16), default="")
    #: 命中的**第一条**证据行(哪个平台、什么标题、谁推的)—— 人要点得开才信
    evidence_ref: Mapped[str] = mapped_column(String(255), default="")
    #: 从预警到出现证据隔了多少小时(命中才有);`None` = 没命中或没记
    lag_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    #: 各档的条数明细(`peer=3 douyin=0 pan=7`),让人一眼看到证据强弱结构
    detail: Mapped[str] = mapped_column(String(255), default="")


class DouyinPeerWork(Base):
    """抖音**对标号**扫到的新作品(2026-10-29)。

    **为什么单独一张表,而不是塞进 `douyin_leads`**:
      · 线索表的口径是「标题里带《口令》/夸克标记的推广视频」,`lead_settlement`
        还拿它算**线索级转化** —— 把**没有口令**的对标作品混进去会污染那套口径;
      · 这张表只需要回答两件事:① **这个 vid 见没见过**(新作品判定/去重);
        ② **哪一轮推出去的**(排查"为什么没收到")。

    **为什么要有账号维度**:用户口径是「有很多小游戏的对标账号,**他们发了你就能看到**」
    —— 关键词搜索返回的是"当前最热的作品"(实测大量是 1 周前/3 个月前的),
    账号维度才有"新"的语义:同一个号这次没发,就一条都不该推。

    `likes` 是主页卡片上的点赞数(拿不到就 0,**不编**);它只是给运营看热度,
    **不参与任何结算**(线索那条口径在 `DouyinLead`)。
    """

    __tablename__ = "douyin_peer_works"
    __table_args__ = (UniqueConstraint("user_id", "aweme_id", name="uq_douyin_peer_work"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    aweme_id: Mapped[str] = mapped_column(String(64), index=True)      # 去重键
    account_uid: Mapped[str] = mapped_column(String(128), index=True)  # 对标号的 sec_uid
    account_name: Mapped[str] = mapped_column(String(128), default="")
    title: Mapped[str] = mapped_column(String(255), default="")
    url: Mapped[str] = mapped_column(String(500), default="")
    niche: Mapped[str] = mapped_column(String(16), default="")         # 赛道(`category_topics.niche_of`)
    likes: Mapped[int] = mapped_column(Integer, default=0)
    #: ★ **网盘凭据**(2026-10-29 用户口径「这些小游戏也是都需要带网盘的」):
    #: `pan_url` = 正文里的**直链**(quark/baidu/xunlei);`mark` = 《》/`咐置…叩苓` 里的**口令**。
    #: 两者都空 = 这条作品**不带网盘** —— 默认不推(`douyin_peer_require_pan`)。
    mark: Mapped[str] = mapped_column(String(64), default="")
    pan_url: Mapped[str] = mapped_column(String(500), default="")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    #: ★ **作品发布时间**(2026-11-09)。之前只有 `first_seen_at`,而那是「我们第一次扫到它」
    #: —— 主页上几个月前的老作品被首次扫到,照样算"新作品"推出去(用户反映「好多都是老资源」)。
    #: 只用**权威来源**填:纯协议 `/aweme/v1/web/aweme/post/` 的 `create_time`;
    #: 取不到就留 `None`(读数端按"不知道"处理),**绝不拿 `first_seen_at` 顶**。
    publish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 推出去的时刻。`None` = **建基线时见过、但没推**(首次扫描只记不推,见 `record_new`)。
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class QuarkShareStat(Base):
    """夸克「我的分享」统计快照(share/update_list 接口采集)。

    每条分享链接一行(user_id+share_id 唯一),采集时覆盖更新统计字段,
    captured_at 记录最近一次采集时间。

    ⚠️ **本表当前处于休眠(2026-10-03)**:原写"保存数喂给拉新效果回填闭环",
    但采集口 `POST /api/quark/shares/collect` **零调用方**(前端无方法、调度器无作业),
    生产库最后一行停在 **2026-09-29 13:01**;结算早已改道 `repost_gain`(盘链扩散)
    + 方案B 人工周录,**不再读这张表**。路由与 `app/api/quark.py` 已删除
    (2026-10-03 用户决定"删端点、保留服务与只读探测脚本")。
    **表保留**:删表要走迁移、且这是夸克唯一一份链接级快照数据,留着零成本。
    复现采集:见 `app/services/quark_share_stats.py` 的模块说明与
    `scripts/probe_quark_share_stats.py`。
    """

    __tablename__ = "quark_share_stats"
    __table_args__ = (UniqueConstraint("user_id", "share_id", name="uq_qss_user_share"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    share_id: Mapped[str] = mapped_column(String(64), index=True)
    pwd_id: Mapped[str] = mapped_column(String(32), default="")
    title: Mapped[str] = mapped_column(String(255), default="")
    share_url: Mapped[str] = mapped_column(String(255), default="")
    save_pv: Mapped[int] = mapped_column(Integer, default=0)        # 保存次数(-1=平台未给出)
    click_pv: Mapped[int] = mapped_column(Integer, default=0)       # 浏览次数(-1=平台未给出)
    download_pv: Mapped[int] = mapped_column(Integer, default=0)    # 下载次数
    visit_user_count: Mapped[int] = mapped_column(Integer, default=0)  # 访问人数
    file_num: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[int] = mapped_column(Integer, default=0)
    audit_status: Mapped[int] = mapped_column(Integer, default=0)
    path_info: Mapped[str] = mapped_column(String(255), default="")   # 分享源目录
    share_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    share_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class WechatTrafficSample(Base):
    """公众号文章流量采样点(构成单篇流量增长曲线)。

    ⚠️ **已废弃(2026-09-29),别再往这张表写**(2026-10-05 明确标注)。
    它的唯一数据源 `dajiala` 付费阅读采样当天被用户决策放弃,`traffic_tick` 随之停用,
    读它的 API(`GET /api/wechat/articles/{id}/traffic`)**2026-10-03 也已删除**。

    **实测状态(2026-10-05)**:全库 **0 行**,且**全项目无任何写入点**
    ⇒ 它是一条"只摘了一半"的链:源没了、接口没了,**model 与保留策略还在**。

    ⚠️ **为什么不直接删表**:删表是**不可逆**的(万一历史行还要查),而收益只是整洁。
    本仓的处置约定是"**先标记废弃、再迁移**",不是随手 drop。
    真要清理时,按顺序动这五处(改之前先 `grep` 确认没有新的写入点):
      `app/db/models.py`(本类)→ `app/db/maintenance.py`(保留策略那一行)→
      `app/services/wechat/_source.py`(删文章时顺带删采样,唯一"使用"点)→
      `app/services/wechat_monitor.py`(门面 re-export)→ `tests/test_wechat_monitor.py`。
    """

    __tablename__ = "wechat_traffic_samples"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("wechat_articles.id"), index=True)
    read_num: Mapped[int] = mapped_column(Integer, default=0)
    zan_num: Mapped[int] = mapped_column(Integer, default=0)
    looking_num: Mapped[int] = mapped_column(Integer, default=0)
    share_num: Mapped[int] = mapped_column(Integer, default=0)
    collect_num: Mapped[int] = mapped_column(Integer, default=0)
    comment_count: Mapped[int] = mapped_column(Integer, default=0)
    sampled_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class WechatCandidate(Base):
    """候选对标号(自动发现):搜狗按关键词搜到的同类公众号,待人工确认。

    手机微信读书关注该号 → 书架导入 → 成为正式对标号;`status`:
    new=待处理 / dismissed=已忽略(不再推送)。已收录的候选按昵称与
    wechat_benchmarks 匹配,列表标注"已收录"。
    """

    __tablename__ = "wechat_candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")                # 公众号名
    title: Mapped[str] = mapped_column(String(500), default="")               # 代表文章标题
    url: Mapped[str] = mapped_column(String(600), default="")                 # 代表文章链接(收录用,v2.6.0)
    title_ts: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 代表文章发布时间
    term: Mapped[str] = mapped_column(String(64), default="")                 # 命中的搜索词
    status: Mapped[str] = mapped_column(String(16), default="new")            # new / dismissed / imported
    import_tries: Mapped[int] = mapped_column(Integer, default=0)             # 自动收录尝试次数(v2.13.0)
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class CrossPlatformAccount(Base):
    """跨平台同类资源号(2026-10-01):拿公众号的资源关键词反查其他平台发现的账号。

    与 `WechatBenchmark`(公众号对标号)是同一思路的**跨平台版**——那边在微信生态内用搜狗
    找同类号,这边拿**具体的资源关键词**去知乎/B站等平台搜,并且**只收录内容里真含网盘链
    的账号**(用户口径:"确认其内容,如果确认是推广网盘的就设置成对标账号添加进去")。

    `uid` 是平台内账号 ID(知乎 url_token / B站 mid),与 platform 组成唯一键;
    `status`: active=纳入监控 / dismissed=人工忽略。
    """

    __tablename__ = "cross_platform_accounts"
    __table_args__ = (UniqueConstraint("user_id", "platform", "uid", name="uq_cross_acct"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16), index=True)      # zhihu / bilibili …
    uid: Mapped[str] = mapped_column(String(128), default="")          # 平台内账号 ID
    #: ⚠️ **128 不是 64**(2026-10-29):抖音的 `sec_uid` 形如 `MS4wLjABAAAA…`,实测 **80+ 字符**。
    #: 原来这里写 `String(64)` —— SQLite 不校验长度所以本机毫无症状,而**远程 MySQL 直接
    #: `Data too long for column 'uid'`**,`remote_sync` 每轮报一次错、这批号也永远同步不过去。
    #: 现在 ① 模型放宽到 128;② `remote_sync` **只同步非抖音**的行(远程不扫抖音对标号,
    #: 那边也没有对应的扫描作业)。B站 mid / 知乎 token 都远短于 64,不受影响。
    name: Mapped[str] = mapped_column(String(128), default="")
    url: Mapped[str] = mapped_column(String(500), default="")          # 账号主页/代表内容
    hit_keyword: Mapped[str] = mapped_column(String(128), default="")  # 由哪个资源词发现
    snippet: Mapped[str] = mapped_column(String(255), default="")      # 代表内容摘要
    pan_link: Mapped[str] = mapped_column(String(500), default="")     # 内容里检出的网盘链
    status: Mapped[str] = mapped_column(String(16), default="active")
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    # **扫描状态**(2026-10-05):`last_scan_at` 让轮转"先扫没扫过的"、并把**已知空壳**排最后;
    # `video_count` 是"59 个号里有多少空壳"唯一能量出来的来源(space 端点限流紧,不可能专门扫一圈统计)。
    # ⚠️ `-1` = 还没扫过(别用 0 当"未知":0 是"扫过且确认没投稿",语义完全不同)。
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # **上次扫到的标题指纹** + **冷却到什么时候**(2026-10-07,自适应降频)。
    # 为什么需要:池子里**能出内容的号只有 ~14 个**,而每轮扫 9 个 ⇒ 每个号 1.5 小时
    # 就被重扫一次,而它们**发帖很慢** ⇒ 绝大多数轮次采回**同一批标题**,
    # 白烧 space 额度(用户看卡片都能看出来"每轮都一样")。
    # 规则:**这次采到的标题指纹和上次一样 ⇒ 给这个号一段冷却**,到点才再扫。
    # 内容变了(有新投稿)就**不设冷却** —— 于是"发得勤的号扫得勤"是**自适应的**。
    # ⚠️ **必须 nullable**(2026-10-07 实测踩到):`remote_sync` 用**裸 SQL** 往远端插这张表,
    # 而裸 INSERT **只会写它列出的那几列** —— SQLAlchemy 的 `default=` 是 **Python 侧**的,
    # 数据库层面拿不到(那条测试文件的注释里本来就写着这条警告,我没照做)。
    # 非空 ⇒ 远端插入直接违反 NOT NULL、同步静默少推一个号。
    # 而且这两列是**本机专属状态**(远程不扫 B站),本来就不该推过去 ⇒ 保持 nullable。
    last_titles_fp: Mapped[str | None] = mapped_column(String(64), nullable=True, default="")
    next_scan_after: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # ⚠️ **必须带 `server_default`**:`remote_sync._push` 是**裸 INSERT**、不带这一列,
    # 而 `default=-1` 只是 **Python 侧**默认值 —— 全新库走 `create_all` 时模型会建出
    # `NOT NULL` 且无 DB 默认的列 ⇒ 裸 INSERT 直接 `IntegrityError`
    # (2026-10-05 被既有测试当场抓到;`ADDITIONS` 迁移那边本来就有 `DEFAULT -1`,两边要对齐)。
    video_count: Mapped[int] = mapped_column(Integer, default=-1, server_default=text("-1"))


class WechatBenchmark(Base):
    """对标公众号:监听(新文检测)与同步(全量文章)的目标账号。

    `anchor_url` 存该号任意一篇**永久**文章长链:post_condition/历史接口认链接不认名字,
    贴一条链接即可当账号锚点,加号动作本身不产生 API 调用。`ghid` 由接口返回后回填,
    之后同步/监听优先用 ghid,锚点仅作兜底。
    """

    __tablename__ = "wechat_benchmarks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    nickname: Mapped[str] = mapped_column(String(128), default="")
    ghid: Mapped[str] = mapped_column(String(64), default="")
    weread_book_id: Mapped[str] = mapped_column(String(64), default="")  # 微信读书 bookId(MP_WXS_*),免费数据源
    biz: Mapped[str] = mapped_column(String(64), default="")             # 公众号 __biz(读书平台 mp_id,免费全量列表)
    anchor_url: Mapped[str] = mapped_column(String(500), default="")
    note: Mapped[str] = mapped_column(String(255), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    miss_count: Mapped[int] = mapped_column(Integer, default=0)   # 连续"当天没有发文"次数(≥7 视为沉睡)
    last_item_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class WechatPanLink(Base):
    """文章盘链归一化表:每 (文章, 分享链) 一行,资源共振查询走索引(替代 LIKE 全表扫)。"""

    __tablename__ = "wechat_pan_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("wechat_articles.id"), index=True)
    pan_url: Mapped[str] = mapped_column(String(500), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class PanOwnedShare(Base):
    """我方**各网盘账号自己创建过的分享**(2026-10-20,按账号汇总)。

    用途:公众号推送前判断「这条盘链是不是我们自己发出去的」——
    同行/对标号转发了我们的链时,文章的 `my_pan_urls` 是空的,只看它必漏。

    ⚠️ **只认分享 id(pwd_id / URL),不按资源名**:同名资源满街都是,
    同行转存后连文件名都一样;按名字判会把**别人的链**误判成我们的,
    代价是整类文章不再推飞书(静默少推比漏判更难发现)。
    `title` 只用于人工排查,不参与归属判断。
    """

    __tablename__ = "pan_owned_shares"
    __table_args__ = (
        UniqueConstraint("user_id", "platform", "pwd_id", name="uq_owned_share_pwd"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16), default="quark", index=True)
    account_key: Mapped[str] = mapped_column(String(64), default="")   # 哪个账号创建的(多账号排障)
    pwd_id: Mapped[str] = mapped_column(String(64), index=True)        # 分享路径段 = 归属判据
    share_id: Mapped[str] = mapped_column(String(64), default="")      # 平台内部 share id
    url: Mapped[str] = mapped_column(String(500), default="")          # 规范化后的分享链
    title: Mapped[str] = mapped_column(String(500), default="")        # 仅展示/排查
    first_fid: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 平台侧创建时间
    refreshed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class PanLinkHealth(Base):
    """**我方分享链的存活登记**(2026-11-24):哪条链客户点得开、哪条已经死了。

    ## 为什么另开一张表(不加列到各业务表)
    我方链散在 **5 张表**里(`wechat_articles.my_pan_urls` 一行多链 /
    `xunlei_group_shares.our_url` / `discovered_pan_links.our_url` /
    `douyin_leads.our_url` / `xunlei_resources.share_url`),同一条分享会被**多个标题复用**
    (实测一条链挂过 68 个不同标题)。逐表加 `dead` 列 ⇒ **同一条链要在 5 处各判一次**,
    漏掉任何一处就继续把死链推给客户 —— 本仓那条"同一套纪律写两处,迟早一处先修"。
    ⇒ 存活是**分享本身**的属性,按 `(platform, share_key)` 只记一份,所有出链口都读这里。

    ## 为什么必须有(2026-11-24 实测)
    `quark`(夸克1号)**整个账号被封**:2026-04~11 逐月抽样 16 条分享**全部**回
    `41031 分享者用户封禁链接查看受限`;而账号本身是好的(配额/列目录都正常)。
    该账号名下有 **6596 条**自有分享,近 7 天 `push_ledger` 命中 **901 次**、
    公众号 `my_pan_urls` **1477 条** —— 客户点开的绝大多数是死链。
    既有的"41031 判死"只加在**源链**侧(`wechat/_enrich.py`),**没有任何一处看**我方链。

    ⚠️ **判定只认一手探活**:`link_audit` 探到 `alive=False` 且错误是**终态**才算死;
    「限流/超时/探不动」**绝不写死**(那是拿"我们没看见"当"链坏了",`probe()` 里那段)。
    ⚠️ **可自愈**:再探到 `alive=True` 就把 `dead_at` 清空 —— 申诉解封/重新分享后
    不用人工改库(与 `XunleiResource.status` 那套"空串 = 正常"同一语义)。
    """

    __tablename__ = "pan_link_health"
    __table_args__ = (UniqueConstraint("user_id", "platform", "share_key",
                                       name="uq_pan_link_health"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16), index=True)   # quark/baidu/xunlei
    #: 分享的**稳定身份**:夸克是 `pwd_id`(URL 路径段),迅雷是 `share_id`,百度是 `surl`。
    share_key: Mapped[str] = mapped_column(String(64), index=True)
    #: 判定时那条链的规范形态(带 `?pwd=`,排查/复核用;**不作为判据**)
    url: Mapped[str] = mapped_column(String(500), default="")
    #: 判死的时刻;**NULL = 正常**。空值语义与 `XunleiResource.status` 一致
    #: (老行/没探过 = 按正常处理,不因为"不知道"就拦客户)
    dead_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 平台原话(如 `41031 分享者用户封禁` / `share_status=EXPIRED`),排查用
    reason: Mapped[str] = mapped_column(String(200), default="")
    #: 这条链属于哪个账号 —— **账号级封禁**(41031)靠它一次性判死整个账号的链
    account_key: Mapped[str] = mapped_column(String(64), default="")
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class XunleiResource(Base):
    """迅雷网盘资源(2026-10-02):扫盘登记 + 自动生成我方分享链。

    **为什么另开一张表**:公众号来源的盘链存在 `WechatPanLink`,而它的 `article_id` 是
    **外键**(每条链必须挂在某篇文章下);迅雷这批资源是"用户在 App 里转存进来的",
    **没有对应文章**,硬塞会破坏约束。资源库查询时把两边合并展示(带来源标签)。

    `fid` 是迅雷侧的文件/文件夹 id,当去重键 —— 同一个资源重复扫到不会重复入库。
    """

    __tablename__ = "xunlei_resources"
    __table_args__ = (UniqueConstraint("user_id", "fid", name="uq_xunlei_fid"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    fid: Mapped[str] = mapped_column(String(64), index=True)          # 迅雷文件 id
    name: Mapped[str] = mapped_column(String(255), default="")        # 转存进来的名字
    kind: Mapped[str] = mapped_column(String(16), default="")         # file / folder
    size: Mapped[str] = mapped_column(String(32), default="")         # 字节数(文件夹为 0)
    parent_name: Mapped[str] = mapped_column(String(128), default="")  # 所在目录名(看来源)
    share_url: Mapped[str] = mapped_column(String(500), default="")   # **我方**分享链
    pass_code: Mapped[str] = mapped_column(String(32), default="")    # 提取码
    #: ★ 2026-11-16:源的**存活状态**。'dead' = 已实测源文件不在盘上、链也无法重建
    #: (那批 7 天到期的存量里,约 2/3 的源文件已经被清理作业删掉了)。
    #: 资源库/发现链**不再把 dead 行当成"已有链"** —— 否则会拿一条必然打不开的链
    #: 去回答"我们有没有这个资源",那是比"没有"更糟的答案。
    #: 空串 = 正常(老行没有这一列时的语义,按正常处理)。
    status: Mapped[str] = mapped_column(String(16), default="")
    synced_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class XunleiGroupShare(Base):
    """迅雷**群组**里的分享(2026-10-02):群消息流 → 限量转存 → 我方分享链。

    **为什么又开一张表**(与 `XunleiResource` 的区别):`XunleiResource` 记的是
    "**已经在我方盘里**"的资源(有 `fid`、能直接再分享);群里的分享**还没转存**,
    没有我方 fid,却多出"哪个群 / 谁发的 / 群主原链 / 什么时候发的"这些 `XunleiResource`
    没有的维度。转存成功后把结果**回填到本行**(`fid` + `our_url`),不再另插一条。

    `share_id` 是迅雷侧的分享 id,当去重键 —— 同一条分享会被"群文件库更新卡"重复播报,
    按 `share_id` 去重才不会重复转存。
    """

    __tablename__ = "xunlei_group_shares"
    __table_args__ = (UniqueConstraint("user_id", "share_id", name="uq_xunlei_group_share"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    group_id: Mapped[str] = mapped_column(String(32), index=True)      # 群号
    group_name: Mapped[str] = mapped_column(String(128), default="")   # 群名(展示用)
    message_id: Mapped[str] = mapped_column(String(32), default="")    # 群消息 id(溯源)
    share_id: Mapped[str] = mapped_column(String(64), index=True)      # 迅雷分享 id(去重键)
    origin_url: Mapped[str] = mapped_column(String(300), default="")   # 群主原链
    title: Mapped[str] = mapped_column(String(255), default="")        # 资源名
    sender: Mapped[str] = mapped_column(String(32), default="")        # 发送者 uid
    kind: Mapped[str] = mapped_column(String(16), default="")          # drive#folder / drive#file
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/ok/failed
    message: Mapped[str] = mapped_column(String(200), default="")      # 失败原因
    our_url: Mapped[str] = mapped_column(String(500), default="")      # **我方**分享链
    pass_code: Mapped[str] = mapped_column(String(32), default="")     # 我方提取码
    fid: Mapped[str] = mapped_column(String(64), default="")           # 我方盘文件 id
    msg_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 群消息时间
    synced_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    # **首次搬成**的时刻(2026-10-07,与 `douyin_leads.moved_at` 同一件事、同一条纪律)。
    # ⚠️ **不能用 `synced_at` 顶**:那一列每轮采集都会刷新(最后一次写库的时刻),
    # 拿它减 `msg_time` 算"搬成耗时"会得出一个**随重跑次数变大**的假数。
    # 存量行同样是 NULL(没记过),读取端当"没记"不当"没搬成"。
    moved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: ★★ **按源链直推出去**的时刻(2026-11-23,盘满直推)。
    #: 盘满时这条**不转存、直接把群主原链推给客户**(链本身是好的);行仍保持 `pending`,
    #: 空间出来还要补搬 ⇒ **不能靠 `status` 判"推过没"**,否则每 20 分钟一轮会把
    #: 同几条反复推(卡片侧的 24h 去重只挡一部分,且积压几百条时后面的永远轮不到)。
    #: ⚠️ 与 `moved_at` 分开记:`moved_at` = **搬成我国盘**的时刻,这一列 = **没搬但推过**。
    #: 两件事混成一列,"搬成率"和"直推量"就都算不准了。
    source_pushed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: ★★ **打回重搬**的时刻(2026-12-01)。`our_url` 命中死链快照的 `ok` 行会被
    #: `xunlei_group.requeue_dead_links` 打回 `pending`,这里记下"什么时候打回的"。
    #:
    #: ⚠️ **不能靠 `msg_time` 当重搬窗口**:实测窗口内 pending 积压 604 条、挑行按
    #: `msg_time` **新的优先** ⇒ 一条 11-24 的老行被打回后排在约 485 条更新的行后面,
    #: 要排 ~100 轮(33.6 小时)才轮得到,而它的 7 天窗口按 msg_time 只剩几小时 ——
    #: 光打回不排优先,**重搬就成了假承诺**。有了这一列,挑选时它走优先队列
    #: (`transfer_pending` 每轮前 `xunlei_group_requeue_priority_per_round` 个名额),
    #: 窗口也按 `requeued_at` 算(打回后有完整的 7 天)。
    #: NULL = 从没打回过(存量行/正常行),语义正确。
    requeued_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DiscoveredPanLink(Base):
    """**公开平台**上发现的盘链(2026-10-02):知乎等平台的内容里**直接贴着的**别人的分享链。

    **为什么又开一张表**:`WechatPanLink` 的 `article_id` 是**外键**(链必须挂在公众号文章下),
    这里的链来自知乎回答,没有文章;**与 `XunleiResource` 也不同** —— 那张表记的是
    "已经在**迅雷**盘里"的资源,而这里抓到的是**夸克/百度**链,转存后落在**各自的盘**。

    `origin_url`(别人的原链)是去重键:同一条链被多个回答贴出只算一条。
    """

    __tablename__ = "discovered_pan_links"
    __table_args__ = (UniqueConstraint("user_id", "origin_url", name="uq_discovered_pan"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16), default="")       # 哪个平台发现的(zhihu)
    origin_url: Mapped[str] = mapped_column(String(500), index=True)    # 别人的原链(去重键)
    title: Mapped[str] = mapped_column(String(255), default="")         # 内容标题
    author: Mapped[str] = mapped_column(String(64), default="")         # 作者名
    source_url: Mapped[str] = mapped_column(String(500), default="")    # 内容链接(知乎回答)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/ok/failed/skipped
    message: Mapped[str] = mapped_column(String(200), default="")
    our_url: Mapped[str] = mapped_column(String(500), default="")       # **我方**分享链
    #: ★★★ **原帖的发布时间**(2026-10-16,用户口径「资源不在多,**在新在精**」)。
    #: 贴吧那条**早就把发帖时间抓到手了**(候选里带 `publish_at`),而这张表**没有这个字段**
    #: ⇒ **抓到了又丢掉**。没有它就**判不了"这条链有多新"** —— `found_at` 只是
    #: "**我们发现它的时刻**"(热榜那条纪律:抓到的时刻 ≠ 内容发布的时刻,老帖永远显示"刚刚")。
    publish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    pass_code: Mapped[str] = mapped_column(String(32), default="")
    #: ★★ **发现时的互动指标**(2026-11-26):JSON,形如 `{"liked_count": 17, "view_count": 96}`。
    #: 为什么必须存:这条链搬不动时走「**盘满直推源链**」,而卡片上的「对标数据」列读的是
    #: **本轮候选对象**的 metrics —— 积压行是从**这张表**重建出来的,表里没有它就等于
    #: **每一条直推的卡都缺对标数据**(实测 11-26 09:06 那批 7 条里 6 条为空)。
    #: ⚠️ 存的是**最后一次搜到它时**的值(每次搜到都刷新);搬不动期间不会更新 ——
    #: 卡片显示的是「我们发现它时的热度」,不是「现在」。
    metrics: Mapped[str] = mapped_column(String(255), default="")
    found_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class AgentStage(Base):
    """苗头 Agent 的关键词生命周期记忆(思维状态):苗头→上升→爆发→回落。"""

    __tablename__ = "agent_stages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    board: Mapped[str] = mapped_column(String(16))
    norm: Mapped[str] = mapped_column(String(128), index=True)
    kw: Mapped[str] = mapped_column(String(255), default="")
    stage: Mapped[str] = mapped_column(String(16), default="苗头")
    score: Mapped[int] = mapped_column(Integer, default=0)
    parts: Mapped[str] = mapped_column(String(255), default="")
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    __table_args__ = (UniqueConstraint("user_id", "board", "norm"),)


class AgentPush(Base):
    """苗头 Agent **每次成功推送**的一条记录(2026-11-28)。

    ## 为什么必须单独一张表(不能只靠 `AgentStage.parts`)

    `AgentStage` 是**原地升级**的生命周期记忆:同一个词今天「苗头」、明天「上升」,
    `parts` 会被下一轮覆盖。回测要找的是「**推送那一刻**的词带了哪些信号」——
    从阶段表反找只能拿到**现在的**标签,而且被推送的词经常在阶段表里根本没有行
    (2026-11-14 实测:17 条归因跨 45 天,每个信号的 total 只有 1~4 ⇒ 永远过不了
    `total>=5`,权重自 10-14 冻结)。

    ⇒ 推送成功时把 (board, norm, kw, stage, signals, score) 原样落一行;
    `agent_learning` 回测**直接读这里**,不再"猜"当时信号是什么。

    ⚠️ 只在**送达成功之后**写(未送达的阶段跃迁会被回退,不能算学习样本)。
    """
    __tablename__ = "agent_pushes"
    __table_args__ = (Index("ix_agent_push_win", "user_id", "pushed_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    board: Mapped[str] = mapped_column(String(16), default="")
    norm: Mapped[str] = mapped_column(String(128), default="", index=True)
    kw: Mapped[str] = mapped_column(String(255), default="")
    stage: Mapped[str] = mapped_column(String(16), default="")
    #: 推送那一刻的信号分解(空格分隔,与 `AgentStage.parts` 同形状)
    signals: Mapped[str] = mapped_column(String(255), default="")
    score: Mapped[int] = mapped_column(Integer, default=0)
    pushed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class WechatRewrite(Base):
    """AI 改写稿:对标文 → 原创可发布稿(持久化防丢失,支持多次改写对比)。"""

    __tablename__ = "wechat_rewrites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("wechat_articles.id"), index=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    content: Mapped[str] = mapped_column(Text(), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class AlertRule(Base):
    """用户自定义预警规则(每板块)。

    - rule_type=`threshold`:某指标(metric)超过 threshold 即预警;
    - rule_type=`new`:出现"新增"项(关键词/商品/词)即告知;
    - rule_type=`fixed_time`:按 alert_time(HH:MM)发送该板块总结。
    - keyword 非空时只对该关键词/项的变动预警;为空则监控全部。
    """

    __tablename__ = "alert_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    section: Mapped[str] = mapped_column(String(32))          # weibo/xianyu/douhot
    rule_type: Mapped[str] = mapped_column(String(16))         # threshold/new/fixed_time
    metric: Mapped[str | None] = mapped_column(String(32), nullable=True)  # growth/pct/delta/score/count
    threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    keyword: Mapped[str | None] = mapped_column(String(128), nullable=True)
    alert_time: Mapped[str | None] = mapped_column(String(8), nullable=True)  # HH:MM
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class LoginLog(Base):
    """登录日志(账号/IP/设备/时间)。"""

    __tablename__ = "login_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    username: Mapped[str] = mapped_column(String(64), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    ua: Mapped[str] = mapped_column(String(255), default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class AdminLog(Base):
    """操作日志(谁/何时/对什么/做了什么)。"""

    __tablename__ = "admin_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    admin_name: Mapped[str] = mapped_column(String(64), default="")
    action: Mapped[str] = mapped_column(String(128))   # 如 toggle_user/delete_user/set_config
    target: Mapped[str] = mapped_column(String(255), default="")
    detail: Mapped[str] = mapped_column(Text(), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class SystemConfig(Base):
    """系统设置(键值对,管理后台可改)。"""

    __tablename__ = "system_config"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text(), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class PushTask(Base):
    """本库每个排期分钟和推送类型至多一条任务。时间统一按上海本地时间保存。"""

    __tablename__ = "push_tasks"
    __table_args__ = (Index("ix_push_tasks_status_time", "status", "scheduled_at"),)

    scheduled_at: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    result_count: Mapped[int | None] = mapped_column(Integer)


class JobHeartbeat(Base):
    """**每个调度作业的"上次真实执行"**(2026-10-04 加)。

    为什么需要 —— 作业的"执行事实"此前**没有统一落点**:
      · 有的作业把痕迹写进 `runs`,但用的是**另一个名字**(`wechat_collect_tick` → `wechat_listen`,
        `collect_tick` → `weibo/baidu/xianyu/douhot`);
      · 有的作业(`disk_guard`/`data_cleanup`/`push_timeline`/`cross_account_discover` …)**压根不写**。
    于是"配置里说每天跑"与"实际跑没跑"之间**没有任何可查的对照** —— `resource_presence`
    就这么潜伏着:注册着、trigger 正确、`enabled=True`,**六天一次没跑**,直到人工比对才撞见。

    本表由 `scheduler` **自动维护**,分两个时机、是一件事的两半:

      · **注册时** `_add_job` 落一行、写 `first_seen_at`(只写一次)⇒ **注册了就一定有心跳行**;
      · **执行后** `_safe` 包一层 `_beat` 更新 `last_run_at/run_count/...`。

    ⚠️ **2026-10-05 更正**:此前这里写着"由 `_add_job` 自动维护(每个作业执行后 upsert 一行),
    所以注册了就一定有心跳" —— **两句都不准**:upsert 实际发生在 `_safe` 的包装器里(不是 `_add_job`),
    而且**只在执行后** ⇒ **注册了但没跑过的作业根本没有行**。"注册了就一定有心跳"是假的,
    而 `job_liveness` 判断"没心跳"时正是被这句话带偏的。现在补上注册时那一半,它才成立。
    """

    __tablename__ = "job_heartbeats"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    run_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(String(255), default="")
    # **该作业第一次被注册的时刻**(2026-10-05 加)。由 `scheduler._add_job` 在登记时写。
    #
    # ⚠️ **为什么非要它**:对账脚本要判"没心跳 = 真漏跑 还是 还没到第一次执行点",
    # 而此前只能用**全表最早一条**当基线 —— 那是"心跳机制上线时刻",不是"这个作业的注册时刻"。
    # 于是刚加进来的作业(如 13:10 注册、每天 09:30 触发)会被误判成"注册了却从没执行过"。
    # 有了这一列,判据才是"自**它自己**注册起,本该触发过吗"。
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # **上一次执行耗时(毫秒)**(2026-10-07)。为什么要有它:排期错峰、判断"哪个作业占着单写者
    # 的锁最久"全靠它,而在此之前**全仓拿不到任何时长**(见 `RunRecord.finished_at` 的说明)。
    # 由 `scheduler._safe` 在作业外层计时 —— 一处覆盖全部作业,不用改几十个调用点。
    last_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


class NameLexicon(Base):
    """**从数据里学出来的"人名/网红名"**(2026-10-04,用户口径)。

    用户原话:"大瓜一版标题上都会有明星或者公众人物网红的名字……大瓜也可以加一条
    **标题是否带人名**,如果带人名就可去判断一下"、"大瓜**慢慢的学习**可以"。

    ⚠️ **为什么是"学"而不是"写一张名单"**:明星/网红的名字**天天在变**,
    写死的名单必然过期(而且过期了没人知道)。所以按用户说的"慢慢学":
    凡是被判为**大瓜**的标题,把它去掉事件词后剩下的中文片段当**候选名**记一次;
    同一名字**攒够 N 次**才算数 —— 这样 `某明星` 这种泛称会因为"太泛"要么被停用词挡掉、
    要么永远达不到阈值,而真名字会自然浮上来。

    ⚠️ 它只是**弱信号**(在 `category_topics.classify` 里排在其他类目之后):
    有人名**不等于**是瓜 —— 用户也说"如果带人名就**可去判断一下**",是"去看看",不是"直接收"。
    """

    __tablename__ = "name_lexicon"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    hits: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now,
                                                 onupdate=datetime.now)


class GroupMember(Base):
    """付费群会员:按入群时间+周期自动生成续费提醒与超期踢人名单。

    状态机(每日 tick 自动流转,仅供展示;自动私信/踢人需接微信机器人,预留 status 字段):
    - active: 未到期
    - due:     到期后 24h 内(该私信收续费)
    - overdue: 到期超 24h(该踢出群聊)
    - renewed: 已续费(last_renewed_at 刷新后回到 active)
    - kicked / exempt: 人工标记
    """

    __tablename__ = "group_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)  # 归属平台账号
    group_name: Mapped[str] = mapped_column(String(128), default="")          # 哪个群
    nickname: Mapped[str] = mapped_column(String(128), default="")            # 群昵称
    wechat_id: Mapped[str] = mapped_column(String(128), default="")           # 微信号(可选,私信用)
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    cycle_days: Mapped[int] = mapped_column(Integer, default=30)              # 续费周期(天)
    last_renewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")         # active/kicked/exempt
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class HotspotEvent(Base):
    """热点事件:跨平台/跨变体标题的同一真实事件归并后的上层实体。

    Hotspot(单平台单标题快照) → 归一化 + bigram 相似度聚类 → Event。
    事件层回答"这个事件现在什么阶段/在几个平台/峰值多少",是跨平台共振
    与生命周期分析的基础。归并算法纯本地(字符 bigram Jaccard,无外部依赖)。
    """

    __tablename__ = "hotspot_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    primary_title: Mapped[str] = mapped_column(String(255), default="")   # 首次出现的标题
    norm_title: Mapped[str] = mapped_column(String(255), index=True)      # 规范化主键词
    platforms: Mapped[str] = mapped_column(String(255), default="")       # JSON ["weibo","baidu",...]
    platform_count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    peak_value: Mapped[float] = mapped_column(Float, default=0)           # 峰值热度
    peak_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sample_count: Mapped[int] = mapped_column(Integer, default=0)         # 归并的快照条数
    status: Mapped[str] = mapped_column(String(16), default="active")     # active/ended
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reappear_count: Mapped[int] = mapped_column(Integer, default=0)       # 复燃次数(ended 后再现)
    last_growth: Mapped[float | None] = mapped_column(Float, nullable=True)  # 最近一次样本增长率


class EventMembership(Base):
    """事件成员映射:(板块, 规范化标题) → 事件。不改五张平台老表结构。"""

    __tablename__ = "event_memberships"
    __table_args__ = (UniqueConstraint("user_id", "event_id", "board", "norm_title",
                                       name="uq_event_member_identity"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    board: Mapped[str] = mapped_column(String(16))                        # weibo/xianyu/douhot/baidu
    norm_title: Mapped[str] = mapped_column(String(255))
    event_id: Mapped[int] = mapped_column(ForeignKey("hotspot_events.id"), index=True)
    latest_value: Mapped[float] = mapped_column(Float, default=0)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class NotificationLog(Base):
    """通知送达日志:关键告警(事件级 notify_incident)的投递记录与重试审计。"""

    __tablename__ = "notification_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    channel: Mapped[str] = mapped_column(String(32), default="feishu")  # feishu/email/webhook
    section: Mapped[str] = mapped_column(String(32), default="")        # 业务板块/事件类型
    title: Mapped[str] = mapped_column(String(255), default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=1)           # 重试次数
    error: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class PushLedger(Base):
    """**推送台账**(2026-10-16,用户口径「客户反馈信息太多看不过来,加日结/周结,每个板块都配上」)。

    记的是**某个群那天真的收到了什么** —— 日结/周结的**唯一数据源**。

    **为什么必须有这张表**(不是把业务数据再存一遍):
      · `resource_presence`(小红书/快手/贴吧/B站/知乎)那张卡**从来不落库** ⇒
        想按板块日结,先得知道昨天到底推出去了什么;
      · 而且日结要回答的是「**客户昨天收到了什么**」,业务表答不了 ——
        **采到了但没发出去的**(被去重掉、那个板块没配群、卡片发送失败)都在业务表里,
        客户却**从没见过**;拿业务表当日结 = 把没发的东西算成"发过了"。

    ⚠️ **一次推送写一行**(写的时候不聚合):同一资源昨天推了 3 轮就是 3 行,
    聚合成 `pushes=3` 放到**读**的时候做 —— 窗口计数与"谁被反复推"才有干净语义。
    """

    __tablename__ = "push_ledger"
    __table_args__ = (Index("ix_push_ledger_win", "user_id", "section", "pushed_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    #: **落地的那个群**(不是逻辑板块):抖音线索走同行群、热榜走 douhot,
    #: 日结必须发回**内容实际出现的那个群**,所以键取"群",不取"平台"。
    section: Mapped[str] = mapped_column(String(32), default="", index=True)
    #: 聚合键(资源名 / 文章 id / 作品 id)—— 日结靠它把"同一资源推了 3 次"并成一条
    item_key: Mapped[str] = mapped_column(String(255), default="")
    title: Mapped[str] = mapped_column(String(255), default="")
    url: Mapped[str] = mapped_column(String(500), default="")        # 「对标作品」/原帖
    pan_url: Mapped[str] = mapped_column(String(500), default="")    # 我方链(有才写)
    #: ★★ **原作者的源链**(2026-11-30):`pan_url` 只记**我方链**(`_my_of`),转存一断
    #: 它就恒空 ⇒ 台账上「wechat 带盘率」直接从 92% 掉到 0%,而同期文章 76% 有源盘链
    #: (近 7 天 wechat 无盘 440 行里 **405 行的文章本身带 `pan_urls`**)。
    #: 那一列量的是**转存覆盖率**,不是"这篇文章有没有资源" —— 客户看到的也是两条不同的链。
    #: ⇒ 单独存一列,统计/回看用它,`pan_url` 的语义(客户能直接点的我方链)**一个字不动**。
    #: ⚠️ **不参与判重身份**:判重仍走 `pan_id`(源链优先,见 `_pan_id_of`)。
    src_pan_url: Mapped[str] = mapped_column(String(500), default="")
    #: **判重身份**(2026-11-19):`pan_key()` 归一后的串,可能是我方链、也可能是**源链**。
    #: ⚠️ 为什么不能复用 `pan_url`:那一列同时是**日结「资源」列的链接**与 `lead_mode`
    #: 判据(必须是客户能点的我方链),而判重需要的是"同一份资源"的身份 —— 两者在
    #: 「原作者的链」这一档上不同(客户点源链会随对方取消分享而失效)。
    #: 更关键的是:**我方链不是稳定的资源身份** —— 实测 310 条我方链里 67 条(21.6%)
    #: 挂着 >1 个不同源链(`7728b469a574` 在资源库里登记的是「儿童涂色填色模板大全」,
    #: 台账上却挂着公考答题卡/作文稿纸/2027日历三份不相干的东西 ⇒ `_enrich` 的
    #: 资源级复用错配)。拿它判重 72h 会**误挡 282 行真实的不同资源**。
    #: 存量行为空串 = 上线前的行,读取端回落到 `pan_url`(见 `recent_pan_keys`)。
    pan_id: Mapped[str] = mapped_column(String(255), default="")
    pan_type: Mapped[str] = mapped_column(String(16), default="")    # 夸克 / 百度 / 迅雷
    author: Mapped[str] = mapped_column(String(64), default="")      # 对标账号
    metrics: Mapped[str] = mapped_column(String(255), default="")    # 热度(JSON 串)
    pushed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class DemandScan(Base):
    """**每一次扫评论的记录**(2026-10-30,用户口径:「先收集数据发到管理群,再根据数据改策略」)。

    为什么不只靠 `demand_names`:那张表只留"抽到名字的",而**策略调整最需要的是分母** ——
    扫了多少条视频、其中多少条是求1型、平均密度多少、哪些号一直不命中。
    没有这张表,"命中率 5%"和"根本没扫到东西"在库里长得一样(本仓最忌的假成功)。

    一行 = 一条被扫过评论的视频(含未命中)。
    """

    __tablename__ = "demand_scans"
    __table_args__ = (UniqueConstraint("user_id", "aweme_id", "scanned_date",
                                       name="uq_demand_scan_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    #: ★ 2026-10-30:抖音之外**还有小红书**(用户「小红书上的热点大瓜应该更好监控」)。
    #: 两个平台进同一张表,汇总时**分开列**,别混成一个命中率。
    platform: Mapped[str] = mapped_column(String(16), default="douyin", index=True)
    aweme_id: Mapped[str] = mapped_column(String(64), index=True)
    scanned_date: Mapped[str] = mapped_column(String(16), index=True, default="")  # YYYY-MM-DD
    author: Mapped[str] = mapped_column(String(64), default="")
    title: Mapped[str] = mapped_column(String(255), default="")
    url: Mapped[str] = mapped_column(String(500), default="")
    total: Mapped[int] = mapped_column(Integer, default=0)      # 拉到的评论数
    ones: Mapped[int] = mapped_column(Integer, default=0)       # 整条就是 1 的
    demand: Mapped[int] = mapped_column(Integer, default=0)     # 带求语气的
    dup_ratio: Mapped[float] = mapped_column(Float, default=0.0)
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)   # 是否判为求1型
    #: ★ 2026-10-30 用户:「小红书大多都会有**加入群聊**」—— 网页端拿不到群消息
    #: (只有二维码入口 + 要 App 加入),但**挂没挂群聊**本身是个信号:挂了群的帖子
    #: 往往是吃瓜/资源集散地。这里只记录这个事实,不假装能读群内容。
    has_group: Mapped[bool] = mapped_column(Boolean, default=False)
    #: 这条是不是**主题相关**(大瓜/资源),而不是"英语学习群/扩列群"这类纯社交群。
    #: 只记录、暂不参与推送 —— 先攒数据决定要不要拿它当闸门(2026-10-30)。
    topic_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    why: Mapped[str] = mapped_column(String(32), default="")        # 求/1密度 | 重复评论
    name: Mapped[str] = mapped_column(String(128), default="")      # 取到的名字(可能空)
    #: ★★ **这条视频的发布时间**(2026-11-24,用户「有的大瓜已经是很久之前的了」)。
    #: 加它之前这张表只有 `scanned_at`(我们扫它的时刻),于是「这条素材有多老」
    #: **在库里查不出来** —— 而正是这个缺口让三年前的老视频被反复当新素材扫。
    #: 取值优先级:`publish_at`(协议 `create_time`)→ 抖音雪花 id 高位 `int(aweme_id)>>32`。
    #: `None` = 两个来源都判不了(要在汇总里显形,不许静默当"新鲜")。
    publish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    scanned_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class DemandName(Base):
    """**评论区在求的资源名**(2026-10-30,用户口径:监控「大瓜」名称,**只存名字、不落网盘**)。

    ## 为什么单独一张表
    这张表回答的是**需求侧**问题:「观众在评论区反复问的那个名字是什么」——
    与 `douyin_leads`(供给侧:谁的视频在推、带了什么盘链)是两条不同的口径。
    混在一起会把"有人求"读成"有人在卖"(反过来也一样)。

    ## 一行 = 一个名字(同一平台)
    `demand_hits` 只统计**带"求"语气**的评论条数(`求/在哪看/叫什么/谁有/想要…`),
    `mention_hits` 统计**提到该名字**的评论条数(不问也算)。
    两个数一起看才能区分"很多人点名要"与"很多人只是顺口提到"。

    `samples` 存 JSON:`{"comments": ["求《X》…", …], "video": "https://…"}`
    —— 名字是从哪条评论里抽出来的,要能回溯(否则没法判断抽取是不是抽歪了)。
    """

    __tablename__ = "demand_names"
    __table_args__ = (UniqueConstraint("user_id", "platform", "name",
                                       name="uq_demand_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16), default="douyin", index=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    demand_hits: Mapped[int] = mapped_column(Integer, default=0)
    mention_hits: Mapped[int] = mapped_column(Integer, default=0)
    #: ★ **「扣1」跟帖数**(2026-10-30,用户口径「根据作品里面的**求和1**来判断火爆程度」):
    #: 推广号用「扣1看完整版」拉互动,评论区整条回复 `1` 的数量就是**热度**。
    #: 它和 `demand_hits`(有人求)是两种信号:一个是"想要",一个是"被勾住了"。
    #: ⚠️ 2026-11-25 之前它**基本恒为 0**(328 行里 326 行):累加写在书名号循环里,
    #: 而近期标题几乎不带《》 ⇒ `demand_min_ones=20` 这条准入从来没生效过。
    #: 现在整条视频的扣1 归给它上面抽到的**所有**名字(同名只算一次,见 `credited`)。
    ones_hits: Mapped[int] = mapped_column(Integer, default=0)
    #: **名字出自几个作品标题** —— 名字的主要来源是标题(「基本上作品名都有资源名」)。
    title_hits: Mapped[int] = mapped_column(Integer, default=0)
    #: **这些作品的评论总数之和** —— 「1」拿不到时的**火爆度代理**:
    #: 2026-10-30 实测 17,961 条评论的视频,按热度排序的前 3 页 60 条里 **0 条「1」**
    #: (零赞的跟帖排在很后面),所以「扣1」只能作辅助,**评论总量才是可得的火爆度**。
    heat_score: Mapped[int] = mapped_column(Integer, default=0)
    video_hits: Mapped[int] = mapped_column(Integer, default=0)   # 出现在几个视频的评论里
    samples: Mapped[str] = mapped_column(Text, default="{}")      # JSON: 例子 + 出处
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    #: 上次推送时间 —— 用来避免每轮把同一批名字反复推到群里(默认 48 小时内不重推)
    last_pushed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: ★ **拿去过 `douyin_leads` 当搜索词的时刻**(2026-11-13)。NULL = 还没喂过搜索。
    #: 「推给客户了」和「去抖音找过它」是两件事:没有这一列,`demand_names` 里的名字
    #: 永远只在推送侧循环,从没进过搜索 —— 实测近 7 天 10 个名字 **0 个**进过词表。
    #: 与 `HotWordSeen.fed_search_at` 同一口径(**搜索完成后才打戳**,挂了不消耗)。
    fed_search_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
