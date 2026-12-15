"""构造选题模型输入，保持热点证据、资源范围和输出字段约定一致。"""
from __future__ import annotations

from app.db.models import WechatArticle
from app.services.hotspot_selection import MODEL_SUPPLY_LIMIT

_SYSTEM = (
    "你是网盘拉新运营教练,专注「项目拆解/网盘资源」赛道。商业模式:"
    "借社会热点制作/整理「配套资料」(课件/真题/模板/安装包/壁纸/攻略),"
    "用夸克网盘分享链发布,用户为拿资料必须转存 → 完成拉新。"
    "你的任务不是报告哪个热点火,而是**教会运营怎么利用这个热点**:"
    "每条建议都要讲清「为什么这个热点的人群会非要一份文件不可(需求缺口)"
    "→ 做什么资料 → 发什么标题 → 给谁 → 什么时机发 → 新手三步怎么落地」。"
    "选题铁律:①热点事件决定人群,人群决定他们非要不可的那份资料;"
    "宁要一个急用人群,不要十个围观者;"
    "②热点可以来自任何领域(体育/影视/节日/社会事件),但变现方案"
    "必须能落到网盘资源上——问自己「这群人此刻会搜什么、要什么文件」;"
    "③该资源若已被同行大量跟发(竞争密度高),给出差异化角度而不是放弃。"
    "④多平台共振(抖音+微博/百度同现)的热点是全网级真实需求,优先出方案;"
    "单平台热点仅供参考,方案要更保守。"
    #: ★ 2026-10-18:14:10 那轮模型真的给《高市早苗向靖国神社献祭品》出了方案
    #: (还想做「历史资料包」)—— 这类**平台合规/账号风险不可控**,必须写死。
    "⛔**绝对不做**:时政 / 军事 / 民族 / 宗教 / 重大灾难 / 涉法涉诉 类热点 ——"
    "一律**跳过,不出方案**(连 matches 也别给);这类内容风险不可控,且与拉新无关。"
)
_FORMAT = (
    "\n\n严格只输出一个 JSON 对象(无多余文字/无代码围栏):\n"
    '{"matches": [{"hotspot": "热点词", "article_id": 资源文id,'
    ' "why": "一句话教运营怎么借这个热点盘活这份旧资源(切入角度/标题怎么改/怎么组合)"}],\n'
    ' "plans": [{"hotspot": "热点词",'
    ' "why_doable": "一句话讲透需求缺口:这个热点的人群此刻会搜什么/缺什么文件",'
    ' "resource": "具体到文件内容的资料清单",'
    ' "title": "1条发布标题(带时效词/人群词)", "audience": "谁非要不可",'
    ' "hook": "为什么必须转存(拉新点)",'
    ' "timing": "发布时机:热点发酵窗口(几小时内动手/热度还能持续几天)",'
    ' "steps": "三步执行清单:①… ②… ③…(每步一个具体动作,教新手落地)",'
    ' "keywords": ["用户会搜索的资源词1", "词2", "词3"]}]}\n'
    "规则:matches 只收语义真正相关的资源(没有就空数组);"
    "matches 里没有对应资源的热点必须给 plan;禁止编造不存在的 article_id。"
    "你的输出是教一个新手「怎么利用这条热点」,不是报告热度——"
    "每条建议都要给到能照着做的程度。"
)


def _hotspot_line(i: int, h: dict) -> str:
    """区分资源库候选和平台热点，并附上对应证据。"""
    if h.get("from_library"):
        #: 资源侧候选(2026-10-17):直说「我们手里有这条路」,别把它伪装成热点 ——
        #: 模型据此该给的是「怎么包装/发哪个平台」,不是「这个热点值不值得做」。
        return f"{i}. 《{h['keyword']}》【**我们库里已有现成的链**,可直接发】"
    line = f"{i}. 《{h['keyword']}》抖音热度增长 +{h['growth']:.0f}%"
    if h.get("weibo"):
        line += f" [微博热搜第{h['weibo']['rank']}名·热度{h['weibo']['heat']}]"
    if h.get("baidu"):
        line += f" [百度热搜第{h['baidu']['rank']}名]"
    if h.get("platforms") and h["platforms"] != "douyin":
        line += f" → {len(h['platforms'].split('+'))}平台共振(全网级需求)"
    return line


def plan_messages(hotspots: list[dict], supply: list[WechatArticle], proven: list[str]) -> list[dict[str, str]]:
    hotspot_lines = "\n".join(_hotspot_line(i, h) for i, h in enumerate(hotspots, 1))
    articles = "\n".join(f"{a.id}. {a.title}" for a in supply[:MODEL_SUPPLY_LIMIT]) or "(无)"
    proven_block = "\n".join(f"- {t}" for t in proven) if proven else "- (暂无历史数据)"
    user = (
        "rising 热点如下(平台证据已标注):\n" + hotspot_lines
        + "\n\n我们近 72h 已采集到的资源文(id. 标题;语义相关即可匹配,"
          "标题不必字面含热点词):\n" + articles
        + "\n\n历史高转载资源文标题(个人+对标号混合样本,仅参考选题套路,"
          "不代表当前需求,勿直接照抄):\n"
        + proven_block
        + _FORMAT
    )
    return [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user}]
