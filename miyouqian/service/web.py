# -*- coding: utf-8 -*-
"""本地 Web 控制台。"""

from __future__ import annotations

import base64
import copy
import hashlib
import http.client
import io
import ipaddress
import json
import mimetypes
import os
import pathlib
import random
import secrets
import signal
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import qrcode

from .. import __version__, constants
from ..auth.login import AigisRequired, CaptchaLogin, QRLogin, _QrRefreshed
from ..auth import webcookie
from ..core import captcha as captcha_mod
from ..core import cookies, crypto
from ..core import devicefp
from ..core import exchange_records, notification_history, storage
from ..core.run_history import HISTORY_LIMIT, account_binding, history_path, read_runs, save_review
from ..core.config import (
    SHOP_RETRY_LIMITS,
    SENSITIVE_ACCOUNT_FIELDS,
    SUPPORTED_GAME_KEYS,
    account_config,
    edit_config,
    exchange_plan_signature,
    log_path,
    normalize_account_tasks,
    normalize_config,
    normalize_game_black_list,
    parse_bool,
    persist_task_credentials,
    run_state_path,
    runtime_path,
    validate_unique_account_uids,
)
from ..core.http import ApiClient, ApiError, shop_client
from ..core.geetest.browser import cleanup_stale_profiles
from ..core.geetest.nine import self_check as captcha_self_check
from ..core.ipcheck import probe_domestic_interface, probe_links
from ..core.logs import append_log, configure_logger, format_line, print_startup_banner
from ..tasks.bbs import BbsTasks
from ..tasks.games import GameCheckin
from ..tasks.shop_exchange import ShopExchange, nonnegative_quantity
from .exchange_scheduler import ExchangeScheduler
from .ip_guard import ensure_mainland_ip
from .notifier import build_push_title, push_run_result, send_push, send_exchange_push, push_channels
from .runner import run_tasks
from .scheduler import DailyScheduler

WEB_ROOT = pathlib.Path(__file__).resolve().parents[1] / "webui"

# 写进 runtime.json 与 /api/ping 的自我标识：用来确认端口上跑的是本应用，
# 而不是碰巧占了同一个端口的别的程序。
APP_ID = "miyouqian"


def _is_loopback(client: Any) -> bool:
    """是不是本机来源。用 ipaddress 而不是字符串白名单：IPv6 连接可能显示成
    `::ffff:127.0.0.1`，按字符串比会漏掉，导致单实例检查判无实例、双开。"""
    try:
        # ipv4_mapped 只有 IPv6Address 才有，IPv4 来源要 getattr 兜一下
        addr = ipaddress.ip_address(str(client or "").split("%", 1)[0])
        return (getattr(addr, "ipv4_mapped", None) or addr).is_loopback
    except ValueError:
        return False

# 「测试推送」用的示例日志：让用户在真正跑任务前就能看到推送长什么样
TEST_PUSH_SAMPLE = """# 账号 1/1: 示例账号
游戏社区签到汇总：成功 3，失败 0，跳过 0
云游戏签到汇总：成功 0，失败 0，跳过 0
米游币社区任务
米游币任务汇总：成功 1，失败 0，跳过 0，今日总共可获得 40，实际已获得 40，本次新增 40
社区任务结束：今日已得 40，还能获得 0，当前总计 352"""

# ---------------------------------------------------------------------------
# 密码认证工具
# ---------------------------------------------------------------------------
AUTH_COOKIE = "myq_token"
PASSWORD_PREFIX = "pbkdf2" + "-sha256$"
PASSWORD_ITERATIONS = 600_000


class ConfigConflict(ValueError):
    pass


class SessionExpired(PermissionError):
    pass

# 脱敏占位符：GET /api/config 用它代替真值。
# 前端是「整体取回 → 改动 → 整体 POST 回来」，所以保存时看到这个值
# （或空值）就按「未修改」处理，从服务端旧配置里把真值填回去。
MASKED_SECRET = "__MYQ_MASKED__"
# 账号凭证：stuid 故意不掩码——界面要显示 UID，而且它还是还原时的匹配键
MASKED_ACCOUNT_FIELDS = ("cookie", "stoken", "mid", "ltoken", "cookie_token")
MASKED_PUSH_FIELDS = ("token", "webhook", "secret", "access_token", "smtp_password")
MASKED_CAPTCHA_FIELDS = ("userkey",)


def session_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), PASSWORD_ITERATIONS).hex()
    return f"{PASSWORD_PREFIX}{PASSWORD_ITERATIONS}${salt}${digest}"


def is_hashed_password(value: str) -> bool:
    return value.startswith(PASSWORD_PREFIX) or (len(value) == 64 and all(c in "0123456789abcdef" for c in value))


def check_password(password: str, stored_hash: str) -> bool:
    if not stored_hash:
        return False
    if stored_hash.startswith(PASSWORD_PREFIX):
        try:
            _, count, salt, digest = stored_hash.split("$")
            if count != str(PASSWORD_ITERATIONS) or len(salt) != 32 or len(digest) != 64:
                return False
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(count))
            return secrets.compare_digest(actual, bytes.fromhex(digest))
        except (ValueError, TypeError):
            return False
    return secrets.compare_digest(hashlib.sha256(password.encode("utf-8")).hexdigest(), stored_hash)


def is_external_host(host: str) -> bool:
    """这个监听地址是不是「本机以外也能访问到」。

    注意空字符串要当作「没提供」而不是外网，否则 is_external_host("") 会返回 True。
    """
    text = str(host or "").strip().lower()
    if not text:
        return False
    return text not in ("127.0.0.1", "localhost", "::1", "[::1]", "0:0:0:0:0:0:0:1")


class WebApp:
    def __init__(self, config_path: pathlib.Path, bound_host: str = "") -> None:
        self.config_path = config_path
        # 初始化和旧格式迁移同样在锁内完成，生成的设备和计划身份只落盘一次。
        with edit_config(config_path, initialize=True) as config:
            password = str(config.get("web", {}).get("password") or "")
            if password and not is_hashed_password(password):
                config["web"]["password"] = hash_password(password)
        self.config = config
        # 实际监听地址（serve() 传进来）。
        # 判断要不要密码必须看这个值，不能只看 config 里的 web.host：
        # Dockerfile 用 `--host 0.0.0.0` 启动，而 config.example.yaml 里写的是 127.0.0.1，
        # 只看 config 会让控制台在局域网上完全不需要认证。
        self.bound_host = str(bound_host or "")
        self.log_file = log_path(config_path, self.config)
        configure_logger(self.log_file)
        self.lock = threading.RLock()
        self._reload_pending = False
        self.logs: list[str] = []
        self._log_stream = secrets.token_hex(12)
        self._log_sequence = 0
        self.login_state: dict[str, Any] = {"running": False, "status": "idle"}
        self._login_expires = 0.0
        self._draft_credentials: dict[str, dict[str, Any]] = {}
        self._captcha_attempts: dict[str, dict[str, Any]] = {}
        self._device_revision_update: dict[str, Any] = {}
        self._reviewing: set[str] = set()
        self._qr_refresh = threading.Event()
        self._login_cancel = threading.Event()
        self._login_generation = 0
        self._exchange_tokens: dict[str, str] = {}
        self.scheduler = DailyScheduler(
            self.config,
            self.run_all,
            lambda message: self.log(message, "scheduler"),
            state_path=run_state_path(config_path, self.config),
        )
        self.exchange_scheduler = ExchangeScheduler(
            self.config,
            self.run_shop_exchange_plan,
            lambda message: self.log(message, "exchange"),
        )
        self._sessions: dict[str, float] = {}
        # 实际绑定端口（serve() 拿到后回填；0 表示还没绑上）
        self.bound_port = 0
        self.started_at = datetime.now().isoformat(timespec="seconds")

    def ping(self, client: str = "") -> dict[str, Any]:
        """免认证探活：单实例检查与看门狗靠它确认「这个端口上是本应用」。

        只有回环来源才回 pid / started_at；外网模式下匿名请求只该知道是不是本应用。
        """
        info: dict[str, Any] = {"app": APP_ID, "port": self.bound_port}
        if _is_loopback(client):
            info["pid"] = os.getpid()
            info["started_at"] = self.started_at
        return info

    def _publish_config(self, config: dict[str, Any]) -> None:
        """调用方持有应用锁，且候选配置已成功落盘。"""
        if config == self.config and not self._reload_pending:
            return
        if any(config["web"].get(field) != self.config["web"].get(field)
               for field in ("password", "host", "secure_cookie")):
            self._clear_sessions()
        self.config = config
        self._reload_pending = True
        try:
            self.log_file = log_path(self.config_path, config)
            configure_logger(self.log_file)
            self.scheduler.reload(config)
            self.exchange_scheduler.reload(config)
        except Exception as exc:
            raise ConfigConflict("配置已写入，服务加载失败。请检查日志目录和调度状态，重新载入时将再次尝试生效。") from exc
        self._reload_pending = False

    @contextmanager
    def _edit_config(self):
        with self.lock:
            with edit_config(self.config_path) as config:
                password = str(config["web"].get("password") or "")
                if password and not is_hashed_password(password):
                    config["web"]["password"] = hash_password(password)
                yield config
            self._publish_config(config)

    def refresh_config(self) -> None:
        with self._edit_config():
            pass

    @property
    def need_auth(self) -> bool:
        """监听外网时默认必须认证；`web.auth: false` 可显式关掉（仅限可信局域网）。"""
        web = self.config.get("web") or {}
        if not parse_bool(web.get("auth", True)):
            return False
        config_host = str(web.get("host", "127.0.0.1"))
        return is_external_host(self.bound_host) or is_external_host(config_host)

    @property
    def password_is_set(self) -> bool:
        return bool(self.config.get("web", {}).get("password", ""))

    def _create_session(self) -> str:
        token = secrets.token_hex(32)
        with self.lock:
            now = time.monotonic()
            for key, expiry in list(self._sessions.items()):
                if expiry <= now:
                    self._remove_session(key)
            self._sessions[session_key(token)] = now + 7 * 24 * 60 * 60
        return token

    def _check_session(self, token: str) -> bool:
        if not token:
            return False
        with self.lock:
            key = session_key(token)
            if self._sessions.get(key, 0) <= time.monotonic():
                self._remove_session(key)
                return False
            return True

    def _clear_sessions(self) -> None:
        self._sessions.clear()
        self._login_cancel.set()
        self._login_generation += 1
        self.login_state = {"running": False, "status": "idle"}
        self._login_expires = 0
        self._draft_credentials.clear()
        self._captcha_attempts.clear()

    def _remove_session(self, key: str) -> None:
        if self._sessions.pop(key, None) is None:
            return
        prefix = key + ":"
        for pending in (self._draft_credentials, self._captcha_attempts):
            for identifier, item in list(pending.items()):
                if item["owner"].startswith(prefix):
                    pending.pop(identifier)
        if self.login_state.get("_owner", "").startswith(prefix):
            self._login_cancel.set()
            self._login_generation += 1
            self._login_expires = 0
            self.login_state = {"running": False, "status": "idle"}

    def _check_login_owner(self, owner: str) -> None:
        if self.need_auth:
            key = owner.partition(":")[0]
            if self._sessions.get(key, 0) <= time.monotonic():
                self._remove_session(key)
                raise SessionExpired("未登录")

    def auth_logout(self, token: str) -> None:
        with self.lock:
            self._remove_session(session_key(token))

    def auth_setup(self, password: str) -> str:
        self.refresh_config()
        if not self.need_auth:
            raise ValueError("当前为内网模式，无需设置密码")
        if self.password_is_set:
            raise ValueError("密码已设置，不能重复设置")
        if len(password.strip()) < 4:
            raise ValueError("密码长度至少 4 位")
        with self.lock:
            with self._edit_config() as config:
                if config["web"].get("password"):
                    raise ValueError("密码已设置，不能重复设置")
                config["web"]["password"] = hash_password(password)
            token = self._create_session()
        self.log("已设置外网访问密码", "auth")
        return token

    def auth_login(self, password: str) -> str:
        self.refresh_config()
        if not self.need_auth:
            raise ValueError("当前为内网模式，无需登录")
        stored_hash = str(self.config["web"].get("password") or "")
        if not stored_hash:
            raise ValueError("密码未设置，请先在服务器运行 web-password")
        if not check_password(password, stored_hash):
            raise ValueError("密码错误")
        with self.lock:
            with self._edit_config() as config:
                if config["web"].get("password") != stored_hash:
                    raise ValueError("访问密码已更新，请重新登录")
                if not stored_hash.startswith(PASSWORD_PREFIX):
                    config["web"]["password"] = hash_password(password)
            return self._create_session()

    def auth_status(self) -> dict[str, Any]:
        self.refresh_config()
        return {
            "need_auth": self.need_auth,
            "password_set": self.password_is_set,
        }

    def start(self) -> None:
        # 解验证码会建临时 profile 目录，正常用完就删；万一有没删干净的，
        # 在这里兜底清扫，避免进程和磁盘一起越积越多。
        try:
            stale = cleanup_stale_profiles()
            if stale:
                self.log(f"已清理上次残留的验证码临时目录 {stale} 个", "startup")
        except Exception as exc:
            self.log(f"清理验证码临时目录失败: {exc}", "startup")
        self.scheduler.start()
        self.exchange_scheduler.start()

    def stop(self) -> None:
        with self.lock:
            self._clear_sessions()
        self.scheduler.stop()
        self.exchange_scheduler.stop()

    def log(self, message: str, component: str = "web") -> None:
        line = format_line(message, component)
        with self.lock:
            self.logs.append(line)
            self._log_sequence += 1
            self.logs = self.logs[-500:]
            log_file = self.log_file
        append_log(log_file, line, component=component)

    def run_all(self, stop_event: Any = None, *, account_id: str = "", revision: str = "",
                retry_run: str = "") -> list[str]:
        with self.lock:
            self.refresh_config()
            initial = copy.deepcopy(self.config)
            config = copy.deepcopy(initial)
            retry_roles = self._retry_roles(retry_run, account_id) if retry_run else None
            if account_id:
                if revision != self.config_revision():
                    raise ConfigConflict("任务配置已变化，请重新预览后执行")
                matches = [account for account in config.get("accounts") or [] if account.get("account_id") == account_id]
                if len(matches) != 1:
                    raise ValueError("账号已删除，请刷新页面")
                config["accounts"] = matches
        try:
            self.log("任务编排开始", "task")
            lines = run_tasks(
                config,
                str(self.config_path),
                emit_component=lambda message, component: self.log(message, component),
                stop_event=stop_event,
                # 补跑：跳过今天已经跑完的账号，由 runner 保证第一个实际执行的账号不等待
                skip_accounts=set() if account_id else self.scheduler.resume_skip_accounts(),
                skip_exhausted_accounts=set() if account_id else self.scheduler.resume_exhausted_accounts(),
                on_account_done=None if account_id else self.scheduler.mark_account_done,
                on_account_failed=None if account_id else self.scheduler.mark_account_failed,
                on_account_unfinished=None if account_id else self.scheduler.mark_account_unfinished,
                persist=lambda completed: self._persist_task_credentials(initial, completed),
                source="retry" if retry_run else "account" if account_id else self.scheduler.run_source,
                retry_roles=retry_roles,
                parent_run_id=retry_run,
            )
        except Exception as exc:
            push_result = send_push(config, "米游签任务失败", str(exc), success=False,
                                    history=self.notification_path(config), kind="error")
            if push_result:
                self.log(push_result, "push")
            raise
        self.log("任务编排完成，准备发送推送", "task")
        _success, push_result = push_run_result(config, lines)
        if push_result:
            self.log(push_result, "push")
        return []

    def _retry_roles(self, run_id: str, account_id: str) -> dict[str, set[str]]:
        runs = read_runs(history_path(self.config_path, self.config), HISTORY_LIMIT)
        roles = retry_targets(runs, self.config).get((run_id, account_id))
        if not roles:
            raise ValueError("当前没有可补跑的失败角色，请核对日期、账号与最新执行结果")
        return roles

    def retry_preview(self, run_id: str, account_id: str) -> dict[str, Any]:
        with self.lock:
            self.refresh_config()
            roles = self._retry_roles(run_id, account_id)
            account = next(item for item in self.config["accounts"] if item["account_id"] == account_id)
            return {"games": {game: len(targets) for game, targets in roles.items()},
                    "name": display_account_name(account),
                    "_revision": self.config_revision()}

    def review_checkin(self, run_id: str, account_id: str) -> dict[str, Any]:
        with self.lock:
            self.refresh_config()
            config = copy.deepcopy(self.config)
            path = history_path(self.config_path, config)
            runs = read_runs(path, HISTORY_LIMIT)
            target = review_targets(runs, config).get((run_id, account_id))
            if not target:
                raise ValueError("只能核对今天的未完成任务，请检查账号绑定和任务设置")
            account, roles, check_bbs = target
            binding = account_binding(account)
            if binding in self._reviewing:
                raise ValueError("该账号正在核对，请稍候")
            self._reviewing.add(binding)
        try:
            effective = account_config(config, account)
            if not ensure_mainland_ip(effective, lambda _: None, wait=False):
                raise ValueError("当前出口未通过 IP 检查，暂时无法核对")
            results = []
            with ApiClient(timeout=10, jitter_range=None, connect_retries=0,
                           domestic_interface=effective["ip_guard"].get("domestic_interface")) as client:
                games = GameCheckin(client, effective, account)
                for game, items in roles.items():
                    results.extend(games.review_roles(game, items))
                if check_bbs:
                    results.extend(BbsTasks(client, effective, account).review_missions())
            if not results:
                raise ValueError("当前没有可核对的任务")
            with self.lock:
                self.refresh_config()
                if not any(account_binding(item) == binding for item in self.config["accounts"]):
                    raise ValueError("账号绑定已变化，请刷新运行记录")
                return save_review(path, run_id, binding, results)
        finally:
            with self.lock:
                self._reviewing.discard(binding)

    def account_preview(self, account_id: str) -> dict[str, Any]:
        with self.lock:
            self.refresh_config()
            matches = [account for account in self.config.get("accounts") or [] if account.get("account_id") == account_id]
            if len(matches) != 1:
                raise ValueError("账号不存在或身份不唯一")
            account = matches[0]
            effective = account_config(self.config, account)
            return {"account_id": account_id, "name": display_account_name(account),
                    "_revision": self.config_revision(), "enabled": effective.get("enable", True),
                    "features": effective["features"], "games": effective["games"],
                    "cloud_games": effective["cloud_games"]["enabled"], "bbs": effective["bbs"],
                    "overrides": copy.deepcopy(account.get("tasks") or {}),
                    "credentials": {"cookie": bool(account.get("cookie")), "stoken": bool(account.get("stoken")),
                                    "cloud": {key: bool(value) for key, value in account.get("cloud_games", {}).get("tokens", {}).items()}}}

    def account_roles(self, account_id: str) -> dict[str, Any]:
        """查询账号在每个启用游戏下的绑定角色，供控制台选择要签到的角色。"""
        with self.lock:
            self.refresh_config()
            matches = [account for account in self.config.get("accounts") or [] if account.get("account_id") == account_id]
            if len(matches) != 1:
                raise ValueError("账号不存在或身份不唯一")
            account = copy.deepcopy(matches[0])
            effective = account_config(self.config, account)
            revision = self.config_revision()
        if not (str(account.get("cookie") or "").strip() or str(account.get("stoken") or "").strip()):
            raise ValueError("该账号还没有登录凭证，请先完成登录")
        result = {"account_id": account_id, "name": display_account_name(account),
                  "games": [], "_revision": revision}
        if not effective.get("games", {}).get("enabled"):
            return result
        if not ensure_mainland_ip(effective, lambda _: None, wait=False):
            raise ValueError("当前出口未通过 IP 检查，暂时无法查询角色")
        try:
            with ApiClient(timeout=10, jitter_range=None, connect_retries=0,
                           domestic_interface=effective["ip_guard"].get("domestic_interface")) as client:
                result["games"] = GameCheckin(client, effective, account).list_roles()
        except ApiError as exc:
            raise ValueError(f"查询绑定角色失败：{exc}") from exc
        return result

    def set_account_roles(self, payload: dict[str, Any]) -> dict[str, Any]:
        """按账号保存要排除签到的角色 UID（写入该账号的 tasks.games.black_list）。"""
        account_id = str(payload.get("account_id") or "").strip()
        revision = str(payload.get("_revision") or "")
        raw = payload.get("black_list")
        if not account_id or not isinstance(raw, dict):
            raise ValueError("缺少账号或角色排除设置")
        unknown = [str(game) for game in raw if str(game) not in SUPPORTED_GAME_KEYS]
        if unknown:
            raise ValueError(f"不支持的游戏: {'、'.join(unknown)}")
        requested = normalize_game_black_list(raw)
        with self._edit_config() as current:
            if self.config_revision(current) != revision:
                raise ConfigConflict("配置已更新，请刷新页面后重新选择角色")
            matches = [item for item in current.get("accounts") or [] if item.get("account_id") == account_id]
            if len(matches) != 1:
                raise ConfigConflict("账号已删除或身份发生变化，请刷新页面")
            account = matches[0]
            before = copy.deepcopy(account.get("tasks") or {})
            tasks = copy.deepcopy(before)
            games = tasks.get("games")
            if not isinstance(games, dict):
                games = tasks["games"] = {}
            excluded = dict(games.get("black_list") or {})
            for game, uids in requested.items():
                if uids:
                    excluded[game] = uids
                else:
                    excluded.pop(game, None)
            if excluded:
                games["black_list"] = excluded
            else:
                games.pop("black_list", None)
                if not games:
                    tasks.pop("games", None)
            candidate = {"tasks": tasks}
            normalize_account_tasks(candidate)
            after = candidate.get("tasks") or {}
            if after != before:
                if after:
                    account["tasks"] = after
                else:
                    account.pop("tasks", None)
        return {"account_id": account_id, "before": before, "after": after, "changed": before != after,
                **self.config_versions(current)}

    def copy_account_tasks(self, source_id: str, target_id: str, revision: str, *, confirm: bool) -> dict[str, Any]:
        if not source_id or not target_id or source_id == target_id:
            raise ValueError("请选择两个不同的已保存账号")
        with self._edit_config() as current:
            if self.config_revision(current) != revision:
                raise ConfigConflict("配置已更新，请刷新页面后重新预览任务设置")
            accounts = {account["account_id"]: account for account in current["accounts"]}
            if source_id not in accounts or target_id not in accounts:
                raise ValueError("来源或目标账号已删除，请刷新页面")
            source, target = accounts[source_id], accounts[target_id]
            before = copy.deepcopy(target.get("tasks") or {})
            copied = copy.deepcopy(source.get("tasks") or {})
            games = copied.setdefault("games", {})
            games.pop("black_list", None)
            if "black_list" in before.get("games", {}):
                games["black_list"] = before["games"]["black_list"]
            candidate = {"tasks": copied}
            normalize_account_tasks(candidate)
            after = candidate.get("tasks", {})
            if confirm and before != after:
                if after:
                    target["tasks"] = after
                else:
                    target.pop("tasks", None)
        return {"before": before, "after": after, "changed": before != after,
                **self.config_versions(current)}

    def _persist_task_credentials(self, initial: dict[str, Any], completed: dict[str, Any]) -> None:
        """只合并任务刷新的 Cookie；并发重新登录、删除和设置修改以当前配置为准。"""
        with self.lock:
            saved = persist_task_credentials(self.config_path, initial, completed)
            self._publish_config(saved)

    def stop_run(self) -> bool:
        """停止正在执行的任务。"""
        if not self.scheduler.stop_run():
            return False
        self.log("收到网页停止请求，正在中断当前任务", "scheduler")
        return True

    def notification_path(self, config: dict[str, Any]) -> pathlib.Path:
        return history_path(self.config_path, config).with_name(notification_history.FILENAME)

    def test_push_channels(self, provider: str = "", *, resend: str = "") -> str:
        with self.lock:
            self.refresh_config()
            config = copy.deepcopy(self.config)
        channels = push_channels(config.get("push") or {})
        if provider:
            channels = [channel for channel in channels if channel.get("provider") == provider]
            if len(channels) != 1:
                raise ValueError("请选择唯一且已启用的推送渠道")
            config["push"]["channels"] = channels
        if not channels:
            raise ValueError("请先启用至少一个推送通道")
        if resend:
            if not provider:
                raise ValueError("请选择需要重发的渠道")
            return send_push(config, "", "", force=True, history=self.notification_path(config),
                             kind="resend", parent=resend)
        lines = [line for line in TEST_PUSH_SAMPLE.strip().splitlines() if line.strip()]
        result = send_push(
            config,
            "【推送测试】" + build_push_title(lines, True),
            "\n".join(lines),
            success=True,
            # 测试推送必须真发：error_only 开启后它不能被当成「成功通知」吞掉
            force=True,
            history=self.notification_path(config), kind="test",
        )
        if result:
            self.log(result, "push")
        return result or "推送测试已完成"

    def check_ip(self) -> dict[str, Any]:
        """立即检测一次出口 IP：国内直连链路 + 境外链路分别查。"""
        with self.lock:
            guard = copy.deepcopy(self.config.get("ip_guard") or {})
        interface = guard.get("domestic_interface")
        report = (
            probe_domestic_interface(interface)
            if interface is not None else probe_links(domestic=guard.get("endpoints") or None)
        )
        result = report.to_dict()
        result["domestic_interface"] = interface
        if report.split:
            summary = f"两条探测链路出口不同：{report.reason}"
        elif report.blocked:
            summary = f"境外出口：{report.reason}"
        elif report.mainland is True:
            summary = f"中国大陆：{report.location.label}"
        else:
            summary = f"属地未知：{report.reason}"
        self.log(f"出口 IP 检测：{summary}", "ip")
        return result

    def check_captcha_env(self) -> dict[str, Any]:
        """真实拉起一次 Chrome + harness 页面，验证本地识别环境可用。

        沙箱里测不了这个（命名管道被禁），必须放到服务环境里跑；
        不碰账号、不下载模型，只验证「浏览器起得来、页面打得开」。
        """
        with self.lock:
            channel = copy.deepcopy(captcha_mod._active_channel(self.config))
            interface = captcha_mod.domestic_interface(self.config)
        headless = bool(channel.get("headless", True)) if channel else True
        result = captcha_self_check(headless=headless, interface=interface)
        if result.get("ok"):
            self.log(
                f"验证码环境自检通过（{result.get('browser', '?')}，耗时 {result.get('seconds', '?')} 秒）",
                "captcha",
            )
        else:
            self.log(f"验证码环境自检失败：{result.get('error', '未知错误')}", "captcha")
        return result

    def status(self, owner: str = "", *, cursor: str = "", snapshot: str = "") -> dict[str, Any]:
        with self.lock:
            self._expire_login()
            logs = list(self.logs[-300:])
            stream, _, sequence = cursor.partition(".")
            offset = int(sequence) if sequence.isascii() and sequence.isdigit() and len(sequence) <= 20 else -1
            delta = stream == self._log_stream and self._log_sequence - len(logs) <= offset <= self._log_sequence
            if delta:
                logs = logs[len(logs) - (self._log_sequence - offset):]
            next_cursor = f"{self._log_stream}.{self._log_sequence}"
            login_state = copy.deepcopy(self.login_state)
            if login_state.get("_owner", "") != owner:
                login_state = {"running": False, "status": "idle"}
            login_state.pop("_owner", None)
            shop_exchange = copy.deepcopy(self.config.get("shop_exchange", {}))
            versions = self.config_versions(self.config)
        try:
            recent_runs = self.run_history(60)
            history_error = ""
        except (OSError, ValueError):
            recent_runs = []
            history_error = "运行历史无法读取，请检查数据目录中的 run_history.json"
        try:
            records = exchange_records.read_records(exchange_records.records_path(self.config_path, self.config))
            pending = [item for item in records if item["status"] == "pending_review" or item.get("plan_sync_pending")]
            ended = [item for item in records if item["status"] != "pending_review" and not item.get("plan_sync_pending")]
            exchanges = [{key: value for key, value in item.items() if key not in {"pid", "host"}}
                         for item in pending + ended[:100]]
            exchange_error = ""
        except (OSError, ValueError):
            exchanges = []
            exchange_error = "兑换记录无法读取，请检查 exchange_records.json"
        sections = {
            **versions,
            "shop_exchange": shop_exchange,
            "recent_runs": recent_runs,
            "history_error": history_error,
            "exchange_records": exchanges,
            "exchange_error": exchange_error,
        }
        version = self.config_revision(sections)
        return {
            "scheduler": self.scheduler.status(),
            "exchange_scheduler": self.exchange_scheduler.status(),
            "login": login_state,
            "logs": logs,
            "log_cursor": next_cursor,
            "logs_delta": delta,
            "snapshot": version,
            **(sections if snapshot != version else {}),
        }

    def run_history(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.lock:
            config = self.config
        runs = read_runs(history_path(self.config_path, config), limit)
        targets = retry_targets(runs, config)
        reviews = review_targets(runs, config)
        for run in runs:
            run["can_retry"] = []
            for account in run["accounts"]:
                account["can_review"] = (run["run_id"], account.get("account_id")) in reviews
                account.pop("binding", None)
                if (run["run_id"], account.get("account_id")) in targets:
                    run["can_retry"].append(account["account_id"])
                for game in account.get("games", []):
                    game.pop("role", None)
        return runs

    def diagnostics(self) -> dict[str, Any]:
        scheduler = self.scheduler.status()
        exchange = self.exchange_scheduler.status()
        with self.lock:
            config = self.config
            directory = history_path(self.config_path, config).parent
            accounts = len(config.get("accounts") or [])
            plans = config["shop_exchange"]["plans"]
        deliveries = None
        try:
            runs = read_runs(directory / "run_history.json", 1)
            latest = runs[0]["status"] if runs else "empty"
            counts = Counter(item.get("status") for item in runs[0].get("deliveries", [])
                             if isinstance(item.get("status"), str)) if runs else Counter()
            deliveries = {state: counts[state] for state in ("success", "failed", "unknown")}
            if latest not in {"empty", "running", "success", "failed", "partial", "stopped", "interrupted", "skipped"}:
                latest = "unknown"
        except (OSError, ValueError):
            latest = "unreadable"
        try:
            records = exchange_records.read_records(exchange_records.records_path(self.config_path, config))
            pending = sum(item["status"] == "pending_review" or bool(item.get("plan_sync_pending")) for item in records)
        except (OSError, ValueError):
            pending = None
        checked_at = datetime.now().astimezone()
        # 调度线程在随机等待和执行期间会阻塞，只有空闲时才检查循环间隔。
        overdue = False
        if scheduler["thread_alive"] and not scheduler["running"] and not scheduler["waiting_jitter"]:
            heartbeat = datetime.fromisoformat(scheduler["heartbeat"] or self.started_at).astimezone()
            overdue = (checked_at - heartbeat).total_seconds() > 150
        active = [plan for plan in plans if plan.get("enable") and plan.get("auto")]
        return {
            "version": __version__, "python": sys.version.split()[0], "platform": sys.platform,
            "mode": "web", "checked_at": checked_at.isoformat(timespec="seconds"),
            "started_at": self.started_at, "accounts": accounts, "last_result": latest,
            "last_run_deliveries": deliveries,
            "exchange": {"enabled": exchange["enabled"], "plans": len(plans), "workers": exchange["worker_count"],
                         "running": exchange["running_count"], "error": bool(exchange["last_error"]),
                         "duplicate_groups": len(ExchangeScheduler.duplicate_worker_keys(active))},
            "pending_exchanges": pending, "config_readable": True,
            "data_directory_writable": directory.is_dir() and os.access(directory, os.W_OK),
            "scheduler": {field: scheduler[field] for field in (
                "enabled", "thread_alive", "running", "heartbeat", "next_run", "window_end",
                "waiting_jitter", "timezone", "state_write_error")},
            "scheduler_error": bool(scheduler["last_error"]), "heartbeat_overdue": overdue,
        }

    def get_config(self) -> dict[str, Any]:
        with self.lock:
            self.refresh_config()
            payload = public_config(self.config)
            payload.update(self.config_versions(self.config))
            return payload

    def config_versions(self, config: dict[str, Any]) -> dict[str, str]:
        # 页面只刷新兑换区域时，必须确认其余设置仍与页面上次读取的版本一致。
        other = {key: value for key, value in config.items() if key != "shop_exchange"}
        return {"_revision": self.config_revision(config), "_non_shop_revision": self.config_revision(other)}

    def config_revision(self, config: dict[str, Any] | None = None) -> str:
        # 只向页面返回不可反推配置内容的版本标识，服务重启后旧页面重新读取。
        if not hasattr(self, "_revision_key"):
            self._revision_key = secrets.token_bytes(32)
        raw = json.dumps(self.config if config is None else config, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.blake2b(raw, key=self._revision_key, digest_size=24).hexdigest()

    def change_config_item(self, payload: dict[str, Any], owner: str) -> dict[str, Any]:
        action = payload.get("action")
        identity = str(payload.get("id") or "").strip()
        if not identity:
            raise ValueError("缺少账号或计划编号")
        with self._edit_config() as current:
            self._check_login_owner(owner)
            if current["web"] != self.config["web"] or self.config_revision(current) != payload.get("_revision"):
                raise ConfigConflict("配置已更新，请重新载入并核对后再操作。")
            plans = current["shop_exchange"]["plans"]
            if action == "remove_account":
                account = next((item for item in current["accounts"] if item["account_id"] == identity), None)
                if account is None:
                    raise ConfigConflict("账号已删除，请重新载入配置。")
                if self.login_state.get("running") and self.login_state.get("account_id") == identity:
                    raise ValueError("请先结束此账号正在进行的登录")
                if any(plan["account_id"] == identity and plan["plan_id"] in self._exchange_tokens for plan in plans):
                    raise ValueError("此账号有正在执行的兑换计划，请等待执行结束")
                current["accounts"].remove(account)
                for plan in plans:
                    if plan["account_id"] == identity:
                        plan["enable"] = False
                        plan["plan_version"] = secrets.token_hex(16)
            elif action == "remove_plan":
                plan = next((item for item in plans if item["plan_id"] == identity), None)
                if plan is None:
                    raise ConfigConflict("计划已删除，请重新载入配置。")
                if identity in self._exchange_tokens:
                    raise ValueError("计划正在执行，请等待执行结束")
                plans.remove(plan)
            elif action == "add_plan":
                candidate = payload.get("plan")
                if not isinstance(candidate, dict) or candidate.get("plan_id") != identity:
                    raise ValueError("计划编号不一致，请重新选择商品")
                self._exchange_account(current, candidate)
                self._validate_exchange_target(candidate)
                if type(candidate.get("price")) is not int or candidate["price"] < 0:
                    raise ValueError("价格暂时无法确认，请重新选择商品")
                if not candidate.get("account_id") or not str(candidate.get("goods_id") or "").strip():
                    raise ValueError("请重新选择商品和已保存的账号")
                if any(item["plan_id"] == identity or (item["account_id"] == candidate["account_id"] and
                        item["goods_id"] == str(candidate["goods_id"]).strip()) for item in plans):
                    raise ValueError("同账号已有相同计划")
                self._validate_plan_schedule(candidate)
                plans.append({**candidate, "plan_version": secrets.token_hex(16), "last_run": "",
                              "completion_token": "", "last_result": "", "last_attempt_key": ""})
            else:
                raise ValueError("未知的配置操作")
        return {**self.config_versions(current), "shop_exchange": current["shop_exchange"]}

    def set_config(self, payload: dict[str, Any], *, require_revision: bool = False, owner: str = "") -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("配置必须是 JSON 对象")
        payload = copy.deepcopy(payload)
        shop = payload.get("shop_exchange")
        if require_revision and isinstance(shop, dict):
            for key, (minimum, maximum) in SHOP_RETRY_LIMITS.items():
                if key not in shop:
                    continue
                value = shop[key]
                if type(value) not in (int, float) or not minimum <= value <= maximum:
                    label = "兑换重试时长" if key == "retry_seconds" else "兑换重试间隔"
                    raise ValueError(f"{label}须为 {minimum} 至 {maximum} 秒")
        revision = payload.pop("_revision", None)
        payload.pop("_non_shop_revision", None)
        tickets = {}
        for account in payload.get("accounts") or []:
            if isinstance(account, dict):
                ticket = account.pop("login_ticket", None)
                if ticket:
                    tickets[str(account.get("account_id") or "")] = ticket
        if require_revision and any(isinstance(account, dict) and not account.get("account_id")
                                    for account in payload.get("accounts") or []):
            raise ConfigConflict("页面缺少稳定账号身份，请重新载入配置后再保存。")
        normalize_config(payload)
        validate_unique_account_uids(payload)
        with self._edit_config() as current:
            if require_revision:
                self._check_login_owner(owner)
                if current["web"] != self.config["web"]:
                    raise ConfigConflict("控制台设置已更新，请刷新页面")
                payload["web"] = copy.deepcopy(current["web"])
            update = self._device_revision_update
            if (require_revision and revision == update.get("before_revision")
                    and self.config_revision(current) == update.get("after_revision")
                    and payload.get("device") == update.get("before_device")):
                # 登录申请的设备指纹只更新服务端字段，让该次正常登录后的草稿仍可保存。
                payload["device"] = copy.deepcopy(update["after_device"])
                revision = update["after_revision"]
            if ((require_revision and revision != self.config_revision(current)) or
                    (not require_revision and current != self.config)):
                raise ConfigConflict("配置已在其他页面或后台更新。请核对并重新载入已保存配置后再编辑。")
            old_config = copy.deepcopy(current)
            # 脱敏是成对的：响应里掩掉的真值必须在这里先填回来，
            # 否则「保存一次配置」就等于把所有凭证和访问密码清空。
            restore_masked_secrets(old_config, payload)
            self._expire_login()
            for account in payload.get("accounts") or []:
                ticket = tickets.get(account["account_id"])
                if not ticket:
                    continue
                draft = self._draft_credentials.get(str(ticket))
                if (not draft or draft["owner"] != owner or draft["account_id"] != account["account_id"]
                        or draft["data"]["stuid"] != account.get("stuid")
                        or draft["expires"] <= time.monotonic()):
                    raise ValueError("登录草稿已失效或不属于此页面，请重新登录")
                if any(item.get("account_id") == account["account_id"] for item in current.get("accounts") or []):
                    raise ValueError("该草稿账号已保存，请重新载入配置")
                account.update(draft["data"])
            validate_unique_account_uids(payload)
            preserve_push_channel_secrets(old_config, payload)
            preserve_web_password(old_config, payload)
            normalize_config(payload)
            old_plans = {p["plan_id"]: p for p in old_config.get("shop_exchange", {}).get("plans") or []}
            for plan in payload.get("shop_exchange", {}).get("plans") or []:
                old = old_plans.get(plan["plan_id"])
                if (old and old.get("completion_token") and not old.get("enable") and
                        plan.get("completion_token") != old["completion_token"]):
                    # 页面尚未读到成功结果时，旧整页保存不能撤销服务端的自动停用。
                    plan["enable"] = False
                plan["completion_token"] = str(old.get("completion_token") or "") if old else ""
                self._validate_plan_schedule(plan, old)
                same = old is not None and exchange_plan_signature(old) == exchange_plan_signature(plan)
                plan["plan_version"] = old["plan_version"] if same else secrets.token_hex(16)
                for key in ("last_result", "last_run", "last_attempt_key"):
                    plan[key] = str(old.get(key) or "") if old else ""
                if not same:
                    plan["last_result"] = ""
            changes = diff_config(old_config, payload)
            current.clear()
            current.update(payload)
        with self.lock:
            for ticket in tickets.values():
                self._draft_credentials.pop(str(ticket), None)
                if self.login_state.get("login_ticket") == ticket:
                    self.login_state = {"running": False, "status": "idle"}
        saved = public_config(current)
        saved.update(self.config_versions(current))
        visible_changes = [change for change in changes if should_log_config_change(*change)]
        if visible_changes:
            self.log(f"配置已保存，共 {len(visible_changes)} 项变更", "config")
            for path, old_value, new_value in visible_changes[:50]:
                self.log(
                    f"配置项变更 {path}: {format_config_value(path, old_value)} -> {format_config_value(path, new_value)}",
                    "config",
                )
            if len(visible_changes) > 50:
                self.log(f"配置项变更过多，已省略 {len(visible_changes) - 50} 项", "config")
        else:
            self.log("配置已保存，未检测到配置项变化", "config")
        return saved

    def reroll_device(self, preset_name: str = "", *, revision: str | None = None) -> dict[str, Any]:
        """更换设备指纹：挑一个机型预设并重新生成设备 id 与 fp。"""
        with self._edit_config() as config:
            if revision is not None and revision != self.config_revision(config):
                raise ConfigConflict("配置已更新，请重新载入后再更换设备。")
            device = config.setdefault("device", {})
            presets = [item for item in (device.get("presets") or []) if isinstance(item, dict)]
            chosen: dict[str, Any] | None = None
            if preset_name:
                chosen = next(
                    (item for item in presets if str(item.get("name") or "") == preset_name),
                    None,
                )
                if chosen is None:
                    raise ValueError(f"未找到机型预设: {preset_name}")
            else:
                current = str(device.get("name") or "")
                candidates = [item for item in presets if str(item.get("name") or "") != current]
                chosen = random.choice(candidates or presets) if (candidates or presets) else None
            if chosen:
                device["name"] = str(chosen.get("name") or device.get("name") or "")
                device["model"] = str(chosen.get("model") or device.get("model") or "")
            device["id"] = crypto.device_id()
            device["fp"] = crypto.device_fp()
            # 新设备的 fp 还没在服务器登记，下次登录前会重新申请
            device["fp_source"] = ""
            device.pop("fp_time", None)
            result = {
                "id": str(device["id"]),
                "fp": str(device["fp"]),
                "name": str(device.get("name") or ""),
                "model": str(device.get("model") or ""),
            }
        self.log(f"设备指纹已更换：{result['name']}（{result['model']}）", "config")
        return result

    def shop_goods(self, game: str = "") -> dict[str, Any]:
        game_label = game or "全部分区"
        self.log(f"开始获取商品列表: {game_label}", "exchange")
        with self.lock:
            config = copy.deepcopy(self.config)
        try:
            with shop_client(timeout=20.0) as client:
                result = ShopExchange(client, config, emit=lambda message: self.log(message, "exchange")).goods(game=game)
        except Exception as exc:
            self.log(f"商品列表获取失败: {game_label}，{exc}", "exchange")
            raise
        goods_count = len(result.get("goods") or [])
        self.log(f"商品列表获取完成: {game_label}，共 {goods_count} 个商品", "exchange")
        return result

    def shop_good_detail(self, goods_id: str) -> dict[str, Any]:
        self.log(f"开始获取商品详情: {goods_id}", "exchange")
        with self.lock:
            config = copy.deepcopy(self.config)
        try:
            with shop_client(timeout=20.0) as client:
                result = ShopExchange(client, config).good_detail(goods_id)
        except Exception as exc:
            self.log(f"商品详情获取失败: {goods_id}，{exc}", "exchange")
            raise
        self.log(f"商品详情获取完成: {result.get('goods_name') or goods_id}", "exchange")
        return result

    def ensure_shop_device_fp(self) -> dict[str, Any]:
        self.log("开始预获取商品兑换 device_fp", "exchange")
        try:
            # 已有服务器签发的 fp 就沿用，不随意换：登录会话和 fp 是绑在一起的
            device = self._login_device()
            if not devicefp.has_server_fp(device):
                raise ValueError("服务器未签发 device_fp")
            device_fp = str(device["fp"])
        except Exception as exc:
            self.log(f"商品兑换 device_fp 获取失败: {exc}", "exchange")
            raise
        self.log("已预获取商品兑换 device_fp", "exchange")
        return {"device_fp": device_fp}

    def shop_account_meta(self, account_index: int, game_biz: str = "", account_uid: str = "",
                          section: str = "", account_id: str = "") -> dict[str, Any]:
        if section not in {"", "points", "roles", "addresses"}:
            raise ValueError("未知的账号信息类型")
        if account_id and not str(account_uid).strip():
            raise ValueError("请同时提供兑换账号 ID 和 UID")
        with self.lock:
            config = copy.deepcopy(self.config)
            account = (self._exchange_account(config, {"account_uid": account_uid, "account_id": account_id}) if account_uid
                       else self._account_by_index(account_index))
        account_name = display_account_name(account)
        self.log(f"开始获取兑换账号信息: {account_name}，game_biz={game_biz or '无'}", "exchange")
        connection = (shop_client(timeout=httpx.Timeout(25.0, connect=4.0), connect_retries=0)
                      if section == "points" else shop_client(timeout=20.0))
        with connection as client:
            shop = ShopExchange(client, config, account)
            result: dict[str, Any] = {"points": {}, "addresses": [], "roles": []}
            if section in {"", "points"}:
                try:
                    result["points"] = shop.points()
                    result["balance"] = nonnegative_quantity(result["points"].get("points"))
                except Exception as exc:
                    result["points_error"] = str(exc)
                    result["points_retryable"] = isinstance(exc, ApiError) and exc.retryable
                    self.log(f"米游币余额获取失败: {account_name}，{exc}", "exchange")
            if section in {"", "addresses"}:
                try:
                    result["addresses"] = shop.addresses()
                except Exception as exc:
                    result["addresses_error"] = str(exc)
                    self.log(f"收货地址获取失败: {account_name}，{exc}", "exchange")
            if game_biz and section in {"", "roles"}:
                try:
                    result["roles"] = shop.roles(game_biz)
                except Exception as exc:
                    result["roles_error"] = str(exc)
                    self.log(f"游戏角色获取失败: {account_name}，{game_biz}，{exc}", "exchange")
                    raise
            self.log(
                f"兑换账号信息获取完成: {account_name}，地址 {len(result.get('addresses') or [])} 个，角色 {len(result.get('roles') or [])} 个",
                "exchange",
            )
            return result

    def _exchange_account(self, config: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
        uid = str(plan.get("account_uid") or "").strip()
        if not uid or plan.get("needs_account_confirmation"):
            raise ValueError("请重新选择并确认兑换账号后保存计划")
        matches = [a for a in config.get("accounts") or [] if str(a.get("stuid") or "").strip() == uid
                   and (not plan.get("account_id") or a.get("account_id") == plan["account_id"])]
        if len(matches) != 1 or not str(matches[0].get("cookie") or "").strip():
            raise ValueError("兑换账号已删除、身份不唯一或未登录，请重新绑定账号")
        return matches[0]

    def shop_exchange_once(self, plan: dict[str, Any], on_progress: Callable[[int, str], None] | None = None,
                           *, repeat_operation_id: str = "", expected_active_time: int | None = None) -> dict[str, Any]:
        """商品卡直兑；账号、配置和推送名称来自同一个快照。"""
        with self.lock:
            self.refresh_config()
            config = copy.deepcopy(self.config)
            snapshot = copy.deepcopy(plan)
            snapshot.pop("plan_id", None)
            snapshot.pop("plan_version", None)
            snapshot["_automatic"] = False
            snapshot["_repeat_operation_id"] = repeat_operation_id
            snapshot["_expected_active_time"] = expected_active_time
            snapshot["exchange_at"] = 0
            account = self._exchange_account(config, snapshot)
            snapshot["account"] = display_account_name(account)
        result = self._perform_shop_exchange(config, account, snapshot, on_progress)
        if config.get("shop_exchange", {}).get("push", False):
            self._send_exchange_push(str(snapshot.get("goods_name") or snapshot.get("goods_id")), result, snapshot, config)
        return result

    @staticmethod
    def _validate_plan_schedule(plan: dict[str, Any], old: dict[str, Any] | None = None) -> None:
        if not parse_bool(plan.get("enable", True)) or not parse_bool(plan.get("auto", True)):
            return
        timestamp = plan.get("exchange_at")
        if old and old.get("enable") and old.get("auto") and old.get("exchange_at") == timestamp:
            return
        if not exchange_records.is_positive_timestamp(timestamp) or timestamp <= time.time():
            raise ValueError("自动兑换需要未来的执行时间，请重新安排或保存为暂停计划")

    @staticmethod
    def _validate_exchange_target(plan: dict[str, Any]) -> None:
        if not str(plan.get("goods_id") or "").strip():
            raise ValueError("缺少商品 ID，请重新选择商品")
        if str(plan.get("type", 0)) not in {"0", "1", "2"}:
            raise ValueError("商品类型暂时无法确认，请重新选择商品")
        if not str(plan.get("device_fp") or "").strip():
            raise ValueError("兑换计划缺少 device_fp，请重新添加计划")
        if str(plan.get("type")) == "2" and not all(str(plan.get(key) or "").strip() for key in ("game_biz", "uid", "region")):
            raise ValueError("游戏内商品需要已确认的游戏角色和区服，请重新选择角色")
        if str(plan.get("type")) == "1" and not str(plan.get("address_id") or "").strip():
            raise ValueError("实物商品需要已确认的收货地址")

    def _perform_shop_exchange(self, config, account, plan, on_progress=None) -> dict[str, Any]:
        account_name = display_account_name(account)
        goods_name = str(plan.get("goods_name") or plan.get("goods_id") or "未知商品")
        self._validate_exchange_target(plan)
        detail = self.shop_good_detail(str(plan["goods_id"]).strip())
        if (not detail.get("price_known") or not detail.get("type_known")
                or detail["goods_id"] != str(plan["goods_id"]).strip() or detail["price"] != plan.get("price")
                or str(detail["type"]) != str(plan.get("type", 0))
                or (plan.get("goods_name") and detail["goods_name"] != plan["goods_name"])
                or (detail["type"] == 2 and detail["game_biz"] != plan.get("game_biz"))):
            raise ValueError("商品信息或价格已变化，请重新核对")
        active_time = detail.get("active_exchange_timestamp", 0)
        expected = plan.get("_expected_active_time")
        if expected is not None and expected != active_time:
            raise ValueError("当前兑换场次已变化，请重新核对")
        if not plan.get("_automatic") and (detail.get("stock_status") == "unknown" or detail.get("sold_out")
                                           or detail.get("display_status") not in {"online", "always"}):
            raise ValueError("商品已售罄、未开放兑换或库存待确认")
        if plan.get("_automatic"):
            with self.lock:
                self.refresh_config()
                if not self._automatic_exchange_enabled(plan, account):
                    raise ValueError("商品核对期间计划或账号已更新，本次停止执行")
        record_path = exchange_records.records_path(self.config_path, config)
        operation_id = exchange_records.claim(record_path, account, {**plan, "active_exchange_timestamp": active_time})
        self.log(f"开始商品兑换: {goods_name}，账号 {account_name}", "exchange")
        try:
            with shop_client(timeout=15.0, connect_retries=0) as client:
                shop = ShopExchange(client, config, account, emit=lambda message: self.log(message, "exchange"))
                if plan.get("_automatic"):
                    result = shop.exchange_with_retry(plan, on_progress=on_progress,
                                                      can_submit=lambda: self._automatic_exchange_enabled(plan, account))
                else:
                    result = shop.exchange_with_retry(plan, on_progress=on_progress)
                if not isinstance(result, dict):
                    raise ValueError("兑换回执格式错误，请核对订单")
        except Exception as exc:
            exchange_records.finish(record_path, operation_id, "pending_review")
            self.log(f"商品兑换请求异常: {goods_name}，账号 {account_name}，{exc}", "exchange")
            raise
        outcome = "success" if result.get("ok") else "pending_review" if result.get("uncertain") else "failed"
        exchange_records.finish(record_path, operation_id, outcome, message=str(result.get("message") or ""),
                                attempt=result.get("attempt", 1))
        result["operation_id"] = operation_id
        self.log(f"商品兑换结束: {goods_name}，账号 {account_name}，{result.get('message', '未知结果')}", "exchange")
        return result

    def _automatic_exchange_enabled(self, plan: dict[str, Any], account: dict[str, Any]) -> bool:
        with self.lock:
            shop = self.config["shop_exchange"]
            current = next((item for item in shop["plans"] if item["plan_id"] == plan["plan_id"]), None)
            if (not shop["enable"] or not current or current["plan_version"] != plan["plan_version"]
                    or exchange_plan_signature(current) != exchange_plan_signature(plan)):
                return False
            try:
                return self._exchange_account(self.config, current) == account
            except ValueError:
                return False

    def resolve_exchange(self, operation_id: str, outcome: str) -> None:
        with self.lock:
            path = exchange_records.records_path(self.config_path, self.config)
            record = exchange_records.resolve(path, operation_id, outcome)
            if not record.get("plan_id"):
                return
            with self._edit_config() as config:
                for plan in config.get("shop_exchange", {}).get("plans") or []:
                    if (plan.get("plan_id") == record["plan_id"]
                            and plan.get("plan_version") == record.get("plan_version")
                            and plan.get("account_id") == record.get("account_id")
                            and plan.get("goods_id") == record.get("goods_id")
                            and plan.get("exchange_at") == record.get("exchange_at")):
                        plan["enable"] = False
                        plan["completion_token"] = operation_id
                        plan["last_result"] = "人工核对已兑换成功" if outcome == "success" else "人工核对未兑换，计划保持暂停，可检查后手动执行"
                        plan["last_run"] = record["resolved_at"]
            exchange_records.mark_plan_synced(path, operation_id)

    def shop_exchange_plan_once(self, plan_id: str, version: str | None = None, *,
                                repeat_operation_id: str = "", expected_active_time: int | None = None) -> dict[str, Any]:
        return self._execute_shop_plan(plan_id, version=version, repeat_operation_id=repeat_operation_id,
                                       expected_active_time=expected_active_time)

    def run_shop_exchange_plan(self, plan_id: str, occurrence: str, version: str) -> None:
        self._execute_shop_plan(plan_id, occurrence=occurrence, version=version)

    def _execute_shop_plan(self, plan_id: str, *, occurrence: str | None = None,
                           version: str | None = None, repeat_operation_id: str = "",
                           expected_active_time: int | None = None) -> dict[str, Any]:
        with self.lock:
            if plan_id in self._exchange_tokens:
                raise RuntimeError("该兑换计划正在执行，请勿重复提交")
            token = secrets.token_hex(16)
            with self._edit_config() as candidate:
                plans = candidate.get("shop_exchange", {}).get("plans") or []
                matches = [p for p in plans if p.get("plan_id") == plan_id]
                if not plan_id or len(matches) != 1:
                    raise ValueError("兑换计划不存在或身份不唯一，请刷新页面")
                current = matches[0]
                if version is not None and current.get("plan_version") != version:
                    raise ValueError("兑换计划已修改，请刷新后重试")
                shop_config = candidate.get("shop_exchange", {})
                if occurrence is not None:
                    expected = ExchangeScheduler._attempt_key(current, int(current.get("exchange_at") or 0))
                    # 到点由使用服务器校准时间的 PlanWorker 判断，不能再用本机时钟拦截。
                    if (not shop_config.get("enable") or not current.get("enable") or not current.get("auto") or
                            current.get("plan_version") != version or expected != occurrence or
                            current.get("last_attempt_key") == occurrence):
                        raise ValueError("兑换计划已修改、停用或场次已执行")
                    key = ExchangeScheduler._worker_key(current, int(current.get("exchange_at") or 0))
                    for earlier in plans:
                        if earlier is current:
                            break
                        if (earlier.get("enable") and earlier.get("auto") and
                                ExchangeScheduler._worker_key(earlier, int(earlier.get("exchange_at") or 0)) == key):
                            raise ValueError("重复兑换计划只执行第一条")
                config = copy.deepcopy(candidate)
                plan = copy.deepcopy(current)
                plan["_automatic"] = occurrence is not None
                plan["_repeat_operation_id"] = repeat_operation_id
                plan["_expected_active_time"] = expected_active_time
                account = self._exchange_account(config, plan)
                plan["account"] = display_account_name(account)
                version = str(current.get("plan_version") or "")
                current["last_attempt_key"] = occurrence or f"manual:{token}"
                current["last_run"] = datetime.now().isoformat(timespec="seconds")
            self._exchange_tokens[plan_id] = token
            self.exchange_scheduler.begin_plan(plan_id, plan)
        result = None
        error = None
        try:
            response = self._perform_shop_exchange(config, account, plan,
                lambda attempt, msg: self.exchange_scheduler.update_progress(plan_id, attempt=attempt, message=msg))
            if not isinstance(response, dict):
                raise ValueError("商品兑换返回格式错误")
            result = response
            return result
        except Exception as exc:
            error = exc
            raise
        finally:
            summary = "兑换未返回有效结果"
            try:
                if error:
                    summary = f"异常: {error}"
                elif result is not None:
                    code = f"({result['retcode']})" if result.get("retcode") is not None else ""
                    summary = f"{result.get('message', '未知结果')}{code}，请求 {result.get('attempt', 1)} 次"
                with self._edit_config() as candidate:
                    matches = [p for p in candidate.get("shop_exchange", {}).get("plans") or []
                               if p.get("plan_id") == plan_id
                               and p.get("last_attempt_key") == (occurrence or f"manual:{token}")]
                    if len(matches) == 1 and self._exchange_tokens.get(plan_id) == token:
                        current = matches[0]
                        same = current.get("plan_version") == version and exchange_plan_signature(current) == exchange_plan_signature(plan)
                        paused = (plan.get("enable") and not current.get("enable")
                                  and exchange_plan_signature({**current, "enable": True}) == exchange_plan_signature(plan))
                        if same or paused:
                            if isinstance(error, exchange_records.RepeatConfirmationRequired):
                                current.update(last_run=plan["last_run"], last_attempt_key=plan["last_attempt_key"])
                            else:
                                current["last_result"] = summary
                                current["last_run"] = datetime.now().isoformat(timespec="seconds")
                        if (same and not isinstance(error, exchange_records.RepeatConfirmationRequired)
                                and (error or (result and (result.get("ok") or result.get("uncertain"))))):
                            current["enable"] = False
                            current["completion_token"] = secrets.token_bytes(16).hex()
            finally:
                with self.lock:
                    if self._exchange_tokens.get(plan_id) == token:
                        self._exchange_tokens.pop(plan_id, None)
                        self.exchange_scheduler.clear_progress(plan_id)
                with self.lock:
                    self.exchange_scheduler.reload(self.config)
                if config.get("shop_exchange", {}).get("push", False) and not isinstance(
                        error, exchange_records.RepeatConfirmationRequired):
                    self._send_exchange_push(str(plan.get("goods_name") or plan.get("goods_id")),
                                             result or {"ok": False, "message": summary}, plan, config)

    def _send_exchange_push(self, goods_name: str, result: dict[str, Any], plan: dict[str, Any],
                            config: dict[str, Any] | None = None) -> None:
        """执行时已冻结账号名称，绝不在结束后按下标重新找账号。"""
        if config is None:
            with self.lock:
                config = copy.deepcopy(self.config)
        try:
            is_success = bool(result.get("ok"))
            title = "🎉 商品兑换成功" if is_success else "商品兑换待核对" if result.get("uncertain") else "❌ 商品兑换失败"
            push_result = send_exchange_push(config, title, goods_name, result, plan, success=is_success,
                                             history=self.notification_path(config))
            if push_result:
                self.log(f"商品兑换推送已发送: {push_result}", "exchange")
        except Exception as exc:
            self.log(f"商品兑换推送发送失败: {exc}", "exchange")

    def _account_by_index(self, account_index: int) -> dict[str, Any]:
        with self.lock:
            accounts = self.config.get("accounts") or []
            if account_index < 0 or account_index >= len(accounts):
                raise ValueError("请选择已登录账号")
            account = copy.deepcopy(accounts[account_index])
        if not str(account.get("cookie") or "").strip():
            raise ValueError("账号未登录或缺少 cookie")
        return account

    def start_login(
        self,
        account_index: int,
        timeout: int,
        account_payload: dict[str, Any] | None = None,
        draft: bool = False,
        *, owner: str = "",
    ) -> None:
        with self.lock:
            self._expire_login()
            if self.login_state.get("running"):
                raise RuntimeError("扫码登录正在进行")
            account_snapshot, account_name, target = self._login_account_snapshot(account_index, account_payload, draft)
            self._check_login_owner(owner)
            self._captcha_attempts = {key: item for key, item in self._captcha_attempts.items()
                                      if item["owner"] != owner}
            self.login_state = {
                "_owner": owner,
                "attempt_id": secrets.token_hex(16),
                "running": True,
                "status": "starting",
                "account_index": account_index,
                "account_id": str(account_snapshot.get("account_id") or ""),
                "account": account_name,
                "draft": draft,
                "draft_id": str(account_snapshot.get("_draft_id") or "") if draft else "",
                "message": "正在生成二维码",
                "qr": "",
            }
            self._qr_refresh = threading.Event()
            self._login_cancel = threading.Event()
            cancel, refresh = self._login_cancel, self._qr_refresh
            self._login_generation += 1
            generation = self._login_generation
            timeout = min(max(timeout, 10), 300)
            self._login_expires = time.monotonic() + timeout + 60
        thread = threading.Thread(
            target=self._login_worker,
            args=(account_index, timeout, account_snapshot, draft, generation,
                  cancel, refresh, target),
            name="miyouqian-web-login",
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            with self.lock:
                if self._login_generation == generation:
                    self.login_state = {"running": False, "status": "idle"}
                    self._login_expires = 0
            raise
        self.log(f"账号 {account_name} 开始扫码登录", "auth")

    def _login_device(self, force: bool = False) -> dict[str, Any]:
        """返回登录用的设备档案；还没有服务器签发的 device_fp 就先申请并保存。

        随机生成的 fp 没在服务器登记，用它登录拿到的 stoken 换不到 ltoken（retcode=1002）。
        申请失败时沿用现有 fp 继续，并在日志里说明原因。
        """
        with self.lock:
            self.refresh_config()
            device = dict(self.config["device"])
        if not force and devicefp.has_server_fp(device):
            return device
        with ApiClient(timeout=15.0, jitter_range=None) as client:
            ok, reason = devicefp.ensure_server_fp(client, device, force=force)
        if not ok:
            self.log(f"向服务器申请设备指纹失败，沿用本地指纹: {reason}", "auth")
            return device
        with self._edit_config() as config:
            current = config.setdefault("device", {})
            if str(current.get("id") or "") != str(device.get("id") or ""):
                # 申请期间设备被更换了，这枚 fp 不属于新设备
                return dict(current)
            before_revision = self.config_revision(config)
            before_device = dict(current)
            for key in ("fp", "fp_source", "fp_time"):
                current[key] = device[key]
            self._device_revision_update = {
                "before_revision": before_revision, "after_revision": self.config_revision(config),
                "before_device": before_device, "after_device": dict(current),
            }
        self.log("已向服务器申请并保存设备指纹", "auth")
        return device

    def send_login_captcha(
        self,
        account_index: int,
        phone: str,
        account_payload: dict[str, Any] | None = None,
        draft: bool = False,
        aigis: str = "",
        *, owner: str = "",
    ) -> dict[str, str]:
        phone = normalize_cn_phone(phone)
        account_snapshot, account_name, _target = self._login_account_snapshot(account_index, account_payload, draft)
        attempt_id = secrets.token_urlsafe(32)
        with self.lock:
            self._expire_login()
            self._check_login_owner(owner)
            if self.login_state.get("running"):
                raise RuntimeError("扫码登录正在进行")
            if any(item["owner"] == owner and item["in_use"] for item in self._captcha_attempts.values()):
                raise ValueError("短信请求正在进行，请稍后再试")
            self._captcha_attempts = {key: item for key, item in self._captcha_attempts.items()
                                      if item["owner"] != owner}
            self._captcha_attempts[attempt_id] = {
                "owner": owner,
                "account_id": str(account_snapshot.get("account_id") or ""),
                "phone": phone,
                "account_snapshot": copy.deepcopy(account_snapshot),
                "action_type": "",
                "draft": bool(draft),
                "expires": time.monotonic() + 300,
                "in_use": True,
            }
        try:
            device = self._login_device()
            with ApiClient() as client:
                login = CaptchaLogin(client, str(device["id"]), str(device["fp"]),
                                     str(device.get("model") or "Mi 14"),
                                     str(device.get("name") or "Mihoyo Capture"))
                result = login.create_captcha(phone, aigis)
            with self.lock:
                self._expire_login()
                attempt = self._captcha_attempts.get(attempt_id)
                if not attempt:
                    raise ValueError("登录已取消或过期，请重新发送验证码")
                action = str(result.get("action_type") or "")
                if not action:
                    raise ValueError("短信响应缺少验证标识，请重新发送验证码")
                attempt.update(action_type=action, in_use=False, device=device)
        except Exception:
            with self.lock:
                self._captcha_attempts.pop(attempt_id, None)
            raise
        self.log(f"账号 {account_name} 已发送验证码", "auth")
        return {"attempt_id": attempt_id, "countdown": str(result.get("countdown") or "60")}

    def complete_login_captcha(
        self,
        account_index: int,
        phone: str,
        captcha: str,
        action_type: str,
        account_payload: dict[str, Any] | None = None,
        draft: bool = False,
        aigis: str = "",
        *, owner: str = "", attempt_id: str = "",
    ) -> dict[str, Any]:
        phone = normalize_cn_phone(phone)
        captcha = str(captcha or "").strip()
        if not captcha:
            raise ValueError("请输入短信验证码")
        account_snapshot, account_name, target = self._login_account_snapshot(account_index, account_payload, draft)
        with self.lock:
            self._expire_login()
            attempt = self._captcha_attempts.get(str(attempt_id or ""))
            if (not attempt or attempt["owner"] != owner or attempt["account_id"] != str(account_snapshot.get("account_id") or "")
                    or attempt["phone"] != phone or attempt["draft"] != bool(draft)
                    or attempt["expires"] <= time.monotonic() or attempt["in_use"]):
                raise ValueError("短信验证尝试已失效，请重新发送验证码")
            attempt["in_use"] = True
            action_type = attempt["action_type"]
            account_snapshot = copy.deepcopy(attempt["account_snapshot"])
            if self.login_state.get("running"):
                attempt["in_use"] = False
                raise RuntimeError("扫码登录正在进行")
            device = dict(attempt["device"])
            self._login_generation += 1
            generation = self._login_generation
            self._login_cancel = cancel = threading.Event()
            self.login_state = {"running": True, "status": "exchanging", "account_index": account_index,
                                "method": "sms",
                                "_owner": owner, "attempt_id": secrets.token_hex(16),
                                "account_id": str(account_snapshot.get("account_id") or ""),
                                "draft_id": str(account_snapshot.get("_draft_id") or "") if draft else "",
                                "draft": draft, "message": "正在获取完整凭证", "qr": ""}
            self._login_expires = time.monotonic() + 300
        stage = "校验短信验证码"
        succeeded = False
        keep_attempt = False
        try:
            with ApiClient() as client:
                login = CaptchaLogin(client, str(device["id"]), str(device["fp"]),
                                     str(device.get("model") or "Mi 14"),
                                     str(device.get("name") or "Mihoyo Capture"))
                token_data = login.login_by_mobile_captcha(phone, captcha, action_type, aigis)
                stage = "换取完整登录凭证"
                account_data = self._complete_login_data(login, token_data)
            stage = "保存登录凭证"
            account = self._save_login_account(account_index, account_snapshot, account_data, draft,
                                               generation=generation, cancel=cancel, target=target)
            with self.lock:
                if cancel.is_set() or self._login_generation != generation:
                    raise ValueError("登录已取消")
                result_data = self._draft_login_result(account_data, account_snapshot, owner) if draft else {}
            succeeded = True
        except AigisRequired:
            keep_attempt = True
            raise
        except Exception as exc:
            self.log(f"账号 {account_name} 验证码登录失败（{stage}）: {exc}", "auth")
            raise
        finally:
            with self.lock:
                if succeeded or not keep_attempt:
                    self._captcha_attempts.pop(str(attempt_id or ""), None)
                else:
                    current_attempt = self._captcha_attempts.get(str(attempt_id or ""))
                    if current_attempt:
                        current_attempt["in_use"] = False
                if self._login_generation == generation:
                    self.login_state = {"running": False, "status": "idle"}
        account_name = display_account_name(account)
        if draft:
            self.log(f"账号 {account_name} 验证码登录成功，等待保存", "auth")
        else:
            self.log(f"账号 {account_name} 验证码登录成功，凭证已保存", "auth")
        return {
            "account_index": account_index,
            "account_id": str(account_snapshot.get("account_id") or ""),
            "draft": draft,
            "draft_id": str(account_snapshot.get("_draft_id") or "") if draft else "",
            "message": f"账号 {account_name} 登录成功" + ("，请保存账号" if draft else ""),
            **result_data,
        }

    def _login_account_snapshot(
        self,
        account_index: int,
        account_payload: dict[str, Any] | None,
        draft: bool,
    ) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
        with self.lock:
            self.refresh_config()
            accounts = self.config.get("accounts") or []
            identity = str((account_payload or {}).get("account_id") or "")
            if not draft and identity:
                matches = [i for i, account in enumerate(accounts) if account.get("account_id") == identity]
                if len(matches) != 1:
                    raise ValueError("登录目标账号已删除，请重新选择")
                account_index = matches[0]
            if not draft and (account_index < 0 or account_index >= len(accounts)):
                raise ValueError("请先添加账号")
            target = None if draft else accounts[account_index]
            account_snapshot = copy.deepcopy(account_payload or {}) if draft else copy.deepcopy(target)
            if draft:
                account_snapshot.setdefault("account_id", secrets.token_hex(16))
            account_name = display_account_name(account_snapshot)
        return account_snapshot, account_name, target

    def _complete_login_data(self, login: QRLogin | CaptchaLogin, token_data: dict[str, str]) -> dict[str, str]:
        # passport 的 stoken 换 ltoken/cookie_token 已不可用（1002/-464），改用 stoken 确认网页登录拿网页 Cookie
        with self.lock:
            device = dict(self.config["device"])
        web = webcookie.fetch_web_cookies(token_data["stuid"], token_data["stoken"], token_data["mid"], device)
        return {
            **token_data,
            "ltoken": web["ltoken_v2"],
            "cookie_token": web["cookie_token_v2"],
            "cookie": webcookie.build_cookie_header(web, token_data["stuid"], token_data["mid"]),
        }

    def _save_login_account(
        self,
        account_index: int,
        account_snapshot: dict[str, Any],
        account_data: dict[str, str],
        draft: bool,
        *,
        generation: int | None = None,
        cancel: threading.Event | None = None,
        target: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._edit_config() as config:
            self._expire_login()
            if config["web"] != self.config["web"]:
                raise ValueError("控制台设置已更新，请重新登录")
            if cancel is not None and (cancel.is_set() or self._login_generation != generation):
                raise ValueError("登录已取消或已被新登录替代")
            accounts = config.get("accounts") or []
            if not draft:
                matches = [i for i, item in enumerate(accounts)
                           if item.get("account_id") == account_snapshot.get("account_id")]
                if len(matches) != 1:
                    raise ValueError("登录目标账号已删除或身份已变更，请重新登录")
                account_index = matches[0]
                current = accounts[account_index]
                if any(str(current.get(k) or "") != str(account_snapshot.get(k) or "") for k in SENSITIVE_ACCOUNT_FIELDS):
                    raise ValueError("账号凭证已更新，请重新登录")
            new_uid = str(account_data.get("stuid") or "").strip()
            if not new_uid:
                raise ValueError("登录结果缺少 UID")
            duplicate = find_duplicate_uid(accounts, new_uid, None if draft else account_index)
            if duplicate is not None:
                raise ValueError(f"UID {new_uid} 已存在，不能重复添加同一账号")
            account = {**(account_snapshot if draft else current),
                       **{key: value for key, value in account_data.items() if key in SENSITIVE_ACCOUNT_FIELDS}}
            if not str(account.get("name") or "").strip():
                account["name"] = account_data["stuid"]
            if not draft:
                config["accounts"][account_index] = account
        return account

    def _login_worker(
        self,
        account_index: int,
        timeout: int,
        account_snapshot: dict[str, Any],
        draft: bool,
        generation: int,
        cancel: threading.Event,
        refresh: threading.Event,
        target: dict[str, Any] | None,
    ) -> None:
        try:
            if cancel.is_set():
                return
            device = self._login_device()
            with self.lock:
                account_name = display_account_name(account_snapshot)
            with ApiClient() as client:
                login = QRLogin(client, str(device["id"]), str(device["fp"]),
                               str(device.get("model") or "Mi 14"),
                               str(device.get("name") or "Mihoyo Capture"))
                url, ticket = login.fetch()
                qr = make_qr_data_uri(url)
                with self.lock:
                    if cancel.is_set() or self._login_generation != generation:
                        return
                    self.login_state.update(
                        {
                            "status": "waiting",
                            "message": "等待扫码确认",
                            "qr": qr,
                            "qr_url": url,
                        }
                    )
                self.log(f"账号 {account_name} 等待扫码登录", "auth")
                scan = self._wait_with_refresh(login, ticket, timeout, account_name, generation, cancel, refresh)
                if cancel.is_set():
                    return
                with self.lock:
                    if cancel.is_set() or self._login_generation != generation:
                        return
                    self.login_state.update({"status": "exchanging", "message": "正在获取完整凭证"})
                account_data = self._complete_login_data(login, scan)
                if cancel.is_set():
                    # 换 ltoken/cookie_token 期间用户点了取消：不能把凭证偷偷存下来
                    # （UI 已经显示「登录流程已取消」，行为必须一致）
                    self.log(f"账号 {account_name} 登录已取消，凭证未保存", "auth")
                    return
            account = self._save_login_account(account_index, account_snapshot, account_data, draft,
                                               generation=generation, cancel=cancel, target=target)
            with self.lock:
                account_name = display_account_name(account)
                if self._login_generation == generation:
                    payload: dict[str, Any] = {
                        "running": False,
                        "status": "success",
                        "message": f"账号 {account_name} 登录成功" + ("，请保存账号" if draft else ""),
                        "qr": "",
                    }
                    if draft:
                        payload.update(self._draft_login_result(account_data, account_snapshot,
                                                               str(self.login_state.get("_owner") or "")))
                    self.login_state.update(payload)
            if draft:
                self.log(f"账号 {account_name} 登录成功，等待保存", "auth")
            else:
                self.log(f"账号 {account_name} 登录成功，凭证已保存", "auth")
        except Exception as exc:
            with self.lock:
                if self._login_generation == generation:
                    self.login_state.update(
                        {
                            "running": False,
                            "status": "error",
                            "message": str(exc),
                            "qr": "",
                        }
                    )
            self.log(f"扫码登录失败: {exc}", "auth")

    def _wait_with_refresh(self, login: QRLogin, ticket: str, timeout: int, account_name: str,
                           generation: int, cancel: threading.Event, refresh: threading.Event) -> dict[str, str]:
        while True:
            if cancel.is_set():
                raise RuntimeError("登录已取消")
            try:
                return login.wait(ticket, timeout=timeout, cancel=refresh, cancel_events=[cancel])
            except _QrRefreshed:
                if cancel.is_set():
                    raise RuntimeError("登录已取消")
                refresh.clear()
                self.log(f"账号 {account_name} 刷新二维码", "auth")
                url, ticket = login.fetch()
                qr = make_qr_data_uri(url)
                with self.lock:
                    if cancel.is_set() or self._login_generation != generation:
                        raise RuntimeError("登录已取消")
                    self.login_state.update(
                        {
                            "status": "waiting",
                            "message": "等待扫码确认",
                            "qr": qr,
                            "qr_url": url,
                        }
                    )

    def _expire_login(self) -> None:
        now = time.monotonic()
        for key, expiry in list(self._sessions.items()):
            if expiry <= now:
                self._remove_session(key)
        self._draft_credentials = {key: value for key, value in self._draft_credentials.items() if value["expires"] > now}
        self._captcha_attempts = {key: value for key, value in self._captcha_attempts.items()
                                  if value["expires"] > now}
        if self._login_expires and now >= self._login_expires:
            self._login_cancel.set()
            self._login_generation += 1
            self.login_state = {"running": False, "status": "idle"}
            self._login_expires = 0

    def _draft_login_result(self, data: dict[str, str], snapshot: dict[str, Any], owner: str) -> dict[str, Any]:
        ticket = secrets.token_urlsafe(32)
        self._draft_credentials[ticket] = {
            "owner": owner, "account_id": snapshot["account_id"], "expires": time.monotonic() + 600,
            "data": {key: str(data.get(key) or "") for key in SENSITIVE_ACCOUNT_FIELDS},
        }
        self._login_expires = time.monotonic() + 600
        return {"login_ticket": ticket, "account_data": {"stuid": str(data.get("stuid") or ""),
                "account_id": snapshot["account_id"], **{key: MASKED_SECRET for key in MASKED_ACCOUNT_FIELDS}}}

    def refresh_login_qr(self, owner: str = "") -> None:
        with self.lock:
            self._expire_login()
            if self.login_state.get("_owner", "") != owner:
                raise ValueError("该登录尝试不属于此页面")
            if not self.login_state.get("running"):
                raise RuntimeError("当前没有进行中的登录")
            if self.login_state.get("status") != "waiting":
                raise RuntimeError("当前不在等待扫码状态")
            self._qr_refresh.set()

    def cancel_login(self, owner: str = "", account_id: str = "") -> None:
        with self.lock:
            self._expire_login()
            def matches(item):
                return item.get("owner", item.get("_owner", "")) == owner and (
                    not account_id or item.get("account_id") == account_id)

            owns_login = matches(self.login_state)
            owns_pending = any(matches(item) for item in self._draft_credentials.values()) or any(
                matches(item) for item in self._captcha_attempts.values())
            if not owns_login and not owns_pending and self.login_state.get("running"):
                raise ValueError("该登录尝试不属于此页面")
            self._draft_credentials = {key: value for key, value in self._draft_credentials.items()
                                      if not matches(value)}
            self._captcha_attempts = {key: value for key, value in self._captcha_attempts.items()
                                      if not matches(value)}
            if owns_login:
                self._login_cancel.set()
                self._login_generation += 1
                self._login_expires = 0
                self.login_state = {"_owner": owner, "running": False, "status": "idle"}
        self.log("登录流程已取消", "auth")


def review_targets(runs: list[dict[str, Any]], config: dict[str, Any]) -> dict:
    targets = {}
    today = datetime.now().date().isoformat()
    accounts = {account_binding(account): account for account in config["accounts"]}
    for run in runs:
        if run.get("business_date") != today:
            continue
        for item in run["accounts"]:
            binding = item.get("binding")
            account = accounts.get(binding)
            if (not binding or not account or account["account_id"] != item.get("account_id")
                    or item["status"] != "failed"):
                continue
            roles: dict[str, list[dict[str, str]]] = {}
            for game in item.get("games", []):
                if (game.get("reason") == "verification" and game.get("status") == "failed"
                        and game.get("role") and game.get("game") in constants.GAMES):
                    roles.setdefault(game["game"], []).append(game)
            check_bbs = item["tasks"].get("bbs") == "failed"
            if roles or check_bbs:
                targets[(run["run_id"], account["account_id"])] = (account, roles, check_bbs)
    return targets


def retry_targets(runs: list[dict[str, Any]], config: dict[str, Any]) -> dict[tuple[str, str], dict[str, set[str]]]:
    targets = {}
    if not config.get("enable", True):
        return targets
    accounts = {account["account_id"]: account for account in config["accounts"]}
    today = datetime.now().date().isoformat()
    seen = set()
    for run in runs:
        for item in run["accounts"]:
            identity = item.get("account_id")
            if not isinstance(identity, str) or identity in seen or identity not in accounts:
                continue
            parent = run.get("scope", {}).get("parent_run_id")
            if "game" not in item["tasks"] and not parent:
                continue
            seen.add(identity)
            account = accounts[identity]
            if (parent or run.get("business_date") != today or run["status"] not in {"partial", "failed"}
                    or item["status"] != "failed" or item["tasks"].get("game") != "failed"
                    or not item.get("binding") or item["binding"] != account_binding(account)
                    or not (account.get("cookie") or account.get("stoken"))):
                continue
            effective = account_config(config, account)
            if not effective["features"].get("game_checkin"):
                continue
            roles: dict[str, set[str]] = {}
            for outcome in item.get("games", []):
                game = outcome.get("game")
                if (outcome.get("status") == "failed" and outcome.get("reason") in {"status_query", "rejected"}
                        and outcome.get("role") and game in effective["games"]["enabled"]):
                    roles.setdefault(game, set()).add(outcome["role"])
            if roles:
                targets[(run["run_id"], identity)] = roles
    return targets


def make_qr_data_uri(text: str) -> str:
    image = qrcode.make(text)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    encoded = base64.b64encode(stream.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def display_account_name(account: dict[str, Any]) -> str:
    return str(account.get("name") or account.get("stuid") or "未命名账号")


def normalize_cn_phone(phone: str) -> str:
    digits = "".join(char for char in str(phone or "") if char.isdigit())
    if len(digits) != 11:
        raise ValueError("请输入 11 位手机号")
    return digits


def find_duplicate_uid(accounts: list[dict[str, Any]], uid: str, exclude_index: int | None = None) -> int | None:
    if not uid:
        return None
    for index, account in enumerate(accounts):
        if exclude_index is not None and index == exclude_index:
            continue
        if str(account.get("stuid") or "").strip() == uid:
            return index
    return None


def preserve_push_channel_secrets(old_config: dict[str, Any], new_config: dict[str, Any]) -> None:
    old_channels = {
        str(channel.get("provider") or ""): channel
        for channel in (old_config.get("push") or {}).get("channels", [])
        if isinstance(channel, dict)
    }
    new_push = new_config.setdefault("push", {})
    new_channels = new_push.setdefault("channels", [])
    if not isinstance(new_channels, list):
        new_push["channels"] = []
        return
    for channel in new_channels:
        if not isinstance(channel, dict):
            continue
        provider = str(channel.get("provider") or "")
        old_channel = old_channels.get(provider)
        if not old_channel:
            continue
        for key, value in old_channel.items():
            if key not in channel or _is_blank_secret(channel.get(key)):
                channel[key] = value


def preserve_web_password(old_config: dict[str, Any], new_config: dict[str, Any]) -> None:
    """前端拿到的配置里没有 web.password（已脱敏），保存时不能把密码冲掉。"""
    old_password = str((old_config.get("web") or {}).get("password") or "")
    new_web = new_config.get("web")
    if not isinstance(new_web, dict):
        new_web = {}
        new_config["web"] = new_web
    if _is_blank_secret(new_web.get("password")):
        new_web["password"] = old_password


def restore_masked_secrets(old_config: dict[str, Any], new_config: dict[str, Any]) -> None:
    """把响应里被掩码的凭证还原成服务端保存的真实值。

    前端是「取回整个 config → 改几个字段 → 整体 POST 回来」的模型，
    所以脱敏必须成对做：响应不回真值，保存时再把真值填回去。
    已迁移账号按双方唯一的 account_id 且 UID 一致匹配。
    无 ID 的旧调用保留唯一 UID／纯云游戏唯一名称兼容。
    """
    old_accounts = [item for item in (old_config.get("accounts") or []) if isinstance(item, dict)]
    new_accounts = [item for item in (new_config.get("accounts") or []) if isinstance(item, dict)]
    uid_of = lambda item: str(item.get("stuid") or "").strip()
    name_of = lambda item: str(item.get("name") or "")
    old_uids, new_uids = Counter(map(uid_of, old_accounts)), Counter(map(uid_of, new_accounts))
    old_names, new_names = Counter(map(name_of, old_accounts)), Counter(map(name_of, new_accounts))
    old_by_uid = {uid_of(item): item for item in old_accounts if uid_of(item)}
    old_by_name = {name_of(item): item for item in old_accounts if name_of(item)}
    id_of = lambda item: str(item.get("account_id") or "")
    old_ids, new_ids = Counter(map(id_of, old_accounts)), Counter(map(id_of, new_accounts))
    old_by_id = {id_of(item): item for item in old_accounts if id_of(item)}
    for account in new_accounts:
        uid, name = uid_of(account), name_of(account)
        identity = id_of(account)
        old = {}
        if identity and old_ids[identity] == new_ids[identity] == 1:
            candidate = old_by_id[identity]
            if uid_of(candidate) == uid:
                old = candidate
        elif not identity and uid and old_uids[uid] == new_uids[uid] == 1:
            old = old_by_uid[uid]
        for field in MASKED_ACCOUNT_FIELDS:
            if _is_blank_secret(account.get(field)):
                account[field] = str(old.get(field) or "")
        cloud_old = old
        if not identity and not uid and name and old_names[name] == new_names[name] == 1:
            candidate = old_by_name[name]
            if not uid_of(candidate):
                cloud_old = candidate
        _restore_cloud_tokens(account, cloud_old)

    _restore_channels(old_config.get("captcha"), new_config.get("captcha"), MASKED_CAPTCHA_FIELDS)


def _restore_channels(old_section: Any, new_section: Any, fields: tuple[str, ...]) -> None:
    """按 provider 把某个配置段里被掩码的字段还原。"""
    if not isinstance(new_section, dict):
        return
    old_by_provider = {
        str(channel.get("provider") or ""): channel
        for channel in ((old_section or {}).get("channels") or [])
        if isinstance(channel, dict)
    }
    for channel in new_section.get("channels") or []:
        if not isinstance(channel, dict):
            continue
        old_channel = old_by_provider.get(str(channel.get("provider") or "")) or {}
        for field in fields:
            if field in channel and _is_blank_secret(channel.get(field)):
                channel[field] = str(old_channel.get(field) or "")


def _restore_cloud_tokens(account: dict[str, Any], old: dict[str, Any]) -> None:
    tokens = account_cloud_tokens(account)
    if tokens is None:
        return
    old_tokens = account_cloud_tokens(old) or {}
    for key, value in list(tokens.items()):
        if _is_blank_secret(value):
            tokens[key] = str(old_tokens.get(key) or "")


def account_cloud_tokens(account: Any) -> dict[str, Any] | None:
    if not isinstance(account, dict):
        return None
    cloud = account.get("cloud_games")
    if not isinstance(cloud, dict):
        return None
    tokens = cloud.get("tokens")
    return tokens if isinstance(tokens, dict) else None


def _is_blank_secret(value: Any) -> bool:
    """空串 / None / 掩码占位符都表示「客户端没有真值，别覆盖」。"""
    text = str(value if value is not None else "")
    return text == "" or text == MASKED_SECRET


def public_config(config: dict[str, Any]) -> dict[str, Any]:
    """导出给前端的配置：凭证只回「有没有配置」，不回真值。

    前端要靠真值性判断「这个渠道/账号配好了没有」，
    所以用占位符而不是空串——空串会被当成「用户清空了」。
    """
    payload = json.loads(json.dumps(config, ensure_ascii=False))
    web = payload.get("web")
    if isinstance(web, dict):
        web.pop("password", None)
    for account in payload.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        for field in MASKED_ACCOUNT_FIELDS:
            account[field] = MASKED_SECRET if str(account.get(field) or "") else ""
        tokens = account_cloud_tokens(account)
        if tokens is not None:
            for key, value in list(tokens.items()):
                tokens[key] = MASKED_SECRET if str(value or "") else ""
    for channel in ((payload.get("push") or {}).get("channels") or []):
        if isinstance(channel, dict):
            for field in MASKED_PUSH_FIELDS:
                if field in channel:
                    channel[field] = MASKED_SECRET if str(channel.get(field) or "") else ""
    for channel in ((payload.get("captcha") or {}).get("channels") or []):
        if isinstance(channel, dict):
            for field in MASKED_CAPTCHA_FIELDS:
                if field in channel:
                    channel[field] = MASKED_SECRET if str(channel.get(field) or "") else ""
    return payload


def diff_config(old: Any, new: Any, path: str = "") -> list[tuple[str, Any, Any]]:
    if type(old) is not type(new):
        return [(path or "<root>", old, new)]
    if isinstance(old, dict):
        changes: list[tuple[str, Any, Any]] = []
        keys = sorted(set(old) | set(new), key=str)
        for key in keys:
            child_path = f"{path}.{key}" if path else str(key)
            if key not in old:
                changes.extend(diff_added_config(new[key], child_path))
            elif key not in new:
                changes.extend(diff_removed_config(old[key], child_path))
            else:
                changes.extend(diff_config(old[key], new[key], child_path))
        return changes
    if isinstance(old, list):
        changes = []
        common = min(len(old), len(new))
        for index in range(common):
            changes.extend(diff_config(old[index], new[index], f"{path}[{index}]"))
        for index in range(common, len(old)):
            changes.extend(diff_removed_config(old[index], f"{path}[{index}]"))
        for index in range(common, len(new)):
            changes.extend(diff_added_config(new[index], f"{path}[{index}]"))
        return changes
    if old != new:
        return [(path or "<root>", old, new)]
    return []


def diff_added_config(value: Any, path: str) -> list[tuple[str, Any, Any]]:
    if isinstance(value, dict):
        changes: list[tuple[str, Any, Any]] = []
        for key in sorted(value, key=str):
            changes.extend(diff_added_config(value[key], f"{path}.{key}"))
        return changes
    if isinstance(value, list):
        changes = []
        for index, item in enumerate(value):
            changes.extend(diff_added_config(item, f"{path}[{index}]"))
        return changes
    return [(path, None, value)]


def diff_removed_config(value: Any, path: str) -> list[tuple[str, Any, Any]]:
    if isinstance(value, dict):
        changes: list[tuple[str, Any, Any]] = []
        for key in sorted(value, key=str):
            changes.extend(diff_removed_config(value[key], f"{path}.{key}"))
        return changes
    if isinstance(value, list):
        changes = []
        for index, item in enumerate(value):
            changes.extend(diff_removed_config(item, f"{path}[{index}]"))
        return changes
    return [(path, value, None)]


def format_config_value(path: str, value: Any) -> str:
    if is_sensitive_config_path(path):
        return mask_sensitive_value(value)
    text = json.dumps(redact_config_value(value), ensure_ascii=False, sort_keys=True)
    if len(text) > 120:
        return text[:117] + "..."
    return text


def redact_config_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: mask_sensitive_value(child) if is_sensitive_config_path(str(key)) else redact_config_value(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [redact_config_value(item) for item in value]
    return value


def mask_sensitive_value(value: Any) -> str:
    return "<空>" if value in (None, "") else "<已设置>"


def should_log_config_change(path: str, old_value: Any, new_value: Any) -> bool:
    if format_config_value(path, old_value) == format_config_value(path, new_value):
        return False
    if old_value is None and new_value in ("", [], {}, None):
        return False
    if old_value is None and path.startswith("push.channels[") and path.rsplit(".", 1)[-1] in {"smtp_port", "smtp_ssl"}:
        return False
    return True


def is_sensitive_config_path(path: str) -> bool:
    sensitive_names = {
        "cookie",
        "stoken",
        "ltoken",
        "mid",
        "token",
        "tokens",
        "webhook",
        "userkey",
        "secret",
        "password",
        "smtp_password",
        "fp",
    }
    parts = [part.split("[", 1)[0].lower() for part in path.replace("]", "").split(".")]
    return any(part in sensitive_names or part.endswith("_token") for part in parts)


def first_query(query: dict[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key)
    if not values:
        return default
    return values[0]


class Handler(BaseHTTPRequestHandler):
    app: WebApp

    def log_message(self, format: str, *args: object) -> None:
        return

    def _get_cookie(self, name: str) -> str:
        cookie_header = self.headers.get("Cookie", "")
        for part in cookie_header.split(";"):
            part = part.strip()
            if part.startswith(f"{name}="):
                return part[len(name) + 1:]
        return ""

    def _is_authenticated(self) -> bool:
        self.app.refresh_config()
        if not self.app.need_auth:
            return True
        token = self._get_cookie(AUTH_COOKIE)
        return self.app._check_session(token)

    def _login_owner(self, require_client: bool = False) -> str:
        client = self.headers.get("X-MyQ-Client", "")
        session = self._get_cookie(AUTH_COOKIE) if self.app.need_auth else "local"
        if not client and not require_client:
            return session_key(session) + ":" if self.app.need_auth else ""
        if not (20 <= len(client) <= 128 and client.isascii()
                and all(char.isalnum() or char in "-_" for char in client)):
            raise ValueError("页面登录标识无效，请刷新页面")
        return session_key(session) + ":" + client

    def _local_setup(self) -> bool:
        if not _is_loopback(self.client_address[0]):
            return False
        if any(header.lower() == "forwarded" or header.lower().startswith("x-forwarded-") for header in self.headers):
            return False
        host = self.headers.get("Host", "")
        try:
            address = urlparse("//" + host).hostname
        except ValueError:
            return False
        origin = self.headers.get("Origin")
        return (address == "localhost" or _is_loopback(address)) and (
            not origin or origin in {f"http://{host}", f"https://{host}"})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path == "/api/auth/status":
                state = self.app.auth_status()
                state["setup_allowed"] = state["need_auth"] and not state["password_set"] and self._local_setup()
                state["authenticated"] = not state["need_auth"] or self.app._check_session(self._get_cookie(AUTH_COOKIE))
                self.send_json(state)
                return
            if path == "/api/ping":
                # 免认证：看门狗和单实例检查要在登录之前探活
                self.send_json(self.app.ping(self.client_address[0]))
                return
            if not self._is_authenticated() and path.startswith("/api/"):
                self.send_error_json("未登录", HTTPStatus.UNAUTHORIZED)
                return
            if path == "/api/config":
                self.send_json(self.app.get_config())
                return
            if path == "/api/diagnostics":
                self.send_json(self.app.diagnostics())
                return
            if path == "/api/notifications":
                events = notification_history.recent(self.app.notification_path(self.app.config))
                self.send_json({"events": events})
                return
            if path == "/api/status":
                self.send_json(self.app.status(self._login_owner(), cursor=first_query(query, "cursor"),
                                               snapshot=first_query(query, "snapshot")))
                return
            if path == "/api/runs":
                self.send_json({"runs": self.app.run_history(int(first_query(query, "limit", "20")))})
                return
            if path == "/api/accounts/preview":
                self.send_json(self.app.account_preview(first_query(query, "account_id")))
                return
            if path == "/api/accounts/roles":
                self.send_json(self.app.account_roles(first_query(query, "account_id")))
                return
            if path == "/api/shop/goods":
                self.send_json(self.app.shop_goods(str(first_query(query, "game"))))
                return
            if path == "/api/shop/good-detail":
                self.send_json(self.app.shop_good_detail(str(first_query(query, "goods_id"))))
                return
            if path == "/api/shop/account-meta":
                account_index = int(first_query(query, "account_index", "0") or 0)
                game_biz = str(first_query(query, "game_biz", ""))
                account_uid = str(first_query(query, "account_uid", ""))
                self.send_json(self.app.shop_account_meta(account_index, game_biz, account_uid,
                                                         first_query(query, "section"), first_query(query, "account_id")))
                return
            if path == "/api/shop/device-fp":
                self.send_json(self.app.ensure_shop_device_fp())
                return
            self.serve_static(path)
        except Exception as exc:
            self.send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            payload = self.read_json()
            if path == "/api/auth/setup":
                if not self._local_setup():
                    self.send_error_json("请在服务器本机运行 web-password 设置访问密码", HTTPStatus.FORBIDDEN)
                    return
                token = self.app.auth_setup(str(payload.get("password") or ""))
                self.send_json({"ok": True}, set_cookie=token)
                return
            if path == "/api/auth/logout":
                self.app.auth_logout(self._get_cookie(AUTH_COOKIE))
                self.send_json({"ok": True}, set_cookie="")
                return
            if path == "/api/auth/login":
                token = self.app.auth_login(str(payload.get("password") or ""))
                self.app.auth_logout(self._get_cookie(AUTH_COOKIE))
                self.send_json({"ok": True}, set_cookie=token)
                return
            if not self._is_authenticated():
                self.send_error_json("未登录", HTTPStatus.UNAUTHORIZED)
                return
            if path == "/api/config":
                saved = self.app.set_config(payload, require_revision=True, owner=self._login_owner())
                self.send_json({"ok": True, "config": saved})
                return
            if path == "/api/config/item":
                self.send_json(self.app.change_config_item(payload, self._login_owner()))
                return
            if path == "/api/device/reroll":
                with self.app.lock:
                    device = self.app.reroll_device(str(payload.get("preset") or ""), revision=payload.get("_revision"))
                    versions = self.app.config_versions(self.app.config)
                self.send_json({"ok": True, "device": device, **versions})
                return
            if path == "/api/accounts/copy-tasks":
                result = self.app.copy_account_tasks(
                    str(payload.get("source_id") or ""), str(payload.get("target_id") or ""),
                    str(payload.get("_revision") or ""), confirm=payload.get("confirm") is True,
                )
                self.send_json({"ok": True, **result})
                return
            if path == "/api/accounts/roles":
                self.send_json({"ok": True, **self.app.set_account_roles(payload)})
                return
            if path == "/api/push/test":
                result = self.app.test_push_channels(str(payload.get("provider") or ""))
                self.send_json({"ok": True, "result": result, "deliveries": getattr(result, "deliveries", [])})
                return
            if path == "/api/notifications/resend":
                event_id = str(payload.get("event_id") or "")
                if not event_id:
                    raise ValueError("请选择原始通知事件")
                result = self.app.test_push_channels(str(payload.get("provider") or ""), resend=event_id)
                self.send_json({"ok": True, "result": result})
                return
            if path == "/api/ip/check":
                self.send_json({"ok": True, **self.app.check_ip()})
                return
            if path == "/api/captcha/check":
                self.send_json({"ok": True, **self.app.check_captcha_env()})
                return
            if path == "/api/run":
                self.app.log("收到手动执行请求", "web")
                account_id = str(payload.get("account_id") or "")
                retry_run = str(payload.get("retry_run") or "")
                if "retry_run" in payload and (not account_id or not retry_run):
                    raise ValueError("补跑需要指定原轮次和账号")
                if account_id:
                    preview = self.app.retry_preview(retry_run, account_id) if retry_run else self.app.account_preview(account_id)
                    revision = str(payload.get("_revision") or "")
                    if revision != preview["_revision"]:
                        raise ConfigConflict("任务配置已变化，请重新预览后执行")
                    started = self.app.scheduler.run_now(run_fn=lambda stop: self.app.run_all(
                        stop, account_id=account_id, revision=revision, retry_run=retry_run))
                else:
                    started = self.app.scheduler.run_now()
                if not started:
                    self.app.log("手动执行请求被拒绝：任务正在运行", "scheduler")
                    self.send_error_json("任务正在运行", HTTPStatus.CONFLICT)
                    return
                self.send_json({"ok": True})
                return
            if path == "/api/runs/review":
                self.send_json(self.app.review_checkin(str(payload.get("run_id") or ""), str(payload.get("account_id") or "")))
                return
            if path == "/api/runs/retry-preview":
                self.send_json(self.app.retry_preview(str(payload.get("retry_run") or ""), str(payload.get("account_id") or "")))
                return
            if path == "/api/run/stop":
                stopped = self.app.stop_run()
                if not stopped:
                    self.send_error_json("当前没有正在运行的任务", HTTPStatus.CONFLICT)
                    return
                self.send_json({"ok": True})
                return
            if path == "/api/login/start":
                account_index = int(payload.get("account_index", -1))
                timeout = int(payload.get("timeout") or 120)
                account_payload = payload.get("account")
                if account_payload is not None and not isinstance(account_payload, dict):
                    raise ValueError("账号数据必须是 JSON 对象")
                self.app.start_login(account_index, timeout, account_payload, bool(payload.get("draft")),
                                     owner=self._login_owner(require_client=True))
                self.send_json({"ok": True})
                return
            if path == "/api/login/captcha/send":
                account_index = int(payload.get("account_index", -1))
                account_payload = payload.get("account")
                if account_payload is not None and not isinstance(account_payload, dict):
                    raise ValueError("账号数据必须是 JSON 对象")
                result = self.app.send_login_captcha(
                    account_index,
                    str(payload.get("phone") or ""),
                    account_payload,
                    bool(payload.get("draft")),
                    str(payload.get("aigis") or ""),
                    owner=self._login_owner(require_client=True),
                )
                self.send_json({"ok": True, **result})
                return
            if path == "/api/login/captcha/verify":
                account_index = int(payload.get("account_index", -1))
                account_payload = payload.get("account")
                if account_payload is not None and not isinstance(account_payload, dict):
                    raise ValueError("账号数据必须是 JSON 对象")
                result = self.app.complete_login_captcha(
                    account_index,
                    str(payload.get("phone") or ""),
                    str(payload.get("captcha") or ""),
                    str(payload.get("action_type") or ""),
                    account_payload,
                    bool(payload.get("draft")),
                    str(payload.get("aigis") or ""),
                    owner=self._login_owner(require_client=True),
                    attempt_id=str(payload.get("attempt_id") or ""),
                )
                self.send_json({"ok": True, **result})
                return
            if path == "/api/login/refresh":
                self.app.refresh_login_qr(self._login_owner(require_client=True))
                self.send_json({"ok": True})
                return
            if path == "/api/login/cancel":
                self.app.cancel_login(self._login_owner(require_client=True), str(payload.get("account_id") or ""))
                self.send_json({"ok": True})
                return
            if path == "/api/shop/exchange":
                repeat_id = str(payload.get("repeat_operation_id") or "")
                expected = payload.get("expected_active_time")
                if expected is not None and not (type(expected) is int and
                                                  (expected == 0 or exchange_records.is_positive_timestamp(expected))):
                    raise ValueError("当前兑换场次无效，请刷新页面")
                args = {"repeat_operation_id": repeat_id, "expected_active_time": expected} if repeat_id or expected is not None else {}
                if "plan_id" in payload:
                    if "plan_version" in payload:
                        args["version"] = str(payload["plan_version"])
                    result = self.app.shop_exchange_plan_once(str(payload.get("plan_id") or ""), **args)
                    self.send_json({"ok": True, "result": result, "config": self.app.get_config()})
                    return
                if "plan_index" in payload:
                    raise ValueError("请刷新页面后按稳定计划 ID 执行兑换")
                plan = payload.get("plan")
                if not isinstance(plan, dict):
                    raise ValueError("兑换计划必须是 JSON 对象")
                result = self.app.shop_exchange_once(plan, **args)
                self.send_json({"ok": True, "result": result})
                return
            if path == "/api/shop/resolve":
                self.app.resolve_exchange(str(payload.get("operation_id") or ""), str(payload.get("outcome") or ""))
                self.send_json({"ok": True})
                return
            self.send_error_json("接口不存在", HTTPStatus.NOT_FOUND)
        except SessionExpired as exc:
            self.send_error_json(str(exc), HTTPStatus.UNAUTHORIZED)
        except ConfigConflict as exc:
            self.send_json({"ok": False, "error": str(exc), "code": "config_conflict"}, HTTPStatus.CONFLICT)
        except exchange_records.RepeatConfirmationRequired as exc:
            self.send_json({"ok": False, "error": str(exc), "code": "shop_repeat_confirmation",
                            "previous": exc.previous}, HTTPStatus.CONFLICT)
        except AigisRequired as exc:
            self.send_json(
                {
                    "ok": False,
                    "error": str(exc),
                    "code": "aigis_required",
                    "aigis": exc.aigis,
                },
                HTTPStatus.PRECONDITION_REQUIRED,
            )
        except Exception as exc:
            self.send_error_json(str(exc), HTTPStatus.BAD_REQUEST)

    def serve_static(self, path: str) -> None:
        if path == "/":
            path = "/index.html"
        relative = pathlib.Path(unquote(path).lstrip("/"))
        # 移除版本参数（如 /app.js?v=123 -> /app.js）
        if len(relative.parts) > 0:
            file_part = relative.parts[-1]
            if "?" in file_part:
                file_part = file_part.split("?")[0]
                relative = pathlib.Path(*relative.parts[:-1], file_part)

        target = (WEB_ROOT / relative).resolve()
        root = WEB_ROOT.resolve()
        if root not in target.parents and target != root:
            self.send_error_json("路径非法", HTTPStatus.FORBIDDEN)
            return
        if not target.exists() or not target.is_file():
            self.send_error_json("文件不存在", HTTPStatus.NOT_FOUND)
            return
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        data = target.read_bytes()

        # 如果是 HTML 文件，给静态资源加版本号，改了前端刷新就能生效
        if content_type == "text/html":
            html_content = data.decode("utf-8")
            for asset in ("app.js", "app.css"):
                asset_path = WEB_ROOT / asset
                if not asset_path.exists():
                    continue
                mtime = int(asset_path.stat().st_mtime)
                html_content = html_content.replace(
                    f'src="/{asset}"', f'src="/{asset}?v={mtime}"'
                ).replace(
                    f'href="/{asset}"', f'href="/{asset}?v={mtime}"'
                )
            data = html_content.encode("utf-8")

        # 生成 ETag（基于文件内容和修改时间）
        mtime = target.stat().st_mtime
        size = target.stat().st_size
        etag = f'"{int(mtime)}-{size}"'

        # 检查 If-None-Match 头
        if self.headers.get("If-None-Match") == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.end_headers()
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def send_json(self, data: dict[str, Any], status: HTTPStatus = HTTPStatus.OK, set_cookie: str | None = None) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        if set_cookie is not None:
            lifetime = 604800 if set_cookie else 0
            secure = "; Secure" if parse_bool(self.app.config["web"].get("secure_cookie", False)) else ""
            self.send_header("Set-Cookie", f"{AUTH_COOKIE}={set_cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age={lifetime}{secure}")
        self.end_headers()
        self.wfile.write(raw)

    def send_error_json(self, message: str, status: HTTPStatus) -> None:
        self.send_json({"ok": False, "error": message}, status=status)


def _runtime_url(host: str, port: int) -> str:
    if port <= 0:
        return ""
    return f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"


def write_runtime_file(path: pathlib.Path, host: str, port: int, config_path: pathlib.Path) -> None:
    """写下实际监听端口，供看门狗与单实例检查读取。写不了只影响外部探测。"""
    info = {
        "app": APP_ID,
        "pid": os.getpid(),
        "host": host,
        "port": port,
        "url": _runtime_url(host, port),
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "config_path": str(pathlib.Path(config_path).resolve()),
    }
    try:
        storage.atomic_write(path, (json.dumps(info, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except OSError:
        pass


def remove_runtime_file(path: pathlib.Path) -> None:
    """只删自己写的那个：停旧实例不能把新实例的文件删掉。"""
    try:
        if int(json.loads(path.read_text(encoding="utf-8")).get("pid") or 0) == os.getpid():
            path.unlink()
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def _http_get_json(host: str, port: int, timeout: float = 2.0) -> Any:
    """只探测本机控制台端口，不按 runtime 文件里的任意主机发请求。"""
    if host in ("127.0.0.1", "localhost", "0.0.0.0", ""):
        target = "127.0.0.1"
    elif host in ("::1", "::"):
        target = "::1"
    else:
        return None
    try:
        connection = http.client.HTTPConnection(target, port, timeout=timeout)
        try:
            connection.request("GET", "/api/ping")
            response = connection.getresponse()
            if response.status != 200:
                return None
            return json.loads(response.read(65536).decode("utf-8"))
        finally:
            connection.close()
    except Exception:
        return None


def find_running_instance(config_path: pathlib.Path, config: dict[str, Any]) -> dict[str, Any] | None:
    """已有同一应用在跑就返回 {"pid","port","url"}，否则 None。

    保守原则：文件缺失、JSON 坏了、端口不通、返回的不是本应用 —— 一律当作「没有实例」
    继续启动。宁可多起一个，也不能因为探测本身出问题导致控制台起不来。
    """
    try:
        info = json.loads(runtime_path(config_path, config).read_text(encoding="utf-8"))
        pid = int(info.get("pid") or 0)
        port = int(info.get("port") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if info.get("app") != APP_ID or pid <= 0 or port <= 0:
        return None
    # 同目录下另一份 config（比如 config-test.yaml）共享同一个 data/runtime.json，
    # 那是另一份副本，不能把它当成「我自己已经在跑」。
    if pathlib.Path(str(info.get("config_path") or "")).resolve() != pathlib.Path(config_path).resolve():
        return None
    host = str(info.get("host") or "127.0.0.1")
    url = _runtime_url(host, port)
    # 用 ping 自查而不是查 pid 存活：Windows 上 os.kill(pid, 0) 会真的把进程结束掉。
    # ping 回来的 pid 对得上，才说明这个端口上是那个进程、且是本应用。
    ping = _http_get_json(host, port)
    if not isinstance(ping, dict) or ping.get("app") != APP_ID or int(ping.get("pid") or 0) != pid:
        return None
    return {"pid": pid, "port": port, "url": url}


def serve(config_path: pathlib.Path, host: str, port: int) -> None:
    app = WebApp(config_path, bound_host=host)
    Handler.app = app
    print_startup_banner("MYQ")
    app.log(f"正在启动 Web 控制台，配置文件: {config_path.resolve()}", "startup")
    if app.need_auth:
        app.log(f"外网模式（监听 {host}），访问需要密码", "auth")
        if not app.password_is_set:
            app.log("尚未设置访问密码，请在服务器本机运行 web-password 或用回环地址直接访问控制台设置", "auth")
    runtime_file = runtime_path(config_path, app.config)
    # 先落 pid 占位：绑定端口之前有段启动窗口（导入 onnxruntime 就要几秒），
    # 这段时间里看门狗靠这个文件就知道「实例已经在起」，不会再去拉一个。
    # 竞争互斥由 cli 的命名互斥体负责，这里只是给外部观察用的。
    previous_handler = None
    try:
        write_runtime_file(runtime_file, host, 0, config_path)
        server, actual_port = create_server(host, port)
        try:
            app.bound_port = actual_port
            write_runtime_file(runtime_file, host, actual_port, config_path)
            if actual_port != port:
                app.log(f"端口 {port} 被占用，已切换到 {actual_port}", "startup")
            app.start()
            app.log(f"Web 控制台已启动: {_runtime_url(host, actual_port)}", "web")
            if host == "0.0.0.0":
                app.log("外网访问请替换为实际 IP 地址", "web")

            def request_shutdown(signum, frame):
                threading.Thread(target=server.shutdown, daemon=True).start()

            if threading.current_thread() is threading.main_thread():
                previous_handler = signal.signal(signal.SIGTERM, request_shutdown)
            server.serve_forever()
        finally:
            server.server_close()
    except KeyboardInterrupt:
        app.log("收到退出信号，正在停止 Web 控制台", "startup")
    finally:
        try:
            app.stop()
        finally:
            remove_runtime_file(runtime_file)
            if previous_handler is not None:
                signal.signal(signal.SIGTERM, previous_handler)
        app.log("Web 控制台已停止", "startup")


def _port_candidates(port: int) -> Iterator[int]:
    """按优先级给出候选端口。

    系统保留端口（Windows 开了 Hyper-V / WSL 时很常见）会让**连续一整块**端口都
    无法监听，所以不能只按 +1 往后试：2026-09-26 就是这样，5890~5919 整段落在保留区里，
    30 次尝试全部失败，控制台停了一整天。这里先按 1000 的步长往外跳，再退回逐个试。
    """
    yield port
    for step in range(1, 21):
        high = port + step * 1000
        if high <= 65535:
            yield high
        low = port - step * 1000
        if low >= 1024:
            yield low
    for delta in range(1, 30):
        if port + delta <= 65535:
            yield port + delta


def create_server(host: str, port: int) -> tuple[ThreadingHTTPServer, int]:
    last_error: OSError | None = None
    tried: list[int] = []
    for candidate in _port_candidates(port):
        tried.append(candidate)
        try:
            server = ThreadingHTTPServer((host, candidate), Handler)
            # 返回真正绑上的端口：候选端口写 0 时（测试里常见）它和 candidate 不同
            return server, int(server.server_address[1])
        except OSError as exc:
            last_error = exc
            # 10013 = 端口被系统保留，10048 = 已被占用；其它错误直接抛
            if getattr(exc, "winerror", None) not in (10013, 10048):
                raise

    hint = ""
    if getattr(last_error, "winerror", None) == 10013:
        hint = (
            "。注意 10013 不是被别的程序占用，而是端口被系统保留 —— Windows 开启 "
            "Hyper-V / WSL 后会保留成块的端口，而且每次重启保留的区间都可能变。"
            "用 netsh int ipv4 show excludedportrange protocol=tcp 查看保留区间，"
            "再把 config.yaml 的 web.port 换成一个不在保留区间内的端口"
            "（选在动态端口范围之外的端口最稳妥）"
        )
    raise OSError(f"尝试了 {len(tried)} 个端口（{tried[0]} 起）都无法监听: {last_error}{hint}")
