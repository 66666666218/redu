"""按业务分组的调度作业。只构造任务描述，不启动调度器、不登记心跳。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from apscheduler.triggers.cron import CronTrigger

from app.services.job_cron import cron_trigger
from config.settings import Settings

JobRole = Literal["both", "wechat", "hotspot"]


@dataclass(frozen=True, slots=True)
class JobSpec:
    id: str
    role: JobRole
    func: Callable[[], object]
    trigger: CronTrigger
    misfire_grace_time: int | None = None


def _digest_jobs(settings: Settings) -> list[JobSpec]:
    """公众号监听辅助、建议结算与板块汇总。"""
    from app.services.board_digest import (
        run_board_digest_daily,
        run_board_digest_weekly,
    )
    from app.services.suggestion_settlement import suggestion_settlement_job
    from app.services.wechat_digest import run_wechat_digest_all_users
    from app.services.wechat_monitor import (
        candidate_discover_tick,
        candidate_import_tick,
        keyword_article_all_users,
        weread_refresh_tick,
    )

    return [
        # 监听前续期，监听时刻由 schedule_service 的定点表维护。
        JobSpec("weread_refresh", "wechat", weread_refresh_tick,
                cron_trigger(settings.weread_refresh_cron, {"minute": 50, "hour": "*/6"})),
        # 定时选题由 push_timeline 驱动，这里只注册每日结算。
        JobSpec("suggestion_settle", "hotspot", suggestion_settlement_job,
                cron_trigger("4 22 * * *", {"minute": 4, "hour": 22})),
        # 每四小时最多五个词，限制每天的查询总量。
        JobSpec("keyword_article", "wechat", keyword_article_all_users,
                cron_trigger("40 */4 * * *", {"minute": 40})),
        JobSpec("wechat_candidates", "wechat", candidate_discover_tick,
                cron_trigger(settings.candidate_discover_cron, {"minute": 20, "hour": 8})),
        # 自动收录安排在发现之后，数量限制由业务端控制。
        JobSpec("wechat_candidate_import", "wechat", candidate_import_tick,
                cron_trigger(settings.candidate_auto_import_cron, {"minute": 30, "hour": 8})),
        # 公众号体检面向管理员，板块日结和周结按两侧各自的推送台账生成。
        JobSpec("wechat_digest", "wechat", run_wechat_digest_all_users,
                cron_trigger(settings.wechat_digest_cron, {"minute": 50, "hour": 9, "day_of_week": "mon"})),
        JobSpec("board_digest_daily", "both", run_board_digest_daily,
                cron_trigger(settings.board_digest_daily_cron, {"minute": 32, "hour": 8})),
        JobSpec("board_digest_weekly", "both", run_board_digest_weekly,
                cron_trigger(settings.board_digest_weekly_cron, {"minute": 3, "hour": 9, "day_of_week": "mon"})),
    ]


def _discovery_jobs(settings: Settings) -> list[JobSpec]:
    """跨平台发现、需求观测与资源热度。"""
    from app.services.ai_calibration import ai_calibrate_tick
    from app.services.cross_accounts import cross_account_tick
    from app.services.dagua_hot import dagua_hot_tick
    from app.services.demand_watch import demand_digest_tick, demand_watch_tick
    from app.services.douyin_leads import douyin_leads_dagua_tick, douyin_leads_tick
    from app.services.douyin_peer_scan import douyin_peer_tick
    from app.services.pan_discovery import pan_discovery_tick
    from app.services.resource_library import cross_resonance_tick
    from app.services.resource_presence import (
        presence_bili_tick,
        presence_ks_tick,
        presence_tick,
    )

    return [
        JobSpec("cross_account_discover", "wechat", cross_account_tick,
                cron_trigger(settings.cross_discover_cron, {"minute": 0, "hour": 9})),
        JobSpec("douyin_leads", "hotspot", douyin_leads_tick,
                cron_trigger(settings.douyin_leads_cron, {"minute": 0, "hour": 11})),
        # 专轮允许空配置，禁用由作业自身判定。
        JobSpec("douyin_leads_dagua", "hotspot", douyin_leads_dagua_tick,
                cron_trigger(settings.douyin_leads_dagua_cron, {"minute": 24, "hour": "9"})),
        JobSpec("dagua_hot", "hotspot", dagua_hot_tick,
                cron_trigger(settings.dagua_hot_cron, {"minute": "19,59", "hour": "*"})),
        # 同行主页采集依赖本机浏览器，与远程的线索采集分开。
        JobSpec("douyin_peer", "wechat", douyin_peer_tick,
                cron_trigger(settings.douyin_peer_cron, {"minute": 20, "hour": "*/3"})),
        # 和线索查询共用额度，默认错开。
        JobSpec("demand_watch", "hotspot", demand_watch_tick,
                cron_trigger(settings.demand_watch_cron, {"minute": 50, "hour": "*/4"})),
        JobSpec("demand_digest", "hotspot", demand_digest_tick,
                cron_trigger(settings.demand_digest_cron, {"minute": 22, "hour": 21})),
        JobSpec("ai_calibrate", "wechat", ai_calibrate_tick,
                cron_trigger(settings.ai_calibration_cron, {"minute": 11, "hour": 10, "day_of_week": "mon"})),
        JobSpec("pan_discovery", "wechat", pan_discovery_tick,
                cron_trigger(settings.pan_discovery_cron, {"minute": 30, "hour": 11})),
        # 主采集和 B 站在热点侧，快手由本机独立运行并单独记心跳。
        JobSpec("resource_presence", "hotspot", presence_tick,
                cron_trigger(settings.presence_cron, {"minute": 0, "hour": 9})),
        JobSpec("resource_presence_bili", "hotspot", presence_bili_tick,
                cron_trigger(settings.presence_bili_cron, {"minute": 0, "hour": "*/2"})),
        JobSpec("resource_presence_ks", "wechat", presence_ks_tick,
                cron_trigger(settings.presence_ks_cron, {"minute": 35, "hour": "1,5,9,13,17,21"})),
        # 热点侧合并两端的资源证据，周录提醒归本机管理员群。
        JobSpec("cross_resonance", "hotspot", cross_resonance_tick,
                cron_trigger(settings.cross_resonance_cron, {"minute": 30, "hour": 10})),
    ]


def _report_jobs(settings: Settings) -> list[JobSpec]:
    """周录、跨端同步、预警、复盘与链接审计。"""
    from app.services.chain_health import chain_report_tick
    from app.services.cross_section_report import cross_section_report_tick
    from app.services.forecast_review import forecast_review_tick
    from app.services.hot_breakout import hot_breakout_tick
    from app.services.hot_forecast import hot_forecast_tick
    from app.services.link_audit import link_audit_tick
    from app.services.promo_forecast import promo_forecast_tick
    from app.services.push_surge import push_surge_tick
    from app.services.recruit_reminder import recruit_reminder_job
    from app.services.remote_pull import remote_pull_tick
    from app.services.remote_sync import remote_sync_tick

    return [
        JobSpec("recruit_reminder", "wechat", recruit_reminder_job,
                cron_trigger(settings.recruit_reminder_cron, {"day_of_week": "mon", "minute": 40, "hour": 9})),
        # 同步与拉取都由本机发起，分别传递公众号资料和远程的热榜、事件。
        JobSpec("remote_sync", "wechat", remote_sync_tick,
                cron_trigger(settings.remote_sync_cron, {"minute": "*/30"})),
        JobSpec("remote_pull", "wechat", remote_pull_tick,
                cron_trigger(settings.remote_pull_cron, {"minute": 26})),
        JobSpec("chain_report", "wechat", chain_report_tick,
                cron_trigger(settings.chain_report_cron, {"minute": 30, "hour": 9})),
        JobSpec("cross_section_report", "wechat", cross_section_report_tick,
                cron_trigger(settings.cross_section_report_cron, {"minute": 48, "hour": 9})),
        # 推手突增比较相邻窗口，爆款预警看资源首日，两种指标共用本机推送台账。
        JobSpec("push_surge", "wechat", push_surge_tick,
                cron_trigger(settings.push_surge_cron, {"minute": 33})),
        JobSpec("promo_forecast", "wechat", promo_forecast_tick,
                cron_trigger(settings.promo_forecast_cron, {"minute": 54})),
        JobSpec("hot_breakout", "wechat", hot_breakout_tick,
                cron_trigger(settings.hot_breakout_cron, {"minute": 42})),
        JobSpec("hot_forecast", "wechat", hot_forecast_tick,
                cron_trigger(settings.hot_forecast_cron, {"minute": 49, "hour": "8,20"})),
        # 完整预判样本在本机，远端缺少回验所需的推送台账。
        JobSpec("forecast_review", "wechat", forecast_review_tick,
                cron_trigger(settings.forecast_review_cron, {"minute": 15, "hour": 9})),
        JobSpec("link_audit", "wechat", link_audit_tick,
                cron_trigger(settings.link_audit_cron, {"minute": 11, "hour": 6})),
    ]


def _maintenance_jobs(settings: Settings) -> list[JobSpec]:
    """实例健康检查和网盘治理。"""
    from app.services.disk_guard import disk_guard_tick
    from app.services.health import health_push_tick
    from app.services.network_guard import network_guard_tick
    from app.services.pan_auto_clean import auto_clean_tick as pan_auto_clean_tick
    from app.services.pan_dedupe import pan_dedupe_tick as xunlei_dedupe_tick
    from app.services.pan_owned_shares import refresh_tick as pan_owned_shares_tick
    from app.services.pan_retention import retention_tick as pan_retention_tick
    from app.services.pan_self_check import self_check_all_users as pan_self_check_tick
    from app.services.xunlei_cleanup import cleanup_tick as xunlei_cleanup_tick
    from app.services.xunlei_group import xunlei_group_tick
    from app.services.xunlei_sync import xunlei_sync_tick

    return [
        # 采集健康卡由热点侧汇总，磁盘与网络检查在各自实例执行。
        JobSpec("health_push", "hotspot", health_push_tick,
                cron_trigger(settings.health_push_cron, {"minute": 23, "hour": 9})),
        JobSpec("disk_guard", "both", disk_guard_tick,
                cron_trigger(settings.disk_guard_cron, {"minute": 40, "hour": 9})),
        JobSpec("network_guard", "both", network_guard_tick,
                cron_trigger(settings.network_guard_cron, {"minute": "13,28,43,58"})),
        JobSpec("xunlei_sync", "wechat", xunlei_sync_tick,
                cron_trigger(settings.xunlei_sync_cron, {"minute": "*/30"})),
        JobSpec("xunlei_group", "wechat", xunlei_group_tick,
                cron_trigger(settings.xunlei_group_cron, {"minute": "*/20"})),
        # 作业内部控制清理开关与演练模式。按有效期清理和按内容去重分开运行。
        JobSpec("xunlei_cleanup", "wechat", xunlei_cleanup_tick,
                cron_trigger(settings.xunlei_cleanup_cron, {"minute": 30, "hour": 3})),
        JobSpec("xunlei_dedupe", "wechat", xunlei_dedupe_tick,
                cron_trigger(settings.xunlei_dedupe_cron, {"minute": 0, "hour": 4, "day_of_week": "0"})),
        JobSpec("pan_auto_clean", "wechat", pan_auto_clean_tick,
                cron_trigger(settings.pan_auto_clean_cron, {"minute": 20, "hour": 4})),
        JobSpec("pan_retention", "wechat", pan_retention_tick,
                cron_trigger(settings.pan_retention_cron, {"minute": 45, "hour": 4})),
        # 网盘自检放在清理和资源检查之后，自有分享登记按账号汇总。
        JobSpec("pan_self_check", "wechat", pan_self_check_tick,
                cron_trigger(settings.pan_self_check_cron, {"minute": 45, "hour": 5})),
        JobSpec("pan_owned_shares", "wechat", pan_owned_shares_tick,
                cron_trigger(settings.pan_owned_shares_cron, {"minute": 15, "hour": 4})),
    ]


def _channel_jobs(settings: Settings) -> list[JobSpec]:
    """渠道采集、成果拉取、推送时段与跨链分析。"""
    from app.services.bili_account_scan import bili_account_scan_tick
    from app.services.chain_ordering import chain_ordering_tick
    from app.services.push_timeline import tick as push_timeline_tick
    from app.services.quark_kouling import quark_kouling_tick
    from app.services.quark_link_pull import quark_link_pull_tick
    from app.services.telegram_source import collect_tick as tg_collect_tick

    return [
        JobSpec("tg_collect", "both", tg_collect_tick,
                cron_trigger(settings.tg_cron, {"minute": "*/30"})),
        # B 站投稿由本机采集，经同步交给热点侧做推荐。
        JobSpec("bili_account_scan", "wechat", bili_account_scan_tick,
                cron_trigger(settings.bili_scan_cron, {"minute": 0, "hour": "*/2"})),
        # 热点侧处理口令，本机稍后拉取成果用于推送。
        JobSpec("quark_kouling", "hotspot", quark_kouling_tick,
                cron_trigger(settings.quark_kouling_cron, {"minute": 0, "hour": "*/2"})),
        JobSpec("quark_link_pull", "wechat", quark_link_pull_tick,
                cron_trigger(settings.quark_link_pull_cron, {"minute": 41, "hour": "*/2"})),
        # 每分钟只检查时段，具体推送类别和实例分工由 push_timeline 处理。
        JobSpec("push_timeline", "both", push_timeline_tick,
                cron_trigger("* * * * *", {"minute": "*"})),
        # 跨链先后使用本机多来源台账，按周汇总。
        JobSpec("chain_ordering", "wechat", chain_ordering_tick,
                cron_trigger(settings.chain_ordering_cron, {"minute": 15, "hour": 10, "day_of_week": "1"})),
    ]


def business_jobs(settings: Settings) -> list[JobSpec]:
    """保留原有注册顺序。作业处理函数延迟导入，避免应用启动时的循环依赖。"""
    return [
        *_digest_jobs(settings),
        *_discovery_jobs(settings),
        *_report_jobs(settings),
        *_maintenance_jobs(settings),
        *_channel_jobs(settings),
    ]
