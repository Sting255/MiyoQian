# -*- coding: utf-8 -*-
"""米游社商品兑换。"""

from __future__ import annotations

import json
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .. import constants as c
from ..core import crypto
from ..core.http import ApiClient

EmitFn = Callable[[str], None]
BJT = timezone(timedelta(hours=8))
MAX_GOODS_TIMESTAMP = datetime(9999, 12, 31, tzinfo=BJT).timestamp()
# 兑换接口返回这些码表示「要求人机验证」：重试没用，应当立刻停手
CAPTCHA_RETCODES = (1034,)
EXCHANGE_RETRYABLE_FAILURES = {(1001, "库存不足")}
EXCHANGE_LOGIN_FAILURES = {-100, -101}


class ShopExchange:
    def __init__(
        self,
        client: ApiClient,
        config: dict[str, Any],
        account: dict[str, Any] | None = None,
        emit: EmitFn | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.account = account or {}
        self.device = config["device"]
        self.emit = emit

    def goods(self, game: str = "", max_pages: int = 5) -> dict[str, Any]:
        goods: list[dict[str, Any]] = []
        games: list[dict[str, str]] = []
        for page in range(1, max_pages + 1):
            data = self.client.get_json(
                c.MALL_GOODS_LIST_URL,
                params={
                    "app_id": 1,
                    "point_sn": "myb",
                    "page_size": 20,
                    "page": page,
                    "game": game,
                },
                headers=self._goods_headers(),
            )
            if data.get("retcode") != 0:
                raise ValueError(str(data.get("message") or "商品列表获取失败"))
            raw = data.get("data") or {}
            if page == 1:
                games = normalize_games(raw.get("games") or [])
            page_goods = raw.get("list") or []
            if not isinstance(page_goods, list) or not page_goods:
                break
            for item in page_goods:
                if not isinstance(item, dict):
                    continue
                goods.append(normalize_good(self._enrich_good_for_time(item)))
        goods.sort(key=goods_sort_key)
        return {"games": games, "goods": goods}

    def good_detail(self, goods_id: str) -> dict[str, Any]:
        return normalize_good(self._good_detail_raw(goods_id))

    def _good_detail_raw(self, goods_id: str) -> dict[str, Any]:
        data = self.client.get_json(
            c.MALL_GOOD_DETAIL_URL,
            params={"app_id": 1, "point_sn": "myb", "goods_id": goods_id},
            headers=self._goods_headers(),
        )
        if data.get("retcode") != 0:
            raise ValueError(str(data.get("message") or "商品详情获取失败"))
        raw = data.get("data") or {}
        if not isinstance(raw, dict):
            raise ValueError("商品详情格式异常")
        return raw

    def _enrich_good_for_time(self, raw: dict[str, Any]) -> dict[str, Any]:
        if not needs_good_detail_time(raw):
            return raw
        goods_id = str(raw.get("goods_id") or "")
        if not goods_id:
            return raw
        try:
            detail = self._good_detail_raw(goods_id)
        except Exception as exc:
            self._add(f"商品 {goods_id} 详情补查失败，使用列表数据: {exc}")
            return raw
        return {**raw, **detail}

    def fetch_device_fp(self) -> str:
        device_id = str(self.device.get("id") or crypto.device_id()).lower()
        body = {
            "seed_id": crypto.device_fp()[:8],
            "device_id": device_id,
            "platform": "5",
            "seed_time": str(int(time.time() * 1000)),
            "ext_fields": (
                "{\"userAgent\":\""
                + c.DEFAULT_MOBILE_UA.replace('"', '\\"')
                + "\",\"browserScreenSize\":243750,\"maxTouchPoints\":5,"
                "\"isTouchSupported\":true,\"browserLanguage\":\"zh-CN\",\"browserPlat\":\"iPhone\","
                "\"browserTimeZone\":\"Asia/Shanghai\",\"webGlRender\":\"Apple GPU\","
                "\"webGlVendor\":\"Apple Inc.\",\"numOfPlugins\":0,\"listOfPlugins\":\"unknown\","
                "\"screenRatio\":3,\"deviceMemory\":\"unknown\",\"hardwareConcurrency\":\"4\","
                "\"cpuClass\":\"unknown\",\"ifNotTrack\":\"unknown\",\"ifAdBlock\":0,"
                "\"hasLiedResolution\":1,\"hasLiedOs\":0,\"hasLiedBrowser\":0}"
            ),
            "app_name": "account_cn",
            "device_fp": crypto.device_fp(),
        }
        data = self.client.post_json(c.DEVICE_FP_URL, json=body)
        raw = data.get("data") or {}
        device_fp = str(raw.get("device_fp") or "")
        if data.get("retcode") != 0 or not device_fp:
            raise ValueError(str(raw.get("msg") or data.get("message") or "device_fp 获取失败"))
        return device_fp

    def points(self) -> dict[str, Any]:
        data = self.client.get_json(
            c.MALL_POINT_URL,
            params={"app_id": 1, "point_sn": "myb"},
            headers=self._account_headers(host="api-takumi.mihoyo.com", origin="https://webstatic.mihoyo.com"),
        )
        if data.get("retcode") != 0:
            if data.get("retcode") in (-100, -101):
                raise ValueError("米游社登录失效，请重新登录")
            raise ValueError(str(data.get("message") or "米游币余额获取失败"))
        raw = data.get("data") or {}
        return raw if isinstance(raw, dict) else {}

    def addresses(self) -> list[dict[str, Any]]:
        data = self.client.get_json(
            c.MALL_ADDRESS_URL,
            params={"t": round(time.time() * 1000)},
            headers=self._account_headers(host="api-takumi.mihoyo.com", origin="https://user.mihoyo.com"),
        )
        if data.get("retcode") != 0:
            raise ValueError(str(data.get("message") or "收货地址获取失败"))
        raw_list = (data.get("data") or {}).get("list") or []
        if not isinstance(raw_list, list):
            return []
        return [
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("connect_name") or item.get("name") or ""),
                "phone": str(item.get("connect_areacode") or "") + str(item.get("connect_mobile") or ""),
                "address": str(item.get("addr_ext") or item.get("address") or ""),
            }
            for item in raw_list
            if isinstance(item, dict)
        ]

    def roles(self, game_biz: str) -> list[dict[str, str]]:
        if not game_biz:
            return []
        data = self.client.get_json(
            c.ACCOUNT_ROLES_URL,
            params={"game_biz": game_biz},
            headers=self._account_headers(host="api-takumi.mihoyo.com", origin="https://webstatic.mihoyo.com"),
        )
        if data.get("retcode") != 0:
            return []
        raw_roles = (data.get("data") or {}).get("list") or []
        if not isinstance(raw_roles, list):
            return []
        return [
            {
                "uid": str(role.get("game_uid") or ""),
                "region": str(role.get("region") or ""),
                "nickname": str(role.get("nickname") or ""),
                "level": str(role.get("level") or ""),
                "region_name": str(role.get("region_name") or ""),
            }
            for role in raw_roles
            if isinstance(role, dict)
        ]

    def exchange(self, plan: dict[str, Any]) -> dict[str, Any]:
        goods_id = str(plan.get("goods_id") or "").strip()
        if not goods_id:
            raise ValueError("缺少 goods_id")
        body: dict[str, Any] = {
            "app_id": 1,
            "point_sn": "myb",
            "goods_id": goods_id,
            "exchange_num": 1,
        }
        address_id = str(plan.get("address_id") or "").strip()
        if str(plan.get("type")) == "1" and address_id:
            body["address_id"] = address_id
        uid = str(plan.get("uid") or "").strip()
        region = str(plan.get("region") or "").strip()
        game_biz = str(plan.get("game_biz") or "").strip()
        if str(plan.get("type")) == "2" and uid and region and game_biz:
            body.update({"uid": uid, "region": region, "game_biz": game_biz})
        started = time.time()
        data = self.client.post_json(c.MALL_EXCHANGE_URL, json=body, headers=self._exchange_headers(plan),
                                     follow_redirects=False)
        code = data.get("retcode")
        retcode = code if type(code) is int else None
        message = str(data.get("message") or "")
        ok = retcode == 0
        need_captcha = retcode in CAPTCHA_RETCODES
        retryable = (retcode, message.strip()) in EXCHANGE_RETRYABLE_FAILURES
        uncertain = not (ok or need_captcha or retryable or retcode in EXCHANGE_LOGIN_FAILURES)
        result = {
            "ok": ok,
            "retcode": retcode,
            "need_captcha": need_captcha,
            "retryable": retryable,
            "uncertain": uncertain,
            "message": ("接口未返回明确结果，请核对订单和扣币记录" if uncertain else
                        message or ("兑换成功" if ok else "兑换失败")),
            "sent_at": datetime.fromtimestamp(started).isoformat(timespec="milliseconds"),
            "data": data.get("data") or {},
        }
        self._add(f"商品 {goods_id} 兑换请求返回: {result['message']}({retcode})")
        return result

    def exchange_with_retry(self, plan: dict[str, Any], on_progress: Callable[[int, str], None] | None = None,
                            *, can_submit: Callable[[], bool] | None = None) -> dict[str, Any]:
        from ..core.http import ApiError

        shop = self.config.get("shop_exchange", {})
        duration = max(float(shop.get("retry_seconds") or 0), 0)
        # 这个值是「间隔上限」，不是固定间隔：实际在 0 ~ 这个数 之间随机
        interval = shop_retry_interval(shop)
        deadline = time.time() + duration
        last: dict[str, Any] = {}
        attempt = 0
        while True:
            next_attempt = attempt + 1
            self._add(f"准备发送第 {next_attempt} 次商品兑换请求")
            if on_progress:
                on_progress(next_attempt, "准备发送兑换请求")
            if can_submit is not None and not can_submit():
                previous = f"，上次回执：{last['message']}" if last.get("message") else ""
                return {**last, "ok": False, "retcode": last.get("retcode"), "attempt": attempt,
                        "cancelled": True, "message": f"自动兑换已停止{previous}"}
            attempt = next_attempt
            try:
                last = self.exchange(plan)
            except ApiError as exc:
                self._add(f"商品 {plan.get('goods_id', '')} 请求异常: {exc}")
                return {"ok": False, "retcode": None, "uncertain": True, "attempt": attempt,
                        "message": "请求结果待核对，请先在米游社检查订单和扣币记录", "data": {}}
            last["attempt"] = attempt
            if on_progress:
                on_progress(attempt, f"{last.get('message', '')}({last.get('retcode')})")
            remaining = deadline - time.time()
            if last.get("need_captcha"):
                self._add("兑换接口要求人机验证，无法自动处理，已停止重试")
            if not last.get("retryable") or remaining <= 0:
                return last
            # 两次请求之间等 0 ~ interval 秒的随机值：
            # 用户填多少就是「最多隔多少」（填 0.3 = 0~0.3 秒之间随便等），
            # 加随机是为了让节奏不像机器，而不是让用户去猜实际会等多久。
            sleep_seconds = random.uniform(0, interval) if interval > 0 else 0.0
            time.sleep(min(sleep_seconds, remaining))
            if time.time() >= deadline:
                return last

    def _goods_headers(self) -> dict[str, str]:
        return {
            "Host": "api-takumi.mihoyo.com",
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://user.mihoyo.com",
            "Connection": "keep-alive",
            "x-rpc-device_id": str(self.device["id"]),
            "x-rpc-client_type": "5",
            "User-Agent": c.DEFAULT_MOBILE_UA,
            "Referer": "https://user.mihoyo.com/",
            "Accept-Language": "zh-CN,zh-Hans;q=0.9",
        }

    def _account_headers(self, host: str, origin: str) -> dict[str, str]:
        return {
            "Host": host,
            "Accept": "application/json, text/plain, */*",
            "Origin": origin,
            "Connection": "keep-alive",
            "x-rpc-device_id": str(self.device["id"]),
            "x-rpc-client_type": "5",
            "User-Agent": c.DEFAULT_MOBILE_UA,
            "Referer": f"{origin}/",
            "Accept-Language": "zh-CN,zh-Hans;q=0.9",
            "Cookie": str(self.account.get("cookie") or ""),
        }

    def _exchange_headers(self, plan: dict[str, Any]) -> dict[str, str]:
        device_fp = str(plan.get("device_fp") or "").strip()
        if not device_fp:
            raise ValueError("兑换计划缺少 device_fp，请重新添加计划")
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh-Hans;q=0.9",
            "Connection": "keep-alive",
            "Content-Type": "application/json;charset=utf-8",
            "Host": "api-takumi.miyoushe.com",
            "Origin": "https://webstatic.miyoushe.com",
            "Referer": "https://webstatic.miyoushe.com/",
            "User-Agent": c.DEFAULT_MOBILE_UA,
            "x-rpc-app_version": c.BBS_VERSION,
            "x-rpc-channel": "appstore",
            "x-rpc-client_type": "1",
            "x-rpc-verify_key": c.PASSPORT_APP_ID,
            "x-rpc-device_fp": device_fp,
            "x-rpc-device_id": str(self.device["id"]),
            "x-rpc-device_model": str(self.device.get("model") or "Mi 6"),
            "x-rpc-device_name": str(self.device.get("name") or "Xiaomi MI 6"),
            "x-rpc-sys_version": "12",
            "Cookie": str(self.account.get("cookie") or ""),
        }
        return headers

    def _add(self, message: str) -> None:
        if self.emit:
            self.emit(message)


def normalize_games(raw_games: list[Any]) -> list[dict[str, str]]:
    games: list[dict[str, str]] = [{"key": "", "name": "全部分区"}]
    for item in raw_games:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        name = str(item.get("name") or key)
        if key:
            games.append({"key": key, "name": name})
    return games


def shop_retry_interval(shop: dict[str, Any]) -> float:
    """重试间隔上限（秒）：两次请求之间在 0 ~ 这个值 之间随机等。

    注意语义：用户填的数就是**最长**隔多久，不是固定间隔。
    0 表示完全不等待（连着发）。
    """
    raw = shop.get("retry_interval")
    if raw is None or raw == "":
        return 0.4
    try:
        return max(float(raw), 0.0)
    except (TypeError, ValueError):
        return 0.4


def needs_good_detail_time(raw: dict[str, Any]) -> bool:
    if not future_good_time(raw, "next_time"):
        return False
    if is_sold_out(raw):
        return False
    if raw.get("sale_start_time") not in (None, "", 0, "0"):
        return False
    return str(raw.get("status") or "") == "not_in_sell"


def nonnegative_quantity(value: Any) -> int | None:
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii() or not value.isdecimal() or len(value) > 16:
            return None
        value = int(value)
    if type(value) is int and 0 <= value <= 9007199254740991:
        return value
    return None


def normalize_good(raw: dict[str, Any]) -> dict[str, Any]:
    exchange_ts = good_exchange_timestamp(raw)
    display_status = good_display_status(raw, exchange_ts)
    stock = good_stock_text(raw)
    next_stock = good_next_stock_text(raw)
    price = nonnegative_quantity(raw.get("price"))
    product_type = parse_int(raw.get("type"), -1)
    next_time = future_good_time(raw, "next_time")
    sale_start = future_good_time(raw, "sale_start_time")
    return {
        "goods_id": str(raw.get("goods_id") or ""),
        "goods_name": str(raw.get("goods_name") or raw.get("name") or "未命名商品"),
        "price": price if price is not None else 0,
        "price_known": price is not None,
        "icon": str(raw.get("icon") or ""),
        "game_biz": str(raw.get("game_biz") or ""),
        "status": str(raw.get("status") or ""),
        "type": max(0, product_type),
        "type_known": product_type in {0, 1, 2},
        "unlimit": raw.get("unlimit") is True,
        "total": raw.get("total"),
        "next_num": raw.get("next_num"),
        "stock": stock,
        "stock_status": good_stock_status(raw),
        "next_stock": next_stock,
        "sale_start_timestamp": sale_start,
        "sale_start_time": format_exchange_time(sale_start, raw, "scheduled") if sale_start else "",
        "next_exchange_timestamp": next_time,
        "next_exchange_time": format_exchange_time(next_time, raw, "sold_out_with_next") if next_time > 0 else "",
        "sold_out": is_sold_out(raw),
        "exchange_timestamp": exchange_ts,
        "active_exchange_timestamp": active_good_time(raw),
        "exchange_time": format_exchange_time(exchange_ts, raw, display_status),
        "display_status": display_status,
        "limit": format_limit(raw),
        "raw": {
            "start": raw.get("start"),
            "end": raw.get("end"),
            "sale_start_time": raw.get("sale_start_time"),
            "next_time": raw.get("next_time"),
            "now_time": raw.get("now_time"),
            "total": raw.get("total"),
            "next_num": raw.get("next_num"),
            "account_exchange_num": raw.get("account_exchange_num"),
            "account_cycle_limit": raw.get("account_cycle_limit"),
            "account_cycle_type": raw.get("account_cycle_type"),
        },
    }


def good_exchange_timestamp(raw: dict[str, Any]) -> int:
    next_time = future_good_time(raw, "next_time")
    sale_start_time = future_good_time(raw, "sale_start_time")
    if is_sold_out(raw):
        return next_time
    if str(raw.get("status") or "") == "online":
        return 0
    return min((timestamp for timestamp in (sale_start_time, next_time) if timestamp), default=0)


def active_good_time(raw: dict[str, Any]) -> int:
    if str(raw.get("status") or "") != "online" or is_sold_out(raw):
        return 0
    now_time = nonnegative_quantity(raw.get("now_time")) or int(time.time())
    timestamps = (nonnegative_quantity(raw.get(field)) or 0 for field in ("sale_start_time", "next_time"))
    return max((timestamp for timestamp in timestamps if 0 < timestamp <= now_time), default=0)


def future_good_time(raw: dict[str, Any], field: str) -> int:
    timestamp = nonnegative_quantity(raw.get(field)) or 0
    now_time = nonnegative_quantity(raw.get("now_time")) or int(time.time())
    return timestamp if now_time < timestamp < MAX_GOODS_TIMESTAMP else 0


def format_exchange_time(timestamp: int, raw: dict[str, Any], display_status: str = "") -> str:
    if display_status == "sold_out_with_next" and timestamp > 0:
        return datetime.fromtimestamp(timestamp, BJT).strftime("%Y-%m-%d %H:%M:%S")
    if display_status == "always":
        return "任何时间"
    if display_status == "online":
        return "正在兑换"
    if display_status == "ended":
        return "已结束"
    if timestamp > 0:
        return datetime.fromtimestamp(timestamp, BJT).strftime("%Y-%m-%d %H:%M:%S")
    if str(raw.get("status") or "") == "online":
        return "正在兑换"
    return "未公布或已结束"


def good_stock_text(raw: dict[str, Any]) -> str:
    if raw.get("unlimit") is True:
        return "不限"
    total = nonnegative_quantity(raw.get("total"))
    return "未知" if total is None else str(total)


def good_next_stock_text(raw: dict[str, Any]) -> str:
    next_num = nonnegative_quantity(raw.get("next_num"))
    return "未知" if next_num is None else str(next_num)


def good_stock_status(raw: dict[str, Any]) -> str:
    if raw.get("unlimit") is True:
        return "unlimited"
    total = nonnegative_quantity(raw.get("total"))
    if total is None:
        return "unknown"
    return "sold_out" if total == 0 else "limited"


def is_sold_out(raw: dict[str, Any]) -> bool:
    return good_stock_status(raw) == "sold_out"


def good_display_status(raw: dict[str, Any], exchange_ts: int) -> str:
    status = str(raw.get("status") or "")
    sold_out = is_sold_out(raw)
    if exchange_ts > 0 and sold_out:
        return "sold_out_with_next"
    if sold_out:
        return "ended"
    if status == "online":
        return "always" if raw.get("unlimit") is True else "online"
    if exchange_ts > 0:
        return "scheduled"
    return status


def goods_sort_key(good: dict[str, Any]) -> tuple[int, int, int, str]:
    sold_out_rank = 1 if good.get("sold_out") else 0
    online_rank = 0 if good.get("display_status") == "online" else 1
    exchange_ts = parse_int(good.get("exchange_timestamp"), 0)
    return (sold_out_rank, online_rank, exchange_ts or 2_147_483_647, str(good.get("goods_id") or ""))


def format_limit(raw: dict[str, Any]) -> str:
    limit = nonnegative_quantity(raw.get("account_cycle_limit"))
    cycle = str(raw.get("account_cycle_type") or "")
    if cycle == "not_limit":
        return "不限购"
    if limit is None or limit == 0:
        return "限购规则待确认"
    cycle_text = {"forever": "永久", "month": "每月"}.get(cycle, "周期未明 · ")
    return f"{cycle_text}限购 {limit} 件"


def parse_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default
