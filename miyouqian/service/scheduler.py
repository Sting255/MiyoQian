# -*- coding: utf-8 -*-
"""每日随机波动调度器。"""

from __future__ import annotations

import json
import pathlib
import random
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

from ..core import notification_history
from ..core.config import account_key
from ..core.storage import atomic_write, file_lock
from .notifier import send_push


LogFn = Callable[[str], None]
RunFn = Callable[[threading.Event], list[str]]

# 每个账号每天最多试几次。到了上限就不再因为它触发补跑：死 cookie 的账号否则
# 每次重启都会刷一遍验证码，越刷越像机器人。
MAX_ACCOUNT_ATTEMPTS = 2

# 调度线程里的异常会每 30 秒重试一次。这类错误只在日志里出现时用户永远看不到，
# 所以推送出去；但同一条错误 30 分钟内最多推一次，避免把手机刷屏。
ERROR_PUSH_INTERVAL_SECONDS = 30 * 60


class DailyScheduler:
    def __init__(
        self,
        config: dict[str, Any],
        run_fn: RunFn,
        log_fn: LogFn,
        state_path: pathlib.Path | None = None,
    ) -> None:
        self.config = config
        self.run_fn = run_fn
        self.log = log_fn
        self._stop = threading.Event()
        self._wake = threading.Event()
        # 传给 run_fn 的中断信号：账号间等待、IP 等待、任务之间都会检查它
        self._stop_run = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._run_changed = threading.Condition(self._lock)
        self._running = False
        self._scoped_running = False
        self.run_source = "scheduled"
        self._next_run: datetime | None = None
        self._waiting_jitter = False
        self._heartbeat: datetime | None = None
        self._state_write_error = False
        # 执行状态落盘，重启后「上次执行」不再是空的（见 _load_state）
        self._state_path = state_path
        self._state: dict[str, Any] = self._load_state()
        # 没跑成的那轮不写 finished_at，若只认 finished_at，界面会一直停在最后一次全成功的日子
        self._last_run = max(
            (
                t if t.tzinfo is None else t.astimezone().replace(tzinfo=None)
                for t in (self._parse_state_time(self._state.get(name)) for name in ("started_at", "finished_at"))
                if t
            ),
            default=None,
        )
        self._last_error = ""
        # 本次执行是否「启动补跑」，以及补跑要跳过的账号（在 run_now 里按当时的状态文件快照）
        self._resume = False
        self._resume_skip: set[str] = set()
        # 本轮没跑成的账号（业务失败 / 崩溃 / IP 门禁 / 重试上限），据此判定当天未完成
        self._unfinished_this_run: set[str] = set()
        self._schedule_signature = self._make_schedule_signature(self._schedule_config())
        self._log_next_run_on_recompute = False
        # 最近一次推出去的调度错误（消息 + monotonic 时间），用于节流
        self._last_error_notice: tuple[str, float] = ("", 0.0)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="miyouqian-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._run_changed:
            self._wake.set()
            self._run_changed.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def reload(self, config: dict[str, Any]) -> None:
        with self._lock:
            old_signature = self._schedule_signature
            self.config = config
            new_signature = self._make_schedule_signature(self._schedule_config())
            self._schedule_signature = new_signature
            if new_signature != old_signature:
                self._next_run = None
                self._waiting_jitter = False
                self._log_next_run_on_recompute = new_signature[1] != old_signature[1]
                self._wake.set()
                self._run_changed.notify_all()

    def run_now(self, resume: bool = False, run_fn: RunFn | None = None) -> bool:
        with self._lock:
            if self._running:
                return False
            if resume and self._legacy_progress_pending():
                return False
            self._running = True
            self._scoped_running = run_fn is not None
            self.run_source = "resume" if resume else "manual"
            # resume=True：服务启动补跑，跳过今天已落盘的账号；
            # resume=False：手动「立即执行」按整轮跑，不跳过任何账号。
            today = datetime.now().date().isoformat()
            done = self._state.get("accounts_done") if self._state.get("date") == today else None
            self._resume = bool(resume)
            self._resume_skip = {str(name) for name in done or [] if name} if resume else set()
            self._stop_run.clear()
        target = self._run_once if run_fn is None else lambda: self._run_scoped(run_fn)
        try:
            threading.Thread(target=target, name="miyouqian-manual-run", daemon=True).start()
        except Exception:
            with self._lock:
                self._running = False
                self._scoped_running = False
                self._run_changed.notify_all()
                self._resume = False
                self._resume_skip = set()
                self._stop_run.clear()
            raise
        return True

    def _run_scoped(self, run_fn: RunFn) -> None:
        """单账号执行共用运行占用，终态只写历史，避免结束整日调度。"""
        try:
            run_fn(self._stop_run)
            with self._lock:
                self._last_error = ""
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            self.log(f"单账号执行失败: {exc}")
        finally:
            with self._lock:
                self._running = False
                self._scoped_running = False
                self._run_changed.notify_all()
                self._resume = False
                self._resume_skip = set()
                self._stop_run.clear()

    def resume_skip_accounts(self) -> set[str]:
        """本次补跑跳过已完成及达到当天重试上限的账号。"""
        with self._lock:
            return set(self._resume_skip) | self._exhausted_accounts() if self._resume else set()

    def resume_exhausted_accounts(self) -> set[str]:
        """补跑中因重试上限跳过的账号；它们仍未完成，不能写入 accounts_done。"""
        with self._lock:
            return self._exhausted_accounts() if self._resume else set()

    def mark_account_done(self, name: str) -> None:
        """记下一个账号已完成。name 是 runner 给的稳定账号进度键。

        只累加今天的进度，写盘失败不影响签到；键对不上最多导致重跑，不会误跳过。
        """
        name = str(name or "").strip()
        if not name or self._state.get("date") != datetime.now().date().isoformat():
            return
        done = list(self._state.get("accounts_done") or [])
        if name in done:
            return
        done.append(name)
        self._save_state(accounts_done=done)

    def mark_account_unfinished(self, name: str) -> None:
        """账号没有实际执行：保留未完成状态，不消耗当天重试次数。"""
        key = str(name or "").strip()
        if key and self._state.get("date") == datetime.now().date().isoformat():
            self._unfinished_this_run.add(key)

    def mark_account_failed(self, name: str) -> None:
        """记一次失败尝试（业务失败或崩溃），本轮因此不算跑完。

        次数落盘：同一账号当天到 MAX_ACCOUNT_ATTEMPTS 就不再触发补跑。
        """
        key = str(name or "").strip()
        if not key or self._state.get("date") != datetime.now().date().isoformat():
            return
        attempts = dict(self._state.get("accounts_attempts") or {})
        attempts[key] = self._attempts_of(attempts, key) + 1
        self.mark_account_unfinished(key)
        self._save_state(accounts_attempts=attempts)

    def stop_run(self) -> bool:
        """请求中断正在执行的任务。返回 False 表示当前没有任务在跑。"""
        with self._lock:
            if not self._running:
                return False
            self._stop_run.set()
        return True

    def status(self) -> dict[str, Any]:
        with self._lock:
            schedule = self._schedule_config()
            window_end = self._next_run
            if window_end and not self._waiting_jitter:
                window_end += timedelta(minutes=int(schedule.get("jitter_minutes", 45) or 0))
            return {
                "enabled": bool(schedule.get("enable", True)),
                "thread_alive": bool(self._thread and self._thread.is_alive()),
                "heartbeat": self._heartbeat.isoformat(timespec="seconds") if self._heartbeat else "",
                "state_write_error": self._state_write_error,
                "timezone": datetime.now().astimezone().strftime("UTC%z"),
                "window_end": window_end.isoformat(timespec="seconds") if window_end else "",
                "waiting_jitter": self._waiting_jitter,
                "running": self._running,
                "stopping": self._stop_run.is_set() and self._running,
                "next_run": self._next_run.isoformat(timespec="seconds") if self._next_run else "",
                "last_run": self._last_run.isoformat(timespec="seconds") if self._last_run else "",
                "last_error": self._last_error,
                "migration_notice": ("旧版执行进度缺少稳定账号身份，今天的自动补跑已暂停；核对后可手动执行。"
                                     if self._legacy_progress_pending() else ""),
                "schedule": dict(schedule),
            }

    def _notify_error(self, message: str) -> None:
        """把调度线程里的异常推给用户（节流 + 绝不影响调度本身）。

        这些错误以前只写日志：开了「仅在出错时推送」之后，用户会完全收不到
        调度坏掉、补跑判断失败这类真正需要处理的问题。
        """
        now = time.monotonic()
        last_message, last_at = self._last_error_notice
        if message == last_message and now - last_at < ERROR_PUSH_INTERVAL_SECONDS:
            return
        self._last_error_notice = (message, now)
        try:
            history = self._state_path.with_name(notification_history.FILENAME) if self._state_path else None
            send_push(self.config, "❌ 米游签调度异常", message, success=False, history=history, kind="scheduler")
        except Exception:
            # 推送失败不能把调度线程弄死
            pass

    def _loop(self) -> None:
        try:
            if self._schedule_config().get("run_on_start", False):
                self.run_now()
            elif self._should_catch_up():
                # 今天已经到点却还没跑完：电脑当时关着，或者跑到一半被注销 / 重启打断
                # （账号间隔要等 1~2 小时，这段窗口里注销一次就会丢掉后面的账号）。
                # 这里补一次，并且只要当天没跑完，下次启动还会继续补 —— 直到跑完为止。
                self.log("检测到今天的自动执行还没完成，服务启动时补跑一次")
                self.run_now(resume=True)
        except Exception as exc:
            # 状态文件被改坏之类的意外绝不能让调度线程死掉：线程一死自动签到
            # 就永远不再触发，而网页上还显示着「已启用」。
            with self._lock:
                self._last_error = f"启动补跑判断失败: {exc}"
            self.log(f"启动补跑判断失败，本次不补跑: {exc}")
            self._notify_error(f"启动补跑判断失败: {exc}")
        while not self._stop.is_set():
            try:
                self._loop_once()
            except Exception as exc:
                # 配置写错（比如 schedule.time 不是 HH:MM）绝不能把调度线程弄死：
                # 线程一死自动签到就永远不再触发，而网页上还显示着「已启用」。
                # 这里记进 last_error（网页会显示）并 30 秒后重试。
                with self._lock:
                    self._last_error = f"调度异常: {exc}"
                self.log(f"调度异常，30 秒后重试: {exc}")
                self._notify_error(f"调度异常: {exc}")
                self._stop.wait(timeout=30)

    def _loop_once(self) -> None:
        notice = ""
        log_change = False
        with self._lock:
            self._heartbeat = datetime.now().astimezone()
            self._wake.clear()
            if self._stop.is_set():
                return
            schedule = self._schedule_config()
            if not schedule.get("enable", True):
                self._next_run = None
            elif self._next_run is None or self._next_run <= datetime.now() - timedelta(minutes=5):
                log_change = self._log_next_run_on_recompute
                self._log_next_run_on_recompute = False
                self._next_run = self._compute_next_base_run(schedule)
            next_run = self._next_run
        if next_run is None:
            self._wake.wait(timeout=30)
            return
        if log_change:
            self.log(f"下次自动执行时间: {next_run:%Y-%m-%d %H:%M:%S}")
        wait_seconds = max((next_run - datetime.now()).total_seconds(), 0)
        if self._wake.wait(timeout=min(wait_seconds, 60)):
            return
        if datetime.now() < next_run:
            return
        with self._lock:
            if self._wake.is_set():
                return
            if self._running and not self._scoped_running:
                notice = self._defer_to_tomorrow(schedule, "上一次任务还在跑")
            else:
                due_run = self._next_run
        if notice:
            self.log(notice)
            return
        try:
            if not self._wait_jitter(schedule, due_run):
                return
        finally:
            with self._lock:
                self._waiting_jitter = False
        # 随机延后窗口最长可达 jitter_minutes（默认 45 分钟）：期间用户完全可能
        # 关掉自动执行或改了时间，所以这里必须重新确认一次再跑。
        if not self._schedule_config().get("enable", True):
            with self._lock:
                self._next_run = None
            self.log("自动执行已在随机延后期间被关闭，本次不再执行")
            return
        with self._run_changed:
            while self._scoped_running and not self._wake.is_set() and not self._stop.is_set():
                self._heartbeat = datetime.now().astimezone()
                self._run_changed.wait(timeout=60)
            if self._wake.is_set() or self._stop.is_set():
                return
            if self._running:
                notice = self._defer_to_tomorrow(schedule, "上一次任务还在跑")
            elif self._last_run and due_run and self._last_run >= due_run:
                notice = self._defer_to_tomorrow(schedule, "本次已经在手动执行里跑过了")
            else:
                self._running = True
                self.run_source = "scheduled"
                self._next_run = None
        if notice:
            self.log(notice)
            return
        self._run_once()
        with self._lock:
            if not self._wake.is_set():
                earliest = due_run + timedelta(days=1)
                self._next_run = self._compute_next_base_run(self._schedule_config(), earliest=earliest)

    def _defer_to_tomorrow(self, schedule: dict[str, Any], reason: str) -> str:
        """把当天的自动执行顺延到明天，返回要写进日志的一句话。

        必须在持锁时调用，并且**不要在这里打日志**：`WebApp.set_config()` 是
        「持自己的锁 → 调 scheduler.reload() 拿调度锁」，调度器这边如果反着来
        （持调度锁 → 调 self.log 拿 WebApp 锁）就会 ABBA 死锁。
        """
        self._next_run = self._compute_next_base_run(schedule, tomorrow=True)
        target = self._next_run.strftime("%Y-%m-%d %H:%M:%S") if self._next_run else "未知"
        return f"今天的自动执行已跳过（{reason}），下次: {target}"

    def _run_once(self) -> None:
        self.log("开始执行签到任务")
        self._unfinished_this_run = set()
        self._state_started()
        if self._resume:
            self._unfinished_this_run.update(self._exhausted_accounts())
        ok = False
        try:
            for line in self.run_fn(self._stop_run):
                self.log(line)
            with self._lock:
                self._last_run = datetime.now()
                self._last_error = ""
            if self._stop_run.is_set():
                # 用户主动停止：算「今天了结」，下次启动不再自动补跑
                ok = True
                self.log("签到任务因停止请求而结束")
            elif self._unfinished_this_run:
                # 是否启动补跑由 catch_up 和重试上限决定，这里只保留真实完成状态。
                self.log("签到任务完成，但有账号没签成，已保留未完成状态")
            else:
                ok = True
                self.log("签到任务执行完成")
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            self.log(f"签到任务失败: {exc}")
        finally:
            try:
                self._state_finished(ok)
            finally:
                with self._lock:
                    self._running = False
                    # 终态落盘完成后才允许新一轮启动。
                    self._resume = False
                    self._resume_skip = set()
                    self._stop_run.clear()

    # ------------------------------------------------------------------
    # 每日执行状态（落盘，重启不丢）
    #
    # 为什么需要：以前 last_run 只在内存里，服务一重启就变空，网页上显示成
    # 「上次执行：无」，看起来像从来没自动跑过；而真正被打断的那次（比如账号
    # 间隔等待期间注销了 Windows）也没人知道还差哪个账号没跑。
    # ------------------------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        path = self._state_path
        if not path:
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, **changes: Any) -> None:
        """更新并落盘执行状态。写失败只记一条日志，绝不影响签到本身。"""
        if not self._state_path:
            return
        state = dict(self._state)
        state.update(changes)
        self._state = state
        try:
            with file_lock(self._state_path):
                atomic_write(self._state_path, (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            self._state_write_error = False
        except OSError as exc:
            self._state_write_error = True
            try:
                self.log(f"写入执行状态失败（不影响签到）: {exc}")
            except Exception:
                pass

    @staticmethod
    def _parse_state_time(value: Any) -> datetime | None:
        try:
            return datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None

    def _state_started(self) -> None:
        now = datetime.now()
        today = now.date().isoformat()
        # 新的一天从零开始；补跑时保留已有进度，否则第二次被打断又得从第一个账号重来
        same_day = self._state.get("date") == today
        done = list(self._resume_skip) if same_day else []
        attempts = dict(self._state.get("accounts_attempts") or {}) if same_day else {}
        if not self._resume and any(account.get("account_id") for account in self.config.get("accounts") or []):
            attempts = {key: value for key, value in attempts.items() if str(key).startswith("id:")}
        self._save_state(
            date=today,
            started_at=now.isoformat(timespec="seconds"),
            finished=False,
            # 不清掉的话，运行中的文件会显示上一轮的完成时间（今天 11:12 就是这样）
            finished_at=None,
            accounts_done=done,
            accounts_attempts=attempts,
        )

    def _state_finished(self, ok: bool) -> None:
        changes: dict[str, Any] = {"finished": bool(ok)}
        # 没跑成的那轮不能留下完成时间：界面上会和本轮 started_at 自相矛盾
        changes["finished_at"] = datetime.now().isoformat(timespec="seconds") if ok else None
        self._save_state(**changes)

    def _should_catch_up(self) -> bool:
        """启动时判断要不要补跑今天这次。"""
        if self._legacy_progress_pending():
            return False
        schedule = self._schedule_config()
        if not schedule.get("enable", True) or not schedule.get("catch_up", False):
            return False
        today = datetime.now().date().isoformat()
        if self._state.get("date") == today and self._state.get("finished"):
            return False  # 今天已经完整跑完
        try:
            hour, minute = parse_time(str(schedule.get("time", "09:00")))
        except ValueError:
            return False
        now = datetime.now()
        due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return now >= due and not self._attempts_exhausted()

    def _attempts_exhausted(self) -> bool:
        """剩下的账号都试满上限了：今天不再补跑。

        没有这层限制，一个死 cookie 账号会让每次重启都刷一遍验证码/登录。
        """
        if self._state.get("date") != datetime.now().date().isoformat():
            return False
        attempts = self._state.get("accounts_attempts") or {}
        done = set(self._state.get("accounts_done") or [])
        remaining = [
            account_key(index, account)
            for index, account in enumerate(self.config.get("accounts") or [], start=1)
        ]
        remaining = [key for key in remaining if key not in done]
        return bool(remaining) and all(
            self._attempts_of(attempts, key) >= MAX_ACCOUNT_ATTEMPTS for key in remaining
        )

    def _exhausted_accounts(self) -> set[str]:
        """今天尚未完成、但自动重试次数已用满的账号。"""
        if self._state.get("date") != datetime.now().date().isoformat():
            return set()
        attempts = self._state.get("accounts_attempts") or {}
        done = set(self._state.get("accounts_done") or [])
        keys = {
            account_key(index, account)
            for index, account in enumerate(self.config.get("accounts") or [], start=1)
        }
        return {
            key for key in keys - done
            if self._attempts_of(attempts, key) >= MAX_ACCOUNT_ATTEMPTS
        }

    @staticmethod
    def _attempts_of(attempts: dict[str, Any], key: str) -> int:
        """读出某个键的尝试次数。坏值当「已试满」：状态文件被手改坏不能把调度线程弄死。"""
        try:
            return int(attempts.get(key) or 0)
        except (TypeError, ValueError):
            return MAX_ACCOUNT_ATTEMPTS

    def _legacy_progress_pending(self) -> bool:
        if self._state.get("date") != datetime.now().date().isoformat():
            return False
        if not any(account.get("account_id") for account in self.config.get("accounts") or []):
            return False
        keys = list(self._state.get("accounts_done") or []) + list(self._state.get("accounts_attempts") or {})
        return any(not str(key).startswith("id:") for key in keys)

    def _schedule_config(self) -> dict[str, Any]:
        schedule = self.config.get("schedule", {})
        return schedule if isinstance(schedule, dict) else {}

    def _compute_next_base_run(
        self,
        schedule: dict[str, Any],
        tomorrow: bool = False,
        *,
        earliest: datetime | None = None,
    ) -> datetime:
        hour, minute = parse_time(str(schedule.get("time", "09:00")))
        now = datetime.now()
        base_day = max(now.date(), earliest.date()) if earliest else now.date()
        if tomorrow:
            base_day = base_day + timedelta(days=1)
        target = datetime.combine(base_day, datetime.min.time()).replace(hour=hour, minute=minute)
        if target <= now:
            target += timedelta(days=1)
        return target

    def _wait_jitter(self, schedule: dict[str, Any], due_run: datetime | None) -> bool:
        jitter = max(int(schedule.get("jitter_minutes", 45) or 0), 0)
        if not jitter:
            return True
        delay_seconds = random.randint(0, jitter * 60)
        if delay_seconds <= 0:
            return True
        if due_run:
            delay_min_str = f"{delay_seconds // 60}分{delay_seconds % 60}秒" if delay_seconds >= 60 else f"{delay_seconds}秒"
            self.log(f"已到自动执行时间 {due_run.strftime('%Y-%m-%d %H:%M:%S')}，随机延后 {delay_min_str} 后执行")
        with self._lock:
            if self._wake.is_set():
                return False
            self._waiting_jitter = True
            self._next_run = datetime.now() + timedelta(seconds=delay_seconds)
        return not self._wake.wait(timeout=delay_seconds)

    def _make_schedule_signature(self, schedule: dict[str, Any]) -> tuple[Any, ...]:
        return (
            bool(schedule.get("enable", True)),
            str(schedule.get("time", "09:00")),
            schedule.get("jitter_minutes", 45),
        )


def parse_time(value: str) -> tuple[int, int]:
    parts = value.strip().split(":", 1)
    if len(parts) != 2:
        raise ValueError("schedule.time 必须是 HH:MM 格式")
    hour = int(parts[0])
    minute = int(parts[1])
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("schedule.time 超出范围")
    return hour, minute
