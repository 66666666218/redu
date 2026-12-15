"""**转存前必须先查资源库**的源码级守卫(2026-10-19,用户口径「资源库有的就不再新转存」)。

## 为什么用 AST 而不是 grep

同一条纪律写两处、一处先修另一处照旧,是本仓的母题(抖音那条护栏只加在
`pan_discovery` 的教训)。而**按子串查会自噬**:注释里提到 `transfer_and_share`
也会被算成调用点(这个坑本仓栽过多次)。⇒ 只认**真实的 Call 节点**,并定位到
它所在的函数。

## 判据

`app/services/` 下每一次 `transfer_and_share(...)` / `transfer_pan_url(...)`,
它所在的那个函数里**必须**出现 `reuse_if_have(...)` 或 `already_have(...)`;
四类"分发器/客户端定义"文件例外(它们自己就是转存实现或被统一入口调用):
`pan_discovery.py` / `quark_transfer.py` / `baidupan_transfer.py` / `xunlei_transfer.py`。
"""
import ast
from pathlib import Path

SERVICES = Path(__file__).resolve().parents[1] / "app" / "services"

#: 转存调用(方法名或函数名)
TARGETS = {"transfer_and_share", "transfer_pan_url"}
#: 资源库查询入口
REUSE = {"reuse_if_have", "already_have"}
#: 这些文件是"转存实现/统一分发器",不要求在本文件内自查
ALLOW = {"pan_discovery.py", "quark_transfer.py", "baidupan_transfer.py", "xunlei_transfer.py"}
#: 这些**函数**是纯"换号重试"的薄包装:资源库检查在**调用方**做过了,
#: 包装里再查一遍只是多一次库查询(而且它手里没有判重要用的那个标题来源)。
#: ⚠️ 只在**有测试钉住调用方确实查了**的前提下才能加进来 —— 见
#: `test_换号包装的调用方仍然先查资源库`(2026-10-25 加)。
ALLOW_FUNCS = {"_transfer_with_account_fallback"}


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return ""


def _enclosing_func(tree: ast.AST, lineno: int):
    """最内层包含该行的函数(嵌套函数取更靠内的那个)。"""
    best = None
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(n, "end_lineno", n.lineno)
            if n.lineno <= lineno <= end:
                if best is None or n.lineno >= best.lineno:
                    best = n
    return best


def _functions_with_calls(tree: ast.AST) -> list[tuple[ast.AST, str, list[ast.Call]]]:
    """(所在函数, 调用名, 所有调用节点) —— 同一函数内同名调用合并。"""
    out: dict[tuple[int, str], tuple[ast.AST, str, list[ast.Call]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name not in TARGETS:
            continue
        fn = _enclosing_func(tree, node.lineno)
        key = (getattr(fn, "lineno", 0), name)
        if key not in out:
            out[key] = (fn, name, [])
        out[key][2].append(node)
    return list(out.values())


def test_every_transfer_call_site_checks_library_first() -> None:
    problems: list[str] = []
    for path in sorted(SERVICES.rglob("*.py")):
        if "__pycache__" in path.parts or path.name in ALLOW:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for fn, name, calls in _functions_with_calls(tree):
            if fn is None:
                problems.append(f"{path}:{calls[0].lineno} 模块级 {name}() 没有资源库前置检查")
                continue
            if getattr(fn, "name", "") in ALLOW_FUNCS:
                continue
            called = {_call_name(c) for c in ast.walk(fn) if isinstance(c, ast.Call)}
            if not (called & REUSE):
                problems.append(
                    f"{path}:{calls[0].lineno} {fn.name}() 调了 {name}() 却没先查资源库")
    assert not problems, (
        "转存前必须先查资源库(三盘互通):\n  " + "\n  ".join(problems))


def test_换号包装的调用方仍然先查资源库() -> None:
    """`_transfer_with_account_fallback` 被 `ALLOW_FUNCS` 豁免 —— 这个豁免**必须**由
    "调用方查过库"来兜底,否则豁免就成了一个后门:哪天调用方的那句 `reuse_if_have` 被
    删掉/挪走,守卫会**继续全绿**,而重复转存悄悄回来。

    (本仓母题:守卫与被守的对象之间要有一条真的链,不能靠"我当时写过"。)
    """
    src = (SERVICES / "xunlei_group.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    caller = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == "transfer_pending"), None)
    assert caller is not None, "transfer_pending 不见了 —— 豁免的前提没了,请复核 ALLOW_FUNCS"
    called = {_call_name(c) for c in ast.walk(caller) if isinstance(c, ast.Call)}
    assert called & REUSE, (
        "`transfer_pending` 不再查资源库了 ⇒ `_transfer_with_account_fallback` 的豁免失效,"
        "必须把检查加回去或撤销豁免")


def test_scheduler_registers_self_check(monkeypatch) -> None:
    """验证实际的自检处理函数、角色和注册心跳，不依赖源码布局。"""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from apscheduler.schedulers.background import BackgroundScheduler

    from app.services import pan_self_check, scheduler

    callback = Mock(return_value=0)
    beats: list[str] = []
    monkeypatch.setattr(pan_self_check, "self_check_all_users", callback)
    monkeypatch.setattr(scheduler, "_register_beat", beats.append)
    monkeypatch.setattr(scheduler, "_beat", lambda *a, **kw: None)
    for role in ("hotspot", "wechat"):
        config = SimpleNamespace(scheduler_role=role)
        monkeypatch.setattr(scheduler, "get_settings", lambda config=config: config)
        sched = BackgroundScheduler(timezone="Asia/Shanghai")
        scheduler.build_jobs(sched)
        job = sched.get_job("pan_self_check")
        if role == "wechat":
            assert job is not None
            job.func()
        else:
            assert job is None
    callback.assert_called_once_with()
    assert beats.count("pan_self_check") == 1
