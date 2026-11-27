from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from video_to_sb3.container import VTSB3Writer
from tools.analyze_pen import analyze_vtsb3, count_horizontal_spans


class PenAnalysisTests(unittest.TestCase):
    def test_counts_runs_per_row_without_crossing_row_boundaries(self):
        # Row 1: red, red, blue => 2 runs.
        # Row 2: blue, green, green => 2 runs.
        rgb = bytes([
            255, 0, 0, 255, 0, 0, 0, 0, 255,
            0, 0, 255, 0, 255, 0, 0, 255, 0,
        ])
        spans, singles = count_horizontal_spans(rgb, 3, 2)
        self.assertEqual(spans, 4)
        self.assertEqual(singles, 2)

    def test_rejects_wrong_rgb_size(self):
        with self.assertRaises(ValueError):
            count_horizontal_spans(b"\x00\x00", 1, 1)

    def test_analyzes_sampled_vtsb3_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "sample.vtsb3"
            frames = [
                bytes([255, 0, 0] * 4),
                bytes([255, 0, 0, 0, 255, 0] * 2),
                bytes([0, 0, 255] * 4),
            ]
            with VTSB3Writer(source, 2, 2, fps=30, keyframe_interval=2) as writer:
                for frame in frames:
                    writer.write_frame(frame)

            result = analyze_vtsb3(source, sample_every=2)
            self.assertEqual(result["frame_count"], 3)
            self.assertEqual(result["sampled_frames"], 2)
            self.assertEqual(result["minimum_spans"], 2)
            self.assertEqual(result["maximum_spans"], 4)
            self.assertGreater(result["estimated_pen_blocks_per_frame"], 0)


if __name__ == "__main__":
    unittest.main()
