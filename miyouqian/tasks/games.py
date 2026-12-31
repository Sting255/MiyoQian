# -*- coding: utf-8 -*-
"""国内游戏社区签到。"""

from __future__ import annotations

import hashlib
import random
import time
from typing import Any, Callable

from .. import constants as c
from ..auth.login import refresh_cookie_token
from ..core import captcha, crypto
from ..core.http import ApiClient, ApiError, read_status

# 登录态失效的返回码：这两种必须报「失败」而不是「未绑定角色」
LOGIN_FAILED_RETCODES = (-100, -101)


class GameCheckin:
    def __init__(
        self,
        client: ApiClient,
        config: dict[str, Any],
        account: dict[str, Any],
        emit: Callable[[str], None] | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.account = account
        self.device = config["device"]
        self.emit = emit
        self._refresh_attempted = False
        self._refresh_failure = ""
        self.outcomes: list[dict[str, str]] = []
        self.role_filter: dict[str, set[str]] | None = None
        self.verification_holds: set[tuple[str, str]] = set()

    def run(self, only_games: list[str] | None = None) -> list[str]:
        self.outcomes.clear()
        enabled = self.config.get("games", {}).get("enabled", [])
        if only_games:
            enabled = [game for game in enabled if game in only_games]
        # 2026-11-20 起签到接口会拒绝过期的网页凭证，而查角色接口可能照常放行，
        # 等 -100 再刷新来不及：每轮签到前先用 stoken 换一套新的网页 Cookie。
        if enabled and self.account.get("stoken") and not self._refresh_attempted:
            errors: list[str] = []
            if not refresh_cookie_token(self.client, self.account, device=self.device, on_error=errors.append):
                self._refresh_failure = "；".join(errors)
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []
        for game_key in enabled:
            game = c.GAMES.get(game_key)
            if not game:
                self._add(messages, f"[跳过] 未知游戏配置: {game_key}")
                skipped.append(game_key)
                continue
            result = self._run_game(game_key, game)
            messages.extend(result["messages"])
            success.extend(result["success"])
            failed.extend(result["failed"])
            skipped.extend(result["skipped"])
            sleep_by_config(self.config)
        self._add(messages, f"游戏社区签到汇总：成功 {len(success)}，失败 {len(failed)}，跳过 {len(skipped)}")
        if success:
            self._add(messages, f"游戏社区成功项：{'; '.join(success)}")
        if failed:
            self._add(messages, f"游戏社区失败项：{'; '.join(failed)}")
        return messages

    def _run_game(self, game_key: str, game: dict[str, Any]) -> dict[str, list[str]]:
        name = game["name"]
        messages: list[str] = []
        success: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []
        self._add(messages, f"== {name} ==")
        self._add(messages, f"正在获取{name}绑定角色")
        roles, role_error = self._get_roles(game)
        if role_error:
            self.outcomes.append({"game": game_key, "status": "failed", "reason": "role_lookup"})
            # 登录失效 / 接口报错必须计入失败，不能混进「没绑角色」的跳过里，
            # 否则汇总成「成功 0，失败 0，跳过 1」，推送会谎报「任务完成」。
            self._add(messages, f"{name} 获取绑定角色失败：{role_error}")
            failed.append(f"{name} {role_error}")
            return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
        selected = self.role_filter.get(game_key, set()) if self.role_filter is not None else None
        if selected is not None:
            roles = [role for role in roles if self._role_key(role) in selected]
            if len(roles) != len(selected) or {self._role_key(role) for role in roles} != selected:
                self.outcomes.append({"game": game_key, "status": "failed", "reason": "role_changed"})
                failed.append(f"{name} 目标角色已变更，请核对绑定账号")
                return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
        if not roles:
            self.outcomes.append({"game": game_key, "status": "skipped", "reason": "no_role"})
            self._add(messages, "未找到绑定角色")
            skipped.append(f"{name}: 未找到绑定角色")
            return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}
        self._add(messages, f"正在获取{name}签到奖励列表")
        awards = self._get_awards(game)
        blacklist = set(self.config.get("games", {}).get("black_list", {}).get(game_key, []))
        for role in roles:
            uid = str(role.get("game_uid") or "")
            nickname = str(role.get("nickname") or uid)
            label = f"{name} {nickname}({uid})"
            outcome = {"game": game_key, "role": self._role_key(role), "suffix": uid[-4:] if len(uid) > 4 else "",
                       "status": "unknown", "reason": "receipt_unknown"}
            self.outcomes.append(outcome)
            if uid in blacklist:
                outcome.update(status="skipped", reason="excluded")
                self._add(messages, f"{nickname}({uid}) 在黑名单中，跳过")
                skipped.append(label)
                continue
            self._add(messages, f"正在查询{label}签到状态")
            try:
                info = self._get_info(game, role)
            except Exception:
                outcome.update(status="failed", reason="status_query")
                raise
            if info.get("first_bind"):
                outcome.update(status="skipped", reason="first_bind")
                self._add(messages, f"{nickname}({uid}) 首次绑定，请先手动签到一次")
                skipped.append(label)
                continue
            if info.get("is_sign") not in (True, False, 0, 1):
                reason = "login_expired" if info.get("retcode") in LOGIN_FAILED_RETCODES else "status_query"
                outcome.update(status="failed", reason=reason)
                failed.append(f"{label} 签到状态查询失败，已暂停提交")
                continue
            signed = bool(info.get("is_sign"))
            day_index = max(int(info.get("total_sign_day") or 1) - 1, 0)
            if signed:
                outcome.update(status="success", reason="already_signed")
                reward = describe_award(awards, day_index)
                self._add(messages, f"{nickname}({uid}) 今日已签到，奖励 {reward}")
                success.append(f"{label} 已签到 {reward}")
                continue
            if (game_key, outcome["role"]) in self.verification_holds:
                outcome.update(status="failed", reason="verification")
                notice = f"{label} 仍待验证，请在米游社 App 完成签到"
                self._add(messages, notice)
                failed.append(notice)
                continue
            self._add(messages, f"正在为{label}签到")
            result = self._sign(game, role)
            if result.get("retcode") == 1034:
                outcome.update(status="failed", reason="verification")
                notice = f"{label} 触发验证码，请在米游社 App 完成验证和签到"
                self._add(messages, notice)
                failed.append(notice)
                continue
            if result.get("retcode") == -5003:
                outcome.update(status="success", reason="already_signed")
                reward = describe_award(awards, day_index)
                self._add(messages, f"{nickname}({uid}) 今日已签到，奖励 {reward}")
                success.append(f"{label} 已签到 {reward}")
                continue
            if result.get("retcode") != 0:
                if result.get("retcode") in LOGIN_FAILED_RETCODES:
                    outcome.update(status="failed", reason="login_expired")
                elif isinstance(result.get("retcode"), int):
                    outcome.update(status="failed", reason="rejected")
                reason = f"{result.get('message')}({result.get('retcode')})"
                self._add(messages, f"{nickname}({uid}) 签到失败: {reason}")
                failed.append(f"{label} {reason}")
                continue
            sign_data = result.get("data") or {}
            if sign_data.get("success") == 1:
                result = self._retry_captcha_sign(messages, game, role, result)
                if result.get("retcode") == -5003:
                    outcome.update(status="success", reason="already_signed")
                    reward = describe_award(awards, day_index)
                    self._add(messages, f"{nickname}({uid}) 今日已签到，奖励 {reward}")
                    success.append(f"{label} 已签到 {reward}")
                    continue
                if result.get("retcode") == 0 and (result.get("data") or {}).get("success") != 1:
                    outcome.update(status="success", reason="signed")
                    reward = describe_award(awards, day_index + 1)
                    self._add(messages, f"{nickname}({uid}) 签到成功，奖励 {reward}")
                    success.append(f"{label} {reward}")
                    continue
                outcome.update(status="failed", reason="verification")
                notice = f"{label} 触发验证码，请在米游社 App 完成验证和签到"
                if not captcha.is_enabled(self.config):
                    self._add(messages, notice)
                else:
                    reason = f"{result.get('message')}({result.get('retcode')})"
                    self._add(messages, f"{nickname}({uid}) 验证码处理后仍失败: {reason}")
                failed.append(notice)
                continue
            outcome.update(status="success", reason="signed")
            reward = describe_award(awards, day_index + 1)
            self._add(messages, f"{nickname}({uid}) 签到成功，奖励 {reward}")
            success.append(f"{label} {reward}")
        return {"messages": messages, "success": success, "failed": failed, "skipped": skipped}

    @staticmethod
    def _role_key(role: dict[str, Any]) -> str:
        uid = str(role.get("game_uid") or "")
        region = str(role.get("region") or "")
        if not uid or not region:
            return ""
        return hashlib.sha256(f"{region}:{uid}".encode()).hexdigest()

    def _add(self, messages: list[str], message: str) -> None:
        messages.append(message)
        if self.emit:
            self.emit(message)

    def _headers(self, game: dict[str, Any]) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "DS": crypto.ds(web=True),
            "x-rpc-channel": "miyousheluodi",
            "Origin": "https://act.mihoyo.com",
            "x-rpc-app_version": c.BBS_VERSION,
            "User-Agent": c.DEFAULT_MOBILE_UA,
            "x-rpc-client_type": "5",
            "Referer": "https://act.mihoyo.com/",
            "Accept-Language": "zh-CN,en-US;q=0.8",
            "X-Requested-With": "com.mihoyo.hyperion",
            "Cookie": str(self.account.get("cookie") or ""),
            "x-rpc-device_id": str(self.device["id"]),
        }
        headers.update(game.get("extra_headers") or {})
        return headers

    def review_roles(self, game_key: str, targets: list[dict[str, str]]) -> list[str]:
        game = c.GAMES[game_key]
        try:
            roles, error = self._get_roles(game, retried=True)
        except ApiError:
            return [f"{game['name']} · 角色查询失败，请稍后核对"]
        if error:
            return [f"{game['name']} · 无法查询角色，请检查登录状态"]
        matches = {self._role_key(role): role for role in roles if isinstance(role, dict)}
        results = []
        for target in targets:
            label = game["name"]
            if target.get("suffix"):
                label += f" · 尾号 {target['suffix']}"
            role = matches.get(target["role"])
            if not role:
                results.append(f"{label} · 角色绑定已变化，请在 App 核对")
                continue
            try:
                info = self._get_info(game, role)
            except ApiError:
                info = {}
            if info.get("retcode") in LOGIN_FAILED_RETCODES:
                status = "登录已失效"
            elif info.get("first_bind") or info.get("is_sign") in (False, 0):
                status = "尚未签到，请在米游社 App 完成"
            elif info.get("is_sign") in (True, 1):
                status = "今日已签到"
            else:
                status = "暂时无法确认，请稍后核对"
            results.append(f"{label} · {status}")
        return results

    def _get_roles(self, game: dict[str, Any], retried: bool = False) -> tuple[list[dict[str, Any]], str]:
        """返回 (角色列表, 失败原因)。

        失败原因非空表示「这次查询本身失败了」（登录失效 / 接口报错），
        和「接口正常、账号确实没绑角色」是两件事：后者只跳过，前者必须算失败。
        """
        data = read_status(
            self.client,
            c.ACCOUNT_ROLES_URL,
            params={"game_biz": game["game_biz"]},
            headers=self._headers(game),
        )
        retcode = data.get("retcode")
        if retcode in LOGIN_FAILED_RETCODES and not retried and not self._refresh_attempted:
            self._refresh_attempted = True
            refresh_errors: list[str] = []
            if refresh_cookie_token(self.client, self.account, device=self.device, on_error=refresh_errors.append):
                return self._get_roles(game, retried=True)
            self._refresh_failure = "；".join(refresh_errors)
        if retcode in LOGIN_FAILED_RETCODES:
            detail = str(data.get("message") or "登录失效")
            refresh_detail = f"；自动刷新失败：{self._refresh_failure}" if self._refresh_failure else ""
            return [], f"{detail}({retcode})，请重新扫码登录{refresh_detail}"
        if retcode != 0:
            detail = str(data.get("message") or "接口返回异常")
            return [], f"{detail}({retcode})"
        payload = data.get("data")
        roles = payload.get("list") if isinstance(payload, dict) else []
        return (roles if isinstance(roles, list) else []), ""

    def _get_awards(self, game: dict[str, Any]) -> list[dict[str, Any]]:
        data = self.client.get_json(
            game["home_url"],
            params={"act_id": game["act_id"]},
            headers=self._headers(game),
        )
        if data.get("retcode") != 0:
            return []
        awards = data.get("data", {}).get("awards", [])
        return awards if isinstance(awards, list) else []

    def list_roles(self) -> list[dict[str, Any]]:
        """查询每个启用游戏下的绑定角色及当前排除状态，供控制台选择要签到的角色。"""
        games = self.config.get("games", {})
        black_list = games.get("black_list", {})
        sections: list[dict[str, Any]] = []
        for game_key in games.get("enabled", []):
            game = c.GAMES.get(game_key)
            if not game:
                continue
            roles, error = self._get_roles(game)
            excluded = {str(uid) for uid in black_list.get(game_key, [])}
            items: list[dict[str, Any]] = []
            for role in roles:
                if not isinstance(role, dict):
                    continue
                uid = str(role.get("game_uid") or "")
                if not uid:
                    continue
                items.append({
                    "uid": uid,
                    "nickname": str(role.get("nickname") or uid),
                    "region": str(role.get("region") or ""),
                    "region_name": str(role.get("region_name") or ""),
                    "level": str(role.get("level") or ""),
                    "excluded": uid in excluded,
                })
            sections.append({
                "game": game_key,
                "name": game["name"],
                "roles": items,
                "error": error,
            })
        return sections

    def _get_info(self, game: dict[str, Any], role: dict[str, Any]) -> dict[str, Any]:
        data = read_status(
            self.client,
            game["info_url"],
            params={
                "act_id": game["act_id"],
                "region": role.get("region"),
                "uid": role.get("game_uid"),
            },
            headers=self._headers(game),
        )
        if data.get("retcode") != 0:
            return {"retcode": data.get("retcode")}
        return data["data"] if isinstance(data.get("data"), dict) else {}

    def _sign(
        self,
        game: dict[str, Any],
        role: dict[str, Any],
        solution: captcha.CaptchaSolution | None = None,
    ) -> dict[str, Any]:
        headers = self._headers(game)
        if solution:
            headers.update(
                {
                    "x-rpc-challenge": solution.challenge,
                    "x-rpc-validate": solution.validate,
                    "x-rpc-seccode": f"{solution.validate}|jordan",
                }
            )
        return self.client.post_json(
            game["sign_url"],
            json={
                "act_id": game["act_id"],
                "region": role.get("region"),
                "uid": role.get("game_uid"),
            },
            headers=headers,
        )

    def _solve_captcha(
        self,
        messages: list[str],
        sign_data: dict[str, Any],
        attempt: int,
        max_retries: int,
    ) -> captcha.CaptchaSolution | None:
        gt = str(sign_data.get("gt") or "")
        challenge = str(sign_data.get("challenge") or "")
        if not gt or not challenge:
            return None
        if not captcha.is_enabled(self.config):
            return None
        provider = captcha.active_provider_label(self.config)
        self._add(messages, f"游戏社区签到触发验证码，正在调用{provider}({attempt}/{max_retries})")
        solution = captcha.solve_game_captcha(self.client, self.config, gt, challenge, self.emit)
        if not solution:
            self._add(messages, "游戏社区签到验证码识别失败，准备重新获取验证码")
        return solution

    def _retry_captcha_sign(
        self,
        messages: list[str],
        game: dict[str, Any],
        role: dict[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        if not captcha.is_enabled(self.config):
            return result
        max_retries = captcha_max_retries(self.config)
        current = result
        for attempt in range(1, max_retries + 1):
            sign_data = current.get("data") or {}
            solution = self._solve_captcha(messages, sign_data, attempt, max_retries)
            if not solution:
                current = self._sign(game, role)
                continue
            self._add(messages, "游戏社区签到验证码已处理，正在重试签到")
            current = self._sign(game, role, solution)
            if current.get("retcode") == -5003:
                return current
            if current.get("retcode") == 0 and (current.get("data") or {}).get("success") != 1:
                return current
            if attempt < max_retries:
                self._add(messages, "游戏社区签到验证码提交失败，准备重新获取验证码")
                current = self._sign(game, role)
        return current


def describe_award(awards: list[dict[str, Any]], index: int) -> str:
    if not awards:
        return "未知"
    index = min(max(index, 0), len(awards) - 1)
    award = awards[index]
    return f"「{award.get('name', '未知')}」x{award.get('cnt', '?')}"


def sleep_by_config(config: dict[str, Any]) -> None:
    span = config.get("bbs", {}).get("delay_seconds", [1, 3])
    try:
        low, high = int(span[0]), int(span[1])
    except (TypeError, ValueError, IndexError):
        low, high = 1, 3
    time.sleep(random.uniform(max(low, 0), max(high, low)))


def captcha_max_retries(config: dict[str, Any]) -> int:
    try:
        return max(int(config.get("captcha", {}).get("max_retries") or 3), 1)
    except (TypeError, ValueError):
        return 3
