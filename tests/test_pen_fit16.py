from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from video_to_sb3.container import VTSB3Reader, VTSB3Writer
from video_to_sb3.pen_sb3 import (
    _build_adaptive_color16_palette,
    _build_color16_lookup,
    _quantize_color16,
    build_pen_sb3,
    decode_pen_frame_record,
)

try:
    import numpy as np
    from video_to_sb3.pen_fit16 import (
        decode_quadtree_frame,
        encode_quadtree_frame,
    )
except ImportError:  # NumPy is optional for the other palette modes.
    np = None


@unittest.skipIf(np is None, "pen-fit16 requires NumPy")
class PenFit16CodecTests(unittest.TestCase):
    def test_quadtree_roundtrip_preserves_single_pixel_details(self):
        frame = np.zeros((360, 480), dtype=np.uint8)
        frame[17, 23] = 1
        frame[38, 39] = 2
        frame[40, 40] = 15

        encoded = encode_quadtree_frame(frame)
        decoded = decode_quadtree_frame(encoded)
        np.testing.assert_array_equal(decoded, frame)

    def test_delta_roundtrip_and_identical_frame_elision(self):
        first = np.zeros((360, 480), dtype=np.uint8)
        first[20:30, 20:30] = 4
        first[22, 24] = 9
        first_code = encode_quadtree_frame(first)
        canvas = decode_quadtree_frame(first_code)
        np.testing.assert_array_equal(canvas, first)

        second = first.copy()
        second[22, 24] = 0
        second[300, 400] = 13
        delta = encode_quadtree_frame(second, first)
        updated = decode_quadtree_frame(delta, canvas)
        np.testing.assert_array_equal(updated, second)
        self.assertEqual(encode_quadtree_frame(second, second), "")

    def test_pen_fit16_sb3_uses_exact_color16_pixels_and_no_stamp(self):
        frame0 = np.zeros((360, 480, 3), dtype=np.uint8)
        frame0[:, :240] = (220, 30, 40)
        frame0[:, 240:] = (20, 50, 220)
        frame0[80:160, 80:160] = (30, 210, 70)

        frame1 = frame0.copy()
        frame1[100, 100] = (240, 240, 20)
        frame1[180:220, 300:340] = (180, 40, 190)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.vtsb3"
            output = Path(directory) / "output.sb3"
            with VTSB3Writer(source, 480, 360, fps=30, keyframe_interval=1) as writer:
                writer.write_frame(frame0.tobytes())
                writer.write_frame(frame1.tobytes())

            palette = _build_adaptive_color16_palette(source, scale=1)
            lookup = _build_color16_lookup(palette)
            expected = [
                _quantize_color16(
                    frame.tobytes(), 480, 360, scale=1, lookup=lookup
                )[0]
                for frame in (frame0, frame1)
            ]

            result = build_pen_sb3(
                source,
                output,
                palette="pen-fit16",
                scale=1,
                every=1,
                max_project_json_bytes=5_000_000,
            )
            self.assertEqual(result.palette, "pen-fit16")
            self.assertEqual((result.width, result.height, result.pixel_size), (480, 360, 1))
            self.assertEqual(result.frame_count, 2)

            with zipfile.ZipFile(output) as archive:
                project = json.loads(archive.read("project.json").decode("utf-8"))
            stage, sprite = project["targets"]
            self.assertEqual(project["extensions"], ["pen"])
            self.assertEqual(len(sprite["costumes"]), 1)
            lists = list(stage["lists"].values())
            video_data = next(values for name, values in lists if name == "video data")
            color_palette = next(values for name, values in lists if name == "color palette")
            self.assertEqual(len(color_palette), 16)

            opcodes = {block["opcode"] for block in sprite["blocks"].values()}
            self.assertNotIn("pen_stamp", opcodes)
            self.assertNotIn("looks_switchcostumeto", opcodes)
            self.assertIn("pen_penDown", opcodes)
            self.assertIn("pen_penUp", opcodes)
            self.assertIn("pen_setPenColorToColor", opcodes)

            canvas = None
            for code, expected_frame in zip(video_data, expected):
                canvas, _is_keyframe = decode_pen_frame_record(
                    code, 480, 360, canvas
                )
                np.testing.assert_array_equal(
                    np.asarray(canvas, dtype=np.uint8), expected_frame
                )


if __name__ == "__main__":
    unittest.main()
