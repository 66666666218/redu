"""用假报告和本地替身验证质量门禁不会把失败、缺测、环境污染判为成功。"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Literal
from unittest.mock import Mock

import pytest

from scripts import check_quality as gate
from scripts import quality_tests as suite


@pytest.mark.parametrize("counts", [(0, 0, 0), (3, 1, 0), (2, 0, 1), (2, 0, 0)])
def test_node_summary_requires_actual_passes(counts: tuple[int, int, int]) -> None:
    tests, skipped, todo = counts
    tap = (f"# tests {tests}\n# pass {tests - skipped - todo}\n# fail 0\n# cancelled 0\n"
           f"# skipped {skipped}\n# todo {todo}\n")
    if tests and not skipped and not todo:
        gate._check_node_summary(tap)
    else:
        with pytest.raises(RuntimeError):
            gate._check_node_summary(tap)


def test_no_node_suite_is_not_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "FRONTEND", tmp_path)
    with pytest.raises(RuntimeError, match="未找到"):
        gate._frontend()


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.CalledProcessError(2, ["ruff"]),
                                   subprocess.TimeoutExpired(["ruff"], 1)])
def test_failed_stage_stops_later_commands(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    run = Mock(side_effect=error)
    monkeypatch.setattr(gate.subprocess, "run", run)
    assert gate.main() != 0
    run.assert_called_once()
    assert run.call_args.kwargs["check"] and run.call_args.kwargs["timeout"] > 0


def test_gate_order_and_build_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "FRONTEND", tmp_path)
    for name in ("tests/nested/sample.test.mjs", "node_modules/eslint/package.json", "node_modules/vite/package.json"):
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.touch()
    run = Mock(return_value="# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n")
    monkeypatch.setattr(gate, "_run", run)
    monkeypatch.setattr(gate, "_tool", lambda name: name)
    assert gate.main() == 0
    commands = [call.args[1] for call in run.call_args_list]
    assert "--isolated" in commands[0] and "ruff" in commands[0]
    assert commands[1][-2:] == ["run", "lint"]
    assert "--test" in commands[2] and any(name.endswith(".test.mjs") for name in commands[2])
    assert commands[3][-2:] == ["scripts/build_frontend.py", "--build"]
    assert commands[4][-2:] == ["-m", "scripts.quality_tests"]
    assert commands[5][-1] == "scripts/build_frontend.py"


def _report(nodeid: str, outcome: Literal["passed", "skipped"]) -> pytest.TestReport:
    return pytest.TestReport(nodeid, ("test.py", 1, "case"), {}, outcome, None, "call")


def test_empty_target_and_skipped_case_fail_despite_other_passes() -> None:
    targets = ("tests/test_a.py", "tests/test_b.py::test_specific")
    checks = suite.RequiredTests(targets)
    checks.pytest_runtest_logreport(_report("tests/test_a.py::test_ok", "passed"))
    checks.pytest_runtest_logreport(_report("tests/test_b.py::test_other", "passed"))
    assert not checks.complete()
    checks.pytest_runtest_logreport(_report(targets[1], "passed"))
    assert checks.complete()
    checks.pytest_runtest_logreport(_report("tests/test_a.py::test_browser", "skipped"))
    assert not checks.complete()


@pytest.mark.parametrize(("event", "args"), [
    ("socket.getaddrinfo", ("test.invalid", 80)), ("socket.connect", (None, ("192.0.2.1", 443))),
    ("socket.sendto", (None, ("2001:db8::1", 80))), ("socket.gethostbyname", ("test.invalid",)),
])
def test_external_socket_is_recorded_without_recording_destination(event: str, args: tuple[object, ...]) -> None:
    # 直接传审计事件，不打开真实套接字。
    guard = suite.NetworkGuard()
    guard("socket.connect", (None, ("127.0.0.1", 1)))
    guard("socket.connect", (None, ("::1", 1)))
    assert not guard.blocked
    with pytest.raises(OSError, match="禁止"):
        guard(event, args)
    assert guard.blocked and not any("invalid" in item for item in guard.blocked)


@pytest.mark.parametrize("case", ["pass", "missing", "network", "error"])
def test_isolated_child_does_not_mask_failure(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    from config.settings import Settings

    target = "tests/test_fake.py"
    monkeypatch.setattr(suite, "TARGETS", (target,))
    monkeypatch.setattr(Settings, "model_config", dict(Settings.model_config, env_file="unused"))
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k unwanted")
    monkeypatch.setenv("PYTEST_PLUGINS", "unwanted")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "0")
    guards: list[suite.NetworkGuard] = []
    monkeypatch.setattr(suite.sys, "addaudithook", guards.append)

    def run(args: list[str], plugins: list[suite.RequiredTests]) -> int:
        assert target in args and Settings.model_config["env_file"] is None
        assert "PYTEST_ADDOPTS" not in os.environ and "PYTEST_PLUGINS" not in os.environ
        assert os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
        if case != "missing":
            plugins[0].pytest_runtest_logreport(_report(target + "::test_demo", "passed"))
        if case == "network":
            with pytest.raises(OSError):
                guards[0]("socket.getaddrinfo", ("test.invalid", 80))
        return 2 if case == "error" else 0

    monkeypatch.setattr(pytest, "main", run)
    assert (suite.main() == 0) is (case == "pass")
