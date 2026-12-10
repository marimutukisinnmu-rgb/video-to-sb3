"""Build a native Scratch project that renders VTSB3 using only Scratch Pen blocks."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from .container import VTSB3Reader

STAGE_WIDTH = 480
STAGE_HEIGHT = 360
PROJECT_VM_VERSION = "16.0.1"
BLANK_STAGE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="480" height="360" '
    b'viewBox="0 0 480 360"><rect width="480" height="360" fill="#ffffff"/></svg>'
)
TRANSPARENT_SPRITE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1" '
    b'viewBox="0 0 1 1"><rect width="1" height="1" fill="#000000" fill-opacity="0"/></svg>'
)

ProgressCallback = Callable[[int, int, int], None]
DEFAULT_PROJECT_JSON_LIMIT = 5 * 1024 * 1024


class PenSB3Error(ValueError):
    """Raised when a Pen-only Scratch project cannot be built."""


@dataclass(frozen=True)
class PenSB3Result:
    output_path: Path
    frame_count: int
    width: int
    height: int
    fps: Fraction
    encoded_data_bytes: int
    project_json_bytes: int
    output_bytes: int
    palette: str
    pixel_size: int


def _numpy():
    try:
        import numpy as np
    except ImportError:
        return None
    return np


def _quantize_rgb(
    rgb: bytes,
    width: int,
    height: int,
    *,
    palette: str = "three-tone",
    threshold: int = 128,
    scale: int = 1,
) -> tuple[Any, int, int]:
    """Convert RGB24 to a NumPy array or list of Pen palette indices."""
    if not isinstance(scale, int) or isinstance(scale, bool) or scale < 1:
        raise PenSB3Error("scaleは1以上の整数で指定してください。")
    if width < 1 or height < 1 or width % scale or height % scale:
        raise PenSB3Error("scaleは幅・高さを割り切れる正の整数にしてください。")
    if palette not in {"bw", "three-tone", "ordered"}:
        raise PenSB3Error(f"未対応のPenパレットです: {palette}")
    if not 0 <= threshold <= 255:
        raise PenSB3Error("thresholdは0〜255で指定してください。")
    expected = width * height * 3
    if len(rgb) != expected:
        raise PenSB3Error(f"RGB24データサイズが不正です: {len(rgb)} != {expected}")

    out_width = width // scale
    out_height = height // scale
    np = _numpy()
    if np is not None:
        pixels = np.frombuffer(rgb, dtype=np.uint8).reshape(height, width, 3)
        if scale > 1:
            pixels = pixels.reshape(
                out_height, scale, out_width, scale, 3
            ).astype(np.uint32).mean(axis=(1, 3)).astype(np.uint8)
        # Integer BT.601 luma approximation, matching the usual RGB-to-gray weighting.
        p = pixels.astype(np.uint16)
        luma = ((p[:, :, 0] * 77 + p[:, :, 1] * 150 + p[:, :, 2] * 29) >> 8).astype(np.uint8)

        if palette == "bw":
            quantized = (luma >= threshold).astype(np.uint8)
        elif palette == "three-tone":
            quantized = np.where(luma < 85, 0, np.where(luma >= 170, 1, 2)).astype(np.uint8)
        else:
            # 4x4 ordered Bayer dithering. It stays monochrome and preserves more texture.
            bayer = np.array(
                [[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]],
                dtype=np.uint16,
            )
            thresholds = (bayer[np.arange(out_height)[:, None] % 4,
                                 np.arange(out_width)[None, :] % 4] * 16 + 8)
            quantized = (luma.astype(np.uint16) >= thresholds).astype(np.uint8)
        return quantized, out_width, out_height

    # Dependency-free fallback. This is correct but slower for long videos.
    result: list[list[int]] = []
    for y in range(out_height):
        row: list[int] = []
        for x in range(out_width):
            total_r = total_g = total_b = 0
            for dy in range(scale):
                for dx in range(scale):
                    offset = (((y * scale + dy) * width) + (x * scale + dx)) * 3
                    total_r += rgb[offset]
                    total_g += rgb[offset + 1]
                    total_b += rgb[offset + 2]
            count = scale * scale
            r, g, b = total_r // count, total_g // count, total_b // count
            luma = (77 * r + 150 * g + 29 * b) >> 8
            if palette == "bw":
                value = int(luma >= threshold)
            elif palette == "three-tone":
                value = 0 if luma < 85 else (1 if luma >= 170 else 2)
            else:
                matrix = ((0, 8, 2, 10), (12, 4, 14, 6), (3, 11, 1, 9), (15, 7, 13, 5))
                value = int(luma >= matrix[y % 4][x % 4] * 16 + 8)
            row.append(value)
        result.append(row)
    return result, out_width, out_height


def encode_pen_frame(
    rgb: bytes,
    width: int,
    height: int,
    *,
    palette: str = "three-tone",
    threshold: int = 128,
    scale: int = 1,
) -> str:
    """Encode one frame as row-wise color + 3-digit horizontal-run records.

    Each run is four characters: palette index (0/1/2) plus a zero-padded width.
    Rows end in `///`; a single space follows between rows so the Scratch player
    can skip one four-character separator slot, exactly like the reference project.
    """
    rows, out_width, out_height = _quantize_rgb(
        rgb, width, height, palette=palette, threshold=threshold, scale=scale
    )
    if out_width > 999:
        raise PenSB3Error("RLE形式は1行999ピクセルまでです。")
    encoded_rows: list[str] = []
    np = _numpy()
    for row in rows:
        if np is not None and isinstance(row, np.ndarray):
            boundaries = np.flatnonzero(row[1:] != row[:-1]) + 1
            starts = np.concatenate((np.array([0]), boundaries))
            ends = np.concatenate((boundaries, np.array([out_width])))
            parts = [
                f"{int(row[int(start)])}{int(end - start):03d}"
                for start, end in zip(starts, ends)
            ]
        else:
            parts = []
            start = 0
            current = int(row[0])
            for x in range(1, out_width):
                value = int(row[x])
                if value != current:
                    parts.append(f"{current}{x - start:03d}")
                    current = value
                    start = x
            parts.append(f"{current}{out_width - start:03d}")
        encoded_rows.append("".join(parts) + "///")
    return " ".join(encoded_rows)


def decode_pen_frame(code: str, width: int, height: int) -> list[list[int]]:
    """Decode the reference 4-character row RLE into palette indices for tests."""
    rows = [part.strip() for part in code.split("///") if part.strip()]
    if len(rows) != height:
        raise PenSB3Error(f"RLEの行数が一致しません: {len(rows)} != {height}")
    decoded: list[list[int]] = []
    for y, row in enumerate(rows):
        if len(row) % 4:
            raise PenSB3Error(f"RLE行{y}の文字数が4の倍数ではありません。")
        pixels: list[int] = []
        for pos in range(0, len(row), 4):
            color_char = row[pos]
            if color_char not in "012":
                raise PenSB3Error(f"RLE行{y}に不正な色コードがあります: {color_char}")
            run_text = row[pos + 1:pos + 4]
            if not run_text.isdigit():
                raise PenSB3Error(f"RLE行{y}に不正なラン長があります: {run_text}")
            run = int(run_text)
            if run < 1:
                raise PenSB3Error("RLEのラン長は1以上である必要があります。")
            pixels.extend([int(color_char)] * run)
        if len(pixels) != width:
            raise PenSB3Error(f"RLE行{y}の幅が一致しません: {len(pixels)} != {width}")
        decoded.append(pixels)
    return decoded
