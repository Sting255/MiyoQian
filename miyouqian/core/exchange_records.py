"""在发送兑换请求之前保存占用，回执不明时等待人工核对。"""

from __future__ import annotations

import json
import os
import pathlib
import uuid
from datetime import datetime, timezone
from typing import Any

from . import storage
from .config import resolve_storage_path
from .run_history import HOST, _process_alive, now

MAX_EXCHANGE_TIMESTAMP = datetime(9999, 12, 31, tzinfo=timezone.utc).timestamp()


class RepeatConfirmationRequired(ValueError):
    def __init__(self, record: dict[str, Any]) -> None:
        super().__init__("本场次无法与上一笔成功记录区分，请核对后确认是否再次兑换")
        self.previous = {key: record.get(key, "") for key in ("operation_id", "goods_name", "started_at", "finished_at")}


def records_path(config_path: pathlib.Path, config: dict[str, Any]) -> pathlib.Path:
    return resolve_storage_path(config_path, str(config.get("storage", {}).get("data_dir") or "data")) / "exchange_records.json"


def _read(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    validate_records(data)
    return data


def validate_records(data: Any) -> None:
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("兑换记录格式错误，请核查 exchange_records.json")
    if any(not all(isinstance(item.get(key), str) for key in
                   ("operation_id", "status", "account_uid", "goods_id", "started_at")) for item in data):
        raise ValueError("兑换记录字段错误，请核查 exchange_records.json")


def _write(path: pathlib.Path, records: list[dict[str, Any]]) -> None:
    retained = []
    inactive_count = 0
    for item in sorted(records, key=lambda item: item["started_at"], reverse=True):
        if item["status"] in {"pending_review", "success"} or item.get("plan_sync_pending"):
            retained.append(item)
        elif inactive_count < 100:
            retained.append(item)
            inactive_count += 1
    storage.atomic_write(path, (json.dumps(retained, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def read_records(path: pathlib.Path) -> list[dict[str, Any]]:
    with storage.file_lock(path):
        return _read(path)


def is_positive_timestamp(value: Any) -> bool:
    return type(value) is int and 0 < value < MAX_EXCHANGE_TIMESTAMP


def claim(path: pathlib.Path, account: dict[str, Any], plan: dict[str, Any]) -> str:
    uid = str(account.get("stuid") or "").strip()
    goods_id = str(plan.get("goods_id") or "").strip()
    active_time = plan.get("active_exchange_timestamp")
    active_time = active_time if is_positive_timestamp(active_time) else 0
    with storage.file_lock(path):
        records = _read(path)
        successes = []
        for item in records:
            if item.get("account_uid") != uid or item.get("goods_id") != goods_id:
                continue
            if item["status"] == "pending_review" or item.get("plan_sync_pending"):
                raise ValueError("该账号商品有执行中或待核对的请求，请先核对原订单")
            if item["status"] != "success":
                continue
            previous_time = item.get("active_exchange_timestamp")
            if active_time and is_positive_timestamp(previous_time) and previous_time == active_time:
                raise ValueError("该账号商品本场次已兑换成功，请核对订单")
            successes.append(item)
        if successes:
            latest = max(successes, key=lambda item: item["started_at"])
            if not active_time or not is_positive_timestamp(latest.get("active_exchange_timestamp")):
                if plan.get("_automatic"):
                    raise ValueError("已有成功记录且本场次待确认，请核对原订单后手动兑换")
                if plan.get("_repeat_operation_id") != latest["operation_id"]:
                    raise RepeatConfirmationRequired(latest)
        operation_id = uuid.uuid4().hex
        records.insert(0, {"operation_id": operation_id, "account_uid": uid,
                           "plan_id": str(plan.get("plan_id") or ""),
                           "plan_version": str(plan.get("plan_version") or ""),
                           "account_id": str(account.get("account_id") or ""),
                           "account_name": str(account.get("name") or "未命名账号"),
                           "goods_id": goods_id, "goods_name": str(plan.get("goods_name") or goods_id),
                           "exchange_at": plan.get("exchange_at"), "active_exchange_timestamp": active_time,
                           "status": "pending_review", "started_at": datetime.now().astimezone().isoformat(timespec="microseconds"),
                           "host": HOST, "pid": os.getpid()})
        _write(path, records)
        return operation_id


def finish(path: pathlib.Path, operation_id: str, status: str, *, message: str = "", attempt: int = 0) -> None:
    with storage.file_lock(path):
        records = _read(path)
        record = next(item for item in records if item["operation_id"] == operation_id)
        record.update(status=status, finished_at=now(), message=message, attempt=attempt)
        _write(path, records)


def resolve(path: pathlib.Path, operation_id: str, outcome: str) -> dict[str, Any]:
    if outcome not in {"success", "failed"}:
        raise ValueError("请明确选择已成功或确认未兑换")
    with storage.file_lock(path):
        records = _read(path)
        matches = [item for item in records if item["operation_id"] == operation_id]
        if len(matches) != 1:
            raise ValueError("待核对记录已变化，请刷新后重试")
        record = matches[0]
        if record.get("resolution") == "manual" and record["status"] == outcome:
            return dict(record)
        if record["status"] != "pending_review":
            raise ValueError("待核对记录已变化，请刷新后重试")
        if not record.get("finished_at") and (record.get("host") != HOST or _process_alive(int(record.get("pid") or 0))):
            raise ValueError("原请求仍在执行或由另一台主机持有，请等待执行结束后核对")
        matches[0].update(status=outcome, resolved_at=now(), resolution="manual",
                          plan_sync_pending=bool(record.get("plan_id")))
        _write(path, records)
        return dict(matches[0])


def mark_plan_synced(path: pathlib.Path, operation_id: str) -> None:
    with storage.file_lock(path):
        records = _read(path)
        record = next(item for item in records if item["operation_id"] == operation_id)
        record["plan_sync_pending"] = False
        _write(path, records)
