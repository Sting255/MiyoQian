"""本机通知事件及逐渠道回执。"""

from __future__ import annotations

import json
import os
import pathlib
import uuid
from typing import Any

from . import storage
from .run_history import HOST, _process_alive, now

FILENAME = "notification_history.json"
EVENT_LABELS = {"run": "整轮签到", "account": "单账号签到", "exchange": "商品兑换", "test": "渠道测试",
                "scheduler": "调度异常", "error": "任务异常", "resend": "摘要重发", "balance": "余额提醒"}


def validate_records(events: Any) -> None:
    if not isinstance(events, list):
        raise ValueError("通知历史格式错误")
    for event in events:
        if (not isinstance(event, dict) or not isinstance(event.get("deliveries"), list)
                or not all(isinstance(event.get(field), str) for field in ("event_id", "summary", "created_at"))
                or not isinstance(event.get("success"), bool)
                or not isinstance(event.get("pid"), int)
                or any(not isinstance(item, dict) or not isinstance(item.get("provider"), str)
                       or item.get("status") not in ("sending", "success", "failed", "unknown") for item in event["deliveries"])):
            raise ValueError("通知历史字段错误")


def _read(path: pathlib.Path, *, persist_recovery: bool = False) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events = json.loads(path.read_text(encoding="utf-8"))
    validate_records(events)
    changed = False
    for event in events:
        if event.get("host") == HOST and any(item["status"] == "sending" for item in event["deliveries"]):
            if not _process_alive(event["pid"]):
                for item in event["deliveries"]:
                    if item["status"] == "sending":
                        item.update(status="unknown", reason="process_exit")
                        changed = True
    if changed and persist_recovery:
        _save(path, events)
    return events


def _save(path: pathlib.Path, events: list[dict[str, Any]]) -> None:
    kept = [event for index, event in enumerate(events) if index < 100
            or any(item["status"] == "sending" for item in event["deliveries"])]
    storage.atomic_write(path, (json.dumps(kept, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def recent(path: pathlib.Path) -> list[dict[str, Any]]:
    with storage.file_lock(path):
        return [{key: value for key, value in event.items() if key not in {"pid", "host"}}
                for event in _read(path, persist_recovery=True)]


def begin(path: pathlib.Path, providers: list[str], kind: str, reference: str, success: bool,
          parent: str = "") -> dict[str, Any]:
    created = now()
    event_id = uuid.uuid4().hex
    label = EVENT_LABELS[kind]
    summary = f"{label} · {created} · {'成功' if success else '未完成'}"
    if kind == "test":
        summary = f"{label} · {created}"
    if reference:
        summary += f" · 编号 {reference[:8]}"
    with storage.file_lock(path):
        events = _read(path)
        if parent:
            original = next((event for event in events if event["event_id"] == parent), None)
            if not original or original.get("parent") or len(providers) != 1:
                raise ValueError("原通知不存在，请刷新记录")
            matches = [item for item in original["deliveries"] if item["provider"] == providers[0]]
            if len(matches) != 1 or matches[0]["status"] != "failed" or matches[0].get("resent_by"):
                raise ValueError("只能重发尚未处理的明确失败通知")
            matches[0]["resent_by"] = event_id
            summary = original["summary"]
            success = original["success"]
        event = {"event_id": event_id, "kind": kind, "reference": reference, "parent": parent,
                 "summary": summary, "created_at": created, "success": success, "host": HOST, "pid": os.getpid(),
                 "deliveries": [{"provider": provider, "status": "sending"} for provider in providers]}
        _save(path, [event, *events])
        return event


def finish(path: pathlib.Path, event_id: str, index: int, delivery: dict[str, str]) -> None:
    with storage.file_lock(path):
        events = _read(path)
        event = next((item for item in events if item["event_id"] == event_id), None)
        if not event or not 0 <= index < len(event["deliveries"]):
            raise ValueError("通知事件已变化")
        event["deliveries"][index] = delivery
        _save(path, events)
