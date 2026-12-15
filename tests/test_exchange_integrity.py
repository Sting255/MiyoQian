"""兑换身份、快照和并发回写；仅临时配置与假商城。"""

import copy
import threading
import time
from unittest import mock

from miyouqian.core.config import load_config
from miyouqian.core import exchange_records
from miyouqian.core.http import ApiError
from miyouqian.service import web
from miyouqian.service.exchange_scheduler import ExchangeScheduler, PlanWorker
from miyouqian.tasks.shop_exchange import normalize_good
from tests.support import IsolatedConfigTest, base_config


def plan(plan_id="first", **changes):
    return {"plan_id": plan_id, "plan_version": "v1", "account_uid": "101",
            "account_index": 0, "goods_id": "gift", "goods_name": "礼物",
            "device_fp": "fake-fp", "exchange_at": int(time.time()) - 5,
            "enable": True, "auto": True, **changes}


def available_good(goods_id="gift", **changes):
    return normalize_good({"goods_id": goods_id, "goods_name": "礼物", "type": 0, "price": 0,
                           "status": "online", "total": 4, **changes})


class ExchangeIntegrityTest(IsolatedConfigTest):
    def test_public_stock_and_quota_are_independent_of_next_stock_and_account_usage(self):
        raw = {"status": "online", "next_num": "50", "next_time": int(time.time()) + 60,
               "account_cycle_type": "forever", "account_cycle_limit": 1}
        unknown = normalize_good(raw)
        self.assertEqual((unknown["stock"], unknown["stock_status"], unknown["next_stock"]), ("未知", "unknown", "50"))
        self.assertFalse(unknown["sold_out"])
        self.assertEqual(unknown["limit"], "永久限购 1 件")
        sold_out = normalize_good({**raw, "total": "0", "account_exchange_num": 1})
        self.assertTrue(sold_out["sold_out"])
        self.assertEqual(sold_out["display_status"], "sold_out_with_next")
        self.assertEqual(sold_out["next_stock"], "50")
        self.assertEqual(sold_out["next_exchange_timestamp"], raw["next_time"])
        self.assertEqual(sold_out["limit"], unknown["limit"])
        unlimited = normalize_good({**raw, "total": 0, "unlimit": True, "next_num": 0})
        self.assertEqual((unlimited["stock_status"], unlimited["next_stock"]), ("unlimited", "0"))
        self.assertEqual(unlimited["limit"], unknown["limit"])
        invalid = normalize_good({**raw, "total": True, "next_num": -1, "price": 1.5})
        self.assertEqual((invalid["stock_status"], invalid["next_stock"], invalid["price_known"]), ("unknown", "未知", False))

    def test_opening_restock_and_current_slot_have_distinct_times(self):
        now = int(time.time())
        raw = {"status": "not_in_sell", "now_time": now, "sale_start_time": now + 30,
               "next_time": now + 60, "total": 5}
        upcoming = normalize_good(raw)
        self.assertEqual([upcoming[key] for key in ("sale_start_timestamp", "next_exchange_timestamp",
                                                   "exchange_timestamp", "active_exchange_timestamp")],
                         [now + 30, now + 60, now + 30, 0])
        active = normalize_good({**raw, "status": "online", "now_time": now + 31})
        self.assertEqual((active["active_exchange_timestamp"], active["next_exchange_timestamp"]), (now + 30, now + 60))
        self.assertEqual(available_good(sale_start_time=True)["active_exchange_timestamp"], 0)

    def test_points_returns_normalized_balance_for_the_requested_account_only(self):
        app = self.make_app()
        account = app.config["accounts"][1]
        with mock.patch.object(web, "shop_client") as factory:
            client = factory.return_value.__enter__.return_value
            for raw, expected in [({"points": "0"}, 0), ({"points": 8520}, 8520),
                                  ({"total_points": 99}, None), ({"points": False}, None)]:
                with self.subTest(raw=raw):
                    client.get_json.return_value = {"retcode": 0, "data": raw}
                    meta = app.shop_account_meta(0, account_uid="202", account_id=account["account_id"], section="points")
                    self.assertEqual(meta["balance"], expected)
                    self.assertEqual(meta["points"], raw)
                    self.assertEqual(client.get_json.call_args.kwargs["headers"]["Cookie"], "fake-b")
            client.get_json.return_value = {"retcode": -100, "message": ""}
            meta = app.shop_account_meta(0, account_uid="202", account_id=account["account_id"], section="points")
            self.assertIn("登录失效", meta["points_error"])
            with self.assertRaises(ValueError):
                app.shop_account_meta(0, account_uid="101", account_id=account["account_id"], section="points")

    def test_timeout_is_recorded_and_blocks_resubmission_until_resolved(self):
        app = self.make_app()
        with mock.patch.object(web, "shop_client") as client:
            client.return_value.__enter__.return_value.post_json.side_effect = ApiError("fake timeout")
            result = app.shop_exchange_plan_once("first")
            self.assertTrue(result["uncertain"])
            self.assertEqual(client.return_value.__enter__.return_value.post_json.call_count, 1)
            with self.assertRaisesRegex(ValueError, "待核对"):
                app.shop_exchange_plan_once("first")
            self.assertEqual(client.return_value.__enter__.return_value.post_json.call_count, 1)
        path = exchange_records.records_path(self.config_path, app.config)
        record = exchange_records.read_records(path)[0]
        self.assertEqual(record["status"], "pending_review")
        app.resolve_exchange(record["operation_id"], "failed")
        with mock.patch.object(web, "shop_client") as client:
            client.return_value.__enter__.return_value.post_json.return_value = {"retcode": 0}
            self.assertTrue(app.shop_exchange_plan_once("first")["ok"])

    def test_ambiguous_receipts_send_once_and_survive_restart(self):
        for body in ({}, {"retcode": False}, {"retcode": True}, {"retcode": ""}, {"retcode": "0"},
                     {"retcode": 0.0}, {"retcode": 912345}, {"retcode": 1001, "message": "未知"}):
            with self.subTest(body=body):
                app = self.make_app()
                payload = app.get_config()
                payload["shop_exchange"]["retry_seconds"] = 10
                app.set_config(payload)
                with mock.patch.object(web, "shop_client") as factory:
                    post = factory.return_value.__enter__.return_value.post_json
                    post.return_value = body
                    result = app.shop_exchange_once(plan(price=0))
                    self.assertTrue(result["uncertain"])
                    self.assertFalse(result["ok"])
                    post.assert_called_once()
                    post.reset_mock()
                    reloaded = self.reload_app()
                    with self.assertRaisesRegex(ValueError, "待核对"):
                        reloaded.shop_exchange_once(plan(price=0, exchange_at=int(time.time())))
                    post.assert_not_called()
                path = exchange_records.records_path(self.config_path, reloaded.config)
                self.assertEqual(exchange_records.read_records(path)[0]["status"], "pending_review")
                app.resolve_exchange(result["operation_id"], "failed")

    def test_unknown_slot_requires_confirmation_tied_to_latest_success(self):
        app = self.make_app()
        path = exchange_records.records_path(self.config_path, app.config)
        account = app.config["accounts"][0]
        operation_id = exchange_records.claim(path, account, plan())
        exchange_records.finish(path, operation_id, "success")
        records = exchange_records.read_records(path)
        records[0].pop("active_exchange_timestamp")
        exchange_records._write(path, records)
        app = self.reload_app()
        with mock.patch.object(web, "shop_client") as factory:
            post = factory.return_value.__enter__.return_value.post_json
            post.return_value = {"retcode": 0}
            with self.assertRaises(exchange_records.RepeatConfirmationRequired) as repeat:
                app.shop_exchange_once(plan(price=0, exchange_at=int(time.time()) + 1))
            self.assertEqual(repeat.exception.previous["operation_id"], operation_id)
            with self.assertRaises(exchange_records.RepeatConfirmationRequired):
                app.shop_exchange_plan_once("first")
            self.assertTrue(app.config["shop_exchange"]["plans"][0]["enable"])
            post.assert_not_called()
            result = app.shop_exchange_plan_once("first", repeat_operation_id=operation_id)
            self.assertTrue(result["ok"])
            with self.assertRaises(exchange_records.RepeatConfirmationRequired) as stale:
                app.shop_exchange_once(plan(price=0), repeat_operation_id=operation_id)
            self.assertEqual(stale.exception.previous["operation_id"], result["operation_id"])
            post.assert_called_once()
            self.assertTrue(app.shop_exchange_once(plan(price=0, account_uid="202"))["ok"])

    def test_confirmed_slot_is_shared_by_direct_and_scheduled_requests(self):
        app = self.make_app()
        platform_time = int(time.time()) - 60
        saved = app.config["shop_exchange"]["plans"][0]
        occurrence = ExchangeScheduler._attempt_key(saved, saved["exchange_at"])
        self.detail.side_effect = None
        self.detail.return_value = available_good(sale_start_time=platform_time)
        with mock.patch.object(web, "shop_client") as factory:
            post = factory.return_value.__enter__.return_value.post_json
            post.return_value = {"retcode": 0}
            app.run_shop_exchange_plan("first", occurrence, saved["plan_version"])
            app = self.reload_app()
            with self.assertRaisesRegex(ValueError, "本场次已兑换成功"):
                app.shop_exchange_once(plan(price=0, exchange_at=13, active_exchange_timestamp=123))
            post.assert_called_once()
            self.detail.return_value = available_good(sale_start_time=platform_time + 30)
            with self.assertRaisesRegex(ValueError, "场次已变化"):
                app.shop_exchange_once(plan(price=0), expected_active_time=platform_time)
            self.assertTrue(app.shop_exchange_once(plan(price=0), expected_active_time=platform_time + 30)["ok"])
            self.assertEqual(post.call_count, 2)
        records = exchange_records.read_records(exchange_records.records_path(self.config_path, app.config))
        self.assertEqual({item["active_exchange_timestamp"] for item in records}, {platform_time, platform_time + 30})
        self.assertEqual({item["exchange_at"] for item in records}, {0, saved["exchange_at"]})

    def test_success_deduplication_outlives_ended_history_limit(self):
        app = self.make_app()
        account = app.config["accounts"][0]
        path = exchange_records.records_path(self.config_path, app.config)
        target = plan(active_exchange_timestamp=17)
        operation = exchange_records.claim(path, account, target)
        record = exchange_records.read_records(path)[0]
        record.update(status="success", started_at="2000-01-01T00:00:00+08:00")
        later = [{**record, "operation_id": f"failure-{index}", "goods_id": f"other-{index}",
                  "status": "failed", "started_at": "2000-01-02T00:00:00+08:00"} for index in range(110)]
        exchange_records._write(path, [record, *later])
        self.assertEqual(len(exchange_records.read_records(path)), 101)
        self.assertIn(operation, {item["operation_id"] for item in exchange_records.read_records(path)})
        with self.assertRaisesRegex(ValueError, "本场次已兑换成功"):
            exchange_records.claim(path, account, target)

    def test_new_and_reenabled_auto_plans_require_future_time(self):
        app = self.make_app()
        second = plan("second", goods_id="other", account_id=app.config["accounts"][0]["account_id"], price=0)
        def add(candidate):
            return app.change_config_item({"action": "add_plan", "id": "second", "plan": candidate,
                                           "_revision": app.config_revision()}, "fake-owner")
        for timestamp in (0, int(time.time()) - 1, True):
            with self.assertRaisesRegex(ValueError, "未来"):
                add({**second, "exchange_at": timestamp})
        add({**second, "exchange_at": 0, "enable": False})
        payload = app.get_config()
        payload["schedule"]["time"] = "09:15"
        app.set_config(payload)
        self.assertEqual(app.config["schedule"]["time"], "09:15")
        payload = app.get_config()
        payload["shop_exchange"]["plans"][1]["enable"] = True
        with self.assertRaisesRegex(ValueError, "未来"):
            app.set_config(payload)
        future = int(time.time()) + 3600
        payload["shop_exchange"]["plans"][1]["exchange_at"] = future
        app.set_config(payload)
        self.assertEqual(app.exchange_scheduler._next_plan(), (1, future))
        payload = app.get_config()
        payload["shop_exchange"]["enable"] = False
        app.set_config(payload)
        self.assertIsNone(app.exchange_scheduler._next_plan())

    def setUp(self):
        super().setUp()
        self.start_worker = mock.patch.object(PlanWorker, "start").start()
        self.detail = mock.Mock(side_effect=available_good)
        self.addCleanup(mock.patch.stopall)

    def reload_app(self):
        app = web.WebApp(self.config_path)
        app.log = mock.Mock()
        app._send_exchange_push = mock.Mock()
        app.shop_good_detail = self.detail
        return app

    def make_app(self, plans=None):
        config = base_config()
        config["accounts"] = [
            {"name": "A", "stuid": "101", "cookie": "fake-a"},
            {"name": "B", "stuid": "202", "cookie": "fake-b"},
        ]
        config["shop_exchange"].update(enable=True, push=True, plans=plans or [plan()])
        self.write_config(config)
        return self.reload_app()

    def test_legacy_index_plan_is_paused_and_identity_survives_reload(self):
        legacy = plan()
        for key in ("plan_id", "plan_version", "account_uid"):
            legacy.pop(key)
        app = self.make_app([legacy])
        migrated = app.config["shop_exchange"]["plans"][0]
        self.assertFalse(migrated["enable"])
        self.assertTrue(migrated["needs_account_confirmation"])
        self.assertEqual(load_config(self.config_path)["shop_exchange"]["plans"][0]["plan_id"], migrated["plan_id"])
        with mock.patch.object(app, "_perform_shop_exchange") as request:
            with self.assertRaises(ValueError):
                app.shop_exchange_plan_once(migrated["plan_id"])
            request.assert_not_called()
        payload = app.get_config()
        payload["shop_exchange"]["plans"][0].update(account_uid="202", enable=True, exchange_at=int(time.time()) + 3600)
        app.set_config(payload)
        with mock.patch.object(app, "_perform_shop_exchange", return_value={"ok": True}) as request:
            app.shop_exchange_plan_once(migrated["plan_id"])
        self.assertEqual(request.call_args.args[1]["stuid"], "202")

    def test_binding_uses_uid_after_account_reorder_and_refuses_deleted_account(self):
        app = self.make_app()
        payload = app.get_config()
        payload["accounts"].reverse()
        app.set_config(payload)
        with mock.patch.object(app, "_perform_shop_exchange", return_value={"ok": False}) as request:
            app.shop_exchange_plan_once("first")
            self.assertEqual(request.call_args.args[1]["stuid"], "101")
            payload = app.get_config()
            payload["accounts"].pop()
            app.set_config(payload)
            with self.assertRaises(ValueError):
                app.shop_exchange_plan_once("first")
            self.assertEqual(request.call_count, 1)

    def test_manual_request_rejects_stale_version(self):
        app = self.make_app()
        old_version = app.config["shop_exchange"]["plans"][0]["plan_version"]
        payload = app.get_config()
        payload["shop_exchange"]["plans"][0]["address_id"] = "updated-address"
        app.set_config(payload)
        with mock.patch.object(app, "_perform_shop_exchange") as request:
            with self.assertRaisesRegex(ValueError, "计划已修改"):
                app.shop_exchange_plan_once("first", old_version)
            request.assert_not_called()
        self.assertFalse(app._exchange_tokens)

    def test_game_product_missing_role_is_rejected_before_network(self):
        app = self.make_app()
        with mock.patch.object(web, "shop_client") as client:
            with self.assertRaisesRegex(ValueError, "角色和区服"):
                app._perform_shop_exchange(app.config, app.config["accounts"][0], {
                    "goods_id": "gift", "type": 2, "device_fp": "fake-fp", "game_biz": "game",
                })
            client.assert_not_called()

    def test_failed_initial_persistence_releases_occupancy(self):
        app = self.make_app()
        with mock.patch("miyouqian.core.config._save_config", side_effect=OSError("fake disk error")), \
             mock.patch.object(app, "_perform_shop_exchange") as request:
            with self.assertRaisesRegex(OSError, "fake disk error"):
                app.shop_exchange_plan_once("first")
            request.assert_not_called()
        self.assertFalse(app._exchange_tokens)
        self.assertEqual(app.exchange_scheduler.status()["running_count"], 0)

    def test_invalid_exchange_response_releases_occupancy(self):
        app = self.make_app()
        with mock.patch.object(app, "_perform_shop_exchange", return_value=None):
            with self.assertRaisesRegex(ValueError, "返回格式错误"):
                app.shop_exchange_plan_once("first")
        self.assertFalse(app._exchange_tokens)
        self.assertEqual(app.exchange_scheduler.status()["running_count"], 0)
        saved = load_config(self.config_path)["shop_exchange"]["plans"][0]
        self.assertIn("返回格式错误", saved["last_result"])
        self.assertFalse(saved["enable"], "回执格式不明时应暂停，等待核对")

    def test_inflight_reorder_delete_and_edit_cannot_corrupt_another_plan(self):
        for action in ("reorder", "delete", "edit"):
            for fail in (False, True):
                with self.subTest(action=action, fail=fail):
                    app = self.make_app([plan(), plan("second", account_uid="202", goods_id="other")])
                    entered, release = threading.Event(), threading.Event()
                    errors, snapshots = [], []

                    def request(config, account, frozen, on_progress=None):
                        snapshots.append((config, account, frozen))
                        entered.set()
                        if not release.wait(5):
                            raise RuntimeError("test barrier timeout")
                        if fail:
                            raise RuntimeError("fake exchange error")
                        return {"ok": True, "message": "done", "retcode": 0}

                    def run():
                        try:
                            app.shop_exchange_plan_once("first")
                        except Exception as exc:
                            errors.append(exc)

                    with mock.patch.object(app, "_perform_shop_exchange", side_effect=request):
                        thread = threading.Thread(target=run)
                        thread.start()
                        try:
                            self.assertTrue(entered.wait(5))
                            payload = app.get_config()
                            payload["accounts"].reverse()
                            payload["accounts"][1]["name"] = "renamed"
                            if action == "reorder":
                                payload["shop_exchange"]["plans"].reverse()
                            elif action == "delete":
                                payload["shop_exchange"]["plans"].pop(0)
                            else:
                                payload["shop_exchange"]["plans"][0]["address_id"] = "new-address"
                            app.set_config(payload)
                        finally:
                            release.set()
                            thread.join(5)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(bool(errors), fail)
                    current = {p["plan_id"]: p for p in load_config(self.config_path)["shop_exchange"]["plans"]}
                    self.assertEqual(current["second"]["last_result"], "")
                    if action == "edit":
                        self.assertEqual(current["first"]["last_result"], "")
                        self.assertTrue(current["first"]["enable"])
                    elif action == "reorder":
                        self.assertIn("fake exchange error" if fail else "done", current["first"]["last_result"])
                        self.assertFalse(current["first"]["enable"], "成功或异常待核对都应暂停原计划")
                    self.assertEqual(snapshots[0][1]["name"], "A")
                    self.assertEqual(app._send_exchange_push.call_args.args[2]["account"], "A")
                    self.assertFalse(app._exchange_tokens)
                    self.assertEqual(app.exchange_scheduler.status()["running_count"], 0)

    def test_stale_worker_revalidates_id_version_time_and_enable(self):
        for action in ("delete", "address", "time", "disable", "account", "global"):
            with self.subTest(action=action):
                app = self.make_app()
                old = copy.deepcopy(app.config["shop_exchange"]["plans"][0])
                payload = app.get_config()
                target = payload["shop_exchange"]["plans"][0]
                if action == "delete":
                    payload["shop_exchange"]["plans"].clear()
                elif action == "global":
                    payload["shop_exchange"]["enable"] = False
                else:
                    key, value = {"address": ("address_id", "new"), "time": ("exchange_at", int(time.time()) + 3600),
                                  "disable": ("enable", False), "account": ("account_uid", "202")}[action]
                    target[key] = value
                app.set_config(payload)
                with mock.patch.object(app, "_perform_shop_exchange") as request:
                    with self.assertRaises(ValueError):
                        app.run_shop_exchange_plan(old["plan_id"], ExchangeScheduler._attempt_key(old, old["exchange_at"]), old["plan_version"])
                    request.assert_not_called()

    def test_worker_server_time_can_trigger_before_local_clock(self):
        app = self.make_app([plan(exchange_at=int(time.time()) + 10)])
        saved = app.config["shop_exchange"]["plans"][0]
        worker = PlanWorker(0, saved, saved["exchange_at"], "fake-worker",
                            app.run_shop_exchange_plan, app.log, ip_check=None)
        with mock.patch("miyouqian.service.exchange_scheduler.sync_server_time_offset", return_value=30), \
             mock.patch.object(app, "_perform_shop_exchange", return_value={"ok": True}) as request:
            worker._loop()
        request.assert_called_once()
        self.assertFalse(app.config["shop_exchange"]["plans"][0]["enable"])
        self.assertFalse(app._exchange_tokens)

    def test_stale_page_save_cannot_reenable_completed_exchange(self):
        for capture_during_run in (False, True):
            with self.subTest(capture_during_run=capture_during_run):
                app = self.make_app()
                stale = app.get_config()

                def perform(*args):
                    nonlocal stale
                    if capture_during_run:
                        stale = app.get_config()
                    return {"ok": True, "message": "fake success"}

                with mock.patch.object(app, "_perform_shop_exchange", side_effect=perform):
                    app.shop_exchange_plan_once("first")
                completed = app.config["shop_exchange"]["plans"][0]
                self.assertFalse(completed["enable"])
                stale["schedule"]["time"] = "12:34"
                app.set_config(stale)
                current = app.config["shop_exchange"]["plans"][0]
                self.assertFalse(current["enable"], "过期整页保存重新启用了已成功的计划")
                self.assertEqual(app.config["schedule"]["time"], "12:34")
                self.assertEqual(current["last_result"], completed["last_result"])
                fresh = app.get_config()
                fresh["shop_exchange"]["plans"][0].update(enable=True, exchange_at=int(time.time()) + 3600)
                app.set_config(fresh)
                self.assertTrue(app.config["shop_exchange"]["plans"][0]["enable"])

    def test_completion_guard_survives_reload_and_is_server_owned(self):
        app = self.make_app()
        stale = app.get_config()
        with mock.patch.object(app, "_perform_shop_exchange", return_value={"ok": True}):
            app.shop_exchange_plan_once("first")
        completed = load_config(self.config_path)["shop_exchange"]["plans"][0]
        self.assertTrue(completed.get("completion_token"))
        reloaded = web.WebApp(self.config_path)
        reloaded.log = mock.Mock()
        reloaded.set_config(stale)
        current = reloaded.config["shop_exchange"]["plans"][0]
        self.assertFalse(current["enable"])
        self.assertEqual(current["completion_token"], completed["completion_token"])
        payload = reloaded.get_config()
        payload["shop_exchange"]["plans"][0]["completion_token"] = "fake-client-token"
        reloaded.set_config(payload)
        self.assertEqual(reloaded.config["shop_exchange"]["plans"][0]["completion_token"], completed["completion_token"])

    def test_manual_and_automatic_execution_share_atomic_occupancy(self):
        for automatic_first in (False, True):
            with self.subTest(automatic_first=automatic_first):
                app = self.make_app()
                saved = app.config["shop_exchange"]["plans"][0]
                occurrence = ExchangeScheduler._attempt_key(saved, saved["exchange_at"])
                version = saved["plan_version"]
                entered, release = threading.Event(), threading.Event()
                errors = []

                def request(*args):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("test barrier timeout")
                    return {"ok": False, "message": "fake failure"}

                def automatic():
                    return app.run_shop_exchange_plan("first", occurrence, version)

                def manual():
                    return app.shop_exchange_plan_once("first")

                def run():
                    try:
                        (automatic if automatic_first else manual)()
                    except Exception as exc:
                        errors.append(exc)

                with mock.patch.object(app, "_perform_shop_exchange", side_effect=request) as perform:
                    thread = threading.Thread(target=run)
                    thread.start()
                    try:
                        self.assertTrue(entered.wait(5))
                        self.assertEqual(app.exchange_scheduler.status()["running_plan_ids"], ["first"])
                        with self.assertRaises((ValueError, RuntimeError)):
                            (manual if automatic_first else automatic)()
                    finally:
                        release.set()
                        thread.join(5)
                    self.assertEqual(perform.call_count, 1)
                self.assertFalse(errors)
                self.assertFalse(app._exchange_tokens)

    def test_duplicate_scheduler_and_executor_keep_first_plan(self):
        future = int(time.time()) + 3600
        app = self.make_app([plan(exchange_at=future), plan("second", exchange_at=future)])
        app.exchange_scheduler.start()
        self.assertEqual([worker.plan["plan_id"] for worker in app.exchange_scheduler._workers.values()], ["first"])
        app.exchange_scheduler.stop()
        second = app.config["shop_exchange"]["plans"][1]
        with mock.patch.object(app, "_perform_shop_exchange") as request:
            with self.assertRaisesRegex(ValueError, "第一条"):
                app.run_shop_exchange_plan("second", ExchangeScheduler._attempt_key(second, second["exchange_at"]), second["plan_version"])
            request.assert_not_called()

    def test_saved_plan_http_uses_id_and_direct_exchange_still_works(self):
        app = self.make_app()
        handler = web.Handler.__new__(web.Handler)
        handler.app = app
        handler.path = "/api/shop/exchange"
        handler._is_authenticated = lambda: True
        handler.send_json = mock.Mock()
        handler.send_error_json = mock.Mock()
        with mock.patch.object(app, "shop_exchange_plan_once", return_value={"ok": True}) as saved, \
             mock.patch.object(app, "shop_exchange_once", return_value={"ok": True}) as direct:
            handler.read_json = lambda: {"plan_id": "first"}
            handler.do_POST()
            saved.assert_called_once_with("first")
            direct_plan = plan()
            handler.read_json = lambda: {"plan": direct_plan}
            handler.do_POST()
            direct.assert_called_once_with(direct_plan)
            handler.read_json = lambda: {"plan_index": 0}
            handler.do_POST()
            handler.send_error_json.assert_called_once()
