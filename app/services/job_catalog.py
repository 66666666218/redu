"""按业务分组的调度作业。只构造任务描述，不启动调度器、不登记心跳。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from apscheduler.triggers.cron import CronTrigger

from app.services.job_cron import configured_trigger, cron_trigger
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
                configured_trigger(settings, "weread_refresh_cron")),
        # 定时选题由 push_timeline 驱动，这里只注册每日结算。
        JobSpec("suggestion_settle", "hotspot", suggestion_settlement_job,
                cron_trigger("4 22 * * *")),
        # 每四小时最多五个词，限制每天的查询总量。
        JobSpec("keyword_article", "wechat", keyword_article_all_users,
                cron_trigger("40 */4 * * *")),
        JobSpec("wechat_candidates", "wechat", candidate_discover_tick,
                configured_trigger(settings, "candidate_discover_cron")),
        # 自动收录安排在发现之后，数量限制由业务端控制。
        JobSpec("wechat_candidate_import", "wechat", candidate_import_tick,
                configured_trigger(settings, "candidate_auto_import_cron")),
        # 公众号体检面向管理员，板块日结和周结按两侧各自的推送台账生成。
        JobSpec("wechat_digest", "wechat", run_wechat_digest_all_users,
                configured_trigger(settings, "wechat_digest_cron")),
        JobSpec("board_digest_daily", "both", run_board_digest_daily,
                configured_trigger(settings, "board_digest_daily_cron")),
        JobSpec("board_digest_weekly", "both", run_board_digest_weekly,
                configured_trigger(settings, "board_digest_weekly_cron")),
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
                configured_trigger(settings, "cross_discover_cron")),
        JobSpec("douyin_leads", "hotspot", douyin_leads_tick,
                configured_trigger(settings, "douyin_leads_cron")),
        # 专轮允许空配置，禁用由作业自身判定。
        JobSpec("douyin_leads_dagua", "hotspot", douyin_leads_dagua_tick,
                configured_trigger(settings, "douyin_leads_dagua_cron", allow_blank=True)),
        JobSpec("dagua_hot", "hotspot", dagua_hot_tick,
                configured_trigger(settings, "dagua_hot_cron")),
        # 同行主页采集依赖本机浏览器，与远程的线索采集分开。
        JobSpec("douyin_peer", "wechat", douyin_peer_tick,
                configured_trigger(settings, "douyin_peer_cron")),
        # 和线索查询共用额度，默认错开。
        JobSpec("demand_watch", "hotspot", demand_watch_tick,
                configured_trigger(settings, "demand_watch_cron")),
        JobSpec("demand_digest", "hotspot", demand_digest_tick,
                configured_trigger(settings, "demand_digest_cron")),
        JobSpec("ai_calibrate", "wechat", ai_calibrate_tick,
                configured_trigger(settings, "ai_calibration_cron")),
        JobSpec("pan_discovery", "wechat", pan_discovery_tick,
                configured_trigger(settings, "pan_discovery_cron")),
        # 主采集和 B 站在热点侧，快手由本机独立运行并单独记心跳。
        JobSpec("resource_presence", "hotspot", presence_tick,
                configured_trigger(settings, "presence_cron")),
        JobSpec("resource_presence_bili", "hotspot", presence_bili_tick,
                configured_trigger(settings, "presence_bili_cron")),
        JobSpec("resource_presence_ks", "wechat", presence_ks_tick,
                configured_trigger(settings, "presence_ks_cron")),
        # 热点侧合并两端的资源证据，周录提醒归本机管理员群。
        JobSpec("cross_resonance", "hotspot", cross_resonance_tick,
                configured_trigger(settings, "cross_resonance_cron")),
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
                configured_trigger(settings, "recruit_reminder_cron")),
        # 同步与拉取都由本机发起，分别传递公众号资料和远程的热榜、事件。
        JobSpec("remote_sync", "wechat", remote_sync_tick,
                configured_trigger(settings, "remote_sync_cron")),
        JobSpec("remote_pull", "wechat", remote_pull_tick,
                configured_trigger(settings, "remote_pull_cron")),
        JobSpec("chain_report", "wechat", chain_report_tick,
                configured_trigger(settings, "chain_report_cron")),
        JobSpec("cross_section_report", "wechat", cross_section_report_tick,
                configured_trigger(settings, "cross_section_report_cron")),
        # 推手突增比较相邻窗口，爆款预警看资源首日，两种指标共用本机推送台账。
        JobSpec("push_surge", "wechat", push_surge_tick,
                configured_trigger(settings, "push_surge_cron")),
        JobSpec("promo_forecast", "wechat", promo_forecast_tick,
                configured_trigger(settings, "promo_forecast_cron")),
        JobSpec("hot_breakout", "wechat", hot_breakout_tick,
                configured_trigger(settings, "hot_breakout_cron")),
        JobSpec("hot_forecast", "wechat", hot_forecast_tick,
                configured_trigger(settings, "hot_forecast_cron")),
        # 完整预判样本在本机，远端缺少回验所需的推送台账。
        JobSpec("forecast_review", "wechat", forecast_review_tick,
                configured_trigger(settings, "forecast_review_cron")),
        JobSpec("link_audit", "wechat", link_audit_tick,
                configured_trigger(settings, "link_audit_cron")),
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
                configured_trigger(settings, "health_push_cron")),
        JobSpec("disk_guard", "both", disk_guard_tick,
                configured_trigger(settings, "disk_guard_cron")),
        JobSpec("network_guard", "both", network_guard_tick,
                configured_trigger(settings, "network_guard_cron")),
        JobSpec("xunlei_sync", "wechat", xunlei_sync_tick,
                configured_trigger(settings, "xunlei_sync_cron")),
        JobSpec("xunlei_group", "wechat", xunlei_group_tick,
                configured_trigger(settings, "xunlei_group_cron")),
        # 作业内部控制清理开关与演练模式。按有效期清理和按内容去重分开运行。
        JobSpec("xunlei_cleanup", "wechat", xunlei_cleanup_tick,
                configured_trigger(settings, "xunlei_cleanup_cron")),
        JobSpec("xunlei_dedupe", "wechat", xunlei_dedupe_tick,
                configured_trigger(settings, "xunlei_dedupe_cron")),
        JobSpec("pan_auto_clean", "wechat", pan_auto_clean_tick,
                configured_trigger(settings, "pan_auto_clean_cron")),
        JobSpec("pan_retention", "wechat", pan_retention_tick,
                configured_trigger(settings, "pan_retention_cron")),
        # 网盘自检放在清理和资源检查之后，自有分享登记按账号汇总。
        JobSpec("pan_self_check", "wechat", pan_self_check_tick,
                configured_trigger(settings, "pan_self_check_cron")),
        JobSpec("pan_owned_shares", "wechat", pan_owned_shares_tick,
                configured_trigger(settings, "pan_owned_shares_cron")),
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
                configured_trigger(settings, "tg_cron")),
        # B 站投稿由本机采集，经同步交给热点侧做推荐。
        JobSpec("bili_account_scan", "wechat", bili_account_scan_tick,
                configured_trigger(settings, "bili_scan_cron")),
        # 热点侧处理口令，本机稍后拉取成果用于推送。
        JobSpec("quark_kouling", "hotspot", quark_kouling_tick,
                configured_trigger(settings, "quark_kouling_cron")),
        JobSpec("quark_link_pull", "wechat", quark_link_pull_tick,
                configured_trigger(settings, "quark_link_pull_cron")),
        # 每分钟只检查时段，具体推送类别和实例分工由 push_timeline 处理。
        JobSpec("push_timeline", "both", push_timeline_tick,
                cron_trigger("* * * * *")),
        # 跨链先后使用本机多来源台账，按周汇总。
        JobSpec("chain_ordering", "wechat", chain_ordering_tick,
                configured_trigger(settings, "chain_ordering_cron")),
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
