# -*- coding: utf-8 -*-
"""P4 的端到端验证：真的起一个 HTTP 服务，走完整的「取回 → 保存」往返。

单元测试只覆盖了 WebApp 的方法；这里要证明的是**线上真实路径**：
浏览器 GET /api/config 拿到的脱敏配置，原样 POST 回来后，
data/credentials.yaml 里的凭证和 web.password 必须一个不少。
"""

from __future__ import annotations

import http.client
import io
import json
import secrets
import threading
import unittest
import urllib.error
from unittest import mock

from miyouqian.core.config import load_config
from miyouqian.core.http import ApiError
from miyouqian.core.run_history import RunRecord, history_path
from miyouqian.service import web as web_mod
from miyouqian.service.web import MASKED_SECRET, WebApp, hash_password
from tests.support import IsolatedConfigTest, base_config

COOKIE = "ltuid=1; ltoken=LT-LIVE-VALUE; cookie_token=CT-LIVE-VALUE"
STOKEN = "STOKEN-LIVE-VALUE"
MID = "MID-LIVE-VALUE"
PUSH_TOKEN = "PUSHPLUS-LIVE-TOKEN"
USERKEY = "DAMAGOU-LIVE-USERKEY"
PASSWORD = secrets.token_urlsafe(16)


class HttpRoundTripTest(IsolatedConfigTest):
    def setUp(self) -> None:
        super().setUp()
        self.config = base_config()
        self.config["web"] = {"host": "127.0.0.1", "port": 0, "password": hash_password(PASSWORD)}
        self.config["accounts"] = [
            {
                "name": "A",
                "stuid": "100000001",
                "cookie": COOKIE,
                "stoken": STOKEN,
                "mid": MID,
                "cloud_games": {"tokens": {"genshin": "CLOUD-LIVE-TOKEN", "zzz": ""}},
            }
        ]
        self.config["push"]["channels"] = [
            {"provider": "pushplus", "enable": True, "token": PUSH_TOKEN, "topic": "t"}
        ]
        self.config["captcha"]["channels"] = [
            {
                "provider": "damagou",
                "enable": True,
                "userkey": USERKEY,
                "type": "",
                "timeout": 60,
            }
        ]
        self.write_config(self.config)

        self.app = WebApp(self.config_path, bound_host="127.0.0.1")
        web_mod.Handler.app = self.app
        self.server, _requested_port = web_mod.create_server("127.0.0.1", 0)
        # create_server 返回的是「尝试的端口」，绑 0 时要问 socket 实际拿到哪个
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._shutdown)

    def _shutdown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _request_raw(
        self, method: str, path: str, body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str, http.client.HTTPMessage, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.reason, response.headers, response.read()
        finally:
            connection.close()

    def _request(self, method: str, path: str, payload: dict | None = None, cookie: str = "") -> dict:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        status, reason, response_headers, raw = self._request_raw(method, path, body, headers)
        if status >= 400:
            raise urllib.error.HTTPError(
                f"http://127.0.0.1:{self.port}{path}", status, reason, response_headers, io.BytesIO(raw)
            )
        return json.loads(raw.decode("utf-8"))

    def test_review_is_read_only_and_survives_later_run_writes(self) -> None:
        account = self.app.config["accounts"][0]
        history = history_path(self.config_path, self.app.config)
        record = RunRecord(history, [account], "manual", {})
        key = record.data["accounts"][0]["key"]
        role = {"region": "test", "game_uid": "123456789"}
        record.game_outcomes(key, [{"game": "genshin", "role": web_mod.GameCheckin._role_key(role),
                                    "suffix": "6789", "status": "failed", "reason": "verification"}])
        record.task(key, "game", "failed")
        record.task(key, "bbs", "failed")
        record.account(key, "failed", "verification")
        current = self.app.run_history()[0]["accounts"][0]
        self.assertTrue(current["can_review"])
        self.assertNotIn("binding", current)
        self.assertNotIn("role", current["games"][0])
        payload = {"run_id": record.data["run_id"], "account_id": account["account_id"]}
        with (
            mock.patch.object(web_mod, "ApiClient") as factory,
            mock.patch("miyouqian.core.http.time.sleep") as sleep,
        ):
            client = factory.return_value.__enter__.return_value
            client.get_json.side_effect = [
                ApiError("temporary", retryable=True),
                {"retcode": 0, "data": {"list": [role]}},
                {"retcode": 0, "data": {"is_sign": True}},
                {"retcode": 0, "data": {"states": [{"mission_id": 58, "is_get_award": False}]}},
            ]
            result = self._request("POST", "/api/runs/review", payload)
            self.assertIn("今日已签到", result["results"][0])
            self.assertIn("未完成", result["results"][1])
            self.assertNotIn(role["game_uid"], str(result))
            sleep.assert_called_once_with(1)
            self.assertEqual(client.get_json.call_count, 4)
            client.post_json.assert_not_called()
            client.post_json_with_headers.assert_not_called()
        record.finish("failed")
        record.deliveries([])
        item = self.app.run_history()[0]["accounts"][0]
        self.assertEqual(item["review"], result)
        self.assertEqual(item["status"], "failed")

    def test_legacy_bbs_review_rejects_stale_binding_and_unknown_progress(self) -> None:
        account = self.app.config["accounts"][0]
        record = RunRecord(history_path(self.config_path, self.app.config), [account], "manual", {})
        key = record.data["accounts"][0]["key"]
        record.task(key, "bbs", "failed")
        record.account(key, "failed", "task_failed")
        record.finish("failed")
        payload = {"run_id": record.data["run_id"], "account_id": account["account_id"]}
        with (
            mock.patch.object(web_mod, "ApiClient") as factory,
            mock.patch("miyouqian.tasks.bbs.refresh_cookie_token") as refresh,
        ):
            client = factory.return_value.__enter__.return_value
            client.get_json.side_effect = [
                {"retcode": -100}, {"retcode": 0, "data": {"states": []}},
                ApiError("temporary", retryable=False),
                ApiError("temporary", retryable=True), ApiError("temporary", retryable=True),
            ]
            for _ in range(4):
                result = self._request("POST", "/api/runs/review", payload)
                self.assertNotIn("已完成", str(result))
            self.assertEqual(client.get_json.call_count, 5)
            refresh.assert_not_called()
            client.post_json.assert_not_called()
            factory.reset_mock()
            with mock.patch.object(web_mod, "ensure_mainland_ip", return_value=False):
                with self.assertRaises(urllib.error.HTTPError):
                    self._request("POST", "/api/runs/review", payload)
            record.data["accounts"][0]["binding"] = "other"
            record.save()
            with self.assertRaises(urllib.error.HTTPError):
                self._request("POST", "/api/runs/review", payload)
            record.data["accounts"][0]["binding"] = web_mod.account_binding(account)
            record.data["business_date"] = "2000-01-01"
            record.save()
            with self.assertRaises(urllib.error.HTTPError):
                self._request("POST", "/api/runs/review", payload)
            factory.assert_not_called()

    def test_shop_points_balance_round_trip(self) -> None:
        account = self.app.config["accounts"][0]
        endpoint = f"/api/shop/account-meta?section=points&account_uid={account['stuid']}&account_id={account['account_id']}"
        with mock.patch.object(web_mod, "shop_client") as factory:
            client = factory.return_value.__enter__.return_value
            for raw, expected in (({"points": "0"}, 0), ({"points": "8520"}, 8520), ({}, None)):
                with self.subTest(raw=raw):
                    client.get_json.reset_mock()
                    client.get_json.return_value = {"retcode": 0, "data": raw}
                    result = self._request("GET", endpoint)
                    self.assertIn("balance", result)
                    self.assertEqual(result["balance"], expected)
                    client.get_json.assert_called_once()
                    self.assertEqual(client.get_json.call_args.kwargs["headers"]["Cookie"], COOKIE)
            client.get_json.side_effect = ApiError("mock timeout", retryable=True)
            result = self._request("GET", endpoint)
            self.assertTrue(result["points_retryable"])
            self.assertNotIn("balance", result)
            self.assertEqual(factory.call_args.kwargs["connect_retries"], 0)
            self.assertGreater(factory.call_args.kwargs["timeout"].read, 20.0)
            client.get_json.side_effect = None
            client.get_json.return_value = {"retcode": -100}
            result = self._request("GET", endpoint)
            self.assertFalse(result["points_retryable"])
            self.assertIn("登录失效", result["points_error"])

    def test_full_round_trip_keeps_every_secret(self) -> None:
        fetched = self._request("GET", "/api/config")

        # 1) 响应里不能出现任何真值
        blob = json.dumps(fetched, ensure_ascii=False)
        for secret in (COOKIE, STOKEN, MID, PUSH_TOKEN, USERKEY, self.config["web"]["password"]):
            self.assertNotIn(secret, blob, f"GET /api/config 泄漏了 {secret[:16]}...")
        self.assertNotIn("password", fetched["web"])
        self.assertEqual(fetched["accounts"][0]["cookie"], MASKED_SECRET)
        self.assertEqual(fetched["accounts"][0]["cloud_games"]["tokens"]["genshin"], MASKED_SECRET)
        self.assertEqual(fetched["push"]["channels"][0]["token"], MASKED_SECRET)
        self.assertEqual(fetched["captcha"]["channels"][0]["userkey"], MASKED_SECRET)
        # 界面要用的非敏感信息必须保留
        self.assertEqual(fetched["accounts"][0]["stuid"], "100000001")
        self.assertEqual(fetched["accounts"][0]["name"], "A")

        # 2) 浏览器把拿到的配置改一处再整体发回来
        fetched["features"]["bbs_tasks"] = True
        self.assertTrue(self._request("POST", "/api/config", fetched)["ok"])

        # 3) 磁盘上的凭证一个都不能少，也不能把掩码写进去
        reloaded = load_config(self.config_path)
        account = reloaded["accounts"][0]
        self.assertEqual(account["cookie"], COOKIE)
        self.assertEqual(account["stoken"], STOKEN)
        self.assertEqual(account["mid"], MID)
        self.assertEqual(account["cloud_games"]["tokens"]["genshin"], "CLOUD-LIVE-TOKEN")
        self.assertEqual(reloaded["push"]["channels"][0]["token"], PUSH_TOKEN)
        self.assertEqual(reloaded["captcha"]["channels"][0]["userkey"], USERKEY)
        self.assertEqual(reloaded["web"]["password"], self.config["web"]["password"])
        self.assertTrue(reloaded["features"]["bbs_tasks"])
        self.assertNotIn(MASKED_SECRET, self.credentials_path.read_text(encoding="utf-8"))

    def test_failed_save_keeps_visible_and_scheduled_configuration(self) -> None:
        before = self._request("GET", "/api/config")
        edited = self._request("GET", "/api/config")
        edited["schedule"]["time"] = "10:15"
        with mock.patch("miyouqian.core.config._save_config", side_effect=OSError("模拟写入失败")):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self._request("POST", "/api/config", edited)
        self.assertEqual(error.exception.code, 400)
        self.assertEqual(self._request("GET", "/api/config"), before)
        self.assertEqual(self.app.scheduler.status()["schedule"]["time"], before["schedule"]["time"])
        self.assertEqual(load_config(self.config_path)["schedule"]["time"], before["schedule"]["time"])

    def test_second_save_is_stable(self) -> None:
        """连续保存两次不能出现「每存一次少一点」的漂移。"""
        first = self._request("GET", "/api/config")
        self._request("POST", "/api/config", first)
        second = self._request("GET", "/api/config")
        self._request("POST", "/api/config", second)

        reloaded = load_config(self.config_path)
        self.assertEqual(reloaded["accounts"][0]["cookie"], COOKIE)
        self.assertEqual(reloaded["push"]["channels"][0]["token"], PUSH_TOKEN)
        self.assertEqual(reloaded["web"]["password"], self.config["web"]["password"])
        self.assertEqual(len(reloaded["accounts"]), 1)

    def test_new_login_cookie_is_accepted(self) -> None:
        """用户重新扫码后，新的真值必须能覆盖旧的。"""
        fetched = self._request("GET", "/api/config")
        fetched["accounts"][0]["cookie"] = "NEW-LIVE-COOKIE"
        fetched["accounts"][0]["stoken"] = "NEW-LIVE-STOKEN"
        self._request("POST", "/api/config", fetched)

        reloaded = load_config(self.config_path)
        self.assertEqual(reloaded["accounts"][0]["cookie"], "NEW-LIVE-COOKIE")
        self.assertEqual(reloaded["accounts"][0]["stoken"], "NEW-LIVE-STOKEN")

    def test_stale_page_cannot_overwrite_another_save(self) -> None:
        first = self._request("GET", "/api/config")
        second = self._request("GET", "/api/config")
        first["schedule"]["time"] = "10:15"
        saved = self._request("POST", "/api/config", first)
        self.assertNotEqual(saved["config"]["_revision"], second["_revision"])
        second["features"]["bbs_tasks"] = True
        with self.assertRaises(urllib.error.HTTPError) as error:
            self._request("POST", "/api/config", second)
        self.assertEqual(error.exception.code, 409)
        current = self._request("GET", "/api/config")
        self.assertEqual(current["schedule"]["time"], "10:15")
        self.assertFalse(current["features"]["bbs_tasks"])
        self.assertNotIn("_revision", load_config(self.config_path))

    def test_old_client_without_revision_gets_conflict(self) -> None:
        config = self._request("GET", "/api/config")
        del config["_revision"]
        with self.assertRaises(urllib.error.HTTPError) as error:
            self._request("POST", "/api/config", config)
        self.assertEqual(error.exception.code, 409)

    def test_deleted_account_does_not_shift_credentials(self) -> None:
        """删掉第一个账号后，剩下那个不能继承被删账号的凭证。"""
        config = base_config()
        config["accounts"] = [
            {"name": "A", "stuid": "111", "cookie": "COOKIE-A", "stoken": "ST-A", "mid": "MID-A"},
            {"name": "B", "stuid": "222", "cookie": "COOKIE-B", "stoken": "ST-B", "mid": "MID-B"},
        ]
        self.write_config(config)
        self.app.config = load_config(self.config_path)

        fetched = self._request("GET", "/api/config")
        del fetched["accounts"][0]  # 只留 B，且 B 的凭证是掩码
        self._request("POST", "/api/config", fetched)

        reloaded = load_config(self.config_path)
        self.assertEqual(len(reloaded["accounts"]), 1)
        self.assertEqual(reloaded["accounts"][0]["name"], "B")
        self.assertEqual(reloaded["accounts"][0]["cookie"], "COOKIE-B", "删号后凭证串号了")
        self.assertEqual(reloaded["accounts"][0]["stoken"], "ST-B")

    def test_auth_is_enforced_over_http_when_bound_externally(self) -> None:
        """绑到 0.0.0.0 时 /api/config 必须要求登录（这里用 App 的判定复现）。"""
        self.app.bound_host = "0.0.0.0"
        self.assertTrue(self.app.need_auth)
        try:
            self._request("GET", "/api/config")
            self.fail("未登录却拿到了 /api/config")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 401)

    def test_first_run_password_setup_flow(self) -> None:
        """Docker 场景：绑 0.0.0.0、配置里还是 127.0.0.1、没设过密码。

        开启认证之后必须仍有一条自助设置密码的路，否则用户会被锁在门外。
        """
        config = base_config()
        config["web"] = {"host": "127.0.0.1", "port": 0, "password": ""}  # 注意：密码为空
        self.write_config(config)
        app = WebApp(self.config_path, bound_host="0.0.0.0")
        self.assertTrue(app.need_auth, "绑 0.0.0.0 却没要求认证")
        self.assertFalse(app.password_is_set)
        web_mod.Handler.app = app
        self.addCleanup(lambda: setattr(web_mod.Handler.app, "bound_host", "127.0.0.1"))
        self.app.bound_host = "0.0.0.0"

        status = self._request("GET", "/api/auth/status")
        self.assertTrue(status["need_auth"])
        self.assertFalse(status["password_set"])

        try:
            self._request("GET", "/api/config")
            self.fail("未登录就拿到了配置")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 401)

        # 首次访问：用 /api/auth/setup 自助设置密码，拿到会话后即可正常使用
        token = self._setup_password(secrets.token_urlsafe(12))
        self.assertTrue(token)
        fetched = self._request("GET", "/api/config", cookie=token)
        self.assertIn("features", fetched)
        self.assertEqual(fetched["accounts"], [])
        self.assertTrue(app.password_is_set, "设置的密码没有被保存")
        self.assertTrue(app._check_session(token.split("=", 1)[-1]))

    def _setup_password(self, password: str) -> str:
        body = json.dumps({"password": password}).encode("utf-8")
        status, _reason, headers, _raw = self._request_raw(
            "POST", "/api/auth/setup", body, {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie") or ""
        return cookie.split(";", 1)[0]  # myq_token=...


if __name__ == "__main__":
    unittest.main()
