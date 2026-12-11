# -*- coding: utf-8 -*-

from __future__ import annotations

import pathlib
import unittest
from unittest import mock

import numpy as np
from PIL import Image

from miyouqian.core import captcha
from miyouqian.core.geetest import classifier, nine
from tests.support import make_case_dir


class SpecialistClassifierTest(unittest.TestCase):
    def test_template_matching_uses_content_not_raw_crop(self) -> None:
        matcher = object.__new__(classifier.TileClassifier)
        with np.load(classifier.TEMPLATE_PATH) as archive:
            matcher.templates = archive["templates"].astype(np.float32)
        template = Image.fromarray(matcher.templates[0].astype(np.uint8))
        target, error = matcher.identify_icon(template)
        self.assertEqual(target, 0)
        self.assertLess(error, 1)

    def test_photo_selection_returns_target_probability(self) -> None:
        folder = make_case_dir()
        model = folder / "model.onnx"
        model.write_bytes(b"model")
        matcher = object.__new__(classifier.TileClassifier)
        matcher.batch_size = 9
        matcher.input_name = "input"
        matcher.identify_icon = mock.Mock(return_value=(48, 1.0))
        logits = np.full((9, 90), -10.0, dtype=np.float32)
        logits[7, 48] = 10.0
        matcher.session = mock.Mock()
        matcher.session.run.return_value = [logits]
        tiles = [Image.new("RGB", (114, 114), "white") for _ in range(9)]
        selected, scores = matcher.pick(tiles[0], tiles)
        self.assertEqual(selected, [7])
        self.assertGreater(scores[7], 0.99)
        self.assertLess(max(scores[:7] + scores[8:]), 0.02)

    def test_default_channel_loads_specialist_before_clip(self) -> None:
        folder = make_case_dir()
        expected = object()
        captcha.release_matcher()
        self.addCleanup(captcha.release_matcher)
        with mock.patch.object(classifier, "ensure_model", return_value=folder / "specialist.onnx"), \
             mock.patch.object(classifier, "TileClassifier", return_value=expected) as specialist, \
             mock.patch.object(nine, "ensure_model") as clip:
            actual = captcha._local_matcher({"provider": "local"}, None)
        self.assertIs(actual, expected)
        specialist.assert_called_once_with(folder / "specialist.onnx")
        clip.assert_not_called()

    def test_custom_model_path_preserves_clip_behavior(self) -> None:
        folder = make_case_dir()
        expected = object()
        captcha.release_matcher()
        self.addCleanup(captcha.release_matcher)
        with mock.patch.object(nine, "ensure_model", return_value=folder / "custom.onnx"), \
             mock.patch.object(nine, "TileMatcher", return_value=expected), \
             mock.patch.object(classifier, "ensure_model") as specialist:
            actual = captcha._local_matcher({"model_path": str(folder / "custom.onnx")}, None)
        self.assertIs(actual, expected)
        specialist.assert_not_called()


if __name__ == "__main__":
    unittest.main()
