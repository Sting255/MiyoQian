# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import pathlib
import shutil
import unittest
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

from miyouqian.core.geetest import nine, siglip
from tests.support import make_case_dir


def make_grid_image() -> Image.Image:
    """画一张 344×384 的合成九宫格：两条暗分隔带 + 左下白底提示图标条。"""
    width, height = 344, 384
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    for y0, y1 in ((112, 114), (240, 242)):
        draw.rectangle((0, y0, width - 1, y1 - 1), fill=0)
    for x0, x1 in ((111, 113), (231, 233)):
        draw.rectangle((x0, 0, x1 - 1, 288), fill=0)
    # 底部提示条：左侧白底，右侧黑底；白底上画一个深色小图标（避开最上面两行）
    draw.rectangle((118, 354, width - 1, height - 1), fill=0)
    draw.rectangle((20, 360, 60, 379), fill=0)
    return image.convert("RGB")


class SiglipLayoutTest(unittest.TestCase):
    def test_detects_nine_cells_and_prompt_box(self) -> None:
        layout = siglip.detect_layout(make_grid_image())
        self.assertIsNotNone(layout)
        boxes, prompt = layout
        self.assertEqual(len(boxes), 9)
        self.assertEqual(prompt, (20, 360, 61, 380))
        # 行优先：第一格在左上，第九格在右下
        self.assertLess(boxes[0][0], boxes[2][0])
        self.assertLess(boxes[0][1], boxes[6][1])
        self.assertEqual(boxes[0][1], 0)
        self.assertEqual(boxes[8][0], 233)

    def test_extract_views_returns_icon_and_nine_tiles(self) -> None:
        views = siglip.extract_views(make_grid_image())
        self.assertIsNotNone(views)
        prompt, tiles = views
        self.assertEqual(len(tiles), 9)
        self.assertEqual(prompt.width, prompt.height)

    def test_non_grid_picture_returns_none(self) -> None:
        self.assertIsNone(siglip.detect_layout(Image.new("RGB", (344, 384), "white")))
        self.assertIsNone(siglip.extract_views(Image.new("RGB", (120, 120), "white")))


class SiglipSelectionTest(unittest.TestCase):
    def test_select_cells_applies_threshold_and_cap(self) -> None:
        scores = [0.0001, 0.5, 0.0019, 0.0021, 0.4, 0.3, 0.2, 0.1, 0.0001]
        # 过阈值的有 6 格，最多只能点 5 格，按分数取最高的 5 个
        self.assertEqual(siglip.select_cells(scores), [1, 4, 5, 6, 7])
        self.assertEqual(siglip.select_cells(scores, max_tiles=9), [1, 3, 4, 5, 6, 7])
        self.assertEqual(siglip.select_cells(scores, threshold=0.35), [1, 4])
        self.assertEqual(siglip.select_cells([0.0] * 9), [])

    def test_score_cells_is_dot_of_softmax_distributions(self) -> None:
        icon_embeds = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
        photo_embeds = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
        prompt = np.array([1.0, 0.0], dtype=np.float32)
        cells = np.array([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]], dtype=np.float32)
        cells /= np.linalg.norm(cells, axis=1, keepdims=True)
        scores = siglip.score_cells(prompt, cells, icon_embeds, photo_embeds)
        self.assertEqual(scores.shape, (3,))
        self.assertGreater(scores[0], 0.99)
        self.assertLess(scores[1], 0.01)
        self.assertAlmostEqual(float(scores[2]), 0.5, places=3)


class SiglipMatcherTest(unittest.TestCase):
    class FakeSession:
        def __init__(self, vectors: list[list[float]]) -> None:
            self.vectors = [np.asarray(vector, dtype=np.float32) for vector in vectors]
            self.position = 0
            self.calls = 0

        def run(self, _names, feeds):
            batch = feeds["pixel_values"]
            count = int(batch.shape[0])
            chunk = self.vectors[self.position:self.position + count]
            self.position += count
            self.calls += 1
            return [np.stack(chunk)[:, None, :]]

    def _matcher(self, vectors: list[list[float]]) -> siglip.SiglipMatcher:
        matcher = object.__new__(siglip.SiglipMatcher)
        edges = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
        matcher.icon_embeds = edges
        matcher.photo_embeds = edges
        matcher.session = self.FakeSession(vectors)
        matcher.input_name = "pixel_values"
        matcher.output_name = "pooler_output"
        return matcher

    def test_pick_composite_scores_tiles_against_prompt_icon(self) -> None:
        prompt = [1.0, 0.0]
        cells = [
            [1.0, 0.0], [0.0, 1.0], [1.0, 0.0],
            [0.0, 1.0], [1.0, 0.0], [0.0, 1.0],
            [0.0, 1.0], [0.0, 1.0], [0.0, 1.0],
        ]
        matcher = self._matcher([prompt, *cells])
        selected, scores = matcher.pick_composite(make_grid_image())
        self.assertEqual(selected, [0, 2, 4])
        self.assertEqual(len(scores), 9)
        self.assertGreater(scores[0], 0.99)
        self.assertLess(scores[1], 0.01)
        self.assertEqual(matcher.session.calls, 3)

    def test_unrecognised_layout_returns_empty(self) -> None:
        matcher = self._matcher([])
        self.assertEqual(matcher.pick_composite(Image.new("RGB", (344, 384), "white")), ([], []))


class SiglipModelFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = make_case_dir()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.target = self.dir / "siglip2" / siglip.MODEL_FILENAME

    def test_existing_model_is_reused(self) -> None:
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.target.write_bytes(b"x" * 32)
        with mock.patch.object(siglip, "MODEL_MIN_BYTES", 16), \
             mock.patch.object(siglip.urllib.request, "urlopen",
                               side_effect=AssertionError("不该下载")):
            self.assertEqual(siglip.ensure_model(self.target), self.target)

    def test_failed_download_leaves_no_partial_file(self) -> None:
        class BoomResponse:
            def __init__(self) -> None:
                self.reads = 0

            def read(self, _size: int = 0) -> bytes:
                self.reads += 1
                if self.reads == 1:
                    return b"x" * 1024
                raise OSError("connection reset")

            def __enter__(self):
                return self

            def __exit__(self, *exc: object) -> bool:
                return False

        with mock.patch.object(siglip, "MODEL_MIN_BYTES", 16), \
             mock.patch.object(siglip.urllib.request, "urlopen", lambda *a, **k: BoomResponse()):
            with self.assertRaises(OSError):
                siglip.ensure_model(self.target)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.target.with_suffix(self.target.suffix + ".part").exists())

    def test_sha_mismatch_is_rejected(self) -> None:
        class SmallResponse:
            def __init__(self) -> None:
                self.done = False

            def read(self, _size: int = 0) -> bytes:
                if self.done:
                    return b""
                self.done = True
                return b"x" * 32

            def __enter__(self):
                return self

            def __exit__(self, *exc: object) -> bool:
                return False

        with mock.patch.object(siglip, "MODEL_MIN_BYTES", 16), \
             mock.patch.object(siglip, "MODEL_SHA256", "0" * 64), \
             mock.patch.object(siglip.urllib.request, "urlopen", lambda *a, **k: SmallResponse()):
            with self.assertRaises(siglip.ModelUnavailable):
                siglip.ensure_model(self.target)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.target.with_suffix(self.target.suffix + ".part").exists())

    def test_only_mirror_url_is_allowed(self) -> None:
        with self.assertRaises(siglip.ModelUnavailable):
            siglip._validate_download_url("https://evil.example/model.onnx")
        with self.assertRaises(siglip.ModelUnavailable):
            siglip._validate_download_url("http://hf-mirror.com/model.onnx")

    def test_default_path_follows_models_dir(self) -> None:
        folder = make_case_dir()
        with mock.patch.dict(os.environ, {"MYQ_MODELS_DIR": str(folder)}):
            self.assertEqual(
                siglip.default_model_path(),
                folder / "siglip2" / siglip.MODEL_FILENAME,
            )
            # 与 nine 的模型目录同源（容器里都跟着 MYQ_MODELS_DIR 走）
            self.assertEqual(siglip.default_model_path().parent.parent, nine.default_models_dir())

    def test_size_bounds_fit_the_real_model_file(self) -> None:
        # 真实文件 186,039,516 字节：下限必须小于它，否则已有模型会被当成缺失重下
        self.assertLess(siglip.MODEL_MIN_BYTES, 186_039_516)
        self.assertGreater(siglip.MODEL_MAX_BYTES, 186_039_516)


class SiglipPackageDataTest(unittest.TestCase):
    def test_labels_and_text_embeds_match(self) -> None:
        labels = siglip._load_labels()
        self.assertEqual(len(labels), 1971)
        photo, icon = siglip._load_text_embeds()
        self.assertEqual(photo.shape, (len(labels), siglip.EMBED_DIM))
        self.assertEqual(icon.shape, (len(labels), siglip.EMBED_DIM))
        norms = np.linalg.norm(photo.astype(np.float32), axis=1)
        self.assertAlmostEqual(float(norms.mean()), 1.0, places=3)


if __name__ == "__main__":
    unittest.main()
