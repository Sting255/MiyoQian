# -*- coding: utf-8 -*-
"""命令行界面。"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import pathlib
import sys

from . import __version__
from .auth import webcookie
from .auth.login import QRLogin, print_qrcode
from .core.config import (
    SENSITIVE_ACCOUNT_FIELDS,
    create_config,
    credentials_path,
    edit_config,
    find_account,
    load_config,
    log_path,
    upsert_account,
)
from .core.http import ApiClient
from .core.logs import append_log, configure_logger, format_line
from .service.notifier import push_run_result
from .service.runner import run_tasks


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="米游签", description="简洁的米游社签到工具")
    parser.add_argument("-c", "--config", default="config.yaml", help="配置文件路径，默认 config.yaml")
    parser.add_argument("-v", "--version", action="version", version=f"米游签 {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="生成默认配置")
    init_parser.add_argument("--force", action="store_true", help="覆盖已有配置")

    login_parser = subparsers.add_parser("login", help="米游社 APP 扫码登录并写入凭证")
    login_parser.add_argument("--account", default="main", help="账号名，默认 main")
    login_parser.add_argument("--timeout", type=int, default=120, help="扫码等待秒数，默认 120")
    login_parser.add_argument("--no-image", action="store_true", help="不保存 qrcode.png")

    run_parser = subparsers.add_parser("run", help="执行签到任务")
    run_parser.add_argument("--account", help="只执行指定账号，默认执行全部账号")
    run_parser.add_argument("--games-only", action="store_true", help="只执行游戏社区签到和云游戏签到")
    run_parser.add_argument("--bbs-only", action="store_true", help="只执行米游币社区任务")
    run_parser.add_argument("--game", action="append", help="只执行指定游戏，可重复传入")

    serve_parser = subparsers.add_parser("serve", help="启动常驻 Web 控制台和每日调度器")
    serve_parser.add_argument("--host", default=None, help="监听地址，默认读取配置文件")
    serve_parser.add_argument("--port", type=int, default=None, help="监听端口，默认读取配置文件")

    subparsers.add_parser("show", help="显示当前启用配置摘要")
    subparsers.add_parser("web-password", help="在服务器本机设置或重置控制台访问密码")
    subparsers.add_parser("backup", help="创建包含凭证和执行记录的本机私密备份")
    check = subparsers.add_parser("backup-check", help="只读核验备份并显示摘要")
    check.add_argument("identifier", help="备份编号")
    restore = subparsers.add_parser("restore-copy", help="恢复到独立目录，暂停所有自动任务")
    restore.add_argument("identifier", help="备份编号")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_path = pathlib.Path(args.config)
    try:
        if args.command == "init":
            return command_init(config_path, args.force)
        if args.command == "login":
            return command_login(config_path, args.account, args.timeout, not args.no_image)
        if args.command == "run":
            return command_run(config_path, args.account, args.games_only, args.bbs_only, args.game)
        if args.command == "serve":
            return command_serve(config_path, args.host, args.port)
        if args.command == "show":
            return command_show(config_path)
        if args.command == "web-password":
            return command_web_password(config_path)
        if args.command in {"backup", "backup-check", "restore-copy"}:
            from .core import backup

            try:
                if args.command == "backup":
                    print(f"本机私密备份已创建，编号 {backup.create(config_path)}")
                else:
                    report = backup.inspect(config_path, args.identifier, restore=args.command == "restore-copy")
                    print(json.dumps(report, ensure_ascii=False, indent=2))
                    if report["pending_plan_sync"]:
                        print("存在已核对但待同步的订单，请在控制台重试同步计划。", file=sys.stderr)
                    if report["additional_exchanges"] or report["pending_exchanges"] or not report["local_exchange_history_found"]:
                        print("请核对原平台订单与扣币记录后再启用兑换。", file=sys.stderr)
            except backup.BackupError:
                raise
            except Exception:
                print("[错误] 备份操作失败，请检查文件格式、目录权限、可用空间和数据完整性。", file=sys.stderr)
                return 1
            return 0
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    return 0


def command_init(config_path: pathlib.Path, force: bool) -> int:
    created = create_config(config_path, force=force)
    print(f"已生成配置: {created.resolve()}")
    print("填写 cookie/stoken，或运行 `python main.py login` 扫码写入凭证。")
    return 0


def command_web_password(config_path: pathlib.Path) -> int:
    from .service.web import hash_password

    password = getpass.getpass("新的控制台访问密码（至少 4 位）: ")
    if len(password.strip()) < 4:
        raise ValueError("密码长度至少 4 位")
    if password != getpass.getpass("再次输入密码: "):
        raise ValueError("两次输入的密码不一致")
    with edit_config(config_path, initialize=True) as config:
        config["web"]["password"] = hash_password(password)
    print("控制台访问密码已保存，已有会话将在下一次请求时失效。")
    return 0


def command_login(config_path: pathlib.Path, account_name: str, timeout: int, save_image: bool) -> int:
    new_config = not config_path.exists()
    config = load_config(config_path)
    original = None
    if any(account.get("name") == account_name for account in config.get("accounts", [])):
        original = find_account(config, account_name)
    device = config["device"]
    image_path = config_path.parent / "qrcode.png" if save_image else None
    with ApiClient() as client:
        login = QRLogin(client, str(device["id"]), str(device["fp"]),
                         str(device.get("model") or "Mi 14"),
                         str(device.get("name") or "Mihoyo Capture"))
        url, ticket = login.fetch()
        print("请用米游社 APP 扫码：我的 -> 左上角扫一扫")
        print_qrcode(url, image_path=image_path)
        if image_path:
            print(f"二维码图片已保存: {image_path.resolve()}")
        scan = login.wait(ticket, timeout=timeout)
        web = webcookie.fetch_web_cookies(scan["stuid"], scan["stoken"], scan["mid"], device)
        account_data = {**scan, "ltoken": web["ltoken_v2"], "cookie_token": web["cookie_token_v2"],
                        "cookie": webcookie.build_cookie_header(web, scan["stuid"], scan["mid"])}
    if not str(account_data.get("stuid") or "").strip():
        raise ValueError("登录结果缺少 UID")
    with edit_config(config_path, initialize=new_config) as current:
        if new_config and not config_path.exists():
            current["device"] = device
        accounts = current.get("accounts") or []
        if original is None:
            if any(account.get("name") == account_name for account in accounts):
                raise ValueError("同名账号已在登录期间添加，请重新登录")
            upsert_account(current, account_name, account_data)
        else:
            matches = [account for account in accounts
                       if account.get("account_id") == original.get("account_id")]
            if len(matches) != 1:
                raise ValueError("登录目标账号已删除或身份已变更，请重新登录")
            target = matches[0]
            if any(str(target.get(key) or "") != str(original.get(key) or "")
                   for key in SENSITIVE_ACCOUNT_FIELDS):
                raise ValueError("账号凭证已更新，请重新登录")
            new_uid = str(account_data.get("stuid") or "").strip()
            if not new_uid or any(account is not target and str(account.get("stuid") or "").strip() == new_uid
                                  for account in accounts):
                raise ValueError("登录结果 UID 缺失或已存在于其他账号")
            target.update({key: value for key, value in account_data.items() if key in SENSITIVE_ACCOUNT_FIELDS})
    print(f"账号 {account_name} 凭证已写入: {credentials_path(config_path, current).resolve()}")
    return 0


def command_run(
    config_path: pathlib.Path,
    account_name: str | None,
    games_only: bool,
    bbs_only: bool,
    only_games: list[str] | None,
) -> int:
    if games_only and bbs_only:
        raise ValueError("--games-only 和 --bbs-only 不能同时使用")
    config = load_config(config_path)
    log_file = log_path(config_path, config)
    configure_logger(log_file)
    append_log(log_file, format_line("开始执行签到任务", "cli"), component="cli")
    task_lines = run_tasks(
        config,
        str(config_path),
        account_name,
        games_only,
        bbs_only,
        only_games,
        emit_component=lambda message, component: append_log(
            log_file,
            format_line(message, component),
            component=component,
        ),
    )
    append_log(log_file, format_line("签到任务执行完成", "cli"), component="cli")
    success, push_result = push_run_result(config, task_lines)
    if push_result:
        append_log(log_file, format_line(push_result, "push"), component="push")
    # 退出码要反映任务结果：cron / CI / 脚本调用方靠它决定要不要告警。
    # （以前恒为 0，签到失败时调用方完全无感。）
    return 0 if success else 1


def _acquire_single_instance(config_path: pathlib.Path) -> object:
    """取进程级单实例锁。拿到返回句柄，已被占用返回 None。

    用命名互斥体而不是文件：进程退出（含被强杀）由系统自动释放，不存在
    「残留文件判定存活」那类问题。名字带配置路径的短哈希：同一台机器上拿
    另一份 config/data 起第二份副本是合法用法，不该被误挡。
    拿不到就照常启动——锁本身出问题不能变成「服务起不来」的理由。
    """
    if sys.platform != "win32":
        return True
    import ctypes

    digest = hashlib.sha256(str(pathlib.Path(config_path).resolve()).lower().encode("utf-8")).hexdigest()[:12]
    name = rf"Local\miyouqian-serve-{digest}"

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        handle = kernel32.CreateMutexW(None, 1, name)
        if not handle:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return handle
    except OSError:
        return True


def command_serve(config_path: pathlib.Path, host: str | None, port: int | None) -> int:
    from .service.web import find_running_instance, serve

    if _acquire_single_instance(config_path) is None:
        # 互斥体抢不到：另一个进程正在起控制台（可能它还没写 runtime.json）
        print("已有实例正在运行（单实例锁被占用），本次不再启动")
        return 0
    config = load_config(config_path)
    web = config.get("web", {})
    effective_host = host or str(web.get("host", "127.0.0.1"))
    effective_port = port or int(web.get("port", 5890))
    running = find_running_instance(config_path, config)
    if running:
        # 两个调度器并存会重复签到、重复推送，所以这里直接让位。
        # 探测本身失败（文件没了、端口不通、不是本应用）一律当没实例，照常启动。
        print(f"已有实例在运行：{running['url']}（pid {running['pid']}），本次不再启动")
        return 0
    try:
        serve(config_path, effective_host, effective_port)
    except OSError as exc:
        # 控制台起不来必须让用户知道。以前只写日志，服务就静静地不跑，
        # 用户可能过一天才发现 —— 2026-09-26 端口被系统保留区吞掉那次就是这样，
        # 停了一整天。这里额外推一条通知（推送没配就只落日志）。
        message = f"Web 控制台启动失败: {exc}"
        print(f"[错误] {message}", file=sys.stderr)
        try:
            from .service.notifier import send_push

            log_file = log_path(config_path, config)
            configure_logger(log_file)
            append_log(log_file, format_line(message, "startup"), component="startup")
            send_push(config, "❌ 米游签控制台启动失败", message, success=False)
        except Exception:
            # 通知失败不能盖住真正的启动错误
            pass
        return 1
    return 0


def command_show(config_path: pathlib.Path) -> int:
    config = load_config(config_path)
    accounts = ", ".join(str(item.get("name", "未命名")) for item in config.get("accounts", []))
    games = ", ".join(config.get("games", {}).get("enabled", []))
    cloud_games = ", ".join(config.get("cloud_games", {}).get("enabled", []))
    enabled_cloud_games = set(config.get("cloud_games", {}).get("enabled", []))
    cloud_account_count = sum(
        1
        for account in config.get("accounts", [])
        if any(
            str(((account.get("cloud_games") or {}).get("tokens") or {}).get(key) or "").strip()
            for key in enabled_cloud_games
        )
    )
    print(f"配置文件: {config_path.resolve()}")
    print(f"总开关: {config.get('enable', True)}")
    print(f"账号: {accounts}")
    print(f"游戏社区签到: {config.get('features', {}).get('game_checkin', True)} ({games})")
    print(
        f"云游戏签到: {config.get('features', {}).get('cloud_game_checkin', False)} "
        f"({cloud_games or '未选择'}; 已配置 {cloud_account_count} 个账号)"
    )
    print(f"米游币社区任务: {config.get('features', {}).get('bbs_tasks', False)}")
    schedule = config.get("schedule", {})
    print(
        "每日调度: "
        f"{schedule.get('enable', True)} "
        f"{schedule.get('time', '09:00')} +/- {schedule.get('jitter_minutes', 45)} 分钟"
    )
    print(f"凭证文件: {credentials_path(config_path, config).resolve()}")
    print(f"日志文件: {log_path(config_path, config).resolve()}")
    web = config.get("web", {})
    print(f"Web 控制台: {web.get('host', '127.0.0.1')}:{web.get('port', 5890)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
