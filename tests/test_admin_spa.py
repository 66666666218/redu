"""用隔离的 Chromium 检查后端挂载的 SPA，浏览器请求仅由本地替身处理。"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page, Route, expect, sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import admin
from app.db.database import Base
from app.db.models import RunRecord
from app.services import admin_dashboard, admin_health

SPA = Path(__file__).resolve().parents[1] / "app" / "static" / "spa"
NOW = datetime.fromisoformat("2026-12-16T13:30:00")


@pytest.fixture(scope="module")
def responses() -> dict:
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with pytest.MonkeyPatch.context() as patch, Session(engine) as db:
            patch.setattr(admin_dashboard, "local_now", lambda: NOW)
            patch.setattr(admin_health, "local_now", lambda: NOW)
            for i, kind in enumerate(["baidu", "weibo", "weibo"]):
                db.add(RunRecord(user_id=1, run_id=str(i), kind=kind, status="failed", started_at=NOW, detail="摘要" * 60))
            db.commit()
            result = {"dashboard": admin.dashboard(db), "health": admin.collection_health(db),
                      "alert-trend": admin.alert_trend(db), "category-pie": admin.category_pie(db),
                      "insights": admin.insights(db)}
    finally:
        engine.dispose()
    user = {"id": 1, "username": "示例用户", "role": "operator", "email": "demo@example.invalid", "enabled": True}
    result["insights"]["burst"] = [{"user_id": 1, "section": "douhot", "keyword": "示例", "entry_title": "命中主题甲"}]
    result.update({
        "me": {"perms": admin.perms_list("operator")}, "categories": [{"name": "闲鱼样例", "count": 3, "want": 4}],
        "users": [user], "users/1": {"user": user, "cookies": [], "rules": [], "alerts": []},
        "data/weibo": [{"title": "微博数据", "user_id": 1}], "data/baidu": [{"title": "百度数据", "user_id": 1}],
        "config": [{"key": "demo_setting", "value": "demo"}], "logs": [{"admin": "示例管理员", "action": "list"}],
        "logins": [], "runs/failed": [], "push-tasks": {"items": [], "as_of": NOW.isoformat(), "has_more": False},
    })
    return {"/api/auth/me": user, "/api/instance": {"sections": {}}, **{"/api/admin/" + k: v for k, v in result.items()}}


def _serve(route: Route, responses: dict, calls: Counter[str], unexpected: list[str]) -> None:
    url = urlsplit(route.request.url)
    path = url.path
    if url.hostname != "app.invalid" or route.request.method != "GET":
        unexpected.append(path)
        route.abort()
    elif path == "/admin":
        route.fulfill(path=SPA / "index.html")
    elif path.startswith("/assets/"):
        route.fulfill(path=SPA / "assets" / Path(path).name)
    elif path == "/favicon.ico":
        route.fulfill(status=204)
    elif path not in responses:
        unexpected.append(path)
        route.abort()
    else:
        calls[path] += 1
        if calls[path] in {"/api/admin/health": (1, 3), "/api/admin/categories": (1,)}.get(path, ()):
            route.fulfill(status=503, json={"detail": "测试中断"})
        else:
            route.fulfill(content_type="application/json", body=json.dumps(responses[path], ensure_ascii=False))


def _click(page: Page, name: str) -> None:
    page.get_by_role("button", name=name, exact=True).click()


def _check_width(page: Page) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert page.locator(".admin-page").evaluate("el => el.scrollWidth <= el.clientWidth + 1")


def _check_dashboard(page: Page, calls: Counter[str]) -> None:
    expect(page.get_by_text("近 48 小时失败 3")).to_be_visible()
    expect(page.get_by_text("采集健康度加载失败")).to_be_visible()
    expect(page.get_by_text("闲鱼类目加载失败")).to_be_visible()
    assert {key: n for key, n in calls.items() if key.startswith("/api/admin/")} == {
        "/api/admin/" + key: 1 for key in ["me", "dashboard", "categories", "alert-trend", "category-pie", "health"]
    }
    widths = page.locator(".admin-page .bar-track>div").evaluate_all("els => els.map(el => parseFloat(el.style.width))")
    assert sorted(widths) == [50, 100]
    _click(page, "重试")
    expect(page.get_by_text("统计截至 12-16 13:30")).to_be_visible()
    _click(page, "刷新")
    expect(page.get_by_text("当前显示上次成功的统计")).to_be_visible()
    expect(page.get_by_text("近 24 小时总运行")).to_be_visible()
    _click(page, "重试")
    expect(page.locator(".health [role=alert]")).to_have_count(0)
    _click(page, "重新加载")
    expect(page.get_by_text("闲鱼样例")).to_be_visible()
    assert calls["/api/admin/dashboard"] == 1 and calls["/api/admin/categories"] == 2
    _check_width(page)


def _check_tabs(page: Page) -> None:
    for tab, content in [("智能体洞察", "命中主题甲"), ("用户管理", "示例用户"), ("数据", "微博数据"),
                         ("运维", "暂无失败运行"), ("日志审计", "示例管理员"), ("系统设置", "demo_setting")]:
        _click(page, tab)
        expect(page.get_by_text(content)).to_be_visible()
        if tab == "用户管理":
            _click(page, "详情")
            expect(page.get_by_text("用户详情 #1")).to_be_visible()
            _click(page, "关闭")
            expect(page.get_by_text("用户详情 #1")).to_have_count(0)
        if tab == "数据":
            _click(page, "百度")
            expect(page.get_by_text("百度数据")).to_be_visible()
        if tab == "运维":
            expect(page.get_by_text("暂无记录")).to_be_visible()
            expect(page.get_by_text("统计截至 12-16 13:30")).to_be_visible()
        _check_width(page)


@pytest.mark.parametrize("width", [1440, 390, 320])
def test_admin_tabs_and_recovery(responses: dict, width: int) -> None:
    calls: Counter[str] = Counter()
    errors: list[str] = []
    unexpected: list[str] = []
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("本机未安装 Playwright Chromium")
        with playwright.chromium.launch(headless=True) as browser:
            page = browser.new_page(viewport={"width": width, "height": 925}, reduced_motion="reduce", service_workers="block")
            page.set_default_timeout(5000)
            page.route("**/*", lambda route: _serve(route, responses, calls, unexpected))
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.add_init_script("localStorage.setItem('token','local-ui-fixture')")
            page.goto("https://app.invalid/admin")
            _check_dashboard(page, calls)
            _check_tabs(page)
            assert not errors and not unexpected
