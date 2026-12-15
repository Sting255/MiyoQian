# -*- coding: utf-8 -*-
"""国内专用网卡下的验证码出口与服务器签发设备指纹。

锁住三件事：
1. 验证码走国内专用网卡时，浏览器也必须从同一张网卡出去（exit_proxy），
   否则签到请求和浏览器出口 IP 不一致，极验会把答案判成异常；
2. runner 不再因为 domestic_interface 就关掉验证码，而是把网卡号透传下去；
3. 签到前若 device_fp 不是服务器签发的，先申请并落盘。
"""

from __future__ import annotations

import json
import pathlib
import socket
import unittest
from unittest import mock

from miyouqian.core import captcha, devicefp
from miyouqian.core.geetest import browser as gb
from miyouqian.core.geetest import exit_proxy
from miyouqian.service import runner
from tests.support import IsolatedConfigTest, base_config


class DomesticInterfaceHelperTest(unittest.TestCase):
    def test_reads_interface_from_config(self) -> None:
        self.assertEqual(captcha.domestic_interface({"ip_guard": {"domestic_interface": 9}}), 9)
        self.assertEqual(captcha.domestic_interface({"ip_guard": {"domestic_interface": "9"}}), 9)

    def test_missing_or_invalid_returns_none(self) -> None:
        for config in ({}, {"ip_guard": None}, {"ip_guard": {}}, {"ip_guard": {"domestic_interface": None}},
                       {"ip_guard": {"domestic_interface": "abc"}}, {"ip_guard": {"domestic_interface": 0}},
                       {"ip_guard": {"domestic_interface": -1}}, None, "not-a-dict"):
            with self.subTest(config=config):
                self.assertIsNone(captcha.domestic_interface(config))


class SolvePassesInterfaceTest(unittest.TestCase):
    def test_solve_local_hands_interface_to_nine(self) -> None:
        captured: dict = {}

        def fake_solve(gt, challenge, **kwargs):
            captured.update(kwargs)
            return ("validate", "challenge")

        with mock.patch.object(captcha, "_local_matcher", lambda channel, emit: object()), \
             mock.patch.object(captcha, "_prepare_debug_session", return_value=None), \
             mock.patch("miyouqian.core.geetest.nine.solve", fake_solve):
            captcha._solve_local(
                {"provider": "local"}, {"ip_guard": {"domestic_interface": 9}}, "gt", "ch", None
            )
        self.assertEqual(captured["interface"], 9)

    def test_no_domestic_interface_passes_none(self) -> None:
        captured: dict = {}

        def fake_solve(gt, challenge, **kwargs):
            captured.update(kwargs)
            return ("validate", "challenge")

        with mock.patch.object(captcha, "_local_matcher", lambda channel, emit: object()), \
             mock.patch.object(captcha, "_prepare_debug_session", return_value=None), \
             mock.patch("miyouqian.core.geetest.nine.solve", fake_solve):
            captcha._solve_local({"provider": "local"}, {}, "gt", "ch", None)
        self.assertIsNone(captured["interface"])


class ExitProxyTest(unittest.TestCase):
    def test_start_proxy_returns_none_without_interface(self) -> None:
        self.assertIsNone(exit_proxy.start_proxy(None))

    def test_plain_http_is_forwarded_in_origin_form(self) -> None:
        """极验的 gettype.php / fullpage js 走明文 http，代理必须转发而不是 405。"""
        import threading

        proxy = exit_proxy.InterfaceProxy.__new__(exit_proxy.InterfaceProxy)
        client_side, proxy_side = socket.socketpair()
        upstream_client, upstream_server = socket.socketpair()
        for sock in (client_side, proxy_side, upstream_client, upstream_server):
            sock.settimeout(3)
        dialed: list[tuple[str, int]] = []

        def fake_dial(host: str, port: int):
            dialed.append((host, port))
            return upstream_client

        proxy._dial = fake_dial  # type: ignore[assignment]
        thread = threading.Thread(target=proxy._handle, args=(proxy_side,), daemon=True)
        thread.start()
        try:
            client_side.sendall(
                b"GET http://api.geetest.com/gettype.php?gt=x HTTP/1.1\r\n"
                b"Host: api.geetest.com\r\n\r\n"
            )
            forwarded = upstream_server.recv(4096)
            upstream_server.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            response = client_side.recv(4096)
        finally:
            for sock in (client_side, proxy_side, upstream_client, upstream_server):
                sock.close()
        self.assertEqual(dialed, [("api.geetest.com", 80)])
        self.assertTrue(forwarded.startswith(b"GET /gettype.php?gt=x HTTP/1.1\r\n"), forwarded)
        self.assertIn(b"200 OK", response)

    def test_non_http_scheme_is_rejected(self) -> None:
        import threading

        proxy = exit_proxy.InterfaceProxy.__new__(exit_proxy.InterfaceProxy)
        client_side, proxy_side = socket.socketpair()
        client_side.settimeout(3)
        proxy_side.settimeout(3)
        thread = threading.Thread(target=proxy._handle, args=(proxy_side,), daemon=True)
        thread.start()
        try:
            client_side.sendall(b"GET ftp://example.com/x HTTP/1.1\r\nHost: example.com\r\n\r\n")
            response = client_side.recv(4096)
        finally:
            client_side.close()
            proxy_side.close()
        self.assertIn(b"400", response)

    def test_connect_with_unresolvable_host_returns_502(self) -> None:
        class FakeResolver:
            def resolve(self, host: str) -> list[str]:
                return []

        proxy = exit_proxy.InterfaceProxy.__new__(exit_proxy.InterfaceProxy)
        left, right = socket.socketpair()
        left.settimeout(3)
        right.settimeout(3)
        import threading

        try:
            proxy.resolver = FakeResolver()  # type: ignore[assignment]
            thread = threading.Thread(target=proxy._handle, args=(right,), daemon=True)
            thread.start()
            left.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
            response = left.recv(4096)
            thread.join(timeout=3)
        finally:
            left.close()
            right.close()
        self.assertIn(b"502", response)

    def test_resolver_falls_back_to_domestic_dns_on_fake_ip(self) -> None:
        resolver = exit_proxy.InterfaceResolver.__new__(exit_proxy.InterfaceResolver)
        resolver._cache = {}
        resolver._lock = __import__("threading").Lock()
        resolver._system_resolve = lambda host: ["198.18.0.5"]  # type: ignore[assignment]
        called: list[str] = []

        def fake_domestic(host: str, timeout: float) -> list[str]:
            called.append(host)
            return ["1.2.3.4"]

        resolver._domestic_resolve = fake_domestic  # type: ignore[assignment]
        self.assertEqual(resolver.resolve("static.geetest.com"), ["1.2.3.4"])
        self.assertEqual(called, ["static.geetest.com"])


class BrowserProxyFlagsTest(unittest.TestCase):
    def test_start_once_adds_proxy_flags_only_when_proxy_present(self) -> None:
        def build(proxy_url: str | None) -> list[str]:
            instance = gb.Browser.__new__(gb.Browser)
            instance.port = 45678
            instance.proc = None
            instance._log = None
            instance.log_path = pathlib.Path("not-a-real-log.log")
            instance.profile = None
            instance.server = None
            instance.page = None
            instance.headless = True
            instance.proxy = mock.Mock(url=proxy_url) if proxy_url else None
            instance._wait_devtools = lambda: None
            instance._target_ws = lambda: "ws://x"
            instance._tail = lambda limit=400: ""
            page = mock.Mock()
            with mock.patch.object(gb, "find_browser", lambda: "chrome"), \
                 mock.patch.object(gb, "CdpPage", lambda url, **kw: page), \
                 mock.patch.object(gb.subprocess, "Popen") as popen, \
                 mock.patch.object(gb.Browser, "_popen_kwargs", staticmethod(lambda platform=None: {})):
                instance._start_once()
            return list(popen.call_args.args[0])

        with_proxy = build("http://127.0.0.1:12345")
        self.assertIn("--proxy-server=http://127.0.0.1:12345", with_proxy)
        self.assertIn("--proxy-bypass-list=127.0.0.1;localhost", with_proxy)

        without = build(None)
        self.assertFalse(any(arg.startswith("--proxy-server") for arg in without))


class RunnerDomesticCaptchaTest(IsolatedConfigTest):
    def test_domestic_interface_keeps_captcha_enabled(self) -> None:
        config = base_config()
        config["accounts"] = [{"name": "A", "account_id": "test-A", "stuid": "42"}]
        config["ip_guard"]["domestic_interface"] = 9
        config["captcha"].update(enable=True, channels=[{"provider": "local", "enable": True}])
        self.write_config(config)
        seen: dict = {}
        lines: list[str] = []

        class FakeGame:
            def __init__(self, client, cfg, account, emit=None):
                seen["captcha_enable"] = cfg.get("captcha", {}).get("enable")
                seen["interface"] = cfg.get("ip_guard", {}).get("domestic_interface")

            def run(self, **_kwargs):
                return ["游戏社区签到汇总：成功 1，失败 0，跳过 0"]

        with mock.patch.object(runner, "ApiClient"), \
             mock.patch.object(runner, "GameCheckin", FakeGame), \
             mock.patch.object(runner, "ensure_mainland_ip", return_value=True):
            lines = runner.run_tasks(
                config, str(self.config_path), persist=lambda _: None, emit=lines.append
            )
        self.assertTrue(seen.get("captcha_enable"), "国内专用网卡下验证码被关掉了")
        self.assertEqual(seen.get("interface"), 9)
        self.assertTrue(any("国内专用网卡 9" in line for line in lines), lines)
        self.assertFalse(any("手动处理" in line for line in lines), lines)


class DeviceFpEnsureTest(IsolatedConfigTest):
    def _run(self, config, account_tasks, client) -> list[str]:
        messages: list[str] = []
        runner._ensure_server_device_fp(config, account_tasks, str(self.config_path), client, messages.append)
        return messages

    def test_missing_server_fp_is_requested_and_persisted(self) -> None:
        config = base_config()
        config["device"].update({"id": "DEV-1", "fp": "0123456789abc", "fp_source": ""})
        self.write_config(config)
        account_tasks = json.loads(json.dumps(config))
        client = mock.Mock()
        client.post_json.return_value = {"retcode": 0, "data": {"code": 200, "device_fp": "38d7f2b1c0a9e"}}

        messages = self._run(config, account_tasks, client)

        self.assertEqual(config["device"]["fp"], "38d7f2b1c0a9e")
        self.assertEqual(config["device"]["fp_source"], "server")
        self.assertEqual(account_tasks["device"]["fp"], "38d7f2b1c0a9e")
        self.assertTrue(any("设备指纹" in message for message in messages))
        raw = pathlib.Path(self.config_path).read_text(encoding="utf-8")
        self.assertIn("38d7f2b1c0a9e", raw)
        self.assertIn("fp_source: server", raw)

    def test_existing_server_fp_is_left_alone(self) -> None:
        config = base_config()
        self.write_config(config)
        account_tasks = json.loads(json.dumps(config))
        client = mock.Mock()
        messages = self._run(config, account_tasks, client)
        client.post_json.assert_not_called()
        self.assertEqual(messages, [])

    def test_failed_apply_only_logs_and_does_not_block_signin(self) -> None:
        config = base_config()
        config["device"].update({"id": "DEV-1", "fp": "0123456789abc", "fp_source": ""})
        self.write_config(config)
        account_tasks = json.loads(json.dumps(config))
        client = mock.Mock()
        client.post_json.return_value = {"retcode": -1, "message": "被拒绝"}
        with mock.patch("miyouqian.core.devicefp.time.sleep"):
            messages = self._run(config, account_tasks, client)
        self.assertEqual(config["device"]["fp"], "0123456789abc")
        self.assertTrue(any("沿用现有指纹" in message for message in messages), messages)


if __name__ == "__main__":
    unittest.main()
