# -*- coding: utf-8 -*-
"""验证码识别渠道。"""

from __future__ import annotations

import gc
import json
import os
import pathlib
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from .http import ApiClient

DAMAGOU_URL = "http://api.damagou.top/apiv1/jiyanRecognize.html"
PROVIDER_LABELS = {
    "damagou": "打码狗",
    "local": "本地识别",
}
# 需要额外配置 userkey 的渠道
KEY_REQUIRED_PROVIDERS = ("damagou",)


@dataclass(frozen=True)
class CaptchaSolution:
    validate: str
    challenge: str


def is_enabled(config: dict[str, Any]) -> bool:
    return _active_channel(config) is not None


def domestic_interface(config: dict[str, Any]) -> int | None:
    """签到用的国内专用网卡编号；没配就是 None（浏览器走默认路由）。"""
    if not isinstance(config, dict):
        return None
    guard = config.get("ip_guard")
    if not isinstance(guard, dict):
        return None
    interface = guard.get("domestic_interface")
    if interface is None:
        return None
    try:
        value = int(interface)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def active_provider_label(config: dict[str, Any]) -> str:
    channel = _active_channel(config)
    if not channel:
        return "验证码渠道"
    provider = str(channel.get("provider") or "")
    return PROVIDER_LABELS.get(provider, provider or "验证码渠道")


def solve_game_captcha(
    client: ApiClient,
    config: dict[str, Any],
    gt: str,
    challenge: str,
    emit: Callable[[str], None] | None = None,
) -> CaptchaSolution | None:
    return _solve(client, config, gt, challenge, None, emit)


def solve_bbs_captcha(
    client: ApiClient,
    config: dict[str, Any],
    gt: str,
    challenge: str,
    geetest_success: int | None = None,
    emit: Callable[[str], None] | None = None,
) -> CaptchaSolution | None:
    return _solve(client, config, gt, challenge, geetest_success, emit)


def _solve(
    client: ApiClient,
    config: dict[str, Any],
    gt: str,
    challenge: str,
    geetest_success: int | None,
    emit: Callable[[str], None] | None,
) -> CaptchaSolution | None:
    channel = _active_channel(config)
    if not channel:
        return None
    provider = str(channel.get("provider") or "damagou")
    if provider == "local":
        return _solve_local(channel, config, gt, challenge, emit)
    return _solve_damagou(client, config, channel, gt, challenge, geetest_success, emit)


_LOCAL_MATCHER: Any = None
# 保护上面那个全局单例：加载/释放都走它，避免重叠任务各加载一份 139MB 的模型
_MATCHER_LOCK = threading.Lock()
_DEBUG_LOCK = threading.Lock()
_DEBUG_KEEP_SESSIONS = 20
_DEBUG_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
_DEBUG_KIND = "miyouqian.captcha-debug"
_DEBUG_SESSION_NAME = re.compile(r"session-\d{8}T\d{12}Z-[0-9a-f]{12}\Z")
_DEBUG_ARTIFACT_NAME = re.compile(
    r"(?:attempt\d+-\d{6}(?:-grid\.png|-icon\.png|\.json)"
    r"|attempt\d+-(?:selected|submitted|result)\.png|diagnostics\.jsonl)\Z"
)


def _solve_local(
    channel: dict[str, Any],
    config: dict[str, Any],
    gt: str,
    challenge: str,
    emit: Callable[[str], None] | None,
) -> CaptchaSolution | None:
    """用本机 Chrome + 视觉模型在本地解极验九宫格，不依赖第三方打码服务。"""
    debug_dir: pathlib.Path | None = None
    succeeded = False
    error_type = ""
    counts = {key: 0 for key in (
        "callback_timeout", "image_fetch_error", "attempt_error", "panel_missing", "callback_not_passed",
    )}

    def log(message: str) -> None:
        # nine.py 的这条文案只出现在 wait_for(timeout=12) 超时分支，
        # 并不是服务端明确判错。只校正文案，不改变点选、等待或重试行为。
        if re.fullmatch(r"第 \d+ 次点选未通过：答案被拒绝", message):
            counts["callback_timeout"] += 1
            message = message.removesuffix("答案被拒绝") + "12 秒内未收到成功或错误回调（超时，不能认定答案错误）"
        elif "九宫格图片获取失败:" in message:
            counts["image_fetch_error"] += 1
        elif re.match(r"第 \d+ 次尝试异常：", message):
            counts["attempt_error"] += 1
        elif re.match(r"第 \d+ 次未取到九宫格结构", message):
            counts["panel_missing"] += 1
        elif re.match(r"第 \d+ 次点选未通过：", message):
            counts["callback_not_passed"] += 1
        if emit:
            emit(message)

    try:
        from .geetest import nine

        debug_dir = _prepare_debug_session(_debug_dir(config), log)
        matcher = _local_matcher(channel, log)
        validate, passed_challenge = nine.solve(
            gt,
            challenge,
            matcher=matcher,
            emit=log,
            headless=bool(channel.get("headless", True)),
            max_attempts=int(channel.get("max_attempts") or 5),
            debug_dir=debug_dir,
            interface=domestic_interface(config),
        )
        succeeded = True
        return CaptchaSolution(validate=validate, challenge=passed_challenge)
    except Exception as exc:
        error_type = type(exc).__name__
        if emit:
            emit(f"本地验证码识别失败: {exc}")
        return None
    finally:
        if debug_dir is not None:
            _finish_debug_session(debug_dir, succeeded, error_type, counts, log)
        if emit and any(counts.values()):
            emit(
                "本地验证码诊断："
                f"回调超时 {counts['callback_timeout']} 次，"
                f"图片获取失败 {counts['image_fetch_error']} 次，"
                f"其他尝试异常 {counts['attempt_error']} 次，"
                f"面板缺失 {counts['panel_missing']} 次，"
                f"回调返回未通过 {counts['callback_not_passed']} 次"
            )


def _debug_dir(config: dict[str, Any]) -> pathlib.Path:
    """识别失败时的现场图（合成图 + 图标 + 分数）落在这里。

    相对路径按**仓库根**解析，而不是当前工作目录：服务被从别的目录启动时
    （计划任务、容器、IDE），现场图不该跑到别处，更不该因为那个目录只读而白失败一次。
    容器里根文件系统只读，所以还要回退到模型目录旁边（MYQ_MODELS_DIR 指向可写卷）。
    """
    from .geetest import nine

    candidates: list[pathlib.Path] = []
    storage = config.get("storage", {}) if isinstance(config, dict) else {}
    raw = str(storage.get("data_dir") or "").strip()
    if raw:
        base = pathlib.Path(raw)
        candidates.append((base if base.is_absolute() else nine.repo_root() / base) / "captcha_debug")
    candidates.append(nine.default_models_dir().parent / "captcha_debug")
    for candidate in candidates:
        if _writable_target(candidate):
            return candidate
    return candidates[0]


def _writable_target(folder: pathlib.Path) -> bool:
    """最近一个已存在的父目录可写，就认为能建出这个目录。"""
    probe = folder
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return os.access(probe, os.W_OK)
    except OSError:
        return False


def _write_debug_summary(folder: pathlib.Path, summary: dict[str, Any]) -> None:
    temporary = folder / "summary.json.tmp"
    temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(folder / "summary.json")


def _prepare_debug_session(
    root: pathlib.Path, emit: Callable[[str], None],
) -> pathlib.Path | None:
    """每次外层求解独立存图；诊断目录不可写时仍继续识别。"""
    try:
        now = datetime.now(timezone.utc)
        name = f"session-{now:%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:12]}"
        with _DEBUG_LOCK:
            root.mkdir(parents=True, exist_ok=True)
            folder = root / name
            folder.mkdir()
            _write_debug_summary(folder, {
                "kind": _DEBUG_KIND, "version": 1, "status": "running", "started_at": now.isoformat(),
            })
    except OSError:
        emit("验证码现场目录不可写（不影响识别，无法保存本轮现场）")
        return None
    emit(f"验证码现场编号：{name}")
    return folder


def _finish_debug_session(
    folder: pathlib.Path, succeeded: bool, error_type: str,
    counts: dict[str, int], emit: Callable[[str], None],
) -> None:
    try:
        with _DEBUG_LOCK:
            summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
            if not isinstance(summary, dict):
                raise ValueError("invalid debug summary")
            summary.update(
                status="success" if succeeded else "failed",
                finished_at=datetime.now(timezone.utc).isoformat(),
                counts=dict(counts), error_type=error_type,
            )
            # 不保存 gt、challenge、validate、URL、账号或原始异常消息。
            _write_debug_summary(folder, summary)
            _prune_debug_sessions(folder.parent)
    except (OSError, ValueError):
        emit("验证码现场摘要或历史清理失败（不影响识别）")


def _prune_debug_sessions(root: pathlib.Path) -> None:
    """仅清理本模块已完成的现场；运行中的目录、旧文件、用户文件均保留。"""
    completed: list[tuple[float, pathlib.Path]] = []
    resolved_root = root.resolve()
    for folder in root.iterdir():
        if not _DEBUG_SESSION_NAME.fullmatch(folder.name):
            continue
        try:
            # 不跟随符号链接或 Windows junction 越过现场根目录。
            if folder.is_symlink() or not folder.is_dir() or folder.resolve() != resolved_root / folder.name:
                continue
            manifest = folder / "summary.json"
            if manifest.is_symlink() or manifest.stat().st_size > 16_384:
                continue
            summary = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(summary, dict) or summary.get("kind") != _DEBUG_KIND or summary.get("version") != 1:
                continue
            if summary.get("status") not in ("success", "failed"):
                continue
            finished = datetime.fromisoformat(str(summary.get("finished_at") or ""))
            if finished.tzinfo is None:
                continue
            completed.append((finished.timestamp(), folder))
        except (OSError, ValueError, OverflowError):
            continue
    completed.sort(key=lambda entry: (entry[0], entry[1].name), reverse=True)
    now = datetime.now(timezone.utc).timestamp()
    for index, (finished_at, folder) in enumerate(completed):
        if index < _DEBUG_KEEP_SESSIONS and now - finished_at <= _DEBUG_MAX_AGE_SECONDS:
            continue
        try:
            # 不递归删除；混入用户文件或子目录的现场留给人工处理。
            files = list(folder.iterdir())
            if any(item.is_symlink() or not item.is_file() or (
                item.name != "summary.json" and not _DEBUG_ARTIFACT_NAME.fullmatch(item.name)
            ) for item in files):
                continue
            for item in files:
                item.unlink()
            folder.rmdir()
        except OSError:
            continue


class _FallbackMatcher:
    """主识别器判不出来时，按需切到后备识别器（延迟加载，不改主识别器的判定）。

    默认本地识别链是 SigLIP2 主识别 → 极验专用分类模型 → 通用 CLIP。
    主识别器只有 90 个图标模板：图标不在模板库、或者九格里没有一格被预测成
    目标类时，它会直接抛错或返回空选，整道题就废了（2026-12-13 / 12-15 都
    撞上过）；SigLIP2 也会因为版式识别失败或模型文件缺失返回空。兜底只做补充。
    """

    def __init__(self, primary: Any, fallback_factory: Callable[[], Any],
                 emit: Callable[[str], None] | None = None,
                 label: str = "专用分类模型") -> None:
        self.primary = primary
        self._fallback_factory = fallback_factory
        self._fallback: Any = None
        self._lock = threading.Lock()
        self._emit = emit
        self._label = label

    def _fallback_matcher(self) -> Any:
        with self._lock:
            if self._fallback is None:
                self._fallback = self._fallback_factory()
            return self._fallback

    def pick_composite(self, picture: Any) -> tuple[list[int], list[float]]:
        from .geetest import nine

        reason = ""
        try:
            selected, scores = self.primary.pick_composite(picture)
        except Exception as exc:
            selected, scores = [], []
            reason = str(exc) or f"{self._label}无法判定"
        if selected:
            return selected, scores
        if self._emit:
            self._emit(f"{self._label}无法判定（{reason or '无命中目标格'}），先用后备识别器兜底")
        matcher = self._fallback_matcher()
        if hasattr(matcher, "pick_composite"):
            return matcher.pick_composite(picture)
        icon, tiles = nine.split_composite(picture)
        return matcher.pick(icon, tiles)


def _local_matcher(channel: dict[str, Any], emit: Callable[[str], None] | None) -> Any:
    global _LOCAL_MATCHER
    # 加锁：避免重叠任务重复加载模型。
    with _MATCHER_LOCK:
        if _LOCAL_MATCHER is None:
            custom_model = str(channel.get("model_path") or "").strip()
            if custom_model:
                from .geetest import nine

                path = nine.ensure_model(custom_model, emit=emit)
                if emit:
                    emit("正在加载本地识别模型")
                _LOCAL_MATCHER = nine.TileMatcher(path)
            else:
                _LOCAL_MATCHER = _default_local_matcher(emit)
        return _LOCAL_MATCHER


def _default_local_matcher(emit: Callable[[str], None] | None) -> Any:
    """默认本地识别链：SigLIP2 主识别 → 专用分类模型 → 通用 CLIP 模型。"""
    from .geetest import siglip

    try:
        path = siglip.ensure_model(emit=emit)
        if emit:
            emit("正在加载九宫格主识别模型（SigLIP2）")
        primary: Any = siglip.SiglipMatcher(path)
    except Exception as exc:
        if emit:
            emit(f"九宫格主识别模型不可用（{exc}），改用原有识别流程")
        return _legacy_local_matcher(emit)
    return _FallbackMatcher(
        primary,
        lambda: _legacy_local_matcher(emit),
        emit,
        label="九宫格主识别模型",
    )


def _legacy_local_matcher(emit: Callable[[str], None] | None) -> Any:
    """原有识别链：极验专用分类模型（90 类模板 + ResNet18）→ 通用 CLIP 模型。"""
    from .geetest import classifier, nine

    try:
        path = classifier.ensure_model(emit=emit)
        if emit:
            emit("正在加载极验九宫格专用分类模型")
        specialist = classifier.TileClassifier(path)

        def fallback_factory() -> Any:
            fallback_path = nine.ensure_model(nine.model_path(), emit=emit)
            if emit:
                emit("正在加载本地视觉模型")
            return nine.TileMatcher(fallback_path)

        return _FallbackMatcher(specialist, fallback_factory, emit)
    except Exception as exc:
        if emit:
            emit(f"专用分类模型不可用，回退通用视觉模型: {exc}")
    path = nine.ensure_model(nine.model_path(), emit=emit)
    if emit:
        emit("正在加载本地识别模型")
    return nine.TileMatcher(path)


def release_matcher() -> None:
    """释放常驻的视觉识别模型，下次遇到验证码时按需重新加载。"""
    global _LOCAL_MATCHER
    with _MATCHER_LOCK:
        if _LOCAL_MATCHER is None:
            return
        _LOCAL_MATCHER = None
    gc.collect()


def _solve_damagou(
    client: ApiClient,
    config: dict[str, Any],
    channel: dict[str, Any],
    gt: str,
    challenge: str,
    geetest_success: int | None,
    emit: Callable[[str], None] | None,
) -> CaptchaSolution | None:
    try:
        params: dict[str, Any] = {
            "userkey": str(channel.get("userkey") or "").strip(),
            "gt": gt,
            "challenge": challenge,
            "isJson": "2",
        }
        captcha_type = str(channel.get("type") or "").strip()
        if captcha_type:
            params["type"] = captcha_type
        if geetest_success == 0:
            params["success"] = 0
        data = client.get_json(
            DAMAGOU_URL, params=params, timeout=float(channel.get("timeout") or 60)
        )
        solution = _parse_damagou_response(data)
        if not solution and emit:
            emit(
                f"{active_provider_label(config)}验证码识别失败: "
                f"{data.get('msg') or '未知错误'}"
            )
        return solution
    except Exception as exc:
        if emit:
            emit(f"{active_provider_label(config)}验证码识别失败: {exc}")
        return None


def _active_channel(config: dict[str, Any]) -> dict[str, Any] | None:
    captcha_config = config.get("captcha", {})
    if not captcha_config.get("enable"):
        return None
    channels = captcha_config.get("channels") or []
    if not isinstance(channels, list):
        return None
    for channel in channels:
        if not isinstance(channel, dict):
            continue
        if not channel.get("enable"):
            continue
        provider = str(channel.get("provider") or "")
        if provider not in PROVIDER_LABELS:
            continue
        if provider in KEY_REQUIRED_PROVIDERS and not str(channel.get("userkey") or "").strip():
            continue
        return channel
    return None


def _parse_damagou_response(data: dict[str, Any]) -> CaptchaSolution | None:
    if str(data.get("status")) != "0":
        return None
    raw = str(data.get("data") or "")
    if "|" not in raw:
        return None
    challenge, validate = raw.split("|", 1)
    challenge = challenge.strip()
    validate = validate.strip()
    if not challenge or not validate:
        return None
    return CaptchaSolution(validate=validate, challenge=challenge)
