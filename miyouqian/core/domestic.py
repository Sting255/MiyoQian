"""通过指定 Windows 网卡发送签到请求和出口探测。"""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import struct
import sys
import time
from urllib.parse import urlencode

import httpcore
import httpx
from httpcore._backends.sync import SyncStream

DOMESTIC_IP_URL = "https://myip.ipip.net"
DNS_HOST = "dns.alidns.com"
DNS_ADDRESS = "223.5.5.5"
IP_UNICAST_IF = 31


class DomesticBackend(httpcore.SyncBackend):
    def __init__(self, interface: int) -> None:
        self.interface = struct.pack("!I", interface)
        self.ssl_context = httpx.create_ssl_context(trust_env=False)

    def _connect(self, address: str, port: int, timeout: float) -> socket.socket:
        if sys.platform != "win32":
            raise OSError("国内专用网卡仅支持 Windows")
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

    def _resolve(self, host: str, timeout: float) -> list[str]:
        query = urlencode({"name": host, "type": "A"})
        with self._connect(DNS_ADDRESS, 443, timeout) as sock:
            with self.ssl_context.wrap_socket(sock, server_hostname=DNS_HOST) as tls:
                tls.sendall(
                    f"GET /resolve?{query} HTTP/1.1\r\nHost: {DNS_HOST}\r\nConnection: close\r\n\r\n".encode()
                )
                with http.client.HTTPResponse(tls) as response:
                    response.begin()
                    if response.status != 200:
                        raise OSError(f"国内 DNS 返回 HTTP {response.status}")
                    records = json.loads(response.read(65536)).get("Answer") or []
        addresses: list[str] = []
        for record in records:
            if record.get("type") == 1 and ipaddress.IPv4Address(record["data"]).is_global:
                addresses.append(record["data"])
        return addresses

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.NetworkStream:
        budget = timeout if timeout is not None else 10.0
        deadline = time.monotonic() + budget
        try:
            addresses = self._resolve(host, min(budget, 5.0))
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("国内 DNS 查询超时") from exc
        except (OSError, http.client.HTTPException, ValueError, AttributeError, KeyError, TypeError) as exc:
            raise httpcore.ConnectError("国内 DNS 查询失败，请检查专用网卡") from exc
        last_error: OSError | None = None
        for address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise httpcore.ConnectTimeout("国内直连接口超时") from last_error
            try:
                return SyncStream(self._connect(address, port, min(remaining, 4.0)))
            except OSError as exc:
                last_error = exc
        if isinstance(last_error, TimeoutError):
            raise httpcore.ConnectTimeout("国内直连接口超时") from last_error
        raise httpcore.ConnectError("国内直连接口不可用") from last_error


class DomesticTransport(httpx.BaseTransport):
    def __init__(self, interface: int, *, retries: int = 0) -> None:
        backend = DomesticBackend(interface)
        self.pool = httpcore.ConnectionPool(
            ssl_context=backend.ssl_context, network_backend=backend, retries=retries,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if (
            request.url.scheme != "https"
            or request.url.port not in (None, 443)
            or (host != "myip.ipip.net" and not host.endswith((".miyoushe.com", ".mihoyo.com")))
        ):
            raise httpx.UnsupportedProtocol("国内签到专用通道仅接受米游社及出口检测的 HTTPS 请求", request=request)
        try:
            response = self.pool.request(
                request.method, str(request.url), headers=request.headers.raw, content=request.read(),
                extensions=request.extensions,
            )
        except httpcore.TimeoutException as exc:
            raise httpx.TimeoutException(str(exc), request=request) from exc
        except httpcore.NetworkError as exc:
            raise httpx.NetworkError(str(exc), request=request) from exc
        except httpcore.ProtocolError as exc:
            raise httpx.RemoteProtocolError(str(exc), request=request) from exc
        return httpx.Response(
            response.status, headers=response.headers, content=response.content, extensions=response.extensions,
        )

    def close(self) -> None:
        self.pool.close()
