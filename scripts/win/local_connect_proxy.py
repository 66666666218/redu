"""本机家宽出口的最小 HTTP CONNECT 代理(只给反向隧道用,只绑 127.0.0.1)。

## 为什么需要它
云端热点侧的抖音/小红书/微博要**家宽出口**(机房 IP 会被标记:`verify_check`/`300011`)。
拓扑是:云端 -> `ssh -R` -> 本机 127.0.0.1:<port> -> 家宽直出。

过去那个端口(26967)其实是 **Claude 桌面应用自己的内部端口** —— 它随应用启停、
端口号也会变,隧道脚本却写死了它。这就是 2026-12-22 抖音/小红书同时掉线的根因:
隧道 `connect_to 127.0.0.1 port 26967: failed`(云端每次请求都被 `RemoteDisconnected`)。

本脚本提供**我们自己拥有**的常驻代理:无第三方依赖、只认 HTTP CONNECT、只监 127.0.0.1、
只允许连 443/80,直接 socket 直出(不改出口)。

## 用法
    python scripts/win/local_connect_proxy.py                # 默认 127.0.0.1:26967
    python scripts/win/local_connect_proxy.py --port 26967

## 自检
    curl -s -x http://127.0.0.1:26967 https://ipv4.ip.sb/ip
应当返回本机家宽的 IPv4。
"""
from __future__ import annotations

import argparse
import socket
import socketserver
import sys
import threading

MAX_HEAD = 64 * 1024
CONNECT_TIMEOUT = 12
ALLOWED_PORTS = {443, 80}


class _Handler(socketserver.StreamRequestHandler):
    timeout = 30  # socket read timeout so a half-open client can't pin a thread

    def handle(self) -> None:
        # StreamRequestHandler.rfile is a BufferedReader: read(n) blocks until it
        # gets EXACTLY n bytes, so a CONNECT request (a few hundred bytes, then no
        # more data until the tunnel is up) would hang forever. Read line by line.
        head = b""
        while b"\r\n\r\n" not in head:
            line = self.rfile.readline(MAX_HEAD - len(head))
            if not line:
                return
            head += line
            if len(head) >= MAX_HEAD:
                self.wfile.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                return
        try:
            request_line = head.split(b"\r\n", 1)[0].decode("latin-1")
            method, target, _version = request_line.split(" ", 2)
        except ValueError:
            self.wfile.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            return

        if method.upper() != "CONNECT":
            # 只做隧道,不做普通代理转发(避免变成一个通用开放代理)
            self.wfile.write(b"HTTP/1.1 405 Only CONNECT Supported\r\n\r\n")
            return

        host, _, port_txt = target.rpartition(":")
        try:
            port = int(port_txt)
        except ValueError:
            self.wfile.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            return
        if not host or port not in ALLOWED_PORTS:
            self.wfile.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return

        try:
            upstream = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
        except OSError:
            self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self.wfile.flush()
        self._pump(upstream)

    def _pump(self, upstream: socket.socket) -> None:
        downstream = self.connection
        # Both sockets were opened with timeouts (handler timeout / CONNECT_TIMEOUT);
        # an idle-but-healthy tunnel would otherwise be torn down mid-stream.
        for sock in (downstream, upstream):
            sock.settimeout(None)

        def _copy(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                for sock in (src, dst):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        t = threading.Thread(target=_copy, args=(downstream, upstream), daemon=True)
        t.start()
        _copy(upstream, downstream)
        t.join(timeout=5)
        upstream.close()


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="local HTTP CONNECT proxy for the reverse tunnel")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=26967)
    args = ap.parse_args(argv)
    if args.host not in ("127.0.0.1", "localhost"):
        print("only 127.0.0.1 is allowed (this must not become an open proxy)", file=sys.stderr)
        return 2
    with _Server((args.host, args.port), _Handler) as srv:
        print(f"local CONNECT proxy listening on {args.host}:{args.port}", flush=True)
        srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())