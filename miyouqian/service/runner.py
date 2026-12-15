# -*- coding: utf-8 -*-
"""任务执行编排。"""

from __future__ import annotations

import copy
import random
import threading
import time
from datetime import datetime
from typing import Any, Callable

from ..core import captcha, devicefp, notification_history
from ..core.config import (
    MAX_ACCOUNT_GAP_MINUTES,
    account_config,
    account_has_tasks,
    account_key,
    edit_config,
    find_account,
    persist_task_credentials,
)
from ..core.http import ApiClient
from ..core.run_history import RunRecord, account_binding, history_path, verification_holds
from ..tasks.bbs import BbsTasks
from ..tasks.cloud_games import CloudGameCheckin
from ..tasks.games import GameCheckin
from .ip_guard import ensure_mainland_ip, format_duration
from .notifier import ACCOUNT_CRASH_MARKER, build_push_title, is_task_success, send_push

EmitFn = Callable[[str], None]
ComponentEmitFn = Callable[[str, str], None]

# 账号之间的防风控等待（秒）：模拟多个真人在不同时段操作，
# 降低「同 IP / 同设备指纹短时间内多账号」被风控的概率。
#
# 实际取值以配置段 account_gap（分钟，可在网页「每日调度」里改）为准；
# 这个常量只作为该配置段缺失/不可用时的兜底，默认等于旧版本的行为（1~2 小时）。
ACCOUNT_GAP_RANGE = (3600, 7200)


def account_gap_seconds(config: dict[str, Any]) -> float:
    """本次「跑下一个账号」之前要等多少秒。0 表示不等待。

    配置里是分钟（网页上也是分钟）。范围取 [min, max] 内的随机值，
    这样多账号看起来像不同时段各自操作的真人。
    """
    gap = config.get("account_gap")
    if not isinstance(gap, dict):
        return random.uniform(*ACCOUNT_GAP_RANGE)
    if not gap.get("enable", True):
        return 0.0
    low = _gap_minutes(gap.get("min_minutes"), 60)
    high = _gap_minutes(gap.get("max_minutes"), 120)
    if high < low:
        low, high = high, low
    if high <= 0:
        return 0.0
    return random.uniform(low * 60, high * 60)


def _gap_minutes(value: Any, default: int) -> int:
    try:
        minutes = int(float(value))
    except (TypeError, ValueError):
        return default
    return min(max(minutes, 0), MAX_ACCOUNT_GAP_MINUTES)


def interruptible_sleep(seconds: float, stop_event: threading.Event | None) -> bool:
    """等待指定秒数；期间收到中断信号就提前返回 False。"""
    if stop_event is None:
        time.sleep(seconds)
        return True
    return not stop_event.wait(timeout=seconds)


def _ensure_server_device_fp(
    config: dict[str, Any],
    account_tasks: dict[str, Any],
    config_path: str,
    client: ApiClient,
    add: EmitFn,
) -> None:
    """签到前确保带着服务器签发的 device_fp。

    本地随机生成的 fp 没在米游社登记过，带着它签到等于每次都交一份对不上的设备
    身份。申请失败不阻塞签到（沿用现有 fp），只在日志里说明原因。
    """
    device = config.get("device")
    if not isinstance(device, dict) or not device.get("id"):
        return
    if not devicefp.has_server_fp(device):
        try:
            ok, reason = devicefp.ensure_server_fp(client, device)
        except Exception as exc:  # noqa: BLE001 - 申请失败不该让整轮签到失败
            add(f"# 设备指纹申请异常，沿用现有指纹: {exc}")
            return
        if not ok:
            add(f"# 设备指纹未获服务器签发，沿用现有指纹: {reason}")
            return
        try:
            with edit_config(config_path) as current:
                target = current.setdefault("device", {})
                # 申请期间设备被换过：这枚 fp 不属于新设备，只更新内存里的本次任务用配置。
                if str(target.get("id") or "") == str(device.get("id") or ""):
                    for key in ("fp", "fp_source", "fp_time"):
                        if key in device:
                            target[key] = device[key]
        except Exception as exc:  # noqa: BLE001 - 落盘失败不影响本次签到
            add(f"# 设备指纹保存失败（本次签到仍使用新指纹）: {exc}")
        else:
            add("# 已向服务器申请并保存设备指纹")
    # 账号任务配置是深拷贝出来的，必须同步，否则本次请求头里还是旧指纹。
    if isinstance(account_tasks.get("device"), dict):
        account_tasks["device"].update(
            {key: device[key] for key in ("fp", "fp_source", "fp_time") if key in device}
        )


def run_tasks(
    config: dict[str, Any],
    config_path: str,
    account_name: str | None = None,
    games_only: bool = False,
    bbs_only: bool = False,
    only_games: list[str] | None = None,
    emit: EmitFn | None = None,
    emit_component: ComponentEmitFn | None = None,
    stop_event: threading.Event | None = None,
    skip_accounts: set[str] | None = None,
    on_account_done: Callable[[str], None] | None = None,
    on_account_failed: Callable[[str], None] | None = None,
    persist: Callable[[dict[str, Any]], None] | None = None,
    on_account_unfinished: Callable[[str], None] | None = None,
    skip_exhausted_accounts: set[str] | None = None,
    source: str = "cli",
    retry_roles: dict[str, set[str]] | None = None,
    parent_run_id: str = "",
) -> list[str]:
    """跑一轮签到任务。

    `skip_accounts` 里的账号在本次断点续跑中跳过；其中达到重试上限的账号
    由 `skip_exhausted_accounts` 单独标明，不能记成已完成。
    只有任务成功的账号才回调 `on_account_done`；业务失败回调 `on_account_failed`，
    没有实际执行的账号回调 `on_account_unfinished`，不消耗重试次数。

    结束后（无论成功、报错还是被中断）都会释放常驻的视觉识别模型，
    把约 139MB 内存还给系统；下次遇到验证码时会自动重新加载（约 0.5 秒）。
    """
    record = None
    try:
        if games_only and bbs_only:
            raise ValueError("games_only 和 bbs_only 不能同时启用")
        accounts = [find_account(config, account_name)] if account_name else list(config.get("accounts") or [])
        if retry_roles is not None:
            if not retry_roles or not parent_run_id or len(accounts) != 1 or any(not roles for roles in retry_roles.values()):
                raise ValueError("请重新选择需要补跑的游戏角色")
            only_games = list(retry_roles)
            games_only = True
        record = RunRecord(history_path(config_path, config), accounts, source, {
            "games_only": games_only, "bbs_only": bbs_only, "games": only_games,
            "parent_run_id": parent_run_id,
        })
        lines = _run_tasks(
            config,
            config_path,
            account_name,
            games_only,
            bbs_only,
            only_games,
            emit,
            emit_component,
            stop_event,
            skip_accounts,
            on_account_done,
            on_account_failed,
            persist,
            on_account_unfinished,
            skip_exhausted_accounts,
            record,
            retry_roles,
        )
        states = {account["status"] for account in record.data["accounts"]}
        if stop_event is not None and stop_event.is_set():
            status = "stopped"
        elif not config.get("enable", True) or not accounts:
            status = "skipped"
        elif states & {"failed", "blocked", "pending", "running"}:
            status = "partial" if "success" in states else "failed"
        elif states == {"skipped"}:
            status = "skipped"
        else:
            status = "success"
        record.finish(status)
        output = RunOutput(lines, record.data)
        output.record = record
        return output
    except BaseException as exc:
        if record is not None:
            try:
                record.finish("interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "failed",
                              type(exc).__name__)
            except Exception:
                pass  # 保留原异常，未结束的记录由后续读取识别。
        raise
    finally:
        captcha.release_matcher()


def _run_tasks(
    config: dict[str, Any],
    config_path: str,
    account_name: str | None = None,
    games_only: bool = False,
    bbs_only: bool = False,
    only_games: list[str] | None = None,
    emit: EmitFn | None = None,
    emit_component: ComponentEmitFn | None = None,
    stop_event: threading.Event | None = None,
    skip_accounts: set[str] | None = None,
    on_account_done: Callable[[str], None] | None = None,
    on_account_failed: Callable[[str], None] | None = None,
    persist: Callable[[dict[str, Any]], None] | None = None,
    on_account_unfinished: Callable[[str], None] | None = None,
    skip_exhausted_accounts: set[str] | None = None,
    record: RunRecord | None = None,
    retry_roles: dict[str, set[str]] | None = None,
) -> list[str]:
    output: list[str] = []

    def add(message: str, component: str = "task") -> None:
        output.append(message)
        if emit_component:
            emit_component(message, component)
        elif emit:
            emit(message)

    def stopped() -> bool:
        return stop_event is not None and stop_event.is_set()

    if games_only and bbs_only:
        raise ValueError("games_only 和 bbs_only 不能同时启用")
    if not config.get("enable", True):
        add("配置 enable=false，已跳过。")
        return output
    accounts = [find_account(config, account_name)] if account_name else list(config.get("accounts", []))
    if not accounts:
        add("没有配置账号，已跳过。")
        return output
    should_emit = bool(emit or emit_component)
    account_push = bool((config.get("push") or {}).get("per_account", False))
    domestic_interface = (config.get("ip_guard") or {}).get("domestic_interface")
    holds = verification_holds(record.path, record.data["business_date"]) if record else {}
    initial = copy.deepcopy(config) if persist is None else None
    try:
        executed = 0
        # 本轮有账号没签成（业务失败、崩溃、IP 门禁或重试上限）：整轮不能算完成
        unfinished = False
        for index, account in enumerate(accounts, start=1):
            if stopped():
                add("# ⏹ 已停止，剩余账号不再执行")
                break
            name = str(account.get("name") or "未命名")
            key = account_key(index, account)
            if skip_exhausted_accounts and key in skip_exhausted_accounts:
                if record:
                    record.account(key, "blocked", "retry_budget")
                add(f"# 账号 {name} 今天自动尝试次数已达上限，跳过（断点续跑）")
                unfinished = True
                if on_account_unfinished:
                    on_account_unfinished(key)
                continue
            if skip_accounts and key in skip_accounts:
                if record:
                    record.account(key, "skipped", "already_done")
                add(f"# 账号 {name} 今天已完成，跳过（断点续跑）")
                continue
            # 出口 IP 守卫：VPN / 代理把流量引到境外时暂停签到，避免异地登录触发风控。
            # 放在计数前面：被 IP 门禁挡下的账号没真执行，不该占「执行名额」和白等间隔。
            if executed and domestic_interface is not None:
                account_gap = account_gap_seconds(config)
                if account_gap > 0:
                    add(f"# ⏳ 账号间等待 {format_duration(account_gap)}，随后复查国内出口")
                    if not interruptible_sleep(account_gap, stop_event):
                        add("# ⏹ 等待已被手动停止，剩余账号不再执行")
                        break
            if not ensure_mainland_ip(config, add, stop_event=stop_event):
                if stopped():
                    add("# ⏹ 已停止，剩余账号不再执行")
                    break
                add(f"# 跳过账号 {name}：出口 IP 未恢复")
                if record:
                    record.account(key, "blocked", "ip_guard")
                # 被门禁挡下 = 今天这个账号没签成，整轮不能算「已了结」。
                # 但不记失败次数：这条路径连 ApiClient 都没建，没有登录/验证码成本，
                # 不该消耗「每账号每天 2 次」的预算（代理自启常会把两次启动都用掉）。
                unfinished = True
                if on_account_unfinished:
                    on_account_unfinished(key)
                continue
            # 账号间加随机间隔，降低多账号被风控的概率；等待期间可以随时停止。
            # 具体等多久由配置段 account_gap 决定（网页「每日调度」里可改，0 = 不等）。
            # 只在实际要执行的账号之间等：第一个真正执行的账号不等，补跑时才不会白等。
            executed += 1
            if executed > 1 and domestic_interface is None:
                account_gap = account_gap_seconds(config)
                if account_gap <= 0:
                    add("# 账号间隔设为 0，直接跑下一个账号")
                else:
                    gap_config = config.get("account_gap") or {}
                    add(
                        f"# ⏳ 账号间防风控等待 {format_duration(account_gap)}"
                        f"（配置 {gap_config.get('min_minutes', 60)}~{gap_config.get('max_minutes', 120)} 分钟），"
                        "再跑下一个账号"
                    )
                    if not interruptible_sleep(account_gap, stop_event):
                        add("# ⏹ 等待已被手动停止，剩余账号不再执行")
                        break
            add(f"# 账号 {index}/{len(accounts)}: {name}")
            start = len(output)
            if record:
                record.account(key, "running")
            component = ""
            account_failure_reason = "task_failed"
            balance: int | None = None
            try:
                # 账号可以拥有独立的任务配置，未单独配置时跟随全局配置。
                account_tasks = account_config(config, account)
                pending = holds.get(account_binding(account), set())
                client_options = {}
                if domestic_interface is not None:
                    client_options["domestic_interface"] = domestic_interface
                    if captcha.is_enabled(account_tasks):
                        add(f"# 验证码浏览器将经国内专用网卡 {domestic_interface} 出口")
                features = account_tasks.get("features", {})
                if account_has_tasks(account):
                    add("# 该账号使用独立任务配置")
                with ApiClient(**client_options) as client:
                    _ensure_server_device_fp(config, account_tasks, config_path, client, add)
                    if not bbs_only and features.get("game_checkin", True):
                        component = "game"
                        if record:
                            record.task(key, component, "running")
                        checkin = GameCheckin(
                            client,
                            account_tasks,
                            account,
                            emit=(lambda message: add(message, "game")) if should_emit else None,
                        )
                        if retry_roles is not None:
                            checkin.role_filter = retry_roles
                        if pending:
                            checkin.verification_holds = pending
                        try:
                            lines = checkin.run(only_games=only_games)
                        finally:
                            outcomes = getattr(checkin, "outcomes", None)
                            if record and isinstance(outcomes, list):
                                record.game_outcomes(key, outcomes)
                                if any(item.get("reason") == "verification" for item in outcomes):
                                    account_failure_reason = "verification"
                        if not should_emit:
                            output.extend(lines)
                        if record:
                            record.task(key, component, "success" if is_task_success(lines) else "failed")
                    if retry_roles is None and not stopped() and not bbs_only and features.get("cloud_game_checkin", False):
                        component = "cloud"
                        if record:
                            record.task(key, component, "running")
                        lines = CloudGameCheckin(
                            client,
                            account_tasks,
                            account,
                            emit=(lambda message: add(message, "cloud")) if should_emit else None,
                        ).run()
                        if not should_emit:
                            output.extend(lines)
                        if record:
                            record.task(key, component, "success" if is_task_success(lines) else "failed")
                    if not stopped() and not games_only and features.get("bbs_tasks", False):
                        component = "bbs"
                        if record:
                            record.task(key, component, "running")
                        bbs = BbsTasks(
                            client,
                            account_tasks,
                            account,
                            emit=(lambda message: add(message, "bbs")) if should_emit else None,
                        )
                        if pending:
                            bbs.verification_holds = pending
                        lines = bbs.run()
                        balance = getattr(bbs, "total_points", None)
                        if getattr(bbs, "needs_verification", False):
                            account_failure_reason = "verification"
                        if not should_emit:
                            output.extend(lines)
                        if record:
                            record.task(key, component, "success" if is_task_success(lines) else "failed",
                                        bbs_verification=getattr(bbs, "verification_task", ""))
            except Exception as exc:
                # 单个账号的接口/网络异常（超时、5xx、429…）不能吃掉当天剩下的账号；
                # 记成失败让推送说实话，然后继续跑下一个账号。
                add(f"{ACCOUNT_CRASH_MARKER}（{name}）：{exc}")
                if record and component:
                    record.task(key, component, "failed")
            verification = account_failure_reason == "verification"
            if account_push or (verification and (config.get("push") or {}).get("enable")):
                delivery = _push_account_result(config, add, account, output[start:], record, verification=verification)
                if record:
                    try:
                        record.deliveries(getattr(delivery, "deliveries", []), str(account.get("account_id") or ""))
                    except (OSError, ValueError):
                        add("通知投递记录保存失败，请检查数据目录", "push")
            _remind_balance(config, add, account, balance, record)
            if stopped():
                add("# ⏹ 已停止，剩余账号不再执行")
                break
            # 登录失效、验证码失败等通常以结果行返回，不会抛异常。
            # 进度和推送必须使用同一套成功判定，否则失败账号会在补跑时被永久跳过。
            if not is_task_success(output[start:]):
                if record:
                    record.account(key, "failed", account_failure_reason)
                unfinished = True
                if on_account_failed:
                    on_account_failed(key)
            else:
                if record:
                    record.account(key, "success" if component else "skipped",
                                   "" if component else "no_tasks")
                if on_account_done:
                    on_account_done(key)
        if skip_accounts and not executed and not stopped() and not unfinished:
            add("# 今天所有账号均已完成，无需补跑")
    finally:
        # 必须落盘：login 刷新出来的 cookie_token 存在内存配置里，
        # 异常路径跳过这一步就等于把刚续上的登录态丢了。
        if persist is not None:
            persist(config)
        else:
            persist_task_credentials(config_path, initial, config)
    return output


class RunOutput(list):
    """保留原有列表调用协议，同时向 CLI、通知传递同一轮结构化终态。"""

    def __init__(self, lines: list[str], result: dict[str, Any]):
        super().__init__(lines)
        self.result = copy.deepcopy(result)


def _remind_balance(
    config: dict[str, Any],
    add: EmitFn,
    account: dict[str, Any],
    balance: int | None,
    record: RunRecord | None = None,
) -> None:
    """米游币余额达到设定阈值时推送去兑换提醒（每个账号每天最多一次）。

    走签到推送配置；即使开了 error_only，这类成功态提醒也要送达。
    用通知历史里的成功回执做当天去重，手动补跑同一天不会重复提醒。
    """
    if balance is None:
        return
    shop = config.get("shop_exchange") or {}
    try:
        threshold = int(shop.get("balance_reminder") or 0)
    except (TypeError, ValueError, OverflowError):
        return
    if threshold <= 0 or balance < threshold:
        return
    name = str(account.get("name") or "未命名")
    add(f"# 米游币余额 {balance} 已达到提醒阈值 {threshold}，记得去兑换")
    history = record.path.with_name(notification_history.FILENAME) if record else None
    identity = account_binding(account) or name
    reference = f"{identity}:{datetime.now().date().isoformat()}"
    if history is not None:
        try:
            events = notification_history.recent(history)
        except (OSError, ValueError):
            events = []
        if any(event.get("kind") == "balance" and event.get("reference") == reference
               and any(item.get("status") == "success" for item in event.get("deliveries") or [])
               for event in events):
            add("# 今日已推送过余额兑换提醒，不重复发送")
            return
    result = send_push(
        config,
        f"【{name}】米游币余额已达 {balance}，记得去兑换",
        f"当前米游币余额：{balance}\n"
        f"提醒阈值：{threshold}\n"
        "余额已达到设定的提醒值，记得去米游社商城看看有没有想要的商品。",
        success=True,
        force=True,
        history=history,
        kind="balance",
        reference=reference,
    )
    if result:
        add(f"# 📨 已推送米游币余额兑换提醒：{result}")


def _push_account_result(
    config: dict[str, Any],
    add: EmitFn,
    account: dict[str, Any],
    account_lines: list[str],
    record: RunRecord | None = None,
    *,
    verification: bool = False,
) -> str:
    """每跑完一个账号就推一次，不用等全部账号跑完。"""
    name = str(account.get("name") or "未命名")
    # 借用整体解析逻辑，账号行/失败项的呈现与总结推送保持一致
    lines = [f"# 账号 1/1: {name}", *account_lines]
    success = is_task_success(lines)
    title = f"【{name}】" + build_push_title(lines, success).removeprefix("米游签 · ")
    if verification:
        title = f"【{name}】请在米游社 App 完成验证和签到"
        lines.append("完成后请到控制台的运行历史中点击「核对今日状态」，核对不会重复提交。")
        success = False
    result = send_push(config, title, "\n".join(lines), success=success, kind="account",
                       history=record.path.with_name(notification_history.FILENAME) if record else None,
                       reference=record.data["run_id"] if record else "")
    if result:
        add(f"# 📨 已推送「{name}」结果：{result}")
    return result
