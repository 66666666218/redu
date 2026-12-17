"""本地和 CI 共用质量门禁。只运行已安装的工具，不下载依赖或发布镜像。"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
PYTHON = [sys.executable, "-B", "-X", "utf8"]


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"缺少 {name}，请先安装 Node.js 和 npm")
    return path


def _run(label: str, args: list[str], *, cwd: Path = ROOT, timeout: int = 300, capture: bool = False) -> str:
    print(f"\n==> {label}", flush=True)
    result = subprocess.run(args, cwd=cwd, check=True, timeout=timeout, text=True, encoding="utf-8",
                            errors="replace", stdout=subprocess.PIPE if capture else None)
    return result.stdout or ""


def _check_node_summary(tap: str) -> None:
    # node --test 在没有实际用例、只有 skip/todo 时也可能返回 0。
    stats = dict(re.findall(r"^# (tests|pass|fail|cancelled|skipped|todo) (\d+)$", tap, re.MULTILINE))
    if not int(stats.get("tests", 0)) or stats.get("pass") != stats["tests"] or any(
        stats.get(key) != "0" for key in ("fail", "cancelled", "skipped", "todo")
    ):
        raise RuntimeError(f"Node 测试未全部执行通过：{stats}")
    print(f"Node 测试：{stats['tests']} 项通过")


def _require_package(name: str) -> None:
    if not (FRONTEND / "node_modules" / name / "package.json").is_file():
        raise RuntimeError(f"缺少前端依赖 {name}，请先在 frontend 目录执行 npm ci --include=dev")


def lint_frontend() -> None:
    _require_package("eslint")
    npm = _tool("npm.cmd" if sys.platform == "win32" else "npm")
    _run("ESLint", [npm, "run", "lint"], cwd=FRONTEND)


def _frontend() -> None:
    specs = sorted(p.relative_to(FRONTEND).as_posix() for p in (FRONTEND / "tests").rglob("*.test.mjs"))
    if not specs:
        raise RuntimeError("未找到 frontend/tests 下的 Node 用例")
    lint_frontend()
    _require_package("vite")
    tap = _run("Node 测试", [_tool("node"), "--test", "--test-reporter=tap", *specs], cwd=FRONTEND, capture=True)
    _check_node_summary(tap)
    _run("构建并校验后端挂载的 SPA", [*PYTHON, "scripts/build_frontend.py", "--build"], timeout=330)


def main() -> int:
    try:
        # 全目录检查，不依赖上级目录的配置、Git 历史深度或事件提供的基准提交。
        _run("Python 静态检查", [*PYTHON, "-m", "ruff", "check", "--isolated", "--no-cache", "--quiet",
                                "--target-version", "py311", "--select", "E9,F63,F7,F82",
                                "app", "config", "scripts", "tests"])
        _frontend()
        _run("隔离回归（含接口、路由和 Chromium）", [*PYTHON, "-m", "scripts.quality_tests"], timeout=1200)
        _run("复核测试后的静态文件", [*PYTHON, "scripts/build_frontend.py"])
    except subprocess.CalledProcessError as exc:
        if exc.stdout:
            print(exc.stdout, file=sys.stderr)
        print(f"质量检查失败，子进程退出码 {exc.returncode}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"质量检查未完成：{exc}", file=sys.stderr)
        return 1
    print("\n质量检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
