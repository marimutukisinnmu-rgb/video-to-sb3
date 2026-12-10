from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from video_to_sb3.container import VTSB3Writer
from tools.analyze_pen import analyze_vtsb3, count_rle_spans


class PenAnalysisTests(unittest.TestCase):
    def test_counts_reference_rle_tokens(self):
        spans, singles = count_rle_spans("000002/// 100001///")
        self.assertEqual(spans, 2)
        self.assertEqual(singles, 1)

    def test_rejects_invalid_rle(self):
        with self.assertRaises(ValueError):
            count_rle_spans("00x002///")

    def test_analyzes_selected_vtsb3_frames_with_build_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "sample.vtsb3"
            frames = [
                bytes([0, 0, 0] * (4 * 2)),
                bytes(
                    [0, 0, 0] * 4 + [255, 255, 255] * 4
                ),
                bytes([255, 255, 255] * (4 * 2)),
            ]
            with VTSB3Writer(source, 4, 2, fps=30, keyframe_interval=2) as writer:
                for frame in frames:
                    writer.write_frame(frame)

            result = analyze_vtsb3(
                source, sample_every=1, every=2, scale=2, palette="bw"
            )
            self.assertEqual(result["source_frame_count"], 3)
            self.assertEqual(result["output_frame_count"], 2)
            self.assertEqual(result["sampled_frames"], 2)
            self.assertEqual(result["output_fps"], 15)
            self.assertGreater(result["average_spans"], 0)
            self.assertGreater(result["estimated_data_bytes"], 0)
            self.assertGreater(result["estimated_project_json_bytes"], result["estimated_data_bytes"])


if __name__ == "__main__":
    unittest.main()
