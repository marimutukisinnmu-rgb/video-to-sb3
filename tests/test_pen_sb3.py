from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path

from video_to_sb3.container import VTSB3Writer
from video_to_sb3.pen_sb3 import (
    PenSB3Error,
    BW_COMPACT_ALPHABET,
    _make_project,
    _validate_project,
    build_pen_sb3,
    decode_pen_frame,
    decode_pen_frame_record,
    encode_pen_frame,
    encode_pen_frame_record,
    _quantize_rgb,
)


def make_frame(pattern: int = 0) -> bytes:
    frame = bytearray()
    for y in range(360):
        for x in range(480):
            if pattern == 0:
                rgb = (0, 0, 0) if x < 240 else (255, 255, 255)
            elif pattern == 1:
                band = (x // 80 + y // 60) % 3
                rgb = ((0, 0, 0), (128, 128, 128), (255, 255, 255))[band]
            else:
                value = 255 if ((x // 8 + y // 8) % 2) else 0
                rgb = (value, value, value)
            frame.extend(rgb)
    return bytes(frame)


class PenFrameEncodingTests(unittest.TestCase):
    def test_three_tone_rle_round_trip(self):
        rgb = bytes([
            0, 0, 0, 0, 0, 0, 128, 128, 128, 255, 255, 255,
            255, 255, 255, 128, 128, 128, 0, 0, 0, 0, 0, 0,
        ])
        code = encode_pen_frame(rgb, 4, 2, palette="three-tone", scale=1)
        decoded = decode_pen_frame(code, 4, 2)
        self.assertEqual(decoded, [[0, 0, 2, 1], [1, 2, 0, 0]])
        self.assertIn("/// ", code)

    def test_bw_threshold_and_downsampling(self):
        rgb = bytes([0, 0, 0] * 2 + [255, 255, 255] * 2 +
                     [0, 0, 0] * 2 + [255, 255, 255] * 2)
        code = encode_pen_frame(rgb, 4, 2, palette="bw", threshold=128, scale=2)
        self.assertEqual(decode_pen_frame(code, 2, 1), [[0, 1]])

    def test_numpy_and_fallback_downsampling_match_on_half_values(self):
        # First 2x2 cell averages to 127.5, which rounds to 128 in both paths.
        rgb = bytes([
            0, 0, 0, 0, 0, 0, 255, 255, 255, 255, 255, 255,
            255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
        ])
        fast, fast_w, fast_h = _quantize_rgb(rgb, 4, 2, palette="bw", threshold=128, scale=2)
        with patch("video_to_sb3.pen_sb3._numpy", return_value=None):
            fallback, fallback_w, fallback_h = _quantize_rgb(
                rgb, 4, 2, palette="bw", threshold=128, scale=2
            )
        fast_rows = fast.tolist() if hasattr(fast, "tolist") else fast
        self.assertEqual((fast_w, fast_h), (2, 1))
        self.assertEqual((fallback_w, fallback_h), (2, 1))
        self.assertEqual(fast_rows, [[1, 1]])
        self.assertEqual(fallback, [[1, 1]])

    def test_temporal_delta_rle_round_trip_and_size_reduction(self):
        width, height = 40, 2
        previous = bytearray()
        for _y in range(height):
            for x in range(width):
                value = 0 if x % 2 == 0 else 255
                previous.extend((value, value, value))
        current = bytearray(previous)
        offset = 20 * 3
        current[offset:offset + 3] = b"\x80\x80\x80"

        first, previous_rows = encode_pen_frame_record(
            bytes(previous), width, height, scale=1
        )
        self.assertTrue(first.startswith("F001"))
        second, current_rows = encode_pen_frame_record(
            bytes(current), width, height, scale=1, previous_rows=previous_rows
        )
        self.assertTrue(second.startswith("D001"))
        previous_list = previous_rows.tolist() if hasattr(previous_rows, "tolist") else previous_rows
        restored, is_keyframe = decode_pen_frame_record(
            second, width, height, previous_rows=previous_list
        )
        expected = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
        self.assertFalse(is_keyframe)
        self.assertEqual(restored, expected)
        self.assertLess(len(second), len("F000" + encode_pen_frame(
            bytes(current), width, height, scale=1
        )))

    def test_temporal_encoder_forces_periodic_full_keyframes(self):
        frame = bytes([0, 0, 0] * 8)
        _first, previous_rows = encode_pen_frame_record(frame, 4, 2)
        forced, _rows = encode_pen_frame_record(
            frame, 4, 2, previous_rows=previous_rows, force_keyframe=True
        )
        self.assertTrue(forced.startswith("F001"))

    def test_invalid_scale_and_rle_width(self):
        with self.assertRaises(PenSB3Error):
            encode_pen_frame(b"\x00\x00\x00", 1, 1, scale=0)
        with self.assertRaises(PenSB3Error):
            encode_pen_frame(b"\x00" * (1000 * 3), 1000, 1, scale=1)



class BWCompactEncodingTests(unittest.TestCase):
    @staticmethod
    def make_bw_rgb(rows: list[list[int]]) -> bytes:
        return bytes(
            channel
            for row in rows
            for value in row
            for channel in ((255, 255, 255) if value else (0, 0, 0))
        )

    def test_bw_compact_round_trip_with_short_and_extended_runs(self):
        rows = [
            [0] * 30 + [1] * 40 + [0] * 50 + [1] * 60 + [0] * 60,
            [1] * 80 + [0] * 90 + [1] * 70,
        ]
        width = len(rows[0])
        rgb = self.make_bw_rgb(rows)
        code, _palette_rows = encode_pen_frame_record(
            rgb, width, len(rows), palette="bw", scale=1
        )
        self.assertTrue(code.startswith("B001"))
        self.assertEqual(len(BW_COMPACT_ALPHABET), 64)
        self.assertEqual(len(set(BW_COMPACT_ALPHABET)), 64)
        decoded, is_keyframe = decode_pen_frame_record(code, width, len(rows))
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, rows)

    def test_bw_compact_is_smaller_than_legacy_rle_for_long_runs(self):
        rows = [[0] * 30 + [1] * 40 + [0] * 50 + [1] * 60 + [0] * 60]
        rgb = self.make_bw_rgb(rows)
        compact, _ = encode_pen_frame_record(
            rgb, 240, 1, palette="bw", scale=1
        )
        legacy = encode_pen_frame(rgb, 240, 1, palette="bw", scale=1)
        self.assertLess(len(compact), len(legacy) // 2)

class PenSB3BuilderTests(unittest.TestCase):
    def make_vtsb3(
        self, path: Path, frames: list[bytes], fps: int = 30,
        width: int = 480, height: int = 360,
    ):
        with VTSB3Writer(path, width, height, fps=fps, keyframe_interval=2) as writer:
            for frame in frames:
                writer.write_frame(frame)

    def test_builds_pen_only_project_without_video_costumes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "tiny.vtsb3"
            output = root / "tiny_pen.sb3"
            self.make_vtsb3(source, [make_frame(0), make_frame(1)])

            result = build_pen_sb3(source, output)
            self.assertTrue(output.exists())
            self.assertEqual((result.width, result.height), (240, 180))
            self.assertEqual(result.pixel_size, 2)
            self.assertEqual(result.fps, 30)
            with zipfile.ZipFile(output) as archive:
                self.assertIsNone(archive.testzip())
                project_bytes = archive.read("project.json")
                project = json.loads(project_bytes)

            self.assertEqual(project["extensions"], ["pen"])
            self.assertEqual(project["meta"]["vm"], "16.0.1")
            stage, sprite = project["targets"]
            self.assertEqual(len(stage["lists"]), 2)
            self.assertEqual(next(iter(stage["lists"].values()))[0], "video data")
            self.assertEqual(
                next(item for item in stage["lists"].values() if item[0] == "codec alphabet")[1],
                list(BW_COMPACT_ALPHABET),
            )
            self.assertEqual(len(next(iter(stage["lists"].values()))[1]), 2)
            self.assertEqual(len(sprite["costumes"]), 1)
            self.assertFalse(sprite["visible"])
            self.assertNotIn("vtsb3player", project["extensions"])
            self.assertLessEqual(result.project_json_bytes, 5 * 1024 * 1024)

            blocks = sprite["blocks"]
            opcodes = {block["opcode"] for block in blocks.values()}
            prototypes = [b for b in blocks.values() if b["opcode"] == "procedures_prototype"]
            self.assertEqual(len(prototypes), 1)
            self.assertEqual(prototypes[0]["mutation"]["warp"], "true")
            self.assertIn("pen_setPenColorToColor", opcodes)
            self.assertIn("motion_changexby", opcodes)
            self.assertIn("sensing_resettimer", opcodes)
            self.assertIn("sensing_timer", opcodes)
            self.assertIn("control_if", opcodes)
            _validate_project(project, 2)



    def test_three_tone_build_uses_compact_delta_codec(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "compact.vtsb3"
            output = root / "compact.sb3"
            self.make_vtsb3(source, [make_frame(0), make_frame(0), make_frame(1)])

            result = build_pen_sb3(source, output, palette="three-tone")
            with zipfile.ZipFile(output) as archive:
                project = json.loads(archive.read("project.json"))

            stage, sprite = project["targets"]
            video_entry = next(item for item in stage["lists"].values() if item[0] == "video data")
            self.assertTrue(video_entry[1][0].startswith("F001"))
            self.assertTrue(video_entry[1][1].startswith(("F001", "D001")))
            self.assertEqual(len(video_entry[1]), 3)
            opcodes = {block["opcode"] for block in sprite["blocks"].values()}
            self.assertIn("data_itemnumoflist", opcodes)
            _validate_project(project, 3)
            self.assertGreater(result.encoded_data_bytes, 0)

    def test_bw_build_uses_compact_codec_and_native_lookup_table(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "bw.vtsb3"
            output = root / "bw.sb3"
            self.make_vtsb3(source, [make_frame(0), make_frame(1)])

            result = build_pen_sb3(source, output, palette="bw")
            with zipfile.ZipFile(output) as archive:
                project = json.loads(archive.read("project.json"))

            stage, sprite = project["targets"]
            list_entries = list(stage["lists"].values())
            video_entry = next(item for item in list_entries if item[0] == "video data")
            alphabet_entry = next(item for item in list_entries if item[0] == "codec alphabet")
            self.assertEqual(alphabet_entry[1], list(BW_COMPACT_ALPHABET))
            self.assertEqual(len(video_entry[1]), 2)
            self.assertTrue(all(item.startswith("B001") for item in video_entry[1]))
            opcodes = {block["opcode"] for block in sprite["blocks"].values()}
            self.assertIn("data_itemnumoflist", opcodes)
            self.assertIn("operator_mathop", opcodes)
            self.assertEqual(result.palette, "bw")
            _validate_project(project, 2)

    def test_every_and_loop_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "three.vtsb3"
            output = root / "loop.sb3"
            self.make_vtsb3(source, [make_frame(0), make_frame(1), make_frame(2)])

            result = build_pen_sb3(source, output, every=2, loop=True)
            self.assertEqual(result.frame_count, 2)
            self.assertEqual(result.fps, 15)
            with zipfile.ZipFile(output) as archive:
                project = json.loads(archive.read("project.json"))
            blocks = project["targets"][1]["blocks"]
            opcodes = {b["opcode"] for b in blocks.values()}
            self.assertIn("control_forever", opcodes)
            self.assertIn("control_repeat", opcodes)
            reset_blocks = [
                b for b in blocks.values()
                if b["opcode"] == "data_setvariableto"
                and b.get("fields", {}).get("VARIABLE", [None])[0] == "frame"
            ]
            self.assertGreaterEqual(len(reset_blocks), 2)

    def test_rejects_non_4_3_stage_fit_and_preserves_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "wide.vtsb3"
            output = root / "existing.sb3"
            frame = bytes([0, 0, 0]) * (640 * 360)
            self.make_vtsb3(source, [frame], width=640, height=360)
            output.write_bytes(b"keep")
            with self.assertRaises(PenSB3Error):
                build_pen_sb3(source, output, overwrite=True, scale=1)
            self.assertEqual(output.read_bytes(), b"keep")

    def test_rejects_over_30_fps_without_frame_skipping(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fast.vtsb3"
            output = root / "fast.sb3"
            self.make_vtsb3(source, [make_frame(0)], fps=60)
            with self.assertRaises(PenSB3Error):
                build_pen_sb3(source, output)

    def test_project_json_limit_fails_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "tiny.vtsb3"
            output = root / "keep.sb3"
            self.make_vtsb3(source, [make_frame(0)])
            output.write_bytes(b"keep")
            with self.assertRaises(PenSB3Error):
                build_pen_sb3(
                    source, output, overwrite=True,
                    max_project_json_bytes=1024,
                )
            self.assertEqual(output.read_bytes(), b"keep")
            self.assertEqual(list(root.glob("*.partial")), [])

    def test_generated_project_passes_structural_validation(self):
        data = ["F000" + "000240/// " * 179 + "000240///"]
        project, _assets = _make_project(
            data, width=240, height=180, pixel_size=2,
            fps=30, loop=False,
        )
        _validate_project(project, 1)
        self.assertEqual(project["extensions"], ["pen"])


if __name__ == "__main__":
    unittest.main()
