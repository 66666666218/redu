"""只解析仓库内的工作流，不访问 GitHub、ACR 或本地 Docker。"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _workflow(name: str) -> dict[str, Any]:
    # BaseLoader 不把 GitHub 的 on 解析成 YAML 1.1 布尔值，也不会构造 Python 对象。
    source = (ROOT / ".github" / "workflows" / f"{name}.yml").read_text(encoding="utf-8")
    return yaml.load(source, Loader=yaml.BaseLoader)


def _actions(job: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {step["uses"].split("@")[0]: step.get("with", {}) for step in job["steps"] if "uses" in step}


@pytest.mark.parametrize(("workflow", "job_id"), [("quality", "verify"), ("docker-push", "build")])
def test_workflows_use_read_only_checkout_and_pinned_actions(workflow: str, job_id: str) -> None:
    config = _workflow(workflow)
    assert config["permissions"] == {"contents": "read"}
    job = config["jobs"][job_id]
    assert "permissions" not in job and "continue-on-error" not in job
    assert _actions(job)["actions/checkout"] == {"persist-credentials": "false"}
    for step in job["steps"]:
        assert "continue-on-error" not in step and "if" not in step
        if "uses" in step:
            assert re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", step["uses"])


def test_quality_is_reusable_and_runs_the_local_gate_without_release_secrets() -> None:
    config = _workflow("quality")
    assert config["on"] == {"pull_request": {}, "workflow_call": {}}
    assert set(config["jobs"]) == {"verify"}
    assert "secrets." not in str(config) and "docker/" not in str(config)
    job = config["jobs"]["verify"]
    assert "if" not in job and job["name"] == "quality-gate"
    tools = _actions(job)
    assert tools["actions/setup-python"]["python-version"] == "3.11"
    assert tools["actions/setup-node"]["node-version"] == "24"
    assert tools["actions/setup-node"]["cache-dependency-path"] == "frontend/package-lock.json"
    commands = [(step.get("working-directory", "."), line.strip())
                for step in job["steps"] for line in step.get("run", "").splitlines()]
    assert commands == [
        (".", "python -m pip install -r requirements.txt -c constraints-py311.txt"),
        (".", "python -m pip check"),
        ("frontend", "npm ci --include=dev --no-audit --no-fund"),
        (".", "python -m playwright install --with-deps chromium"),
        (".", "python -B -X utf8 scripts/check_quality.py"),
    ]


def test_acr_login_and_push_only_follow_success_on_the_same_revision() -> None:
    config = _workflow("docker-push")
    assert config["on"] == {"push": {"branches": ["main"]}, "workflow_dispatch": {}}
    jobs = config["jobs"]
    assert set(jobs) == {"quality", "build"}
    assert jobs["quality"] == {"uses": "./.github/workflows/quality.yml"}
    build = jobs["build"]
    assert build["needs"] == "quality"
    assert build["if"] == "${{ needs.quality.result == 'success' }}"
    tools = _actions(build)
    assert tools["docker/login-action"]["username"] == "${{ secrets.ACR_USERNAME }}"
    assert tools["docker/login-action"]["password"] == "${{ secrets.ACR_PASSWORD }}"
    assert str(config).count("secrets.") == 2
    push = tools["docker/build-push-action"]
    assert push["push"] == "true" and push["context"] == "." and push["file"] == "Dockerfile"
    assert {tag.split(":")[-1] for tag in push["tags"].splitlines()} == {"latest", "${{ github.sha }}"}


def test_image_build_uses_matching_runtime_versions_and_dependency_files() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM node:24-" in dockerfile and "FROM python:3.11-" in dockerfile
    assert "RUN npm ci --include=dev" in dockerfile and "RUN npm run build" in dockerfile
    assert "-r requirements-runtime.txt -c constraints-py311.txt" in dockerfile
    assert "-r requirements-runtime.txt" in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert "COPY --from=frontend /build/dist ./app/static/spa" in dockerfile
