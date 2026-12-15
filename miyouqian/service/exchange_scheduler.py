# -*- coding: utf-8 -*-
"""商品兑换计划调度器。"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import httpx

from .. import constants as c
from .ip_guard import mainland_ok_now

LogFn = Callable[[str], None]
RunPlanFn = Callable[[str, str, str], Any]

PRECISE_WAIT_SECONDS = 180
CHECK_INTERVAL_SECONDS = 0.1


class ExchangeScheduler:
    def __init__(self, config: dict[str, Any], run_plan_fn: RunPlanFn, log_fn: LogFn) -> None:
        self.config = config
        self.run_plan_fn = run_plan_fn
        self.log = log_fn
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._workers: dict[str, PlanWorker] = {}
        self._skipped: dict[str, str] = {}
        self._running_plans: set[str] = set()
        self._progress: dict[str, dict[str, Any]] = {}
        self._last_error = ""

    def start(self) -> None:
        self._stop.clear()
        self._rebuild_workers()

    def stop(self) -> None:
        self._stop.set()
        self._stop_workers()

    def reload(self, config: dict[str, Any]) -> None:
        self.config = config
        if not self._stop.is_set():
            self._rebuild_workers()

    def status(self) -> dict[str, Any]:
        with self._lock:
            indices = {str(plan.get("plan_id")): i for i, plan in enumerate(self._shop_config().get("plans") or [])}
            running_ids = sorted(self._running_plans)
            running_plans = sorted(indices[pid] for pid in running_ids if pid in indices)
            running_progress = {str(indices[pid]): dict(v) for pid, v in self._progress.items() if pid in indices}
            progress_by_id = {pid: dict(value) for pid, value in self._progress.items()}
            skipped = dict(self._skipped)
            last_error = self._last_error
            worker_count = len(self._workers)
        next_plan = self._next_plan()
        return {
            "enabled": bool(self._shop_config().get("enable", False)),
            "running_plans": running_plans,
            "running_plan_ids": running_ids,
            "running_count": len(running_ids),
            "running_progress": running_progress,
            "progress_by_id": progress_by_id,
            "skipped": skipped,
            "worker_count": worker_count,
            "next_run": format_ts(next_plan[1]) if next_plan else "",
            "next_plan": next_plan[0] if next_plan else None,
            "last_error": last_error,
        }

    def begin_plan(self, plan_id: str, plan: dict[str, Any]) -> None:
        with self._lock:
            self._running_plans.add(plan_id)
            self._progress[plan_id] = {
                "goods_name": str(plan.get("goods_name") or plan.get("goods_id") or "未知商品"),
                "account": str(plan.get("account") or ""),
                "attempt": 0, "message": "准备兑换",
                "started_at": datetime.now().isoformat(timespec="seconds"),
            }

    def update_progress(self, plan_id: str, *, attempt: int | None = None, message: str | None) -> None:
        """更新某条兑换计划的实时进度（并发安全，供 Web 层在重试过程中回调）。"""
        with self._lock:
            entry = self._progress.get(plan_id)
            if entry is None:
                return
            if attempt is not None:
                entry["attempt"] = attempt
            if message is not None:
                entry["message"] = message

    def clear_progress(self, plan_id: str) -> None:
        """清除某条计划的实时进度，使前端回落到最终结果展示。"""
        with self._lock:
            self._progress.pop(plan_id, None)
            self._running_plans.discard(plan_id)

    def _rebuild_workers(self) -> None:
        if self._stop.is_set():
            return
        shop = self._shop_config()
        # 按账号 UID + 商品 + 开抢时间去重，只执行首条启用的自动计划。
        # 不同账号的同商品同时间计划各自执行。
        for key in self.duplicate_worker_keys(shop.get("plans") or []):
            self.log(
                f"⚠️ 兑换计划冲突：同一账号有多个计划的商品 + 开抢时间完全相同（{key}），"
                "只会执行排在最前面的那条，请把时间错开"
            )
        with self._lock:
            if self._stop.is_set():
                return
            now = time.time()
            scheduled = self._scheduled_plans(self._shop_config())
            self._skipped = {key: reason for key, reason in self._skipped.items() if key in scheduled}
            desired = {key: entry for key, entry in scheduled.items()
                       if key not in self._skipped and (entry[2] > now or key in self._workers)}
            for key in self._workers.keys() - desired.keys():
                self._workers.pop(key).stop()
            started = 0
            for key, (index, plan, exchange_at) in desired.items():
                if key in self._workers:
                    self._workers[key].update(index, plan)
                    continue
                worker = PlanWorker(index, plan, exchange_at, key, self._run_worker_plan, self.log,
                                    ip_check=self._ip_check, on_exit=self._finish_worker)
                self._workers[key] = worker
                try:
                    worker.start()
                except Exception:
                    self._workers.pop(key)
                    raise
                started += 1
        if started:
            self.log(f"已启动 {started} 个商品兑换计划线程")

    def _finish_worker(self, worker: PlanWorker, reason: str) -> None:
        with self._lock:
            key = worker.attempt_key
            if self._workers.get(key) is worker:
                del self._workers[key]
                if reason:
                    self._skipped[key] = reason

    def _stop_workers(self) -> None:
        """方法现仅用于整体 stop()"""
        with self._lock:
            workers = list(self._workers.values())
            self._workers = {}
        current_thread = threading.current_thread()
        for worker in workers:
            worker.stop()
        for worker in workers:
            if worker.is_current_thread(current_thread):
                continue
            worker.join(timeout=1)

    def _run_worker_plan(self, plan_id: str, occurrence: str, version: str) -> str:
        try:
            self.run_plan_fn(plan_id, occurrence, version)
            with self._lock:
                self._last_error = ""
            return ""
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            self.log(f"商品兑换计划 {plan_id} 执行失败: {exc}")
            return str(exc)

    def _next_plan(self) -> tuple[int, int] | None:
        with self._lock:
            now = time.time()
            scheduled = self._scheduled_plans(self._shop_config())
            candidates = [(index, exchange_at) for key, (index, _, exchange_at) in scheduled.items()
                          if key not in self._skipped and (exchange_at > now or key in self._workers)]
        return min(candidates, key=lambda item: item[1], default=None)

    def _scheduled_plans(self, shop: dict[str, Any]) -> dict[str, tuple[int, dict, int]]:
        scheduled = {}
        if not shop.get("enable", False):
            return scheduled
        seen_occurrences = set()
        for index, plan in enumerate(shop.get("plans") or []):
            if not isinstance(plan, dict):
                continue
            exchange_at = parse_ts(plan.get("exchange_at"))
            if (not plan.get("plan_id") or not plan.get("account_uid") or
                    not plan.get("enable", True) or not plan.get("auto", True) or exchange_at <= 0):
                continue
            occurrence = self._worker_key(plan, exchange_at)
            if occurrence in seen_occurrences:
                continue
            seen_occurrences.add(occurrence)
            attempt_key = self._attempt_key(plan, exchange_at)
            if str(plan.get("last_attempt_key") or "") == attempt_key:
                continue
            scheduled[f"{plan['plan_id']}:{plan.get('plan_version', '')}"] = (index, plan, exchange_at)
        return scheduled

    def _shop_config(self) -> dict[str, Any]:
        shop = self.config.get("shop_exchange", {})
        return shop if isinstance(shop, dict) else {}

    @staticmethod
    def _attempt_key(plan: dict[str, Any], exchange_at: int) -> str:
        """写进计划的 `last_attempt_key`，格式必须保持兼容（已保存的计划里存的就是它）。"""
        return f"{plan.get('goods_id', '')}:{exchange_at}"

    @staticmethod
    def _worker_key(plan: dict[str, Any], exchange_at: int) -> str:
        """自动计划去重键：账号 UID + 商品 + 时间。

        线程实例本身用计划 ID/版本管理；此键保证不同账号可独立执行。
        `last_attempt_key` 保留不带账号的旧格式，只记录该计划已尝试的场次。
        """
        return f"{plan.get('account_uid', '')}:{ExchangeScheduler._attempt_key(plan, exchange_at)}"

    @staticmethod
    def duplicate_worker_keys(plans: list[Any]) -> list[str]:
        """找出场次重复的计划（同一账号 + 同一商品 + 同一开抢时间）。"""
        counts: dict[str, int] = {}
        for plan in plans:
            if not isinstance(plan, dict):
                continue
            key = ExchangeScheduler._worker_key(plan, parse_ts(plan.get("exchange_at")))
            counts[key] = counts.get(key, 0) + 1
        return sorted(key for key, count in counts.items() if count > 1)

    def _ip_check(self) -> bool | None:
        """抢购前的出口 IP 判断（非阻塞）：False 就不发这次请求。"""
        return mainland_ok_now(self.config)


class PlanWorker:
    def __init__(
        self,
        index: int,
        plan: dict[str, Any],
        exchange_at: int,
        attempt_key: str,
        run_fn: RunPlanFn,
        log_fn: LogFn,
        ip_check: Callable[[], bool | None] | None = None,
        on_exit: Callable[[PlanWorker, str], None] | None = None,
    ) -> None:
        self.index = index
        self.plan = plan
        self.exchange_at = exchange_at
        self.attempt_key = attempt_key
        self.run_fn = run_fn
        self.log = log_fn
        self.ip_check = ip_check
        self.on_exit = on_exit
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"miyouqian-exchange-plan-{index + 1}",
            daemon=True,
        )

    def update(self, index: int, plan: dict[str, Any]) -> None:
        """配置重排/编辑后同步计划下标与最新快照（由 reload 调用）。

        线程是长活的（可能要等几小时才到点），所以不能靠「启动时那个下标」办事：
        用户在网页上删掉或调整计划顺序后，旧下标会指向**另一个计划**。
        """
        self.index = index
        self.plan = plan

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def is_current_thread(self, thread: threading.Thread) -> bool:
        return self._thread is thread

    def _run(self) -> None:
        reason = ""
        try:
            reason = self._loop()
        except Exception as exc:
            reason = str(exc)
            self.log(f"商品兑换计划线程异常: {exc}")
        finally:
            if self.on_exit:
                self.on_exit(self, reason)

    def _loop(self) -> str:
        goods_name = self.plan.get("goods_name") or self.plan.get("goods_id") or f"计划 {self.index + 1}"
        target_text = format_ts(self.exchange_at)
        time_offset = sync_server_time_offset(self.log)
        now = lambda: time.time() + time_offset
        prewarm_at = max(self.exchange_at - PRECISE_WAIT_SECONDS, 0)
        self.log(f"商品兑换计划线程已创建: {goods_name}，目标时间 {target_text}")
        if not wait_until(prewarm_at, self._stop, now):
            return ""
        if self.ip_check is not None and self.ip_check() is False:
            reason = "出口 IP 检查未通过，本次跳过"
            self.log(f"{reason}: {goods_name}")
            return reason
        time_offset = sync_server_time_offset(self.log)
        now = lambda: time.time() + time_offset
        self.log(f"商品兑换计划进入精确等待: {goods_name}，校准目标时间 {target_text}")
        while not self._stop.is_set():
            if now() >= self.exchange_at:
                # 只传稳定身份和本次场次，Web 层必须在锁内再次验证。
                self.log(f"商品兑换计划到点触发: {goods_name}")
                plan = self.plan
                result = self.run_fn(str(plan.get("plan_id") or ""),
                                     ExchangeScheduler._attempt_key(plan, self.exchange_at),
                                     str(plan.get("plan_version") or ""))
                return result if isinstance(result, str) else ""
            self._stop.wait(CHECK_INTERVAL_SECONDS)
        return ""


def wait_until(target_ts: int, stop_event: threading.Event, now_fn: Callable[[], float] = time.time) -> bool:
    while not stop_event.is_set():
        delay = target_ts - now_fn()
        if delay <= 0:
            return True
        stop_event.wait(min(delay, 30))
    return False


def sync_server_time_offset(log: LogFn) -> float:
    try:
        before = time.time()
        response = httpx.get(
            c.MALL_GOODS_LIST_URL,
            params={"app_id": 1, "point_sn": "myb", "page_size": 1, "page": 1},
            headers={
                "User-Agent": c.DEFAULT_MOBILE_UA,
                "x-rpc-client_type": "5",
                "Referer": "https://user.mihoyo.com/",
            },
            timeout=10,
        )
        after = time.time()
        response.raise_for_status()
        date_header = response.headers.get("Date")
        if not date_header:
            log("服务器时间校准失败: 响应缺少 Date 头，使用本地时间")
            return 0.0
        # HTTP Date 只有秒级精度（真实服务器时间落在 [t, t+1) 内），取中值 +0.5 秒。
        # 不补这一下就会长期偏慢，把到点触发往后拖最多 1 秒——抢购里这就是决胜的 1 秒。
        server_time = parsedate_to_datetime(date_header).timestamp() + 0.5
        local_midpoint = (before + after) / 2
        offset = server_time - local_midpoint
        log(f"服务器时间校准完成: 偏移 {offset:+.3f}s，RTT {after - before:.3f}s")
        return offset
    except Exception as exc:
        log(f"服务器时间校准失败: {exc}，使用本地时间")
        return 0.0


def parse_ts(value: Any) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def format_ts(value: int) -> str:
    return datetime.fromtimestamp(value).isoformat(timespec="seconds") if value else ""
