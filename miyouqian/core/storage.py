"""配置文件的互斥、原子替换和未完成提交恢复。"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import tempfile
import threading
import time
from contextlib import contextmanager


_thread_lock = threading.RLock()


@contextmanager
def file_lock(path: pathlib.Path):
    """同一配置的 Web、CLI 和恢复操作共用锁，进程结束由系统释放。"""
    lock_path = path.with_name(path.name + ".myq-lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as handle:
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            if os.name == "nt":
                import msvcrt

                deadline = time.monotonic() + 10
                while True:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("配置正在被其他进程使用，请稍后重试") from None
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _sync_directory(path: pathlib.Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_write(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".myq-tmp-", dir=path.parent)
    temporary = pathlib.Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def journal_path(config_path: pathlib.Path) -> pathlib.Path:
    return config_path.with_name(config_path.name + ".myq-journal")


def pending_path(credential_path: pathlib.Path) -> pathlib.Path:
    return credential_path.with_name(credential_path.name + ".myq-pending")


def check_pending(credential_path: pathlib.Path) -> None:
    if pending_path(credential_path).exists():
        raise OSError("凭证有未完成的配置提交，请先加载发起提交的配置以完成恢复")


def _finish(journal: pathlib.Path, pending: pathlib.Path) -> None:
    # pending 的移除为提交完成点。其后 journal 仅是可清理的旧备份。
    pending.unlink(missing_ok=True)
    try:
        journal.unlink(missing_ok=True)
    except OSError:
        pass  # 下次读取在持锁状态下清理；不能将已完成写入报告成失败。


def recover(config_path: pathlib.Path) -> None:
    """调用方持配置锁；未删除的日志表示上次提交尚未完成。"""
    journal = journal_path(config_path)
    if not journal.exists():
        return
    record = json.loads(journal.read_text(encoding="utf-8"))
    if record.get("config") != str(config_path.resolve()):
        raise ValueError("配置恢复记录与当前配置路径不符，请检查恢复文件")
    files = record.get("files")
    if not isinstance(files, list) or len(files) != 2:
        raise ValueError("配置恢复记录格式错误")
    credential_path = pathlib.Path(files[0]["path"])
    if not credential_path.is_absolute() or credential_path == config_path.resolve():
        raise ValueError("配置恢复记录格式错误")
    if files[1]["path"] != str(config_path.resolve()):
        raise ValueError("配置恢复记录缺少主配置")
    # 凭证可能被多个配置引用，读取与恢复也要遵守凭证文件锁。
    with file_lock(credential_path):
        pending = pending_path(credential_path)
        if not pending.exists() or pending.read_text(encoding="utf-8") != str(journal.resolve()):
            # 没有开始替换，或替换已完成。其他配置可能已经写入新值。
            journal.unlink()
            return
        for entry in files:
            target = pathlib.Path(entry["path"])
            if entry["previous"] is None:
                target.unlink(missing_ok=True)
                if target.parent.exists():
                    _sync_directory(target.parent)
            else:
                atomic_write(target, base64.b64decode(entry["previous"], validate=True))
        _finish(journal, pending)


def commit_pair(config_path: pathlib.Path, credential_path: pathlib.Path,
                config_data: bytes, credential_data: bytes) -> None:
    """调用方持配置锁。提交失败立即回滚，回滚失败则留日志供下次恢复。"""
    config_path = config_path.resolve()
    credential_path = credential_path.resolve()
    if config_path == credential_path:
        raise ValueError("配置文件与凭证文件不能使用同一路径")
    files = [(credential_path, credential_data), (config_path, config_data)]
    journal = journal_path(config_path)
    with file_lock(credential_path):
        check_pending(credential_path)
        record = {"config": str(config_path), "files": [
            {"path": str(path), "previous": base64.b64encode(path.read_bytes()).decode("ascii")
             if path.exists() else None}
            for path, _ in files
        ]}
        atomic_write(journal, json.dumps(record).encode("utf-8"))
        pending = pending_path(credential_path)
        atomic_write(pending, str(journal).encode("utf-8"))
        try:
            for path, data in files:
                atomic_write(path, data)
        except Exception:
            # 已持凭证锁，直接恢复以避免再次获取操作系统文件锁。
            for entry in record["files"]:
                target = pathlib.Path(entry["path"])
                if entry["previous"] is None:
                    target.unlink(missing_ok=True)
                else:
                    atomic_write(target, base64.b64decode(entry["previous"]))
            _finish(journal, pending)
            raise
        _finish(journal, pending)
