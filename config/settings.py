"""配置中心:从 `.env` 读取全部运行配置。

使用 pydantic-settings 强类型解析,所有敏感项仅经环境变量注入,禁止硬编码。
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """系统运行配置(字段与 doc/dev.md §4 配置中心对应)。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---- 采集 ----
    # ⚠️ 2026-10-03 全项目审查:删掉 13 个**生产代码零引用**的配置 —— 其中 3 个
    # (`INDEX_SOURCES`/`ALERT_MODE`/`FEISHU_DAILY_CRON`)**用户已在 `.env` 里配了却毫无作用**,
    # `.env.example` 也把它们当生效项列出。留着的害处很具体:下一个人照它去改,改了不生效。
    # 删的清单:baidu_cookie / wechat_traffic_cron(作业早已停用)/ index_sources / mock_index /
    # alert_mode / slope_threshold / min_heat / min_samples(前者多为旧指数分析残骸)/
    # feishu_daily_cron·feishu_wechat_cron·feishu_insight_cron·weekly_summary_cron
    # (**已被 `push_timeline.PUSH_KINDS` 取代**,改推送时段去那里)/ data_dir(备份路径是从库路径推的)。
    weibo_cookie: str = ""          # 微博登录态
    douyin_cookie: str = ""         # 抖音创作者中心/巨量算数登录态
    # B站 cookie(2026-10-05):`space/wbi/arc/search` 的**风控比普通搜索严得多** ——
    # 实测同一时刻 `search/type` 两边都正常,而 space 端点**本机家宽能过、机房 IP 稳定
    # `code=-352 风控校验失败`**(带 `v_voucher`,是应用层身份校验而非频率限制);
    # **配上登录 cookie 后两边都能过**。所以:本地跑 `python scripts/bili_login.py` 扫一次码
    # 写进 `cookie_store` 即可 —— **这个作业挂 `wechat`(本机),不必再往远程搬 cookie**。
    # 本字段只作兜底(临时手工指定),平时留空。
    bili_cookie: str = ""
    goofish_cookie_file: str = "data/goofish_cookie.txt"  # 闲鱼登录 Cookie 文件(gitignored)
    #: 闲鱼监控关键词(2026-10-25 用户口径:只留「虚拟资料 + 下载安装包」)。
    #: 旧表(`ps教程,网盘资源,代充,剪映会员,软件,素材,cad,ae,pr,office,会员,课程,影视,源码`)
    #: 太宽泛:近 7 天 4385 条里 **会员/代充/剪映会员占 925 条**,那是"卖服务"不是"卖资料";
    #: `软件` 也太泛。现按产出重选 11 个词(素材 816 / 课程 543 / 网盘资源 228 …),
    #: 砍掉:会员、代充、剪映会员、影视、源码,以及 pr/ae/office/cad 这类具体软件名。
    xianyu_keywords: str = ("网盘资源,素材,课程,教程,模板,电子书,学习资料,考试资料,"
                            "软件下载,安装包,apk")
    xianyu_top_n: int = 100         # 前 N 虚拟商品榜(搜索级,无风控)
    xianyu_detail_limit: int = 10   # 慢速抓详情(想要数)的商品数;详情是触发 mtop 风控的最大爆发点,默认降到 10
    xianyu_deep_interval_hours: int = 6  # 闲鱼深采自动跑的最小间隔(小时):搜索接力深采时,距上次成功深采≥该值才跑,防风控
    xianyu_request_delay: float = 8.0  # 闲鱼相邻请求间隔(秒,带抖动);比通用更大,防 mtop 风控
    xianyu_batch_keywords: int = 5     # 每次采集最多处理的关键词数(风控降频:少量多次,按运行数轮转覆盖全部)
    xianyu_cooldown_minutes: int = 30  # 闲鱼触发人机验证(滑块)后,暂停采集该分钟数,避免反复撞枪口
    # **采集路径**(2026-10-02 定,2026-10-08 重定):
    #   `xianyu_prefer_protocol=True` ⇒ **协议优先**,失败(限流/人机验证/令牌失效)回落浏览器;
    #   `xianyu_use_browser=True`     ⇒ 允许那条兜底存在(设 False = 只用协议,不兜底)。
    #
    # 2026-10-08 之前默认走浏览器,因为纯协议一律被 `RGV587_ERROR::哎哟喂,被挤爆啦` 挡住,
    # 而当时的归因是错的("账号级" —— 已证伪,匿名请求同样被挤爆)。**决定性实验**
    # (`tools/xianyu_replay_probe.py`)把页面自己发的请求逐字节抓下来用 Python 重放:
    # 连**普通 `requests`** 都回 `SUCCESS::调用成功` ⇒ **卡的是 cookie,不是出口、不是 TLS、
    # 也不是请求头**(那个请求只有 `Accept`/`Content-type` 两个头)。
    # 我们当年只贴了"登录三件套",而页面发出去的是**整套 jar** —— 里面
    # `sgcookie`/`tfstk`/`_hvn_lgc_` 这些由阿里 Havana 风控 SDK 发的 cookie 才是被校验的东西。
    # 换成整套后实测 **3/3 关键词、每个约 0.35 秒**(浏览器那条要 10~20 秒,且偶发
    # `TargetClosedError` 导致整轮失败 —— 2026-10-08 00:43 就失败过一次)。
    #
    # ⚠️ **整套 jar 从哪来**:`python tools/xianyu_export_cookie.py`
    # (**别再手工从浏览器 Network 里抄** —— 抄不全,而且没人知道漏了哪一项)。
    xianyu_prefer_protocol: bool = True
    xianyu_use_browser: bool = True
    xianyu_proxy_url: str = ""      # 闲鱼专用"单一固定"出口代理(http://user:pass@host:port,如住宅IP);留空直连。勿用轮换代理池——mtop token/session 绑定出口 IP
    # 闲鱼浏览器**闲置多久自动关**(秒;**≤0 = 不关**,退回旧行为)。为什么要关:
    # `xianyu_browser.get_client()` 是进程级单例,而全项目**没有任何调用方调 `close()`** ——
    # 只有进程退出时才关一次,于是那个**可见窗口会一直挂在桌面上**(2026-10-04 实测挂了
    # 10.5 小时、1.4 GB;用户看到的是"监控开的浏览器没关、还停在 about:blank")。
    # 轮内复用不受影响(一轮里多个关键词仍共用一个页面),代价只是每轮多 10~20 秒启动。
    xianyu_browser_idle_close_sec: float = 900
    weread_cookie: str = ""         # 微信读书 Cookie(免费监听数据源;优先用平台内按用户配置的「weread」Cookie)
    wechat_reader_platform_url: str = ""  # 读书平台地址(wewe-rss v2 兼容,免费全量文章列表;如 https://weread.xxx 自建实例)
    wechat_reader_token: str = ""   # 读书平台 token(含 vid 的 JWT)
    wechat_reader_vid: str = ""     # 读书平台 vid(微信读书用户ID)
    wechat_werss_url: str = ""      # 自建 WeRSS(rachelos/we-mp-rss)地址,免费全量列表首选源;配了它就优先于上面的读书平台
    wechat_werss_ak: str = ""       # WeRSS Access Key(管理界面「Access Key 管理」创建)
    wechat_werss_sk: str = ""       # WeRSS Secret Key(创建时只显示一次)
    wechat_sync_max_pages: int = 3  # 一键同步默认最多翻页数(history_by_ghid ¥0.14/页,每页约10次发文)
    wechat_sync_push_limit: int = 20  # 一次「同步文章」转存+推飞书的篇数上限(资源文优先;同盘链去重后仍超量才截断)
    wechat_burst_min_reads: int = 100  # 爆点检测最低站内阅读(微信读书口径,免费数据)
    wechat_burst_median_mult: float = 3.0  # 爆点判定:新文阅读 ≥ 同号近14天中位数×该倍数
    wechat_dormant_retire_days: int = 7  # 死号清理:连续 N 天无发文自动停监控(2026-10-01 用户口径"一星期没发文就取消";0=关闭)
    # ⚠️⚠️ **改成 -1(全量)**,2026-10-07 —— 起因是实测出来的**公众号滞后 25.5 小时**。
    # 查下来**不是 bug,是设计**:自适应分批是 `ceil(有效池/定点数)`,
    # 池 187 活跃 / 4 个定点 ⇒ 每轮 47 号 ⇒ **4 轮才转一圈 = 24 小时**,
    # 也就是**每个号 24 小时才被看一次**(实测 25.5h 完全吻合)。
    # 用户口径是**时效**,所以改成每轮跑全部号 ⇒ 每号 **6 小时看一次**。
    #
    # ⚠️ 代价**比看上去小**:一轮从 ~3 分钟涨到 ~11 分钟(187 号),而
    #   · **列表额度不增加** —— 轮转窗口机制没变,窗口外的号照样只取 cover;
    #   · **正文抓取总量不增加** —— 每篇只抓一次(入库即去重),只是分散到更多轮;
    #   · cover 来自每轮**一次性**拉的书架,不是每号一次。
    # 真正的成本只是"时间",而那几个定点是错开的(见 scheduler 的说明)。
    wechat_listen_batch_size: int = -1
    #: **App 路额外吃多少个"窗口外"的号**(2026-10-10)。
    #: 背景:网页 `/web/mp/articles` 有**会话额度(实测 29)** ⇒ 每轮只问 `_LIST_WINDOW=25` 个,
    #: 而号池里有 bookId 的有 **206 个** ⇒ 精确阅读数覆盖率实测只有 **44%**(近30天)。
    #: App 路(`/book/articles`)是**另一套鉴权与配额**,且 2026-10-10 起已纯 HTTP、不需要模拟器
    #: ⇒ 它可以补网页吃不到的那些号。本项 = 每轮**额外**让 App 多覆盖几个。
    #:
    #: ⚠️ **默认 0 = 与旧行为完全一致**(App 只服务网页窗口内的号)。
    #: ⚠️ **App 的配额上限是未知的**,所以加量要**一档一档来**,并盯 `runs.detail` 里的
    #:    `app_fail`(发出去被拒)与 `app_blocked`(熔断主动没发) —— **只成功不失败才往上加**。
    #:    代价不对称:网页路那次被账号级拦 `-2041`,**一周**才恢复。
    #:    参考:206 个号,网页 25/轮 ⇒ 全覆盖要 8~20 轮;加上 20 ⇒ 约 4~5 轮;加满 181 ⇒ 一轮。
    #: ⚠️ **2026-10-20 起不再参与列表决策**:阅读数按「上次成功刷新」轮转
    #: (见 `_needs_reads_refresh`),本项保留仅为配置兼容,当前是**空转**。
    wechat_listen_app_extra: int = 0
    #: ★ **每账号每轮"问列表"的请求预算**(2026-10-22 加)。默认 **20**。
    #:
    #: ## ⚠️ 先读这条:今天的 `-2041` 不是额度,是**身份档**
    #: 2026-10-22 17:45 的干净对照(同一分钟、同一本书):
    #:     纯 HTTP 现铸 **eink** token + eink 头  ⇒ `-2041`(换新铸也一样)
    #:     模拟器里 **App 签发** token + app 头   ⇒ **97 篇 / 93 篇带精确读数**
    #: ⇒ 白天全 `-2041` 的真因是**库里的凭据是 eink 档**,不是"额度被打光"。
    #:   `refresh_with_wake` 已改回**模拟器 App token 优先**(HTTP 只兜底)。
    #:
    #: ## 那本项还要不要?要 —— 但它的理由是**防御**,不是今天的主因
    #: 10-18 有真额度记录:一轮硬打 80+ 发后立刻 `-2041`,随后转 `-2014 频率过高`。
    #: 本项 + 「最久没问过」排序把额度摊到多轮:
    #:   · 不让任何一轮把**真**额度一次打穿(那天 `new=420` 的积压轮问完了 60+ 个号);
    #:   · 预算内的号轮转,覆盖靠多轮兑现,而不是每轮都问固定的前 N 个。
    #: 预算 = `本项 × App 账号数`;超出的号本轮只取 cover。
    wechat_listen_reads_budget_per_acct: int = 20
    #: ★ **每个号两次成功刷新的最长间隔(小时)**(2026-11-28 加)。默认 **24**。
    #:
    #: 旧判据(`_needs_reads_24h`)"近 24h 有新文才查"会让**天天发文的号每轮都被问**,
    #: 而**没有新文的号永远不问** —— 实测近 8 天每天只有 16~25 个号拿到读数,
    #: 其中 10 个热号几乎天天刷,27 个有文章的号**全期 0 读数**(额度被同一批号吃掉)。
    #:
    #: 新判据按**上次成功刷新**轮转(`_needs_reads_refresh`):
    #:   · 从没成功刷新过 ⇒ 问;
    #:   · 上次刷新之后**又发过新文**(publish_at 更晚)⇒ 问;
    #:   · 距上次成功刷新 ≥ 本项小时数 ⇒ **到期补刷**(没有新文的号也能更新历史文章读数)。
    #: 成功刷新后 24h 内不再问,把额度让给没轮到的号。失败**不**记刷新时间。
    #: ⚠️ 设成 0/负数 ⇒ **关闭周期补刷**,只在出现更新的新文时才问(逃生门)。
    wechat_listen_reads_refresh_hours: float = 24.0
    #: ★ **是否只保存"网盘文章"**(2026-10-23 用户口径变更)。
    #:
    #: 用户原话:「有一些文章里会有盘链,有一些会在阅读原文里,如果都没有的就可以判定
    #: 不是属于网盘的文章了」⇒ **正文(含「阅读原文」外链)里都找不到盘链 ⇒ 不入库**。
    #:
    #: ⚠️ 旧的 `require_pan=False`(2026-09-26 口径「找不到链接的也必须推送名称」)已作废;
    #: 但**判定必须看过正文**,所以入库前会**对每篇都抓一次正文**(`fetch_article_content`
    #: 已经会把「阅读原文」的 URL 拼进正文)。只按标题词表判断会误杀:
    #: 实测当天 330 篇"无盘链"里,大量是「课程/资料/图纸/剧本」——标题不在词表里,
    #: 旧逻辑**根本没抓正文**,于是真资源被当成噪音。
    #:
    #: 边界:**正文抓不到(风控壳页/网络失败)时保守入库**,不据此判"没有盘链"
    #: (不知道 ≠ 没有;误杀真资源比多存几篇噪音贵得多)。
    wechat_require_pan: bool = True
    #: ---- 阅读数**增长判读**(2026-10-10,dajiala 摘除后重启的那组列)----
    #: 判据见 `app/services/wechat/read_trend.py`:**只看增速,不看绝对值**
    #: (阅读数是累计量,绝对值系统性偏向老文章 —— 与 `DouyinLead.share_count` 同一个 confound)。
    #: ⚠️ 两条防噪阈值不是凑数,是这类公式的必然毛病:
    #:   `min_span_h` —— 两个采样点挨太近,分母趋零 ⇒ 速率会被放大成天文数字;
    #:   `min_delta`  —— 冷门号"最近多了 1 个阅读"也算出极高速率,纯噪声。
    wechat_read_trend_enabled: bool = True
    wechat_read_trend_min_span_h: float = 2.0     # 观察窗短于这个小时数就不判(返回空)
    wechat_read_trend_min_delta: int = 20         # 增量小于这个数就不判(返回空)
    #: **盘的优先级**(2026-10-11,用户口径:同一资源夸克和迅雷都有时**优先夸克**)。
    #: 判据是**空间** —— 夸克盘最宽裕,而迅雷盘只剩 ~1%。逗号分隔、**小 = 优先**。
    #: 影响的是「**复用哪条链**」(链从哪个盘取),**不是**「把资源搬到夸克」——
    #: 后者要下载+上传,我们没有那条链。
    pan_prefer_order: str = "quark,baidu,xunlei"

    quark_cookie: str = ""                 # 夸克网盘 Cookie(pan.quark.cn 登录后复制);用于转存对标文的分享
    quark_save_dir: str = "/redian监听"     # 转存目标目录(自动逐级创建)
    quark_fid_store: str = "data/quark_fid_cache.json"  # 目录 fid 持久缓存(大盘免重扫;幽灵同名复用)
    quark_share_password: str = ""         # 二次分享提取码(空=无)
    #: **转存前判满的阈值**(2026-11-11)。夸克账号池里使用率 ≥ 这个值就当"满了"、换下一个号。
    #: 为什么不是 1.0:转存是**先落文件再判配额**,98% 的盘常常正好装不下一个几 GiB 的包
    #: (失败文案就是 `capacity limit`)。留 2% 余量能少撞一轮再换号。
    quark_quota_limit: float = 0.98
    #: **宣传简介**所在的目录名(2026-10-08)。填了之后:每次转存完、**建链之前**,
    #: 会把该目录里的文件**复制**进资源目录,让简介跟着资源一起被对方拿走。
    #: ⚠️ 三条实测结论(别再试回去):
    #:   ① 夸克**没有上传接口** ⇒ "往别人资源里加我自己的文件"没法靠上传;
    #:   ② 也**不能**用"存自己建的分享"——夸克直接回 `41017 用户禁止转存自己的分享`;
    #:   ③ **复制**(`/1/clouddrive/file/copy`)可用且已实测:简介本来就在我们盘里,
    #:      复制不动分享、不受限制、无需提取码。
    #: ⇒ 你只要把简介放在盘里某个固定目录(默认 `/监听宣传`),改内容直接改那个文件。
    #: 万一目录名找不到:只记警告并跳过,**不会**悄悄建个空目录。
    pan_intro_quark_dir: str = ""
    #: 百度网盘的**宣传简介目录**(我们盘里装着简介的那个目录)。
    #: ⚠️ 与夸克侧同一条纪律:简介要**夹在「转存」与「建分享」之间**放进去 ——
    #: 先建链再放简介,链子快照的就是没有简介的那份,对方保存下来永远看不到它。
    #: 留空 = 不做(行为与以前一致)。
    pan_intro_baidu_dir: str = ""
    #: 迅雷网盘的**宣传简介目录名**(我们盘里的那个,如 `监控简介`)。
    #: ⚠️ 同一条纪律:简介**并进分享清单**,不做复制 —— 建链时就带上。留空 = 不做。
    pan_intro_xunlei_dir: str = ""
    #: 抖音撞到 `verify_check`(要求过验证)后的**冷却小时数**(2026-10-08)。
    #: 冷却期内**一个请求都不发**(连体检探针也不发)—— 因为本仓文档自己的话是
    #: 「每试一次都是一次风控输入」,而滑块**绕不过去**(GitHub 调研:无开源项目解决过)。
    #: 解冻只有一条路:**重新导出 cookie**(说明人已经在浏览器里过完验证了)。
    douyin_verify_cooldown_hours: float = 6.0
    #: **验证冷却期内不再"重试"抖音线索**(2026-10-17,按实测数据定的)。
    #: 起因:用户收到告警「douyin_leads 近24h 失败 **9/24 次(连续2轮)**」。查原文判定是
    #: `search_nil_info.search_nil_type=verify_check`(**被要求过验证**,不是登录态过期)
    #: ⇒ 动作只有一个:**等 + 别再打**。而 `retry_failed_runs` 每 30 分钟就会重跑一次
    #: ⇒ **每次重试都真的打 8 次抖音搜索**(浏览器兜底那一跳)。
    #: ⚠️ **代价是量出来的**:那 6 次重试成功一共只换来 **3 个新群 / 0 条新搬**
    #: (线索 30 条几乎全是已见过的),却花了约 **72 次额外搜索** ⇒ 不值得。
    #: 置 False 可回到"重试照打"(若哪天需要那份兜底产出)。
    douyin_retry_skip_in_cooldown: bool = True
    pan_transfer_enabled: bool = True      # 是否自动转存(需 quark_cookie;失败回落原链接推送)
    #: ★★ **百度转存总开关**(2026-11-24,用户拍板「暂时先放弃百度转存,等有空间了再加回来」)。
    #: 置 False ⇒ **一条百度链都不去试转存**(连配额探针都不打):`pan_discovery` 直接把它
    #: 记 `pending` + 走「跳过转存、直推源链」那条路(客户照样拿到那条链,只是不是我们的),
    #: `wechat/_enrich` 的百度转存块整块跳过。
    #: ⚠️ 与「盘满」是**两件事**,但出口相同:盘满时是**试了才知道搬不动**,这里是
    #: **按配置不试** —— 消息措辞必须分开(否则运维会去查一个根本没满的盘)。
    #: ⚠️ 恢复转存**只需把这个值改回 true**(池里的号没被动过),不必重新登录。
    pan_transfer_baidu: bool = True
    pan_transfer_backfill_limit: int = 8   # 每轮监听额外补转存的历史文章数
                                           # (同步当场转存失败/早于该逻辑入库的旧文,靠这个队列慢慢补)
    wechat_resonance_hours: int = 48         # 资源共振窗口(同一盘链 N 小时内 ≥2 篇文章)
    wechat_repush_window_hours: int = 24     # 补推窗口:入库 N 小时内未送达飞书的文章还要补
    wechat_repush_limit: int = 100           # 单轮补推篇数上限(超出留给下一轮,不一次刷屏)
    # ⚠️ 20 → **45**(2026-10-07):监听改成**全量一轮**(见 `wechat_listen_batch_size`),
    # 一轮从 ~3 分钟涨到 ~11 分钟 —— 20 分钟的 TTL **够但太紧**(万一某轮慢一点,
    # 就会被当成"进程已死"允许后来者接管 ⇒ **两轮并行扫同一批号** ⇒ 重复推送)。
    wechat_listen_lock_ttl_minutes: int = 45
    weread_shelf_gate: bool = True    # 监听轮书架粗筛:1 次书架先分"谁没更新",cover 只问有变化的号(判据可证安全,任何不确定自动停用)
    weread_shelf_gate_every: int = 4  # 书架说"没更新"的号每 N 轮仍强制问一次 cover(错判盲区上界=N 轮;4 轮/天 → 每号每天至少真问一次)
    deepseek_api_key: str = ""               # DeepSeek API key(LLM 叙事层,OpenAI 兼容)
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    # ---- AI 价值筛选(2026-10-29)见 app/services/ai_filter.py ----
    # 用户口径:「群信息有点杂乱…让 AI 筛选出有价值的热点出来,**每个板块都加上 AI 筛选**」。
    # 推送前给每条内容打 0~10 分(能不能变成值得转存的网盘资源),低于分数线的不推。
    # ⚠️ **模型失败/没配 key ⇒ 原样全推**(绝不静默丢),卡片上也不写 `AI筛x/y`。
    ai_filter_enabled: bool = True
    #: 只对这些板块生效(用推送侧的 section 名,如 `douyin_peer,weibo,zhihu`);
    #: **留空 = 所有已接入的板块**。
    ai_filter_sections: str = ""
    #: 分数线(0~10)。6 = 默认:纯广告/无具体资源/过时帖会被挡掉,资料/资源帖能过。
    ai_filter_min_score: int = 6
    #: ★★ **大瓜线的分数线**(2026-12-01,用户口径「大瓜线索可以放宽」)。
    #: 大瓜**没法预先喂词**(靠热榜/微博百度/被求名自主发现)⇒ 放宽只能落在判据层:
    #: ① `llm_client.DAGUA_VALUE_SYSTEM` 换尺子(判「是不是瓜」,不拿「无文件/单号发」否定);
    #: ② 这里给它一条**自己的低线**,不让资源线 6 分顺带卡它。
    #: 实测依据:12-01 大瓜专轮 7 条判定里,3 条**带口令链**的刚子/豆包双子星瓜
    #: 全被判「无具体资源/仅1号发」3~4 分挡掉 ⇒ 零推送;这条线只值 4 分起步。
    #: ⚠️ 校准作业**不碰** `douyin_dagua`(样本是资源线形状,调它等于拿错尺子回填)。
    ai_filter_dagua_min_score: int = 4
    #: 至少留几条(全被挡光时按分数补)—— 不让客户收到空卡。
    ai_filter_min_keep: int = 1
    #: 一次最多判多少条(超出的**原样放行**)—— 控制单次 token 成本。
    ai_filter_max_items: int = 40
    ai_filter_timeout: int = 45
    # ---- AI 分数线**自动校准**(2026-10-29)见 app/services/ai_calibration.py ----
    # 用「AI 分数 ↔ 真实搬成」的配对挑选阈值,平滑写入 `system_config: ai_min_score:<板块>`。
    # ⚠️ 样本 < `ai_calibration_min_samples` 不调;一次最多动 1 分。
    ai_calibration_enabled: bool = True
    ai_calibration_cron: str = "11 10 * * 1"     # 每周一 10:11(避开 :05 member/:07 xunlei_group/:09 remote_sync)
    ai_calibration_days: int = 21
    ai_calibration_min_samples: int = 40
    #: 「高热」门槛(转发数 ≥ N 算一条好资源)—— 校准的**标签**。
    #: ⚠️ **别用"搬成"当标签**:实测 975 条里各分数档搬成率都是 64~65%(取决于口令机制,
    #: 与内容价值无关);而 AI 分数与转发数强相关(0 → 均分 2.5,1000+ → 7.3)。
    ai_calibration_hot_share: int = 100
    # ---- 推送去重窗口(2026-10-29)见 `push_ledger.drop_recent` ----
    # 同一板块内,同一 item 在 N 小时内**不再重复推**。0 = 关。
    # ⚠️ 数据:12 天台账里 24h 内重推比例 —— B站 53%、抖音 62%、微博 43%、
    #    小红书/快手 38%、贴吧 33%。这是"群信息杂乱"的主因,也在白烧 AI 筛选的钱。
    # ⚠️ **只在同一板块内去重**:不同板块的群不是一批人,跨板块去重会把别的群饿死。
    push_dedupe_hours: int = 24
    #: ★★ **重复但流量好的仍要推**(2026-11-05 用户:「如果是重复的资源但是流量好也需要推出来」)。
    #: 去重只看时间窗会误杀"同一资源突然爆了"—— 那恰恰是客户最想知道的。
    #: 三个板块各用自己的热度口径,达到门槛就**放行**(卡片上带 🔥 标记):
    #: 抖音对标号按点赞、抖音线索按转发量、跨平台热度按"同资源内容数"。
    push_hot_bypass_likes: int = 1000      # 对标号作品点赞 ≥ 该值 ⇒ 重复也推
    push_hot_bypass_share: int = 500       # 抖音线索转发量 ≥ 该值 ⇒ 重复也推
    push_hot_bypass_count: int = 3         # 同资源内容数 ≥ 该值 ⇒ 重复也推
    #: ★★ **涨幅下限**(2026-11-19):`hot_rise_only` 只要求"比上次高"时,平台的自然
    #: 波动就会被当成"又火了" —— 实测(7 天台账重放)bilibili **99 次**"涨了"的重复推送
    #: 涨幅全在 10% 以内(播放 99893→100194),贴吧 32 次一次也没超过 50%。
    #: ⇒ 涨幅要同时越过**本比例**(默认 30%)才放行。0 = 退回只看"有没有涨"。
    #: 真爆的量级差很远:同窗口有 17160 → 226451 → 1001939(涨 13 倍)。
    push_hot_rise_pct: float = 0.30
    #: ★★ **绝对增量下限**(2026-11-25):比例尺在**小量级板块**上是错的 ——
    #: `tieba` 回复数中位 **2**、`zhihu` 评论中位 **2**,涨 30% = 多一个回复;
    #: 30 天台账实测「过 30%」的那批里 `tieba` **34/38 条增量 <20**、`wechat`
    #: **35.6% 增量 ≤5**(典型 `2→3`)。而同一窗口里真爆的是
    #: `bilibili 218676 → 2947509`、`xiaohongshu 106 → 17000`。
    #: ⚠️ **只抬比例会连真爆一起挡掉**(`277239→497704` 只涨 80% 但增量 22 万)。
    #: 默认表在 `push_ledger.HOT_RISE_MIN_ABS`(**代码推得出来,不在这里重复**);
    #: 这里只作**覆盖**入口,格式 `板块:数值,板块:数值`,如 `xiaohongshu:800,wechat:100`。
    #: 留空 = 用代码标定值(30 天回放多挡 6.7%,见 `scripts/backtest_hot_rise.py`)。
    push_hot_rise_min_abs: str = ""
    #: ★★ **盘链级去重窗口**(2026-11-17)。`push_dedupe_hours` 去的是"同一条内容",
    #: 但客户拿到手的是"那份资源" —— 同一份资源被不同号、不同文章各推一遍,
    #: 旧闸门全放过。近 7 天实测:带盘推送 1979 行只涉及 **378 个不同盘链**(81% 重复),
    #: 最极端的 5 个盘链被 **7 个板块各推一遍**。
    #: 单独设一个**更长**的窗口(默认 72h = 3 天):同一份资源隔一天再推,对客户仍是同一条。
    #: 0 = 关掉这道闸(只保留内容去重)。
    push_pan_dedupe_hours: int = 72
    # ---- 推送新鲜度闸门(2026-10-29)见 app/services/freshness_gate.py ----
    # 用户口径:「**全部都需要新鲜度检查,所有板块不要都跟知乎一样占比这么少**」。
    # 推送前按**发布时间**裁:`PUSH_FRESH_DAYS` 天以外的不给客户看(0=关)。
    # ⚠️ 只影响"推什么",**不动采集/转存的存量**(`pan_discovery_max_age_days` 是另一道闸)。
    push_fresh_days: int = 7
    #: 判不了时间的条目是否放行(默认放行):不少源就是不给时间,
    #: 拿"不知道"当"老"会把整条板堵死;卡片上会单列「无时间 N」。
    push_fresh_allow_unknown: bool = True
    llm_narrate_limit: int = 3               # 每轮推送最多交给 LLM 解读的文章数
    focus_alert_enabled: bool = True   # 重点关键词告警(跨板块共振/板块内反复)开关
    focus_repeat_rounds: int = 3       # 板块内"反复出现"的轮数阈值(近24h同关键词出现≥N轮)
    focus_min_len: int = 4             # 跨板块匹配的最短归一化关键词长度(防误配)
    focus_cooldown_hours: int = 24     # 同一关键词的告警冷却(小时)
    focus_max_items: int = 10          # 每次推送的重点关键词上限
    quiet_hours_start: int = 23           # 免打扰开始(小时,23=晚11点);非紧急推送延到免打扰结束
    quiet_hours_end: int = 8              # 免打扰结束(小时,8=早8点);实时热点等紧急推送不受限
    agent_enabled: bool = True             # 早期苗头 Agent(全板块自主预测)开关
    agent_score_threshold: int = 55        # 苗头判定分数线(≥70 上升,≥85 爆发)
    # ⚠️ 此处原有 `agent_cooldown_hours` 与 `hotspot_agent_cron`,**生产代码零引用**(死配置):
    # 前者被 `AgentStage` 状态机取代,后者的时段早已迁到 `push_timeline.PUSH_KINDS`
    # (`hotspot_agent._tick` 根本没有独立 cron)。2026-10-03 审计删除 —— 留着只会让
    # 下一个人照它去改调度、改了却不生效。
    hotspot_agent_enabled: bool = True   # 热点→网盘选题 Agent(监控词热度 × 供应商新资源 → 发货建议,站内推送)
    hotspot_min_growth: float = 50.0     # 热点词 24h 涨幅达标线(低于此值不生成建议)
    #: **保底决策**(2026-10-17 用户口径「**是否有加上保底了决策**」):LLM 是**主决策**,
    #: 但**整轮一条选题都没有**不可接受(客户/运营看到的就是「选题 0」)⇒
    #: **只有 LLM 没给计划时**,才从现有证据里挑最多 `hotspot_agent_fallback_max` 条给出
    #: 具体动作,并在文案里**明确标注「保底判断」**(`kind=fallback`)—— 不冒充 LLM 的判断。
    #: ⚠️ 与「LLM 优先」不矛盾:LLM 给了就一条都不用;关掉它就是「宁可空手」。
    hotspot_agent_fallback_plans: bool = True
    hotspot_agent_fallback_max: int = 2      # 保底最多几条(别让它变成模板刷屏)
    #: **资源侧候选**(2026-10-17,用户口径「agent需要分析的在具体点,现在已经有足够的数据支持了」):
    #: 只喂热榜词时 LLM 拿到的素材**全是热度**;那批热词一旦是垃圾(实测远程 20:40 那轮:
    #: 「好好看的吖」「一天一个宝藏网站/~33723bUPNs」),它只能判「不值得做」⇒ 选题 0。
    #: ⇒ 把**我们库里已有我方链的资源**也作为候选喂进去,让 LLM 决定「怎么包装/发哪/何时」。
    hotspot_agent_library_enabled: bool = True
    hotspot_agent_library_top: int = 4       # 每轮最多几条资源侧候选(它们**优先占 top_n 的名额**)
    hotspot_agent_library_days: int = 3      # 只取近 N 天搬成的(老的已经错过窗口)
    hotspot_agent_top_n: int = 15        # 单轮最多产出几条选题建议(2026-10-01 由 8 上调)
    hotspot_agent_llm_top: int = 10      # 没现成资源的热点里,最多几个交给 LLM 生成选题
                                         # (2026-10-01 由 3 上调:实测 430 条候选里只有 3 条能进
                                         #  LLM,热点利用率不足 4%;DeepSeek 单价低,提到 10)
    # **单平台候选的保底名额**(2026-10-05 实测出来的):候选排序把"跨平台同现"放最前,
    # 于是当**跨平台条数 ≥ cap(60)** 时,`out[:cap]` **全是跨平台条目** ——
    # 平台权重(`SOURCE_FIT`)那段排序等于白做,**所有单平台源一条都进不了 LLM**。
    # 远程实测 24h:去重 **2027** 条候选里**跨平台只有 81 条** ⇒ 81 > 60,1946 条单平台全被埋
    # (B站对标号 `source="bili-pan"` 那条链正是这样一条都进不去,权重 0.60 全场最高也白搭)。
    hotspot_single_platform_slots: int = 20
    #: **内容年龄闸门**(2026-10-10):热榜候选进池前,内容自身的发布时刻比它更早的**剔掉**。
    #: 治的是什么:候选池按 `captured_at`(**我们抓到的时刻**)取 24h 窗口 ——
    #: **一周前的旧帖只要还被我们每小时扫到,就永远"年轻"**。实测(填上 published_at 后)
    #: 池里 **26% 的内容超过 3 天**,最老一条是知乎半年前的提问,少数派中位年龄 10 天。
    #: 默认 **72**(3 天):先只剔"明显不是热点"的那一档,不碰 1~3 天仍在发酵的。
    #: ⚠️ `0` = 关闭闸门。资源型源(`bili-pan`)天然豁免,见 `niche_fit.RESOURCE_SIGNAL_SOURCES`。
    #: 剔除数 / 未知数会进 `runs.detail` 的 `pool_age`,便于回看闸门是否真在生效。
    hotspot_max_content_age_hours: int = 72
    #: **抖音推广线索进选题池**(2026-10-10)。线索 = 标题里带《口令》的同行视频,
    #: 是「**同行正在推这个资源**」的证据(与 `bili-pan` 同档,权重 0.60)。
    #: ⚠️ 热度口径是**转发率**(转发/h)不是原始转发量 —— `share_count` 是抓取那一刻的
    #: **一次性快照、累计量**,按原始量排 = 系统性偏向老线索(详见 `_lead_candidates`)。
    hotspot_lead_enabled: bool = True
    hotspot_lead_max_age_hours: int = 72   # 只取**发布**在近 72h 内的线索(抢时效)
    hotspot_lead_cap: int = 5              # 按转发率排序取前几条(选择由名额做,不由阈值做:
                                           # 阈值会让安静的某天整池归零,而"空"看着像"没接上")
    weread_fullsync_on_renewal: bool = False  # renewal 后的全量补采开关(默认关!)
                                     # 2026-09-28 实测:81 号×cover+列表 ≈162 次的补采炸弹会在
                                     # renewal 后的新会话上一次性打穿全部额度,会话数小时内即死,
                                     # 与书架门轻量监听抢同一份额度;需要补采历史时手动开+手动设
                                     # weread_fullsync_pending_<uid> 标记
    # ⚠️ 监听 2026-10-07 挪到**整点后 2 分钟**(避开整点并发,见 scheduler 里的说明),
    # 所以续期也跟着挪到 :52 —— 保持"**监听前 10 分钟**换好新 skey"这个对齐关系。
    # (原来监听在整点,续期是 :50;现在 04:02 监听 ⇒ 03:52 续期。)
    # ★ 2026-11-17 监听加了 **10 点**那一轮 ⇒ 这里同步加 `9`(09:52 续期),
    #   否则 10:02 那轮会拿着 07:52 换的 skey 跑。⚠️ **两处必须一起改**:
    #   `schedule_service.WECHAT_LISTEN_HOURS`(监听定点)与本项(续期定点,= 定点前 10 分钟)。
    weread_refresh_cron: str = "52 3,7,9,13,19 * * *"
                                     # ——① skey 恒新,轮内 auth 兜底几乎不用出手;② renewal=换新会话,
                                     # mp/articles 列表只在会话初期可用,每轮都跑在窗口 freshly 重开的会话上,
                                     # 同日多篇枚举机会最大化(2026-09-28 定稿)
    # ---- 微信读书模拟器**只做回落**(2026-10-22)----
    #: 续期默认纯 HTTP 现铸;只有 HTTP 失败(refreshToken 被吊销)且模拟器不在 ⇒
    #: 用 `ldconsole launch --index N` **自动拉起来**(默认关)。
    #: 背景:HTTP token 新鲜时可用(实测 15 篇),寿命约 4~5h;续期在监听前 10 分钟
    #: ⇒ 正常情况下模拟器**一次都不用开**。
    weread_emulator_autostart: bool = False
    #: 是我们自己拉起来的实例 ⇒ 取到 token 后**自动关掉**(别人本来就开着的不要动)。
    weread_emulator_quit_after: bool = True
    weread_ldconsole_path: str = r"D:\leidian\LDPlayer14\ldconsole.exe"
    candidate_search_terms: str = ""   # 候选发现搜索词(逗号分隔;空=仅用对标号标题画像词)
    keyword_search_terms: str = "夸克网盘资源,百度网盘资源,Switch模拟器,PS5游戏资源,剪映模板"  # 关键词文章监控搜索词(逗号分隔,每4h一轮)
    candidate_mine_terms: int = 6      # 标题画像词上限(从已入库标题挖高频内容词)
    candidate_max_terms: int = 8       # 单轮候选发现的搜索词总数上限(搜狗限频,宁少勿封)
    candidate_discover_cron: str = "20 8 * * *"  # 每日候选对标号发现时间(默认 08:20)
    # ---- 候选自动收录(2026-10-01):发现→筛选→补进 WeRSS 订阅池→监听自动接上 ----
    candidate_auto_import: bool = True     # 关掉则只在候选页手工点收录
    candidate_auto_import_max: int = 8     # 单轮最多收录几个号(上游加订阅会排一次历史抓取,
                                           # 是重操作;8/天≈11 天消化掉积压的 89 个候选)
    candidate_auto_import_min_accounts: int = 2  # 资源库验证阈值:该来源词对应的资源被 ≥N 个
                                                 # 对标号发过才算"需求已验证",随 LLM 资源号一并收录
    # ---- 本机 → 远程 单向同步(2026-10-04)----
    # **为什么需要**:公众号监听必须在本机(微信读书 Cookie 绑家宽出口 IP),而**选题 Agent 在远程**
    # —— 两边库独立 ⇒ 远程 Agent 的"竞品供给"一直吃的是旧快照(实测远程 wechat_articles 停在 09-28)。
    # 这里把本机的公众号数据**单向推过去**(只写远程,不回读)。
    # ⚠️ **凭据只放 `.env`,不写进代码/文档/提交**。留空 = 关(不同步)。
    remote_db_url: str = ""            # 直连用(留空 + 下面配 SSH = 走隧道);两种都留空 = 关
    # ⚠️ **实测结论:直连走不通,要走 SSH 隧道**(2026-10-04):
    #   `redu-mysql` 容器**没把 3306 映射到宿主机**,公网上那个 3306 是**宝塔自己装的另一个 MySQL**。
    #   业务库在 docker 网络里是 `172.22.0.2:3306` ⇒ 本机只能经 SSH 隧道打进去。
    # ⚠️ 以下凭据**只放 `.env`**,不写进代码/文档/提交。
    remote_ssh_host: str = ""          # 例:103.117.136.167(填了它才走隧道)
    remote_ssh_port: int = 22
    remote_ssh_user: str = "root"
    remote_ssh_password: str = ""     # 兜底(有 key 时不用它)
    remote_ssh_key: str = ""          # 专用私钥路径(优先于密码;可随时吊销)
    remote_db_host: str = "172.22.0.2"  # 隧道对端(容器 IP);
    remote_db_port: int = 3306
    remote_db_user: str = "redu"
    remote_db_password: str = ""
    remote_db_name: str = "redu"
    remote_sync_cron: str = "9,39 * * * *"
    # **远程 → 本机 拉取**(2026-11-18,档4):把热榜与事件层归并结果镜像回本机。
    # ⚠️ 方向与 `remote_sync` **相反**,所以是独立模块(`remote_pull`)而不是给它加个参数 ——
    #    `remote_sync` 的"只写远程、不读不改本机业务数据"是它的安全边界;
    #    契约一旦有反向例外,后面每人都得先读一遍才知道边界在哪(同 `quark_link_pull` 的理由)。
    # ⚠️ 排期 **:26** —— 与 `remote_sync`(:09/:39)错开,不同一分钟抢同一条 SSH 隧道;
    #    也避开已有作业(`test_job_stagger` 会拦 `:00/:30` 网格)。
    remote_pull_cron: str = "26 * * * *"
    #: 事件层回看窗口(天)。与 `board_digest` 的周结同口径;事件 `maintenance` 默认留
    #: `data_retention_days`(30)⇒ 7 天窗口拉过来的行不会被清理作业立刻删掉。
    remote_pull_event_days: int = 7
    # 链路体检推送(2026-10-05 用户口径:「没有推送小红书、B站、知乎、贴吧多平台的运行情况啊」):
    # 每天把**全部链路**的运行情况推**管理群**。⚠️ 全绿也推 —— "今天全绿"本身是运维要知道的信息,
    # 而且只有每天都来,人才会注意到"今天没来"(与 health_push 同一条)。
    chain_report_cron: str = "34 9 * * *"   # 每天 09:34，在公众号总结之前
    #: ★★ **跨板块重复**内部通报(2026-11-18,档2):「同一份盘链被几个板块各推了几次」
    #: → **管理群**(客户群照常各推各的,**不合并** —— 不同板块的群不是一批人)。
    #: 窗口固定 7 天:跨板块重复是**沉淀现象**(一个平台先火、其他跟进),1 天只抓到零星一两个。
    #: 时刻 **09:48**:排在 09:34(链路体检)之后、09:50(公众号总结)之前,都在早上开工前;
    #: ⚠️ 不落 `:00/:30` 网格(`test_job_stagger` 是硬守卫)。
    cross_section_report_cron: str = "48 9 * * *"
    cross_section_report_days: int = 7
    # ---- 同资源「推手数突增」提醒(2026-11-20)----
    # 用户问「如果哪个资源突然推的人变多是否会有提醒」—— 当时答案是"基本没有"
    # (`push_hot_rise_pct` 只管要不要重复推、`focus_res` 只覆盖公众号、
    #  `push_viral_alerts` 只读公众号且近 7 天同链最多 2 个号 ⇒ 0 行)。
    # 数据源是**全板块**的推送台账 ⇒ 一个作业覆盖所有板块,卡片里再拆板块分布。
    #: 判据三条**同时**成立才算突增(见 `push_surge` 头注:单看任一条都会变成噪音)。
    #: ⚠️ 身份是**两层**(2026-11-20 审计):`pan_url` 会被反复复用挂不同作品
    #: (实测一条链 7 天 129 行 / **31 个作品**),只按盘链聚人会把别人的推手安到当前标题上
    #: ⇒ 链内还要按 `《…》` 作品名分桶(见 `push_surge._work_key`)。
    #:
    #: ★★ **窗口 3h → 24h(2026-11-23)**。原默认 3h 上线后 **76 轮全部 `候选0 发出0`**
    #: (`runs` 实测 76/76),等于装了没接线。用真实台账逐小时回放标定(`detect_surges`
    #: 原样跑,只改参数),两种量级都测了:
    #:   · 11-21~11-23 低量期(日均 122~183 行):3h `hands≥6,gain≥4` = **0 条**;
    #:     24h 同阈值 = 4 条(≈1.5/天);
    #:   · 11-20~11-23 作业上线以来:24h 同阈值 = 4 条(≈1.3/天)。
    #: ⇒ **只改窗口,三条阈值一个不动**。降阈值(`hands≥4,gain≥3`)在低量期会到
    #:   ≈2.7/天、且 3h 口径就放出 7 条,把"长期火"也报进来 —— 正是三条判据要防的噪音。
    #: ⚠️ 上一窗口 = 紧邻的等长 24h,所以增量含义是「**今天比昨天**多出几个人」。
    push_surge_window_hours: int = 24      # 当前窗口;上一窗口取等长紧邻的那段
    push_surge_min_hands: int = 6          # 当前窗口不同作者数下限
    push_surge_min_gain: int = 4           # 比上一窗口至少多几个人
    push_surge_min_ratio: float = 1.8      # 至少几倍(上一窗口为 0 时不适用)
    push_surge_top: int = 5                # 每轮最多发几条
    push_surge_cooldown_hours: int = 24    # 同一盘链的冷却
    #: ⚠️ 时刻 **:33** —— 不与任何定点作业同分钟,也不落 `:00/:30` 网格
    #: (`test_job_stagger` 是硬守卫;`:33` 已用真实触发器枚举确认空闲)。
    push_surge_cron: str = "33 * * * *"
    # ---- **爆款预警**(2026-11-20 第二段)----
    # 用户口径:「能否总结规律**自己主动发现爆款**然后改写成自建链」。
    # 与 `push_surge` 的区别:`push_surge` 看「**有没有更多人加入**」(24h 窗口比增量);
    # 这一条看「这个**新出现**的资源,头 24h 攒了多少人」—— 绝对人数,不跟上一窗口比。
    #: 阈值来自 `scripts/backtest_promo_forecast.py` 的 30 天回放
    #: (爆款=观察期内不同作者 ≥10 人,基线精确率 7.6%):
    #:   ≥4 人 → 41.4%(5.4x) · ≥6 人 → 65.4%(8.6x) · ≥8 人 → 82.6%(10.8x)。
    #: ⚠️ **改这个默认值必须重跑回测**,否则卡片上的判据就没有依据了。
    #: ⚠️ `early_hours` 必须是**完整走完**的窗口(作业只在 `first + early <= now` 时才判),
    #: 所以卡片到达时资源已经起量一天 —— 这是故意的:窗口没走完就下结论等于把"还没到"
    #: 当成"不会到"(回测里 >40% 的桶 7 天后仍在长,晚一天不影响要不要搬)。
    promo_forecast_early_hours: int = 24
    promo_forecast_min_hands: int = 4
    #: 只看**最近这么久内**首次出现的桶:更老的是前几批已经看过的,重复报没有信息量
    promo_forecast_max_age_hours: int = 72
    promo_forecast_top: int = 5
    #: 冷却 **168h**:一个桶的「头 24h」只有一个,重复报同一件事只是噪音
    promo_forecast_cooldown_hours: int = 168
    #: ⚠️ 时刻 **:54** —— 不与 push_surge(:33) 同分钟(两者都会往 FeishuAlert 写),
    #: 也不撞 `quark_link_pull`(`41 */2`,它持有夸克凭据、是重活,别跟它抢),
    #: 更不落 `:00/:30` 网格(`test_job_stagger` 是硬守卫)。
    promo_forecast_cron: str = "54 * * * *"
    # ---- **破圈前预警**(2026-11-24)----
    # 用户口径:「热点**刚破圈 / 马上就要破圈的前夕 / 还没有同行入局**的时候能抓吗 ——
    # 就像《斗破苍穹》几个小时到顶;等同行都一起发的时候再跟风往往就晚了」。
    # 与 `promo_forecast` 的区别(别合成一条):
    #   promo_forecast 问「已经很多人在推的东西值不值得搬」(24h 攒 4 人 = 跟风最优解);
    #   本条问「**还没人推**的东西是不是马上要炸」(先手)。判据出处见
    #   `app/services/hot_breakout.py` 头注(15 天真实库回放:A 档 2.1 条/天全真作品、
    #   B 档 6.6 条/天;斗破 11-22 11:05 那条精确命中,当时库内同行 0 人)。
    hot_breakout_enabled: bool = True
    #: ⚠️ 时刻 **:42** —— 必须在 `remote_pull`(`:26`,数据从远程拉回来)**之后**,
    #: 否则读的是上一小时的快照;且不落 `:00/:30` 网格、不与任何定点作业同分钟
    #: (`test_job_stagger` 是硬守卫,已用真实触发器枚举确认)。
    hot_breakout_cron: str = "42 * * * *"
    #: 逗号分隔;空 = 用 `hot_breakout.CONTENT_SOURCES` 那份常量(排除财经/时政线)
    hot_breakout_content_sources: str = ""
    hot_breakout_rank_top: int = 15          # 只对**起势档**生效(预告稿常常不在榜首)
    hot_breakout_first_hours: float = 6      # 「新」的判据:首见距今多久以内
    hot_breakout_lookback_hours: float = 12  # 看多远的快照来取"当前名次"
    #: 「首见」的观察窗口,必须**远长于** `first_hours`。**7 天不是随手写的**:
    #: 资源会反复进出榜(`影之刃零` 11-18 进 → 掉出 → 11-20 又进);用 12h 窗口算首见,
    #: 第二次就成"全新的" ⇒ 两天为同一个资源发两张「刚起势」卡(回放实测过)。
    #: 与 `promo_forecast` 的 `history_days` 是同一条纪律。
    hot_breakout_history_hours: float = 168
    #: 「同行入局」的观察窗口。**24h 不是 7 天**:斗破 @11-22 11:05 用 7 天窗口是 4 人
    #: (含 11-18 的完结感慨),24h 窗口是 0 人 —— 后者才是「此刻还有人在推」。
    hot_breakout_peer_hours: float = 24
    hot_breakout_max_peer_authors: int = 1
    hot_breakout_top: int = 5
    #: 48h:一个作品从预告到起势通常一两天内走完,过了就没先手价值
    hot_breakout_cooldown_hours: int = 48
    # ---- **爆款预判**(2026-11-24)----
    # 用户口径:「麦穗和羊我们**最早 15 号就看到了**,但 **17 号才开始发网盘** ——
    # 能否**自己提前预判适合做网盘的热点**、自己写?**16 号发就会占很大先机**」。
    # 与 `hot_breakout` 的分工(**别合并**):那条只读本机 `hot_source_items` 的**最新一轮**
    # 快照(11-15 那批历史根本不在本机),且只认 `《作品名》`(麦穗那条没有书名号);
    # 本条**直连远程**三源 + **抖音热点宝趋势确认**,并**提前把物料备好**。
    # 判据与回放出处见 `app/services/hot_forecast.py` 头注。
    hot_forecast_enabled: bool = True
    #: ⚠️ 两次:**08:49** 覆盖「昨天白天 → 今早」(**麦穗 11-15 下午三源齐报 ⇒ 11-16 早上就该报**);
    #: **20:49** 覆盖当天白天起来的,不必等到第二天。不落 `:00/:30` 网格、
    #: 不与任何定点作业同分钟(`test_job_stagger` 是硬守卫)。
    hot_forecast_cron: str = "49 8,20 * * *"
    hot_forecast_lookback_hours: float = 24   # 三源回看多久
    #: 抖音趋势三条件(回放标定:11-16 当天**只命中麦穗**;
    #: 「谷雨」2828 万却只有 1 倍自身基线 ⇒ 常驻短剧,正确挡掉)
    hot_forecast_min_last: int = 5_000_000    # 昨天单日搜索量
    #: ⚠️ 2026-11-25 由 30.0 放宽到 10.0,依据 `scripts/backtest_hot_forecast.py`
    #: 的 10 天重放(44 个形态作品名逐个查热点宝,**按决策当时可见的数据**判):
    #: 30x 命中 7/10 天,10x 命中 8/10 天 —— 多出来的正是**麦穗 11-16**
    #: (3093 万 / **30.0x**,恰好贴边被挡),另一条是 11-17 亚马尔澄清函(2932 万/24x)。
    #: 5x 与 10x **结果逐字相同**(没有新增噪音)⇒ 10x 有安全边际,取更保守的。
    #: **真正的护栏是 `min_last` 不是倍数**:噪音候选(`丑狐` 1.3x、
    #: `我的有罪之人` 1.7x、`谷雨` 1.0x、`吧友锐评GTA6` 1.1x)离 10x 极远;
    #: 「纸质」850x 但有量天 0、「第二十八年春」12.9x 但末值仅 160 万 ⇒ 均由别的条件挡下。
    hot_forecast_min_ratio: float = 10.0      # 相对自身历史最低的倍数
    hot_forecast_min_points: int = 2          # ≥100 万的天数(排除"一天蹿起来就没了")
    hot_forecast_min_score: int = 6           # AI 价值分门槛(实测 8 条判对 6 条)
    #: 热点宝不可达时的降级名次闸:只收已经很靠前的,并在卡上写明「趋势未确认」
    hot_forecast_degraded_rank_top: int = 10
    #: 「还没同行入局」的闸门。**默认 0**(一个同行都不能有):
    #: 这条判的是**明天的爆款**,同行今天已经在推 ⇒ `hot_breakout`/`promo_forecast`
    #: 才是它的去处,这张卡再说一遍只是噪音。用户原话是「还没有同行入局的时候」。
    hot_forecast_max_peer_authors: int = 0
    hot_forecast_top: int = 3
    #: 20h:两个整点轮之间不重复报 ⇒ 08:49 报过的 20:49 不再报
    hot_forecast_cooldown_hours: int = 20
    #: 备料(用户 2026-11-24 拍板「预警 + 备好物料」;⚠️ **不碰上传** —— 盘满)
    hot_forecast_materials: bool = True
    hot_forecast_materials_top: int = 2       # 每轮最多备几份(LLM + 采素材是慢活)
    hot_forecast_material_dir: str = "data/hot_forecast"   # gitignored
    #: 采素材时是否用抖音 CDP(时好时坏);默认关,百度资讯 + 微博已够
    hot_forecast_use_douyin: bool = False
    # ---- **预判命中回验**(2026-11-25)----
    # 用户问「大瓜和预测什么时候能投客户群」—— 而在此之前三条预判链**没有任何一处
    # 算过自己准不准**(`ai_filter_decisions.outcome` 两列建了 40 天、0 行写入)。
    # 这个作业回查:预警发出后,库内**后来**有没有人真的带盘推同一份资源。
    # 判据与三档证据的定义见 `app/services/forecast_review.py` 头注。
    forecast_review_enabled: bool = True
    #: 回验点 = 预警 + 72h。三条链里提前量最长的是 `hot_forecast`(~40h),
    #: 72h 后该发生的都发生了;再晚就分不清「预判准」与「之后自然变热」。
    forecast_review_after_hours: int = 72
    #: 回看多少天内的预警(与报表窗口同一个值)。14 天 ≈ 三条链各 300+ 条样本
    forecast_review_days: int = 14
    #: 每批 commit 的条数。回验一条要扫四张表,**别一次抱锁几百条**
    #: (本仓在 `resource_presence` 上抱写锁 181 秒打挂过别人的作业)。
    forecast_review_batch: int = 50
    #: 热榜提及档的**反续榜**门槛(2026-11-30)。`hot_breakout` 的预警本身
    #: 就是「某源榜上第 N 名」,同源下一轮快照还挂着同一条 ≠ 有新消息;
    #: 要「异源出现」或「同源仍在榜满这么久」才算真提及(详见
    #: `forecast_review._scan_mention` 头注)。设 0 = 只认异源。
    forecast_review_hot_lag_hours: int = 24
    #: ⚠️ **09:15** —— 在 `board_digest`(09:03 周结)/`remote_sync`(09:09)之后、
    #: `douyin_peer`(09:20)之前;不落 `:00/:30` 网格(`test_job_stagger` 是硬守卫)。
    forecast_review_cron: str = "15 9 * * *"
    remote_sync_days: int = 14         # 每次回看多少天(靠天然键去重,天然幂等)

    candidate_auto_import_cron: str = "35 8 * * *"  # 每日自动收录时间(默认 08:35,紧随候选发现之后)
    # 公众号板块总结(2026-10-04):按**阅读数**总结 + **闭环体检**(发现/收录/监控三段各自
    # 最近产出),推**管理群**(具体数字只进管理群,客户群只看火爆程度)。
    # **每周一轮**:阅读数受列表额度限制(~2 天轮一圈),日推会重复同样的数。
    # 放**周一 09:50** —— 在拉新周录提醒(09:40)与复盘周报(16:30)之间,先让数字落地。
    wechat_digest_cron: str = "50 9 * * 1"
    # ---- 板块**日结 / 周结**(2026-10-16)----
    # 用户口径:「**有的客户反馈有点信息太多看不过来,能否加上每日总结昨天的信息然后定时发出,
    # 再加一个周结每星期定时发送,每个板块都配置上**」。四条口径当场定死(见 `board_digest` 头注):
    # ① 发**各板块自己的客户群**(未配专属群的板块**不发** —— 宁可没有,也不要发进主群让人看不懂上下文);
    # ② 日结 **每天 08:30** = **昨天**整天;周结 **周一 09:00** = **过去 7 天**;
    # ③ **只讲「有什么」**:不写失败率/覆盖率/采集状态(内部数字的去处是管理群,见 `wechat_digest`);
    # ④ 数据源是**推送台账**(`push_ledger`)——"客户昨天真的收到了什么",不是业务表。
    # 时间选 08:32 的理由:① 排在当天第一轮推送(09:10 小红书/快手/贴吧)**之前** ——
    # 客户早上先看到昨天的汇总,再看到今天的新内容(顺序反了就成"刷屏完再总结");
    # ② ⚠️ **比用户口述的 08:30 晚 2 分钟**:本仓有一条硬守卫(`test_job_stagger`)
    #    ——定点作业**一律不许落在 :00/:30 网格**上,那是 `auto_retry_failed_runs`
    #   与三条告警 tick 的地盘(实测 30 条 `database is locked` **全部**落在 :00/:01)。
    #   周结同理 09:00 → **09:03**(周一 09:1x 起还有 presence/bili/体检/收录一串)。
    board_digest_enabled: bool = True
    board_digest_daily_cron: str = "32 8 * * *"
    board_digest_weekly_cron: str = "3 9 * * 1"
    #: ★ 2026-10-25 用户口径改判:「**每日总结发完整的,不要再省略了**」。
    #: 原值 8 是照 2026-10-16「信息太多看不过来」定的 —— 现在反过来:**宁可长,不许缺**。
    #: `0` = **全部列出来**;非 0 仍按老行为截断并留一句「还有 N 个资源」。
    board_digest_top: int = 0
    #: 一张卡最多列几行(0 = 不限)。**不是为了省略**,是为了发得出去:
    #: 飞书交互卡片的体积上限是 **30 KB**,而实测(2026-10-25,昨天的台账)
    #: **50 行 ≈ 32.3 KB**、47 行 ≈ 29.8 KB ⇒ 50 已经越界。
    #: 取 **35**(实测 ≈ 23 KB,留足余量:标题长短不一)。
    #: 超了就**分成多张**(标题带「第 k/n 部分」)—— 条数变多,但内容一条不少。
    board_digest_max_rows_per_card: int = 35
    #: **周结日不发日结**(2026-10-16 用户口径「可以按照你的建议来进行」):周结的窗口
    #: (过去 7 天)已经包含昨天 ⇒ 那天两张卡是同一批资源说两遍,而客户抱怨的正是消息太多。
    #: ⚠️ "哪天是周结日"取自 `board_digest_weekly_cron`(不在这里再写一份「周一」);
    #: 想回到「每天都发日结」= 把它改 False 即可。
    board_digest_daily_skip_on_weekly: bool = True
    #: 板块白名单(逗号分隔,留空 = **自动**:台账里有多少个有群的板块就发多少个)
    board_digest_boards: str = ""
    # ---- Telegram 频道资源源(2026-10-01):公众号之外的第二路盘链 feed ----
    # ⚠️ 需能出网的环境(本机直连 t.me 超时且无本地代理端口)。解析逻辑已单测覆盖,
    # 启用条件只是网络——所以默认关,免得每轮刷失败日志。
    tg_enabled: bool = False        # 总开关
    tg_channels: str = ""           # 频道名(逗号分隔,不带 @),如 "channel_a,channel_b"
    tg_proxy: str = ""              # 出口代理(http://host:port);留空直连
    tg_limit: int = 30              # 单频道每轮取最近几条
    tg_cron: str = "14,44 * * * *"   # 采集频率(默认每 30 分钟;频道更新密度远低于热点榜)
    # ---- 跨平台同类资源号发现(2026-10-01):拿资源关键词去知乎/B站等平台搜同类号 ----
    # 只收录**内容里真含网盘链**的账号;各平台门槛见 app/services/cross_platform.py 头注
    cross_discover_enabled: bool = True
    cross_discover_keywords: int = 3        # 每轮取几个资源名当搜索词(**宁少勿多**:
                                            # 每个词都是一次平台请求,风控盯的就是"访问量")
    cross_discover_cron: str = "45 */6 * * *"  # **每 6 小时一轮**(2026-10-10 提速)——
                                              # 原为"每周两轮"(周一/周四 09:00),理由是
                                              # 用户要求"一次不要访问太多"。⚠️ 但实测的短板
                                              # **不在单次访问量,而在发现周期**:资源号一周
                                              # 才被扫一次 ⇒ 新号发现滞后一周。
                                              # 改为"**小步高频**":每轮词数不增(仍是 3),
                                              # 靠**缩短周期**提速 —— 单轮访问量与原来一样。
    # B站(账号**垂直**平台)的搜索词:**行业词,不是资源词**(2026-10-02 实测差异极大:
    # 拿资源词去 B站 搜用户返回 0 个;拿"网盘资源"搜返回 20 个号、20 个全是网盘号)。
    #
    # ⚠️ **2026-10-05:从 3 个扩成 9 个,并改成按窗口轮转**。原来三个词**每轮全用**,
    # 而词是固定的 ⇒ **每周跑两轮挖到的永远是同一批号**:实测三个词各挖满一页(20 个)后,
    # **59 个号全部停在 10-02**,此后三天 `新增0` —— **"每周两轮"的排期形同虚设**
    # (跑多少轮结果都一样)。这与抖音"热榜种子"是**同一类问题:词源不轮转 ⇒ 发现停摆**。
    #
    # 现在:池子 9 个、每轮取 3 个、按游标轮转 ⇒ **3 轮转一圈**(周一/周四 ⇒ 约 1.5 周全覆盖)。
    # **要加方向就往这里加词**(逗号分隔),窗口大小由 `cross_accounts._BILI_WINDOW` 定
    # —— 每轮取的词数**别调大**:每个词都是一次平台请求,风控盯的就是访问量。
    cross_bili_keywords: str = (
        "网盘资源,夸克网盘,百度网盘,"      # 已验证有效的基础词
        "迅雷网盘,UC网盘,"                  # 另两个盘的品牌词
        "影视网盘资源,漫剧资源,"            # 影视 / 漫剧方向
        "资料网盘,问卷资源"                 # 资料 / 问卷方向
    )
    # MediaCrawler 分支(**默认关**,2026-10-02 实测后降级):
    # 抖音实跑 143 条(13 内容 + 130 评论)的结论——① **账号拿不到**(该版本是作者的
    # "教学版",tools/user_hash.py 刻意把昵称脱敏成 `籽***）`、user id 换成 sha256 截断的
    # creator_hash、主页链接一律不采集 → 无法作为对标号入库);② **目标内容也没有**
    # (抖音盘链不放文案/评论里,盘链在视频内/主页/私信,搜索 API 层抓不到:13+130 条里
    # 真盘链 0 条);③ 其 LICENSE 为 NON-COMMERCIAL LEARNING LICENSE 1.1,明禁商业用途。
    # 保留代码与登录态备用,但**不再进定时轮**——开它只是每周多开一次浏览器白招风控。
    cross_mediacrawler_enabled: bool = False
    # 小红书 `web_session`(**MediaCrawler 的 cookie 登录**)——取值见 `tools/xhs_export_cookie.py`。
    # ⚠️ 代号点:MediaCrawler 的 `login_by_cookies` **只认 `web_session` 一个值**(见其实现),
    # 所以这里存的就是 `web_session=<值>` 这一行,不是整串 cookie。
    # ⚠️ **为什么放 .env 而不是库里的 cookie_store**:`mediacrawler_source` 是**无会话**的
    # 纯子进程封装(连 session 都拿不到),而 .env 里已经有 QUARK_COOKIE / BILI_COOKIE
    # 同一类东西 —— 保持同一套放法,别为它单开一条取凭据的路。
    # 配上就走 `--lt cookie`(**不再弹二维码等人扫**);留空则退回 qrcode。
    xhs_web_session: str = ""
    # **小红书浏览器档案目录**(2026-10-07)。里面有**已登录态**,换一条路走页面渲染时要用。
    # 空 = 用 MediaCrawler 那个(`tools/MediaCrawler/browser_data/cdp_xhs_user_data_dir`)——
    # 登录态就在里面,**别另开一个新的**(新档案等于没登录,又要过一次验证)。
    xhs_browser_profile: str = ""
    # **多账号:逗号分隔的浏览器档案目录**(2026-10-07,用户口径「我给你多个账号」)。
    # 每个账号一个**独立档案**(登录态在里面);**共用同一个档案 = 同一个账号**,白配。
    # 配了它就以它为准,`xhs_browser_profile` 只当"没配多个"时的单账号回落。
    # 轮换游标在 `system_config["xhs_account_cursor"]`:连续几轮落在不同号上,单号频率 = 1/N。
    # ⚠️ 被风控(安全验证)拦住时会**自动换下一个号**并标记它;标记过的下轮跳过。
    #    人过验证:`python tools/xhs_pass_verify.py <档案目录>`
    xhs_browser_profiles: str = ""
    #: ★★★ **小红书:页面渲染优先**(2026-10-13)——用真账号换来的结论,别再翻回去。
    #: 旧的 "纯协议优先,页面兜底" 会**每发一次请求就杀一次会话**(实测时间线):
    #:   14:26 重登成功 → 14:27:08 **零请求**读到的会话仍然健康 → 14:28 协议路发 **1 个**请求
    #:   ⇒ `HTTP 461 / code 300011 Account abnormal` → 14:29 `web_session` 从档案里消失。
    #: 用户独立观察一致:「多次协议请求后会出现一次[要重新登录]」。
    #: 机理:协议路没有 JS 环境 / Canvas / WebGL / 行为轨迹 ⇒ 与"登录它的那台真浏览器"
    #: 是**两套设备特征**(前人原话:"设备特征对不上,行为链路断了")。
    #: 页面路的签名、cookie、指纹、请求**全部由页面自己发出** ⇒ 与登录环境天然同源。
    #: 代价:页面路约 15 秒/词,协议路约 0.85 秒/词(**慢 ~18 倍**)——
    #: 但"能用"比"快"重要,而且慢正好合上"低频"那条纪律。
    #: ⚠️ 设 `False` 只为离线调试协议路,**别在生产开**。
    xhs_prefer_page: bool = True
    #: ---- ★★★ **小红书:CDP 路**(2026-10-15,比页面路"更像人"的那一层)----
    #: 页面路是 Playwright **自己 launch** 浏览器,实测 `navigator.webdriver === true`
    #: (无头时 UA 还写着 `HeadlessChrome/`)。而处罚通知写的正是「与真人操作习惯不一样」
    #: 「涉及使用第三方脚本或者 AI 工具进行浏览」—— 说的就是"这不是人在用浏览器"。
    #: CDP 路反过来:**浏览器由人自己开**(专用档案,手动登录一次),我们只**接管**它。
    #: 实测(2026-10-15,零小红书请求):
    #:   | 怎么进的浏览器 | `navigator.webdriver` |
    #:   |---|---|
    #:   | Playwright 自己 launch(页面路) | `True` |
    #:   | **CDP 接管(这条路)**            | **`False`** |
    #:
    #: 用法(三步,顺序不能反):
    #:   ① `python tools/xhs_cdp.py launch`  —— 开专用档案的 Edge(**人手动登录一次小红书**);
    #:   ② 那个窗口**留着别关**(它就是"你真人在用的浏览器");
    #:   ③ 之后取数走 `xhs_cdp_source.search([...])`。
    #: ⚠️ **Chrome/Edge ≥136 起禁止用默认 profile 开 `--remote-debugging-port`**
    #:   (防 cookie 被 CDP 偷)⇒ 必须用**专用档案目录**,并在里面人工登录。
    #: ⚠️ **我们绝不自己去 launch 那个浏览器** —— 一旦由 Playwright 启动,
    #:   `webdriver` 就变回 `True`,这条路等于白做(有源码级守卫)。
    #: ★ 2026-11-28 默认从 9222 改到 **9223**:9222 本机被 auto-js-reverse MCP
    #:   工具的浏览器占着 ⇒ 只问「端口通不通」会接管到别人的窗口(见
    #:   `xhs_cdp_source._cdp_owner`)。错开端口后默认就不撞。
    xhs_cdp_url: str = "http://127.0.0.1:9223"
    #: CDP 专用档案目录(相对仓库根;`data/` 已 gitignore ⇒ 登录态不进仓库)。
    xhs_cdp_user_data_dir: str = "data/xhs_cdp_profile"
    #: 词与词之间的**强制休眠**(毫秒)。⚠️ 有下限(见 `xhs_cdp_source._MIN_BETWEEN_MS`):
    #: 这条路的价值是"像人",连发就把唯一的优势丢掉了。
    xhs_cdp_between_kw_ms: int = 15000
    #: ---- 小红书**纯协议**的签名格式(2026-10-10 实测定的)----
    #: 实测矩阵(同一个词、同一份 cookie、一次一个变量):
    #:
    #:   | 格式 | x_rap | 结果 |
    #:   |---|---|---|
    #:   | `xys` | —     | **HTTP 461**,`code:0, data:{}`(**静默空** —— 最坑的一种) |
    #:   | `xyw` | 否    | HTTP 461,`code:300011 当前账号存在异常`(账号级,与签名无关) |
    #:   | **`xyw`** | **是** | **HTTP 200** —— 签名层过了,剩下 `code:-100 登录已过期`(凭据问题) |
    #:
    #: ⇒ **必须 `xyw` + `x_rap`**。原先代码没传这两个参数、用了库的默认 `xys`,
    #:   于是永远拿 461 且**看不出是哪一类**(静默空 = 会被读成"这个资源没人发")。
    #: ⚠️ 背景:小红书 2026-03 起对**数据接口**(含 search/notes)拒 `XYS_`(回 406/461),
    #:   新版浏览器改发 `XYW_`(AES-128-CBC + 静态 key/IV);社区实测见
    #:   `Cloxl/xhshow` 的 issue #104/#105 与 PR #105。库里 `sign_format` 早就有了,**是我们没传**。
    xhs_sign_format: str = "xyw"      # `xys`(旧) / `xyw`(现行)
    xhs_sign_x_rap: bool = True       # `x-rap-param`;实测**少了它仍是 461**
    #: 签名里的**模板版本号**覆盖(JSON,如 `{"x0":"4.4.3","x4":""}`);留空用内置默认。
    #: ⚠️ 内置默认随库走(`Cloxl/xhshow` 自带的是**过时的 `x0=4.3.5`, `x4=object`**,
    #:   实测那个旧模板会招来 `461 + code 300011 当前账号存在异常`)⇒ 我们在
    #:   `xhs_protocol_source.SIGN_TEMPLATE` 里钉成了 `4.4.3`/`x4=""`(issue #110)。
    #:   之所以做成可配:**小红书改版是"我们发版赶不上"的那种事**,而改一个版本号
    #:   不该要重新部署整个服务 —— 改 `.env` 重启即可。
    xhs_sign_template: str = ""
    #: 协议**扫码登录**时,是不是先开一次性无头页面把**站点自己造的**身份(`a1` 等)取回来。
    #: ⚠️ 实测(2026-10-11):自己"编"的 `a1` 在**扫码确认之后**会被网关挡住
    #:   (`status` 稳定回 `471 + {"code":0,"success":true,"data":{}}`),而四个**请求形状**的
    #:   对照全部一样 ⇒ 不是形状问题。所以默认**照参考实现的做法**取真实身份。
    #: 注意它**不是登录**:全新无档案上下文、不碰任何账号,拿完就关。取不到会自动回落合成身份。
    xhs_qr_login_browser: bool = True
    #: `XYW_` 签名里的**环境标志**(19 位,`|` 分隔)。留空 = 用内置的**实测真值**
    #: (`xhs_protocol_source.SIGN_ENV_FLAGS`)。⚠️ 库自带的默认值**有 3 位是错的** ——
    #: 就那 3 位之差,签名 416 个十六进制字符里有 239 个不一样(实测)。改这里可以不改代码修。
    xhs_sign_env_flags: str = ""
    #: ★ **签名 oracle**(2026-10-12):让**站点自己的 JS**(`window._webmsxyw`)算签名,
    #: 而不是在 Python 里复刻算法。
    #: 为什么要它:现状是"手工维护版本号"——`x0` 从 4.3.5 追到 4.4.3、环境标志 19 位要
    #: 解密真签名才拿得到。**追慢一次就被判成异常客户端**(461 / 300011),而那句提示
    #: (「当前账号存在异常」)会把人引向"换号/过验证",真因却在签名里。
    #: 交给页面算 ⇒ 上面这些常量**一个都不用再维护**,出来的必然是线上版本。
    #: 实测(2026-10-12):匿名页面签名 → **HTTP 200**(不是 461/406)。
    #: ⚠️ 开着它需要一个 headless chromium(容器内已装 playwright 即可);
    #:    起不来会自动回落 `xhshow`,整条链不会断。关掉则从不启用。
    xhs_sign_oracle: bool = True
    #: ★ **纯 Python 复刻签名**(2026-10-12,`app/services/xhs_sign_pure.py`)。
    #: 从站点 bundle 里读出真实算法后逐字实现的 **`XYW_`** 签名器,实测与站点
    #: **整枚逐字节相同**(`tools/xhs_sign_verify.py`,10/10 通过)。
    #: 为什么它排在最前:不开浏览器、不依赖 xhshow,而且 `x3` 用**我们自己的 a1** ——
    #: oracle 那条路页面签出来的 `x3` 是**页面自己的 a1**(注入会被页面覆盖,实测两次),
    #: 与真实凭据的 a1 不是同一枚 ⇒ 设备标识错配,很可能就是 `-100 登录已过期` 的成因。
    #: 关掉则回落到 oracle → xhshow。
    xhs_sign_pure: bool = True
    #: ★★ **TLS / HTTP2 指纹伪装**(2026-10-12,`app/services/xhs_fingerprint`)。
    #: 本项目第一次拿到真 `04` 登录凭据的实测(见 `.workbuddy/memory/2026-10-12.md`):
    #: 凭据**齐全**(cookie 15 项 + `webSsk`)、签名**两种都过**(带不带 `x6/x7` 都 HTTP 200),
    #: 但会话仍在 ~5 分钟内被判 `300011 当前账号存在异常` 并作废(`-100`)。
    #:
    #: **真缺陷(逐项排除后定位)**:
    #:   登录(浏览器) = **MS Edge 154** ⇒ UA `... Chrome/154.0.0.0 Safari/537.36 Edg/154.0.0.0`
    #:   采集(协议路) = 硬编码常量       ⇒ UA `... Chrome/138.0.0.0 Safari/537.36`(**无 `Edg/`**)
    #: 差 16 个大版本 + 换了浏览器品牌 ⇒ "登录设备 ≠ 调用设备"。
    #: ⇒ 修法**不是**把 138 改成 154(那样 Edge 升级又会漂),而是
    #:   **登录时把浏览器真实 UA 存进凭据存档,协议路从存档取**(见 `xhs_fingerprint.archive_ua`)。
    #:
    #: ⚠️ **已证伪的旧猜测**(留档,免得后人重走):曾判断"登录走代理、采集直连 ⇒ 出口不一致"。
    #: 实测:直连与走系统代理 `127.0.0.1:25703` **都是 112.247.45.87** —— 那是**不改出口**的
    #: 透明代理 ⇒ 出口一致,**不是**这次的成因。(`xhs_net.py` 的收口仍保留:以后真配代理时有用。)
    #:
    #: `curl_cffi` 的 `impersonate` 管的是 **JA3/JA4(TLS)+ HTTP/2 SETTINGS 顺序 + 头部顺序**
    #: —— `requests` 单靠改 Header **补不上**的那一层(服务端看握手,不看字符串)。
    #: 取值:``(空) = 关闭、退回 requests`` / **`auto`(默认,由 UA 自动推)** / `chrome` / `edge` 等。
    #: ⚠️ UA 写 Edge 而这里写 `chrome`,等于把同一类错配换到更底下的层 —— 用 `auto` 最省心。
    xhs_impersonate: str = "auto"
    #: ★★ **小红书专用出口代理**(2026-10-12)。**这是"网络"那一层最要紧的一条**。
    #: 小红书会话与**出口 IP 绑定**(与本项目闲鱼那条同理:
    #: "`mtop token/session` 绑定出口 IP,勿用轮换代理池")。于是最致命的一种错配是:
    #:   **登录(浏览器)走 A 出口,采集(Python)走 B 出口** ⇒ 服务端当场判"账号存在异常"。
    #: ⇒ 这里配"登录时浏览器用的那个代理",让**两条路共用同一个出口**;
    #:   留空 = 跟随平台全局(`USE_PROXY` + `PROXY_URL`);都不配 = 直连(但**浏览器也必须直连**,
    #:   见 `tools/xhs_egress.py` —— 它会把两边的出口 IP 量出来给你比对)。
    #: 格式 `http://user:pass@host:port` 或 `host:port`。
    xhs_proxy: str = ""
    #: **协议路要不要走代理**。默认跟随上面 `xhs_proxy`/全局设置;设为 False 可强制直连
    #: (调试用:确认"到底是不是代理的锅")。
    xhs_use_proxy: bool = True
    #: ★★ **微博搜索的专用出口代理**(2026-12-12)。双链回云端后,`resource_presence` 的
    #: 微博段在云端机房跑 —— 实测**家宽铸的 cookie 配机房出口被服务端当场拒**
    #: (重定向登录页;微博搜索绑出口,与微信读书绑家宽同一族)。
    #: 解法与小红书同构:**借家宽出口** —— 云端填反向隧道口
    #: `http://172.22.0.1:18081`(socat→sshd→本机代理,隧道由 `xhs_tunnel_loop.bat`
    #: 看门狗保活,微博与小红书共用同一条 TCP 隧道,互不影响);本机留空 = 直连。
    #: 只作用于 `weibo_search`(热榜采集走公开接口,不消费登录 cookie,不受影响)。
    weibo_proxy: str = ""
    # **对标号"内容没变"时的冷却小时数**(2026-10-07,自适应降频)。
    # 实测:59 个号里能出内容的只有 ~14 个,而 9 个/小时 ⇒ 每个号 1.5 小时被重扫一次,
    # 而它们发帖很慢 ⇒ 多数轮次采回同一批标题(用户从卡片上就看出来了)。
    # 内容**变了就不冷却** ⇒ 发得勤的号照旧扫得勤。
    bili_scan_cooldown_hours: int = 4
    # **多平台热榜速览每平台取几条**(2026-10-07 用户口径「是否能多推送几条」)。
    # 原来硬编码 3(2026-10-01 由 5 下调,理由是"平台数涨到 40,每平台 5 条会撑出两千多行")。
    # 但那时**每平台只能取到 1 个源的那一批**,现在取全 41 个源 × N 条:
    # N=3 时正文 ~4.2KB、N=5 时 ~6.5KB(飞书文本上限 30KB,够)。
    hotrank_top_n: int = 5
    # ---- B站对标号**投稿标题**采集(2026-10-05)见 app/services/bili_account_scan.py ----
    # 用户口径:「**b站如果没有链可以只采集标题,从资源库里搜然后完善**」。
    # 这绕开了实测的死结:`space` 接口能通,但**视频简介里没有盘链**(实测 30 条投稿的
    # `desc` 里一条夸克/百度链都没有)。而**标题本身就是资源名**("野鹅敢死队 经典影片"),
    # 够用了 —— 落进 `hot_source_items`,选题 Agent 会自动拿它去**资源库**查有没有。
    bili_scan_enabled: bool = True
    # ⚠️ **匿名额度极低**:实测连发两次即 `HTTP 412`(HTML 拦截页),再试 `code=-352`。
    # 所以**每轮只扫 1 个号**、两小时一轮 ⇒ 一天 12 个号,59 个号约 5 天轮完一圈。
    # 调大前先想清楚:**被限流时整轮记 `failed`**(不静默),但你看到的会是"扫不动"。
    # ⚠️ 作业角色是 **hotspot(远程)**:产物落 `hot_source_items`,而**读它的选题 Agent
    #    (`agent_tick_all_users`)也在远程**;挂本机的话 `remote_sync` **不推这张表**,链当场就断。
    # ⚠️ **限流是按端点分的、与 IP 无关**(2026-10-05 受控对比:`search/type` 本机与远程都 OK,
    #    `space/wbi/arc/search` 两边都 412)⇒ 远程 IP **没被封**;烧额度的是当天的密集探测。
    # ⚠️ **2026-10-07 由每 2 小时加密到每小时**(用户口径「尽量每天都多加几轮」)。
    # 依据三条实测:① 单轮只 **26 秒**(9 个号 × 2s 间隔 + API);② **412/-352 命中 0 次**,
    # 从没被限流过;③ 它走公开 API,**不开浏览器、无风控暴露面**。
    # 24 轮/天 × 9 个号 = 216 次/天,池子 59 个号 ⇒ **一天转 3.7 圈**。
    # ⚠️ 再密(如每 30 分钟)收益递减:这个链的价值是"资源号的新投稿",不是秒级。
    bili_scan_cron: str = "12 * * * *"
    # ⚠️ **每轮扫几个号**:2026-10-06 由 **1 提到 6**。
    # 原来 `1 × 每 2 小时` = **12 个/天**,而池子有 59 个 ⇒ 跑一圈要 **5 天**
    # (用户口径:"59 个号只跑了 9 个,太慢")。池子还都是"没扫过的优先",
    # 所以慢的代价不只是慢 —— 新收录的号要等好几天才知道它是不是空壳。
    # 提到 6 ⇒ 72 个/天,**一天转一圈**。号与号之间有 `time.sleep(2.0)`,一轮约 12 秒,
    # 对 space 端点仍然很轻;而且库里有登录态 cookie(能显著放宽风控)。
    # ⚠️ 提它**必须先有** `scan_accounts` 里的"每号落盘":否则一次 -352 就把整轮战果清掉,
    # 提得越高丢得越多(那一条同日一起修了)。
    # ⚠️ **2026-10-07 由 6 提到 9**,依据是**实测没有再留余量可以不用**:
    #   库里 `bili_account_scan` 的运行记录里 **412/-352 命中 0 次** —— 从没被限流过,
    #   而 6 × 12 轮 = 72 个/天 对 59 个号只是"一天转一圈"。这个链的价值就是**新鲜**
    #   (拿资源号的最新投稿标题),转得越快越有用 ⇒ 9 × 12 = 108 个/天,约 **1.8 圈/天**。
    #   ⚠️ 如果哪天开始出现 412/-352,**先退回 6** —— 那个端点的真实上限我们并不知道,
    #      这次的加码是基于"没撞到过"而不是"知道上限在哪"。
    bili_scan_accounts_per_run: int = 9
    # 投稿数**低于这个值**就算"内容极少",轮转时降到空壳前面(但仍排在正常号之后)。
    # 为什么不能只降权 `==0`(2026-10-06 实测):59 个号里**空壳只有 1 个**,却有
    # 两个号**只有 1 条投稿**(`网盘资源分发`/`-网盘资源官-`)—— 它们不是空的,
    # 但实质产出与空壳无异,**每次轮到都白烧一次本就紧张的 space 额度**。
    # 设 0 = 关掉这条(退回"只降权空壳")。
    bili_scan_thin_below: int = 2
    # ---- 抖音推广线索(2026-10-02,用户提供的判据)见 app/services/douyin_leads.py ----
    # 抖音推广号的标题里会多出一段与内容无关的文字(常见是《…》包裹),推给运营人工确认。
    # 账号信息被 MediaCrawler 教学版脱敏,所以**只推视频链接、不自动收号**。
    douyin_leads_enabled: bool = True
    # **外部种子**条数(2026-10-03 用户口径:"能否做到自己去发现新的资源呢") ——
    # 见 `douyin_leads.hot_seed_words`。在此之前,所有搜索词都来自**我们已知的东西**
    # (群组里的资源名 + 资源库里的资源名),本质是"在已知圈子里向外扩散";
    # 热榜词**不来自我们的数据**(来自"抖音今天什么火"),才可能撞见完全没听说过的东西。
    # 每个词一次搜索(约 90 秒),所以条数要小。
    # ⚠️ **2026-10-05 从 3 降到 1** —— 第一次有了数据依据:按 `douyin_leads.keyword`
    # 归因全历史 43 条线索,**热榜种子有效率 0%(0/5)、资源名 86%(25/29)**;
    # 而它每轮占 3/7 个名额(43%)⇒ 约四成搜索预算花在 0% 有效率的词上。
    # 根因:热榜回答"**大家在聊什么**",这条链要的是"**谁在推资源**"。
    # ⚠️ 样本只有 5 条,**不够下定论** ⇒ **降额 + 单独计量**,攒够样本再决定要不要去掉。
    # ⚠️ 此前这个值**只当开关用**(真正常量是 `hot_seed_words(limit=3)` 的默认参数),
    # 改它不生效 —— 那个坑已修,现在它**真的**是条数。
    douyin_leads_hot_keywords: int = 1
    # ★ **大瓜轮的热榜词条数**(2026-11-08):热榜词对大瓜轮是**唯一的"当日热点"入口** ——
    # 用户给的样本(`白雪公主1995`/`墨尔本七个小矮人`)是热点**事件**,而库内资源名/群名
    # 只能搜到"已经在推广的老资源"。全局 `douyin_leads_hot_keywords=1` 是为"其它类目"
    # 设的(热榜词在那里的有效率实测 0%,样本 5 条);大瓜轮单独放宽到 3,不挤已知词名额
    # (见 `search_keywords` 的大瓜分支:热榜排最前,额度用完就不再补)。
    douyin_leads_dagua_hot_words: int = 3
    #: ★ **探针词进搜索的名额**(2026-11-12):形态词探针捞到的新事件词
    #: (`hot_word_seen` 里已差分、还没喂过搜索的)追加进 `douyin_leads` 词表。
    #: 为什么:探针词此前只喂 `demand_watch` 评论扫描,实测空转(名字恒 0);
    #: 而推广号的《口令》标题只有**搜索词**能命中。词从库里读,不打新请求。
    #: ⚠️ 设 0 关掉这条路。
    douyin_leads_probe_words: int = 2
    #: ★★ **热榜真作品名进搜索的名额**(2026-11-25,用户口径「也可以结合热点榜加热搜」)。
    #: 词源 = `hot_source_items` 内容型源里 48h **跨 ≥2 个源**都出现过的 `《作品名》`。
    #: 为什么:热榜侧已经在做破圈预警(`hot_breakout`),但它的产出**只发管理群**、
    #: 不回灌搜索 —— 发现了热点却没变成"去搜一下"的动作。
    #: 实测(生产库只读):48h 内容源标题含《》的名字 81 个,**跨 ≥2 源只剩 3 个**
    #: (`GTA6` 4 源 / `饥困荒野` 2 / `两京十五日` 2),全是真作品 ⇒ 名额给 1 就够。
    #: ⚠️ **大瓜轮不吃**(与探针词同一条纪律);⚠️ 设 0 关掉这条路。
    douyin_leads_hot_work_words: int = 1
    #: ★ **「评论区在求的名字」进搜索的名额**(2026-11-13)。词源 = `demand_names`
    #: (需求侧:观众在评论区反复点名的那个东西),读「还没喂过搜索」的那批、按被求次数降序。
    #: 为什么:近 7 天推过 10 个名字(`水子哥`/`林予曦`/`蕉妹`…),**0 个进过搜索词表** ——
    #: 推给客户了却从没去抖音找过它们,转化只有 1/10。评论区的"在求"是需求信号,
    #: 而推广号的《口令》标题只有**搜索**能命中(与探针词同一条纪律)。
    #: ⚠️ 只在**大瓜**类目生效(这些名字是事件/人物名,放到影视/资料轮是跑题);
    #: 用 `fed_search_at` 打戳,**同一个名字只搜一次**,不每轮重复烧额度。设 0 关掉。
    douyin_leads_demand_names: int = 2
    #: ★★ **公众号事件名进搜索的名额**(2026-11-17,用户问「高迪和大美最近就是大瓜
    #: 是否监控到了」)。实测那次大瓜**只有公众号一路看得见**(11-14~11-17 共 8 篇、
    #: 2 个作者),而抖音线索 / 对标号 / 热榜表 / `demand_names` / `hot_word_seen`
    #: **全部 0 条** —— 名字从没进过任何搜索词表,抖音那边连"去搜一下"都没发生。
    #: 根因:`names_from_title` 只认书名号 `《…》`(推广号写法),而资讯号写的是
    #: 「深夜大瓜!大美与高迪视频【完整版】」,**没有书名号**。
    #: ⇒ `demand_watch.wechat_event_names` 抽 `X与Y` 形态的事件名(≥2 作者佐证 +
    #: 吃瓜语义标记),这里给它一个搜索名额。设 0 关掉。
    douyin_leads_wechat_events: int = 2
    #: 抽事件名回看的窗口(小时)。**48 而不是 24,是实测出来的**:这次瓜
    #: 11-14 20:02 首篇、11-16 04:02 才有第二个作者跟写,24h 窗口正好错过跨作者证据
    #: (24h 过闸 0 个 / 48h 过闸 1 个且正是「大美与高迪」)。
    douyin_leads_wechat_event_hours: int = 48
    # **每天** 11:00(用户口径 2026-10-02:"我想要你每天都在抖音发现新的资源")。
    # 它要开浏览器,一次几分钟 —— 所以每天只跑一轮,别加频次。
    # ⚠️ **1 轮/天 → 每 4 小时**(2026-10-07,用户口径「抖音基本上是最先开始的」)。
    # 依据是实测滞后:抖音线索**中位 16.6 小时**才知道,而它当时**每天只跑 1 轮** ——
    # 一轮的间隔(24h)**大于滞后本身**,说明**瓶颈就是频率**,不是能力。
    # (对照:迅雷群每 20 分钟一轮、滞后 9.1h ⇒ 它的瓶颈是"推广者发得晚",不是我们。)
    # :10 与 resource_presence(09:10/17:10)**不同小时**,不撞。
    douyin_leads_cron: str = "10 */4 * * *"
    #: ★★ **「大瓜」专轮**(2026-11-18)。6 类轮换(`资料/影视/问卷/软件/大瓜/小游戏`)
    #: 一圈下来,「大瓜」**每天只轮到 1 次**(`10 */4` ⇒ 6 轮/天,每类每 24h 才一次)。
    #: 实测代价:当晚起量的事件要等到第二天中午才第一次被搜 ——
    #: `麦穗与羊` 凌晨 01:10 起量,我们 12:12 才搜(晚 11 小时);
    #: `大美与高迪` 公众号 11-14~11-16 已 8 篇在传,抖音这边 **11-18 12:12 才首次搜**。
    #: ⇒ 单开一条专轮(固定 `category="大瓜"` + `advance=False`,**不碰轮换游标**)。
    #: ★★ 2026-11-19(用户口径「我们资源的监控,和大瓜的监控分开,不要互占资源」):
    #: 「大瓜」**已从主轮轮换里摘掉**(`category_topics.SOLO_CATEGORIES`)——
    #: 主轮 6 轮全部留给资源类目(资料/影视/问卷/软件/小游戏),大瓜只由**这条专轮**搜。
    #: 同时两边的**外部词源**也分家:探针词只喂资源线,被求名/公众号瓜只喂大瓜线;
    #: AI 分数线也分开(大瓜专轮写 `ai_filter_decisions.section='douyin_dagua'`,
    #: 不受资源线校准出来的 `ai_min_score:douyin_peer` 约束)。
    #: ★★ **2026-11-23 降频:两轮 → 一轮(`01:24 / 09:24` 只留 `09:24`)**。
    #: 依据是建成以来的全部 20 轮实测(不是直觉):
    #:   · **产量本来就低** —— 近 80 轮里大瓜专轮 20 轮,**「新群0」是 20/20 全中**,
    #:     01 时 5 轮共 7 条线索、09 时 5 轮共 8 条,两轮差不多;**没有一轮靠 01:24 捞到新东西**;
    #:   · **01:24 那轮是重复劳动** —— 凡是有「新鲜最新」读数的三次,
    #:     读到的都是**前一日的 01:2x**(11-23 读到 11-22 01:25、11-19 读到 11-18 01:24)
    #:     ⇒ 它搜回来的正是**同一批 24 小时前的内容**,首见权早被白天那轮拿走了;
    #:   · **09:24 明显更新鲜** —— 同一时期它读到的是 10~12 小时内的内容
    #:     (11-20 读到 11-19 21:25、11-19 读到 11-18 23:24),而且运营上班就能看到。
    #: 赛道本身另有定论(见 `douyin_leads_dagua_hot_words` 与 11-20 探针:
    #: 抖音泛词大瓜召回的是**站内群邀请不是网盘**,漏斗内 0 条像瓜)⇒ **别再调分数线**,
    #: 降频就是这条链现阶段的正解;真要关掉就是空串(下面那条纪律)。
    #: 分钟 `24` 是用 `build_jobs` 的真实触发器枚举过的**空闲分钟**(避开 `:10/:20/:34/:50`
    #: 等 39 个定点作业,也不落在 `:00/:30` 的告警/重试网格上,`test_job_stagger` 守着)。
    #: ⚠️ **空串 = 关掉专轮**(退回"大瓜每天只轮 1 次"的旧行为)。
    #: ⚠️ 代价是**成倍的风控暴露**:每多一轮就多 8 次搜索。实测 11-13/11-14 各有一整天
    #: 9 次失败(`全部无结果`/`verify_check`),那类风控下专轮会和定点轮一起失败 ——
    #: 冷却与探针节流(`_browser_probe_allowed`)对两条轮**共用**,不会各自去撞,
    #: 所以加频**不会**把冷却期打穿,但会让每个健康窗口里多发一轮请求。
    douyin_leads_dagua_cron: str = "24 9 * * *"
    #: ★★ **微博/百度热搜 → 大瓜词**(2026-11-28,用户口径「微博热搜和百度热搜也加进去,
    #: 之前的羊麦穗这里面都有过排名」)。两个接口都**匿名公开**(实测微博 51 条 / 百度 30 条,
    #: 都不要 Cookie),所以采集成本≈0,可以高频;但**只入库、不推任何提醒**。
    #:
    #: `dagua_hot_cron` 是**采集**频率(把两榜写进 `weibo_hot_items`/`baidu_hot_items`);
    #: 大瓜专轮取词时读「近 `dagua_hot_hours` 小时**上过榜**」的词 —— 专轮每天只跑一次,
    #: 只采那一刻会漏掉夜里上榜的瓜(用户说的「有过排名」正是这种)。
    #: ⚠️ 分钟 `19/59` 是**用真实触发器枚举出来的空闲位**(54 个作业里没有别的落在
    #: `:19/:59`;`:13/:43` 与 `network_guard` 撞、`:17/:47` 与 `xunlei_group`、`:18/:48` 与 `cross_section_report`、`:49` 与 `hot_forecast` 撞)。
    #: ⚠️ **空串 = 关掉采集**(取词那侧自然也就没有新词,不会报错)。
    dagua_hot_cron: str = "19,59 * * * *"
    dagua_hot_hours: int = 24
    #: 大瓜专轮**从微博/百度热搜取几个词**。**追加在 `douyin_leads_dagua_hot_words` 之外**:
    #: 抖音热点宝那路的 3 个名额不被挤占,两路的额度各管各的。
    #: ⚠️ 取词**只排序不过滤**(见 `dagua_hot.recent_dagua_words` 的实测教训:
    #: 「范丞丞你要毁了李晨吗」这类明显是瓜、事件词却一个都不命中)⇒ 名额给 **3**
    #: (微博 2 + 百度 1 交替),太少的话两个榜一分就没了。
    #: ⚠️ 每个词一次抖音搜索(约 90 秒)⇒ 这是**直接加在一轮时长上**的数字。
    douyin_leads_dagua_social_words: int = 3
    douyin_leads_keywords: int = 8            # 每轮一共几个搜索词(每个词一次抖音搜索)
    #: ★ **库内方向词占几个名额**(2026-10-31)。10-30 起每个方向前 3 个名额都给
    #: "库内该方向的资源名",而那些多是**老资源** ⇒ 搜回来的帖子自然老,被 7 天窗口挡光
    #: (实测 04:11 那轮 38 条挡 33 条)。改成默认只占 **1** 个,名额还给"群组新资源名"。
    douyin_leads_library_words: int = 1
    #: 每个词翻几页(1 页≈十几条)。2026-10-31 默认 **2**,配合加词一起抬原始量。
    douyin_leads_pages: int = 2
    #: ★ **正在被推广的名字占几个名额**(2026-10-31,用户选定「方案 B」):
    #: 词源 = 我们最近线索里的《口令》名 —— 别人**此刻正在发**的。
    #: 用户口径:「新鲜资源优先级大于转存」⇒ 这些词排在最前,并优先于库里/群里的老名字。
    douyin_leads_promo_words: int = 2
    #: 只看最近几天收到的推广名(再老就不是"正在推"了)。
    douyin_leads_promo_days: int = 7
    # **本轮类目保底几个词**(2026-10-29)。
    #
    # 轮换本身一直在跑(运行记录里能看到「类目影视/资料/大瓜…」),但**名额是先到先得的** ——
    # 短剧资源名 + 通用口令词一多,本类目的话题词一个都进不去 ⇒ 轮换形同虚设,
    # 用户口径「每轮推送基本都是短剧相关的,**也有做小游戏的**」。
    # 现在保证本类目**至少 1 个词**(本类目有真资源名时不需要保底,资源名就是主料)。
    # 想更用力地往冷门赛道倾斜:调大(比如 2);0 = 回到旧行为。
    douyin_leads_category_min_words: int = 1
    # **抖音线索用纯协议采集**(2026-10-08,实测通过)。
    #
    # 为什么换:协议那条约 **1 秒/词**、**不开浏览器**、还能拿到**真实作者名**
    # (MediaCrawler 的昵称是脱敏的 `某***`,推送卡片的"作者列"只能显示星号);
    # 更关键的是 MediaCrawler 的许可证是 **NON-COMMERCIAL**(本项目商用),
    # 而协议这条路只依赖我们自己的代码 + f2(Apache-2.0)。
    #
    # 回落规则**有意设计成"不会比今天更贵"**:今天每一次都开浏览器;
    # 现在只在「协议抛错」或「协议一条都没搜到」时才回落 ⇒ 最坏与今天持平,通常便宜得多。
    # ⚠️ 出问题时**先看运行记录里的来源标签**(`[协议]` / `[浏览器兜底]`),
    # 别把"协议挂了"读成"抖音上没人在推资源"。
    douyin_leads_use_protocol: bool = True
    # ---- 抖音 **CDP 路**(2026-10-25)----
    # 用**普通命令行启动**的浏览器 + CDP 接管,打开搜索页读 DOM。实测(`webdriver=false`):
    # 同一个账号、同一条 cookie,MediaCrawler 路 0 条、**CDP 路 16 条** ⇒ 卡住的是自动化形态。
    # ⚠️ 它是**第一优先**:可用就走它,不可用/失败才回落 MediaCrawler(回落必须留痕)。
    douyin_cdp_enabled: bool = True
    douyin_cdp_url: str = "http://127.0.0.1:9333"
    #: 专用档案(**故意不复用** MediaCrawler 那份:那份本身是未登录的,登着的是注入的 cookie)
    douyin_cdp_profile: str = "data/_douyin_profile"
    #: 词间休眠;硬下限 5000ms(这条路唯一的优势是"像人",连发就丢掉了)
    douyin_cdp_between_kw_ms: int = 5000
    #: 每轮最多搜几个词。
    #:
    #: ★ 2026-10-28 由 **4 提到 8**(用户口径「开始修改」):CDP 现在是**第一优先且唯一
    #: 能出数**的路,而它一旦成功就**不再回落** MediaCrawler —— 停在 4 个词等于每轮
    #: **少搜一半**。取 8 是**与改造前 MediaCrawler 的覆盖持平**(它一直就是 8 个词),
    #: 不是新增量。⚠️ 代价是每轮请求量翻倍(约 52 秒 → 104 秒),风控面随之变大;
    #: 若开始出现「验证码中间页」/ `verify_check`,**先把这个值调回 4** 再谈别的。
    douyin_cdp_max_keywords: int = 8
    #: 「**换全新档案仍被挡**」之后,多久内不再自动隔离档案(小时)。
    #:
    #: ★ 2026-10-28:见到「验证码中间页」会自动隔离档案换新的(实测有效)。
    #: 但**全新档案也一样被挡**时,再隔离只是每 4 小时丢掉一份 ~600MB 的档案,
    #: 而真因不在档案(出口 IP / 账号)⇒ 记下这个时间,冷却期内不再动手。
    douyin_cdp_quarantine_cooldown_hours: float = 12
    # **群里新冒出来的资源名**贡献几个词。它是**资源名称的一种来源**(另一种是资源库)。
    #
    # ⚠️ **别再把它当成"词源方向错了"**(2026-10-04 一度这么改并默认关掉,用户当即纠正)。
    # 用户口径:"**你抖音搜索就跟着群里面的资源名字走,结合资源库里面的名称**"。
    # 自循环的真正解法**不是**不用群里的名字,而是**按类目轮换**(`category_topics.py`):
    # 这轮只搜「资料」类的资源名、下轮「影视」类 —— 换了类目,自然就换了一批群,
    # 而不是在同一批群里反复打转。
    douyin_leads_group_keywords: int = 3
    # **类目表**(可扩展,2026-10-04 用户口径:"上面那些类目只是举例但是**并不是全部**,
    # **不要仅仅局限这几个**")。
    #
    # 格式:`类目:话题1,话题2|类目2:话题3,话题4` —— 用 `|` 分类目、用 `:` 分话题、用 `,` 分多个。
    # **顺序 = 轮换顺序**(每跑一轮抖音线索换下一个类目,见 `category_topics`)。
    # 留空则用代码里的**草稿种子**(`category_topics.DEFAULT_CATEGORIES`)—— 那只是起点,不是全集,
    # 随时往这里加即可(**不用改代码**)。
    #
    # 例:`资料:真题,考公,四六级|影视:短剧,漫剧,解说|问卷:问卷,测评|软件:安装包,插件`
    lead_categories: str = ""
    # **我们的品牌词**(2026-10-02 用户口径"不要带别人的关键词,可以把你关键词也换成我们的,
    # 我们的关键词念飞思雪"):推送里**只出现它** —— 别人的口令《…》/搜索词/来源群名一律不露
    # (卡片是发到客户群看的,露出别人的群名等于把人往别人那儿送)。
    # 同时也作为**发现用**的搜索词之一(看谁在蹭我们的牌子)。
    brand_name: str = "念飞思雪"
    # 线索里的《口令》**自动变成资源**(2026-10-02):解析成分享链就直接转存入库,
    # 指向群组就加群(群里的资源由群采集轮收)。转存慢且占盘,故每轮限量。
    douyin_leads_auto_transfer: bool = True
    #: 每轮最多真转存几条(0 = 只解析不转存)。
    #: ★ 2026-11-17 **3 → 8**(用户口径「监控到推送比转存优先级要高,如果满了内存就先推送」)。
    #: 量出来的依据(近 14 天 70 个时间桶,按**不同口令**去重):中位 **3** / p75 5 / p90 **8** / 最大 13。
    #: ⇒ 3 连中位都只刚好够,**一半以上的轮次在"额度不够"**;8 覆盖到 p90,
    #: 剩下那 10% 走 `over_budget` 入队、由 `pan_discovery` 下一轮补 —— 不丢。
    #: ⚠️ **这不是"多搬 5 条"**:真正决定搬不搬的是**盘**,而盘满现在会在花额度**之前**
    #: 就判掉(`apply_kouling` 的 `disk_full_reason`),所以提额度**不会**多占盘、
    #: 也不会多花时间在注定失败的转存上。盘有空那天,8 条/轮 ≈ 每天 8×4 轮 = 32 条,
    #: 而近 14 天真实的新口令是 **156 条 / 14 天 ≈ 11 条/天** ⇒ 额度不再是瓶颈。
    #: ⚠️ 别照抄 `xunlei_group_transfer_limit`(=6):群那条每 20 分钟一轮(72 轮/天),
    #: 抖音这条每 4 小时一轮(轮次由类目轮换决定),两条的"每轮"根本不是一个时间单位。
    douyin_leads_transfer_limit: int = 8
    # ---- 迅雷盘同步(2026-10-02)见 app/services/xunlei_sync.py ----
    # 扫用户的迅雷盘 → 新转存进来的资源**自动生成我方分享链** → 入库(与公众号资源统一管理)。
    # ⚠️ "用口令找到资源并转存"这一步**只有手机 App 能做**:服务端搜索接口不对外开放
    # (2026-10-02 实测 `/drive/v1/share/search` 要 share_id、`api-shoulei-ssl` 搜索端点 403),
    # 而且部分口令是**群组口令**(要先进群,PC 客户端没有进群功能,所以 PC 端搜不出来)。
    # 所以人工只保留"App 里搜一下 + 点转存",本作业接手剩下的全自动部分。
    xunlei_sync_enabled: bool = True
    xunlei_sync_cron: str = "16,46 * * * *"    # 每 30 分钟扫一次(秒级完成,不打风控)
    # ---- 迅雷群组采集(2026-10-02)见 app/services/xunlei_group.py ----
    # 群消息流里**群主发的分享卡自带 `pan.xunlei.com/s/<share_id>`** —— 客户端唯一的
    # "口令 → shareID"那一步,**群组替我们做了**。两步走:①采集登记(pending,纯 HTTP 读,
    # 可高频)②**限量**转存(转存慢且占盘,所以每轮只放 `transfer_limit` 条)。
    xunlei_group_enabled: bool = True
    xunlei_group_cron: str = "7,27,47 * * * *"   # 每 20 分钟采一轮
    #: 每轮最多转存几条(0 = 只采集不转存)。
    #: ★ 2026-10-29 **2 → 6**("做一半3"):实测每天新增 400~550、只搬 90~126 ⇒ 队列每天净增
    #: 300~400。2 条/轮 = 144/天,连新增都追不上;6 条/轮 ≈ 430/天,与新增基本持平。
    #: ⚠️ **没有提到 10~20**:盘已 91% 使用(闸门 0.99),提太高会撞空间闸/大包跳过;
    #: 先观察一周转存成功率与盘余量,再决定要不要继续提。
    xunlei_group_transfer_limit: int = 6
    #: **只搬最近 N 天的群分享**(0=关)。更老的永远轮不到,交给下面的过期分诊。
    #: 2026-10-29 用户「先做 1+2」:队列曾积到 **11,312 条 pending**、最老 08-30。
    xunlei_group_transfer_max_age_days: int = 7
    #: **过期分诊**:pending 超过 N 天统一标 `skipped`(打标不删),让队列只留可执行的。
    #: ⚠️ `msg_time` 为空的不动(判不了就不当过期)。
    xunlei_group_pending_expire_days: int = 14
    #: ★★ **盘满直推**每日上限(2026-11-23,用户口径「盘容量满时进行直接推送不需要再进行转存」)。
    #: 空间受阻(盘满 / 单个资源比剩余空间大)的群分享,**跳过转存、直接把群主源链推给客户**
    #: —— 链接本身是好的,客户点开就能拿,不该因为我们的盘满了就整天看不到更新。
    #: 实测依据:近 7 天 `xunlei_group` 每轮都有 5~6 条「单个太大跳过」(最大那个要 175 GiB),
    #: 它们**一条都没推出去**;而盘满失败 198 次集中在 11-17~11-20(兜底 limit 修复前)。
    #: ⚠️ **必须按天限额,不能按轮**:这条链每 20 分钟一轮(**72 轮/天**),按轮给 5 条
    #: 就是一天 360 条别人的旧链刷客户群。15/天 = 有更新感、又不刷屏。
    #: ⚠️ 行**仍保持 `pending`**(空间出来要补搬),靠 `source_pushed_at` 防重复推。
    #: ⚠️ `0` = 关掉这条路(退回旧行为:空间受阻就一条不推)。
    xunlei_group_source_push_limit: int = 15
    #: ★ **死链重搬的优先名额**(2026-12-01):我方链已死的 `ok` 行被打回 `pending` 后排最前。
    #: 按 `msg_time` 新的优先,它们会排在几百条更新的 pending 后面(实测 604 条积压、
    #: 每轮 6 条 ⇒ 100 轮/33.6 小时才轮得到),而客户**已经点过它们现在的死链**。
    #: 每轮给 `requeued_at` 非空的行留 N 个名额;其余名额照旧给新分享。
    #: ⚠️ **不能给满**:重搬是补漏,不许把新鲜分享的名额全占掉。
    #: ⚠️ `0` = 关掉优先(重搬行仍会和普通 pending 一起排队,只是不再插队)。
    xunlei_group_requeue_priority_per_round: int = 2
    # **转存闸门**(2026-10-02):盘使用率到这条线就**整批不搬**。
    # 为什么必须有:实测自动转存把群里的大合集搬进盘,空间顶到 126%,之后全部
    # `file_space_not_enough`;而**文件夹的体积 API 根本不给**(分享详情里 size 恒为 0,
    # parent_id/file_id 被忽略),所以只能靠"盘级"兜底 + 名字判泛化大包(见 BULK_WORDS)。
    # ⚠️ **2026-10-10 从 0.90 抬到 0.95(用户口径「选 a」)** —— 这是一次**自觉的权衡**,不是随手放松:
    # 实测盘 27.39 TiB / 30.10 TiB = **91.0%**,要回到 90% 以下必须腾出 **0.30 TiB**,
    # **而这条流水线自己能管的只有落地目录那 54 项**(清理计划扫 51 个文件夹、过期 12、
    # 同名重复 1 组)⇒ **靠清我们自己的东西腾不出 0.30 TiB**,而群搬运自 19:28 起**每轮全停**。
    # 抬到 0.95 换来约 **1.5 TB** 余量(够搬很久),把停摆解开。
    # ⚠️ **代价与残留**:这**没有解决空间问题**,只是往前挪;真正要腾空间得盘清那 27 TiB
    # (它在**我们扫不到的深层**,见 `xunlei_transfer.list_all_files` 里 2026-10-07 那段实测)。
    # 撞上真·空间不足时下游还有第二层兜底(`is_space_error` 会把"盘满"判成**可重试**,不标终态)。
    #: ⚠️⚠️ **2026-10-11 从 0.95 降到 0.90 —— 为「过冲」留缓冲,这是被真实事故逼出来的**:
    #:   闸门是**整批准入**(一轮查一次 ratio,过了就搬这一批),而**一批是 5 条**、
    #:   **没有体积上限** ⇒ 实测:某轮在 ~94.9% 放行,那 5 条大包(影视/漫剧,单条可上百 GB)
    #:   直接把盘从 91.0% 顶到 **98.8%**(11 小时涨 7.8 个点 ≈ 2.4 TB),之后每轮都被挡、
    #:   但已经晚了 —— 盘停在 98.8%,整条群转存链停摆。
    #:   ⇒ 阈值必须**比「想守住的线」更低一截**,把「一批冲过头」的空间预留出来:
    #:     守 0.95 ⇒ 设 0.90(5 个点 ≈ 1.6 TB,够几批大包)。
    #:   ⚠️ 配套:`XUNLEI_GROUP_TRANSFER_LIMIT` 也从 5 降到 2(批越小、过冲越小)。
    xunlei_transfer_max_usage_ratio: float = 0.90
    # **转存落点**(2026-10-02 用户口径):所有自动转存的资源都放进这个**目录名**下,
    # 不再散落在网盘根目录。按**名字**找(不是写死 id)——目录被改名/重建也能跟上。
    # 找不到就落根目录(并记一条 warning),不会因为目录没了就整条链停摆。
    xunlei_transfer_parent: str = "最全文件"
    # ⚠️ 但**名字查找不可靠**:2026-10-02 实测「最全文件」明明存在(GET by id 返回 200),
    # 却**不出现在根目录列表里**(那个列表只给 19 项,另一处大坑) → 解析不到就落根目录。
    # 所以把 id 直接配上,**优先用 id**,名字只在没配 id 时兜底。
    xunlei_transfer_parent_id: str = ""
    # **我方发出的迅雷分享链的有效期(天)**。`"-1"` = **永久**,也是默认值。
    #: ★ 2026-11-14 定案:原来两处建链都写死 `"7"` ⇒ 我们发出去的**每一条**迅雷链
    #:   7 天后必然失效(`xunlei_resources` 实测 1886/1886 已过期)。同一个文件夹实测:
    #:   `"7"` → `expiration_at=2026-11-21`;`"-1"` → `expiration_at="-1"`(永久)。
    #:   夸克那边一直是永久(`share_fids(expire_days=0)`),迅雷改成永久才算两边口径一致。
    #: ⚠️ **不要配回正数**:那只会在 N 天后重新制造一批"设计上就该死"的链。
    xunlei_share_expiration_days: str = "-1"
    # ---- 实例角色(2026-10-01):分体部署时避免两端重复跑同一批作业 ----
    # 本项目有两套部署:本机(公众号 + 闲鱼)与远程 VPS(热点四路),**各自的数据库是独立的**,
    # 但推的是同一个飞书群。不加约束的话两边会各跑一套完整调度器 —— 重复推飞书、重复打上游,
    # 而且本机的热点数据源早已停用(见 user_schedules),跑热点作业纯属拿 3 天前的旧数据空转。
    #   all     = 单实例/开发,全跑(默认)
    #   wechat  = 只跑公众号 + 闲鱼侧(本机)
    #   hotspot = 只跑热点侧(远程)
    scheduler_role: str = "all"
    douhot_cookie_file: str = "data/douhot_cookie.txt"  # 抖音热点宝 Cookie 文件(gitignored)
    douhot_top_n: int = 100         # 内容词趋势条数(抖音热点接口可到 200)
    douhot_watch_entry_cap: int = 100  # 榜单搜索类关注(话题/搜索/视频)每次采集最多记录的相关主题条数
    douhot_watch_daily_top: int = 100  # 每日日报里榜单搜索类关键词最多列出的相关主题条数
    douhot_alert_max: int = 5       # 单次判涨告警上限(防刷屏)
    douhot_alert_cooldown_hours: int = 24  # 同一内容词告警冷却(小时)
    douhot_window_windows: str = "1,24"  # 关键词多窗口对比的窗口集(小时,逗号分隔;默认近1h+近1天)
    douhot_window_cron: str = "17,37,57 * * * *"  # 多窗口对比采集频率(默认每20分钟,与榜单采集互补)
    alert_cooldown_hours: int = 6   # 预警规则冷却(小时),避免重复刷
    proxy_url: str = ""             # 隧道代理地址
    #: ★ **抖音搜索(线索)专用出口**(2026-10-14,用户给的隧道代理,到期 2026-11-13)。
    #: 形式同 `xianyu_proxy_url`:`http://user:pass@host:port`(**单条固定**,留空=直连)。
    #: ⚠️ **刻意独立于全局 `use_proxy`**:抖音是按**出口 IP**下发「要求过验证」的
    #:    (本机家用 IP 被自动化搜索打上了标记),而翻全局开关会**顺带**把 `collector`
    #:    那条通用采集链也拽进代理 —— 那是没必要的连带风险(`xhs_net` 也特意绕开了全局池)。
    douyin_search_proxy_url: str = ""
    proxy_user: str = ""            # 隧道代理账号
    proxy_pass: str = ""            # 隧道代理密码
    use_proxy: bool = False         # 是否启用代理(本地调试可关闭)
    proxy_extract_url: str = ""     # 提取式代理 API(巨量IP getips URL,含 trade_no/sign)
    proxy_refresh_seconds: int = 170  # 提取池刷新间隔(每个 IP 约 3 分钟)

    # ---- 分析阈值 ----
    # newsnow 容器地址(2026-10-01 可配):默认本机直跑;**容器化部署时必须改**——
    # 在 redu-api 容器里 `127.0.0.1` 指容器自己,不是宿主机,newsnow 就全连不上。
    #
    # ✅ **2026-10-04 登录远程实测定案**(此前这段注释里的"远程 newsnow 40 个全空"**是错的**):
    #   · 远程 `.env` 配的是 **`http://172.22.0.1:4444`**,**能连通**;
    #   · `redu-api` 实际在 **`redu_default`** 网络,其网关就是 **172.22.0.1**;
    #   · **`172.17.0.1` 同样能通** —— 那是 `bridge` 网络的网关,而 newsnow 绑的是
    #     `0.0.0.0:4444`,**宿主机任一 IP 都能到**。⇒ **两个都能用,别纠结哪个"对"**。
    #   · 真正要避开的只有一件事:**别填容器自己的 127.0.0.1**。
    #   · 远程实测 `hot_source` 每几分钟一轮、`ok=42 failed=1 items=959`、`hot_source_items` 7 万+ 条。
    # ⚠️ 当时误判成"全空"的原因:拿**本机**的 `hot_source_items`(冻结在 10-01)当远程现状 ——
    # 而**两边库是独立的,且远程用 MySQL、本机用 SQLite**。
    hot_newsnow_url: str = "http://127.0.0.1:4444"
    growth_threshold: float = 0.30  # 环比增长率判定阈值
    top_n: int = 10                 # 进入指数分析的热搜词数量

    # ---- 调度 ----
    # 采集频率由**每个用户自行设置**(user_schedules 表,10~1440 分钟),调度器每分钟检查到期任务。
    # 原先的 JOB_CRON / XIANYU_CRON / DOUHOT_CRON / DAILY_SUMMARY_CRON 已无代码引用,故移除。
    scheduler_enabled: bool = True  # 随 API 进程启动后台调度器(多 worker 部署时须关掉,另起调度容器)
    # 普通作业结束时的告警上限，按最短排期间隔进一步收紧；0 不影响分钟推送专属告警。
    scheduler_slow_job_ms: int = Field(default=300_000, ge=0)
    request_delay_seconds: float = 2.5  # 每次外部请求间的随机基础间隔(秒)
    # 采集持续失败告警:某用户某板块近 24h 失败 >= 该次数,推飞书告警(防 Cookie 过期无人知)
    fail_alert_threshold: int = 3
    # 采集停摆告警:某平台已启用(配了 Cookie)但超过该小时数无新数据写入,推飞书(防后端宕机/调度停/被风控全挡却未记为失败)
    health_stall_hours: int = 24
    # 停摆/失败升级:同一平台连续超过该天数无数据/未成功 → 标注"长期,建议人工排查",区分偶发与长期坏
    health_escalate_days: int = 3
    # 数据保留天数:超过该天数的快照/运行/告警/日志会被清理 job 删除(控制库体积)
    data_retention_days: int = 30

    # ---- 邮件通知 ----
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_pass: str = ""             # SMTP 授权码
    smtp_from: str = "热点监控"      # 邮件发件人显示名
    notify_to: str = ""             # 收件人,英文逗号分隔
    is_dev: bool = True             # 开发模式:不真正外发邮件

    # ---- 飞书机器人 ----
    # 未配置 webhook 时,飞书日报与实时提醒自动关闭(不影响其他功能)。
    feishu_webhook: str = ""        # 群机器人 Webhook 地址(总群=客户看的内容群;板块推送未配专属群时回落这里)
    feishu_webhook_admin: str = ""  # 管理员群(2026-10-01):告警/诊断/运维类推这里,与客户内容分开
                                    # 未配则回落总群(维持旧行为)
    feishu_webhook_weibo: str = ""  # 微博专属群 Webhook(非空则微博监控推到这里,否则推总群)
    feishu_webhook_xianyu: str = "" # 闲鱼专属群 Webhook
    feishu_webhook_douhot: str = "" # 抖音专属群 Webhook
    feishu_webhook_baidu: str = ""  # 百度专属群 Webhook
    feishu_webhook_wechat: str = "" # 公众号专属群 Webhook
    # ---- 线索平台(2026-10-02):"按资源词搜内容 → 抓口令 → 转存"这条链的搜索源 ----
    # 现状:只有**抖音**成立(内容层真带《口令》,实测);B站/知乎**实测没有**口令形态,
    # 快手/小红书/微博/贴吧**待验证**(需先扫码登录一次,见 doc/pan-promotion-channels.md §九)。
    # 接新平台 = 这里加一个名字 + 配它的专属群(下面)+ 用 MediaCrawler 登录一次。
    leads_platforms: str = "douyin"        # 逗号分隔;每轮按顺序各搜一遍(每个都开浏览器,别贪多)
    feishu_webhook_kuaishou: str = ""      # 快手专属群(未配回落主群)
    feishu_webhook_xiaohongshu: str = ""   # 小红书专属群
    feishu_webhook_bilibili: str = ""      # B站专属群
    feishu_webhook_zhihu: str = ""         # 知乎专属群
    feishu_webhook_tieba: str = ""         # 贴吧专属群
    # 多平台"雷达"专属群(2026-10-06 用户新建):「🔥 多平台热榜速览」推这里。
    # 未配则回落主群 —— 与其余板块同一条规矩(专属群各收各的,主群不因此少收)。
    feishu_webhook_multiplatform: str = ""
    # ---- 网盘资源发现(2026-10-02)见 app/services/pan_discovery.py ----
    # 与抖音那条链**形态不同**:抖音是**口令型**(标题里《群名》,要先解析),知乎是**直链型**
    # (回答里直接贴夸克/百度盘链,拿到就能转存)。实测 5 个资源词搜知乎 → 87 条里 3 条带直链。
    pan_discovery_enabled: bool = True
    pan_discovery_cron: str = "34 */4 * * *"  # **每 4 小时一轮**(2026-10-10 提速;原为每天 11:30)
                                              # ⚠️ 与 cross_discover 同一个道理:提速靠**缩短周期**,
                                              # 不靠**加大单轮词数** —— 否则一轮打太多请求,
                                              # 命中的是平台的爬虫阈值,不是"更快拿到新资源"。
                                              # 错开抖音那条的 11:00(它是 `10 */4 * * *`)。
    pan_discovery_keywords: int = 5           # 每轮几个资源词(**逐词限速**,别贪多)
    # ⚠️ **原为 3,2026-10-05 拆成「积压 + 新发现」两份额度并调高**。
    # 实测(2026-10-05 运行记录):一轮 **候选 44 条、只转存 3 条** ⇒ 库里堆了 **41 条
    # `pending`,理由清一色是「本轮转存额度用完」**—— 也就是说它们是**健康的、能搬的链**,
    # 纯粹被额度卡住;按 3 条/天算要**两周**才清得完,而每天还在往里灌新的。
    # 更糟的是**积压会把新发现饿死**:backlog 排在最前且吃满额度 ⇒ fresh 永远轮不到,
    # 而**新资源时效性最强**(热点过了就没意义),积压的反而是已经错过高峰的。
    # 所以拆成两份:积压吃大额慢慢清,新发现保底推进。
    pan_discovery_transfer_limit: int = 10    # **积压**额度:每轮最多搬几条存量(pending/failed)
    pan_discovery_fresh_limit: int = 3        # **新发现**额度:每轮最多搬几条本轮新搜到的
    #: ★★ **只搬新的**(2026-10-16,用户口径「资源不在多,**在新在精**」)。
    #: 发布时间**老过这么多天**的候选 ⇒ **不搬**(标 `skipped`,并在运行记录里报「太老跳过N」)。
    #: 判据用**原帖发布时间**(`discovered_pan_links.publish_at`)—— 不是 `found_at`:
    #: 那只是"我们发现的时刻",老帖永远显示"刚刚"(见 memory「抓到的时刻 ≠ 发布的时刻」)。
    #: ⚠️ **`0` = 关掉这道闸门**(代码默认如此):换算法前先看清数据,别一上来就静默少搬。
    #: ⚠️ **判不了就放行** —— 不少源不给时间,拿"不知道"当"老"会把整条链堵死。
    pan_discovery_max_age_days: int = 0
    # 积压超过这个数就告警。**为什么必须告警**:积压原来是**完全静默**的——运行记录只写
    # 「候选44 转存3」,没有一个字说"还剩 41 条在排队"。系统看起来 success,实际在堆积,
    # 与本仓反复踩的「静默失败 = 假成功」是同一类问题。
    pan_discovery_backlog_alert: int = 60
    #: ★★ **盘满直推**每轮上限(2026-11-23,用户口径「内存不足时不转存直接推送」)。
    #: 转存被「盘没空间」挡下时,**不再埋进积压**,而是跳过转存、直接推**源链**给客户
    #: (链本身是好的,客户点开就能拿)。实测 2026-11-19 起连续 5 天转存 0、积压 327,
    #: 其中 326 条就是被这条前提扣住的。
    #: ⚠️ **必须有上限**:积压里已躺着几百条,一次全推等于给客户群刷屏(而且是别人的旧链)。
    #: 超出的照旧留在 `pending`,下轮继续(空间出来会先补搬)。
    #: ⚠️ `0` = 关掉这条路(退回旧行为:只记 pending、不推)。
    pan_discovery_source_push_limit: int = 20
    #: 其中**新发现**的保底份额(2026-11-23)。理由与上面 `pan_discovery_fresh_limit`
    #: **同源**:积压 327 条排在最前,总额度全给它的话,当天新搜到的资源要 **17 天**才轮得到
    #: —— 而新资源时效性最强。`min()` 保证它不超过总额的一半(总额调小时积压不会饿死)。
    #: `0` = 不保底(全部额度归积压)。
    pan_discovery_source_push_fresh: int = 5
    # ---- 夸克**口令(U口令)**见 app/services/quark_kouling.py(2026-10-06)----
    # 抖音线索里那些**迅雷搬不动**的,用**模拟器里的夸克 App** 再试一遍。
    # ⚠️ **只能走 UI**:解析接口带 `sign` 签名(算法未解出),抓包被**证书固定**挡住;
    #    而实测**改写过的抖音标题原样喂进去 App 也能匹配**(`咐置铸剑上供叩苓` → 「铸剑纳贡」),
    #    所以不需要"提取口令"这一步。
    # ⚠️ **每轮别贪多**:一个口令 15–20 秒,而雷电模拟器是单实例独占的。
    # **夸克口令专搜词**(2026-10-06):上面那批词来自**我们自己的资源库** ——
    # 搜出来自然是"我们已有的"、而且**几乎全是迅雷形态**(抖音的《》判据)。
    # 实测用下面这几个词搜抖音,**一次就捞到 15 条夸克口令帖**,而它们此前**一条都进不来**。
    douyin_leads_quark_keywords: str = "夸克口令,咐置,网盘口令"
    # **每轮给上面这几个"通用口令词"几个名额**(2026-10-29)。
    #
    # ⚠️ 原来它们**每轮无条件全部追加**:4 个类目词 + 1 热榜 + 3 夸克 = 8 个词里占 3 个。
    # 而这三个词**不携带任何赛道信息**,搜回来的几乎全是短剧推广(实测 `咐置` 一词
    # **204 条线索**)⇒ 用户口径「每轮推送基本都是短剧相关的,也有做小游戏的」。
    # 现在默认 **1 个**,且**起点跟着类目游标轮换**(三个词轮流用,不是永远只搜第一个)。
    # 想恢复到"每轮都搜全部":改回 3。
    douyin_leads_quark_slots: int = 1
    # ---- 抖音**对标号**监控(2026-10-29)见 app/services/douyin_peer_scan.py ----
    # 为什么有这一条:用户口径「也有很多做小游戏的**对标账号**,**他们发了你就能看到**」。
    # 而 `douyin_leads` 是**搜索 + 口令**驱动的:小游戏推广帖**没有《》口令**(用 #话题),
    # 实测 47 条作品会被全部丢掉;而且搜索返回的是"当前最热"那一批(大量 1 周~11 个月前),
    # 没有"新"的语义 ⇒ 小游戏这类赛道只能**按账号看新作品**。
    douyin_peer_enabled: bool = True
    #: 每 3 小时一轮(主页比搜索页轻;错开线索链的 :10)。
    douyin_peer_cron: str = "20 */3 * * *"
    #: 每轮最多看几个号(每个号一次页面加载 ≈ 6 秒,别贪多;号多了按 last_scan_at 轮转)。
    douyin_peer_max_accounts: int = 6
    #: 每个号只看主页最前面几条。
    #: ⚠️ **6 → 12**(2026-10-29):主页首屏实测就有 **25~26 条**,只需要多读 DOM、**不再开页面**,
    #: 而取 6 条时**高频号一轮之间发 >6 条就会漏**(旧的被挤到第 7 位之后,再也轮不到它),
    #: 漏掉的作品永远不会被判定为"新" ⇒ 取 12 把窗口放大一倍,成本为零。
    douyin_peer_max_works: int = 12
    #: **新建基线时顺手推最新几条**(0 = 不推,默认)。
    #: 为什么默认 0:新加一个号主页通常有 20+ 条旧作品,全推就是"上线即刷屏";
    #: 但"加号后要干等它发新作品才看得到内容"也确实别扭 —— 想要立刻看到就设 **3**。
    douyin_peer_baseline_push: int = 0
    #: **只推"真带网盘凭据"的作品**(2026-10-29 起的口径,2026-11-05 收紧,
    #: **2026-11-20 改成只认真凭据**)。
    #: 用户口径(2026-11-05):「**如果不是推广网盘的就不要推了**」。
    #: 用户口径(2026-11-20):「**信息需要确认是带有网盘链接的**」。
    #: 判据见 `douyin_peer_scan._has_pan_credential`:**`pan_url` 或 `mark` 非空**
    #: (卡面「资源」列渲得出来的那两样)。标题里写 `免费下载`/`教程`/`夸克网盘` **不算** ——
    #: 实测近 14 天对标号卡 53 行里 42 行(79.2%)因此渲成 `—`(全历史 73/85)。
    #: ⚠️ 宽松档 `_has_pan` 仍在用,但它只决定**要不要开页读描述**(见 `douyin_peer_max_enrich`)。
    #: ⚠️ `分享/合集/全集/资源` **连宽松档都不算** —— 实测它们全是营销套话
    #: (`#干货分享`、`策略塔防小游戏合集`),会把纯游戏推广号全放进来。
    #: 想看全部作品(包括纯游戏推广)时改成 false。
    douyin_peer_require_pan: bool = True
    #: 每轮最多为几条**新作品**打开视频页去读描述里的网盘凭据(0 = 不读)。
    #: 主页卡片只有标题、没有描述 ⇒ 不读这一步,`require_pan` 会把所有作品判成"不带网盘"。
    #: 只对新作品开页(通常 0~3 条),所以 8 的上限很宽松。
    douyin_peer_max_enrich: int = 8
    #: **没读到描述的作品最多等几天**(2026-11-05)。0 = 不等(读不到就当没有网盘)。
    #: 起因:准入按"在推网盘"判之后,若把"页面没打开"也当成"没网盘",那些真正带盘的
    #: 会被静默丢掉(它的凭据恰好只在描述里)。所以没读到的留到下轮再读;
    #: 但**必须有上限**,否则"页面永远打不开"会变成新的静默积压。
    douyin_peer_defer_days: int = 3
    #: **只推最近 N 小时内发布的作品**(2026-11-09 用户:「有用户反映好多都是老资源,
    #: 想要一天内的资源能否做到」)。0 = 不限。
    #: ⚠️ 判据是**权威发布时间**(`publish_at`,来自 `/aweme/v1/web/aweme/post/` 的
    #: `create_time`),**不是** `first_seen_at` —— 后者是"我们第一次扫到",
    #: 主页上一条 3 个月前的旧作品首次被扫到照样算"刚发现",那正是老资源的来源。
    #: ⚠️ 被裁掉的会**打戳记成已处理**(与 `no_pan` 同一处置),否则每轮重捞、永远补推。
    #: ★★ **24 → 72**(2026-11-25 用户口径「**近三天的都可以推送监控**`)。
    #: 依据(近 14 天 `douyin_peer_works` 实测,只算**有权威发布时间**的作品):
    #:   · 24h 窗口:可推 **1** 条(其中带口令 1 条)
    #:   · 48h 窗口:可推 6 条(带口令 2)
    #:   · **72h 窗口:可推 9 条(带口令 2)**
    #:   · 168h 窗口:可推 20 条(带口令 3)
    #: 24h 档几乎是空转的(14 天只放行 1 条),而它挡掉的不是噪音、是**刚从别处
    #: 转过来的老资源** —— 与线索线同一条教训。3 天仍是"新的"语义,不是开门。
    #: ⚠️ 与 `douyin_leads_push_fresh_days` **独立**:那条是推送侧、这条是扫描侧,
    #: 两者默认都 3 天,但不要合并成一个开关(扫描侧被裁的会**打戳判死**,
    #: 放宽一次就再也补不回来;推送侧裁掉的只是这轮不推)。
    douyin_peer_fresh_hours: int = 72
    #: **取不到发布时间**的作品推不推(默认推)。很多作品拿不到 `create_time`
    #: (号被限、作品被删、接口只回部分字段),拿"不知道"当"老"会把整条链堵死。
    #: 想严格只看一天内、宁缺毋滥时改成 false。
    douyin_peer_fresh_allow_unknown: bool = True
    # ---- 对标号池的**自动生长**(2026-11-25)----
    #: 用户口径:「**对标号只是暂时的,我们要能主动发现新的,而不是只靠对标号**」。
    #: 做法:**不加新抓取、纯读库扩池** —— 线索表里那些反复发带盘作品的作者,
    #: 就是已经被验证过的"同行号",把它们的 sec_uid 直接补进对标号池。
    #: 与 `douyin_peer_paused`(人工停用)互补:人工池是种子,这条链让它长。
    #: 关掉后 `grow_pool_from_leads` 直接返回,对既有扫描零影响。
    douyin_peer_grow_enabled: bool = True
    #: 生长只看**最近 N 天**的线索。太老的线索对应的号可能已转型/已封,
    #: 而且我们真正想要的是"现在还在发"的号。
    douyin_peer_grow_days: int = 14
    #: 同一位作者在窗口内至少有这么多条**带盘**线索才入池。
    #: 1 条可能是搬运/转发/偶发,2 条才算"这个号在持续推盘"。
    #: 实测(近 7 天带盘线索 200 个作者):≥2 次的干净作者 16 个,≥3 次的 6 个 ——
    #: 设 3 会让第一轮几乎不动,设 2 是"能长起来又不淹没"的档。
    douyin_peer_grow_min_leads: int = 2
    #: 每轮**最多新增几个号**。扫描成本是线性的(每号一页),一次灌进去会把单轮
    #: 时长顶爆、也难看出是哪个号带来的变化 ⇒ 小步长跑,每轮都会再长。
    douyin_peer_grow_max_new: int = 3
    #: ---- **第二生长源:按线索作者开视频页拿 sec_uid**(2026-12-02)----
    #: 为什么要它:第一生长源(`grow_pool_from_leads`)在生产里**跑了 240 轮、新增 0 个号**
    #: —— 它认 `DouyinLead.author_uid`,而那张表 2352 行 **100% 为空**(`.env` 里
    #: `DOUYIN_LEADS_USE_PROTOCOL=false` ⇒ 生产走 CDP,`uid` 字段装的是视频 id,被
    #: `_sec_uid_of` 正确地滤空)。判据没错,是这条路**根本不产这个字段**。
    #: 新路:线索作者名 → 该作者的**一支视频** → 视频页 JSON-LD 拿作者 sec_uid
    #: → 拿**真名**校验(对不上就不猜)→ 入池(`hit_keyword="线索作者·视频页"`)
    #: 并回填线索表 `author_uid`。
    douyin_peer_probe_enabled: bool = True
    #: 每轮最多开几个视频页(默认 3 = 3 个不同作者各试一次)。
    #: ⚠️ 这是**额外**的开页量:原有扫描每轮开 `douyin_peer_max_accounts`(6)个主页。
    #: 实测候选面(近 14 天 ≥2 条带盘线索的**干净名**作者)65 个 ⇒ 3/轮约 3 天轮完一遍。
    #: 失败冷却 7 天(见 `_PROBE_RETRY_FAIL_H`),所以"转一圈"不会立刻又从头转。
    douyin_peer_probe_max_per_round: int = 3
    #: **自动清退**:入池满 N 天且扫得到作品却**带盘产出为 0** 的号,置 `paused`。
    #: 0 = 只长不清。起因为体检发现 9/13 个带盘 0 的号一直占着每轮的扫描位。
    #: ⚠️ 三个条件缺一不可(见 `grow_pool_from_leads`):一个作品都没扫到的
    #: **不清退** —— 那是"打不开",不是"不发",清掉就再也看不见了。
    douyin_peer_retire_after_days: int = 7
    # **发布时间下限**(2026-10-06 用户口径:「**2026年10月份之前的不要再保存进来了**」)。
    # 起因:抖音上的网盘推广帖**高度重复** —— 一条 8 月的老帖会被反复推,照样"刚被发现",
    # 于是"每天搬 8 条"搬回来的大半是**已有的老资源**(实测一轮 8 条里 5 条命中三盘互通)。
    # 留空 = 不过滤。⚠️ **没有发布时间的也不存** —— 判不了就宁可不收,
    # 但**会打日志报数**(绝不静默丢,那是本仓最忌讳的)。
    douyin_leads_min_publish_date: str = "2026-10-01"
    #: **只收最近 N 天的帖子**(2026-10-29,用户口径「监控的内容我们需要新鲜度,太老旧的不需要」)。
    #: 与 `douyin_leads_min_publish_date` 取**更严的那个** —— 那个是"历史积压别进来"的一次性门槛,
    #: 这个是**持续的新鲜度窗口**。推广帖的价值随天数掉得很快;0 = 只按日期下限,不加窗口。
    #: 实测:游戏名 + 「下载」能搜到带口令的帖,但都是 2025-10 / 2026-07 的 —— 有窗口才挡得住。
    douyin_leads_max_age_days: int = 7
    #: ★★ **推送侧的 3 天窗口**(2026-11-25 用户口径「**近三天的都可以推送监控**」)。
    #: 与上面那个 `douyin_leads_max_age_days` **不是同一个闸**,分工必须分清:
    #:   · `douyin_leads_max_age_days`(7 天)= **采集闸**:>7 天的帖根本不入库 ⇒
    #:     放宽它 = 库里多一批老线索,可搬面变大(实测产出主体是 7-30 天存量);
    #:   · 本项(3 天)= **推送闸**:库照收,但**只把 3 天内的发给客户**。
    #: ⇒ 这次只收紧推送、**不动采集** —— 用户要的是"推什么",不是"收什么"。
    #: `0` = 回落到 `push_fresh_days`(默认 7 天,与其它板块同口径),**不是关闸**。
    #:
    #: ★ **代价是实测过的,不是估算**(近 14 天 467 条有发布时间的线索,
    #: 年龄按「发现时刻 − 发布时刻」算):
    #:   · ≤1 天 139 条、1-3 天 152 条 ⇒ **3 天窗口留 296/467 = 63.4%**
    #:   · 3-7 天 88 条、>7 天 83 条 ⇒ 7 天窗口留 384/467 = 82.2%
    #: 砍掉的是 **36.6%**,不是先前担心的 95%(那个数是拿"发布距今"当年龄算的,
    #: 混进了"帖老但我们刚发现" 与 "帖老且早就发现" 两种 —— 判据错了一档)。
    #: ⚠️ 若客户反馈"老资源又回来了",先看这里;若反馈"好资源变少了",也是先看这里。
    douyin_leads_push_fresh_days: int = 3
    # **通用**发布/投稿时间下限(2026-10-06):抖音与 B站对标号**共用同一条口径** ——
    # 用户口径是「2026年10月份之前的不要再保存进来了」,那就该**所有内容源**都按它筛,
    # 而不是只筛抖音(只筛一条链 = 老资源从另一条链照样进来)。
    content_min_publish_date: str = "2026-10-01"
    # ---- 评论区「在求什么」监控(2026-10-30,用户口径:只看名字、不落网盘)----
    #: 总开关。关掉后定时作业直接返回,不消耗抖音额度。
    demand_watch_enabled: bool = True
    #: 素材视频**优先**取自我们自己的线索(`douyin_leads`)与对标号作品 ——
    #: 它们本身就是"这一类"的推广视频,评论区才会有人求。
    #: 这里只列**近 N 天**的素材。
    demand_source_days: int = 7
    #: **补充**用的搜索种子词(**留空 = 不搜**)。
    #: ⚠️ 2026-10-30 实测:`吃瓜`/`大瓜` 在抖音先命中大众八卦,**评论区抽出来的是
    #: 「8折外卖」「姓龙比较适合」**—— 真需求,但不是这一类。所以默认留空,
    #: 只有当库里近 N 天没有素材时才值得填几个**具体的名字**去搜。
    demand_seed_words: str = ""
    #: 每轮**只搜几个**参考作品名(轮换)。抖音连发会进「空成功」限流(~35 分钟自愈),
    #: 所以 9 个名字不是一次打完,而是每轮 3 个、轮着来。
    demand_seeds_per_round: int = 3
    #: ★ **今天新冒出来的热点占几个视频名额**(2026-11-08 用户:「每次都会有新的热点出来
    #: 你需要总结这些规律来完成监控和预测」)。
    #: 词的来源是 `hot_cycle.board_words()`:**热点宝 1 小时搜索榜全榜,不带任何关键词**。
    #: ⚠️ 不能靠已知名字扩展 —— 用户 2026-11-08 纠正「**热点事件名称是没有关联性的,
    #: 每一个都是独立的事件**」,种子族只能找到同一事件的不同说法。
    #: 判据 = 序列点数 ≤5(刚上榜几小时)且末值 ≥20 万,见 `doc/热点规律与监控-2026-11-09.md`。
    #: ⚠️ 这些词**只用来扫评论找名字**,不进 `douyin_leads` 的口令链 ——
    #: 实测 7 个爆发词共 93 条搜索结果,**带网盘链 0 条**。
    #: ⚠️ 设 0 就关掉这条路。
    #: ★ **2026-11-12 从 2 降到 1(数据决策)**:实测近 3 天 128 条扫描视频里
    #: **0 条**来自 hot 词(名字恒 0 的根因:新闻/剧情解说的评论区是围观,不是求资源);
    #: 2 个名额 × 3 页评论的额度全是白烧。留 1 条当观察线——探针词现在**同时**
    #: 喂 `douyin_leads` 搜索(`douyin_leads_probe_words`),那条路才是《口令》
    #: 能命中的形态。
    demand_hot_videos: int = 1
    #: ★ **形态词探针**(2026-11-10):用「后续/回应/通报/事件…」这类**事件语法壳子**
    #: 去查热点宝全量词库,发现**榜单盲区里的新事件**。
    #: 为什么需要它:实测「只忍五次」类热点近 1 小时 16 万量,而 3001 榜第 50 名分数线
    #: 是 217 万(差 13 倍)、翻到第 60 页也找不到 ⇒ 榜单是**策展式**的,新事件进不去。
    #: 但 `hot_search(keyword='直播')` 定向查询走的是**全量词库**,能捞到它。
    #: 关掉就退回原来的「1 小时榜全榜」那条路(`hot_cycle.board_words`)。
    hot_carrier_enabled: bool = True
    #: 形态词命中的词,序列点数**小于**它才算"新起的事件"(满 24 点是常青词)。
    hot_carrier_full_points: int = 23
    #: 形态词命中的词,峰值低于它就不交(实测 ≥15 万有 117 个,<1 万只有 10 个)。
    hot_carrier_min_peak: int = 150_000
    #: 每轮最多交几个**归并后的事件**(一个事件通常有 3~7 种说法)。
    hot_carrier_top_n: int = 5
    #: 「同一事件的不同说法」归并阈值(二元组 Jaccard)。实测校准见 `hot_cycle`。
    hot_carrier_merge_jaccard: float = 0.3
    #: `hot_word_seen` 里多少天没再出现的词可以清掉(这张表会一直变大)。
    hot_word_keep_days: int = 14
    #: 素材视频至少要有的评论数(评论太少,「求」信号没有统计意义)。
    demand_min_comments: int = 20
    #: 每轮最多扫几个视频(每个视频还要翻评论页,额度按它线性增长)。
    demand_max_videos: int = 4
    #: 每个视频翻几页评论(20 条/页)。
    #: ⚠️ 默认从 2 调到 **3**:用户给的样本第 3 页才出现密集的 `1`
    #: (前 2 页 39 条只有 2 个 1、重复率 10%;第 3 页起 59 条里有 6 个 1、重复率 36%)。
    demand_comment_pages: int = 3
    #: 够格推送的门槛:至少被「求」到几次。
    demand_min_hits: int = 2
    #: ★ **「扣1」跟帖门槛**(用户口径「判断是根据作品里面的**求和1**来判断火爆程度」):
    #: 一条视频被「扣1」到这么多次,它的资源名就够格上卡(即使没人直接"求")。
    demand_min_ones: int = 20
    #: ★ **评论区「念名字」门槛**(2026-11-06):有些视频观众根本不"求" ——
    #: 他们是在**议论这个人**(实测 `水子哥`×9 / `甜甜`×8 / `林予曦`×5),
    #: 这类恰恰是大瓜本身(某人塌方)。评论里念到这么多次才推。
    #: ⚠️ 设 6 不设 3:重复 3 次的常常还是短语(`好可爱`),6 次以上才像真名。
    demand_min_mention: int = 6
    #: ★ **公众号事件名的跨作者门槛**(2026-11-17):`X与Y` 形态的事件名,
    #: 至少要有这么多个**不同作者**写过才算"在传的瓜"。
    #: ⚠️ **只能调高,不能调成 1** —— 单作者的事件名就是"某一篇的标题",
    #: 拿它去搜只是白烧一次搜索额度;代码里已 `max(2, ...)` 兜住下限。
    wechat_event_min_authors: int = 2
    #: 同一个名字两次推送的冷却(小时)。作业 4 小时一轮,不加冷却就是一天推 6 次。
    demand_push_cooldown_hours: int = 48
    #: ★★ **素材视频的"内容发布时间"闸**(2026-11-24,用户「有的大瓜已经是很久之前的了」)。
    #: 判据是**作品发布时间**(`publish_at` / 抖音雪花 id 高位),**不是**我们抓到它的时刻 ——
    #: `found_at`/`first_seen_at` 只是"第一次扫到",三年前的老视频首次被扫到照样算"新"。
    #: 实测(近 7 天素材):`douyin_peer_works` 831 条里 **707 条发布超过 30 天**,
    #: 全被当素材喂进评论扫描;`douyin_leads` 309 条里 152 条超过 7 天。
    #: 默认 **7 天**,与仓里已有的新鲜度口径(`push_fresh_days` / `douyin_leads_max_age_days`
    #: / `demand_source_days`)对齐 —— 实测这道闸会拦掉 7 天窗口里 1090 条素材中的 830 条,
    #: 留下 260 条(够 6 轮/天用);要更严可调到 3(与 `demand_latest_days` 一致,
    #: 但实测只剩 70 条,素材会开始重复扫)。
    #: 设 0 = 关掉这道闸(退回旧行为,不推荐)。
    demand_max_age_days: int = 7
    #: ★ **来源不同,宽松度也不同**:对标号作品/线索都是**我们主动捞回来的存量**,
    #: 里面老货极多(见上);而种子词搜索/同款作者作品本来就是"当下"的。
    #: 这一项给**存量素材**(`douyin_leads`/`douyin_peer_works`)单独的窗口:
    #: 默认等于 `demand_max_age_days`,但可单独放宽(比如线索池更新慢时)。
    #: 设 0 = 该项回落到 `demand_max_age_days`(不是关闸)。
    demand_source_max_age_days: int = 0
    #: ★ **判不了发布时间的素材要不要放行**(默认 **False** = 不放行)。
    #: `freshness_gate` 那条链默认放行,是因为那些源真的不给时间;而抖音这条链**几乎总能判**:
    #: 协议搜索/作者作品都带 `create_time`,库里两列都有 `publish_at`,兜底还有
    #: **雪花 id 高位**(`int(aweme_id) >> 32`,实测 400 条样本中位误差 1 秒)。
    #: ⇒ 判不了就是"这条来路不明",宁可不扫,也别让它绕过闸门。
    #: ⚠️ 拦下多少条**必须写进运行记录**(`无时间N`),否则闸门失效与"没旧货"长得一样。
    demand_age_allow_unknown: bool = False
    #: ★ **近 N 天扫过的视频不再重复扫**(2026-11-24 实测):近 7 天 114 行扫描只覆盖
    #: **82 个视频**,**28% 是重复**,单个视频最多**跨 7 天被扫 7 次**(`金智秀flower`
    #: 那条三年前的老视频;按评论数降序取素材 + 不排除已扫 ⇒ 每轮都选中同一批)。
    #: 台账 `demand_scans` 就是现成的记录,不需要新表。设 0 = 关(退回旧行为)。
    #: ⚠️ **候选全部是近 N 天扫过的时会回填**(按发布新→旧),不让去重把素材池饿死;
    #: 回填/跳过各多少条都写进运行记录(`已扫N`/`回填N`)。
    demand_skip_scanned_days: int = 3
    #: ★★ **给库内素材保底名额**(2026-11-24 实测):名额分配是
    #: `①种子搜索 + ①b同款作者` 先填、`②线索`/`③对标号` 排在后面 ——
    #: 而 `①b` 会把 `lib_need` 填满 ⇒ **②③ 永远拿 0 个名额**。
    #: 生产数据:历史 263 行抖音扫描里 **260 行来自搜索/热点**,`douyin_leads` 只 3 行、
    #: `douyin_peer_works` **0 行** —— 库内近 7 天有 **240 条**新鲜素材(发布 ≤7 天)、
    #: 一条都没被扫过。而搜索来的 113 条里只有 12 条带书名号(作品名形状),
    #: 库内素材是推广号发的视频,评论区天然是"求资源"场景 ⇒ 后者价值高得多。
    #: 这一项 = **留给库内素材(线索/对标号)的名额数**,从搜索/作者那两步扣。
    #: 默认 2(线索 1 + 对标号 1);设 0 = 不保底(退回旧行为)。
    demand_lib_reserve: int = 2
    #: ★★ **名字的"最后被见到"闸**(2026-11-24,同一族第二个漏洞)。
    #: `demand_names.last_seen_at` = 这个名字最后一次出现在评论里的时刻。原来只管
    #: `last_pushed_at` 冷却(48h),于是**凉透的名字**照样反复推:实测 `七夕`(11-04 最后一次
    #: 被见到)在 **11-24 12:50** 还在推、`有人`(11-03)11-24 08:51、`有偿`(11-03)11-23 04:51。
    #: 默认 **3 天**:一个名字三天没再被人提起,就不是"当下在求的"了。设 0 = 关。
    demand_name_max_age_days: int = 3
    #: ★★ **同一个瓜最多占几个名字名额**(2026-11-25,用户「大瓜还是不能单纯的依赖名字,
    #: 因为大瓜要追求新鲜度肯定就是未知的名字」)。实测:`狗爹`(提74)/`小桃`(37)/
    #: `狗爹小桃`(11)/`换狗爹`(10)/`狗爹身材`(9)/`困困狗`(10) —— **六个名字全来自
    #: 同一条视频**;不合并的话一张卡里全是同一件事的六种叫法。
    #: 默认 **2**:一条视频里通常就一两个主角。设 1 = 每个瓜只留最热的名字(最狠的去重)。
    demand_name_per_event: int = 2
    # ---- 「最新的大瓜」:顺参考作品找同款账号,拿他们最近的作品(2026-10-30)----
    #: ★ **「求1型」判据**(用户「特点就是评论区都在发求和1」):
    #: (整条 `1` 的条数 + 带求语气的评论数) / 已拉评论数 ≥ 这个比例,就认它是这类视频。
    #: ⚠️ 默认从 0.2 调到 **0.1**:用户给的样本(范小勤那条)实算只有 **12%**,
    #: 按 0.2 会被漏掉。
    demand_request_density: float = 0.1
    #: ★ **第二个信号:满屏重复短句**(同一条样本里 `刚看完`×8、`冰露`×5、`1`×6)。
    #: 重复率 ≥ 这个值且评论 ≥10 也算这一类 —— 引流/刷的典型形状。
    #: ⚠️ 定 **0.25**(不是 0.3):用户那条样本实算重复率 **0.30**,卡在 0.3 上下的抖动
    #: 会让它时灵时不灵;留 5 个百分点余量。
    demand_repeat_ratio: float = 0.25
    #: 同一板块的「最新大瓜」两次推送之间的去重窗口(走 `push_ledger`,单位小时)。
    demand_latest_enabled: bool = True
    #: 只看最近几天的作品(再老就不叫"最新"了)。
    demand_latest_days: int = 3
    #: 每个种子词最多顺着几个作者拉主页(每个作者 = 1 次请求)。
    demand_latest_authors: int = 3
    #: 一张卡最多列几条。
    demand_latest_limit: int = 15
    # ---- 顺着参考作品**发现新名字**(2026-10-30)----
    demand_expand_enabled: bool = True
    #: 一个名字要在同款作者的**几条不同作品**里出现才算候选(1 条太容易是描述词)。
    demand_expand_min: int = 2
    #: 一张卡最多几个新名字。
    demand_expand_limit: int = 10
    # ---- 数据回传管理群(2026-10-30 用户:「先收集数据发到管理群,再根据数据改策略」)----
    demand_digest_enabled: bool = True
    #: 汇总窗口(小时)。
    demand_digest_hours: int = 24
    #: 每天几点发。⚠️ 放在 `douyin_leads`/`demand_watch` 之后,数据才齐。
    #: ⚠️ **21:20 → 21:21**(2026-11-18):`:20` 与 `douyin_peer`(`20 */3`)撞在同一分钟 ——
    #: 两条都是 DB 写方,`test_job_stagger` 的「定点作业不挤在同一分钟」当场红。
    #: 这对撞在 11-18 之前就已存在(用 HEAD 工作区复跑确认过),不是新作业引入的。
    # 2026-12-15 再错开事件归并的 :21。
    demand_digest_cron: str = "22 21 * * *"
    # ---- 小红书(2026-10-30,用户「小红书上的热点大瓜应该更好监控」)----
    #: 开关。⚠️ 它要求**人**开着那个 CDP 浏览器(`python tools/xhs_cdp.py launch`)并登录过;
    #: 不可达时本轮自动跳过,不会自己拉起浏览器(脚本拉起会让 `navigator.webdriver=True`)。
    demand_xhs_enabled: bool = True
    #: 每轮搜几个参考作品名(小红书风控更狠,默认只 2 个)。
    demand_xhs_seeds_per_round: int = 2
    #: ★ **小红书自己的种子词**。实测(2026-10-30):抖音那套参考作品名在小红书几乎
    #: 没有"求/1"信号(评论 26~35 条、求 0~1);而 `吃瓜群` 一轮命中 2/2 篇,
    #: 两篇都挂着**群聊入口**(用户:「小红书大多都会有加入群聊」)。留空则回落通用种子。
    demand_xhs_seed_words: str = "吃瓜群,吃瓜,加群"
    #: 每个词最多开几篇笔记读评论。
    #: ⚠️ 默认 **5**(不是 2):实测小红书单篇评论常常只有几条(用户给的「小马云」那条只有 **4 条**),
    #: 扫太少篇根本凑不出样本。
    demand_xhs_notes_per_seed: int = 5
    #: 单篇评论少于这么多条**只记不判** —— 样本太小时"密度"是噪音。
    demand_xhs_min_comments: int = 8
    #: ★★ **小红书笔记的发布时间闸**(2026-11-24,与抖音那条同一族问题)。
    #: 此前 `search_notes` **根本没取发布时间** ⇒ 三年前的老帖照样被扫、被推。
    #: 现在从 `noteCard.time`(毫秒)/`lastUpdateTime` 取,判不了就计数显形。
    #: 默认 **3 天**,与 `demand_max_age_days` 对齐;设 0 = 关闸。
    demand_xhs_max_age_days: int = 3
    #: 一张卡最多放几个名字。
    demand_push_limit: int = 10
    #: 执行时刻。⚠️ 与 `douyin_leads`(`:10 */4`)错开 40 分钟 ——
    #: 两者都用抖音登录态与额度,撞在一起只会让两边都更容易被限。
    demand_watch_cron: str = "50 */4 * * *"
    quark_kouling_enabled: bool = True
    # ⚠️ **放 30 分,避开整点**(2026-10-07):公众号监听跑 04/08/14/20 **整点**,
    # 而夸克口令一轮要在模拟器上 `force-stop/start` **8 次、约 2.7 分钟** ——
    # 两条链既**抢同一台模拟器**,又**抢 SQLite 写锁**(单写者)。
    # 原来 `0 */2` 正好撞那 4 个点;改到 30 分后全天不再撞。
    quark_kouling_cron: str = "31 */2 * * *"
    # ★ **夸克链成果回传**(2026-10-14):夸克口令链在**远程**跑(hotspot 侧,要签名服务),
    # 而抖音卡片在**本机**生成 ⇒ 远程搬成的链要**回传**本地,否则卡片上那批夸克口令永远
    # 显示"没有链"(实测远程 236 条已搬成 vs 本地只看得到 64 条)。
    # 错开 10 分钟跑在远程那一轮(`31 */2`)之后;只读远程、只写本地 `douyin_leads.our_url/moved_at`。
    quark_link_pull_cron: str = "41 */2 * * *"
    # ⚠️ **一条口令最多试几次**(2026-10-07 由"一次"放宽到两次)。
    # 依据:失败是**偶发**的 —— 同一个口令出现过"一次成一次败",而且 9 条失败里只有 4 条
    # 带《》/迅雷标记(所以"失败都是迅雷型"这个解释**数据不支持**)。
    # ⚠️ 证据只有 n=2 组,**不够硬**;这同时是一次**实验**:运行记录会报"重试成功 X 条" ——
    #    X > 0 就证伪了"失败即永久",X ≈ 0 就说明失败确实由形态决定,该改回去。
    # 代价:每条失败多烧 15~20 秒模拟器时间。
    quark_kouling_max_tries: int = 2
    # ⚠️ **雷电模拟器单实例独占** —— 一轮跑着别的轮次进不来,所以间隔要够宽。
    # 吞吐算过:一条 15–20 秒,`8 条/轮 × 12 轮/天` ≈ **96 条/天**(一轮约 2.5 分钟),
    # 而实测抖音上夸克口令帖的**日供给只有几条到十几条** ⇒ 8 已远超供给,
    # 多出的产能专门用来**清存量待办**;再调大只是在同一批存量上多烧时间。
    quark_kouling_per_run: int = 8
    # ---- 夸克口令的**纯协议**路径(2026-10-10)----
    # 背景:聚安全签名已在本机跑通(unidbg **常驻服务**),于是"口令 → 分享码"**不必再驱动模拟器**:
    #   本机算 sign → 直接 POST `utoken2.quark.cn/utoken/v2/parse` → 拿 pwd_id → 走已有转存链。
    # 为什么**不删** UI 那条路:① 两条路互为对照;② 签名机是**手工启动**的进程,没起时要能自动退回 UI
    #   (退回**不静默** —— 失败原因会如实落进 `DouyinLead.last_error`)。
    quark_kouling_proto: bool = True
    #: **UI 兜底开关(2026-10-10,默认关)** —— 用户口径「关掉夸克依赖模拟器这条路」。
    #: 关掉之后,纯协议没解出来的口令就**如实失败**(原因落 `DouyinLead.last_error`),
    #: **不再为它去开/占用雷电模拟器**(`_ui_fallback_available()` 现在**两个条件都要满足**:
    #: 本开关为真 **且** 本实例是 `wechat` 侧 —— 远程本来就没有模拟器)。
    #: ⚠️ 关它**不等于删掉那条路**(代码与备注都留着,`quark_kouling_proto` 关掉时仍可作对照);
    #: 代价:签名服务没起、或某个口令纯协议解不出时,这一条就**没有第二次机会**。
    #: 依据:纯协议已在本机跑通(常驻签名服务),而 UI 兜底要求模拟器**常驻 2.2 GB**。
    quark_kouling_ui_fallback: bool = False
    #: 签名机端点。⚠️ 令牌**只放 `.env`**(`QUARK_SIGN_TOKEN`);留空 ⇒ 纯协议判失败并回落 UI。
    quark_sign_host: str = "127.0.0.1"
    quark_sign_port: int = 29341
    quark_sign_token: str = ""
    # 模拟器常开是这条链的前提;不开时它只会一路失败并记 failed(不静默)
    # 贴吧源(2026-10-03 加,**实测是主源**):同样一批资源词,贴吧 16 条里 **9 条带盘链(56%)**,
    # 知乎加限定词后也才 17.8%,且贴吧全是百度网盘、内容集中在影视剧集(对口赛道)。
    # 代价:走 MediaCrawler(一次浏览器 ≈32s,**需要先登录过一次**,见 tools/tieba_login.py)。
    pan_discovery_tieba: bool = True
    # 微博源(2026-10-05 新增):实测**质量最好**的盘链源 —— 微博有"资源铺"账号
    # (#小说资源铺# 等超话),帖子里直接挂盘链;「资源 合集」实测去重 18 条(百度14/夸克3/迅雷1)。
    pan_discovery_weibo: bool = True
    # ⚠️ **知乎上"裸词"搜不到盘链**(2026-10-03 实测,同账号同时段对照):
    #     兰香如故→0 / 霸王茶姬杯贴→0 / 鞠婧祎→0 / 苏超→0;而同一批词**补上限定词**后:
    #     兰香如故 全集 网盘→1 / 教程 资料 网盘→2 / 四级真题 网盘→4 / PS教程 全套 网盘→6。
    #   命中率 0% → 17.8%。原因:知乎的盘链回答集中在**资料/合集**类问题,裸剧名搜到的全是剧情讨论。
    #   所以给每个动态词自动补下面的后缀。
    pan_discovery_suffix: str = " 网盘"
    # 可选的**资料型词表**(逗号分隔,**优先于动态词**)—— 按你的赛道填,实测这类词命中率最高。
    # 留空则只用「动态词 + 后缀」。示例(可直接抄):四级真题 网盘,考研资料 合集 网盘,PS教程 全套 网盘
    pan_discovery_terms: str = ""
    # ---- 跨平台资源热度(2026-10-02)见 app/services/resource_presence.py ----
    # 用户口径:"小红书可以只抓取资源名称,网盘链接从资源库匹配,别的也照这个模式"——
    # 绕开"平台上没有链"的死结:平台上有没有链不重要,只要**有人在做同一个资源**,库里就有链。
    presence_enabled: bool = True
    # **每天** 09:00(2026-10-03 用户口径:"小红书也每天定时跑一次"、"快手也每天")。
    # 原先每周一次是怕"每平台各开一次浏览器"太费;实测小红书单关键词约 277s(它逐条拉笔记
    # 详情),两个平台 × 3 个资源名 ≈ 20~30 分钟,每天一轮可接受。
    # ⚠️ **这条作业只跑"走浏览器"的平台**(小红书/快手/贴吧)——B站有自己的快作业,
    # 见 `presence_bili_cron`。每天两轮(2026-10-07:原来一轮,加密到两轮;
    # 再密就要付"每轮各开一次浏览器"的代价,不值)。
    # ⚠️ **2026-10-07 从每天 2 轮加到 6 轮**(用户口径「尽量每天都多加几轮」)。
    # 依据是**实测的单轮耗时**:4 个平台 × 8 个资源名 ≈ **18~20 分钟**
    # (18:2x 起、18:42:52 记完),离 4 小时的空档还很远 ⇒ 加得起。
    # ⚠️ 3 个"走浏览器"的平台每轮各开一次浏览器,加密的代价是**风控暴露面**;
    #    小红书刚因"会话被判需安全验证"整条挂过(见 `xhs_page_source`),
    #    恢复工具是 `python tools/xhs_pass_verify.py`。若它又开始频繁要验证,退回 4 轮。
    presence_cron: str = "10 1,5,9,13,17,21 * * *"
    # **快手专用作业**(2026-12-11):它只有 MediaCrawler 一条路(必须真浏览器 + 登录态),
    # 云端实测拿不到(无签名 GraphQL `result:2`、其余端点 SSL 握手超时、签名要页面 JS)
    # ⇒ 按用户口径放回**本机**(`wechat` 侧)。与 `presence_cron` **同时段、错开 25 分钟**:
    # 同节奏(每天 6 轮)但不与本机其它 MediaCrawler 作业抢浏览器/`base_config.py`。
    # ⚠️ 单机部署(`all`/`both`)下 `presence_tick` 本来就带 kuaishou ⇒ 本作业返回 0,不重复开浏览器。
    presence_ks_cron: str = "35 1,5,9,13,17,21 * * *"
    # **走 API 的平台(B站 + 微博)的快节奏作业**:它们都走公开接口、不开浏览器、无风控。
    # 用户口径「小红书/B站/贴吧能否跟抖音一样两小时一轮」—— 只有"不开浏览器"的承受得起。
    # ⚠️ 名字里的 `bili` 是历史:2026-10-07 微博改成纯协议后也进了这条快车道。
    # 真正贵的是走浏览器的三个(小红书/快手/贴吧),它们按 `presence_cron`。
    presence_bili_cron: str = "25 */2 * * *"
    # 跨平台共振榜(2026-10-07 用户口径「每天推一次」):同一份资源在几个平台被几个号在推。
    # 放 10:40 而不是 10:30 —— 10:30 是「多平台热榜速览」的时刻(**远程实例发**),
    # 两张卡会同时落进「多平台监控」群。本仓的口径是「**不要堆在一个时间点推送**」
    # (见 `push_timeline.PUSH_KINDS` 的错峰表),所以错开 10 分钟。
    # 10:40 也仍然在 09:00 的跨平台采集之后 —— 榜里能带上今天新采到的命中。
    cross_resonance_cron: str = "40 10 * * *"
    # 跨链先后台账(2026-10-07):「抖音最先、然后公众号、微博的大瓜更快」这个假设的验证。
    # ⚠️ 它**只在周一一轮** —— 这份台账要的是"样本攒够"(每份资源需要 2 条链都看到过),
    # 每天推只会把同一批数据反复念。10:15 避开 09:34 链路体检 / 10:40 跨平台共振榜。
    chain_ordering_cron: str = "15 10 * * 1"
    # 探哪些平台(逗号分隔)。
    # · 贴吧 2026-10-03 实测可用(38 秒 10 条,「《平凡的世界》全集百度网盘」这类影视推广)。
    # · **B站走公开 API,不开浏览器**(wbi 签名本地可算、匿名即可):实测搜「网盘资源」
    #   20 条标题就是「【原版】火影忍者720集网盘资源」—— 而 MediaCrawler 抓 B站 起不来
    #   (`Chromium distribution 'chrome' is not found`),所以给它单开一条 API 路。
    # ⚠️ 微博(2026-10-07 加):它原来**只跑热榜**(全站热搜),没有"按资源名搜盘"——
    # 用户口径「微博不是也是搜索关键词盘资源推送为什么我没有看到」,查实是**配置里就没有它**
    # (resource_presence 本身支持 weibo,MediaCrawler 也有 wb 平台)。
    # ⚠️ 它是**走浏览器**的平台(要扫码登录、每轮开一次 Edge)⇒ 跟小红书/贴吧同节奏(每天两轮),
    # 不进 B站那条每 2 小时的快作业。
    presence_platforms: str = "xiaohongshu,kuaishou,tieba,bilibili,weibo"
    # 每轮探几个资源名。⚠️ **这是覆盖面真正的瓶颈**,不是 cron 频率:
    # 资源库有 600+ 条盘链,而每轮只探 3 个 ≈ 0.5%。
    # 加大它**不增加浏览器启动次数**(MediaCrawler 一次会话吃整个词表),
    # 加密 cron 才是每次都要重开浏览器 —— 所以先加宽、再考虑加密。
    # 2026-10-07:3 → 8。
    presence_names: int = 8
    # **贴吧纯协议:每轮最多取多少个帖子的首楼全文**(每个一次请求,2026-10-08)。
    #
    # 为什么必须封顶:`search_global` 给的摘要是**截断的**,盘链只存在**首楼全文**里
    # (实测摘要在链接前就断),所以每条候选要多花一次请求去取首楼。而命中率接近 100%
    # ⇒ **取多少条基本就等于拿到多少条链**,这个数字直接决定产量。
    # 30 是照对照取的:浏览器那条路一个词 89 条里出 16 条链;纯协议取 20~30 个首楼
    # 就能到同一量级,而**总耗时还是秒级**(浏览器那条要 60 秒)。
    tieba_detail_limit: int = 30
    # **贴吧采集走纯协议**(2026-10-08)。设 False = 回退到 MediaCrawler(浏览器),
    # 不用改代码就能回滚。
    # 为什么换(A/B 实跑,同一个词「网盘资源」):纯协议 **19 条带盘链 / 12 秒**,
    # 浏览器 **16 条 / 60 秒** —— 链更多、快 5 倍,而且**不再需要登录档案**(匿名即可)。
    # ⚠️ 失败会**自动回落浏览器并记日志**,所以打开它不会比之前更差
    # (2026-10-08 之前每一次都开浏览器)。
    tieba_prefer_protocol: bool = True
    # 匹配上但**还没有我方链**的资源,每轮自动转存几个(2026-10-04 用户口径:
    # "配上了就自动转存 + 推我们的链")。⚠️ 转存是**网络写操作**且**占盘**,
    # 一轮开几十个会把盘顶满(迅雷那边刚因空间不足整批停过),所以给上限。
    # 设 0 = 不自动转存(退回旧行为:只附库里已有的链)。
    presence_transfer_limit: int = 3
    # ---- 过期转存清理(2026-10-03 用户口径)----
    # "可以定期清理久远资源,如果**一个星期内没有人再发了**就可以删除了" —— 见
    # `app/services/xunlei_cleanup.py`(判据:转存时间 / 群分享 / 线索 / 发现链 取最新那个)。
    # ⚠️ **默认关**:删盘难逆,先让人看过清单(`GET /api/xunlei/cleanup/plan`)再开。
    # ⚠️ 它**解决不了"盘快满"**:实测本流水线在盘里只有 ~0.9TB,配额 24TB 的大头在别处。
    xunlei_cleanup_enabled: bool = False
    #: 2026-10-20 用户口径:「3 天内如果没人再发这个资源就可以删除了」。
    #: ⚠️ 只删**匹配到监控源**的文件夹(见 `xunlei_cleanup.plan` 的 `monitored`)。
    xunlei_cleanup_days: int = 3                        # 闲置超过这么多天视为过期
    xunlei_cleanup_max_per_run: int = 20                # 单轮最多移入回收站几个(接口无批量)
    xunlei_cleanup_cron: str = "34 3 * * *"             # 每天 03:34，避开整点和半点
    # ---- 同名去重(2026-10-04,用户:"里面我发现一些重名的文件你去删除吧" + "做成定时作业")----
    # 迅雷转存同名时会自动加 `(1)`/`(2)`,同一份资源就躺了好几份。
    # ⚠️ **与上面的 `xunlei_cleanup` 默认值**相反**:那个**默认关**(删盘难逆,先让人看清单),
    # 这个**默认开** —— 因为它**只删"内容可证明完全相同"的副本**(逐个进文件夹比子项名+大小),
    # 而且走**移入回收站**(可恢复),风险不是一个量级。用户也明确要求它按时跑。
    xunlei_dedupe_enabled: bool = True
    xunlei_dedupe_max_per_run: int = 30                 # 单轮最多移入回收站几个(接口无批量)
    #: ⚠️ **周日 04:50 → 04:53**(2026-11-18):`:50` 与 `demand_watch`(`50 */4`)撞在同一分钟。
    #: 04:5x 那段本来就挤(48/49/51/52 全空,50 恰好是 `demand_watch` 的),53 实测空闲。
    xunlei_dedupe_cron: str = "53 4 * * 0"
    # ⚠️ 排定的这轮跑的是 `app.services.pan_dedupe`(2026-10-07 换的,用户口径「B 自动删就可以」)。
    # 换的原因:原来排的 `xunlei_cleanup.dedupe_duplicates`(只删"内容可证明完全相同"的)
    # **从来没删掉过任何东西** —— 10-04 跑过一次,找到 4 组、判定"不完全相同"、删 0。
    # 而能真正找出重复的是这一套(实测一次 13 组 / 14 个整包 / 67 GiB)。
    # ⚠️ 两套的"留哪份"规则不同,同时跑会互相删掉对方那份 ⇒ 旧的**不再排定**。
    xunlei_dedupe_depth: int = 3          # 扫到第几层(3 层够覆盖 /最全文件 与 /资源✨/X开头游戏)
    xunlei_dedupe_max_per_run: int = 30   # **单轮删除上限**:一次删太多难复核,余下下周继续
    #: ★ **扫描 API 预算**(2026-10-19):默认 800 次调用只够扫 ~1235 个目录;
    #: 盘长到 2581 个目录后**每周都撞预算** ⇒ `complete=False` ⇒ 护栏「没扫完不删」
    #: 每周生效、去重**空转**。`.env` 设 `XUNLEI_DEDUPE_BUDGET=4000`。
    #: ⚠️ 它与 `scripts/` 里那个 `PAN_DEDUPE_BUDGET` 环境变量是**同一个旋钮**:
    #: 排定作业用本配置,离线脚本用环境变量,两处都别写成第三个默认值。
    xunlei_dedupe_budget: int = 800

    # ---- 三盘的**自动**去重 / 清理(2026-10-10,用户口径「做第二档,严格规定好边界」)----
    # 边界全文见 `app/services/pan_auto_clean.py` 的头注(7 条,每条都对着一个踩过的坑)。
    # 一句话:**夸克 + 迅雷真删(进回收站,可捞回)**,**百度只报告**(它没有回收站,删了不可逆)。
    #
    # ⚠️ **默认关**:自动删盘这种能力不该在"新部署"上默认生效 ——
    #    与 `xunlei_cleanup_enabled` 同一姿态,要开请显式写进 `.env`。
    pan_auto_clean_enabled: bool = False
    #: **头几轮只看数字**:开着的状态下先把删除换成 dry-run,确认"计划几条/扫了几个家"
    #: 都对得上再关掉。默认开 = 装上就是安全的。
    pan_auto_clean_dry_run: bool = True
    pan_auto_clean_cron: str = "20 4 * * *"        # 每天 04:20(避开 03:34 清理、04:53 周去重)
    #: **两个盘共用的单轮删除硬上限**。撞上限就停、留给下一轮(每轮都在跑,会收敛)。
    pan_auto_clean_max_deletes: int = 30
    #: 夸克清理的**扫描调用预算**(2026-10-31)。2500 次扫不完 38 个家(实测:扫 19 个
    #: 就用满 2500 ⇒ `pan_auto_clean` 连续多轮「没扫完 ⇒ 拒绝删」,等于清理从没真正跑过)。
    #: ⚠️ 原来这个旋钮只读 `os.environ`,而本项目配置全在 `.env`(pydantic 读,不进 environ)
    #: ⇒ 在 `.env` 里写它**不生效**。现在走 settings,改这里或 `.env` 都行。
    quark_cleanup_budget: int = 6000
    #: 迅雷/网盘**整包去重扫描**的调用预算(2026-10-31 同 `quark_cleanup_budget` 的理由:
    #: 原来只读 `os.environ`,在 `.env` 里写不生效)。
    pan_dedupe_budget: int = 800
    #: 夸克去重的**范围**(家的名字前缀里的 MMDD,如 "10" 只清 10 月)。**留空 = 所有家**。
    #: ⚠️ 这个值会**每一轮写进运行记录** —— 2026-10-10 那次"报告 102 个、执行删了 7735 个"
    #: 就是报告与执行的范围不一致(一个 10 月、一个全部月份)。范围必须看得见。
    pan_auto_clean_quark_month: str = ""
    #: ★★★ **夸克扫描快照的 TTL(小时)** —— 它必须**大于作业间隔**,否则"多轮收敛"永远收敛不了。
    #:
    #: 2026-10-15 实测(用户问「夸克去重是否做到位」时查出来的):`quark_dup_cache` 的设计是
    #: 「**一轮跑不完就把扫完的家落盘,下轮接着扫**」,而它的 TTL 是**写死的 8 小时**,
    #: 作业却是**每天 04:20** 一轮 ⇒ **每一轮开始时上一轮的快照都早已过期**
    #: ⇒ 每轮都从零重扫同样那批家、在同一处撞预算、留下**同样几个**家没扫
    #: ⇒ `complete=False` ⇒ 护栏 4「没扫完就拒绝删」**天天生效**。
    #: 运行记录里那三天**一字不差**的 `已扫19个家,还差9个` 就是这个形状
    #: (10-12 / 10-13 / 10-14 三轮完全相同 —— 一个设计成"会收敛"的循环,数字却纹丝不动)。
    #:
    #: ⚠️ 取 **48h** 的理由:作业间隔 24h,留下"**跳过一天也还能复用**"的余量
    #: (2026-10-15 那轮就因为服务停着 04:00~10:xx 而**整个没跑**)。
    #: ⚠️ 这条不是**唯一**的安全层:删除永远**进回收站**(可捞回),且
    #: **删过东西的家立刻作废**(`drop_homes`)。TTL 放宽的是"窗口",不是"兜底"。
    pan_auto_clean_quark_ttl_hours: float = 48.0
    #: ★★★ **夸克删重复时是否进回收站**(2026-11-20 事故后新增,默认 True 保持不变)。
    #:
    #: 事故现场:夸克1 的配额 86 TiB **一直**是 `ratio=1.0000`,而去重作业每天「成功删 8 个」——
    #: 因为 `apply_plan` 把 `to_recycle=True` **硬编码**了,删只是挪进回收站。
    #: 实测该回收站积到 **56,893 条 ≈ 29.1 GiB 可见 / 外推约 53 TiB**(占配额 62%),
    #: 而 `move_deep_recycle_at` = 回收时间 + 40 天 ⇒ **回收站不会自己腾空间**。
    #: ⇒ 想靠去重真正解决容量,必须让删除**彻底删**;但那不可恢复,所以做成开关,
    #: 由人显式打开,且只在「我方分享链没引用它」时才允许(`keep_shared` 那层照旧先跑)。
    #:
    #: ⚠️ 默认 **True**(= 保持旧行为「进回收站」)。打开为 False 前请先确认:
    #: 回收站里没有还想捞回的东西,且 `quark_dup.protected_fids()` 能拉全。
    pan_auto_clean_quark_to_recycle: bool = True
    pan_auto_clean_xunlei_days: int = 3            # 迅雷:闲置超过这么多天的转存视为过期(用户 2026-10-20 定 3 天)
    pan_auto_clean_baidu_report: bool = True       # 百度只报告(永不自动删)
    #: 百度**跨目录重复**识别的扫描根(2026-10-16)。空 = 用 `baidu_dup.DEFAULT_ROOT`
    #: (`/redian百度转存`,即 `BaiduPanClient.transfer_and_share` 的默认落点)。
    #: ⚠️ 百度**删了捞不回来**(没有回收站)⇒ 这一档**只识别 + 落清单**,不删。
    pan_auto_clean_baidu_root: str = ""
    #: ★★ **百度重复的删除开关**(2026-10-16)。**默认关** —— 用户口径是「先做识别 + 清单,
    #: 看过再决定要不要开」。⚠️⚠️ **百度没有回收站,这一步不可逆**:开之前请先看
    #: `data/pan_dedupe_baidu.json` 那份清单(首轮实测 186 组 / 多出 1398 份 / 106.40 GiB)。
    #: 开了之后:只删**重复的那几份**(`keep` 那份永不删)、排除宣传简介、共用
    #: `pan_auto_clean_max_deletes` 那个硬上限,并把删了几份/省了多少写进 `runs.detail`。
    pan_auto_clean_baidu_delete: bool = False
    #: 百度去重**清单的落盘路径**(2026-10-19):原来写死 `data/pan_dedupe_baidu.json`,
    #: 而 `tests/test_baidu_dup.py` 会调用真实的 `report_baidu` ⇒ **跑一次测试就把生产
    #: 清单覆盖成造出来的 `dup0.apk`**(10-18 23:40 实测发生)。测试现在传临时路径,
    #: 这里保留可配置是为了让"清单放哪"只有一个出处。
    pan_auto_clean_baidu_report_path: str = "data/pan_dedupe_baidu.json"
    # ---- 保留期清理(2026-10-20,用户口径「3 天内没人再发就可以删」)----
    # ⚠️ **只删匹配到监控源的文件**(公众号/抖音/群/公开平台),未匹配的永不删。
    # 夸克/迅雷走回收站;百度默认只报告(无回收站,删了不可逆)。
    pan_retention_enabled: bool = False          # 默认关,`.env` 显式打开
    pan_retention_days: int = 3
    pan_retention_dry_run: bool = True           # 先看计划,确认后再关
    pan_retention_max_per_run: int = 50          # 单轮删除上限(夸克/百度各自)
    #: 我方分享链 `first_fid` 指向的条目不删(删了 = 已发链接立刻失效)。
    #: ⚠️ 只对夸克能精确映射到盘内 fid;百度分享链无法反查路径,靠 `baidu_delete` 开关把关。
    pan_retention_keep_shared: bool = True
    pan_retention_quark_enabled: bool = True
    pan_retention_baidu_enabled: bool = True
    pan_retention_baidu_delete: bool = False     # 百度无回收站 ⇒ 默认只报告
    pan_retention_cron: str = "45 4 * * *"       # 04:45(避开 04:40 的 keyword_article;在 04:20 清理之后)
    # ---- 我方自有分享登记(2026-10-20)----
    #: 每天拉一次**每个夸克账号自己创建过的分享**(share/mypage/detail),按 `pwd_id`
    #: 登记。推送前用它判「这条链是不是我们发出去的」—— 多账号也成立(表是并集)。
    #: ⚠️ 不按资源名判:同名资源满街都是,会把别人的链误判成我们的(静默少推)。
    pan_owned_shares_enabled: bool = True
    #: 04:15 —— 在 04:20 清理之前;避开 :10(抖音线索每 4h 的定点)、
    #: 04:40 keyword_article / 04:45 retention。首次全量实测 5152 条 / 2 个账号 / 约 2 分钟,之后增量通常 1 页。
    pan_owned_shares_cron: str = "15 4 * * *"
    #: ★ **网盘链路自检**(2026-10-19,用户口径「增加一道自检功能」):每天检查
    #: 清理/去重作业是否真跑、有没有静默空转、盘是否快满、资源库复用是否生效、
    #: 百度清单是否被污染。**只读**,不碰盘、不发转存请求;异常才推管理群。
    pan_self_check_enabled: bool = True
    #: ⚠️ **05:45,不是 05:10**(2026-10-19):05:10 是 `resource_presence` 的定点
    #: (它要开三个浏览器,占用分钟级),两件事挤在同一分钟会被 `test_job_stagger` 拦下,
    #: 而且真撞上就是 DB 写锁 + 浏览器争抢。05:45 在清理(04:20)、周去重(04:50)、
    #: 资源存在性(05:10)之后,又避开 weread_refresh(05:50)。
    pan_self_check_cron: str = "45 5 * * *"
    #: 资源库复用率统计窗口(天):近 N 天「复用已有链」/「成功搬链」的占比。
    pan_self_check_reuse_days: int = 7
    #: **资源库净增长**的统计窗口(天,2026-11-24)。与 `reuse_days` 分开一个旋钮:
    #: 复用率是**比例**,样本多点少点都稳;净增长要**扣掉死链**,窗口越短噪声越大
    #: (标定读数:近 7 天净增 68/129 = 53%,近 14 天 417/506 = 82%)。
    #: ⚠️ 少于 `_NET_MIN_SAMPLE` 条时**只报数不下结论**,免得把「今天没活干」报成故障。
    pan_self_check_growth_days: int = 7
    #: **链接体检**(2026-10-16):抽样探活我方分享链 + 判"货不对版/空分享"。
    #: 样本故意小(默认每来源 6 条 ≈ 30 次探活)—— 这是**日常盯趋势**;
    #: 全量排查手动跑 `python scripts/link_audit.py --n 50`(见 `doc/链接体检.md`)。
    link_audit_cron: str = "11 6 * * *"
    link_audit_per_source: int = 6
    link_audit_alert: bool = True            # 有坏链就推管理群(链腐是每天在发生的)
    #: **小红书 CDP 路**(2026-10-16 用户拍板「接 CDP 路」+「每轮 1~2 词」)。
    #: CDP 路 = 脚本 `connect_over_cdp` 接管**真人开着的那个浏览器**(实测
    #: `navigator.webdriver=False`),比 Playwright 自己开的"脚本形状"更像人。
    #: ⚠️ **窗口没开时自动回落页面路**,不是失败(`xhs_cdp_source.available()` 只问 CDP 端点)。
    #: ⚠️ `xhs_max_keywords` 代码默认 **2** 是保守值;`.env` 里按用户口径设成 **8**
    #: (2026-10-16)。**实测有害的是协议路请求与压测连发,不是「页面路/CDP 路搜 8 个词」**
    #: ⇒ 这个闸门留着是**为了能一行退回去**:出现「要重新登录」/`300011`/连续空结果就调回 2。
    xhs_max_keywords: int = 2
    #: **协议路全部请求的最小发包间隔(秒)**(2026-12-01 用一枚会话换来的;12-14 生产复现)。
    #: 实测(同一份凭据、重登后立刻):`me`×2、`self_info`、`unread_count` 四发全 200
    #: 真数据 ⇒ **第 5 发** `user_posted` 回 `461 + 300011 Account abnormal`,
    #: 而**同一时刻浏览器里那枚 `web_session` 被销成了空**、页面退回「登录后查看搜索结果」。
    #: ⇒ 「刚铸的会话 + 连发脚本请求」被判成工具。
    #: ★ **2026-12-14 生产复现 + 默认值上调 3→20**:扫码续命(09:52)后云端第一轮
    #: `demand_watch_xhs`(12:50)= 2 发搜索 + 4 发评论 ≈ 15 秒内打完,**前 5 发全成功、
    #: 第 6 发起 461 静默空** —— 与 12-01 的「第 5 发触发」同一形状。3 秒挡不住这种
    #: 「多个调用点串起来的短促连发」;20 秒(人手两次搜索的自然间隔量级)同一轮只多花
    #: ~2 分钟(4 小时一轮的作业完全无感)。**0 = 关掉**(只在明确知道自己在压测时用 ——
    #: 那不是"去掉一个多余限制",是"去掉账号的护栏",见 `stress-test-costs-the-account`)。
    xhs_request_gap_s: float = 20.0
    #: **同行作品群**(2026-10-16 用户新建):抖音/微博**监控到的同行作品**发这两个新群。
    #: ⚠️ 与 `feishu_webhook_douhot` / `feishu_webhook_weibo` **分开**是必须的 ——
    #:   那两个 section 不只给内容卡用,**`alert_service` 的采集失败告警也走它们**
    #:   ⇒ 直接改值会把**运维告警挪进客户群**。这里是**内容专用**出口。
    #: 留空 = 回落原来那个 section 的群(旧行为)。
    feishu_webhook_douyin_peer: str = ""     # 抖音·同行作品
    feishu_webhook_weibo_peer: str = ""      # 微博·同行资料

    # ---- 拉新周录提醒(2026-10-03)----
    # `pan_recruit_weekly` 是**转化回路唯一的真值入口**,但至今 0 行 —— 入口(接口/前端)早就有,
    # 缺的只是"有人去录"。每周一提醒一次;**录了就不提醒**(没录才推),免得变成噪音。
    # 只推**管理员群**(内部待办 → 不回落客户群)。
    recruit_reminder_enabled: bool = True
    recruit_reminder_cron: str = "40 9 * * 1"           # 每周一 09:40(周报 16:30 之前,先录后复盘)
    # ---- 跨实例健康可见(2026-10-03)----
    # 背景:本机(wechat)与远程(hotspot)**数据库各自独立**,微博/抖音/百度热榜归远程跑,
    # 本机只知道它们"数据停在某天",分不清是**远端整机挂了**还是**那些源本身没更新**。
    # ① `peer_health_url`:对端基址 —— 本机填远程地址,用对端**已有的公开 `/healthz`** 探活
    #    (不新增暴露面)。留空则本机不探、显示"未配置"。
    peer_health_url: str = ""
    # ② 远端每天推一张**板块健康卡**到管理员群(零配置、零暴露面);远端整机挂了这张卡就断,
    #    "该来没来"本身就是信号。作业角色 hotspot → 只在远端跑,本机不重复推。
    health_push_enabled: bool = True
    health_push_cron: str = "23 9 * * *"
    # ③ 磁盘水位守卫(2026-10-03 全项目审查补):磁盘写满 → **整站 502**(写不进库、写不进日志),
    #    而水位是**逐渐**涨上来的,远在崩溃之前就有征兆 —— 这是最典型"本可以预警却没预警"的故障。
    #    每天查一次,超 `disk_warn_ratio` 推**管理员群**(运维信息,按 2026-10-01 受众分流口径);
    #    `disk_crit_ratio` 只决定措辞级别(🔴严重/🟠偏高),不改变是否推送。
    #    告警去重靠 `notify_incident` 的冷却门(标题里**不含数字**,否则每天比值都变、冷却形同虚设)。
    disk_guard_enabled: bool = True
    disk_guard_cron: str = "45 9 * * *"      # 与 health_push(09:23) 错开,别挤在一起
    disk_warn_ratio: float = 0.85
    disk_crit_ratio: float = 0.95
    # ---- 出口 IP 变化自检(2026-10-20,用户出差/换网络)----
    # 每 15 分钟记录一次公网出口 IP;变化时推管理员群,并附上近 N 小时各链失败摘要。
    # ⚠️ 时间点故意错开 0/30 网格(xunlei_group 占 7/27/47、各定点作业占 0/30),
    #    避免和重活挤在同一分钟(本仓的 `test_job_stagger` 会拦)。
    network_guard_enabled: bool = True
    network_guard_cron: str = "13,28,43,58 * * * *"
    network_guard_ip_urls: str = "https://api.ipify.org,https://ifconfig.me/ip"
    network_guard_failure_window_hours: int = 2
    #: 同一小时内反复换 IP(酒店 Wi-Fi ↔ 热点)时,只推第一条,避免刷屏;
    #: 变化本身仍会写进 `runs`,不会静默丢失。
    network_guard_alert_cooldown_minutes: int = 60
    feishu_secret: str = ""         # 机器人签名校验密钥(为空则不签名)
    own_account_names: str = "天一项目拆解"  # 自营号名单(逗号分隔):飞书推送一律脱敏为「内部号」,防自营身份暴露(2026-09-29)
    #: ★ 2026-10-20 用户口径:「以后我们发公众号的网盘资源不要推送进飞书」。
    #: 判定(任一命中):本轮有新转存链 / 历史 `my_pan_urls` 有真实我方链 /
    #: 作者在自营号名单且文章带盘链。命中 ⇒ 盖 `pushed_at`(不再补推)但**不发飞书**。
    #: 置 False 可回退到"照常推"。
    wechat_push_skip_own_pan: bool = True
    #: ★ **"我们的资源"怎么判**(2026-11-04 订正):
    #: 用户原话是「**我们发**公众号的网盘资源不要推送」—— 说的是**自营号发的**。
    #: 而实现里还带了"本轮刚转存过 / 历史 `my_pan_urls` 有我方链"这两条 ⇒ 只要**我们转过**
    #: 就等于"我们的"，于是随着转存量变大，**90% 的文章被吞**（实测 11-03 20:14 一轮跳过
    #: **156 篇**、只推 10 篇；用户报「公众号不如以前」的真因）。
    #: `author` = 只按**自营号名单**判（默认）；`any` = 旧口径（转过就算我们的）。
    wechat_skip_own_mode: str = "author"
    feishu_hot_rank_jump: int = 3          # 排名跳升 ≥ 该名次即实时推送
    feishu_hot_ratio: float = 0.30         # 分值环比涨幅 ≥ 该比例即实时推送
    #: ★ **闲鱼实时卡的触发口径**(2026-11-18)。
    #: 实测近 7 天:`feishu_alerts` 里按秒聚合的闲鱼卡 **每天 36~54 张** ——
    #: 采集是 30 分钟一轮,而几乎每轮都有 7~26 个"新上架"商品 ⇒ 每轮一张卡。
    #: 用户当前阶段的口径是「**能监控到精准的才是首要目标**」,而闲鱼的精准信号
    #: 是**想要数跳升**(有人在抢),不是"又上架了一个"。
    #:  · `all`  = 旧行为(新增即推);
    #:  · `jump` = 只推「想要数较昨日 ≥ `feishu_xianyu_want_jump_ratio`」与排名跳升。
    #: ⚠️ 不实时推的新商品**没有丢**:它们仍在 `xianyu_items` 里,日报(08:30
    #: `_section_lines`)每天照常给出该板块 TOP;这是**写在配置里的取舍**,
    #: 与"静默失败"的区别就在这里 —— 想恢复旧行为把这项改成 `all` 即可。
    feishu_xianyu_realtime: str = "jump"
    feishu_xianyu_want_jump_ratio: float = 0.5   # 想要数较基线快照涨幅 ≥ 该比例即实时推
    #: 基线 = 该商品**最近一次更早的日快照**,窗口不超过该天数。
    #: ⚠️ 不是"固定昨日":商品入池日期各不相同,新上架的没有昨日行,用固定昨日会把
    #: 它们全判成"算不出涨幅"而漏掉(这正是 2026-11-19 起实时卡归零的直接原因之一)。
    feishu_xianyu_want_baseline_days: int = 3
    #: 想要数的**绝对增量**下限(与 ratio 是「与」关系,两个都满足才推)。
    #: 小基数上 +50% 可能只涨 1 个(1→2),纯比例会放进大量噪声;5 为近 14 天回放标定值。
    feishu_xianyu_want_min_delta: int = 5
    feishu_burst_min_confidence: str = "高"  # 实时推送"预测爆发"所需最低置信度(高/中/低);中低置信只进日报与洞察、不实时推,减少噪音
    feishu_alert_cooldown_hours: int = 6   # 同一话题实时推送冷却(小时),防刷屏
    # 抖音热点宝走代理池:部分服务器 IP 会被抖音风控(直接返回 502 nginx),
    # 开这个后 douhot 采集走 PROXY_EXTRACT_URL 提取的住宅代理。生产服务器建议开启。
    douhot_use_proxy: bool = False

    # ---- 服务 ----
    app_port: int = 8080

    # ---- 多租户平台 ----
    # 主机名必须与 docker-compose.yml 的服务名一致(mysql)。曾误写为 `@db:3306`,
    # compose 里因显式注入 DATABASE_URL 而没暴露;一旦漏传该变量就会连向不存在的
    # 主机 `db`,表现为所有接口 OperationalError(注册/登录全 500)且极难定位。
    database_url: str = "mysql+pymysql://redu:redu@mysql:3306/redu?charset=utf8mb4"
    # 按进程统计有界池；0 分别关闭占用率与连接归还时的长持有告警。
    db_pool_warn_percent: int = Field(default=80, ge=0, le=100)
    db_pool_hold_warn_ms: int = Field(default=30_000, ge=0)
    db_slow_sql_ms: int = Field(default=500, ge=0)  # 游标执行耗时，0 不安装慢 SQL 监听器。
    jwt_secret: str = ""            # 生产必须设置强随机密钥
    jwt_expire_minutes: int = 10080  # 登录有效期(分钟,默认 7 天;勿按秒填——604800 会变成 420 天)
    cookie_encrypt_key: str = ""    # Cookie 加密密钥(Fernet);为空则用 jwt_secret 派生
    admin_email: str = ""           # 注册时若邮箱匹配(逗号分隔)则自动设为 admin
    public_base_url: str = "http://localhost:8080"  # 站点对外地址(重置链接等)

    @property
    def notify_to_list(self) -> list[str]:
        """将逗号分隔的收件人字符串转为列表,并去掉空项。"""
        return [addr.strip() for addr in self.notify_to.split(",") if addr.strip()]


@lru_cache
def get_settings() -> Settings:
    """返回单例 Settings 实例。"""
    return Settings()
