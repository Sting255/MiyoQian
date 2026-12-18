# -*- coding: utf-8 -*-
"""容器/无沙箱环境下的浏览器启动与模型目录。

锁住三件事：
1. 容器里没有 setuid 沙箱时必须给 Chrome 加 --no-sandbox，否则浏览器直接退出；
2. 宿主机（Windows / 正常 Linux）保持沙箱，不能被顺手关掉；
3. MYQ_MODELS_DIR 能把模型目录指到可写卷（容器根文件系统只读）。
"""

from __future__ import annotations

import os
import pathlib
import unittest
from unittest import mock

from miyouqian.core.geetest import browser as gb
from miyouqian.core.geetest import nine


class SandboxDecisionTest(unittest.TestCase):
    def test_env_override_forces_no_sandbox(self) -> None:
        for value in ("1", "true", "yes", "on", "TRUE"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"MYQ_CHROME_NO_SANDBOX": value}):
                self.assertFalse(gb._chrome_sandbox_usable())

    def test_env_override_keeps_sandbox(self) -> None:
        for value in ("0", "false", "no", "off"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"MYQ_CHROME_NO_SANDBOX": value}):
                self.assertTrue(gb._chrome_sandbox_usable())

    def test_windows_always_uses_sandbox(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(gb.os, "name", "nt"):
            os.environ.pop("MYQ_CHROME_NO_SANDBOX", None)
            self.assertTrue(gb._chrome_sandbox_usable())

    def test_linux_without_setuid_sandbox_disables_sandbox(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(gb.os, "name", "posix"), \
             mock.patch.object(gb.os, "stat", side_effect=OSError("missing")):
            os.environ.pop("MYQ_CHROME_NO_SANDBOX", None)
            self.assertFalse(gb._chrome_sandbox_usable())

    def test_linux_with_setuid_sandbox_keeps_it(self) -> None:
        class Stat:
            st_mode = 0o4755

        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(gb.os, "name", "posix"), \
             mock.patch.object(gb.os, "stat", return_value=Stat()):
            os.environ.pop("MYQ_CHROME_NO_SANDBOX", None)
            self.assertTrue(gb._chrome_sandbox_usable())


class StartCommandTest(unittest.TestCase):
    def _command(self) -> list[str]:
        instance = object.__new__(gb.Browser)
        instance.port = 9333
        instance.profile = pathlib.Path("/tmp/profile")
        instance.headless = True
        instance.proxy = None
        instance._log = mock.Mock()
        instance.proc = None
        instance._wait_devtools = lambda: None
        instance._target_ws = lambda: "ws://x"
        page = mock.Mock()
        with mock.patch.object(gb, "find_browser", lambda: "chromium"), \
             mock.patch.object(gb, "CdpPage", lambda url, **kw: page), \
             mock.patch.object(gb.subprocess, "Popen") as popen:
            instance._start_once()
        return list(popen.call_args.args[0])

    def test_no_sandbox_flags_added_when_sandbox_unavailable(self) -> None:
        with mock.patch.object(gb, "_chrome_sandbox_usable", lambda: False):
            command = self._command()
        self.assertIn("--no-sandbox", command)
        self.assertIn("--disable-dev-shm-usage", command)

    def test_host_keeps_sandbox(self) -> None:
        with mock.patch.object(gb, "_chrome_sandbox_usable", lambda: True):
            command = self._command()
        self.assertNotIn("--no-sandbox", command)
        self.assertNotIn("--disable-dev-shm-usage", command)


class ModelsDirTest(unittest.TestCase):
    def test_env_override_wins(self) -> None:
        with mock.patch.dict(os.environ, {"MYQ_MODELS_DIR": "/app/state/models"}):
            self.assertEqual(nine.default_models_dir(), pathlib.Path("/app/state/models"))
            self.assertEqual(nine.model_path(), pathlib.Path("/app/state/models") / nine.MODEL_FILENAME)

    def test_blank_override_falls_back_to_repo(self) -> None:
        with mock.patch.dict(os.environ, {"MYQ_MODELS_DIR": "   "}):
            self.assertEqual(nine.default_models_dir(), nine.repo_root() / "data" / "models")


class DebugDirTest(unittest.TestCase):
    def test_falls_back_to_models_dir_when_repo_data_is_read_only(self) -> None:
        from miyouqian.core import captcha

        with mock.patch.dict(os.environ, {"MYQ_MODELS_DIR": "/app/state/models"}), \
             mock.patch.object(captcha, "_writable_target",
                               lambda folder: "state" in folder.parts):
            target = captcha._debug_dir({"storage": {"data_dir": "data"}})
        # 模型目录是 <可写卷>/models，现场图放在它的父目录下（与 data/models 的布局一致）
        self.assertEqual(target.parts[-2:], ("state", "captcha_debug"))

    def test_uses_data_dir_when_writable(self) -> None:
        from miyouqian.core import captcha

        with mock.patch.object(captcha, "_writable_target", lambda folder: True):
            target = captcha._debug_dir({"storage": {"data_dir": "data"}})
        self.assertEqual(target, nine.repo_root() / "data" / "captcha_debug")

    def test_writable_target_walks_up_to_existing_parent(self) -> None:
        from miyouqian.core import captcha

        folder = nine.repo_root() / "data" / "captcha_debug"
        self.assertTrue(captcha._writable_target(folder))


if __name__ == "__main__":
    unittest.main()
