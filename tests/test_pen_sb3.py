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
    _build_color16_lookup,
    _make_project,
    _validate_project,
    build_pen_sb3,
    decode_pen_frame,
    decode_pen_frame_record,
    encode_pen_frame,
    encode_pen_frame_record,
    _quantize_rgb,
    _encode_bw_compact_rows,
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
            bytes(previous), width, height, scale=1, palette="three-tone"
        )
        self.assertTrue(first.startswith("F001"))
        second, current_rows = encode_pen_frame_record(
            bytes(current), width, height, scale=1, previous_rows=previous_rows,
            palette="three-tone",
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
        _first, previous_rows = encode_pen_frame_record(
            frame, 4, 2, palette="three-tone"
        )
        forced, _rows = encode_pen_frame_record(
            frame, 4, 2, palette="three-tone",
            previous_rows=previous_rows, force_keyframe=True
        )
        self.assertTrue(forced.startswith("F001"))

    def test_invalid_scale_and_rle_width(self):
        with self.assertRaises(PenSB3Error):
            encode_pen_frame(b"\x00\x00\x00", 1, 1, scale=0)
        with self.assertRaises(PenSB3Error):
            encode_pen_frame(b"\x00" * (1000 * 3), 1000, 1, scale=1)




class Color16EncodingTests(unittest.TestCase):
    def make_vtsb3(self, path: Path, frames: list[bytes], fps: int = 30):
        with VTSB3Writer(path, 480, 360, fps=fps, keyframe_interval=2) as writer:
            for frame in frames:
                writer.write_frame(frame)

    def test_color16_uses_temporal_skip_for_sparse_changes(self):
        palette = [
            (0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255),
            (255, 255, 0), (255, 0, 255), (0, 255, 255), (255, 255, 255),
            (128, 0, 0), (0, 128, 0), (0, 0, 128), (128, 128, 0),
            (128, 0, 128), (0, 128, 128), (128, 128, 128), (220, 220, 220),
        ]
        lookup = _build_color16_lookup(palette)
        width, height = 140, 1
        original = bytearray()
        for x in range(width):
            original.extend(palette[x % 16])
        first, previous_rows = encode_pen_frame_record(
            bytes(original), width, height, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        changed = bytearray(original)
        for x in range(60, 63):
            changed[x * 3:x * 3 + 3] = bytes(palette[7])
        second, current_rows = encode_pen_frame_record(
            bytes(changed), width, height, palette="color16", scale=1,
            previous_rows=previous_rows, color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(first.startswith("C017"))
        self.assertTrue(second.startswith("E017"))
        restored, is_keyframe = decode_pen_frame_record(
            second, width, height,
            previous_rows=previous_rows.tolist() if hasattr(previous_rows, "tolist") else previous_rows,
        )
        expected = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
        self.assertFalse(is_keyframe)
        self.assertEqual(restored, expected)
        self.assertLess(len(second), len(first))

    def test_color16_unchanged_8x8_tiles_use_tile_skip_tokens(self):
        palette = [(index * 17, index * 17, index * 17) for index in range(16)]
        lookup = _build_color16_lookup(palette)
        width, height = 24, 16
        original = bytearray()
        for y in range(height):
            for x in range(width):
                original.extend(palette[(x + y) % 4])

        first, previous_rows = encode_pen_frame_record(
            bytes(original), width, height, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(first.startswith("C017"))

        changed = bytearray(original)
        for y in range(8, 16):
            for x in range(8, 16):
                offset = (y * width + x) * 3
                changed[offset:offset + 3] = bytes(palette[(x + y + 5) % 4])

        second, current_rows = encode_pen_frame_record(
            bytes(changed), width, height, palette="color16", scale=1,
            previous_rows=previous_rows, color_palette=palette,
            color_lookup=lookup,
        )
        self.assertTrue(second.startswith("E017"))
        tile_marker = BW_COMPACT_ALPHABET[36]
        self.assertGreaterEqual(second[4:].count(tile_marker), 16)

        previous_list = (
            previous_rows.tolist()
            if hasattr(previous_rows, "tolist") else previous_rows
        )
        expected = (
            current_rows.tolist()
            if hasattr(current_rows, "tolist") else current_rows
        )
        restored, is_keyframe = decode_pen_frame_record(
            second, width, height, previous_rows=previous_list
        )
        self.assertFalse(is_keyframe)
        self.assertEqual(restored, expected)

    def test_color16_tile_skip_is_rejected_in_keyframes(self):
        tile_marker = BW_COMPACT_ALPHABET[36]
        with self.assertRaises(PenSB3Error):
            decode_pen_frame_record("C017" + tile_marker, 8, 1)

    def test_color16_extended_run_length_round_trip(self):
        palette = [(x * 17, x * 17, 255 - x * 17) for x in range(16)]
        lookup = _build_color16_lookup(palette)
        rgb = bytes(palette[5]) * (140 * 2)
        code, rows = encode_pen_frame_record(
            rgb, 140, 2, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(code.startswith("C017"))
        decoded, keyframe = decode_pen_frame_record(code, 140, 2)
        expected = rows.tolist() if hasattr(rows, "tolist") else rows
        self.assertTrue(keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_varint_run_length_boundaries_round_trip(self):
        palette = [(index * 16 + 8, 8, 8) for index in range(16)]
        lookup = _build_color16_lookup(palette)
        for run_length in (66, 97, 98, 140, 1090):
            with self.subTest(run_length=run_length):
                rgb = bytes(palette[5]) * run_length
                code, rows = encode_pen_frame_record(
                    rgb, run_length, 1, palette="color16", scale=1,
                    color_palette=palette, color_lookup=lookup,
                )
                self.assertTrue(code.startswith("C017"))
                decoded, is_keyframe = decode_pen_frame_record(
                    code, run_length, 1
                )
                expected = rows.tolist() if hasattr(rows, "tolist") else rows
                self.assertTrue(is_keyframe)
                self.assertEqual(decoded, expected)

    def test_color16_legacy_c016_fixed_extension_still_decodes(self):
        width = 140
        legacy_body = "".join((
            BW_COMPACT_ALPHABET[34],  # COLOR16 escape
            BW_COMPACT_ALPHABET[6],   # palette index 5 + 1
            BW_COMPACT_ALPHABET[63],  # fixed-length extension marker
            BW_COMPACT_ALPHABET[1],   # high base-64 digit
            BW_COMPACT_ALPHABET[10],  # low base-64 digit
        ))
        decoded, is_keyframe = decode_pen_frame_record(
            "C016" + legacy_body, width, 1
        )
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, [[5] * width])

    def test_color16_short_run_lengths_round_trip(self):
        palette = [(index * 16 + 8, 8, 8) for index in range(16)]
        lookup = _build_color16_lookup(palette)
        run_lengths = [1, 2, 3, 4, 5, 6, 7, 8]
        rgb = b"".join(
            bytes(palette[index]) * run_length
            for index, run_length in enumerate(run_lengths)
        )
        width = sum(run_lengths)
        code, rows = encode_pen_frame_record(
            rgb, width, 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(code.startswith("C017"))
        self.assertEqual(len(code[4:]), 20)
        decoded, is_keyframe = decode_pen_frame_record(code, width, 1)
        expected = rows.tolist() if hasattr(rows, "tolist") else rows
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_packs_long_singleton_color_spans(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        width = 192
        rgb = b"".join(bytes(palette[x % 16]) for x in range(width))

        code, rows = encode_pen_frame_record(
            rgb, width, 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )

        packed_marker = BW_COMPACT_ALPHABET[34] + BW_COMPACT_ALPHABET[17]
        self.assertTrue(code.startswith("C017"))
        self.assertIn(packed_marker, code[4:])
        self.assertLess(len(code[4:]), width)
        decoded, is_keyframe = decode_pen_frame_record(code, width, 1)
        expected = rows.tolist() if hasattr(rows, "tolist") else rows
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_packs_mixed_runs_when_smaller_than_rle(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        # Includes a repeated pair followed by many one-pixel color changes.
        pattern = [0, 0] + list(range(1, 16)) + list(range(7))
        width = len(pattern)
        rgb = b"".join(bytes(palette[index]) for index in pattern)

        code, rows = encode_pen_frame_record(
            rgb, width, 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )

        packed_marker = BW_COMPACT_ALPHABET[34] + BW_COMPACT_ALPHABET[17]
        self.assertIn(packed_marker, code[4:])
        self.assertLess(len(code[4:]), width)
        decoded, is_keyframe = decode_pen_frame_record(code, width, 1)
        expected = rows.tolist() if hasattr(rows, "tolist") else rows
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_keeps_short_repeated_runs_as_rle(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        pattern = [index for index in range(12) for _ in range(2)]
        width = len(pattern)
        rgb = b"".join(bytes(palette[index]) for index in pattern)

        code, rows = encode_pen_frame_record(
            rgb, width, 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )

        packed_marker = BW_COMPACT_ALPHABET[34] + BW_COMPACT_ALPHABET[17]
        self.assertNotIn(packed_marker, code[4:])
        self.assertEqual(len(code[4:]), 12)
        decoded, is_keyframe = decode_pen_frame_record(code, width, 1)
        expected = rows.tolist() if hasattr(rows, "tolist") else rows
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_selects_local_palette_bit_depths(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        cases = (
            (2, 1, BW_COMPACT_ALPHABET[18]),
            (4, 2, BW_COMPACT_ALPHABET[19]),
            (8, 3, BW_COMPACT_ALPHABET[20]),
        )
        for color_count, token, expected_marker in cases:
            with self.subTest(color_count=color_count):
                pattern = [index % color_count for index in range(120)]
                rgb = b"".join(bytes(palette[index]) for index in pattern)
                code, rows = encode_pen_frame_record(
                    rgb, len(pattern), 1, palette="color16", scale=1,
                    color_palette=palette, color_lookup=lookup,
                )
                packed_marker = (
                    BW_COMPACT_ALPHABET[34] + expected_marker
                )
                self.assertIn(packed_marker, code[4:])
                decoded, is_keyframe = decode_pen_frame_record(
                    code, len(pattern), 1
                )
                expected = rows.tolist() if hasattr(rows, "tolist") else rows
                self.assertTrue(is_keyframe)
                self.assertEqual(decoded, expected)

    def test_color16_local_palette_delta_round_trip(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        width = 120
        original = b"".join(bytes(palette[index % 2]) for index in range(width))
        _first, previous_rows = encode_pen_frame_record(
            original, width, 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        changed = bytearray(original)
        for index in range(30, 90):
            changed[index * 3:index * 3 + 3] = bytes(palette[(index + 1) % 2])
        second, current_rows = encode_pen_frame_record(
            bytes(changed), width, 1, palette="color16", scale=1,
            previous_rows=previous_rows,
            color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(second.startswith("E017"))
        self.assertIn(
            BW_COMPACT_ALPHABET[34] + BW_COMPACT_ALPHABET[18],
            second[4:],
        )
        previous = previous_rows.tolist() if hasattr(previous_rows, "tolist") else previous_rows
        expected = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
        decoded, is_keyframe = decode_pen_frame_record(
            second, width, 1, previous_rows=previous
        )
        self.assertFalse(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_mixed_bit_depths_fall_back_without_size_regression(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        pattern = [index % 16 for index in range(120)]
        rgb = b"".join(bytes(palette[index]) for index in pattern)
        code, rows = encode_pen_frame_record(
            rgb, len(pattern), 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        decoded, is_keyframe = decode_pen_frame_record(code, len(pattern), 1)
        expected = rows.tolist() if hasattr(rows, "tolist") else rows
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, expected)
        self.assertNotIn(
            BW_COMPACT_ALPHABET[34] + BW_COMPACT_ALPHABET[18],
            code[4:],
        )

    def test_color16_packed_span_works_inside_temporal_delta(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        width = 240
        original = b"".join(bytes(palette[x % 16]) for x in range(width))
        _first, previous_rows = encode_pen_frame_record(
            original, width, 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )

        changed = bytearray(original)
        for x in range(64, 128):
            changed[x * 3:x * 3 + 3] = bytes(palette[(x + 5) % 16])

        second, current_rows = encode_pen_frame_record(
            bytes(changed), width, 1, palette="color16", scale=1,
            previous_rows=previous_rows,
            color_palette=palette, color_lookup=lookup,
        )
        previous = previous_rows.tolist() if hasattr(previous_rows, "tolist") else previous_rows
        expected = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
        packed_marker = BW_COMPACT_ALPHABET[34] + BW_COMPACT_ALPHABET[17]

        self.assertTrue(second.startswith("E017"))
        self.assertIn(packed_marker, second[4:])
        decoded, is_keyframe = decode_pen_frame_record(
            second, width, 1, previous_rows=previous
        )
        self.assertFalse(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_unchanged_rows_use_one_symbol_delta_skip(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        width, height = 48, 3
        original = b"".join(
            bytes(palette[(x + y) % 4])
            for y in range(height)
            for x in range(width)
        )
        _first, previous_rows = encode_pen_frame_record(
            original, width, height, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        changed = bytearray(original)
        changed[(width + 21) * 3:(width + 21) * 3 + 3] = bytes(palette[7])
        second, current_rows = encode_pen_frame_record(
            bytes(changed), width, height, palette="color16", scale=1,
            previous_rows=previous_rows,
            color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(second.startswith("E017"))
        self.assertGreaterEqual(second[4:].count(BW_COMPACT_ALPHABET[35]), 2)
        previous = previous_rows.tolist() if hasattr(previous_rows, "tolist") else previous_rows
        expected = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
        decoded, is_keyframe = decode_pen_frame_record(
            second, width, height, previous_rows=previous
        )
        self.assertFalse(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_identical_frame_uses_compact_repeat_marker(self):
        palette = [
            (index * 17, (index * 29) % 256, (255 - index * 11) % 256)
            for index in range(16)
        ]
        lookup = _build_color16_lookup(palette)
        width = 120
        rgb = b"".join(bytes(palette[index % 2]) for index in range(width))
        first, previous_rows = encode_pen_frame_record(
            rgb, width, 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        second, current_rows = encode_pen_frame_record(
            rgb, width, 1, palette="color16", scale=1,
            previous_rows=previous_rows,
            color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(first.startswith("C017"))
        self.assertEqual(second, "R017")
        previous = previous_rows.tolist() if hasattr(previous_rows, "tolist") else previous_rows
        expected = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
        decoded, is_keyframe = decode_pen_frame_record(
            second, width, 1, previous_rows=previous
        )
        self.assertFalse(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_delta_short_skip_run_round_trip(self):
        palette = [(index * 16 + 8, 8, 8) for index in range(16)]
        lookup = _build_color16_lookup(palette)
        width = 32
        original = b"".join(bytes(palette[index % 16]) for index in range(width))
        _first, previous_rows = encode_pen_frame_record(
            original, width, 1, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        changed = bytearray(original)
        changed[2 * 3:3 * 3] = bytes(palette[7])
        second, current_rows = encode_pen_frame_record(
            bytes(changed), width, 1, palette="color16", scale=1,
            previous_rows=previous_rows,
            color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(second.startswith("E017"))
        previous = previous_rows.tolist() if hasattr(previous_rows, "tolist") else previous_rows
        decoded, is_keyframe = decode_pen_frame_record(
            second, width, 1, previous_rows=previous
        )
        expected = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
        self.assertFalse(is_keyframe)
        self.assertEqual(decoded, expected)

    def test_color16_keyframe_and_temporal_delta_round_trip(self):
        palette = [
            (0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255),
            (255, 255, 0), (255, 0, 255), (0, 255, 255), (255, 255, 255),
            (128, 0, 0), (0, 128, 0), (0, 0, 128), (128, 128, 0),
            (128, 0, 128), (0, 128, 128), (128, 128, 128), (220, 220, 220),
        ]
        lookup = _build_color16_lookup(palette)
        width, height = 16, 2
        first_rgb = bytearray()
        for y in range(height):
            for x in range(width):
                color = palette[(x + y) % 16]
                first_rgb.extend(color)
        first, previous_rows = encode_pen_frame_record(
            bytes(first_rgb), width, height, palette="color16", scale=1,
            color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(first.startswith("C017"))

        second_rgb = bytearray(first_rgb)
        second_rgb[5 * 3:5 * 3 + 3] = bytes(palette[7])
        second, current_rows = encode_pen_frame_record(
            bytes(second_rgb), width, height, palette="color16", scale=1,
            previous_rows=previous_rows, color_palette=palette, color_lookup=lookup,
        )
        self.assertTrue(second.startswith(("C017", "E017")))
        old_rows = previous_rows.tolist() if hasattr(previous_rows, "tolist") else previous_rows
        restored, is_keyframe = decode_pen_frame_record(
            second, width, height, previous_rows=old_rows
        )
        expected = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
        self.assertEqual(restored, expected)
        self.assertIn(is_keyframe, (True, False))

    def test_default_builder_preserves_color_palette_in_project(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "color.vtsb3"
            output = root / "color.sb3"
            frames = []
            for _frame in range(3):
                data = bytearray()
                colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
                for y in range(360):
                    for x in range(480):
                        data.extend(colors[(x // 120) % 4])
                frames.append(bytes(data))
            self.make_vtsb3(source, frames)
            result = build_pen_sb3(source, output)
            with zipfile.ZipFile(output) as archive:
                project = json.loads(archive.read("project.json"))
            stage = project["targets"][0]
            palette_entry = next(item for item in stage["lists"].values() if item[0] == "color palette")
            video_entry = next(item for item in stage["lists"].values() if item[0] == "video data")
            self.assertEqual(len(palette_entry[1]), 16)
            self.assertTrue(video_entry[1][0].startswith("C017"))
            self.assertEqual(video_entry[1][1], "R017")
            # Frame 3 is a VTSB3 keyframe (interval=2), but Pen remains a
            # sequential delta stream and can still reuse the identical frame.
            self.assertEqual(video_entry[1][2], "R017")
            stage_variable_names = {entry[0] for entry in stage["variables"].values()}
            self.assertIn("length multiplier", stage_variable_names)
            self.assertIn("length continuation", stage_variable_names)
            blocks = project["targets"][1]["blocks"]
            opcodes = {block["opcode"] for block in blocks.values()}
            self.assertIn("operator_gt", opcodes)
            self.assertIn("operator_mod", opcodes)
            self.assertIn("control_repeat_until", opcodes)
            self.assertIn("data_replaceitemoflist", opcodes)
            self.assertIn("operator_lt", opcodes)
            self.assertIn("operator_not", opcodes)
            self.assertIn("packed palette", {entry[0] for entry in stage["lists"].values()})
            stage_variable_names = {entry[0] for entry in stage["variables"].values()}
            self.assertIn("packed map count", stage_variable_names)
            self.assertIn("packed map index", stage_variable_names)
            self.assertEqual(result.palette, "color16")
            _validate_project(project, 3)

class BWCompactEncodingTests(unittest.TestCase):
    @staticmethod
    def make_bw_rgb(rows: list[list[int]]) -> bytes:
        return bytes(
            channel
            for row in rows
            for value in row
            for channel in ((255, 255, 255) if value else (0, 0, 0))
        )

    def test_legacy_bw_compact_round_trip_with_short_and_extended_runs(self):
        rows = [
            [0] * 30 + [1] * 40 + [0] * 50 + [1] * 60 + [0] * 60,
            [1] * 80 + [0] * 90 + [1] * 70,
        ]
        width = len(rows[0])
        code = "B001" + _encode_bw_compact_rows(rows, width, len(rows))
        self.assertEqual(len(BW_COMPACT_ALPHABET), 64)
        self.assertEqual(len(set(BW_COMPACT_ALPHABET)), 64)
        decoded, is_keyframe = decode_pen_frame_record(code, width, len(rows))
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, rows)

    def test_legacy_bw_compact_is_smaller_than_legacy_rle_for_long_runs(self):
        rows = [[0] * 30 + [1] * 40 + [0] * 50 + [1] * 60 + [0] * 60]
        compact = "B001" + _encode_bw_compact_rows(rows, 240, 1)
        rgb = self.make_bw_rgb(rows)
        legacy = encode_pen_frame(rgb, 240, 1, palette="bw", scale=1)
        self.assertLess(len(compact), len(legacy) // 2)

    def test_bw_hybrid_uses_b001_keyframe_and_d001_for_sparse_changes(self):
        rows = [[0, 1] * 120 for _ in range(4)]
        changed = [row.copy() for row in rows]
        changed[0][120] = 1 - changed[0][120]
        width = len(rows[0])

        keyframe, previous_rows = encode_pen_frame_record(
            self.make_bw_rgb(rows), width, len(rows),
            palette="bw", scale=1, force_keyframe=True,
        )
        self.assertTrue(keyframe.startswith("B001"))
        decoded_key, is_key = decode_pen_frame_record(keyframe, width, len(rows))
        self.assertTrue(is_key)
        self.assertEqual(decoded_key, rows)

        delta, current_rows = encode_pen_frame_record(
            self.make_bw_rgb(changed), width, len(changed),
            palette="bw", scale=1, previous_rows=previous_rows,
        )
        self.assertTrue(delta.startswith("D002"))
        decoded, is_keyframe = decode_pen_frame_record(
            delta, width, len(changed), previous_rows
        )
        self.assertFalse(is_keyframe)
        self.assertEqual(decoded, changed)
        self.assertEqual(current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows, changed)

    def test_bw_hybrid_references_identical_frames(self):
        rows = [[0, 1, 1, 0] * 30 for _ in range(3)]
        _first, previous_rows = encode_pen_frame_record(
            self.make_bw_rgb(rows), 120, 3, palette="bw", scale=1
        )
        same, _same_rows = encode_pen_frame_record(
            self.make_bw_rgb(rows), 120, 3, palette="bw", scale=1,
            previous_rows=previous_rows,
        )
        self.assertEqual(same, "R002")
        decoded, is_keyframe = decode_pen_frame_record(
            same, 120, 3, previous_rows
        )
        self.assertFalse(is_keyframe)
        self.assertEqual(decoded, rows)

    def test_bw_hybrid_falls_back_to_b001_for_dense_changes(self):
        rows = [[0, 1] * 120 for _ in range(4)]
        inverted = [[1 - value for value in row] for row in rows]
        width = len(rows[0])
        _first, previous_rows = encode_pen_frame_record(
            self.make_bw_rgb(rows), width, len(rows), palette="bw", scale=1
        )
        full, current_rows = encode_pen_frame_record(
            self.make_bw_rgb(inverted), width, len(rows), palette="bw",
            scale=1, previous_rows=previous_rows,
        )
        self.assertTrue(full.startswith("B001"))
        decoded, is_keyframe = decode_pen_frame_record(full, width, len(rows))
        self.assertTrue(is_keyframe)
        self.assertEqual(decoded, inverted)
        self.assertEqual(
            current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows,
            inverted,
        )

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
            self.assertEqual(len(stage["lists"]), 4)
            self.assertEqual(next(iter(stage["lists"].values()))[0], "video data")
            self.assertEqual(
                next(item for item in stage["lists"].values() if item[0] == "codec alphabet")[1],
                list(BW_COMPACT_ALPHABET),
            )
            self.assertEqual(
                len(next(item for item in stage["lists"].values() if item[0] == "color palette")[1]),
                16,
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
            self.assertNotIn("sensing_resettimer", opcodes)
            self.assertIn("operator_add", opcodes)
            self.assertIn("operator_multiply", opcodes)
            stage_variable_names = {entry[0] for entry in stage["variables"].values()}
            self.assertIn("start time", stage_variable_names)
            self.assertIn("deadline", stage_variable_names)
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

    def test_bw_build_uses_hybrid_codec_and_both_native_players(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "bw.vtsb3"
            output = root / "bw.sb3"
            self.make_vtsb3(source, [make_frame(0), make_frame(0), make_frame(1)])

            result = build_pen_sb3(source, output, palette="bw")
            with zipfile.ZipFile(output) as archive:
                project = json.loads(archive.read("project.json"))

            stage, sprite = project["targets"]
            list_entries = list(stage["lists"].values())
            video_entry = next(item for item in list_entries if item[0] == "video data")
            alphabet_entry = next(item for item in list_entries if item[0] == "codec alphabet")
            palette_entry = next(item for item in list_entries if item[0] == "color palette")
            self.assertEqual(alphabet_entry[1], list(BW_COMPACT_ALPHABET))
            self.assertEqual(palette_entry[1], ["#000000", "#ffffff"])
            self.assertEqual(len(video_entry[1]), 3)
            self.assertTrue(video_entry[1][0].startswith("B001"))
            self.assertEqual(video_entry[1][1], "R002")
            self.assertTrue(video_entry[1][2].startswith(("B001", "D002")))
            opcodes = {block["opcode"] for block in sprite["blocks"].values()}
            self.assertIn("data_itemnumoflist", opcodes)
            self.assertIn("data_itemoflist", opcodes)
            self.assertIn("operator_mathop", opcodes)
            proccodes = {
                block.get("mutation", {}).get("proccode")
                for block in sprite["blocks"].values()
                if block.get("opcode") == "procedures_prototype"
            }
            self.assertIn("draw B001 frame width %s height %s pixel %s code %s", proccodes)
            self.assertIn("draw compact frame width %s height %s pixel %s code %s", proccodes)
            self.assertIn("draw frame width %s height %s pixel %s code %s", proccodes)
            self.assertTrue(any(
                block.get("opcode") == "operator_letter_of"
                for block in sprite["blocks"].values()
            ))
            self.assertEqual(result.palette, "bw")
            _validate_project(project, 3)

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
            start_time_sets = [
                block for block in blocks.values()
                if block["opcode"] == "data_setvariableto"
                and block.get("fields", {}).get("VARIABLE", [None])[0] == "start time"
            ]
            self.assertEqual(len(start_time_sets), 1)
            self.assertNotIn("sensing_resettimer", opcodes)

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
