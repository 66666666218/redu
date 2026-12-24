"""隧道自愈脚本的源码守卫(2026-12-24)。

`scripts/win/xhs_tunnel_loop.bat` 是云端抖音/小红书/微博走家宽出口的**唯一**保活点。
2026-12-22..24 它静默失效了两天,期间云端每轮都 `ProxyError`,而**没有任何一行报告**
能把人引到这里 —— 所以把这两个"看起来没问题"的写法钉成断言。

落过的两个坑(都是"检查本身让检查失效"):

1. `pgrep -f 'TCP-LISTEN:18081'` —— 这条命令自己的命令行**就含那个模式**,于是
   `pgrep` 匹配到执行它的 `bash` 自己,预检**永远**以为 socat 活着,从不启动它。
   同一族坑在本文件里已经踩过两次(幂等判据匹配到自己的 cmd)。
2. 预检写在幂等退出**之后** —— 隧道常驻时看门狗每小时都立刻退出,预检一次也不跑。
   于是"socat 死掉"可以持续几天而隧道看起来健康。

另有一条**Windows 特有**的静默坑:cmd 的 `>>` 重定向打不开时会**整条命令跳过**
(不报错、不写日志)。主日志被常驻 loop 独占 ⇒ 看门狗的写点等于不存在。
"""
from __future__ import annotations

import io
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BAT = ROOT / "scripts" / "win" / "xhs_tunnel_loop.bat"
UNIT_NOTE = "redu-tunnel-bridge.service"


def _bat() -> str:
    return io.open(BAT, encoding="ascii").read()


class TestBatIsAscii:
    def test_必须纯ASCII(self) -> None:
        """cmd 按 ANSI 读 .bat,中文注释会乱码进而让命令解析失败。"""
        raw = BAT.read_bytes()
        assert not [b for b in raw if b > 127], "xhs_tunnel_loop.bat 只能含 ASCII"


class TestBridgePreflight:
    def test_不许用pgrep查进程(self) -> None:
        """★ 根因 1:pgrep -f 会匹配到执行它的那个 shell 自身。"""
        body = _bat()
        hits = [ln for ln in body.splitlines()
                if "pgrep" in ln and not ln.lstrip().startswith("rem")]
        assert hits == [], f"隧道预检不许用 pgrep(自匹配坑): {hits}"

    def test_判活要用ss(self) -> None:
        body = _bat()
        assert "ss -lntH" in body and UNIT_NOTE in body, "预检应走 ss + systemd unit"

    def test_预检必须在幂等退出之前(self) -> None:
        """★ 根因 2:若预检在 `exit /b 0` 之后,常驻 loop 再也不会修它。"""
        body = _bat()
        heal = body.find("ss -lntH | grep")
        guard = body.find("if not defined TUNNEL_FIRST_PASS")
        assert heal != -1 and guard != -1, "预检/幂等判据都应在"
        assert heal < guard, "桥预检必须在幂等退出之前跑(否则看门狗碰不到它)"


class TestLogsAreNotShared:
    def test_看门狗写点不许碰主日志(self) -> None:
        """★ Windows:重定向打不开 ⇒ cmd 跳过整条命令;主日志被常驻 loop 独占。

        只允许 ssh 主循环(和启动/退出两行回显)用主日志;任何"顺手做点别的"的
        命令(powershell 探活、远端预检)必须写独立日志。
        """
        body = _bat()
        offenders = [ln for ln in _bat_main_writes(body) if not _is_ssh_loop(ln)]
        assert offenders == [], f"这些写点会和常驻 loop 抢主日志: {offenders}"

    def test_独立日志必须真的被用到(self) -> None:
        body = _bat()
        assert "data\\xhs_tunnel_bridge.log" in body


def _bat_main_writes(body: str) -> list[str]:
    """命令里真正**重定向到**主日志的行;注释与 `xhs_tunnel_bridge.log` 不算。"""
    return [ln.strip() for ln in body.splitlines()
            if re.search(r">>\s*data\\xhs_tunnel\.log\b", ln)
            and not ln.lstrip().startswith("rem")]


def _is_ssh_loop(line: str) -> bool:
    """主循环自己的写点:ssh 调用、状态回显,以及启动前的两个 abort 早退。

    abort 那两行只在"进程还没起来"时执行,此时主日志无人占用,留在主日志才对
    (它属于"隧道为什么没起来"的肉眼可见证据)。
    """
    if "starting ssh -R" in line or "ssh exited, restart" in line:
        return True
    if "missing, abort" in line:
        return True
    return bool(re.search(r'^"%SSH%".*-N -R 127\.0\.0\.1:18080', line))