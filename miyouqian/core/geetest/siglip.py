# -*- coding: utf-8 -*-
"""极验九宫格本地主识别器：SigLIP2 零样本「提示图标 × 九格」匹配。

极验三代九宫格给一个白底线框小图标，要求在 3×3 实景照片里选出所有包含
该物体的格子。这里不训练分类头，而是用 SigLIP2 把 1971 个 ImageNet 物体
标签分别编码成「a photo of a X.」与「a black and white line drawing icon
of a X.」两组文本向量，再把提示图标和九格照片编码成图像向量：

- 提示图标对「图标文本向量」做 softmax，得到它最像哪个标签；
- 每个格子对「照片文本向量」做 softmax，得到它像哪些标签；
- 两者点积即该格得分，过阈值的格子（最多 5 个）判为答案。

模型与参数（SigLIP2 fp16 视觉塔、dot、T=200、绝对阈值 0.0020）来自
Dremous/geetest-v3-grid 的公开评测；纯 ONNX、CPU 推理、不联网请求极验。
文本向量已预计算并随仓库发布（siglip2_text_embeds.npz），运行期只需要
在首次使用时下载 186MB 的视觉模型（走 hf-mirror，sha256 校验）。
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

import numpy as np
from PIL import Image

MODEL_FILENAME = "siglip2_vision_fp16.onnx"
MODEL_DIR_NAME = "siglip2"
MODEL_URL = (
    "https://hf-mirror.com/onnx-community/siglip2-base-patch16-224-ONNX/resolve/"
    "dedd1e35000301332db9d8d769b3c0f9d5af72ad/onnx/vision_model_fp16.onnx"
)
MODEL_SHA256 = "a1959f7bd3993a607e48839f6d01e25b876fe76afda301b028b78eef68aabd95"
# 实际文件 186,039,516 字节（约 177.4MiB），下限留出余量只用来识别残缺下载
MODEL_MIN_BYTES = 170 * 1024 * 1024
MODEL_MAX_BYTES = 220 * 1024 * 1024
MODEL_DOWNLOAD_TIMEOUT = 900
LABELS_PATH = pathlib.Path(__file__).with_name("siglip_labels.txt")
EMBEDS_PATH = pathlib.Path(__file__).with_name("siglip2_text_embeds.npz")
IMAGE_SIZE = 224
PIXEL_MEAN = 0.5
PIXEL_STD = 0.5
RESAMPLE = Image.Resampling.BILINEAR
EMBED_DIM = 768
# dot 打分温度与绝对阈值：来自公开评测里 SigLIP2 fp16 的推荐配置
TEMPERATURE = 200.0
THRESHOLD = 0.0020
MAX_TILES = 5
THREADS_ENV = "MYQ_SIGLIP_THREADS"


class ModelUnavailable(RuntimeError):
    """SigLIP2 视觉模型或文本向量不可用。"""


def default_model_path() -> pathlib.Path:
    """与 nine.default_models_dir() 保持一致（容器里跟随 MYQ_MODELS_DIR）。"""
    from .nine import default_models_dir

    return default_models_dir() / MODEL_DIR_NAME / MODEL_FILENAME


def _validate_download_url(url: str) -> str:
    allowed_host = urllib.parse.urlparse(MODEL_URL).hostname
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != allowed_host:
        raise ModelUnavailable(f"不允许的模型下载地址: {url}")
    return url


def _sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_model(
    path: str | pathlib.Path | None = None,
    emit: Callable[[str], None] | None = None,
    url: str = MODEL_URL,
) -> pathlib.Path:
    """模型缺失时自动下载（约 186MB，走国内镜像，下完校验 sha256）。"""
    target = pathlib.Path(path) if path else default_model_path()
    if target.exists() and target.stat().st_size >= MODEL_MIN_BYTES:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    if emit:
        emit(f"首次使用九宫格主识别，正在下载视觉模型（约 186MB）到 {target}")
    temp = target.with_suffix(target.suffix + ".part")
    try:
        request = urllib.request.Request(
            _validate_download_url(url), headers={"user-agent": "myq/1.0"}
        )
        deadline = time.time() + MODEL_DOWNLOAD_TIMEOUT
        received = 0
        with urllib.request.urlopen(request, timeout=60) as response, temp.open("wb") as handle:
            while True:
                chunk = response.read(1024 * 512)
                if not chunk:
                    break
                received += len(chunk)
                if received > MODEL_MAX_BYTES:
                    raise ModelUnavailable(
                        f"视觉模型下载超出大小上限（>{MODEL_MAX_BYTES // (1024 * 1024)}MB）"
                    )
                if time.time() > deadline:
                    raise ModelUnavailable(
                        f"视觉模型下载超时（>{MODEL_DOWNLOAD_TIMEOUT} 秒），请稍后重试"
                    )
                handle.write(chunk)
        if received < MODEL_MIN_BYTES:
            raise ModelUnavailable("视觉模型下载不完整，请稍后重试")
        if MODEL_SHA256 and _sha256(temp) != MODEL_SHA256:
            raise ModelUnavailable("视觉模型 sha256 校验失败，请稍后重试")
    except BaseException:
        # 中途失败（网络断 / 超时 / 超限 / 校验不过）不留半成品，下次从头再来
        temp.unlink(missing_ok=True)
        raise
    temp.replace(target)
    if emit:
        emit("九宫格视觉模型下载完成")
    return target


# ---------------- 九宫格几何解析 ----------------

def _dark_bands(mask: np.ndarray, min_len: int = 2) -> list[tuple[int, int]]:
    bands: list[tuple[int, int]] = []
    start: int | None = None
    for index, flag in enumerate(mask):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            if index - start >= min_len:
                bands.append((start, index))
            start = None
    if start is not None and len(mask) - start >= min_len:
        bands.append((start, len(mask)))
    return bands


def _find_separators(means: np.ndarray, size: int) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """在投影均值里找两条暗色分隔带，优先贴近 1/3、2/3 位置。"""
    bands = [
        band
        for band in _dark_bands(means < 25.0, min_len=2)
        if (band[1] - band[0]) <= max(12, int(size * 0.035))
        and 0.18 * size < (band[0] + band[1]) / 2.0 < 0.82 * size
    ]
    best: tuple[tuple[int, int], tuple[int, int]] | None = None
    best_key: tuple[float, int] | None = None
    for index, first in enumerate(bands):
        for second in bands[index + 1:]:
            center_a = (first[0] + first[1]) / 2.0
            center_b = (second[0] + second[1]) / 2.0
            if not (0.26 * size <= center_b - center_a <= 0.36 * size):
                continue
            error = abs(center_a - size / 3.0) + abs(center_b - 2.0 * size / 3.0)
            key = (round(error, 2), -(first[1] - first[0] + second[1] - second[0]))
            if best_key is None or key < best_key:
                best_key, best = key, (first, second)
    return best


def _axis_cells(
    first: tuple[int, int], second: tuple[int, int], size: int
) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]] | None:
    a0, a1 = first
    b0, b1 = second
    cells = ((0, a0), (a1, b0), (b1, min(size, b1 + a0)))
    for low, high in cells:
        if high - low < 24 or low < 0 or high > size:
            return None
    return cells


def detect_layout(
    image: Image.Image,
) -> tuple[tuple[tuple[int, int, int, int], ...], tuple[int, int, int, int]] | None:
    """找出 3×3 九格的框（行优先）与左下角白底提示图标的框；不是该题型返回 None。"""
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    height, width = gray.shape
    if height < 120 or width < 120:
        return None
    row_seps = _find_separators(gray[: int(height * 0.86), :].mean(axis=1), height)
    col_seps = _find_separators(gray[: int(height * 0.75), :].mean(axis=0), width)
    if row_seps is None or col_seps is None:
        return None
    rows = _axis_cells(row_seps[0], row_seps[1], height)
    cols = _axis_cells(col_seps[0], col_seps[1], width)
    if rows is None or cols is None:
        return None
    boxes = tuple(
        (x0, y0, x1, y1)
        for (y0, y1) in rows
        for (x0, x1) in cols
    )
    grid_bottom = rows[2][1]
    strip_height = height - grid_bottom
    if strip_height < 16 or strip_height > height * 0.25:
        return None
    strip = gray[grid_bottom:, :]
    white_cols = (strip[:3, :] > 225).mean(axis=0) > 0.6
    white_width = 0
    while white_width < len(white_cols) and white_cols[white_width]:
        white_width += 1
    if white_width < 20 or white_width > int(width * 0.6):
        return None
    left = strip[:, :white_width]
    icon_mask = left < 230
    icon_mask[:2, :] = False
    ys, xs = np.where(icon_mask)
    if len(xs) < 12:
        return None
    px0, px1 = int(xs.min()), int(xs.max()) + 1
    py0, py1 = int(ys.min()) + grid_bottom, int(ys.max()) + 1 + grid_bottom
    if px1 - px0 < 4 or py1 - py0 < 8:
        return None
    return boxes, (px0, py0, px1, py1)


def _pad_square(image: Image.Image, background: tuple[int, int, int] = (255, 255, 255)) -> Image.Image:
    width, height = image.size
    side = max(width, height)
    canvas = Image.new("RGB", (side, side), background)
    canvas.paste(image, ((side - width) // 2, (side - height) // 2))
    return canvas


def extract_views(picture: Image.Image) -> tuple[Image.Image, list[Image.Image]] | None:
    """裁出提示图标（白底方形、带白边）与 9 个格子；识别不了版式返回 None。"""
    found = detect_layout(picture)
    if found is None:
        return None
    boxes, (x0, y0, x1, y1) = found
    prompt = _pad_square(picture.crop((x0, y0, x1, y1)).convert("RGB"))
    border = max(4, int(max(prompt.size) * 0.12))
    canvas = Image.new("RGB", (prompt.width + border * 2, prompt.height + border * 2), (255, 255, 255))
    canvas.paste(prompt, (border, border))
    tiles = [picture.crop(box).convert("RGB") for box in boxes]
    return canvas, tiles


# ---------------- 推理 ----------------

def _load_labels() -> list[str]:
    if not LABELS_PATH.exists():
        raise ModelUnavailable(f"缺少九宫格标签表: {LABELS_PATH}")
    labels = [
        line.strip()
        for line in LABELS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not labels:
        raise ModelUnavailable("九宫格标签表为空")
    return labels


def _load_text_embeds() -> tuple[np.ndarray, np.ndarray]:
    if not EMBEDS_PATH.exists():
        raise ModelUnavailable(f"缺少九宫格文本向量: {EMBEDS_PATH}")
    with np.load(EMBEDS_PATH) as archive:
        photo = archive["photo"].astype(np.float32)
        icon = archive["icon"].astype(np.float32)
    return photo, icon


def _softmax(values: np.ndarray, axis: int = -1) -> np.ndarray:
    shifted = values - values.max(axis=axis, keepdims=True)
    exponentials = np.exp(shifted)
    return exponentials / exponentials.sum(axis=axis, keepdims=True)


def score_cells(
    prompt_vector: np.ndarray,
    cell_vectors: np.ndarray,
    icon_embeds: np.ndarray,
    photo_embeds: np.ndarray,
    temperature: float = TEMPERATURE,
) -> np.ndarray:
    """提示图标 × 九格的 dot 得分（9 个 float）。"""
    prompt_probs = _softmax(icon_embeds @ prompt_vector * temperature)
    cell_probs = _softmax(cell_vectors @ photo_embeds.T * temperature, axis=1)
    return np.asarray(cell_probs @ prompt_probs, dtype=np.float64)


def select_cells(
    scores: list[float] | np.ndarray,
    threshold: float = THRESHOLD,
    max_tiles: int = MAX_TILES,
) -> list[int]:
    """得分从高到低取过阈值的格子（0 基、升序、最多 max_tiles 个）。"""
    ranked = sorted(range(len(scores)), key=lambda index: scores[index], reverse=True)
    picked = [index for index in ranked if scores[index] >= threshold][:max_tiles]
    return sorted(picked)


class SiglipMatcher:
    """SigLIP2 九宫格识别器：输出 (要点的格子, 每格得分)。"""

    def __init__(self, model_path: str | pathlib.Path | None = None) -> None:
        import onnxruntime as ort

        path = pathlib.Path(model_path) if model_path else default_model_path()
        if not path.exists():
            raise ModelUnavailable(f"缺少九宫格视觉模型: {path}")
        self.labels = _load_labels()
        photo, icon = _load_text_embeds()
        expected = (len(self.labels), EMBED_DIM)
        if photo.shape != expected or icon.shape != expected:
            raise ModelUnavailable("九宫格文本向量与标签表不匹配")
        self.photo_embeds = photo
        self.icon_embeds = icon
        options = ort.SessionOptions()
        options.intra_op_num_threads = _threads()
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(path), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = self._pick_output_name()

    def _pick_output_name(self) -> str:
        names = [output.name for output in self.session.get_outputs()]
        for name in names:
            if "pooler" in name.lower():
                return name
        return names[0]

    @staticmethod
    def _preprocess(images: list[Image.Image]) -> np.ndarray:
        arrays = []
        for image in images:
            resized = _pad_square(image.convert("RGB")).resize((IMAGE_SIZE, IMAGE_SIZE), RESAMPLE)
            array = np.asarray(resized, dtype=np.float32) / 255.0
            array = (array - PIXEL_MEAN) / PIXEL_STD
            arrays.append(array.transpose(2, 0, 1))
        return np.stack(arrays).astype(np.float32)

    def _embed(self, images: list[Image.Image], batch_size: int = 4) -> np.ndarray:
        chunks: list[np.ndarray] = []
        for start in range(0, len(images), batch_size):
            batch = self._preprocess(images[start:start + batch_size])
            raw = self.session.run([self.output_name], {self.input_name: batch})[0]
            vectors = np.asarray(raw, dtype=np.float32)
            if vectors.ndim == 3:
                vectors = vectors[:, 0, :]
            if vectors.ndim != 2:
                raise ModelUnavailable(f"九宫格视觉模型输出形状异常: {vectors.shape}")
            chunks.append(vectors)
        stacked = np.concatenate(chunks)
        norms = np.linalg.norm(stacked, axis=1, keepdims=True)
        return stacked / np.maximum(norms, 1e-12)

    def pick_composite(self, picture: Any) -> tuple[list[int], list[float]]:
        views = extract_views(picture)
        if views is None:
            return [], []
        prompt, tiles = views
        vectors = self._embed([prompt, *tiles])
        scores = score_cells(vectors[0], vectors[1:], self.icon_embeds, self.photo_embeds)
        return select_cells(scores), [float(score) for score in scores]


def _threads() -> int:
    raw = os.environ.get(THREADS_ENV, "").strip()
    if raw:
        try:
            return max(1, min(8, int(raw)))
        except ValueError:
            pass
    return max(1, min(4, os.cpu_count() or 2))
