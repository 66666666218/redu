"""多租户平台:安全(Cookie加密/JWT)与 Cookie 存取单测(SQLite 会话)。"""
import os
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")  # >=32字节
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import DouhotWatchSnap, XianyuDaily
from app.security import create_access_token, decode_token, decrypt_cookie, encrypt_cookie
from app.services import cookie_store, tenant
from app.auth import authenticate, create_password_reset_token, hash_password, register_user, reset_password, verify_password


def test_cookie_encrypt_roundtrip() -> None:
    plain = "SESSION=abc; TOKEN=xyz"
    assert decrypt_cookie(encrypt_cookie(plain)) == plain


def test_jwt_roundtrip() -> None:
    token = create_access_token(42)
    assert decode_token(token) == 42
    assert decode_token("garbage") is None


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    S = sessionmaker(bind=engine)
    db = S()
    yield db
    db.close()


def test_cookie_store_crud(session) -> None:
    cookie_store.set_cookie(session, 1, "weibo", "ABC")
    assert cookie_store.get_cookie(session, 1, "weibo") == "ABC"
    lst = cookie_store.list_cookies(session, 1)
    assert lst[0]["platform"] == "weibo" and lst[0]["configured"] is True
    assert lst[0]["preview"].startswith("ABC")
    cookie_store.delete_cookie(session, 1, "weibo")
    assert cookie_store.get_cookie(session, 1, "weibo") is None


def test_cookie_store_rejects_bad_platform(session) -> None:
    with pytest.raises(ValueError):
        cookie_store.set_cookie(session, 1, "unknown", "x")


def test_persist_refreshed_cookie_updates_on_token_change(session) -> None:
    """闲鱼运行中刷新的 _m_h5_tk 应回写存储;令牌未变/未配置则不动。"""
    from app.services import tenant_base

    class _FakeClient:
        def __init__(self, cookie: str) -> None:
            self._cookie = cookie

        def cookie_header(self) -> str:
            return self._cookie

    # 未配置 Cookie → 跳过
    assert tenant_base.persist_refreshed_cookie(session, 7, _FakeClient("a=b")) is False

    cookie_store.set_cookie(
        session, 7, "goofish", "tracknick=x; _m_h5_tk=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_a; "
    )
    refreshed = _FakeClient("tracknick=x; _m_h5_tk=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_b; x5sec=y")
    assert tenant_base.persist_refreshed_cookie(session, 7, refreshed) is True
    stored = cookie_store.get_cookie(session, 7, "goofish")
    assert "_m_h5_tk=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_b" in stored
    assert "x5sec=y" in stored

    # 令牌没再变 → 不写(避免每轮无谓重加密)
    assert tenant_base.persist_refreshed_cookie(session, 7, refreshed) is False


def test_register_and_authenticate(session) -> None:
    register_user(session, "a@b.com", "p1234567")
    assert authenticate(session, "a@b.com", "p1234567") is not None
    assert authenticate(session, "a@b.com", "wrong") is None
    with pytest.raises(HTTPException):
        register_user(session, "a@b.com", "p1234567")


def test_register_rejects_bad_input(session) -> None:
    """邮箱/密码校验在后端强制(前端限制不可信),错误信息为可读中文。"""
    for email, password in [("", "p1234567"), ("abc", "p1234567"), ("a@b.com", "short")]:
        with pytest.raises(HTTPException) as exc:
            register_user(session, email, password)
        assert exc.value.status_code == 400 and isinstance(exc.value.detail, str)


# ---- 密码哈希(bcrypt) ----
def test_password_hash_roundtrip() -> None:
    h = hash_password("pass1234")
    assert h.startswith("$2b$") and verify_password("pass1234", h)
    assert not verify_password("wrong", h)


def test_verify_legacy_passlib_hash() -> None:
    """老用户的密码是 passlib 时代写入的,换成官方 bcrypt 后必须仍能登录。

    下面这条哈希由 passlib 1.7.4 + bcrypt 4.0.1 对 "pass1234" 生成。
    """
    legacy = "$2b$12$gSJOBrI00LYv03UPJecJGuEFgegVulkG7tgeRECeLPSfzi7BtWqJu"
    assert verify_password("pass1234", legacy)
    assert not verify_password("wrong", legacy)


def test_verify_bad_hash_returns_false_not_raises() -> None:
    """脏数据只应判为不匹配,不能抛异常把登录打成 500。

    注意 `$2b$12$short`:bcrypt 的 Rust 后端对它抛 PanicException(继承
    BaseException),`except Exception` 拦不住,所以必须靠格式预检挡在前面。
    """
    for bad in ["", "   ", "not-a-hash", "$2b$12$short", "$2b$12$" + "x" * 52, "md5:abc"]:
        assert verify_password("pass1234", bad) is False


# ---- SPA 路由回退 ----
@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[1] / "app" / "static" / "spa" / "index.html").exists(),
    reason="前端未构建(app/static/spa 由 Docker 多阶段构建生成,不入库)",
)
def test_spa_history_fallback() -> None:
    """前端用 createWebHistory,直接访问/刷新 /login、/reset 必须回退到 index.html。

    少了这个兜底,用户刷新页面就 404,找回密码邮件里的 /reset?token=... 也打不开;
    同时 API 路径必须继续返回 JSON 404,而不是一篇 HTML。
    """
    from fastapi.testclient import TestClient

    from app.platform import create_app

    with TestClient(create_app()) as client:
        for path in ("/", "/login", "/schedule", "/admin", "/reset?token=abc"):
            resp = client.get(path)
            assert resp.status_code == 200, path
            assert "<!doctype html" in resp.text.lower(), path
        for path in ("/api/nope", "/api/admin/nope"):
            resp = client.get(path)
            assert resp.status_code == 404 and "html" not in resp.headers.get("content-type", ""), path


def test_register_normalizes_email(session) -> None:
    """邮箱去空格转小写,避免同一邮箱大小写不同重复注册。"""
    register_user(session, "  Foo@QQ.com ", "p1234567")
    assert authenticate(session, "foo@qq.com", "p1234567") is not None
    with pytest.raises(HTTPException):
        register_user(session, "FOO@qq.com", "p1234567", "other")


def test_forgot_and_reset_password(session) -> None:
    register_user(session, "a@b.com", "p1234567")
    assert create_password_reset_token(session, "no@mail.com") is None  # 不暴露存在性
    token = create_password_reset_token(session, "a@b.com")
    assert token
    assert reset_password(session, "bad", "newpass123") is False
    with pytest.raises(HTTPException):  # 重置也要满足密码强度,不能绕过
        reset_password(session, token, "x")
    assert reset_password(session, token, "newpass123") is True
    assert authenticate(session, "a@b.com", "newpass123") is not None


def test_forgot_cooldown_blocks_repeat(session) -> None:
    """forgot 无限速门下的库内冷却:同邮箱 60s 内二次请求返回 None,
    既不重复发信、也不覆盖用户正在用的合法重置链接。"""
    register_user(session, "c@d.com", "p1234567")
    first = create_password_reset_token(session, "c@d.com")
    assert first
    second = create_password_reset_token(session, "c@d.com")  # 冷却期内
    assert second is None
    # 首次签发的令牌仍有效(未被覆盖顶掉)
    assert reset_password(session, first, "brandnew123") is True


def test_forgot_route_rate_limited(session, monkeypatch) -> None:
    """/api/auth/forgot 走 _login_allowed 滑窗:超阈值返回 429。"""
    from fastapi import HTTPException
    from app.api import auth as auth_api
    from app.api.deps import ForgotIn
    import app.api.deps as deps

    # auth_api 用 `from deps import _login_allowed` 直接绑定了名字,须 patch auth 侧引用
    deps._login_attempts.clear()
    monkeypatch.setattr(auth_api, "_login_allowed", lambda key: False)
    class _Client:
        host = "1.2.3.4"
    class _Req:
        client = _Client()
        headers = {}
    with pytest.raises(HTTPException) as ei:
        auth_api.forgot(ForgotIn(email="x@y.com"), _Req(), session)
    assert ei.value.status_code == 429
    deps._login_attempts.clear()


def _xy(user_id, snap, iid, want, cat):
    return XianyuDaily(user_id=user_id, snap_date=snap, item_id=iid, title=iid, want_count=want, category=cat)


def test_xianyu_analytics(session) -> None:
    from datetime import date, timedelta

    today = date.today().isoformat()
    yest = (date.today() - timedelta(days=1)).isoformat()
    session.add_all([
        _xy(1, yest, "a", 100, "教程"),
        _xy(1, today, "a", 150, "教程"),
        _xy(1, today, "b", 10, "软件"),
    ])
    session.commit()
    a = tenant.xianyu_analytics(session, 1)
    assert a["count"] == 2
    assert a["total_want"] == 160
    it = [x for x in a["items"] if x["item_id"] == "a"][0]
    assert it["want_today"] == 150 and it["want_yesterday"] == 100 and it["delta"] == 50
    assert abs(it["pct"] - 0.5) < 1e-6
    cats = {c["name"]: c["count"] for c in a["categories"]}
    assert cats == {"教程": 1, "软件": 1}


def test_run_xianyu_deep(session, monkeypatch) -> None:
    from config.settings import Settings

    monkeypatch.setattr(
        "app.services.xianyu.collect_hot",
        lambda settings, client: [{"item_id": "a", "title": "A", "price": "¥1", "seller": "s", "pic": "",
                                   "hit_keywords": 1, "best_rank": 1, "keywords": "kw"}],
    )
    monkeypatch.setattr(
        "app.services.xianyu.fetch_detail",
        lambda client, iid: {"category": "教程", "want_count": 150, "view_count": 300, "seller_fans": 99},
    )
    cookie_store.set_cookie(session, 1, "goofish", "_m_h5_tk=tk_1_1; unb=1; cookie2=c2")
    r = tenant.run_xianyu_deep(session, 1, Settings(_env_file=None))
    assert r["count"] == 1
    row = session.scalar(select(XianyuDaily).where(XianyuDaily.user_id == 1))
    assert row.want_count == 150 and row.category == "教程"


def test_run_xianyu_cross_round_dedupe_by_resource(session, monkeypatch) -> None:
    """跨轮去重按"资源键"而非精确标题:换 item_id + 换发货话术的同一商品不再重复入库。

    闲鱼卖家常把同一虚拟商品下架后换个链接重发(标题只差【自动发货】这类话术),
    旧逻辑按精确标题比对,24h 内照样插一条重复资源。
    """
    from config.settings import Settings

    from app.db.models import XianyuItem
    from app.services import xianyu as xianyu_mod

    class _Client:
        def __init__(self, cookie: str, proxy: str | None = None) -> None:
            pass

        def cookie_header(self) -> str:
            return "a=1"

    rounds = [
        [{"item_id": "1", "title": "【自动发货】4K电影合集完整版", "price": "¥5", "seller": "s",
          "pic": "", "hit_keywords": 1, "best_rank": 1, "keywords": "kw"}],
        [{"item_id": "2", "title": "4K电影合集完整版 秒发", "price": "¥6", "seller": "s",
          "pic": "", "hit_keywords": 1, "best_rank": 3, "keywords": "kw"}],
    ]
    calls = {"n": 0}

    def _hot(settings, client, start_offset=0, stats=None):
        out = rounds[min(calls["n"], len(rounds) - 1)]
        calls["n"] += 1
        return out

    cookie_store.set_cookie(session, 1, "goofish", "_m_h5_tk=tk_1_1; unb=1; cookie2=c2")
    monkeypatch.setattr(xianyu_mod, "XianyuClient", _Client)
    monkeypatch.setattr(xianyu_mod, "collect_hot", _hot)
    monkeypatch.setattr(tenant, "xianyu_deep_due", lambda *a, **k: False)

    st = Settings(_env_file=None)
    tenant.run_xianyu(session, 1, settings=st)
    tenant.run_xianyu(session, 1, settings=st)

    rows = session.scalars(select(XianyuItem).where(XianyuItem.user_id == 1)).all()
    assert [r.item_id for r in rows] == ["1"], "同一资源换个 ID 重发不应再插一条"


def test_run_xianyu_prev_keys_scoped_to_round(session, monkeypatch) -> None:
    """去重/告警用的旧键集合只反查"本轮采到的 ID",不再全历史加载进内存。

    闲鱼表随保留期累积到几十万行,全量 SELECT 每轮都跑一遍;evaluate 的 "new"
    判定只看 latest 里的键是否在旧集合中,故按本轮键收敛语义等价。
    """
    from config.settings import Settings

    from app.db.models import XianyuItem
    from app.services import alert_service as alert_mod
    from app.services import xianyu as xianyu_mod

    def _xy_item(iid: str) -> XianyuItem:
        return XianyuItem(user_id=1, item_id=iid, title=f"T{iid}", price="¥1", seller="s",
                          pic="", hit_keywords=1, best_rank=1, keywords="kw")

    session.add_all([_xy_item("a"), _xy_item("hist-1"), _xy_item("hist-2")])
    session.commit()

    class _Client:
        def __init__(self, cookie: str, proxy: str | None = None) -> None:
            pass

        def cookie_header(self) -> str:
            return "a=1"

    hot = [{"item_id": "a", "title": "TA", "price": "¥1", "seller": "s", "pic": "",
            "hit_keywords": 2, "best_rank": 1, "keywords": "kw"},
           {"item_id": "b", "title": "TB", "price": "¥1", "seller": "s", "pic": "",
            "hit_keywords": 1, "best_rank": 3, "keywords": "kw"}]
    seen: dict = {}

    def _evaluate(session_, user_id, section, latest, prev_keys, settings=None):
        seen["latest"] = {x["key"] for x in latest}
        seen["prev"] = set(prev_keys)
        return 0

    cookie_store.set_cookie(session, 1, "goofish", "_m_h5_tk=tk_1_1; unb=1; cookie2=c2")
    monkeypatch.setattr(xianyu_mod, "XianyuClient", _Client)
    monkeypatch.setattr(xianyu_mod, "collect_hot", lambda settings, client, start_offset=0, stats=None: list(hot))
    monkeypatch.setattr(alert_mod, "evaluate", _evaluate)
    monkeypatch.setattr(tenant, "xianyu_deep_due", lambda *a, **k: False)

    tenant.run_xianyu(session, 1, settings=Settings(_env_file=None))

    assert seen["prev"] == {"a"}                      # 本轮已入库的键被认出,新键 b 不在旧集合
    assert "hist-1" not in seen["prev"]               # 与本轮无关的历史键不再载入
    ids = sorted(r.item_id for r in session.scalars(select(XianyuItem).where(XianyuItem.user_id == 1)).all())
    assert ids == ["a", "b", "hist-1", "hist-2"]      # b 正常入库,a 不重复插


def test_run_douhot_prev_keys_scoped_to_72h(session, monkeypatch) -> None:
    """内容词"是否见过"只查近 72h:全历史 SELECT 会随 douhot_words 只增而线性吃内存。

    与 weibo/baidu 同款窗口(2026-09-22 修它俩时漏了 douhot)。副作用是掉榜 3 天以上的
    词回榜会重新算"新上榜"——这正是 weibo/baidu 的既定语义。
    """
    from datetime import datetime, timedelta

    from config.settings import Settings

    from app.db.models import DouhotWord
    from app.services import alert_service as alert_mod
    from app.services import douhot as douhot_mod

    session.add_all([
        DouhotWord(user_id=1, title="老词", score=1, created_at=datetime.now() - timedelta(days=100)),
        DouhotWord(user_id=1, title="近词", score=1, created_at=datetime.now() - timedelta(hours=1)),
    ])
    session.commit()

    seen: dict = {}

    def _evaluate(session_, user_id, section, latest, prev_keys, settings=None):
        seen["prev"] = set(prev_keys)
        return 0

    cookie_store.set_cookie(session, 1, "douyin", "fake-cookie")
    monkeypatch.setattr(douhot_mod, "fetch_content_words",
                        lambda cookie, settings: [{"title": "老词", "score": 5.0},
                                                  {"title": "新词", "score": 3.0}])
    monkeypatch.setattr(alert_mod, "evaluate", _evaluate)
    monkeypatch.setattr(tenant, "_record_douhot_watch_snaps", lambda *a, **k: None)

    out = tenant.run_douhot(session, 1, settings=Settings(_env_file=None))

    assert out["platform"] == "douhot"
    assert seen["prev"] == {"近词"}            # 100 天前的"老词"不再算已见过
    assert {r.title for r in session.scalars(select(DouhotWord)).all()} == {"老词", "近词", "新词"}


def test_run_douhot_marks_degraded_secondary_list(session, monkeypatch) -> None:
    """用户关注了 search 榜、而该榜这次没拉下来(返回空列表)→ 整轮记 partial 不是 success。

    旧写法把 `DouhotError` 在 fetcher 内部吞成 `[]`,`run_douhot` 无从分辨"今天真是空的",
    于是 `_record_douhot_watch_snaps` 写进空快照、定向监控词静默断供,健康页却是一片绿。
    """
    from config.settings import Settings

    from app.db.models import RunRecord
    from app.services import alert_service as alert_mod
    from app.services import douhot as douhot_mod

    cookie_store.set_cookie(session, 1, "douyin", "fake-cookie")
    tenant.add_douhot_watch(session, 1, "search", "关键词甲")
    monkeypatch.setattr(douhot_mod, "fetch_content_words",
                        lambda cookie, settings: [{"title": "词A", "score": 5.0}])

    def _fail(cookie, settings, date_window=None, failures=None):
        if failures is not None:
            failures.append("搜索榜:DouhotError")
        return []

    monkeypatch.setattr(douhot_mod, "fetch_search_words", _fail)
    monkeypatch.setattr(alert_mod, "evaluate", lambda *a, **k: 0)
    monkeypatch.setattr(tenant, "_record_douhot_watch_snaps", lambda *a, **k: None)

    def _last_run() -> RunRecord:
        return session.scalars(select(RunRecord).where(
            RunRecord.kind == "douhot").order_by(RunRecord.id.desc())).first()

    out = tenant.run_douhot(session, 1, settings=Settings(_env_file=None))
    assert out["lists_degraded"] == ["search"]
    assert _last_run().status == "partial" and "lists_degraded=search" in _last_run().detail

    # 副榜真拉到东西 → 仍是 success,detail 里不带降级字段
    monkeypatch.setattr(douhot_mod, "fetch_search_words",
                        lambda cookie, settings, date_window=None, failures=None: [{"title": "榜上有词", "score": 2}])
    out2 = tenant.run_douhot(session, 1, settings=Settings(_env_file=None))
    assert out2["lists_degraded"] == []
    assert _last_run().status == "success" and "lists_degraded" not in _last_run().detail


def test_douhot_list_endpoint_errors_when_board_fails(session, monkeypatch) -> None:
    """实时拉榜的 HTTP 面同理:榜没拉下来要报错,不能回 `items: []`。

    前端 tab 把空列表渲染成"暂无数据",用户读成"热点今天冷掉了",而真相是接口/风控挂了
    ——这一层没人报错,就永远没人去查。
    """
    from types import SimpleNamespace

    from app.api import collect as collect_api
    from app.services import douhot as douhot_mod

    cookie_store.set_cookie(session, 1, "douyin", "fake-cookie")

    def _fail(cookie, settings, date_window=None, failures=None):
        if failures is not None:
            failures.append("搜索榜:DouhotError")
        return []

    monkeypatch.setattr(douhot_mod, "fetch_search_words", _fail)
    with pytest.raises(HTTPException) as ei:
        collect_api.douhot_list("search", user=SimpleNamespace(id=1), db=session)  # type: ignore[arg-type]
    assert ei.value.status_code == 502 and "搜索榜" in str(ei.value.detail)

    monkeypatch.setattr(douhot_mod, "fetch_search_words",
                        lambda cookie, settings, date_window=None, failures=None: [{"title": "词甲", "score": 1}])
    out = collect_api.douhot_list("search", user=SimpleNamespace(id=1), db=session)  # type: ignore[arg-type]
    assert out["items"] == [{"title": "词甲", "score": 1}]


def test_douhot_watch_analytics(session) -> None:
    tenant.add_douhot_watch(session, 1, "word", "景甜")
    assert len(tenant.list_douhot_watch(session, 1)) == 1
    session.add(DouhotWatchSnap(user_id=1, list_type="word", keyword="景甜", score=500, rank_now=1))
    session.add(DouhotWatchSnap(user_id=1, list_type="word", keyword="景甜", score=700, rank_now=1))
    session.commit()
    out = tenant.douhot_watch_analytics(session, 1)
    assert out[0]["keyword"] == "景甜" and out[0]["last_score"] == 700 and out[0]["points"] == 2


def test_watch_analytics_isolates_list_type(session) -> None:
    """同词分别按 word 与 topic 关注时,word 关注的趋势不得混入 topic 的主题快照。

    关注以 (section,list_type,keyword,filter_keyword) 唯一,但快照查询旧版只按
    keyword+section 过滤,导致 word 关注被 topic 的 entry 快照拉进多主题分支。
    """
    from app.services.keyword_watch import add_watch, watch_analytics

    add_watch(session, 1, "douhot", "word", "热点词")
    add_watch(session, 1, "douhot", "topic", "热点词")
    for v in (500, 700):  # word 快照:entry_title 留空
        session.add(DouhotWatchSnap(user_id=1, section="douhot", list_type="word",
                                    keyword="热点词", entry_title="", score=v, rank_now=1))
    for t in ("主题甲", "主题乙"):  # topic 快照:带 entry_title
        session.add(DouhotWatchSnap(user_id=1, section="douhot", list_type="topic",
                                    keyword="热点词", entry_title=t, score=300, rank_now=1))
    session.commit()

    by_type = {w["list_type"]: w for w in watch_analytics("douhot", session, 1)}
    word = by_type["word"]
    assert "entries" not in word  # 未被 topic 主题快照污染 → 仍走单值分支
    assert word["points"] == 2 and word["last_score"] == 700
    assert {e["title"] for e in by_type["topic"]["entries"]} == {"主题甲", "主题乙"}


def test_record_watch_snaps_substring_match(session) -> None:
    """非 douhot 板块关键词监控用**子串匹配**(大小写不敏感)。

    适配闲鱼这类长标题/关键词堆砌的板块:加"PS教程"能命中标题里含"ps教程"的商品
    (此前精确相等几乎命中不了),并取命中间**排名最靠前**的那条的 score/rank。
    """
    from app.db.models import DouhotWatchSnap
    from app.services.keyword_watch import add_watch, record_watch_snaps

    add_watch(session, 1, "xianyu", "word", "PS教程")
    session.commit()
    record_watch_snaps("xianyu", session, 1, {"word": [
        {"title": "PS教程零基础到高级全套学习【拍下秒发】", "value": 5},  # 命中(连续子串),排名最前
        {"title": "完全无关商品", "value": 99},   # 关键词不命中,应被跳过
        {"title": "另一款ps教程合集", "value": 8},  # 子串命中,但排名靠后
    ]})
    snaps = session.scalars(select(DouhotWatchSnap).where(DouhotWatchSnap.user_id == 1)).all()
    assert len(snaps) == 1
    assert snaps[0].score == 5 and snaps[0].rank_now == 1  # 取排名最靠前的命中项


def test_record_watch_snaps_substring_case_insensitive(session) -> None:
    """大小写不敏感:大写的 PS 也应命中小写 ps。"""
    from app.db.models import DouhotWatchSnap
    from app.services.keyword_watch import add_watch, record_watch_snaps

    add_watch(session, 1, "xianyu", "word", "ps教程")
    session.commit()
    record_watch_snaps("xianyu", session, 1, {"word": [{"title": "PS教程 零基础到高级", "value": 7}]})
    snap = session.scalar(select(DouhotWatchSnap).where(DouhotWatchSnap.user_id == 1))
    assert snap and snap.score == 7 and snap.rank_now == 1


def test_watch_snap_records_each_topic_entry(monkeypatch, session) -> None:
    """榜单定向搜索类关注(话题榜):把搜出的每个相关主题各记一条 entry_title,分析按条分组。"""
    from app.db.models import DouhotWatchSnap
    from app.services import douhot
    from app.services.keyword_watch import add_watch, record_watch_snaps, watch_analytics

    add_watch(session, 1, "douhot", "topic", "续火花")
    session.commit()
    monkeypatch.setattr(
        douhot, "fetch_keyword_items",
        lambda cookie, list_type, keyword, settings=None, limit=50, filter_keyword="", date_window=None: [
            {"title": "续火花", "score": 15744747},
            {"title": "续火花专用视频", "score": 4595313},
        ],
    )
    record_watch_snaps("douhot", session, 1, {"word": []}, cookie="ck")
    snaps = session.scalars(select(DouhotWatchSnap).where(DouhotWatchSnap.user_id == 1)).all()
    assert len(snaps) == 2                                  # 每条相关主题各一条
    assert {s.entry_title for s in snaps} == {"续火花", "续火花专用视频"}
    assert {s.rank_now for s in snaps} == {1, 2}
    aw = watch_analytics("douhot", session, 1)
    assert aw and aw[0]["keyword"] == "续火花"
    assert [e["title"] for e in aw[0]["entries"]] == ["续火花", "续火花专用视频"]  # 按得分排序
    # 摘要应点名具体主题(不笼统说"该词上升"),此处两个都是一点=新增
    assert "追踪2主题" in aw[0]["summary"] and "新增" in aw[0]["summary"]


def test_record_watch_snaps_filter_only_matching(session, monkeypatch) -> None:
    """带过滤词的关注:仅当某主题标题含过滤词时才被记录(每个关键词独立隔离)。"""
    from app.db.models import DouhotWatchSnap
    from app.services import douhot
    from app.services.keyword_watch import add_watch, record_watch_snaps, watch_analytics

    add_watch(session, 1, "douhot", "topic", "完整版", "短剧")
    session.commit()

    def fake_fk(cookie, list_type, keyword, settings=None, limit=50, filter_keyword="", date_window=None):
        all_items = [{"title": "完整版短剧", "score": 100}, {"title": "完整版综艺", "score": 50}]
        return [it for it in all_items if not filter_keyword or filter_keyword in it["title"]]

    monkeypatch.setattr(douhot, "fetch_keyword_items", fake_fk)
    record_watch_snaps("douhot", session, 1, {"word": []}, cookie="ck")
    snaps = session.scalars(select(DouhotWatchSnap)).all()
    assert [s.entry_title for s in snaps] == ["完整版短剧"]  # 只记录含"短剧"的主题
    aw = watch_analytics("douhot", session, 1)
    assert aw[0].get("filter_keyword") == "短剧"  # 卡片可显示"只含短剧"


def test_watch_date_window_stored_and_passed(session, monkeypatch) -> None:
    """关注带 date_window:add_watch 归一化存储(默认话题=近1小时),record_watch_snaps 透传给 fetch_keyword_items。"""
    from app.services import douhot
    from app.services.keyword_watch import add_watch, list_watch, record_watch_snaps

    add_watch(session, 1, "douhot", "topic", "某词", date_window=168)
    session.commit()
    assert list_watch(session, 1)[0]["date_window"] == 168

    received: dict[str, int | None] = {}

    def fake_fk(cookie, list_type, keyword, settings=None, limit=50, filter_keyword="", date_window=None):
        received["dw"] = date_window
        return [{"title": "某主题", "score": 100, "trend_growth": 0, "trend_label": "平稳"}]

    monkeypatch.setattr(douhot, "fetch_keyword_items", fake_fk)
    record_watch_snaps("douhot", session, 1, {"word": []}, cookie="ck")
    assert received["dw"] == 168  # 快照采集把关注的时段透传给定向查询


def test_update_watch_changes_date_window(session) -> None:
    """修改已关注关键词的观测时段:update_watch 更新 date_window,其余字段不变;找不到抛 KeyError。"""
    import pytest

    from app.services.keyword_watch import add_watch, list_watch, update_watch

    add_watch(session, 1, "douhot", "topic", "某词", date_window=1)
    session.commit()
    assert list_watch(session, 1)[0]["date_window"] == 1

    updated = update_watch(session, 1, "douhot", "topic", "某词", date_window=168)
    assert updated["date_window"] == 168
    assert list_watch(session, 1)[0]["date_window"] == 168  # 时段已改

    with pytest.raises(KeyError):
        update_watch(session, 1, "douhot", "topic", "不存在的词", date_window=24)


def test_new_topic_watch_appears_in_analytics(session) -> None:
    """新增一个话题榜关注(尚无快照)后,分析接口应立即返回该词——新词空序列不被丢弃/不崩。"""
    from app.services.keyword_watch import add_watch, watch_analytics

    add_watch(session, 1, "douhot", "topic", "全集")
    session.commit()
    aw = watch_analytics("douhot", session, 1)
    assert any(x["keyword"] == "全集" for x in aw)  # 刚关注的词在列表里
    assert all(x.get("points", 0) >= 0 for x in aw)  # 空序列词也在,不抛异常


def test_collection_health_summary(session) -> None:
    """采集健康度接口:聚合各平台最近运行、数据写入、飞书推送、Cookie 配置。"""
    from datetime import datetime, timedelta

    from app.admin import collection_health
    from app.db.models import (FeishuAlert, RunRecord, UserCookie, WechatArticle, WechatBenchmark,
                               WeiboHotItem)

    now = datetime.now()
    session.add(RunRecord(user_id=1, run_id="r1", kind="douhot", status="success", started_at=now, detail="ok"))
    session.add(RunRecord(user_id=1, run_id="r2", kind="xianyu", status="failed", started_at=now - timedelta(hours=1),
                          detail="闲鱼人机验证(滑块),全部关键词均未采集"))
    session.add(RunRecord(user_id=1, run_id="r9", kind="wechat_listen", status="partial", started_at=now,
                          detail="accounts=81 new=0 failed=1"))
    session.add(WeiboHotItem(user_id=1, title="热搜", heat=100, rank=1, captured_at=now))
    session.add(WechatArticle(user_id=1, title="新资源文", url="https://mp.weixin.qq.com/s/x",
                              source="listen", created_at=now))
    session.add(WechatBenchmark(user_id=1, nickname="号A", anchor_url="https://mp.weixin.qq.com/s/A",
                                weread_book_id="MP_WXS_1", active=True))
    session.add(FeishuAlert(user_id=1, section="douhot", title="某主题", reason="new", alerted_at=now))
    session.add(UserCookie(user_id=1, platform="goofish", cookie="x"))
    session.commit()

    h = collection_health(session)
    assert h["platforms"]["douhot"]["last_status"] == "success"
    assert h["platforms"]["xianyu"]["last_status"] == "failed"
    assert "滑块" in h["platforms"]["xianyu"]["last_detail"]  # 一眼看出闲鱼被风控
    assert h["platforms"]["xianyu"]["failed_24h"] >= 1
    assert h["data"]["weibo"] is not None                        # 微博有数据写入
    # 公众号板块此前在运维健康度里完全缺席
    assert h["platforms"]["wechat_listen"]["last_status"] == "partial"
    assert "accounts=81" in h["platforms"]["wechat_listen"]["last_detail"]
    assert h["data"]["wechat"] is not None
    assert h["wechat_monitor"]["benchmarks"] == 1
    assert h["wechat_monitor"]["users"] == 1
    assert h["wechat_monitor"]["articles_24h"] == 1
    #: ⚠️ 别把时刻表**写死**在这里(2026-11-18):11-17 加了 10 点,这条断言没跟着改,
    #: 它红了整整一天没人发现 —— 它验的其实是「健康页照着单一事实源报」,
    #: 拿 `WECHAT_LISTEN_HOURS` 拼期望值才是这条用例的本意。
    from app.services.schedule_service import WECHAT_LISTEN_HOURS, WECHAT_LISTEN_MINUTE

    assert h["wechat_monitor"]["fixed_hours"] == " / ".join(
        f"{x:02d}:{WECHAT_LISTEN_MINUTE:02d}" for x in sorted(WECHAT_LISTEN_HOURS))
    assert {"section": "douhot", "count": 1} in h["feishu"]["pushes_by_section"]
    assert h["feishu"]["last_push"] is not None                  # 飞书推过
    assert h["cookies"].get("goofish") == 1                      # 配了闲鱼 Cookie


def test_admin_wechat_visible_in_trend_and_browse(session) -> None:
    """告警趋势与数据浏览都要认得公众号(历史上只列微博/闲鱼/抖音)。"""
    from datetime import datetime

    from app.admin import alert_trend, data_browse
    from app.db.models import AlertRecord, WechatArticle

    session.add(AlertRecord(user_id=1, section="wechat", keyword="号A", reason="pan",
                            triggered_at=datetime.now()))
    session.add(AlertRecord(user_id=1, section="baidu", keyword="某词", reason="heat",
                            triggered_at=datetime.now()))
    session.add(WechatArticle(user_id=1, title="夸克资源文", url="https://mp.weixin.qq.com/s/y",
                              source="listen", pan_types="夸克网盘", author="号A"))
    session.commit()

    today = alert_trend(session, days=2)[-1]
    assert today["wechat"] == 1 and today["baidu"] == 1  # 旧实现只认三板块,这两类被静默丢弃
    assert today["total"] == 2

    rows = data_browse(session, "wechat")
    assert rows[0]["title"] == "夸克资源文" and rows[0]["pan_types"] == "夸克网盘"
    assert rows[0]["source"] == "listen"
    assert data_browse(session, "baidu") == []           # 百度已接入,本用例无数据
    assert data_browse(session, "nosuch") == []          # 未知板块仍安全返回空


def test_xianyu_verify_cooldown(session) -> None:
    """闲鱼触发人机验证后,冷却期内应跳过采集(避免反复撞滑块)。"""
    from datetime import datetime, timedelta

    from config.settings import Settings
    from app.db.models import RunRecord
    from app.services.tenant_base import verify_cooldown_active

    s = Settings(_env_file=None, xianyu_cooldown_minutes=30)
    assert verify_cooldown_active(session, 1, s) is False  # 无验证记录 → 不冷却
    session.add(RunRecord(user_id=1, run_id="r1", kind="xianyu", status="failed",
                          detail="XianyuVerify: 闲鱼人机验证(滑块)", started_at=datetime.now()))
    session.commit()
    assert verify_cooldown_active(session, 1, s) is True   # 刚验证过 → 冷却中
    # 冷却期外的旧验证 → 不再冷却
    session.add(RunRecord(user_id=1, run_id="r0", kind="xianyu", status="failed",
                          detail="XianyuVerify: 闲鱼人机验证(滑块)",
                          started_at=datetime.now() - timedelta(hours=2)))
    session.commit()
    # 只查最近一条(在冷却内)仍为 True;把冷却设为 0 则永不冷却
    assert verify_cooldown_active(session, 1, Settings(_env_file=None, xianyu_cooldown_minutes=0)) is False


def _alert_settings():
    from config.settings import Settings

    return Settings(_env_file=None, is_dev=True)  # NullNotifier,不真发邮件


def test_alert_rules_crud(session) -> None:
    from app.services import alert_service

    r = alert_service.add_rule(session, 1, "weibo", "threshold", metric="growth", threshold=0.3)
    assert alert_service.list_rules(session, 1)[0]["rule_type"] == "threshold"
    assert alert_service.delete_rule(session, 1, r.id) is True
    assert alert_service.list_rules(session, 1) == []


def test_alert_threshold_and_cooldown(session) -> None:
    from app.db.models import AlertRecord
    from app.services import alert_service

    alert_service.add_rule(session, 1, "weibo", "threshold", metric="growth", threshold=0.3)
    s = _alert_settings()
    n = alert_service.evaluate(session, 1, "weibo", [{"key": "A", "growth": 0.5}], set(), s)
    assert n > 0
    rec = session.scalar(select(AlertRecord).where(AlertRecord.user_id == 1))
    assert rec and rec.keyword == "A"
    # 冷却期内,同一规则不再重复触发
    assert alert_service.evaluate(session, 1, "weibo", [{"key": "A", "growth": 0.5}], set(), s) == 0


def test_alert_send_failure_writes_no_phantom_record(session, monkeypatch) -> None:
    """发送失败不得落 AlertRecord,也不计入返回条数;成功后才落一条,避免幻影历史+重复堆积。"""
    from app.db.models import AlertRecord
    from app.services import alert_service

    class _N:
        ok = False

        def send(self, subject, body, context="", html=False):
            return _N.ok

    fake = _N()
    monkeypatch.setattr(alert_service, "get_user_notifier", lambda u, s: fake)
    monkeypatch.setattr(alert_service, "get_notifier", lambda s: fake)

    alert_service.add_rule(session, 1, "weibo", "threshold", metric="growth", threshold=0.3)
    s = _alert_settings()
    items = [{"key": "A", "growth": 0.5}]

    _N.ok = False  # 发送失败:无记录、返回 0、冷却不生效(下轮可干净重试)
    assert alert_service.evaluate(session, 1, "weibo", items, set(), s) == 0
    assert len(session.scalars(select(AlertRecord)).all()) == 0

    _N.ok = True  # 发送成功:落且仅落一条,返回 1
    assert alert_service.evaluate(session, 1, "weibo", items, set(), s) == 1
    assert len(session.scalars(select(AlertRecord)).all()) == 1


def test_alert_new(session) -> None:
    from app.services import alert_service

    alert_service.add_rule(session, 1, "douhot", "new")
    n = alert_service.evaluate(session, 1, "douhot", [{"key": "新词", "score": 1}], {"旧词"}, _alert_settings())
    assert n > 0


def test_alert_keyword_filter(session) -> None:
    from app.services import alert_service

    alert_service.add_rule(session, 1, "douhot", "new", keyword="B")
    n = alert_service.evaluate(session, 1, "douhot", [{"key": "A", "score": 1}], set(), _alert_settings())
    assert n == 0


def test_alert_fixed_time_normalizes_and_validates(session) -> None:
    """fixed_time 的 alert_time 在写入边界归一为零填充 HH:MM;非法/缺失拒绝(否则永不触发)。"""
    from app.services import alert_service

    # 缺前导零 → 归一为 09:00,与调度器 now.strftime("%H:%M") 可精确匹配
    r = alert_service.add_rule(session, 1, "weibo", "fixed_time", alert_time="9:00")
    assert r.alert_time == "09:00"
    # 全角冒号同样归一
    assert alert_service.add_rule(session, 1, "weibo", "fixed_time",
                                  alert_time="18：05").alert_time == "18:05"
    # 缺失 → 拒绝(定时规则无时间必永不触发)
    with pytest.raises(ValueError):
        alert_service.add_rule(session, 1, "weibo", "fixed_time", alert_time=None)
    # 无分隔/越界 → 拒绝
    for bad in ("0900", "25:00", "09:60", "abc"):
        with pytest.raises(ValueError):
            alert_service.add_rule(session, 1, "weibo", "fixed_time", alert_time=bad)
    # 非定时规则忽略 alert_time,不残留脏值
    assert alert_service.add_rule(session, 1, "weibo", "threshold",
                                  metric="growth", threshold=0.3, alert_time="9:00").alert_time is None


def test_admin_dashboard_and_users(session) -> None:
    from app import admin as admin_svc
    from app.db.models import User

    register_user(session, "adm@x.com", "p1234567", "adm")
    u = session.scalar(select(User).where(User.email == "adm@x.com"))
    u.role = "admin"
    session.commit()
    assert admin_svc.list_users(session, "")[0]["role"] == "admin"
    d = admin_svc.dashboard(session)
    assert d["counts"]["users"] >= 1
    assert d["today_runs"] == 0
    # 切换启用/禁用
    assert admin_svc.toggle_user(session, u.id)["enabled"] is False


def test_rbac_perms() -> None:
    from app import admin as admin_svc

    # admin 拥有全部
    for perm in ("users.delete", "users.import", "config.set", "users.toggle"):
        assert admin_svc.has_perm("admin", perm)
    # operator:可查/启停/导出,不可删/导入/改配置
    assert admin_svc.has_perm("operator", "users.toggle")
    assert admin_svc.has_perm("operator", "data.export")
    assert not admin_svc.has_perm("operator", "users.delete")
    assert not admin_svc.has_perm("operator", "users.import")
    assert not admin_svc.has_perm("operator", "config.set")
    # 普通用户无任何后台权限
    assert admin_svc.perms_for("user") == set()


def test_admin_insights_detects_burst(session) -> None:
    """智能体洞察:跨用户聚合,能识别"预测爆发"的关注词。"""
    from app.db.models import DouhotWatch, DouhotWatchSnap
    from app import admin as admin_svc

    # 用户1:加速上升词 → 应被标爆发
    session.add(DouhotWatch(user_id=1, list_type="word", keyword="爆点"))
    for v in [1000, 1100, 1300, 1800, 2600]:
        session.add(DouhotWatchSnap(user_id=1, list_type="word", keyword="爆点", score=v, rank_now=1))
    # 用户2:回落词 → 不标爆发
    session.add(DouhotWatch(user_id=2, list_type="word", keyword="退潮"))
    for v in [2000, 1500, 1000, 500]:
        session.add(DouhotWatchSnap(user_id=2, list_type="word", keyword="退潮", score=v, rank_now=1))
    session.commit()

    out = admin_svc.insights(session)
    assert out["stats"]["watch_keywords"] == 2
    assert out["stats"]["burst"] >= 1
    burst_keywords = {b["keyword"] for b in out["burst"]}
    assert "爆点" in burst_keywords
    assert "退潮" not in burst_keywords  # 回落的不进爆发榜


def test_platform_agent_weibo_and_xianyu(session) -> None:
    """多平台智能体:微博热度序列 / 闲鱼想要数序列 都能判趋势+预测。"""
    from datetime import date, datetime, timedelta
    from app.db.models import WeiboHotItem, XianyuDaily

    # 微博:一个词热度逐步走高
    base = date.today() - timedelta(days=1)
    for i, h in enumerate([1000, 1200, 1600, 2400]):
        session.add(WeiboHotItem(user_id=1, title="冲榜词", heat=h, rank=1,
                                 captured_at=datetime.now().replace(hour=8) + timedelta(hours=i)))
    # 闲鱼:一个商品想要数逐日走高
    for i, w in enumerate([5, 8, 14, 22]):
        session.add(XianyuDaily(user_id=1, item_id="it1", title="教程", snap_date=(base + timedelta(days=i)).isoformat(),
                                want_count=w, category="教程"))
    session.commit()

    out = tenant.platform_agent(session, 1)
    assert out["weibo"] and out["weibo"][0]["title"] == "冲榜词"
    assert out["weibo"][0]["trend_label"] == "上升期"
    assert out["xianyu"][0]["growth"] is not None and out["xianyu"][0]["growth"] > 0
    # 都有预测值
    assert out["weibo"][0]["forecast_next"] is not None


def test_weekly_summary_includes_insight(session) -> None:
    """周度洞察摘要应包含关注词趋势 + 微博/闲鱼预测。"""
    from datetime import datetime, timedelta
    from config.settings import Settings
    from app.db.models import DouhotWatch, DouhotWatchSnap, WeiboHotItem
    from app.services import alert_service

    session.add(DouhotWatch(user_id=1, list_type="word", keyword="爆发词"))
    for i, v in enumerate([1000, 1200, 1400, 2000, 3000]):
        session.add(DouhotWatchSnap(user_id=1, list_type="word", keyword="爆发词", score=v,
                                    rank_now=1, captured_at=datetime.now() - timedelta(days=6, hours=-i)))
    session.add(WeiboHotItem(user_id=1, title="冲榜", heat=1000, rank=1, captured_at=datetime.now() - timedelta(days=1)))
    session.add(WeiboHotItem(user_id=1, title="冲榜", heat=3000, rank=1, captured_at=datetime.now()))
    session.commit()

    text = tenant.build_weekly_summary(session, 1, Settings(_env_file=None, smtp_host="smtp.qq.com"))
    assert "本周热点洞察" in text
    assert "爆发词" in text
    assert ("微博" in text or "冲榜" in text)


def test_alerts_list_includes_section(session) -> None:
    """告警列表返回结构含 section(供大屏滚动条显示平台)。"""
    from datetime import datetime
    from app.db.models import AlertRecord

    session.add(AlertRecord(user_id=1, section="douhot", keyword="词", reason="新增 词", triggered_at=datetime.now()))
    session.commit()
    # 直接查服务层确保字段存在
    from app.services import tenant
    # alerts_list 在 platform 路由层,这里验证 AlertRecord.section 可读
    row = session.scalar(select(AlertRecord).where(AlertRecord.user_id == 1))
    assert row.section == "douhot"


def test_healthz_reports_app_version() -> None:
    """/healthz 的版本应来自共享 APP_VERSION,避免与 FastAPI 元数据脱节。"""
    from app import APP_VERSION
    from fastapi.testclient import TestClient
    from app.platform import create_app

    with TestClient(create_app()) as c:
        assert c.get("/healthz").json()["version"] == APP_VERSION


def test_retry_failed_runs_covers_wechat(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """保底重试:wechat_listen 失败也要被自动重试(此前 runners 缺失直接跳过)。"""
    from datetime import datetime, timedelta
    from app.db.models import RunRecord
    from app.services import tenant
    from app.admin import retry_failed_runs

    session.add(RunRecord(user_id=1, run_id="test001", kind="wechat_listen", status="failed",
                          detail="test failure", retry_count=0,
                          started_at=datetime.now() - timedelta(hours=2)))
    session.commit()

    called = []
    from app.services import wechat_monitor
    monkeypatch.setattr(wechat_monitor, "run_wechat_listen",
                        lambda db, uid, settings=None: called.append(uid))
    # retry_failed_runs 内部用 get_session_local() 拿自己的会话 → 指向测试 session
    # retry_failed_runs 用 get_session_local() 自建会话——让它指向本测试的内存库
    import app.db as appdb
    test_engine = sessionmaker(bind=session.get_bind())
    monkeypatch.setattr(appdb, "get_session_local", lambda: test_engine)
    monkeypatch.setattr(tenant, "run_weibo", lambda db, uid, settings=None: None)
    monkeypatch.setattr(tenant, "run_xianyu", lambda db, uid, settings=None: None)
    monkeypatch.setattr(tenant, "run_douhot", lambda db, uid, settings=None: None)

    retry_failed_runs(max_retry=3)
    assert called == [1]  # wechat_listen 失败被重试了


def test_retry_failed_runs_skips_disabled_user(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """禁用用户的失败记录不被自动重试:封禁即停推——retry→run_*→alert_service.evaluate
    会按用户启用的 AlertRule 复活其推送链路。同时验证 enabled 用户仍重试、
    无对应 User 行的孤儿记录维持旧行为(仍重试),与 due_schedules 的 notin_ 口径一致。"""
    from datetime import datetime, timedelta
    from app.db.models import RunRecord, User
    from app.services import tenant, wechat_monitor
    from app.admin import retry_failed_runs

    session.add_all([
        User(id=1, username="u1", password_hash="x", enabled=True),
        User(id=2, username="u2", password_hash="x", enabled=False),
    ])
    now = datetime.now() - timedelta(hours=2)
    for uid in (1, 2, 99):  # 1=启用 2=禁用 99=孤儿(无 User 行)
        session.add(RunRecord(user_id=uid, run_id=f"r{uid}", kind="wechat_listen",
                              status="failed", detail="x", retry_count=0, started_at=now))
    session.commit()

    called: list[int] = []
    monkeypatch.setattr(wechat_monitor, "run_wechat_listen",
                        lambda db, uid, settings=None: called.append(uid))
    monkeypatch.setattr(tenant, "run_weibo", lambda db, uid, settings=None: None)
    monkeypatch.setattr(tenant, "run_xianyu", lambda db, uid, settings=None: None)
    monkeypatch.setattr(tenant, "run_douhot", lambda db, uid, settings=None: None)
    import app.db as appdb
    monkeypatch.setattr(appdb, "get_session_local",
                        lambda: sessionmaker(bind=session.get_bind()))

    retry_failed_runs(max_retry=3)
    assert 2 not in called  # 禁用用户不重试
    assert 1 in called      # 启用用户仍重试
    assert 99 in called     # 孤儿记录维持旧行为


def test_retry_failed_runs_dedups_per_user_kind(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """重试候选按 (user_id, kind) 去重取最新一条:同用户同板块的多条 failed
    (run_* 重试失败会再落一条 retry_count=0 的新子记录)只重跑最新那条,
    避免子记录长期霸占 limit 窗口把其它租户挤出重试队列。"""
    from datetime import datetime, timedelta
    from app.db.models import RunRecord
    from app.services import tenant, wechat_monitor
    from app.admin import retry_failed_runs

    base = datetime.now() - timedelta(hours=2)
    # 用户1 wechat_listen 有 3 条 failed(旧中新),用户2 douhot 有 1 条
    session.add_all([
        RunRecord(user_id=1, run_id="old", kind="wechat_listen", status="failed",
                  detail="old", retry_count=0, started_at=base),
        RunRecord(user_id=1, run_id="mid", kind="wechat_listen", status="failed",
                  detail="mid", retry_count=0, started_at=base + timedelta(minutes=1)),
        RunRecord(user_id=1, run_id="new", kind="wechat_listen", status="failed",
                  detail="new", retry_count=0, started_at=base + timedelta(minutes=2)),
        RunRecord(user_id=2, run_id="d1", kind="douhot", status="failed",
                  detail="x", retry_count=0, started_at=base),
    ])
    session.commit()

    listen_calls: list[int] = []
    monkeypatch.setattr(wechat_monitor, "run_wechat_listen",
                        lambda db, uid, settings=None: listen_calls.append(uid))
    monkeypatch.setattr(tenant, "run_douhot", lambda db, uid, settings=None: None)
    import app.db as appdb
    monkeypatch.setattr(appdb, "get_session_local",
                        lambda: sessionmaker(bind=session.get_bind()))

    retry_failed_runs(max_retry=3)
    # 用户1 的 3 条同板块记录合并为一次重试(仅最新那条入选);用户2 douhot 一次
    assert listen_calls == [1]
    # ★ 2026-10-19:一次成功重试后,同链**更早的 failed 一并关闭** ——
    # 否则下一条会在 30 分钟后成为新候选、被逐条重放(抖音 04:31/05:01/05:31/06:01
    # 连续 4 次重试、随后 12:10 触发 verify_check 就是这么来的)。
    from sqlalchemy import select as _select
    old = session.scalar(_select(RunRecord).where(RunRecord.run_id == "old"))
    assert old.status == "recovered"
    assert "superseded_by_retry" in (old.detail or ""), "关闭要留痕,不许静默消失"


def test_retry_run_marks_recovered(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """手动 retry_run 成功后必须把该记录置 recovered,否则会被自动重试再跑一遍。"""
    from datetime import datetime, timedelta
    from app.db.models import RunRecord
    from app.services import tenant
    from app.admin import retry_run

    run = RunRecord(user_id=1, run_id="m1", kind="weibo", status="failed",
                    detail="boom", retry_count=0, started_at=datetime.now())
    session.add(run)
    session.commit()
    monkeypatch.setattr(tenant, "run_weibo", lambda db, uid, settings=None: None)

    res = retry_run(session, str(run.id), settings=object())
    assert res["ok"] is True
    session.refresh(run)
    assert run.status == "recovered"


def test_retry_run_keeps_record_failed_when_previous_round_still_running(
        session, monkeypatch: pytest.MonkeyPatch) -> None:
    """重跑撞上"上一轮监听还在跑"不算成功:旧 failed 记录必须保持原样等下次重试。

    回归:`retry_run` 以前只要 runner 不抛异常就把记录标 recovered,于是被并发挡下的
    那次重跑等于什么都没做,却把真实的失败债一起销掉了。
    """
    from datetime import datetime
    from app.db.models import RunRecord
    from app.services import wechat_monitor
    from app.admin import retry_run

    run = RunRecord(user_id=1, run_id="w1", kind="wechat_listen", status="failed",
                    detail="boom", retry_count=0, started_at=datetime.now())
    session.add(run)
    session.commit()
    monkeypatch.setattr(wechat_monitor, "run_wechat_listen",
                        lambda db, uid, settings=None: {"status": "skipped", "reason": "running"})

    res = retry_run(session, str(run.id), settings=object())
    assert res["ok"] is False and "执行中" in res["msg"]
    session.refresh(run)
    assert run.status == "failed" and (run.retry_count or 0) == 0


def test_retry_run_supports_baidu(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """手动 retry_run 与自动重试共用同一张 runners 表:baidu 不再报"未知板块"。"""
    from datetime import datetime
    from app.db.models import RunRecord
    from app.services import tenant
    from app.admin import retry_run

    run = RunRecord(user_id=1, run_id="b1", kind="baidu", status="failed",
                    detail="boom", retry_count=0, started_at=datetime.now())
    session.add(run)
    session.commit()
    monkeypatch.setattr(tenant, "run_baidu", lambda db, uid, settings=None: None)

    res = retry_run(session, str(run.id), settings=object())
    assert res["ok"] is True


def test_manual_retry_respects_instance_role(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """★★ **2026-11-23**:管理员手点「重试」也走同一道归属护栏。

    事故形状:远程(`SCHEDULER_ROLE=hotspot`)上点一次闲鱼 → 没装浏览器的容器里失败 →
    留下一条失败记录 → `retry_failed_runs` 每 30 分钟捞起来重跑(用户 4,249 条)。
    手动重试是这条永动机的**点火开关**,不挡就等于护栏只修了一半。

    钉住性质:本实例不管的 kind **一次都不许调 runner**,并且**要能说清原因**
    (回给管理端的 `msg` 必须提到角色,不能只说"失败")。
    """
    import types
    from datetime import datetime

    from app.admin import retry_run
    from app.db.models import RunRecord
    from app.services import tenant

    run = RunRecord(user_id=1, run_id="x1", kind="xianyu", status="failed",
                    detail="boom", retry_count=0, started_at=datetime.now())
    session.add(run)
    session.commit()

    calls: list[int] = []
    monkeypatch.setattr(tenant, "run_xianyu", lambda db, uid, settings=None: calls.append(1))

    res = retry_run(session, str(run.id),
                    settings=types.SimpleNamespace(scheduler_role="hotspot"))
    assert calls == [], f"热点侧不许手动重试闲鱼:{calls}"
    assert res["ok"] is False and "hotspot" in res["msg"], res
    assert session.get(RunRecord, run.id).status == "failed", "别把本机的失败标成 recovered"

    #: 角色对了就该照常跑(别一刀切掉)
    res = retry_run(session, str(run.id),
                    settings=types.SimpleNamespace(scheduler_role="wechat"))
    assert calls == [1] and res["ok"] is True


def test_manual_wechat_listen_respects_instance_role(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """★★ **2026-11-23**:`POST /api/wechat/listen` 也要问归属。

    公众号监听靠的是**本机的微信读书凭据与浏览器档案**;远程(`hotspot`)上点一次
    只会失败一次并留下一条失败记录,而 `retry_failed_runs` 会把它反复捞起来重跑
    —— 与闲鱼那起事故(用户 4,249 条)完全同形。所以手动入口必须和
    `collect_tick` 用同一个判据,并回 **409**(不是 500:这不是采挂了)。
    """
    import types

    from fastapi import HTTPException

    from app.api import wechat as wechat_api
    from app.services import wechat_monitor

    called: list[int] = []
    monkeypatch.setattr(wechat_monitor, "run_wechat_listen",
                        lambda db, uid: called.append(uid) or {"ok": True})

    import config.settings as settings_mod

    st = types.SimpleNamespace(scheduler_role="hotspot")
    monkeypatch.setattr(settings_mod, "get_settings", lambda: st)

    user = types.SimpleNamespace(id=1)
    with pytest.raises(HTTPException) as ei:
        wechat_api.wechat_listen(user=user, db=session)
    assert ei.value.status_code == 409 and "hotspot" in str(ei.value.detail)
    assert called == [], f"热点侧不许手动跑公众号监听:{called}"

    #: 本机角色下照常跑(别把真功能一起挡掉)
    monkeypatch.setattr(settings_mod, "get_settings",
                        lambda: types.SimpleNamespace(scheduler_role="wechat"))
    out = wechat_api.wechat_listen(user=user, db=session)
    assert out == {"ok": True} and called == [1]


def test_admin_data_browse_and_alert_trend_clamp_bounds(session) -> None:
    """管理台 days/limit 整数入参钳制:超大值不再一次性把全表载入内存/建超大数组,
    负数不再触发 MySQL `Incorrect arguments to LIMIT`。"""
    from app.admin import alert_trend, data_browse

    # limit 极大 → 实际下推被钳到 500;负数/0 → 至少 1(不报错、不"不限")
    assert data_browse(session, "weibo", limit=9_999_999) == []
    assert data_browse(session, "weibo", limit=-1) == []
    assert data_browse(session, "weibo", limit=0) == []
    # days 极大 → 钳到 365 条;非法 → 落到下限不抛 OverflowError
    assert len(alert_trend(session, days=700000)) == 365
    assert len(alert_trend(session, days=-5)) == 1


def test_admin_csv_export_neutralizes_formula_injection(session) -> None:
    """导出 CSV 对以 = + - @ 开头的用户可控单元格前置单引号,防 Excel/WPS 打开时公式/DDE 执行。"""
    from datetime import datetime

    from app.db.models import AlertRecord, User
    from app.admin import export_alerts, export_users

    session.add(User(id=1, username="=cmd|'/c calc'!A0", email="+evil@x.com",
                     password_hash="x", role="user"))
    session.add(AlertRecord(user_id=1, section="weibo", keyword="@SUM(1+1)",
                            reason="-1+1", triggered_at=datetime.now()))
    session.commit()
    users_csv = export_users(session)
    alerts_csv = export_alerts(session)
    assert "'=cmd" in users_csv           # = 前缀被中和
    assert "'+evil@x.com" in users_csv    # + 前缀被中和
    assert "'@SUM(1+1)" in alerts_csv     # @ 前缀被中和
    assert "'-1+1" in alerts_csv          # - 前缀被中和


def test_admin_import_users_role_not_written_as_username(session) -> None:
    """批量导入 email,pwd,role:role 不能当成 username 传入 register_user。

    回归:旧代码 `register_user(db, email, pwd, role)` 把角色串写进 username,
    第二个同角色用户因 username 唯一校验撞 409 被静默跳过。"""
    from sqlalchemy import select

    from app.db.models import User
    from app.admin import import_users

    res = import_users(session, "u1@x.com,Passw0rd!x,editor\nu2@x.com,Passw0rd!x,editor")
    assert res == {"created": 2, "skipped": 0}
    users = {u.email: u for u in session.scalars(select(User)).all()}
    assert users["u1@x.com"].username == "u1"       # 用户名回落邮箱前缀,非"editor"
    assert users["u2@x.com"].username == "u2"
    assert users["u1@x.com"].role == "editor" and users["u2@x.com"].role == "editor"




def test_xianyu_refresh_token_not_truncated(monkeypatch) -> None:
    """_refresh 回归(2026-10-01):不得截断 jar 里的 _m_h5_tk(旧 bug 把 hex_时间戳
    覆盖成 32 位前缀→网关 ILLEGAL→刷新死循环;扫码会话无初始令牌才暴露)。"""
    from app.services.xianyu import XianyuClient

    c = XianyuClient("unb=1; cookie2=c2")
    # 模拟网关下发完整令牌(curl_cffi 已自动吸进 jar)
    c.session.cookies.set("_m_h5_tk", "a" * 32 + "_1790781013725", domain=".goofish.com")

    class _R:
        pass
    # 1) 完整形态 → True,且**不回写**(jar 值保持完整)
    assert c._refresh(_R()) is True
    assert c.session.cookies.get("_m_h5_tk", domain=".goofish.com") == "a" * 32 + "_1790781013725"
    # 2) 残值(无时间戳) → False,不误判可用
    c.session.cookies.set("_m_h5_tk", "a" * 32, domain=".goofish.com")
    assert c._refresh(_R()) is False


def test_shutdown_closes_browser_singleton(monkeypatch) -> None:
    """关停流程必须关掉闲鱼浏览器的**进程级单例**(2026-10-03 接线)。

    ⚠️ 背景(全项目审查发现):`xianyu_browser.get_client()` 建的是模块级单例
    (`_ThreadBoundClient`:一个 Playwright 浏览器 + 一个专用线程池),而它的 `close_client()`
    **此前全项目无人调用** —— 连 `lifespan` 也没有。于是每次重启/退出都不显式关闭浏览器,
    Windows 上容易留下不受管的孤儿 chromium 进程。这不是"死代码",是**"该调没调"**。

    本测试钉两件事:① 关停确实调到了它;② 关停阶段的异常**不外抛**(不能因此卡住进程退出)。
    """
    from app import platform as platform_mod
    from app.services import xianyu_browser

    called: list[int] = []
    monkeypatch.setattr(xianyu_browser, "close_client", lambda: called.append(1))
    platform_mod._close_browser_clients()
    assert called == [1], "关停没有调用 close_client —— 浏览器单例又没人管了"

    def _boom() -> None:
        raise RuntimeError("模拟关闭失败")

    monkeypatch.setattr(xianyu_browser, "close_client", _boom)
    platform_mod._close_browser_clients()          # 不得外抛


# ---- 启动守卫:未配置 DATABASE_URL 的判定 ----
def test_未配置_DATABASE_URL_的判据按来源而不是按值(monkeypatch) -> None:
    """★★ **2026-11-23**:远程 compose 里显式注入

        DATABASE_URL=mysql+pymysql://redu:redu@mysql:3306/redu?charset=utf8mb4

    而它**与 `Settings` 的默认值逐字相同** ⇒ 旧判据(`值 == 默认值`)每次启动都误报
    「未配置 DATABASE_URL」。误报的代价是真正漏配时那条告警已经没人看了。

    ✅ 正确判据是**值从哪来**:`model_fields_set` 里有它 ⇒ 有人配过(env 或 `.env`),
    哪怕值刚好等于默认值;没有 ⇒ 真的是默认值。
    """
    from config.settings import Settings

    from app.platform import _database_url_configured

    default = Settings.model_fields["database_url"].default

    # ① 显式配置成**与默认值逐字相同** —— 这才是远程实例的真实形状,不许报
    explicit_same = Settings(_env_file=None, database_url=default)
    assert _database_url_configured(explicit_same) is True, (
        "显式配了 DATABASE_URL(值恰好等于默认值)却被判成未配置 ⇒ 每次启动都误报")

    # ② 真的一点没配(env 已被 conftest 摘干净,这里再钉死一遍)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    bare = Settings(_env_file=None)
    assert "database_url" not in bare.model_fields_set
    assert _database_url_configured(bare) is False, "真没配时必须照旧告警"


def test_instance_info_reports_section_ownership() -> None:
    """`GET /api/instance`(2026-10-02):前端据此在导航上标出"不归本机采"的板块 ——

    两端部署各有独立库,本机不采微博/抖音/百度,那些页面照常能打开、里面却是**3 天前的
    旧数据**(实测 73~82h),不标出来会被误以为在更新。
    """
    from app.api.misc import instance_info

    out = instance_info(user=None)          # 依赖注入的参数,单元测试直接传 None
    assert out["scheduler_role"]
    assert set(out["sections"]) >= {"wechat", "xianyu", "weibo", "douhot", "baidu"}
    for sec, info in out["sections"].items():
        assert info["owner"] in ("wechat", "hotspot"), sec
        assert isinstance(info["owned"], bool), sec
    # 归属映射必须与调度器护栏**同源**(不另立一份):本机 wechat 角色下闲鱼归自己、微博不归
    if out["scheduler_role"] == "wechat":
        assert out["sections"]["xianyu"]["owned"] is True
        assert out["sections"]["weibo"]["owned"] is False


def test_retry_failed_runs_covers_douyin_leads(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """★ **2026-10-06**:`douyin_leads` 原先**不在重试表里**,而它是**每天只跑 1 轮**的
    低频作业 ⇒ **一次失败要等第二天**.

    10-06 11:00 就撞上了:MediaCrawler 的 Playwright 访问 douyin.com **超时 30 秒**
    (纯网络抖动,前后两天同一作业都正常),结果**整天的抖音线索全没了**。
    注意:**这不是额度问题** —— 调 `douyin_leads_transfer_limit` 治不了它。

    这条同时钉住两个容易漏的点:
      ① 它**必须在 `_retry_runners()` 里**(否则 `retry_failed_runs` 直接 `continue` 跳过);
      ② 重试要**重跑同一个类目**且 **`advance=False`** —— 否则失败那轮白跳过一个类目,
         而"每类都要覆盖到"正是轮换的意义(与 `wechat_listen` 的 `batch_index` 同一条纪律)。

    ★ 2026-12-08:线索链曾**上云**;★ 2026-12-11 **回迁本机**(`KIND_SECTION` → wechat)。
    本机 `.env` 是 `SCHEDULER_ROLE=wechat`,语义上就已是归属侧;测试仍显式钉住角色
    (别读到别的环境),语义是"归属侧实例重试自己那块链"。
    """
    from datetime import datetime, timedelta

    from config.settings import Settings

    from app.admin import retry_failed_runs
    from app.db.models import RunRecord
    from app.services import douyin_leads, tenant

    monkeypatch.setattr("config.settings.get_settings",
                        lambda: Settings(_env_file=None, scheduler_role="hotspot"))
    session.add(RunRecord(user_id=1, run_id="dy001", kind="douyin_leads", status="failed",
                          detail="douyin: douyin 退出码 1: Timeout 30000ms exceeded",
                          retry_count=0, started_at=datetime.now() - timedelta(hours=2)))
    session.commit()

    calls: list[dict] = []
    monkeypatch.setattr(douyin_leads, "run_douyin_leads",
                        lambda db, uid, settings=None, **kw: calls.append(
                            {"uid": uid, **kw}) or 0)

    import app.db as appdb
    test_engine = sessionmaker(bind=session.get_bind())
    monkeypatch.setattr(appdb, "get_session_local", lambda: test_engine)
    for name in ("run_weibo", "run_xianyu", "run_douhot", "run_baidu"):
        monkeypatch.setattr(tenant, name, lambda db, uid, settings=None: None)

    retry_failed_runs(max_retry=3)

    assert calls, "douyin_leads 的失败没被重试 —— 它不在 _retry_runners() 里?"
    assert calls[0]["uid"] == 1
    assert calls[0].get("advance") is False, \
        "重试**不能**推进类目轮换游标(否则失败那轮白跳一个类目)"
    # detail 里没有 `类目X` 时传 None(由 run_douyin_leads 自己去取当前类目),不应报错
    assert "category" in calls[0]


def test_retry_douyin_leads_重跑同一个类目(session, monkeypatch: pytest.MonkeyPatch) -> None:
    """detail 里带 `类目影视` 时,重试必须**带着这个类目**重跑(不是取当前类目)。

    ★ 2026-12-08:同 `test_retry_failed_runs_covers_douyin_leads` —— 线索链归归属侧,
    必须钉住归属侧角色才走得到重试主体。★ 2026-12-11 **回迁本机** ⇒ 归属侧是 wechat。
    """
    from datetime import datetime, timedelta

    from config.settings import Settings

    from app.admin import retry_failed_runs
    from app.db.models import RunRecord
    from app.services import douyin_leads, tenant

    monkeypatch.setattr("config.settings.get_settings",
                        lambda: Settings(_env_file=None, scheduler_role="hotspot"))

    session.add(RunRecord(user_id=1, run_id="dy002", kind="douyin_leads", status="failed",
                          detail="douyin 类目影视 词7(其中外部1) 线索14 新群2/群3/链8",
                          retry_count=0, started_at=datetime.now() - timedelta(hours=2)))
    session.commit()

    calls: list[dict] = []
    monkeypatch.setattr(douyin_leads, "run_douyin_leads",
                        lambda db, uid, settings=None, **kw: calls.append(kw) or 0)
    import app.db as appdb
    monkeypatch.setattr(appdb, "get_session_local",
                        lambda: sessionmaker(bind=session.get_bind()))
    for name in ("run_weibo", "run_xianyu", "run_douhot", "run_baidu"):
        monkeypatch.setattr(tenant, name, lambda db, uid, settings=None: None)

    retry_failed_runs(max_retry=3)
    assert calls and calls[0].get("category") == "影视", f"应当重跑失败那个类目:{calls}"


@pytest.mark.parametrize("manual", [False, True], ids=["auto", "manual"])
@pytest.mark.parametrize("outcome", [
    "zero_budget", "mixed_zero_budget", "douyin_disabled", "cooldown", "failed",
    "commit_failed", "empty", "mixed_empty",
])
def test_retry_douyin_resource_round_requires_completed_search(
        session, monkeypatch: pytest.MonkeyPatch, manual: bool, outcome: str) -> None:
    from datetime import datetime, timedelta

    from sqlalchemy.orm import Session

    import app.db as appdb
    from app import admin
    from app.db.models import RunRecord
    from app.services import category_topics, douyin_leads, douyin_protocol_source, mediacrawler_source
    from config.settings import Settings

    zero_budget = outcome in ("zero_budget", "mixed_zero_budget")
    platforms = {"mixed_zero_budget": "douyin,kuaishou", "douyin_disabled": "kuaishou",
                 "mixed_empty": "kuaishou,douyin"}.get(outcome, "douyin")
    st = Settings(_env_file=None, leads_platforms=platforms,
                  douyin_leads_keywords=0 if zero_budget else 2, douyin_leads_use_protocol=False,
                  douyin_cdp_enabled=False, douyin_retry_skip_in_cooldown=False)
    monkeypatch.setattr("config.settings.get_settings", lambda: st)
    monkeypatch.setattr(appdb, "get_session_local", lambda: sessionmaker(bind=session.get_bind()))
    monkeypatch.setattr(douyin_leads, "hot_seed_words", lambda *a, **k: [])
    monkeypatch.setattr(douyin_protocol_source, "account_keys", lambda *a: ["douyin"])
    monkeypatch.setattr(douyin_protocol_source, "in_verify_cooldown", lambda *a, **k: outcome == "cooldown")
    monkeypatch.setattr(douyin_leads, "_browser_probe_allowed", lambda *a: False)
    searched: list[tuple[str, list[str]]] = []

    def crawl(platform: str, keywords: list[str], *, cookie: str, user_id: int) -> list[dict]:
        searched.append((platform, list(keywords)))
        if outcome == "failed":
            raise RuntimeError("模拟搜索失败")
        return []

    monkeypatch.setattr(mediacrawler_source, "crawl", crawl)
    detail = "douyin: 类目影视 运行超时"
    failed_at = datetime.now() - timedelta(hours=2)
    older_details = {
        "older-resource": "douyin: 类目问卷 运行超时",
        "older-kuaishou": "kuaishou: 运行超时",
        "older-dagua": "[专轮] douyin: 运行超时",
    } if outcome == "mixed_empty" else {}
    session.add_all(RunRecord(user_id=1, run_id=key, kind="douyin_leads", status="failed",
                              detail=text, started_at=failed_at - timedelta(minutes=1))
                    for key, text in older_details.items())
    session.flush()
    old = RunRecord(user_id=1, run_id="resource-retry", kind="douyin_leads", status="failed",
                    detail=detail, retry_count=0, started_at=failed_at)
    session.add(old)
    session.commit()
    cursor = category_topics.current_index(session)
    old_id = old.id

    if outcome == "commit_failed":
        commit = Session.commit

        def commit_round(db: Session) -> None:
            if any(isinstance(row, RunRecord) and row.status == "success" for row in db.new):
                db.flush()
                raise RuntimeError("模拟成功记录提交失败")
            commit(db)

        monkeypatch.setattr(Session, "commit", commit_round)

    completed = outcome in ("empty", "mixed_empty")
    if manual:
        result = admin.retry_run(session, str(old_id), st)
        assert result["ok"] is completed
    else:
        assert admin.retry_failed_runs() == {"retried": int(completed)}
        if outcome == "mixed_zero_budget":
            assert admin.retry_failed_runs() == {"retried": 0}

    with Session(session.get_bind()) as reader:
        row = reader.get(RunRecord, old_id)
        assert (row.status, row.retry_count) == ("recovered" if completed else "failed", 0)
        if not completed:
            assert row.detail == detail
        assert category_topics.current_index(reader) == cursor
        for key in older_details:
            older = reader.scalar(select(RunRecord).where(RunRecord.run_id == key))
            assert older.status == ("recovered" if key == "older-resource" and not manual else "failed")
        new = reader.scalars(select(RunRecord).where(RunRecord.id > old_id)).all()
        if zero_budget or outcome == "douyin_disabled":
            assert not searched and not new
        elif outcome == "cooldown":
            assert not searched and len(new) == 1 and new[0].status == "skipped"
        else:
            assert searched == [("douyin", ["短剧", "漫剧"])]
            assert len(new) == 1 and "类目影视" in new[0].detail
            assert new[0].status == ("success" if completed else "failed")
            if outcome == "commit_failed":
                assert "模拟成功记录提交失败" in new[0].detail


def test_run_douhot_用文件里的新cookie自愈(session, tmp_path, monkeypatch) -> None:
    """★ **库里的 cookie 过期时,自动改用 `DOUHOT_COOKIE_FILE` 里那份并重试**(2026-11-01)。

    当天实况:运维把新 cookie **写进了文件**,可运行时优先读**加密库**,
    库里还躺着 09-09 的旧凭据 ⇒ 连续 24 轮 `DouhotAuthError`,而用文件那份手工一跑就通。

    ★★ 2026-12-08 订正断言方向:**自愈只许写 `douhot` 键**。旧版这条断言写的是
    `get_cookie(..., "douyin") == "FRESH-COOKIE"` —— 那正是事故本身:文件里是热点宝的
    匿名 cookie,被写进 `douyin` 键 ⇒ 抖音搜索登录态(含 UIFID)被覆盖 ⇒ 每轮 2483。
    老库只有 `douyin` 行时,它该被**只读**回落到热点宝用,**永远不被热点宝写**。
    """
    from config.settings import Settings

    from app.db.models import DouhotWord
    from app.services import alert_service as alert_mod
    from app.services import douhot as douhot_mod
    from app.services.cookie_store import get_cookie

    f = tmp_path / "douhot_cookie.txt"
    f.write_text("FRESH-COOKIE", encoding="utf-8")
    settings = Settings(_env_file=None, douhot_cookie_file=str(f))

    cookie_store.set_cookie(session, 1, "douyin", "STALE-COOKIE")
    calls: list[str] = []

    def _fetch(cookie, settings_=None):
        calls.append(cookie)
        if cookie == "STALE-COOKIE":
            raise douhot_mod.DouhotAuthError("热点宝 Cookie 已失效:用户未登录")
        return [{"title": "新词", "score": 1.0}]

    monkeypatch.setattr(douhot_mod, "fetch_content_words", _fetch)
    monkeypatch.setattr(alert_mod, "evaluate", lambda *a, **k: 0)
    monkeypatch.setattr(tenant, "_record_douhot_watch_snaps", lambda *a, **k: None)

    tenant.run_douhot(session, 1, settings=settings)

    assert calls == ["STALE-COOKIE", "FRESH-COOKIE"]
    #: 自愈写回的是热点宝自己的键;抖音搜索那枚**一个字符都不许动**
    assert get_cookie(session, 1, "douhot") == "FRESH-COOKIE"
    assert get_cookie(session, 1, "douyin") == "STALE-COOKIE"
    assert {r.title for r in session.scalars(select(DouhotWord)).all()} == {"新词"}
