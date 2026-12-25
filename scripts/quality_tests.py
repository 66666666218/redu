"""独立子进程中的必测集；不改变日常 pytest 的收集范围或生产配置。"""
from __future__ import annotations

import os
import sys
from unittest.mock import patch

import pytest

# 新增文件前先确认没有真实采集、外发、外部数据库或现场数据依赖。
_MODULES = (
    "quality_gate", "ci_workflows",
    "database_startup", "pool_monitor", "query_monitor", "sqlite_sampler",
    "db_migrate", "schema_migrations", "db_tx", "db_write_tx_watchdog",
    "dashboard_queries", "watch_history", "watch_reports", "trend_queries", "platform", "repository",
    "keyword_agent", "baidu_cross", "early_agent", "agent_learning", "agent_learning_settlement_label",
    #: 2026-12-22 补:选题 Agent 的全部回归(`_evidence_tally` 的口径、资源侧候选占位、
    #: 证据档位加权)都在这个文件里 —— 它**此前不在任何必测集**,分支烂了没人拦。
    "hotspot_agent",
    "feishu", "push_results", "push_timeline", "timeline_claim", "push_task_history", "maintenance",
    "migrations_unique", "commit_replay", "api_doc_routes", "frontend_api_contract", "frontend_build_sync",
    "sql_order_mysql", "undefined_names", "job_catalog", "schedule", "trend_analyzer", "timeline_config",
    "xianyu_market", "schedule_concurrency", "job_heartbeat", "job_liveness", "job_stagger", "job_cron",
    "job_intervals", "job_duration", "job_audit", "heartbeat_writes", "upgrade_checks", "query_plans", "admin_insights",
    "admin_dashboard", "admin_health", "admin_spa", "admin_contract", "frontend_routes", "recruit_channels",
    "security", "role_scope_single_source", "chain_runs", "chain_readership", "chain_cli",
    "push_ledger", "ledger_write", "ledger_history", "ledger_dedupe", "douyin_peer_ledger", "wechat_push_ledger",
    "ledger_digest", "board_digest", "cross_section_report", "cross_section_note",
    #: 2026-12-22 补:小红书协议路的收尾文案曾在 8 天里把「要人重登」说成
    #: 「全在冷却中」—— 那个分支原本**不在任何必测集里**才会烂成这样。
    "xhs_protocol",
    #: 2026-12-24 补:`xhs_tunnel_loop.bat` 的看门狗两天没生效(云端每轮 ProxyError)。
    #: 两个根因都是"检查让检查失效"(pgrep 自匹配、预检在幂等退出之后),
    #: 再加 Windows 上重定向失败会整条命令跳过 —— 全靠源码断言钉住。
    "tunnel_loop_guard",
    #: 2026-12-25 补:小红书"登进去了却取不到数"整整 14 天,根因全在凭据的**形状**上 ——
    #: ① `localStorage["webSsk"]` 是 `{"xhs-pc-web": "<b64>"}` 的 JSON,不是裸 base64;
    #: ② `xhs_session_*.json` 通配把哨兵的状态文件也当成会话档(0 cookie 的假候选)。
    #: 两者都**静默**,症状还都长得像"号被风控"—— 只有源码级断言拦得住。
    "xhs_browser_login", "xhs_accounts",
)
TARGETS = (
    *(f"tests/test_{name}.py" for name in _MODULES),
    "tests/test_chain_health.py::Test低频作业连续失败::test_接进了体检报告",
    "tests/test_chain_health.py::test_every_chain_declares_how_to_judge_it",
    "tests/test_chain_health.py::test_远程侧那条链_本机留着化石记录也不许按本地标准判",
    "tests/test_chain_health.py::TestPartialFailureIsNotDrowned::test_连续几轮都点名失败要判红",
    "tests/test_chain_health.py::test_无等号解析规则本身也要有守卫",
    "tests/test_chain_health.py::test_render_counts_and_names_the_red_ones",
    "tests/test_chain_health.py::test_render_without_red_omits_the_fix_line",
    "tests/test_read_num_health.py::TestCoverageIsRedWhenNearlyZero::test_侥幸漏进两篇也要判红",
    "tests/test_read_num_health.py::Test两行体检不许给互相矛盾的动作::test_窗口坏了时两行都要指向改代码",
    "tests/test_read_num_health.py::Test断供时长与自愈史::test_写出上次有读数与自愈次数",
    "tests/test_wechat_monitor.py::test_admin_health_reports_transfer_coverage",
)


class RequiredTests:
    """每个指定文件或节点都要有通过记录；浏览器缺失等跳过不能算通过。"""

    def __init__(self, targets: tuple[str, ...]) -> None:
        self.pending = set(targets)
        self.skipped = 0

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.skipped:
            self.skipped += 1

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.skipped or hasattr(report, "wasxfail"):
            self.skipped += 1
        elif report.when == "call" and report.passed:
            self.pending.discard(report.nodeid.partition("::")[0])
            self.pending.discard(report.nodeid)

    def complete(self) -> bool:
        if self.skipped or self.pending:
            print(f"必测项有跳过或预期失败：{self.skipped}，未通过的目标：{sorted(self.pending)}", file=sys.stderr)
            return False
        return True


class NetworkGuard:
    """记录并拦截 Python socket 外连，即使业务重试捕获异常也不能让回归变绿。"""

    def __init__(self) -> None:
        self.blocked: set[str] = set()

    def __call__(self, event: str, args: tuple[object, ...]) -> None:
        if event in {"socket.connect", "socket.sendto", "socket.sendmsg"}:
            address = args[1]
        elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"}:
            address = args[0]
        else:
            return
        host = address[0] if isinstance(address, tuple) else address
        # Windows asyncio 的 socketpair 使用回环连接。不要放行任意主机名解析。
        if host in (None, "127.0.0.1", "::1"):
            return
        test = os.environ.get("PYTEST_CURRENT_TEST", "收集或初始化").partition("[")[0]
        self.blocked.add(test)
        raise OSError("质量回归禁止外部网络调用，请用本地替身")


def main() -> int:
    from config.settings import Settings

    # 在测试收集、导入 app.platform 之前生效；conftest 另负责清除同名环境变量、固定内存库。
    Settings.model_config["env_file"] = None
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        os.environ.pop(key, None)
    guard = NetworkGuard()
    sys.addaudithook(guard)  # 不可卸载，仅在这个子进程内安装。
    required = RequiredTests(TARGETS)
    with patch("app.utils.disable_dead_system_proxy", return_value=False):
        result = pytest.main([
            "-p", "no:cacheprovider", "--capture=sys", "-q", "-rs", "--tb=short", "--strict-config",
            "--strict-markers", *TARGETS,
        ], plugins=[required])
    if guard.blocked:
        print(f"发现外部网络调用：{sorted(guard.blocked)}", file=sys.stderr)
        return 1
    if result != pytest.ExitCode.OK:
        return int(result)
    return 0 if required.complete() else 1


if __name__ == "__main__":
    raise SystemExit(main())
