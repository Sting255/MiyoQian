"""运行结果白名单存储，跨进程合并并原子写入。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import socket
import uuid
from datetime import datetime
from typing import Any

from . import storage
from .config import account_key, resolve_storage_path

HISTORY_LIMIT = 60
HOST = socket.gethostname()
BBS_ACTIONS = ("sign", "read", "like", "share")


def history_path(config_path: str | pathlib.Path, config: dict[str, Any]) -> pathlib.Path:
    return resolve_storage_path(config_path, str(config.get("storage", {}).get("data_dir") or "data")) / "run_history.json"


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def account_binding(account: dict[str, Any]) -> str:
    uid = str(account.get("stuid") or "")
    identity = str(account.get("account_id") or "")
    return hashlib.sha256(f"{identity}:{uid}".encode()).hexdigest() if uid and identity else ""


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # 无此进程；权限不足时保留原状态。
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError("运行历史损坏，请保留文件并检查 run_history.json") from exc
    validate_records(data)
    return data


def validate_records(data: Any) -> None:
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("运行历史格式错误，请检查 run_history.json")
    for record in data:
        if (not all(isinstance(record.get(key), str) for key in ("run_id", "status", "started_at"))
                or not isinstance(record.get("accounts"), list)
                or not isinstance(record.get("scope", {}), dict)
                or not isinstance(record.get("deliveries", []), list)
                or any(not isinstance(delivery, dict) for delivery in record.get("deliveries", []))
                or any(not isinstance(account, dict) or not isinstance(account.get("tasks"), dict)
                       or not isinstance(account.get("games", []), list)
                       or any(not isinstance(game, dict) or not all(isinstance(game.get(field, ""), str)
                              for field in ("game", "role", "status", "reason", "suffix")) for game in account.get("games", []))
                       or not isinstance(account.get("status"), str) for account in record["accounts"])):
            raise ValueError("运行历史字段错误，请检查 run_history.json")
        for account in record["accounts"]:
            review = account.get("review")
            if review is not None and (
                not isinstance(review, dict) or not isinstance(review.get("checked_at"), str)
                or not isinstance(review.get("results"), list)
                or any(not isinstance(line, str) for line in review["results"])
            ):
                raise ValueError("运行历史的核对结果格式错误，请检查 run_history.json")


def _write(path: pathlib.Path, records: list[dict[str, Any]]) -> None:
    active = [record for record in records if record.get("status") == "running"]
    ended = sorted([record for record in records if record.get("status") != "running"],
                   key=lambda item: item["started_at"], reverse=True)[:HISTORY_LIMIT]
    records = sorted(active + ended, key=lambda item: item["started_at"], reverse=True)
    storage.atomic_write(path, (json.dumps(records, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def read_runs(path: pathlib.Path, limit: int = 20) -> list[dict[str, Any]]:
    with storage.file_lock(path):
        records = _read(path)
        changed = False
        for record in records:
            if (record.get("status") == "running" and record.get("host") == HOST
                    and not _process_alive(int(record.get("pid") or 0))):
                record.update(status="interrupted", finished_at="", reason="process_exit", recovered_at=now())
                for account in record.get("accounts", []):
                    if account["status"] in {"pending", "running"}:
                        account["status"] = "interrupted"
                    for task, status in account["tasks"].items():
                        if status == "running":
                            account["tasks"][task] = "interrupted"
                changed = True
        if changed:
            _write(path, records)
        # 进程信息仅用于本机恢复，不向浏览器返回。
        return [{key: copy.deepcopy(value) for key, value in record.items() if key not in {"pid", "host"}}
                for record in records[:max(1, min(limit, HISTORY_LIMIT))]]


def verification_holds(path: pathlib.Path, date: str) -> dict[str, set[tuple[str, str]]]:
    holds: dict[str, set[tuple[str, str]]] = {}
    for run in reversed(read_runs(path, HISTORY_LIMIT)):
        if run.get("business_date") != date:
            continue
        for item in run["accounts"]:
            binding = item.get("binding")
            if not binding:
                continue
            pending = holds.setdefault(binding, set())
            for game in item.get("games", []):
                target = (game.get("game", ""), game.get("role", ""))
                if game.get("reason") == "verification":
                    pending.add(target)
                elif game.get("status") == "success":
                    pending.discard(target)
            if item.get("bbs_verification") in BBS_ACTIONS:
                pending.add(("bbs", item["bbs_verification"]))
            elif item["tasks"].get("bbs") == "success":
                pending.difference_update(("bbs", action) for action in BBS_ACTIONS)
    return holds


def save_review(path: pathlib.Path, run_id: str, binding: str, results: list[str]) -> dict[str, Any]:
    with storage.file_lock(path):
        records = _read(path)
        today = datetime.now().date().isoformat()
        for record in records:
            if record["run_id"] != run_id or record.get("business_date") != today:
                continue
            for account in record["accounts"]:
                if binding and account.get("binding") == binding and account["status"] == "failed":
                    review = {"checked_at": now(), "results": results}
                    account["review"] = review
                    _write(path, records)
                    return review
    raise ValueError("核对目标已变化或已跨日，请刷新运行记录")


class RunRecord:
    def __init__(self, path: pathlib.Path, accounts: list[dict[str, Any]], source: str, scope: dict[str, Any]):
        self.path = path
        self.data = {
            "run_id": uuid.uuid4().hex, "source": source, "scope": scope,
            "business_date": datetime.now().date().isoformat(),
            "deliveries": [],
            "started_at": now(), "finished_at": "", "status": "running", "reason": "",
            "pid": os.getpid(), "host": HOST,
            "accounts": [{"key": account_key(index, account),
                          "account_id": str(account.get("account_id") or ""),
                          "binding": account_binding(account),
                          "name": str(account.get("name") or "未命名账号"),
                          "status": "pending", "reason": "", "tasks": {}}
                         for index, account in enumerate(accounts, start=1)],
        }
        self.save()

    def save(self) -> None:
        with storage.file_lock(self.path):
            records = _read(self.path)
            previous = next((item for item in records if item["run_id"] == self.data["run_id"]), None)
            if previous:
                reviews = {item["binding"]: item["review"] for item in previous["accounts"]
                           if item.get("binding") and item.get("review")}
                for account in self.data["accounts"]:
                    if account["binding"] in reviews:
                        account["review"] = reviews[account["binding"]]
            records = [item for item in records if item.get("run_id") != self.data["run_id"]]
            _write(self.path, [self.data, *records])

    def account(self, key: str, status: str, reason: str = "") -> None:
        target = next(item for item in self.data["accounts"] if item["key"] == key)
        target.update(status=status, reason=reason)
        self.save()

    def task(self, key: str, component: str, status: str, *, bbs_verification: str = "") -> None:
        target = next(item for item in self.data["accounts"] if item["key"] == key)
        target["tasks"][component] = status
        if bbs_verification in BBS_ACTIONS:
            target["bbs_verification"] = bbs_verification
        self.save()

    def game_outcomes(self, key: str, outcomes: list[dict[str, str]]) -> None:
        target = next(item for item in self.data["accounts"] if item["key"] == key)
        target["games"] = [{field: item[field] for field in ("game", "role", "suffix", "status", "reason") if field in item}
                           for item in outcomes]

    def deliveries(self, deliveries: list[dict[str, Any]], account_id: str = "") -> None:
        self.data["deliveries"].extend({**item, "account_id": account_id} for item in deliveries)
        self.save()

    def finish(self, status: str, reason: str = "") -> None:
        self.data.update(status=status, reason=reason, finished_at=now())
        for account in self.data["accounts"]:
            if account["status"] in {"pending", "running"}:
                account.update(status=status if status in {"stopped", "interrupted", "skipped"} else "not_run", reason=reason)
            for task, task_status in account["tasks"].items():
                if task_status == "running":
                    account["tasks"][task] = "interrupted"
        self.save()
