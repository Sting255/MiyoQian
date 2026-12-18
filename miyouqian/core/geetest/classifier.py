# -*- coding: utf-8 -*-
"""极验九宫格专用分类模型与标准图标模板匹配。"""

from __future__ import annotations

import pathlib
import time
import urllib.parse
from typing import Callable

import httpx
import numpy as np
from PIL import Image


MODEL_FILENAME = "geetest_resnet18.onnx"
MODEL_URL = (
    "https://hf-mirror.com/Yiffyi/resnet-geetest-v3-nine-pic/resolve/main/model.onnx"
)
MODEL_MIN_BYTES = 40 * 1024 * 1024
MODEL_MAX_BYTES = 60 * 1024 * 1024
TEMPLATE_PATH = pathlib.Path(__file__).with_name("icon_templates.npz")
IMAGE_SIZE = 224
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


class ClassifierUnavailable(RuntimeError):
    """专用模型或模板不可用。"""


def default_model_path() -> pathlib.Path:
    """与 nine.default_models_dir() 保持一致，跟随 MYQ_MODELS_DIR。

    容器里根文件系统只读，镜像把模型目录指到可写卷；这里若还写死仓库路径，
    专用分类模型就会因为「无法写 /app/data」而永远下载失败，每次都退到 CLIP。
    """
    from .nine import default_models_dir

    return default_models_dir() / MODEL_FILENAME


def ensure_model(
    path: str | pathlib.Path | None = None,
    emit: Callable[[str], None] | None = None,
) -> pathlib.Path:
    target = pathlib.Path(path) if path else default_model_path()
    if target.exists() and target.stat().st_size >= MODEL_MIN_BYTES:
        return target
    parsed = urllib.parse.urlparse(MODEL_URL)
    if parsed.scheme != "https" or parsed.hostname != "hf-mirror.com":
        raise ClassifierUnavailable("不允许的模型下载地址")
    target.parent.mkdir(parents=True, exist_ok=True)
    if emit:
        emit("首次使用专用九宫格识别，正在下载分类模型（约 43MB）")
    temporary = target.with_suffix(target.suffix + ".part")
    received = 0
    try:
        deadline = time.monotonic() + 600
        with httpx.Client(timeout=httpx.Timeout(60.0), follow_redirects=True) as client:
            with client.stream("GET", MODEL_URL, headers={"user-agent": "myq/1.0"}) as response:
                if response.status_code != 200:
                    raise ClassifierUnavailable(f"分类模型下载失败: HTTP {response.status_code}")
                with temporary.open("wb") as handle:
                    for chunk in response.iter_bytes(1024 * 512):
                        received += len(chunk)
                        if received > MODEL_MAX_BYTES or time.monotonic() > deadline:
                            raise ClassifierUnavailable("分类模型下载超限或超时")
                        handle.write(chunk)
        if received < MODEL_MIN_BYTES:
            raise ClassifierUnavailable("分类模型下载不完整")
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    temporary.replace(target)
    return target


def trim_icon(image: Image.Image) -> Image.Image:
    from .nine import trim

    return trim(image)


def preprocess_photo(image: Image.Image) -> np.ndarray:
    resized = image.convert("RGB").resize((IMAGE_SIZE, IMAGE_SIZE), Image.BICUBIC)
    array = np.asarray(resized, dtype=np.float32) / 255.0
    return ((array - MEAN) / STD).transpose(2, 0, 1)


class TileClassifier:
    """用 MSE 识别标准图标，再用极验专用 ResNet18 分类九张照片。"""

    def __init__(self, model_path: str | pathlib.Path | None = None) -> None:
        import onnxruntime as ort

        path = pathlib.Path(model_path) if model_path else default_model_path()
        if not path.exists() or not TEMPLATE_PATH.exists():
            raise ClassifierUnavailable("缺少专用分类模型或图标模板")
        self.session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        inputs = self.session.get_inputs()
        outputs = self.session.get_outputs()
        if len(inputs) != 1 or len(outputs) != 1:
            raise ClassifierUnavailable("分类模型输入输出不符合约定")
        self.input_name = inputs[0].name
        self.batch_size = inputs[0].shape[0]
        with np.load(TEMPLATE_PATH) as archive:
            self.templates = archive["templates"].astype(np.float32)
        if self.batch_size != 9 or self.templates.shape != (90, 40, 40, 3):
            raise ClassifierUnavailable("分类模型或模板版本不兼容")

    def identify_icon(self, icon: Image.Image) -> tuple[int, float]:
        candidates = [icon.convert("RGB")]
        if icon.size != (40, 40):
            candidates.append(trim_icon(icon.convert("RGB")))
        best_target = -1
        best_error = float("inf")
        for candidate in candidates:
            normalized = np.asarray(candidate.resize((40, 40), Image.LANCZOS), dtype=np.float32)
            errors = ((self.templates - normalized[None, :, :, :]) ** 2).mean(axis=(1, 2, 3))
            target = int(np.argmin(errors))
            if errors[target] < best_error:
                best_target, best_error = target, float(errors[target])
        if best_error > 100:
            raise ClassifierUnavailable("提示图标不在已知模板库中")
        return best_target, best_error

    def pick(self, icon: Image.Image, tiles: list[Image.Image]) -> tuple[list[int], list[float]]:
        if len(tiles) != self.batch_size:
            raise ClassifierUnavailable("九宫格图片数量不正确")
        target, _ = self.identify_icon(icon)
        batch = np.stack([preprocess_photo(tile) for tile in tiles])
        logits = self.session.run(None, {self.input_name: batch})[0]
        predictions = np.argmax(logits, axis=1)
        accepted_classes = {70, 75} if target in {70, 75} else {target}
        selected = [index for index, prediction in enumerate(predictions) if prediction in accepted_classes]
        if target in {70, 75}:
            selected = sorted(set(selected) | {
                index for index, prediction in enumerate(predictions)
                if prediction == 11 and logits[index, target] > 1.0
            })
        target_logits = logits[:, target]
        shifted = logits - np.max(logits, axis=1, keepdims=True)
        exponentials = np.exp(shifted)
        probabilities = exponentials[:, target] / exponentials.sum(axis=1)
        return selected, probabilities.tolist()

    def pick_composite(self, picture: Image.Image) -> tuple[list[int], list[float]]:
        image = picture.convert("RGB")
        scale_x = image.width / 344
        scale_y = image.height / 384
        edge = 344 * min(scale_x, scale_y)
        step = edge / 3
        tiles = []
        for row in range(3):
            for column in range(3):
                left = round(column * step)
                top = round(row * step)
                tiles.append(image.crop((left, top, round(left + step), round(top + step))))
        icon = image.crop((0, round(344 * scale_y), round(118 * scale_x), round(384 * scale_y)))
        return self.pick(icon, tiles)
