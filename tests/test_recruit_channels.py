"""周录从 HTTP 到历史对账的输入、回显和异常处理。"""
from collections.abc import Iterator
from datetime import datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import Route, expect, sync_playwright
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import hotspot
from app.db.models import (
    DouyinLead,
    HotspotSuggestion,
    PanRecruitWeekly,
    SystemConfig,
    User,
)
from app.services.lead_settlement import PRIOR_COEFFICIENTS, load_coefficients
from app.utils.calendar_week import monday
from app.utils.recruit_channels import MAX_RECRUITS, read_counts
from scripts.build_frontend import SPA
from scripts.record_recruits import _record_many

_ROUTE = "/api/hotspot/recruits"
_REPORT = "/api/hotspot/leads/settlement?weeks=1"
_LOCAL_DAY = datetime.now().astimezone().date()
_TODAY = _LOCAL_DAY.isoformat()
_WEEK = datetime.combine(monday(_LOCAL_DAY), time.min)


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    try:
        for model in (User, PanRecruitWeekly, SystemConfig, DouyinLead):
            model.__table__.create(engine)
        with Session(engine, expire_on_commit=False) as session:
            session.add(User(id=1, username="tester", email="tester@example.org", password_hash="x"))
            session.commit()
            yield session
    finally:
        engine.dispose()


@pytest.fixture
def client(db: Session) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(hotspot.router)
    app.dependency_overrides[hotspot.get_db] = lambda: db
    app.dependency_overrides[hotspot.get_current_user] = lambda: db.get(User, 1)
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize("patch", [
    {"recruits": n} for n in (-1, True, 1.0, "2", MAX_RECRUITS + 1)
] + [
    {"channels": {"douyin": n, "wechat": 4}} for n in (-1, False, 2.5, 2.0, "3", MAX_RECRUITS)
] + [
    {"channels": data} for data in ([], None, {"": 1}, {" ": 1}, {" x": 1}, {"x" * 17: 3})
] + [{"note": "长" * 256}])
def test_invalid_write_does_not_replace_existing_week(client: TestClient, patch: dict) -> None:
    body = {"week_start": _TODAY, "recruits": 5, "channels": {"douyin": 5}, "note": "原备注"}
    assert client.post(_ROUTE, json=body).status_code == 200
    result = client.post(_ROUTE, json={**body, **patch})
    assert result.status_code == 422 and result.json()["detail"]
    row = client.get(_ROUTE).json()["list"][0]
    assert (row["recruits"], row["channels"], row["note"]) == (5, {"douyin": 5}, "原备注")


@pytest.mark.parametrize(("total", "details"), [(0, {"wechat": 0}), (MAX_RECRUITS, {"自定义渠道": MAX_RECRUITS})])
def test_channel_sum_overrides_submitted_total(client: TestClient, total: int, details: dict[str, int]) -> None:
    saved = client.post(_ROUTE, json={"week_start": _TODAY, "recruits": 999, "channels": details}).json()
    assert saved["recruits"] == total and saved["channels"] == details
    row = client.get(_ROUTE).json()["list"][0]
    week = client.get(_REPORT).json()["weeks"][0]
    assert not row["channels_invalid"] and not week["channels_invalid"]
    assert week["has_record"] and week["recorded_total"] == row["recruits"] == total
    assert week["recorded_channels"] == row["channels"] == details


@pytest.mark.parametrize("raw", [
    "null", "[]", "{", '{"x": false}', '{"x": -1}', '{"x": 3.3}', '{"x": "3"}', '{"x": 3, "x": 3}',
    '{"x": 2}', '{"": 3}', '{"x": 2147483648}', '{"x": [3]}',
])
def test_bad_details_keep_total_and_do_not_mutate_storage(db: Session, client: TestClient, raw: str) -> None:
    db.add(PanRecruitWeekly(user_id=1, week_start=_WEEK, recruits=3, channels=raw))
    db.commit()
    row = client.get(_ROUTE).json()["list"][0]
    report = client.get(_REPORT).json()
    week = report["weeks"][0]
    assert row["channels_invalid"] and week["channels_invalid"] and not week["total_invalid"]
    assert row["channels"] == week["recorded_channels"] == {}
    assert week["has_record"] and row["recruits"] == week["recorded_total"] == 3
    assert report["recorded_weeks"] == 1
    assert db.scalar(select(PanRecruitWeekly.channels)) == raw


@pytest.mark.parametrize("raw", [None, "", "{}"])
def test_empty_channel_is_valid(raw: str | None) -> None:
    counts = read_counts(0, raw)
    assert counts.total == 0 and not counts.channel_error and counts.channels == {}


def test_invalid_total_is_not_reported_as_zero_or_as_missing(db: Session, client: TestClient) -> None:
    db.add(PanRecruitWeekly(user_id=1, week_start=_WEEK, recruits=-1, channels=""))
    db.commit()
    row = client.get(_ROUTE).json()["list"][0]
    report = client.get(_REPORT).json()
    week = report["weeks"][0]
    assert row["total_invalid"] and week["total_invalid"] and not week["channels_invalid"]
    assert row["recruits"] is week["recorded_total"] is None
    assert not week["has_record"] and report["recorded_weeks"] == 0


@pytest.mark.parametrize("raw", ["[]", "null", "{", '{"douyin": true}', '{"wechat": -1}', '{"douyin": 1e999}'])
def test_malformed_calibration_uses_default(db: Session, raw: str) -> None:
    db.add(SystemConfig(key="lead_coefficients", value=raw))
    db.commit()
    assert load_coefficients(db) == PRIOR_COEFFICIENTS


def test_coefficient_zero_and_invalid_key_are_handled_independently(db: Session, client: TestClient) -> None:
    db.add(SystemConfig(key="lead_coefficients", value='{"douyin": 0, "wechat": 2}'))
    db.commit()
    assert client.get(_REPORT).json()["coefficients"] == {"douyin": 0, "wechat": 0.3}


def test_cli_skips_invalid_counts_and_preserves_good_entry(db: Session) -> None:
    assert _record_many(db, [f"{_TODAY}=7", f"{_TODAY}={MAX_RECRUITS + 1}", f"{_TODAY}=4.9"], "") == 1
    assert db.scalar(select(PanRecruitWeekly.recruits)) == 7


class _LocalPage:
    """前端只读本地构建产物，业务请求交给内存库的 FastAPI，不访问外网。"""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.fail_report = False
        self.writes: list[dict] = []

    def respond(self, route: Route) -> None:
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != "localhost":
            route.abort()
        elif url.path == "/suggestions":
            route.fulfill(path=SPA / "index.html")
        elif url.path.startswith("/assets/"):
            route.fulfill(path=SPA / "assets" / Path(url.path).name)
        elif url.path in ("/api/auth/me", "/api/instance"):
            route.fulfill(json={"role": "user", "sections": {}})
        elif self.fail_report and url.path == "/api/hotspot/leads/settlement":
            route.fulfill(status=503, json={"detail": "稍后再试"})
        elif url.path.startswith("/api/hotspot/"):
            if request.method == "POST":
                self.writes.append(request.post_data_json)
            result = self.client.request(request.method, url.path, params=url.query, content=request.post_data,
                                         headers={"Content-Type": "application/json"})
            route.fulfill(status=result.status_code, json=result.json())
        else:
            route.abort()


def test_built_recruit_form_preserves_success_after_report_error(db: Session, client: TestClient) -> None:
    HotspotSuggestion.__table__.create(db.get_bind())
    db.add(HotspotSuggestion(user_id=1, keyword="测试建议"))
    db.add(PanRecruitWeekly(user_id=1, week_start=_WEEK - timedelta(weeks=1), recruits=2, channels="null"))
    db.commit()
    local = _LocalPage(client)
    errors: list[str] = []
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("本机未安装 Playwright Chromium")
        with playwright.chromium.launch(headless=True) as browser:
            page = browser.new_page(service_workers="block")
            page.route("**/*", local.respond)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.add_init_script("localStorage.setItem('token', 'local-test')")
            page.goto("http://localhost/suggestions")
            expect(page.get_by_text("测试建议", exact=True)).to_be_visible()
            expect(page.get_by_text("渠道明细异常，请核对")).to_have_count(2)
            form = page.get_by_role("form", name="拉新周录")
            form.get_by_label("所在周").fill(_TODAY)
            form.get_by_label("抖音").fill("-1")
            form.get_by_label("公众号").fill("8")
            form.get_by_role("button").click()
            expect(page.get_by_text("抖音拉新数须为", exact=False)).to_be_visible()
            assert not local.writes
            local.fail_report = True
            form.get_by_label("抖音").fill("0")
            form.get_by_role("button").click()
            expect(page.get_by_text("对账表刷新失败", exact=False)).to_be_visible()
            expect(page.get_by_text("已保存", exact=False)).to_be_visible()
            expect(page.get_by_text("抖音 0 · 公众号 8", exact=True)).to_have_count(1)
            local.fail_report = False
            page.get_by_role("button", name="刷新", exact=True).click()
            expect(page.get_by_text("抖音 0 · 公众号 8", exact=True)).to_have_count(2)
            expect(page.get_by_role("alert")).to_have_count(0)
            assert len(local.writes) == 1 and local.writes[0]["channels"] == {"douyin": 0, "wechat": 8}
            assert not errors
