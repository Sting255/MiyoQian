# -*- coding: utf-8 -*-
"""角色签到（按游戏勾选要签到的角色）的配置归一化与接口回归。"""

from __future__ import annotations

import http.client
import json
import threading
from unittest import mock

from miyouqian import constants as c
from miyouqian.core.config import account_config, load_config, normalize_config, save_config
from miyouqian.service import web as web_mod
from miyouqian.service.web import ConfigConflict, WebApp
from miyouqian.tasks import games as games_mod
from miyouqian.tasks.games import GameCheckin
from tests.support import IsolatedConfigTest, base_config


def make_account(uid: str, name: str, cookie: str | None = None, **extra) -> dict:
    account = {"name": name, "stuid": uid, "cookie": f"cookie-{uid}" if cookie is None else cookie,
               "stoken": f"token-{uid}"}
    account.update(extra)
    return account


class RolesClient:
    """只读角色/签到状态：被排除的角色不应该再查状态或提交签到。"""

    def __init__(self, roles: list[dict]) -> None:
        self.roles = roles

    def get_json(self, url, **kwargs):
        if url == c.ACCOUNT_ROLES_URL:
            return {"retcode": 0, "data": {"list": self.roles}}
        if url == c.GAMES["honkai3rd"]["info_url"]:
            return {"retcode": 0, "data": {"is_sign": True, "total_sign_day": 1}}
        return {"retcode": 0, "data": {"awards": []}}

    def post_json(self, url, **kwargs):
        raise AssertionError("已签到的角色不应再提交签到")


class GameBlackListNormalizeTest(IsolatedConfigTest):
    def test_top_level_black_list_normalizes_types_and_games(self) -> None:
        config = base_config()
        config["games"] = {
            "enabled": ["honkai3rd", "genshin", "honkai3rd", "minecraft"],
            "black_list": {"honkai3rd": [171596688, " 171596688 ", "200028456"], "minecraft": ["1"]},
        }
        normalize_config(config)
        self.assertEqual(config["games"]["enabled"], ["honkai3rd", "genshin"])
        self.assertEqual(config["games"]["black_list"], {"honkai3rd": ["171596688", "200028456"]})

    def test_saved_yaml_black_list_roundtrip_as_strings(self) -> None:
        config = base_config()
        config["games"]["black_list"] = {"honkai3rd": [123456]}
        save_config(self.config_path, config)
        loaded = load_config(self.config_path)
        self.assertEqual(loaded["games"]["black_list"]["honkai3rd"], ["123456"])


class RoleSelectionTest(IsolatedConfigTest):
    def setUp(self) -> None:
        super().setUp()
        self.config = base_config()
        self.config["games"]["enabled"] = ["honkai3rd", "genshin"]
        self.config["accounts"] = [
            make_account("100000001", "大号"),
            make_account("200000002", "小号", tasks={
                "features": {"bbs_tasks": True},
                "games": {"enabled": ["starrail"]},
            }),
            make_account("300000003", "未登录", cookie="", stoken=""),
        ]
        self.write_config(self.config)
        self.app = WebApp(self.config_path, bound_host="127.0.0.1")
        self.app.log = mock.Mock()
        self.ids = {account["name"]: account["account_id"] for account in self.app.config["accounts"]}

    def _stored_account(self, account_id: str) -> dict:
        stored = load_config(self.config_path)
        return next(account for account in stored["accounts"] if account["account_id"] == account_id)

    def test_set_account_roles_writes_account_black_list_and_clears(self) -> None:
        account_id = self.ids["大号"]
        result = self.app.set_account_roles({
            "account_id": account_id, "_revision": self.app.config_revision(),
            "black_list": {"honkai3rd": ["171596688", "200028456"]},
        })
        self.assertTrue(result["changed"])
        self.assertEqual(result["after"], {"games": {"black_list": {"honkai3rd": ["171596688", "200028456"]}}})
        stored = self._stored_account(account_id)
        self.assertEqual(stored["tasks"]["games"]["black_list"], {"honkai3rd": ["171596688", "200028456"]})
        other = self._stored_account(self.ids["小号"])
        self.assertEqual(other["tasks"]["games"], {"enabled": ["starrail"]})
        effective = account_config(load_config(self.config_path), stored)
        self.assertEqual(effective["games"]["black_list"]["honkai3rd"], ["171596688", "200028456"])
        self.assertEqual(effective["games"]["enabled"], ["honkai3rd", "genshin"])

        again = self.app.set_account_roles({
            "account_id": account_id, "_revision": result["_revision"],
            "black_list": {"honkai3rd": ["171596688", "200028456"]},
        })
        self.assertFalse(again["changed"])

        cleared = self.app.set_account_roles({
            "account_id": account_id, "_revision": again["_revision"],
            "black_list": {"honkai3rd": []},
        })
        self.assertEqual(cleared["after"], {})
        self.assertNotIn("tasks", self._stored_account(account_id))

    def test_set_account_roles_keeps_existing_task_sections(self) -> None:
        account_id = self.ids["小号"]
        result = self.app.set_account_roles({
            "account_id": account_id, "_revision": self.app.config_revision(),
            "black_list": {"starrail": ["108387271"]},
        })
        self.assertEqual(result["after"], {
            "features": {"bbs_tasks": True},
            "games": {"enabled": ["starrail"], "black_list": {"starrail": ["108387271"]}},
        })
        effective = account_config(load_config(self.config_path), self._stored_account(account_id))
        self.assertEqual(effective["games"]["black_list"]["starrail"], ["108387271"])
        self.assertEqual(effective["games"]["enabled"], ["starrail"])

    def test_stale_revision_and_invalid_payload_are_rejected(self) -> None:
        account_id = self.ids["大号"]
        with self.assertRaises(ConfigConflict):
            self.app.set_account_roles({"account_id": account_id, "_revision": "stale",
                                        "black_list": {"honkai3rd": ["1"]}})
        self.assertNotIn("tasks", self._stored_account(account_id))
        with self.assertRaisesRegex(ValueError, "不支持的游戏"):
            self.app.set_account_roles({"account_id": account_id, "_revision": self.app.config_revision(),
                                        "black_list": {"minecraft": ["1"]}})
        with self.assertRaises(ValueError):
            self.app.set_account_roles({"account_id": account_id, "_revision": self.app.config_revision(),
                                        "black_list": ["not-a-map"]})

    def test_run_skips_excluded_roles_after_role_selection(self) -> None:
        account_id = self.ids["大号"]
        self.app.set_account_roles({
            "account_id": account_id, "_revision": self.app.config_revision(),
            "black_list": {"honkai3rd": ["200028456", "7876456"]},
        })
        stored = load_config(self.config_path)
        account = self._stored_account(account_id)
        effective = account_config(stored, account)
        effective["games"]["enabled"] = ["honkai3rd"]
        effective["bbs"]["delay_seconds"] = [0, 0]
        roles = [
            {"game_uid": "171596688", "nickname": "Sting", "region": "android01"},
            {"game_uid": "200028456", "nickname": "玩家200028456", "region": "android01"},
            {"game_uid": "7876456", "nickname": "Kirito..", "region": "android01"},
        ]
        with mock.patch.object(games_mod, "refresh_cookie_token", lambda *a, **k: False):
            lines = GameCheckin(RolesClient(roles), effective, account).run()
        joined = "\n".join(lines)
        self.assertIn("Sting(171596688) 今日已签到", joined)
        self.assertIn("玩家200028456(200028456) 在黑名单中，跳过", joined)
        self.assertIn("Kirito..(7876456) 在黑名单中，跳过", joined)
        self.assertNotIn("玩家200028456(200028456) 今日已签到", joined)

    def test_account_roles_lists_remote_roles_with_exclusion(self) -> None:
        account_id = self.ids["大号"]
        saved = self.app.set_account_roles({
            "account_id": account_id, "_revision": self.app.config_revision(),
            "black_list": {"honkai3rd": ["200028456"]},
        })
        responses = [
            {"retcode": 0, "data": {"list": [
                {"game_uid": "171596688", "nickname": "Sting", "region": "android01", "region_name": "安卓01"},
                {"game_uid": "200028456", "nickname": "玩家200028456", "region": "android01"},
            ]}},
            {"retcode": 0, "data": {"list": []}},
        ]
        with mock.patch.object(web_mod, "ApiClient") as factory, \
                mock.patch.object(web_mod, "ensure_mainland_ip", return_value=True):
            client = factory.return_value.__enter__.return_value
            client.get_json.side_effect = responses
            result = self.app.account_roles(account_id)
        self.assertEqual(result["name"], "大号")
        self.assertEqual(result["_revision"], saved["_revision"])
        games = {item["game"]: item for item in result["games"]}
        self.assertEqual([role["uid"] for role in games["honkai3rd"]["roles"]], ["171596688", "200028456"])
        self.assertEqual([role["excluded"] for role in games["honkai3rd"]["roles"]], [False, True])
        self.assertEqual(games["honkai3rd"]["roles"][0]["nickname"], "Sting")
        self.assertEqual(games["honkai3rd"]["roles"][0]["region_name"], "安卓01")
        self.assertEqual(games["genshin"]["roles"], [])
        self.assertEqual(games["genshin"]["error"], "")

    def test_account_roles_requires_login_and_mainland_ip(self) -> None:
        with self.assertRaisesRegex(ValueError, "没有登录凭证"):
            self.app.account_roles(self.ids["未登录"])
        with mock.patch.object(web_mod, "ensure_mainland_ip", return_value=False):
            with self.assertRaisesRegex(ValueError, "IP 检查"):
                self.app.account_roles(self.ids["大号"])
        with self.assertRaisesRegex(ValueError, "账号不存在"):
            self.app.account_roles("missing-account")

    def test_http_roundtrip_lists_and_saves_roles(self) -> None:
        previous_app = getattr(web_mod.Handler, "app", None)
        web_mod.Handler.app = self.app
        self.addCleanup(setattr, web_mod.Handler, "app", previous_app)
        server, _requested = web_mod.create_server("127.0.0.1", 0)
        port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read().decode("utf-8"))
            finally:
                connection.close()

        account_id = self.ids["大号"]
        with mock.patch.object(web_mod, "ApiClient") as factory, \
                mock.patch.object(web_mod, "ensure_mainland_ip", return_value=True):
            client = factory.return_value.__enter__.return_value
            client.get_json.side_effect = [
                {"retcode": 0, "data": {"list": [
                    {"game_uid": "171596688", "nickname": "Sting", "region": "android01"},
                    {"game_uid": "200028456", "nickname": "玩家200028456", "region": "android01"},
                ]}},
                {"retcode": 0, "data": {"list": []}},
            ]
            status, listed = request("GET", f"/api/accounts/roles?account_id={account_id}")
        self.assertEqual(status, 200)
        self.assertEqual([role["uid"] for role in listed["games"][0]["roles"]], ["171596688", "200028456"])

        status, saved = request("POST", "/api/accounts/roles", {
            "account_id": account_id, "_revision": listed["_revision"],
            "black_list": {"honkai3rd": ["200028456"]},
        })
        self.assertEqual(status, 200)
        self.assertTrue(saved["ok"])
        self.assertTrue(saved["changed"])
        self.assertEqual(saved["after"], {"games": {"black_list": {"honkai3rd": ["200028456"]}}})
        self.assertEqual(self._stored_account(account_id)["tasks"], saved["after"])

        status, conflict = request("POST", "/api/accounts/roles", {
            "account_id": account_id, "_revision": "stale",
            "black_list": {"honkai3rd": []},
        })
        self.assertEqual(status, 409)
        self.assertEqual(conflict.get("code"), "config_conflict")
