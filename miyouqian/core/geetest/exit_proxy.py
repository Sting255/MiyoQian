# -*- coding: utf-8 -*-
"""极验验证码专用的本机出口代理。

为什么需要它：签到请求走「国内专用网卡」（`ip_guard.domestic_interface`），
而解验证码要拉起本机 Chrome，Chrome 走的是系统默认路由 + 系统代理。两边出口 IP
不一致时，极验会把浏览器侧的行为数据判成异常，答案明明对也会被拒。

这个代理只做一件事：把 Chrome 的 CONNECT 请求经指定网卡发出去，让浏览器的出口 IP
和签到请求一致。DNS 也必须经同一张网卡解析——系统 DNS 在旁路由/虚拟网卡环境下
会返回 fake-ip（198.18.x.x），那种地址只有对应的虚拟网卡能路由，绑到别的网卡必然超时。
"""

from __future__ import annotations

import http.client
import json
import select
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse
from typing import Any
from urllib.parse import urlencode

IP_UNICAST_IF = 31
DNS_HOST = "dns.alidns.com"
DNS_ADDRESS = "223.5.5.5"
DNS_TIMEOUT = 5.0
CONNECT_TIMEOUT = 8.0
HEADER_TIMEOUT = 20.0
MAX_HEADER_BYTES = 64 * 1024
# fake-ip 网段：系统 DNS 给出这种地址时一律改走国内 DNS。
FAKE_IP_PREFIX = "198.18."
PUMP_TIMEOUT = 60.0


class ProxyUnavailable(RuntimeError):
    """代理起不来（多半是非 Windows 平台或网卡编号无效）。"""


class InterfaceResolver:
    """经指定网卡解析域名，并缓存结果。"""

    def __init__(self, interface: int) -> None:
        if sys.platform != "win32":
            raise ProxyUnavailable("国内专用网卡仅支持 Windows")
        self.interface = struct.pack("!I", int(interface))
        self._context = ssl.create_default_context()
        self._cache: dict[str, list[str]] = {}
        self._lock = threading.Lock()

    def connect(self, address: str, port: int, timeout: float) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.setsockopt(socket.IPPROTO_IP, IP_UNICAST_IF, self.interface)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.connect((address, port))
        except OSError:
            sock.close()
            raise
        return sock

    def _system_resolve(self, host: str) -> list[str]:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
        except OSError:
            return []
        return [str(info[4][0]) for info in infos]

    def _domestic_resolve(self, host: str, timeout: float) -> list[str]:
        """经同一张网卡向阿里 DNS 查询 A 记录。"""
        with self.connect(DNS_ADDRESS, 443, timeout) as raw:
            with self._context.wrap_socket(raw, server_hostname=DNS_HOST) as tls:
                query = urlencode({"name": host, "type": "A"})
                tls.sendall(
                    f"GET /resolve?{query} HTTP/1.1\r\nHost: {DNS_HOST}\r\n"
                    "Connection: close\r\n\r\n".encode()
                )
                with http.client.HTTPResponse(tls) as response:
                    response.begin()
                    if response.status != 200:
                        return []
                    payload = json.loads(response.read(65536))
        records = payload.get("Answer") or []
        return [str(record["data"]) for record in records if record.get("type") == 1]

    def resolve(self, host: str) -> list[str]:
        with self._lock:
            cached = self._cache.get(host)
        if cached:
            return cached
        addresses = self._system_resolve(host)
        if not addresses or any(item.startswith(FAKE_IP_PREFIX) for item in addresses):
            try:
                addresses = self._domestic_resolve(host, DNS_TIMEOUT)
            except (OSError, ValueError, http.client.HTTPException):
                addresses = []
        with self._lock:
            if addresses:
                self._cache[host] = addresses
        return addresses


def _pump(left: socket.socket, right: socket.socket) -> None:
    """双向转发，任一侧断开就结束。"""
    sockets = (left, right)
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], PUMP_TIMEOUT)
            if not readable:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                (right if source is left else left).sendall(data)
    except OSError:
        return


class InterfaceProxy:
    """只监听 127.0.0.1 的转发代理，同时处理 CONNECT（https）与明文 HTTP。

    明文 HTTP 也要转发：极验页面里 `api.geetest.com/gettype.php`、
    `static.geetest.com/static/js/fullpage.0.0.0.js` 这类请求走的是 http，
    代理只放 CONNECT 的话它们会 405，极验组件永远等不到 ready。
    仅用于本机 Chrome 的验证码页面，不对外暴露。
    """

    def __init__(self, interface: int) -> None:
        self.resolver = InterfaceResolver(interface)
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._server.bind(("127.0.0.1", 0))
            self._server.listen(64)
        except OSError as exc:
            self._server.close()
            raise ProxyUnavailable(f"本机代理无法监听回环端口: {exc}") from None
        self.port = int(self._server.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True, name="geetest-exit-proxy")
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(HEADER_TIMEOUT)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = client.recv(4096)
                if not chunk:
                    return
                head += chunk
                if len(head) > MAX_HEADER_BYTES:
                    client.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                    return
            first_line, _, rest = head.partition(b"\r\n")
            request = first_line.decode("latin-1")
            parts = request.split(" ")
            if len(parts) != 3:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return
            method, target, version = parts
            method_upper = method.upper()
            if method_upper == "CONNECT":
                host, _, port_text = target.rpartition(":")
                try:
                    port = int(port_text)
                except ValueError:
                    client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    return
                if not host or not 0 < port < 65536:
                    client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    return
                upstream = self._dial(host, port)
                if upstream is None:
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                    return
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                client.settimeout(None)
                upstream.settimeout(None)
                _pump(client, upstream)
                return
            # 明文 HTTP：Chrome 经代理发送的请求行是绝对地址，转成 origin-form 再转发。
            parsed = urllib.parse.urlsplit(target)
            if parsed.scheme.lower() != "http" or not parsed.hostname:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return
            port = parsed.port or 80
            upstream = self._dial(parsed.hostname, port)
            if upstream is None:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                return
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            rewritten = f"{method} {path} {version}\r\n".encode("latin-1") + rest
            upstream.sendall(rewritten)
            client.settimeout(None)
            upstream.settimeout(None)
            _pump(client, upstream)
        except OSError:
            return
        finally:
            for sock in (client, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _dial(self, host: str, port: int) -> socket.socket | None:
        for address in self.resolver.resolve(host):
            try:
                return self.resolver.connect(address, port, CONNECT_TIMEOUT)
            except OSError:
                continue
        return None

    def close(self) -> None:
        try:
            self._server.close()
        except OSError:
            pass


def start_proxy(interface: Any) -> InterfaceProxy | None:
    """起一个走指定网卡的本机代理；网卡号无效或平台不支持时返回 None。"""
    if interface is None:
        return None
    try:
        return InterfaceProxy(int(interface))
    except (ProxyUnavailable, TypeError, ValueError, OSError):
        return None
