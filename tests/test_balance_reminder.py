# -*- coding: utf-8 -*-
"""米游币余额达到阈值时推送「记得去兑换」提醒。

锁住：
1. shop_exchange.balance_reminder 默认 0（关闭），非法/负数归一为 0；
2. BbsTasks 会记录本次看到的米游币余额（含今日已完成直接返回的路径）；
3. 余额达到阈值才推送，且不受 push.error_only 屏蔽；
4. 每个账号每天只成功提醒一次，同一天手动补跑不重复推送；上次失败则允许重试；
5. runner 跑完账号后会带本次余额触发提醒。
"""

from __future__ import annotations

import unittest
from datetime import datetime
from unittest import mock

from miyouqian.core import notification_history
from miyouqian.core.config import DEFAULT_CONFIG, load_config
from miyouqian.service import notifier, runner
from miyouqian.tasks.bbs import BbsTasks
from tests.support import IsolatedConfigTest, base_config


class BalanceReminderConfigTest(IsolatedConfigTest):
    def test_default_is_disabled(self) -> None:
        self.assertEqual(DEFAULT_CONFIG["shop_exchange"]["balance_reminder"], 0)
        config = base_config()
        self.write_config(config)
        self.assertEqual(load_config(self.config_path)["shop_exchange"]["balance_reminder"], 0)

    def test_normalizes_threshold(self) -> None:
        cases = [("1500", 1500), (2500, 2500), (1500.9, 1500), ("abc", 0), (-100, 0), (None, 0)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                config = base_config()
                config["shop_exchange"]["balance_reminder"] = raw
                self.write_config(config)
                loaded = load_config(self.config_path)
                self.assertEqual(loaded["shop_exchange"]["balance_reminder"], expected)


class BbsTotalPointsTest(IsolatedConfigTest):
    def _bbs(self) -> BbsTasks:
        client = mock.Mock()
        config = base_config()
        return BbsTasks(client, config, {"stuid": "1001", "cookie": "cookie"})

    def test_records_total_on_completed_day(self) -> None:
        bbs = self._bbs()
        bbs._task_state = mock.Mock(return_value={
            "can_get_points": 0, "already_received_points": 100, "total_points": 4322, "states": [],
        })
        lines = bbs.run()
        self.assertEqual(bbs.total_points, 4322)
        self.assertTrue(any("当前总计 4322" in line for line in lines), lines)

    def test_updates_total_from_final_state(self) -> None:
        bbs = self._bbs()
        done_flags = {"sign": True, "read": True, "like": True, "share": True,
                      "read_num": 0, "like_num": 0}
        bbs._task_flags = mock.Mock(return_value=done_flags)
        bbs._task_state = mock.Mock(side_effect=[
            {"can_get_points": 10, "already_received_points": 0, "total_points": 3000, "states": []},
            {"can_get_points": 0, "already_received_points": 10, "total_points": 4350, "states": []},
        ])
        bbs.run()
        self.assertEqual(bbs.total_points, 4350)


class RemindBalanceTest(IsolatedConfigTest):
    @staticmethod
    def _account() -> dict:
        return {"name": "大号", "account_id": "acc-1", "stuid": "1001", "cookie": "cookie"}

    def _config(self, threshold: int) -> dict:
        config = base_config()
        config["shop_exchange"]["balance_reminder"] = threshold
        config["push"] = {
            "enable": True, "error_only": False, "per_account": False,
            "channels": [{"provider": "pushplus", "enable": True, "token": "T"}],
        }
        return config

    def _record(self):
        return type("Record", (), {"path": self.config_path})()

    def test_below_threshold_does_not_send(self) -> None:
        config = self._config(4000)
        messages: list[str] = []
        with mock.patch.object(runner, "send_push") as push:
            runner._remind_balance(config, messages.append, self._account(), 3999, self._record())
        push.assert_not_called()
        self.assertFalse(any("提醒" in line for line in messages), messages)

    def test_disabled_when_threshold_is_zero(self) -> None:
        config = self._config(0)
        messages: list[str] = []
        with mock.patch.object(runner, "send_push") as push:
            runner._remind_balance(config, messages.append, self._account(), 999999, self._record())
        push.assert_not_called()
        self.assertFalse(any("提醒" in line for line in messages), messages)

    def test_threshold_reached_sends_forced_push(self) -> None:
        config = self._config(4000)
        messages: list[str] = []
        record = self._record()
        with mock.patch.object(runner, "send_push", return_value="推送结果: pushplus: 成功") as push:
            runner._remind_balance(config, messages.append, self._account(), 4500, record)
        push.assert_called_once()
        args, kwargs = push.call_args
        self.assertEqual(args[0], config)
        self.assertIn("大号", args[1])
        self.assertIn("4500", args[1])
        self.assertIn("4000", args[2])
        self.assertTrue(kwargs["success"])
        self.assertTrue(kwargs["force"], "开启 error_only 时余额提醒也必须送达")
        self.assertEqual(kwargs["kind"], "balance")
        self.assertEqual(kwargs["history"], record.path.with_name(notification_history.FILENAME))
        self.assertTrue(any("已推送米游币余额兑换提醒" in line for line in messages), messages)

    def test_push_disabled_still_logs_balance_reminder(self) -> None:
        config = base_config()
        config["shop_exchange"]["balance_reminder"] = 4000
        messages: list[str] = []
        with mock.patch.object(runner, "send_push", return_value="") as push:
            runner._remind_balance(config, messages.append, self._account(), 4500, self._record())
        push.assert_called_once()
        self.assertTrue(any("已达到提醒阈值 4000" in line for line in messages), messages)
        self.assertFalse(any("已推送" in line for line in messages), messages)

    def test_same_day_success_is_not_repeated(self) -> None:
        config = self._config(4000)
        record = self._record()
        history = record.path.with_name(notification_history.FILENAME)
        reference = f"{runner.account_binding(self._account())}:{datetime.now().date().isoformat()}"
        event = notification_history.begin(history, ["pushplus"], "balance", reference, True)
        notification_history.finish(
            history, event["event_id"], 0, notifier.delivery_result("pushplus", "success")
        )
        messages: list[str] = []
        with mock.patch.object(runner, "send_push") as push:
            runner._remind_balance(config, messages.append, self._account(), 4500, record)
        push.assert_not_called()
        self.assertTrue(any("不重复发送" in line for line in messages), messages)

    def test_failed_previous_delivery_allows_retry(self) -> None:
        config = self._config(4000)
        record = self._record()
        history = record.path.with_name(notification_history.FILENAME)
        reference = f"{runner.account_binding(self._account())}:{datetime.now().date().isoformat()}"
        event = notification_history.begin(history, ["pushplus"], "balance", reference, True)
        notification_history.finish(
            history, event["event_id"], 0, notifier.delivery_result("pushplus", "failed", "PushFailed")
        )
        messages: list[str] = []
        with mock.patch.object(runner, "send_push", return_value="推送结果: pushplus: 成功") as push:
            runner._remind_balance(config, messages.append, self._account(), 4500, record)
        push.assert_called_once()


class RunnerBalanceReminderTest(IsolatedConfigTest):
    def test_run_tasks_triggers_reminder_with_seen_balance(self) -> None:
        config = base_config()
        config["features"] = {"game_checkin": False, "cloud_game_checkin": False, "bbs_tasks": True}
        config["shop_exchange"]["balance_reminder"] = 4000
        config["accounts"] = [{
            "name": "大号", "account_id": "acc-1", "stuid": "1001", "cookie": "cookie",
        }]
        self.write_config(config)

        class FakeBbs:
            def __init__(self, client, cfg, account, emit=None):
                self.needs_verification = False
                self.verification_task = ""
                self.total_points = 4500

            def run(self):
                return [
                    "# 米游币社区任务",
                    "社区任务结束：今日已得 50，还能获得 0，当前总计 4500",
                    "米游币任务汇总：成功 1，失败 0，跳过 0，今日总共可获得 50，实际已获得 50，本次新增 50",
                ]

        client = mock.MagicMock()
        client.__enter__.return_value = client
        messages: list[str] = []
        with mock.patch.object(runner, "ApiClient", return_value=client), \
             mock.patch.object(runner, "BbsTasks", FakeBbs), \
             mock.patch.object(runner, "ensure_mainland_ip", return_value=True), \
             mock.patch.object(runner, "send_push", return_value="推送结果: pushplus: 成功") as push:
            lines = runner.run_tasks(
                config, str(self.config_path), persist=lambda _: None, emit=messages.append
            )
        push.assert_called_once()
        args, kwargs = push.call_args
        self.assertEqual(kwargs["kind"], "balance")
        self.assertTrue(kwargs["force"])
        self.assertTrue(any("余额 4500 已达到提醒阈值 4000" in line for line in lines), lines)
        self.assertTrue(any("已推送米游币余额兑换提醒" in line for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
