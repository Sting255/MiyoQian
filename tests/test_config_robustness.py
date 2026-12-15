# -*- coding: utf-8 -*-
"""P8：配置段写成 null（YAML 里把键留空）不能让加载直接崩。

`accounts:` / `device:` / `captcha:` 这种留空写法在 YAML 里得到 None，
而 load_config 的 merge_dict 会把 None 原样盖到默认值上，
normalize_config 里的 setdefault 又因为「键已存在」而返回 None，
最终在 enumerate(None) / None.get(...) 处崩掉，用户只看到一句 traceback。
"""

from __future__ import annotations

import unittest
import copy
from pathlib import Path
from unittest import mock

from miyouqian.core.config import (
    DEFAULT_CONFIG, account_config, create_config, find_account, load_config,
    normalize_config, save_config, upsert_account,
)
from tests.support import IsolatedConfigTest


class NullSectionTest(IsolatedConfigTest):
    def test_every_top_level_section_tolerates_null(self) -> None:
        for key, default in DEFAULT_CONFIG.items():
            with self.subTest(section=key):
                path = self.write_config_yaml(f"enable: true\n{key}:\n")
                config = load_config(path)  # 不能抛异常
                self.assertIsNotNone(config.get(key), f"{key}: null 没有被兜底")
                if isinstance(default, bool):
                    self.assertIsInstance(config[key], bool, f"{key} 应为布尔")
                else:
                    self.assertIsInstance(
                        config[key], type(default), f"{key} 应为 {type(default).__name__}"
                    )

    def test_accounts_null_becomes_empty_list(self) -> None:
        path = self.write_config_yaml("enable: true\naccounts:\n")
        config = load_config(path)
        self.assertEqual(config["accounts"], [])

    def test_enable_null_is_not_treated_as_disabled(self) -> None:
        """`enable:` 留空时不能静默跳过全部签到。"""
        path = self.write_config_yaml("enable:\naccounts:\n  - name: A\n")
        config = load_config(path)
        self.assertTrue(config["enable"], "enable 为 null 时被判成了关闭，任务会整天不跑")

    def test_null_section_then_save_round_trips(self) -> None:
        """兜底之后必须能正常保存并再次加载（save_config 会建 data/ 子目录）。"""
        from miyouqian.core.config import save_config

        path = self.write_config_yaml("enable: true\ndevice:\ncaptcha:\npush:\n")
        config = load_config(path)
        save_config(path, config)
        again = load_config(path)
        self.assertIsInstance(again["device"], dict)
        self.assertIsInstance(again["captcha"], dict)
        self.assertIsInstance(again["push"], dict)
        self.assertEqual(again["device"]["name"], config["device"]["name"])

    def test_wrong_type_section_does_not_crash(self) -> None:
        path = self.write_config_yaml('enable: true\ngames: "genshin"\nbbs: 3\npush: []\n')
        config = load_config(path)
        self.assertIsInstance(config["games"], dict)
        self.assertIsInstance(config["bbs"], dict)
        self.assertIsInstance(config["push"], dict)


class ConfigurationEditingTest(IsolatedConfigTest):
    def test_new_install_defaults_match_example(self) -> None:
        create_config(self.config_path)
        created = load_config(self.config_path)
        example = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
        for section in created.keys() - {"device"}:
            with self.subTest(section=section):
                self.assertEqual(created[section], example[section])

    def test_sparse_overrides_keep_inheriting_after_roundtrip(self) -> None:
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["features"]["cloud_game_checkin"] = True
        config["accounts"] = [{"name": "A", "tasks": {
            "features": {"bbs_tasks": False},
            "games": {"black_list": {"genshin": ["excluded"]}},
            "bbs": {"forums": [2]},
        }}]
        save_config(self.config_path, config)
        loaded = load_config(self.config_path)
        account = loaded["accounts"][0]
        self.assertEqual(account["tasks"], config["accounts"][0]["tasks"])
        self.assertNotIn("cloud_game_checkin", account["tasks"]["features"])
        self.assertTrue(account_config(loaded, account)["features"]["cloud_game_checkin"])
        loaded["features"]["cloud_game_checkin"] = False
        self.assertFalse(account_config(loaded, account)["features"]["cloud_game_checkin"])

    def test_same_name_cli_selection_and_write_are_rejected(self) -> None:
        config = {"accounts": [{"name": "same", "stuid": "101"}, {"name": "same", "stuid": "202"}]}
        original = copy.deepcopy(config)
        with self.assertRaisesRegex(ValueError, "多个账号"):
            find_account(config, "same")
        with self.assertRaisesRegex(ValueError, "多个账号"):
            upsert_account(config, "same", {"stuid": "303"})
        self.assertEqual(config, original)

    def test_ambiguous_cli_login_is_rejected_before_network(self) -> None:
        from miyouqian.cli import command_login

        config = copy.deepcopy(DEFAULT_CONFIG)
        config["accounts"] = [{"name": "same", "stuid": "101"}, {"name": "same", "stuid": "202"}]
        self.write_config(config)
        with mock.patch("miyouqian.cli.ApiClient") as client:
            with self.assertRaisesRegex(ValueError, "多个账号"):
                command_login(self.config_path, "same", 120, False)
            client.assert_not_called()

    def test_invalid_account_reports_its_position(self) -> None:
        with self.assertRaisesRegex(ValueError, r"accounts\[0\]"):
            normalize_config({"accounts": [None]})

    def test_pair_write_failure_restores_old_files(self) -> None:
        from miyouqian.core import storage

        config = copy.deepcopy(DEFAULT_CONFIG)
        config["accounts"] = [{"name": "A", "stuid": "101", "cookie": "old-cookie"}]
        self.write_config(config)
        original = load_config(self.config_path)
        changed = copy.deepcopy(original)
        changed["accounts"][0]["cookie"] = "new-cookie"
        changed["schedule"]["time"] = "10:15"
        write = storage.atomic_write
        failed = False

        def fail_once(path, data):
            nonlocal failed
            if path == self.config_path.resolve() and not failed:
                failed = True
                raise OSError("模拟主配置写入失败")
            return write(path, data)

        with mock.patch.object(storage, "atomic_write", side_effect=fail_once):
            with self.assertRaises(OSError):
                save_config(self.config_path, changed)
        self.assertEqual(load_config(self.config_path), original)
        self.assertFalse(storage.journal_path(self.config_path).exists())

    def test_interrupted_commit_recovers_on_next_read(self) -> None:
        from miyouqian.core import storage

        config = copy.deepcopy(DEFAULT_CONFIG)
        config["accounts"] = [{"name": "A", "stuid": "101", "cookie": "old-cookie"}]
        self.write_config(config)
        original = load_config(self.config_path)
        changed = copy.deepcopy(original)
        changed["accounts"][0]["cookie"] = "new-cookie"
        write = storage.atomic_write

        def interrupted(path, data):
            if path == self.config_path.resolve():
                raise KeyboardInterrupt("模拟进程中断")
            return write(path, data)

        with mock.patch.object(storage, "atomic_write", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                save_config(self.config_path, changed)
        self.assertTrue(storage.journal_path(self.config_path).exists())
        other_path = self.dir / "other.yaml"
        other_path.write_text("accounts: []\n", encoding="utf-8")
        with self.assertRaisesRegex(OSError, "未完成"):
            load_config(other_path)
        with self.assertRaisesRegex(OSError, "未完成"):
            save_config(other_path, config)
        self.assertEqual(load_config(self.config_path), original)
        self.assertFalse(storage.journal_path(self.config_path).exists())

    def test_completed_commit_with_leftover_journal_keeps_new_values(self) -> None:
        from miyouqian.core import storage

        config = copy.deepcopy(DEFAULT_CONFIG)
        self.write_config(config)
        config["schedule"]["time"] = "10:15"
        journal = storage.journal_path(self.config_path.resolve())
        unlink = Path.unlink

        def keep_journal(path, *args, **kwargs):
            if path == journal:
                raise PermissionError("模拟恢复记录暂时被占用")
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", keep_journal):
            save_config(self.config_path, config)
        self.assertTrue(journal.exists())
        self.assertEqual(load_config(self.config_path)["schedule"]["time"], "10:15")
        self.assertFalse(journal.exists())


if __name__ == "__main__":
    unittest.main()
