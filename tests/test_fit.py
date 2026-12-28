from __future__ import annotations

import json
import random
import tempfile
import unittest
import zipfile
from pathlib import Path

from video_to_sb3.container import VTSB3Writer
from video_to_sb3.pen_sb3 import build_pen_sb3

try:
    import numpy as np

    from video_to_sb3 import fit_codec
except ImportError:  # NumPy is optional for the other modes.
    np = None


@unittest.skipIf(np is None, "fitモードはNumPyが必要")
class FitModeTests(unittest.TestCase):
    def test_noise_stays_within_project_json_limit_and_decodes(self):
        rng = random.Random(1)
        frames = [rng.randbytes(480 * 360 * 3) for _ in range(6)]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "in.vtsb3"
            output = Path(directory) / "out.sb3"
            with VTSB3Writer(source, 480, 360, fps=30, keyframe_interval=2) as writer:
                for frame in frames:
                    writer.write_frame(frame)
            result = build_pen_sb3(
                source, output, palette="fit", scale=1, max_project_json_bytes=70_000
            )
            with zipfile.ZipFile(output) as archive:
                data = archive.read("project.json")
            self.assertLessEqual(len(data), 70_000)
            self.assertEqual(len(data), result.project_json_bytes)
            lists = dict(json.loads(data)["targets"][0]["lists"].values())
            self.assertEqual(len(lists["video data"]), 6)

    def test_decoder_matches_encoder_canvas(self):
        image = np.full((360, 480, 3), 255, dtype=np.uint8)
        palette = np.array([[i * 8, 255 - i * 8, (i * 40) % 256] for i in range(32)], dtype=np.uint8)
        encoder = fit_codec.FitEncoder(palette)
        canvas = image.copy()
        rng = np.random.default_rng(2)
        for limit in (50, 500, 3000, 3000):
            x, y = rng.integers(0, 300), rng.integers(0, 200)
            image[y:y + 101, x:x + 133] = palette[rng.integers(32)]
            code = encoder.encode(image.tobytes(), limit)
            self.assertLessEqual(len(code), limit)
            fit_codec.decode_into(code, canvas, palette)
            expected = np.rint(encoder.canvas / fit_codec.WEIGHT).astype(np.uint8)
            np.testing.assert_array_equal(canvas, expected)


if __name__ == "__main__":
    unittest.main()
