"""本机备份、预检及隔离恢复。"""

from __future__ import annotations

import copy
import hashlib
import json
import pathlib
import tempfile
import uuid
from contextlib import ExitStack
from datetime import datetime
from typing import Any

import yaml

from . import config, exchange_records, notification_history, run_history, storage


class BackupError(ValueError):
    """只包含可在终端显示的错误分类。"""


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _folder(path: pathlib.Path) -> pathlib.Path:
    folder = path.resolve().parent / ".myq-backups"
    if folder.resolve() != folder:
        raise BackupError("备份目录不能指向其他位置")
    return folder


def _paths(path: pathlib.Path, settings: dict[str, Any]) -> dict[str, pathlib.Path]:
    history = run_history.history_path(path, settings)
    return {
        "config": path, "credentials": config.credentials_path(path, settings),
        "progress": config.run_state_path(path, settings), "runs": history,
        "exchanges": exchange_records.records_path(path, settings),
        "notifications": history.with_name(notification_history.FILENAME),
    }


def _validate(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != {"config", "credentials", "progress", "runs", "exchanges", "notifications"}:
        raise BackupError("备份缺少必要数据或包含未知分区")
    settings, credentials = data["config"], data["credentials"]
    if not isinstance(settings, dict) or not isinstance(credentials, dict) or not isinstance(data["progress"], dict):
        raise BackupError("备份配置、凭证或每日进度格式错误")
    progress = data["progress"]
    if (not isinstance(progress.get("accounts_done", []), list)
            or not all(isinstance(key, str) for key in progress.get("accounts_done", []))
            or not isinstance(progress.get("accounts_attempts", {}), dict)):
        raise BackupError("每日进度格式错误")
    identities = []
    for section in (settings, credentials):
        accounts = section.get("accounts")
        if not isinstance(accounts, list) or any(not isinstance(item, dict) or not isinstance(item.get("account_id"), str)
                                                 or not item["account_id"].strip() for item in accounts):
            raise BackupError("备份缺少稳定账号身份，请先完成旧版配置迁移")
        pairs = {item["account_id"]: str(item.get("stuid") or "") for item in accounts}
        if len(pairs) != len(accounts):
            raise BackupError("备份账号身份重复")
        identities.append(pairs)
    if identities[0] != identities[1]:
        raise BackupError("备份配置和凭证的账号身份不匹配")
    for item in credentials["accounts"]:
        cloud = item.get("cloud_games")
        if (not all(isinstance(item.get(field), str) for field in config.SENSITIVE_ACCOUNT_FIELDS)
                or not isinstance(cloud, dict) or not isinstance(cloud.get("tokens"), dict)):
            raise BackupError("账号凭证字段缺失，请核对凭证文件")
    run_history.validate_records(data["runs"])
    exchange_records.validate_records(data["exchanges"])
    notification_history.validate_records(data["notifications"])
    for section, field in (("runs", "run_id"), ("exchanges", "operation_id"), ("notifications", "event_id")):
        records = data[section]
        if any(not item[field] for item in records) or len({item[field] for item in records}) != len(records):
            raise BackupError(f"备份中的 {section} 记录编号为空或重复")
    if any(item.get("status") == "running" for item in data["runs"]):
        raise BackupError("存在未结束的签到，请先核对运行历史")
    if any(item["status"] not in ("success", "failed", "pending_review") for item in data["exchanges"]):
        raise BackupError("兑换记录状态错误")
    if any(item.get("status") == "pending_review" and not item.get("finished_at")
           and (item.get("host") != run_history.HOST or run_history._process_alive(int(item.get("pid") or 0)))
           for item in data["exchanges"]):
        raise BackupError("有兑换请求仍在执行，请等待结束后重试")
    if any(item.get("status") == "sending" for event in data["notifications"] for item in event["deliveries"]):
        raise BackupError("通知正在发送，请等待结束后再备份")
    merged = config.merge_dict(copy.deepcopy(config.DEFAULT_CONFIG), copy.deepcopy(settings))
    plans = merged["shop_exchange"].get("plans", [])
    config.normalize_config(merged)
    config.merge_credentials(merged, credentials)
    config.normalize_config(merged)
    config.validate_unique_account_uids(merged)
    if not isinstance(plans, list) or len(merged["shop_exchange"]["plans"]) != len(plans):
        raise BackupError("存在无法完整恢复的兑换计划")
    saved = {item["account_id"]: item for item in credentials["accounts"]}
    for account in config._credential_data(merged)["accounts"]:
        original = saved[account["account_id"]]
        if any(original.get(field) != value for field, value in account.items() if field != "name"):
            raise BackupError("账号凭证无法完整回填，请检查身份和凭证字段")
    return merged


def create(path: pathlib.Path) -> str:
    path = path.resolve()
    with ExitStack() as locks:
        locks.enter_context(storage.file_lock(path))
        storage.recover(path)
        if not path.is_file():
            raise BackupError("找不到要备份的配置文件")
        settings = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise BackupError("主配置格式错误")
        paths = _paths(path, settings)
        if len({item.resolve() for item in paths.values()}) != len(paths):
            raise BackupError("配置和状态文件路径重复")
        for key in ("credentials", "progress", "runs", "exchanges", "notifications"):
            locks.enter_context(storage.file_lock(paths[key]))
        storage.check_pending(paths["credentials"])
        if not paths["credentials"].is_file():
            raise BackupError("凭证文件缺失，请先核对配置和凭证目录")
        progress = paths["progress"]
        data = {"config": settings, "credentials": yaml.safe_load(paths["credentials"].read_text(encoding="utf-8")),
                "progress": json.loads(progress.read_text(encoding="utf-8")) if progress.exists() else {},
                "runs": run_history._read(paths["runs"]), "exchanges": exchange_records._read(paths["exchanges"]),
                "notifications": notification_history._read(paths["notifications"])}
        _validate(data)
        payload = {"version": 1, "created_at": run_history.now(), "data": data}
        payload["checksum"] = hashlib.sha256(_encode(payload)).hexdigest()
        folder = _folder(path)
        folder.mkdir(mode=0o700, exist_ok=True)
        identifier = uuid.uuid4().hex
        storage.atomic_write(folder / f"{identifier}.json", _encode(payload))
    return identifier


def _load(path: pathlib.Path, identifier: str) -> dict[str, Any]:
    if len(identifier) != 32 or any(char not in "0123456789abcdef" for char in identifier):
        raise BackupError("请输入备份命令返回的完整编号")
    archive = _folder(path) / f"{identifier}.json"
    if not archive.is_file() or archive.is_symlink():
        raise BackupError("备份不存在或文件类型不受支持")
    payload = json.loads(archive.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
        raise BackupError("备份版本不兼容")
    checksum = payload.pop("checksum", None)
    if hashlib.sha256(_encode(payload)).hexdigest() != checksum:
        raise BackupError("备份完整性校验失败")
    if set(payload) != {"version", "created_at", "data"} or not isinstance(payload["created_at"], str):
        raise BackupError("备份元数据格式错误")
    datetime.fromisoformat(payload["created_at"])
    return payload


def inspect(path: pathlib.Path, identifier: str, *, restore: bool = False) -> dict[str, Any]:
    path = path.resolve()
    payload = _load(path, identifier)
    data = payload["data"]
    settings = _validate(data)
    archive_orders = {item["operation_id"]: item for item in data["exchanges"]}
    order_paths = [exchange_records.records_path(path, settings).resolve()]
    if path.is_file():
        current = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(current, dict):
            raise BackupError("当前配置无法读取，请先核对目录")
        order_paths.append(exchange_records.records_path(path, current).resolve())
    original_count = len(archive_orders)
    # 文件由原子替换发布。预检只读取快照，避免在已迁走的数据目录创建锁文件。
    for order_path in dict.fromkeys(order_paths):
        orders = exchange_records._read(order_path)
        if len({item["operation_id"] for item in orders}) != len(orders):
            raise BackupError("本地兑换记录编号重复")
        for item in orders:
            previous = archive_orders.get(item["operation_id"])
            if previous and previous != item:
                if any(previous.get(key) != item.get(key) for key in ("account_uid", "goods_id", "exchange_at")):
                    raise BackupError("同一兑换编号对应了不同订单，请先核对")
                if previous["status"] != "pending_review" and previous["status"] != item["status"]:
                    raise BackupError("同一兑换编号存在冲突结论，请先核对")
            archive_orders[item["operation_id"]] = item
    added = len(archive_orders) - original_count
    data["exchanges"] = sorted(archive_orders.values(), key=lambda item: item["started_at"], reverse=True)
    if data["exchanges"]:
        _validate(data)
    report = {"version": payload["version"], "created_at": payload["created_at"], "accounts": len(settings["accounts"]),
              "sections": sorted(data), "config_fingerprint": hashlib.sha256(_encode(data["config"])).hexdigest()[:16],
              "local_exchange_history_found": any(item.is_file() for item in order_paths),
              "notifications": len(data["notifications"]), "automatic_tasks_enabled_after_restore": False,
              "plans": len(settings["shop_exchange"]["plans"]), "runs": len(data["runs"]),
              "additional_exchanges": added,
              "pending_exchanges": sum(item["status"] == "pending_review" for item in data["exchanges"]),
              "pending_plan_sync": sum(bool(item.get("plan_sync_pending")) for item in data["exchanges"])}
    if restore:
        settings["storage"] = copy.deepcopy(config.DEFAULT_CONFIG["storage"])
        settings["schedule"].update(enable=False, run_on_start=False, catch_up=False)
        settings["shop_exchange"]["enable"] = False
        for plan in settings["shop_exchange"]["plans"]:
            plan["enable"] = False
        settings["web"]["host"] = "127.0.0.1"
        destination = _folder(path) / f"restored-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory(dir=_folder(path), prefix="staging-") as temporary:
            staging = pathlib.Path(temporary) / "restore"
            staging.mkdir(mode=0o700)
            target = staging / "config.yaml"
            config.save_config(target, settings)
            paths = _paths(target, settings)
            for key in ("progress", "runs", "exchanges", "notifications"):
                storage.atomic_write(paths[key], _encode(data[key]))
            run_history._read(paths["runs"])
            notification_history._read(paths["notifications"])
            exchange_records._read(paths["exchanges"])
            if config.load_config(target) != settings:
                raise BackupError("恢复后配置与凭证校验失败")
            staging.rename(destination)
        report["restored_config"] = str(destination / "config.yaml")
    return report
