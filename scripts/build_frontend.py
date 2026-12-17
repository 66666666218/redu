"""构建后端托管的 SPA，并校验构建输入及输出是否与 BUILD_INFO 一致。"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
SPA = ROOT / "app" / "static" / "spa"
INFO = SPA / "BUILD_INFO.json"
_INPUTS = ("index.html", "vite.config.js", "package.json", "package-lock.json")


def _tree_hash(root: Path, files: Iterable[Path]) -> str:
    """路径参与摘要，跨平台用相同的分隔符、排序，支持图片等二进制文件。"""
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def src_hash() -> str:
    files = [FRONTEND / name for name in _INPUTS]
    for directory in ("src", "public"):
        files.extend(p for p in (FRONTEND / directory).rglob("*") if p.is_file())
    return _tree_hash(FRONTEND, files)


def _output_hash() -> str:
    if not (SPA / "index.html").is_file() or not (SPA / "index.html").stat().st_size:
        raise ValueError("缺少构建入口 index.html 或文件为空")
    if not any(p.is_file() and p.stat().st_size for p in (SPA / "assets").glob("*.js")):
        raise ValueError("缺少构建脚本 assets/*.js 或文件为空")
    return _tree_hash(SPA, (p for p in SPA.rglob("*") if p != INFO and p.is_file()))


def write_info(expected_source: str) -> None:
    if src_hash() != expected_source:
        raise ValueError("构建期间源码发生变化，请重新构建")
    info = {
        "src_hash": expected_source,
        "output_hash": _output_hash(),
        "built_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    INFO.write_text(json.dumps(info, indent=2), encoding="utf-8")


def is_synced() -> tuple[bool, str]:
    try:
        if not INFO.is_file():
            return False, "缺少 BUILD_INFO.json"
        info = json.loads(INFO.read_text(encoding="utf-8"))
        if not isinstance(info, dict) or not all(isinstance(info.get(k), str) for k in ("src_hash", "output_hash")):
            return False, "BUILD_INFO.json 格式错误或版本过旧"
        if info["src_hash"] != src_hash():
            return False, "源码、入口、构建配置或依赖已变更"
        if info["output_hash"] != _output_hash():
            return False, "构建产物有增删或内容变化"
    except (json.JSONDecodeError, UnicodeError):
        return False, "BUILD_INFO.json 损坏"
    except (OSError, ValueError) as exc:
        return False, f"校验失败：{exc}"
    return True, "同步"


def _build() -> int:
    npm = shutil.which("npm.cmd" if sys.platform == "win32" else "npm")
    if not npm:
        print("未找到 npm，请先安装 Node.js", file=sys.stderr)
        return 1
    try:
        before = src_hash()
        subprocess.run([npm, "run", "build"], cwd=FRONTEND, check=True, timeout=300)
        write_info(before)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"前端构建失败：{exc}", file=sys.stderr)
        return 1
    print("构建完成，BUILD_INFO 已更新")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="先执行 npm run build 并生成校验信息")
    if parser.parse_args().build and _build():
        return 1
    ok, why = is_synced()
    if not ok:
        print(f"前端产物不同步：{why}。请运行 python scripts/build_frontend.py --build", file=sys.stderr)
        return 1
    print("前端产物与源码同步")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
