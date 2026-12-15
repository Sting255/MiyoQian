# -*- coding: utf-8 -*-
"""HTTP 客户端封装。"""

from __future__ import annotations

import random
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .domestic import DomesticTransport


class ApiError(RuntimeError):
    """接口或网络错误。"""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def read_status(client: ApiClient, url: str, **kwargs: Any) -> dict[str, Any]:
    try:
        return client.get_json(url, **kwargs)
    except ApiError as exc:
        if not exc.retryable:
            raise
    time.sleep(1)
    return client.get_json(url, **kwargs)


def _safe_url(url: str) -> str:
    """错误只保留接口位置，不能把查询参数里的登录凭证回传到日志或网页。"""
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))
    except ValueError:
        return "[无效接口地址]"


# 绑到 IPv4 出口，让 httpx 只用 A 记录连出去。
#
# 米游社的 bbs-api.miyoushe.com 同时有 AAAA 和 A 记录，且 AAAA 排在前面。
# socket.create_connection 按返回顺序逐个地址尝试，前面的 IPv6 不通就一个个等超时；
# 再叠上 retries=3 和 30 秒超时，一次请求能白等 126 秒才落到可用的 IPv4 上
# （2026-12-12 的日志里，米游币任务的每个请求都是这么卡满 129~133 秒的）。
#
# 代价是放弃 IPv6：这些接口本来就都能走 IPv4，丢掉 IPv6 不影响可用性。
IPV4_SOURCE_ADDRESS = "0.0.0.0"


# 签到路径专用的「模拟真人」抖动范围（秒）：每次请求前随机等待，
# 让多账号签到看起来更像人在手动操作。
DEFAULT_JITTER_RANGE: tuple[float, float] = (3.0, 7.0)


def shop_client(timeout: float | httpx.Timeout = 15.0, *, connect_retries: int = 3) -> "ApiClient":
    """抢购 / 立即执行这类路径用的客户端：**不做请求前抖动**。

    ExchangeScheduler 已经把时间校准到亚秒级再精确触发，
    再随机睡 3–7 秒会直接错过抢购窗口；
    而且 shop_exchange.retry_interval 也会被这个等待彻底盖掉
    （20 秒窗口只够发 3~4 次请求）。
    """
    return ApiClient(timeout=timeout, jitter_range=None, connect_retries=connect_retries)


class ApiClient:
    def __init__(
        self,
        timeout: float | httpx.Timeout = 30.0,
        jitter_range: tuple[float, float] | None = DEFAULT_JITTER_RANGE,
        force_ipv4: bool = True,
        *,
        connect_retries: int = 3,
        domestic_interface: int | None = None,
    ) -> None:
        # 每次 HTTP 请求前的随机抖动（秒），模拟真人操作节奏
        # 传 None 或 (0, 0) 可禁用
        # 默认 (3, 7)：平均 5 秒，让签到操作看起来更像人在手动操作
        self.jitter_range = jitter_range
        self.force_ipv4 = force_ipv4
        transport_kwargs: dict[str, Any] = {"retries": connect_retries}
        if force_ipv4:
            transport_kwargs["local_address"] = IPV4_SOURCE_ADDRESS
        if domestic_interface is None:
            transport = httpx.HTTPTransport(**transport_kwargs)
        else:
            transport = DomesticTransport(domestic_interface, retries=connect_retries)
        self._client = httpx.Client(
            timeout=timeout,
            transport=transport,
            follow_redirects=True,
            trust_env=domestic_interface is None,
        )

    def get_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self._request_json("GET", url, **kwargs)

    def post_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self._request_json("POST", url, **kwargs)

    def get_json_with_headers(self, url: str, **kwargs: Any) -> tuple[dict[str, Any], httpx.Headers]:
        return self._request_json_with_headers("GET", url, **kwargs)

    def post_json_with_headers(self, url: str, **kwargs: Any) -> tuple[dict[str, Any], httpx.Headers]:
        return self._request_json_with_headers("POST", url, **kwargs)

    def _request_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        data, _headers = self._request_json_with_headers(method, url, **kwargs)
        return data

    def _request_json_with_headers(
        self, method: str, url: str, **kwargs: Any
    ) -> tuple[dict[str, Any], httpx.Headers]:
        # 模拟真人操作的请求间随机抖动
        if self.jitter_range:
            low, high = self.jitter_range
            if high > low >= 0:
                time.sleep(random.uniform(low, high))
        try:
            response = self._client.request(method, url, **kwargs)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as exc:
            detail = type(exc).__name__
            retryable = isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError))
            if isinstance(exc, httpx.HTTPStatusError):
                detail += f", HTTP {exc.response.status_code}"
                retryable = exc.response.status_code in {502, 503, 504}
            # httpx 的异常原文通常包含合并 params 后的完整 URL。
            raise ApiError(f"网络请求失败: {_safe_url(url)} ({detail})", retryable=retryable) from None
        except ValueError:
            raise ApiError(f"接口返回不是 JSON: {_safe_url(url)}") from None
        if not isinstance(data, dict):
            raise ApiError(f"接口返回格式异常: {_safe_url(url)}")
        return data, response.headers

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ApiClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
