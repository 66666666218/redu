"""既验证后端实际托管的产物，也在临时目录里反向验证同步检查本身。"""
from pathlib import Path

import pytest

from scripts import build_frontend as build


def test_frontend_spa_built_from_current_src() -> None:
    ok, why = build.is_synced()
    assert ok, f"前端产物与源码不同步:{why}。运行 `python scripts/build_frontend.py --build` 重新构建后再提交"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    frontend = tmp_path / "frontend"
    spa = tmp_path / "spa"
    monkeypatch.setattr(build, "FRONTEND", frontend)
    monkeypatch.setattr(build, "SPA", spa)
    monkeypatch.setattr(build, "INFO", spa / "BUILD_INFO.json")
    for name in ("index.html", "package.json", "package-lock.json", "vite.config.js", "src/App.vue", "public/img.png"):
        path = frontend / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"fixture")
    (spa / "assets").mkdir(parents=True)
    (spa / "assets/app.js").write_bytes(b"export {}")
    (spa / "assets/lazy.js").write_bytes(b"export default 1")
    (spa / "index.html").write_bytes(b'<script type="module" src="/assets/app.js"></script>')
    build.write_info(build.src_hash())
    assert build.is_synced() == (True, "同步")
    return tmp_path


@pytest.mark.parametrize("name", ["index.html", "package.json", "package-lock.json", "vite.config.js",
                                  "src/App.vue", "public/img.png", "src/icon.svg"])
def test_input_change_invalidates_build(project: Path, name: str) -> None:
    (project / "frontend" / name).write_bytes(b"changed")
    assert not build.is_synced()[0]


@pytest.mark.parametrize("name", ["index.html", "assets/lazy.js", "BUILD_INFO.json"])
def test_missing_output_is_not_synced(project: Path, name: str) -> None:
    (project / "spa" / name).unlink()
    assert not build.is_synced()[0]


def test_corrupt_output_and_empty_build_are_rejected(project: Path) -> None:
    (project / "spa/assets/app.js").write_bytes(b"truncated")
    assert not build.is_synced()[0]
    (project / "spa/index.html").write_bytes(b"")
    with pytest.raises(ValueError, match="index.html"):
        build.write_info(build.src_hash())


@pytest.mark.parametrize("bad", [b"{", b"[]", b'{"src_hash":4}', b'\xff'])
def test_invalid_info_is_a_failed_check(project: Path, bad: bytes) -> None:
    (project / "spa/BUILD_INFO.json").write_bytes(bad)
    ok, reason = build.is_synced()
    assert not ok and "BUILD_INFO" in reason


def test_concurrent_edit_cannot_stamp_stale_bundle(project: Path) -> None:
    before = build.src_hash()
    (project / "frontend/src/App.vue").write_bytes(b"changed")
    with pytest.raises(ValueError, match="构建期间"):
        build.write_info(before)
    assert not build.is_synced()[0]
