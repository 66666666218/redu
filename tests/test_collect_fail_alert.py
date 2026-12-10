"""采集失败告警(`check_collect_failures`)的回归测试(2026-10-04)。

**这条 bug 是"作业心跳"上线十分钟后抓到的**:心跳里赫然一行
`collect_failed_alert: 跑了 1 次 / 错 1 次` + `UnmappedInstanceError:
Class 'builtins.NoneType' is not mapped` —— 也就是**"采集失败告警"这条链根本没在工作**。

根因:恢复确认那段(**最常见**的分支:有恢复、当前没坏)里,`db.delete(row)` 用的是
**上一个扫描循环遗留的 `row`**。最后一对恰好没有告警行时它是 `None`,`db.delete(None)`
当场抛 `UnmappedInstanceError`,整个作业崩掉;多对恢复时还会反复删同一行。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db.database import Base  # noqa: E402
from app.db import models  # noqa: F401,E402
from app.db.models import FeishuAlert, RunRecord, User  # noqa: E402
from app.services import alert_service  # noqa: E402
from config.settings import Settings  # noqa: E402


@pytest.fixture()
def session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    db = sessionmaker(bind=eng)()
    db.add(User(id=1, username="u1", email="u1@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


@pytest.fixture()
def stub_send(monkeypatch):
    """别真发飞书,记下发了什么。

    ⚠️ `check_collect_failures` 是**函数内**导入 `FeishuClient` 的
    (`from app.services.feishu_client import ...`),所以补丁要打在**那个模块**上,
    打在 `alert_service` 上会 AttributeError(实测)。
    """
    sent: list[str] = []

    class _C:
        def __init__(self, *a, **k) -> None: ...
        def send(self, msg, *a, **k):
            sent.append(str(msg))
            return True

    monkeypatch.setattr("app.services.feishu_client.FeishuClient", _C)
    return sent


def _s() -> Settings:
    return Settings(_env_file=None, feishu_webhook="https://example.com/hook",
                    feishu_alert_cooldown_hours=6)


def _runs(session, kind: str, n_failed: int, last_ok: bool = True) -> None:
    """造 n 条 failed + 可选一条"最近成功"(让该板块**当前不算坏**,从而走进恢复分支)。"""
    from datetime import datetime, timedelta
    base = datetime.now() - timedelta(hours=3)
    for i in range(n_failed):
        session.add(RunRecord(user_id=1, run_id=f"{kind}-f{i}", kind=kind, status="failed",
                              detail="boom", started_at=base + timedelta(minutes=i)))
    if last_ok:
        session.add(RunRecord(user_id=1, run_id=f"{kind}-ok", kind=kind, status="success",
                              detail="ok", started_at=datetime.now()))
    session.commit()


def test_recovery_path_does_not_crash_on_trailing_pair_without_alert(
        session, stub_send, monkeypatch) -> None:
    """⚠️ **核心回归**:扫描顺序里**最后一对没有告警行**时,恢复分支不得崩。

    构造:两个板块都"曾有失败、现在已好"(→ 都进入待扫描集合),但只有 `aaa` 有告警行,
    `zzz` 没有 —— 排序后 `zzz` 在最后,于是**遗留变量 `row` 是 `None`**。
    旧代码在这一步 `db.delete(None)` → `UnmappedInstanceError` → 整个作业挂掉。
    """
    _runs(session, "aaa", 3)
    _runs(session, "zzz", 2)
    session.add(FeishuAlert(section="collect_fail", user_id=1, title="aaa", reason="近24h失败3次"))
    session.commit()

    n = alert_service.check_collect_failures(_s(), session)   # 旧代码:这里抛 UnmappedInstanceError

    assert n == 0, "当前没有板块在坏,不该发'持续失败'告警"
    assert any("已恢复" in m for m in stub_send), f"恢复确认没发出去:{stub_send}"
    # **该清的那行被清掉**(而不是清错行/没清)
    assert session.scalars(select(FeishuAlert).where(FeishuAlert.title == "aaa")).all() == []


def test_two_recoveries_each_delete_its_own_row(session, stub_send) -> None:
    """两对同时恢复时,各自清各自的行 —— 旧代码会**反复删同一行**(遗漏另一行)。"""
    _runs(session, "aaa", 3)
    _runs(session, "bbb", 3)
    session.add(FeishuAlert(section="collect_fail", user_id=1, title="aaa", reason="x"))
    session.add(FeishuAlert(section="collect_fail", user_id=1, title="bbb", reason="y"))
    session.commit()

    alert_service.check_collect_failures(_s(), session)
    left = session.scalars(select(FeishuAlert).where(FeishuAlert.section == "collect_fail")).all()
    assert left == [], f"还有没清掉的恢复告警:{[(r.title) for r in left]}"


class Test抖音的判据要写进告警:
    """★ 2026-10-17:用户收到「douyin_leads 近 24h 失败 **9/24 次**」之后,**只能回来问我**
    是哪一种原因 —— 而告警正文里那两条**动作相反**:
    ① 登录态过期 ⇒ 重扫一次码;② 被要求过验证 ⇒ 等(重扫没用)。
    **问一次就说明告警没把话说清** ⇒ 能确定的时候直接写进告警;判不出来**一个字都不写**(不猜)。
    """

    def _fail(self, session, n: int = 3) -> None:
        from datetime import datetime, timedelta
        base = datetime.now() - timedelta(minutes=30 * (n + 1))
        for i in range(n):
            session.add(RunRecord(
                user_id=1, run_id=f"dl{i}", kind="douyin_leads", status="failed",
                detail="douyin: 8 个关键词全部无结果 —— ① 登录态过期 ② 被要求过验证",
                started_at=base + timedelta(minutes=i * 30)))
        session.commit()

    def test_冷却期内把判定写进告警(self, session, stub_send, monkeypatch) -> None:
        from app.services import douyin_protocol_source as dps

        monkeypatch.setattr(dps, "in_verify_cooldown", lambda *a, **k: True)
        self._fail(session, 3)
        alert_service.check_collect_failures(_s(), session)
        msg = next(m for m in stub_send if "douyin_leads" in m)
        assert "判定" in msg and "平台要求过验证" in msg
        assert "不是登录态过期" in msg and "别重扫" in msg, msg

    def test_判不出来就不写_不许猜(self, session, stub_send, monkeypatch) -> None:
        """猜错 = 让人白重扫一次码(一次设备/账号信号)⇒ 宁可不写。"""
        from app.services import douyin_protocol_source as dps

        monkeypatch.setattr(dps, "in_verify_cooldown", lambda *a, **k: False)
        self._fail(session, 3)
        alert_service.check_collect_failures(_s(), session)
        msg = next(m for m in stub_send if "douyin_leads" in m)
        assert "判定" not in msg, msg

    def test_别的板块不会出现抖音那句(self, session, stub_send, monkeypatch) -> None:
        from app.services import douyin_protocol_source as dps

        monkeypatch.setattr(dps, "in_verify_cooldown", lambda *a, **k: True)   # 冷却开着也不该串台
        from datetime import datetime, timedelta
        base = datetime.now() - timedelta(minutes=90)
        for i in range(3):
            session.add(RunRecord(user_id=1, run_id=f"tb{i}", kind="tieba", status="failed",
                                  detail="贴吧: 搜索失败", started_at=base + timedelta(minutes=i * 30)))
        session.commit()
        alert_service.check_collect_failures(_s(), session)
        msg = next(m for m in stub_send if "tieba" in m)
        assert "判定" not in msg, msg


class Test小红书的判据要写进告警:
    """★ 2026-12-10:用户收到「小红书[协议] 失败 扫0 XhsProtocolError: HTTP 461
    —— 签名/指纹没通过」之后,**去调签名、重导凭据** —— 而那一族 461 是**设备级风控**
    (真浏览器页面自己发搜索同样回 461)。正文那句「签名/指纹没通过」会把人引向白跑的动作。

    判据 = 账号池里有没有 `need_verify` 行(`xhs_accounts.classify` 按响应体分流后写入:
    461 + **静默空 `data:{}`(无 `300011`)** ⇒ `need_verify`;带 300011 ⇒ 走账号那族)。
    判不出来**一个字都不写**(不猜)。
    """

    def _fail(self, session, n: int = 3) -> None:
        from datetime import datetime, timedelta
        base = datetime.now() - timedelta(minutes=30 * (n + 1))
        for i in range(n):
            session.add(RunRecord(
                user_id=1, run_id=f"xhs{i}", kind="demand_watch_xhs", status="failed",
                detail='小红书[协议] 失败 扫0 XhsProtocolError: HTTP 461;响应体:{"code":0,"data":{}}',
                started_at=base + timedelta(minutes=i * 30)))
        session.commit()

    def test_号池有need_verify时写判定(self, session, stub_send, monkeypatch) -> None:
        from app.services import xhs_accounts as xa

        monkeypatch.setattr(xa, "_load_raw", lambda: {
            "profile:/app/data/xhs_cdp_profile": {"state": xa.STATE_NEED_VERIFY}})
        self._fail(session, 3)
        alert_service.check_collect_failures(_s(), session)
        msg = next(m for m in stub_send if "demand_watch_xhs" in m)
        assert "判定" in msg and "设备级风控" in msg, msg
        assert "不是签名" in msg and "人机验证" in msg, msg
        assert "别再调签名" in msg, msg

    def test_判不出来就不写_不许猜(self, session, stub_send, monkeypatch) -> None:
        from app.services import xhs_accounts as xa

        monkeypatch.setattr(xa, "_load_raw", lambda: {})
        self._fail(session, 3)
        alert_service.check_collect_failures(_s(), session)
        msg = next(m for m in stub_send if "demand_watch_xhs" in m)
        assert "判定" not in msg, msg
