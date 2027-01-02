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
DEFAULT_PROJECT_JSON_LIMIT = 5_000_000

# 64 distinct symbols that remain unique under Scratch's case-insensitive
# list-item comparison. Quotes, backslashes, and whitespace are excluded.
BW_COMPACT_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ!#$%&'()*+,-./:;<=>?@[]^_{|~"
COLOR16_COUNT = 16
COLOR16_ESCAPE = 34
COLOR16_SKIP = 16
BW_DELTA_ROW_SKIP = 35
COLOR16_PACKED = 17
COLOR16_PACKED_1BIT = 18
COLOR16_PACKED_2BIT = 19
COLOR16_PACKED_3BIT = 20
COLOR16_ROW_SKIP = 35
COLOR16_TILE_SKIP = 36
COLOR16_TILE_SIZE = 8
COLOR16_PACK_MIN_PIXELS = 12
COLOR16_RUNTIME_SKIP = -1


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
    if palette not in {"color16", "bw", "three-tone", "ordered"}:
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
            )
            pixels = np.floor(pixels.astype(np.float64).mean(axis=(1, 3)) + 0.5).astype(np.uint8)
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
            half = count // 2
            r, g, b = (total_r + half) // count, (total_g + half) // count, (total_b + half) // count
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


def _encode_palette_rows(
    rows: Any,
    out_width: int,
    *,
    previous_rows: Any = None,
) -> str:
    """Encode palette rows as RLE; token 3 marks pixels copied from the prior frame."""
    encoded_rows: list[str] = []
    np = _numpy()
    for y, row in enumerate(rows):
        previous_row = None if previous_rows is None else previous_rows[y]
        if np is not None and isinstance(row, np.ndarray):
            if previous_row is None:
                tokens = row
            else:
                tokens = np.where(row == np.asarray(previous_row, dtype=np.uint8), 3, row).astype(np.uint8)
            boundaries = np.flatnonzero(tokens[1:] != tokens[:-1]) + 1
            starts = np.concatenate((np.array([0]), boundaries))
            ends = np.concatenate((boundaries, np.array([out_width])))
            parts = [
                f"{int(tokens[int(start)])}{int(end - start):03d}"
                for start, end in zip(starts, ends)
            ]
        else:
            parts = []
            start = 0
            current = (
                3 if previous_row is not None and int(row[0]) == int(previous_row[0])
                else int(row[0])
            )
            for x in range(1, out_width):
                value = int(row[x])
                token = 3 if previous_row is not None and value == int(previous_row[x]) else value
                if token != current:
                    parts.append(f"{current}{x - start:03d}")
                    current = token
                    start = x
            parts.append(f"{current}{out_width - start:03d}")
        encoded_rows.append("".join(parts) + "///")
    return " ".join(encoded_rows)


def encode_pen_frame(
    rgb: bytes,
    width: int,
    height: int,
    *,
    palette: str = "three-tone",
    threshold: int = 128,
    scale: int = 1,
) -> str:
    """Encode one complete frame as row-wise color + 3-digit horizontal-run records."""
    rows, out_width, _out_height = _quantize_rgb(
        rgb, width, height, palette=palette, threshold=threshold, scale=scale
    )
    if out_width > 999:
        raise PenSB3Error("RLE形式は幅999ピクセルまでです。")
    return _encode_palette_rows(rows, out_width)




def _build_adaptive_color16_palette(
    source: str | Path,
    *,
    scale: int,
    sample_count: int = 16,
) -> list[tuple[int, int, int]]:
    """Build a deterministic 16-color median-cut palette from evenly spaced frames."""
    histogram: dict[tuple[int, int, int], int] = {}
    with VTSB3Reader(source) as reader:
        header = reader.header
        if header.width % scale or header.height % scale:
            raise PenSB3Error("scaleはVTSB3の幅と高さを割り切れる値にしてください。")
        out_width = header.width // scale
        out_height = header.height // scale
        sample_indices = {
            round(i * (header.frame_count - 1) / max(1, sample_count - 1))
            for i in range(min(sample_count, header.frame_count))
        }
        for frame_index, rgb in enumerate(reader.frames()):
            if frame_index not in sample_indices:
                continue
            for y in range(0, out_height, 2):
                for x in range(0, out_width, 2):
                    total_r = total_g = total_b = 0
                    for dy in range(scale):
                        for dx in range(scale):
                            offset = (((y * scale + dy) * header.width) + (x * scale + dx)) * 3
                            total_r += rgb[offset]
                            total_g += rgb[offset + 1]
                            total_b += rgb[offset + 2]
                    count = scale * scale
                    color = (
                        (total_r + count // 2) // count,
                        (total_g + count // 2) // count,
                        (total_b + count // 2) // count,
                    )
                    histogram[color] = histogram.get(color, 0) + 1

    if not histogram:
        raise PenSB3Error("カラー変換用のサンプル画素を取得できませんでした。")

    # Weighted median cut. A box is a list of (RGB, population) pairs.
    boxes: list[list[tuple[tuple[int, int, int], int]]] = [list(histogram.items())]
    while len(boxes) < COLOR16_COUNT:
        candidates: list[tuple[int, int, int]] = []
        for index, box in enumerate(boxes):
            if len(box) < 2:
                continue
            ranges = [
                max(item[0][channel] for item in box)
                - min(item[0][channel] for item in box)
                for channel in range(3)
            ]
            population = sum(item[1] for item in box)
            channel = max(range(3), key=lambda c: ranges[c])
            score = ranges[channel] * max(1, population)
            candidates.append((score, index, channel))
        if not candidates:
            break

        _score, box_index, channel = max(candidates)
        box = boxes.pop(box_index)
        ordered = sorted(box, key=lambda item: item[0][channel])
        half_population = max(1, sum(item[1] for item in ordered) // 2)
        accumulated = 0
        split_at = 1
        for position, item in enumerate(ordered[:-1], start=1):
            accumulated += item[1]
            if accumulated >= half_population:
                split_at = position
                break
        boxes.insert(box_index, ordered[split_at:])
        boxes.insert(box_index, ordered[:split_at])

    palette_with_population: list[tuple[tuple[int, int, int], int]] = []
    for box in boxes:
        population = sum(count for _color, count in box)
        average = tuple(
            (sum(color[channel] * count for color, count in box) + population // 2)
            // population
            for channel in range(3)
        )
        palette_with_population.append((average, population))

    # Low palette ids become low alphabet positions in Scratch's token lookup.
    palette_with_population.sort(key=lambda item: (-item[1], item[0]))
    palette = [color for color, _population in palette_with_population]
    while len(palette) < COLOR16_COUNT:
        palette.append(palette[-1])
    return palette[:COLOR16_COUNT]


def _build_color16_lookup(
    palette: list[tuple[int, int, int]],
) -> list[int]:
    """Build a 16x16x16 RGB lookup table for fast palette mapping."""
    if len(palette) != COLOR16_COUNT:
        raise PenSB3Error(f"カラー16色パレットは{COLOR16_COUNT}色必要です。")
    lookup: list[int] = []
    for red_bin in range(16):
        red = red_bin * 16 + 8
        for green_bin in range(16):
            green = green_bin * 16 + 8
            for blue_bin in range(16):
                blue = blue_bin * 16 + 8
                best_index = min(
                    range(COLOR16_COUNT),
                    key=lambda index: (
                        (red - palette[index][0]) ** 2
                        + (green - palette[index][1]) ** 2
                        + (blue - palette[index][2]) ** 2
                    ),
                )
                lookup.append(best_index)
    return lookup


def _quantize_color16(
    rgb: bytes,
    width: int,
    height: int,
    *,
    scale: int,
    lookup: list[int],
) -> tuple[Any, int, int]:
    """Downsample RGB24 and map it to an adaptive 16-color palette."""
    if width < 1 or height < 1 or width % scale or height % scale:
        raise PenSB3Error("scaleは幅・高さを割り切れる正の整数にしてください。")
    if len(rgb) != width * height * 3:
        raise PenSB3Error("RGB24データサイズが不正です。")
    if len(lookup) != 4096:
        raise PenSB3Error("カラー16色の変換テーブルが不正です。")
    out_width, out_height = width // scale, height // scale
    np = _numpy()
    if np is not None:
        pixels = np.frombuffer(rgb, dtype=np.uint8).reshape(height, width, 3)
        if scale > 1:
            pixels = pixels.reshape(out_height, scale, out_width, scale, 3)
            pixels = np.floor(
                pixels.astype(np.float32).mean(axis=(1, 3)) + 0.5
            ).astype(np.uint8)
        indices = (
            (pixels[:, :, 0].astype(np.uint16) >> 4) * 256
            + (pixels[:, :, 1].astype(np.uint16) >> 4) * 16
            + (pixels[:, :, 2].astype(np.uint16) >> 4)
        )
        return np.take(np.asarray(lookup, dtype=np.uint8), indices), out_width, out_height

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
            red = ((total_r + count // 2) // count) >> 4
            green = ((total_g + count // 2) // count) >> 4
            blue = ((total_b + count // 2) // count) >> 4
            row.append(lookup[red * 256 + green * 16 + blue])
        result.append(row)
    return result, out_width, out_height


def _encode_color16_rows(
    rows: Any,
    width: int,
    *,
    previous_rows: Any = None,
) -> str:
    """Encode color16 using cost-selected RLE, local palettes, and 4-bit packing."""
    symbols = BW_COMPACT_ALPHABET
    encoded: list[str] = []

    # (token, bits per pixel, maximum local colors, pixels per symbol)
    # 1/2/3 bpp modes are useful for flat or locally limited-color regions.
    packing_modes = (
        (COLOR16_PACKED_1BIT, 1, 2, 6),
        (COLOR16_PACKED_2BIT, 2, 4, 3),
        (COLOR16_PACKED_3BIT, 3, 8, 2),
        (COLOR16_PACKED, 4, 16, 3),
    )

    # A tile is eligible only when every pixel in its 8x8 area is unchanged.
    # The row-oriented Scratch renderer consumes one compact marker per tile row.
    unchanged_tiles: list[list[bool]] | None = None
    if previous_rows is not None:
        tile_size = COLOR16_TILE_SIZE
        tile_rows = len(rows) // tile_size
        tile_columns = width // tile_size
        if tile_rows and tile_columns:
            np = _numpy()
            if np is not None:
                current_array = np.asarray(rows, dtype=np.uint8)
                previous_array = np.asarray(previous_rows, dtype=np.uint8)
                current_tiles = current_array[
                    :tile_rows * tile_size, :tile_columns * tile_size
                ].reshape(tile_rows, tile_size, tile_columns, tile_size)
                previous_tiles = previous_array[
                    :tile_rows * tile_size, :tile_columns * tile_size
                ].reshape(tile_rows, tile_size, tile_columns, tile_size)
                tile_matches = np.all(
                    current_tiles == previous_tiles, axis=(1, 3)
                )
                # Keep the result as a compact 2D boolean matrix. Building a
                # Python set of thousands of coordinate tuples for every
                # frame was needlessly expensive.
                unchanged_tiles = tile_matches.tolist()
            else:
                current_all = [
                    row.tolist() if hasattr(row, "tolist") else row
                    for row in rows
                ]
                previous_all = [
                    row.tolist() if hasattr(row, "tolist") else row
                    for row in previous_rows
                ]
                unchanged_tiles = [
                    [False] * tile_columns for _ in range(tile_rows)
                ]
                for tile_y in range(tile_rows):
                    y0 = tile_y * tile_size
                    for tile_x in range(tile_columns):
                        x0 = tile_x * tile_size
                        unchanged_tiles[tile_y][tile_x] = all(
                            int(current_all[y][x]) == int(previous_all[y][x])
                            for y in range(y0, y0 + tile_size)
                            for x in range(x0, x0 + tile_size)
                        )

    def token_at(values: Any, previous_values: Any, position: int) -> int:
        value = int(values[position])
        if previous_values is not None and value == int(previous_values[position]):
            return COLOR16_SKIP
        return value

    def append_run_length(run_length: int) -> None:
        if run_length <= 65:
            encoded.append(symbols[run_length - 3])
            return
        extra = run_length - 66
        encoded.append(symbols[63])
        while True:
            digit = extra & 0x1F
            extra >>= 5
            if extra:
                digit |= 0x20
            encoded.append(symbols[digit])
            if not extra:
                break

    def run_length_symbol_count(run_length: int) -> int:
        if run_length <= 65:
            return 1
        extra = run_length - 66
        digit_count = 1
        while extra >= 32:
            extra >>= 5
            digit_count += 1
        return 1 + digit_count

    def rle_symbol_count(
        values: Any,
        previous_values: Any,
        start: int,
        end: int,
    ) -> int:
        count = 0
        position = start
        while position < end:
            token = token_at(values, previous_values, position)
            run_end = position + 1
            while (
                run_end < end
                and token_at(values, previous_values, run_end) == token
            ):
                run_end += 1
            run_length = run_end - position
            count += (
                1 if run_length <= 2
                else 2 + run_length_symbol_count(run_length)
            )
            position = run_end
        return count

    def append_packed_span(
        values: Any,
        previous_values: Any,
        start: int,
        pixel_count: int,
        mode: tuple[int, int, int, int],
        palette_map: list[int],
    ) -> None:
        token_code, bits_per_pixel, max_colors, pixels_per_symbol = mode
        encoded.extend((symbols[COLOR16_ESCAPE], symbols[token_code]))
        append_run_length(pixel_count)

        if bits_per_pixel < 4:
            # Store the local-to-global palette table as raw 4-bit palette IDs.
            encoded.extend(symbols[color] for color in palette_map)
            encoded.extend(
                symbols[0] for _ in range(max_colors - len(palette_map))
            )
            local_lookup = {color: index for index, color in enumerate(palette_map)}
            for offset in range(start, start + pixel_count, pixels_per_symbol):
                packed = 0
                for position in range(offset, offset + pixels_per_symbol):
                    local_index = local_lookup[token_at(values, previous_values, position)]
                    packed = (packed << bits_per_pixel) | local_index
                encoded.append(symbols[packed])
            return

        # Full 16-color mode: three 4-bit palette IDs fit in two 6-bit symbols.
        for offset in range(start, start + pixel_count, 3):
            color0 = token_at(values, previous_values, offset)
            color1 = token_at(values, previous_values, offset + 1)
            color2 = token_at(values, previous_values, offset + 2)
            first = (color0 << 2) | (color1 >> 2)
            second = ((color1 & 0x03) << 4) | color2
            encoded.append(symbols[first])
            encoded.append(symbols[second])

    for y, row in enumerate(rows):
        values = row.tolist() if hasattr(row, "tolist") else row
        previous = None if previous_rows is None else previous_rows[y]
        previous_values = (
            None if previous is None
            else (previous.tolist() if hasattr(previous, "tolist") else previous)
        )
        if previous_values is not None and values == previous_values:
            encoded.append(symbols[COLOR16_ROW_SKIP])
            continue
        x = 0
        while x < width:
            token = token_at(values, previous_values, x)

            # One marker means: preserve this aligned 8x8 tile from the prior frame.
            # Use it for at most two adjacent tiles; three or more are cheaper as one RLE skip.
            tile_row_index = y // COLOR16_TILE_SIZE
            tile_column_index = x // COLOR16_TILE_SIZE
            if (
                previous_values is not None
                and unchanged_tiles is not None
                and x % COLOR16_TILE_SIZE == 0
                and tile_row_index < len(unchanged_tiles)
                and tile_column_index < len(unchanged_tiles[tile_row_index])
                and unchanged_tiles[tile_row_index][tile_column_index]
            ):
                tile_count = 0
                tile_row = unchanged_tiles[tile_row_index]
                while (
                    tile_count < 3
                    and tile_column_index + tile_count < len(tile_row)
                    and tile_row[tile_column_index + tile_count]
                ):
                    tile_count += 1
                if 1 <= tile_count <= 2:
                    encoded.extend(
                        symbols[COLOR16_TILE_SKIP] for _ in range(tile_count)
                    )
                    x += tile_count * COLOR16_TILE_SIZE
                    continue

            if token != COLOR16_SKIP:
                # Only contiguous changed pixels can be packed. Delta Skip
                # spans remain explicit so the previous frame is preserved.
                segment_end = x
                while (
                    segment_end < width
                    and token_at(values, previous_values, segment_end) != COLOR16_SKIP
                ):
                    segment_end += 1

                original_rle_cost = rle_symbol_count(
                    values, previous_values, x, segment_end
                )
                best_candidate: tuple[
                    int, int, tuple[int, int, int, int], list[int]
                ] | None = None

                for mode in packing_modes:
                    token_code, bits_per_pixel, max_colors, pixels_per_symbol = mode
                    seen: list[int] = []
                    seen_set: set[int] = set()
                    prefix_end = x
                    while prefix_end < segment_end:
                        color = token_at(values, previous_values, prefix_end)
                        if color not in seen_set:
                            if len(seen) >= max_colors:
                                break
                            seen.append(color)
                            seen_set.add(color)
                        prefix_end += 1

                    packed_pixels = (
                        (prefix_end - x) // pixels_per_symbol
                    ) * pixels_per_symbol
                    if packed_pixels < COLOR16_PACK_MIN_PIXELS:
                        continue

                    if bits_per_pixel < 4:
                        palette_map: list[int] = []
                        palette_seen: set[int] = set()
                        for position in range(x, x + packed_pixels):
                            color = token_at(values, previous_values, position)
                            if color not in palette_seen:
                                palette_seen.add(color)
                                palette_map.append(color)
                    else:
                        palette_map = []

                    payload_symbols = (
                        packed_pixels // pixels_per_symbol
                        if bits_per_pixel < 4
                        else (packed_pixels // 3) * 2
                    )
                    suffix_cost = rle_symbol_count(
                        values, previous_values, x + packed_pixels, segment_end
                    )
                    map_metadata_symbols = max_colors if bits_per_pixel < 4 else 0
                    candidate_cost = (
                        2 + run_length_symbol_count(packed_pixels)
                        + map_metadata_symbols + payload_symbols + suffix_cost
                    )
                    if candidate_cost < original_rle_cost and (
                        best_candidate is None
                        or candidate_cost < best_candidate[0]
                    ):
                        best_candidate = (
                            candidate_cost, packed_pixels, mode, palette_map
                        )

                if best_candidate is not None:
                    _cost, packed_pixels, mode, palette_map = best_candidate
                    append_packed_span(
                        values, previous_values, x, packed_pixels, mode, palette_map
                    )
                    x += packed_pixels
                    continue

            end = x + 1
            while (
                end < width
                and token_at(values, previous_values, end) == token
            ):
                end += 1
            run_length = end - x
            encoded_token = 0 if token == COLOR16_SKIP else token + 1
            if run_length <= 2:
                encoded.append(symbols[encoded_token * 2 + run_length - 1])
            else:
                encoded.append(symbols[COLOR16_ESCAPE])
                encoded.append(symbols[encoded_token])
                append_run_length(run_length)
            x = end
    return "".join(encoded)


def _decode_color16_frame_record(
    code: str,
    width: int,
    height: int,
    previous_rows: list[list[int]] | None = None,
) -> tuple[list[list[int]], bool]:
    """Decode color records, including the compact identical-frame marker."""
    magic = code[:4]
    if magic == "R017":
        if code != "R017":
            raise PenSB3Error("同一フレーム参照レコードに余分なデータがあります。")
        if previous_rows is None or len(previous_rows) != height or any(
            len(row) != width for row in previous_rows
        ):
            raise PenSB3Error("同一フレームを復元するには直前フレームが必要です。")
        return [[int(value) for value in row] for row in previous_rows], False

    is_keyframe = magic in {"C016", "C017"}
    is_legacy_fixed_length = magic in {"C016", "E016"}
    if magic not in {"C016", "E016", "C017", "E017"}:
        raise PenSB3Error("カラー16色レコードのヘッダーがありません。")
    if not is_keyframe and (
        previous_rows is None or len(previous_rows) != height
        or any(len(row) != width for row in previous_rows)
    ):
        raise PenSB3Error("カラー差分フレームを復元するには直前フレームが必要です。")

    lookup = {char: index for index, char in enumerate(BW_COMPACT_ALPHABET)}
    body = code[4:]
    pos = 0

    def read_symbol() -> int:
        nonlocal pos
        if pos >= len(body):
            raise PenSB3Error("カラー16色レコードが途中で終わっています。")
        char = body[pos]
        pos += 1
        try:
            return lookup[char]
        except KeyError as exc:
            raise PenSB3Error(f"カラー16色レコードに不正な文字があります: {char!r}") from exc

    decoded: list[list[int]] = []
    for y in range(height):
        pixels: list[int] = []
        if pos < len(body) and lookup.get(body[pos]) == COLOR16_ROW_SKIP:
            pos += 1
            if is_keyframe or previous_rows is None:
                raise PenSB3Error("キーフレームに行スキップトークンがあります。")
            decoded.append([int(value) for value in previous_rows[y]])
            continue
        while len(pixels) < width:
            symbol = read_symbol()
            if symbol == COLOR16_TILE_SKIP:
                if (
                    is_keyframe or previous_rows is None
                    or len(pixels) % COLOR16_TILE_SIZE != 0
                    or len(pixels) + COLOR16_TILE_SIZE > width
                ):
                    raise PenSB3Error("カラー16色レコードのタイル差分トークンが不正です。")
                start = len(pixels)
                pixels.extend(
                    previous_rows[y][start:start + COLOR16_TILE_SIZE]
                )
                continue
            if symbol == COLOR16_ESCAPE:
                token_code = read_symbol()
                length_code = read_symbol()
                if length_code < 63:
                    run_length = 3 + length_code
                elif is_legacy_fixed_length:
                    run_length = 66 + read_symbol() * 64 + read_symbol()
                else:
                    extra = 0
                    shift = 0
                    terminated = False
                    for _ in range(7):
                        digit = read_symbol()
                        extra |= (digit & 0x1F) << shift
                        if digit < 32:
                            terminated = True
                            break
                        shift += 5
                    if not terminated:
                        raise PenSB3Error("カラー16色レコードの可変長ラン長が不正です。")
                    run_length = 66 + extra

                if token_code == COLOR16_PACKED:
                    if (
                        run_length < COLOR16_PACK_MIN_PIXELS
                        or run_length % 3
                        or len(pixels) + run_length > width
                    ):
                        raise PenSB3Error("カラー16色レコードのパック長が不正です。")
                    for _ in range(run_length // 3):
                        first = read_symbol()
                        second = read_symbol()
                        pixels.extend((
                            first >> 2,
                            ((first & 0x03) << 2) | (second >> 4),
                            second & 0x0F,
                        ))
                    continue

                packed_specs = {
                    COLOR16_PACKED_1BIT: (1, 6, 2),
                    COLOR16_PACKED_2BIT: (2, 3, 4),
                    COLOR16_PACKED_3BIT: (3, 2, 8),
                }
                if token_code in packed_specs:
                    bits_per_pixel, pixels_per_symbol, palette_size = packed_specs[token_code]
                    if (
                        run_length < COLOR16_PACK_MIN_PIXELS
                        or run_length % pixels_per_symbol
                        or len(pixels) + run_length > width
                    ):
                        raise PenSB3Error("カラー16色レコードの低ビットパック長が不正です。")
                    palette_map = [read_symbol() for _ in range(palette_size)]
                    if any(color >= COLOR16_COUNT for color in palette_map):
                        raise PenSB3Error("カラー16色レコードのローカルパレットが不正です。")
                    mask = (1 << bits_per_pixel) - 1
                    for _ in range(run_length // pixels_per_symbol):
                        packed = read_symbol()
                        for pixel_index in range(pixels_per_symbol):
                            shift = (pixels_per_symbol - pixel_index - 1) * bits_per_pixel
                            local_index = (packed >> shift) & mask
                            if local_index >= palette_size:
                                raise PenSB3Error("カラー16色レコードのパレット参照が不正です。")
                            pixels.append(palette_map[local_index])
                    continue

                if token_code > COLOR16_SKIP:
                    raise PenSB3Error("カラー16色レコードのトークンが不正です。")
                token = COLOR16_SKIP if token_code == 0 else token_code - 1
            else:
                token_code = symbol // 2
                if token_code > COLOR16_SKIP:
                    raise PenSB3Error("カラー16色レコードの直接トークンが不正です。")
                token = COLOR16_SKIP if token_code == 0 else token_code - 1
                run_length = symbol % 2 + 1
            if len(pixels) + run_length > width:
                raise PenSB3Error(f"カラー16色レコードの行{y}でラン長が幅を超えています。")
            if token == COLOR16_SKIP:
                if is_keyframe or previous_rows is None:
                    raise PenSB3Error("キーフレームに差分スキップトークンがあります。")
                start = len(pixels)
                pixels.extend(previous_rows[y][start:start + run_length])
            elif token < COLOR16_COUNT:
                pixels.extend([token] * run_length)
            else:
                raise PenSB3Error("カラー16色レコードに不正な色コードがあります。")
        decoded.append(pixels)

    if pos != len(body):
        raise PenSB3Error("カラー16色レコードに余分なデータがあります。")
    return decoded, is_keyframe


def _encode_bw_compact_rows(rows: Any, width: int, height: int) -> str:
    """Encode monochrome rows as alternating runs in a compact 6-bit alphabet.

    The first symbol of each row stores its initial color and a 1..31 run.
    Later symbols store 1..63 run lengths; longer runs use an escape plus
    two base-64 digits. Row boundaries are implicit in the known frame width.
    """
    symbols = BW_COMPACT_ALPHABET
    encoded: list[str] = []
    for y in range(height):
        row = rows[y]
        values = row.tolist() if hasattr(row, "tolist") else row
        x = 0
        run_index = 0
        color = int(values[0])
        while x < width:
            end = x + 1
            while end < width and int(values[end]) == color:
                end += 1
            run_length = end - x
            if run_index == 0:
                if run_length <= 31:
                    encoded.append(symbols[color * 32 + run_length - 1])
                else:
                    extra = run_length - 32
                    encoded.extend((
                        symbols[color * 32 + 31],
                        symbols[extra // 64],
                        symbols[extra % 64],
                    ))
            else:
                if run_length <= 63:
                    encoded.append(symbols[run_length - 1])
                else:
                    extra = run_length - 64
                    encoded.extend((
                        symbols[63],
                        symbols[extra // 64],
                        symbols[extra % 64],
                    ))
            x = end
            color = 1 - color
            run_index += 1
    return "".join(encoded)


def _decode_bw_compact_frame(code: str, width: int, height: int) -> list[list[int]]:
    """Decode B001 alternating-run monochrome records."""
    if not code.startswith("B001"):
        raise PenSB3Error("白黒コンパクトRLEのヘッダーがありません。")
    lookup = {char: index for index, char in enumerate(BW_COMPACT_ALPHABET)}
    body = code[4:]
    pos = 0
    decoded: list[list[int]] = []

    def read_symbol() -> int:
        nonlocal pos
        if pos >= len(body):
            raise PenSB3Error("白黒コンパクトRLEが途中で終わっています。")
        char = body[pos]
        pos += 1
        try:
            return lookup[char]
        except KeyError as exc:
            raise PenSB3Error(f"白黒コンパクトRLEに不正な文字があります: {char!r}") from exc

    for y in range(height):
        first = read_symbol()
        color = first // 32
        first_length_code = first % 32
        if first_length_code == 31:
            run_length = 32 + read_symbol() * 64 + read_symbol()
        else:
            run_length = first_length_code + 1
        if run_length > width:
            raise PenSB3Error(f"白黒RLE行{y}の最初のランが幅を超えています。")
        pixels = [color] * run_length

        while len(pixels) < width:
            token = read_symbol()
            if token == 63:
                run_length = 64 + read_symbol() * 64 + read_symbol()
            else:
                run_length = token + 1
            if len(pixels) + run_length > width:
                raise PenSB3Error(f"白黒RLE行{y}のラン長が幅を超えています。")
            color = 1 - color
            pixels.extend([color] * run_length)
        decoded.append(pixels)

    if pos != len(body):
        raise PenSB3Error("白黒コンパクトRLEに余分なデータがあります。")
    return decoded



def _encode_compact_palette_rows(
    rows: Any,
    width: int,
    *,
    previous_rows: Any = None,
) -> str:
    """Encode 2-bit palette runs using compact 6-bit symbols.

    A symbol stores a 2-bit palette/skip token and a 4-bit run length.
    Lengths 1..15 take one symbol; longer runs use an escape and one or
    two extension symbols. Rows are concatenated without separators.
    """
    symbols = BW_COMPACT_ALPHABET
    encoded: list[str] = []
    for y, row in enumerate(rows):
        previous_row = None if previous_rows is None else previous_rows[y]
        values = row.tolist() if hasattr(row, "tolist") else row
        previous_values = (
            None if previous_row is None
            else (previous_row.tolist() if hasattr(previous_row, "tolist") else previous_row)
        )
        x = 0
        while x < width:
            token = (
                3 if previous_values is not None
                and int(values[x]) == int(previous_values[x])
                else int(values[x])
            )
            end = x + 1
            while end < width:
                next_token = (
                    3 if previous_values is not None
                    and int(values[end]) == int(previous_values[end])
                    else int(values[end])
                )
                if next_token != token:
                    break
                end += 1
            run_length = end - x
            if run_length <= 15:
                encoded.append(symbols[token * 16 + run_length])
            else:
                encoded.append(symbols[token * 16])
                extra = run_length - 16
                if extra <= 31:
                    encoded.append(symbols[extra])
                else:
                    high = extra // 32
                    low = extra % 32
                    encoded.extend((symbols[32 + high], symbols[low]))
            x = end
    return "".join(encoded)


def _encode_bw_delta_rows(
    rows: Any,
    width: int,
    height: int,
    previous_rows: Any,
) -> str:
    """Encode BW deltas, using one reserved symbol for each unchanged row."""
    symbols = BW_COMPACT_ALPHABET
    encoded: list[str] = []
    np = _numpy()
    if np is not None and isinstance(rows, np.ndarray) and isinstance(previous_rows, np.ndarray):
        unchanged_rows = np.all(rows == previous_rows, axis=1).tolist()
    else:
        unchanged_rows = []
        for y in range(height):
            current = rows[y].tolist() if hasattr(rows[y], "tolist") else rows[y]
            previous = (
                previous_rows[y].tolist()
                if hasattr(previous_rows[y], "tolist") else previous_rows[y]
            )
            unchanged_rows.append(
                all(int(current[x]) == int(previous[x]) for x in range(width))
            )
    for y in range(height):
        if unchanged_rows[y]:
            # Token 2 is impossible in a 2-color BW delta, so its 3-pixel
            # code is reserved as a one-symbol whole-row copy instruction.
            encoded.append(symbols[BW_DELTA_ROW_SKIP])
        else:
            encoded.append(_encode_compact_palette_rows(
                [rows[y]], width, previous_rows=[previous_rows[y]]
            ))
    return "".join(encoded)


def _decode_compact_palette_frame(
    code: str,
    width: int,
    height: int,
    previous_rows: list[list[int]] | None = None,
) -> tuple[list[list[int]], bool]:
    """Decode F001/D001/D002 compact palette records."""
    is_keyframe = code.startswith("F001")
    is_bw_delta = code.startswith("D002")
    if not is_keyframe and not code.startswith(("D001", "D002")):
        raise PenSB3Error("コンパクトRLEのヘッダーがありません。")
    if not is_keyframe and (
        previous_rows is None or len(previous_rows) != height
    ):
        raise PenSB3Error("差分フレームを復元するには直前フレームが必要です。")
    if previous_rows is not None and (
        len(previous_rows) != height
        or any(len(row) != width for row in previous_rows)
    ):
        raise PenSB3Error("差分元フレームのサイズが一致しません。")

    lookup = {char: index for index, char in enumerate(BW_COMPACT_ALPHABET)}
    body = code[4:]
    pos = 0

    def read_symbol() -> int:
        nonlocal pos
        if pos >= len(body):
            raise PenSB3Error("コンパクトRLEが途中で終わっています。")
        char = body[pos]
        pos += 1
        try:
            return lookup[char]
        except KeyError as exc:
            raise PenSB3Error(f"コンパクトRLEに不正な文字があります: {char!r}") from exc

    decoded: list[list[int]] = []
    for y in range(height):
        if (
            is_bw_delta and pos < len(body)
            and lookup.get(body[pos]) == BW_DELTA_ROW_SKIP
        ):
            pos += 1
            decoded.append([int(value) for value in previous_rows[y]])
            continue
        pixels: list[int] = []
        while len(pixels) < width:
            token_code = read_symbol()
            token = token_code // 16
            short_length = token_code % 16
            if short_length:
                run_length = short_length
            else:
                extension = read_symbol()
                if extension < 32:
                    run_length = 16 + extension
                else:
                    run_length = 16 + (extension - 32) * 32 + read_symbol()
            if run_length < 1 or len(pixels) + run_length > width:
                raise PenSB3Error(f"コンパクトRLE行{y}のラン長が不正です。")
            if token == 3:
                if is_keyframe or previous_rows is None:
                    raise PenSB3Error("キーフレームに差分スキップトークンがあります。")
                start = len(pixels)
                pixels.extend(previous_rows[y][start:start + run_length])
            elif token in (0, 1, 2):
                pixels.extend([token] * run_length)
            else:
                raise PenSB3Error(f"コンパクトRLEに不正な色コードがあります: {token}")
        decoded.append(pixels)

    if pos != len(body):
        raise PenSB3Error("コンパクトRLEに余分なデータがあります。")
    return decoded, is_keyframe


def encode_pen_frame_record(
    rgb: bytes,
    width: int,
    height: int,
    *,
    palette: str = "color16",
    threshold: int = 128,
    scale: int = 1,
    previous_rows: Any = None,
    force_keyframe: bool = False,
    color_palette: list[tuple[int, int, int]] | None = None,
    color_lookup: list[int] | None = None,
) -> tuple[str, Any]:
    """Encode a full or temporal-delta Pen frame using the selected compact codec.

    color16 writes C017/E017 variable-length runs with an adaptive 16-color
    palette. C016/E016 records remain readable. Three-tone and ordered use
    F001/D001 records. BW chooses between compact B001 full frames and D001
    temporal deltas, keeping the smaller representation for each frame.
    """

    if palette == "color16":
        if color_palette is None:
            raise PenSB3Error("color16には動画全体から作成した色パレットが必要です。")
        if color_lookup is None:
            color_lookup = _build_color16_lookup(color_palette)
        rows, out_width, out_height = _quantize_color16(
            rgb, width, height, scale=scale, lookup=color_lookup
        )
        if previous_rows is not None:
            if len(previous_rows) != out_height or any(
                len(previous_rows[y]) != out_width for y in range(out_height)
            ):
                raise PenSB3Error("差分元フレームのサイズが一致しません。")
            if not force_keyframe:
                comparison = rows == previous_rows
                identical = (
                    bool(comparison.all())
                    if hasattr(comparison, "all")
                    else bool(comparison)
                )
                if identical:
                    return "R017", rows
        full_body = _encode_color16_rows(rows, out_width)
        if previous_rows is not None and not force_keyframe:
            delta_body = _encode_color16_rows(
                rows, out_width, previous_rows=previous_rows
            )
            if len(delta_body) < len(full_body):
                return "E017" + delta_body, rows
        return "C017" + full_body, rows

    rows, out_width, out_height = _quantize_rgb(
        rgb, width, height, palette=palette, threshold=threshold, scale=scale
    )
    if out_width > 999:
        raise PenSB3Error("RLE形式は幅999ピクセルまでです。")
    if palette == "bw":
        # B001 uses alternating black/white runs and is substantially denser
        # than the generic 2-bit palette codec for monochrome images. Compare
        # every candidate delta against that true BW baseline, not against the
        # larger generic F001 representation.
        if previous_rows is not None and (
            len(previous_rows) != out_height
            or any(len(previous_rows[y]) != out_width for y in range(out_height))
        ):
            raise PenSB3Error("差分元フレームのサイズが一致しません。")
        full_body = _encode_bw_compact_rows(rows, out_width, out_height)
        if previous_rows is not None and not force_keyframe:
            if hasattr(rows, "shape") and hasattr(previous_rows, "shape"):
                identical = bool((rows == previous_rows).all())
            else:
                identical = all(
                    all(int(rows[y][x]) == int(previous_rows[y][x]) for x in range(out_width))
                    for y in range(out_height)
                )
            if identical:
                return "R002", rows
            delta_body = _encode_bw_delta_rows(
                rows, out_width, out_height, previous_rows
            )
            if len(delta_body) < len(full_body):
                return "D002" + delta_body, rows
        return "B001" + full_body, rows
    if previous_rows is not None:
        if len(previous_rows) != out_height:
            raise PenSB3Error("差分元フレームの高さが一致しません。")
        if any(len(previous_rows[y]) != out_width for y in range(out_height)):
            raise PenSB3Error("差分元フレームの幅が一致しません。")

    full_body = _encode_compact_palette_rows(rows, out_width)
    if previous_rows is not None and not force_keyframe:
        delta_body = _encode_compact_palette_rows(
            rows, out_width, previous_rows=previous_rows
        )
        if len(delta_body) < len(full_body):
            return "D001" + delta_body, rows
    return "F001" + full_body, rows


def decode_pen_frame(code: str, width: int, height: int) -> list[list[int]]:
    """Decode a complete legacy row-wise Pen RLE frame."""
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


def decode_pen_frame_record(
    code: str,
    width: int,
    height: int,
    previous_rows: list[list[int]] | None = None,
) -> tuple[list[list[int]], bool]:
    """Decode compact monochrome, F000/D000, and untagged legacy records."""
    if code.startswith(("C016", "E016", "C017", "E017", "R017")):
        return _decode_color16_frame_record(code, width, height, previous_rows)
    if code.startswith("B001"):
        return _decode_bw_compact_frame(code, width, height), True
    if code.startswith(("F001", "D001", "D002")):
        return _decode_compact_palette_frame(
            code, width, height, previous_rows
        )
    if code.startswith("R002"):
        if code != "R002":
            raise PenSB3Error("同一BWフレーム参照レコードに余分なデータがあります。")
        if previous_rows is None or len(previous_rows) != height or any(
            len(row) != width for row in previous_rows
        ):
            raise PenSB3Error("同一BWフレームを復元するには直前フレームが必要です。")
        return [[int(value) for value in row] for row in previous_rows], False
    if not code.startswith(("F000", "D000")):
        return decode_pen_frame(code, width, height), True

    if code.startswith("F000"):
        return decode_pen_frame(code[4:], width, height), True
    if previous_rows is None or len(previous_rows) != height:
        raise PenSB3Error("差分フレームを復元するには直前フレームが必要です。")
    if any(len(row) != width for row in previous_rows):
        raise PenSB3Error("差分元フレームの幅が一致しません。")

    encoded_rows = [part.strip() for part in code[4:].split("///") if part.strip()]
    if len(encoded_rows) != height:
        raise PenSB3Error(f"差分RLEの行数が一致しません: {len(encoded_rows)} != {height}")
    decoded: list[list[int]] = []
    for y, row in enumerate(encoded_rows):
        if len(row) % 4:
            raise PenSB3Error(f"差分RLE行{y}の文字数が4の倍数ではありません。")
        pixels: list[int] = []
        for pos in range(0, len(row), 4):
            token = row[pos]
            run_text = row[pos + 1:pos + 4]
            if token not in "0123" or not run_text.isdigit():
                raise PenSB3Error(f"差分RLE行{y}に不正なレコードがあります。")
            run = int(run_text)
            if run < 1 or len(pixels) + run > width:
                raise PenSB3Error(f"差分RLE行{y}のラン長が不正です。")
            if token == "3":
                start = len(pixels)
                pixels.extend(previous_rows[y][start:start + run])
            else:
                pixels.extend([int(token)] * run)
        if len(pixels) != width:
            raise PenSB3Error(f"差分RLE行{y}の幅が一致しません: {len(pixels)} != {width}")
        decoded.append(pixels)
    return decoded, False

def _uid() -> str:
    return uuid.uuid4().hex[:20]


class _Blocks:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}

    def add(
        self,
        opcode: str,
        *,
        parent: str | None = None,
        inputs: dict[str, Any] | None = None,
        fields: dict[str, Any] | None = None,
        mutation: dict[str, Any] | None = None,
        top_level: bool = False,
    ) -> str:
        block_id = _uid()
        obj: dict[str, Any] = {
            "opcode": opcode,
            "next": None,
            "parent": parent,
            "inputs": inputs or {},
            "fields": fields or {},
            "shadow": False,
            "topLevel": top_level,
        }
        if mutation is not None:
            obj["mutation"] = mutation
        if top_level:
            obj["x"] = 30
            obj["y"] = 30 + (len(self.data) % 5) * 140
        self.data[block_id] = obj
        return block_id

    def connect(self, first: str, second: str) -> None:
        self.data[first]["next"] = second
        self.data[second]["parent"] = first

    def chain(self, parent: str, block_ids: list[str]) -> None:
        if not block_ids:
            return
        self.data[parent]["next"] = block_ids[0]
        self.data[block_ids[0]]["parent"] = parent
        for first, second in zip(block_ids, block_ids[1:]):
            self.connect(first, second)

    def substack(self, parent: str, name: str, first: str) -> None:
        self.data[parent]["inputs"][name] = [2, first]
        self.data[first]["parent"] = parent

    def reporter(self, opcode: str, parent: str, *, fields=None, inputs=None) -> str:
        return self.add(opcode, parent=parent, fields=fields, inputs=inputs)


def _num(value: int | float | str, code: int = 4) -> list[Any]:
    return [1, [code, str(value)]]


def _reporter_input(block_id: str, shadow_code: int = 4, default: str = "0") -> list[Any]:
    return [3, block_id, [shadow_code, str(default)]]


def _mutation(proccode: str, arg_ids: list[str], arg_names: list[str], warp: bool) -> dict[str, Any]:
    return {
        "tagName": "mutation",
        "children": [],
        "proccode": proccode,
        "argumentids": json.dumps(arg_ids, separators=(",", ":")),
        "argumentnames": json.dumps(arg_names, ensure_ascii=False, separators=(",", ":")),
        "argumentdefaults": json.dumps([""] * len(arg_ids), separators=(",", ":")),
        "warp": "true" if warp else "false",
    }


def _add_procedure_header(
    graph: _Blocks,
    proccode: str,
    arg_names: list[str],
    *,
    warp: bool,
    top_level: bool,
) -> tuple[str, str, list[str]]:
    arg_ids = [_uid() for _ in arg_names]
    definition = graph.add("procedures_definition", top_level=top_level)
    prototype = graph.add(
        "procedures_prototype",
        parent=definition,
        mutation=_mutation(proccode, arg_ids, arg_names, warp),
    )
    graph.data[definition]["inputs"]["custom_block"] = [2, prototype]
    return definition, prototype, arg_ids


def _arg(graph: _Blocks, parent: str, name: str) -> str:
    return graph.reporter(
        "argument_reporter_string_number", parent,
        fields={"VALUE": [name, None]},
    )


def _variable(graph: _Blocks, parent: str, name: str, var_id: str) -> str:
    return graph.reporter(
        "data_variable", parent,
        fields={"VARIABLE": [name, var_id]},
    )


def _binary_reporter(
    graph: _Blocks,
    parent: str,
    opcode: str,
    left_id: str,
    right: list[Any],
    *,
    left_default: str = "0",
) -> str:
    return graph.reporter(
        opcode, parent,
        inputs={
            "NUM1": _reporter_input(left_id, 4, left_default),
            "NUM2": right,
        },
    )


def _letter_of(
    graph: _Blocks,
    parent: str,
    index_id: str,
) -> str:
    code_reporter = _arg(graph, parent, "code")
    return graph.reporter(
        "operator_letter_of", parent,
        inputs={
            "STRING": _reporter_input(code_reporter, 10, ""),
            "LETTER": _reporter_input(index_id, 4, "1"),
        },
    )


def _build_color_choice(
    graph: _Blocks,
    parent: str,
    *,
    progress_var: tuple[str, str],
    row_var: tuple[str, str],
) -> str:
    """Build the 0=black, 1=white, 2=alternating-row gray color selection."""
    def read_color_char(owner: str) -> str:
        # Every Scratch reporter block may have exactly one parent/input slot.
        progress = _variable(graph, owner, *progress_var)
        offset = _binary_reporter(graph, owner, "operator_multiply", progress, _num(4))
        char_index = graph.reporter(
            "operator_add", owner,
            inputs={"NUM1": _reporter_input(offset), "NUM2": _num(1)},
        )
        return _letter_of(graph, owner, char_index)

    color_char = read_color_char(parent)
    first_if = graph.add("control_if_else", parent=parent,
                         inputs={"CONDITION": [2, "pending"]})
    first_if_cond = graph.reporter(
        "operator_equals", first_if,
        inputs={"OPERAND1": _reporter_input(color_char, 10, "0"),
                "OPERAND2": _num("0", 10)},
    )
    graph.data[first_if]["inputs"]["CONDITION"] = [2, first_if_cond]
    black_first = graph.add("pen_setPenColorToColor", parent=first_if,
                            inputs={"COLOR": _num("#000000", 9)})
    second_if = graph.add("control_if_else", parent=first_if)
    graph.data[first_if]["inputs"]["SUBSTACK"] = [2, black_first]
    graph.data[first_if]["inputs"]["SUBSTACK2"] = [2, second_if]

    color_char2 = read_color_char(second_if)
    second_cond = graph.reporter(
        "operator_equals", second_if,
        inputs={"OPERAND1": _reporter_input(color_char2, 10, "0"),
                "OPERAND2": _num("1", 10)},
    )
    graph.data[second_if]["inputs"]["CONDITION"] = [2, second_cond]
    white = graph.add("pen_setPenColorToColor", parent=second_if,
                      inputs={"COLOR": _num("#ffffff", 9)})
    third_if = graph.add("control_if_else", parent=second_if)
    graph.data[second_if]["inputs"]["SUBSTACK"] = [2, white]
    graph.data[second_if]["inputs"]["SUBSTACK2"] = [2, third_if]

    row = _variable(graph, third_if, *row_var)
    parity = graph.reporter(
        "operator_mod", third_if,
        inputs={"NUM1": _reporter_input(row), "NUM2": _num(2)},
    )
    even = graph.reporter(
        "operator_equals", third_if,
        inputs={"OPERAND1": _reporter_input(parity), "OPERAND2": _num(0)},
    )
    graph.data[third_if]["inputs"]["CONDITION"] = [2, even]
    gray_black = graph.add("pen_setPenColorToColor", parent=third_if,
                           inputs={"COLOR": _num("#000000", 9)})
    gray_white = graph.add("pen_setPenColorToColor", parent=third_if,
                           inputs={"COLOR": _num("#ffffff", 9)})
    graph.data[third_if]["inputs"]["SUBSTACK"] = [2, gray_black]
    graph.data[third_if]["inputs"]["SUBSTACK2"] = [2, gray_white]
    return first_if


def _build_play_frame_procedure(graph: _Blocks, variable_ids: dict[str, str], *, top_y: int) -> tuple[str, list[str]]:
    definition, _prototype, arg_ids = _add_procedure_header(
        graph, "draw frame width %s height %s pixel %s code %s",
        ["width", "height", "pixel", "code"], warp=True, top_level=True,
    )
    graph.data[definition]["y"] = top_y
    width_arg, height_arg, pixel_arg, code_arg = arg_ids

    clear_if = graph.add(
        "control_if", parent=definition, inputs={"CONDITION": [2, "pending"]}
    )
    mode_code = _arg(graph, clear_if, "code")
    mode_char = graph.reporter(
        "operator_letter_of", clear_if,
        inputs={"STRING": _reporter_input(mode_code, 10, ""),
                "LETTER": _num(1)},
    )
    is_keyframe = graph.reporter(
        "operator_equals", clear_if,
        inputs={"OPERAND1": _reporter_input(mode_char, 10, "F"),
                "OPERAND2": _num("F", 10)},
    )
    graph.data[clear_if]["inputs"]["CONDITION"] = [2, is_keyframe]
    clear = graph.add("pen_clear", parent=clear_if)
    graph.substack(clear_if, "SUBSTACK", clear)
    pen_size = graph.add(
        "pen_setPenSizeTo", parent=clear_if,
        inputs={"SIZE": _reporter_input(_arg(graph, clear, "pixel"), 4, "1")},
    )

    progress_set = graph.add(
        "data_setvariableto", parent=pen_size,
        fields={"VARIABLE": ["encode progress", variable_ids["encode progress"]]},
        inputs={"VALUE": _num(1)},
    )
    row_set = graph.add(
        "data_setvariableto", parent=progress_set,
        fields={"VARIABLE": ["row index", variable_ids["row index"]]},
        inputs={"VALUE": _num(0)},
    )

    width_report = _arg(graph, row_set, "width")
    pixel_report = _arg(graph, row_set, "pixel")
    scaled_width = graph.reporter(
        "operator_multiply", row_set,
        inputs={"NUM1": _reporter_input(width_report), "NUM2": _reporter_input(pixel_report)},
    )
    left_edge = graph.reporter(
        "operator_divide", row_set,
        inputs={"NUM1": _reporter_input(scaled_width), "NUM2": _num(-2)},
    )
    pixel_for_x_offset = _arg(graph, row_set, "pixel")
    half_pixel_x = graph.reporter(
        "operator_divide", row_set,
        inputs={"NUM1": _reporter_input(pixel_for_x_offset), "NUM2": _num(2)},
    )
    left_x = graph.reporter(
        "operator_add", row_set,
        inputs={"NUM1": _reporter_input(left_edge), "NUM2": _reporter_input(half_pixel_x)},
    )
    height_report = _arg(graph, row_set, "height")
    scaled_height = graph.reporter(
        "operator_multiply", row_set,
        inputs={"NUM1": _reporter_input(height_report),
                "NUM2": _reporter_input(_arg(graph, row_set, "pixel"))},
    )
    top_edge = graph.reporter(
        "operator_divide", row_set,
        inputs={"NUM1": _reporter_input(scaled_height), "NUM2": _num(2)},
    )
    pixel_for_y_offset = _arg(graph, row_set, "pixel")
    half_pixel_y = graph.reporter(
        "operator_divide", row_set,
        inputs={"NUM1": _reporter_input(pixel_for_y_offset), "NUM2": _num(2)},
    )
    top_y_report = graph.reporter(
        "operator_subtract", row_set,
        inputs={"NUM1": _reporter_input(top_edge), "NUM2": _reporter_input(half_pixel_y)},
    )
    goto = graph.add(
        "motion_gotoxy", parent=row_set,
        inputs={"X": _reporter_input(left_x), "Y": _reporter_input(top_y_report)},
    )

    row_loop = graph.add("control_repeat", parent=goto)
    row_times = _arg(graph, row_loop, "height")
    graph.data[row_loop]["inputs"]["TIMES"] = _reporter_input(row_times, 6, "1")

    # Inner loop: stop when the next four-character slot begins with '/'.
    row_repeat_until = graph.add("control_repeat_until", parent=row_loop)
    progress = _variable(graph, row_repeat_until, "encode progress", variable_ids["encode progress"])
    four_progress = _binary_reporter(graph, row_repeat_until, "operator_multiply", progress, _num(4))
    token_index = graph.reporter(
        "operator_add", row_repeat_until,
        inputs={"NUM1": _reporter_input(four_progress), "NUM2": _num(1)},
    )
    first_char = _letter_of(graph, row_repeat_until, token_index)
    is_separator = graph.reporter(
        "operator_equals", row_repeat_until,
        inputs={"OPERAND1": _reporter_input(first_char, 10, "0"),
                "OPERAND2": _num("/", 10)},
    )
    graph.data[row_repeat_until]["inputs"]["CONDITION"] = [2, is_separator]

    # Token 3 marks a span identical to the previous displayed frame.
    token_progress = _variable(
        graph, row_repeat_until, "encode progress", variable_ids["encode progress"]
    )
    token_base = _binary_reporter(
        graph, row_repeat_until, "operator_multiply", token_progress, _num(4)
    )
    token_index = graph.reporter(
        "operator_add", row_repeat_until,
        inputs={"NUM1": _reporter_input(token_base), "NUM2": _num(1)},
    )
    token_char = _letter_of(graph, row_repeat_until, token_index)
    skip_check = graph.add(
        "control_if_else", parent=row_repeat_until,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_skip = graph.reporter(
        "operator_equals", skip_check,
        inputs={"OPERAND1": _reporter_input(token_char, 10, "0"),
                "OPERAND2": _num("3", 10)},
    )
    graph.data[skip_check]["inputs"]["CONDITION"] = [2, is_skip]

    def run_length_expression(owner: str) -> str:
        def run_digit_index(offset: int) -> str:
            progress_for_digit = _variable(
                graph, owner, "encode progress", variable_ids["encode progress"]
            )
            run_base_for_digit = _binary_reporter(
                graph, owner, "operator_multiply", progress_for_digit, _num(4)
            )
            return graph.reporter(
                "operator_add", owner,
                inputs={"NUM1": _reporter_input(run_base_for_digit), "NUM2": _num(offset)},
            )

        digit2 = _letter_of(graph, owner, run_digit_index(2))
        digit3 = _letter_of(graph, owner, run_digit_index(3))
        digit4 = _letter_of(graph, owner, run_digit_index(4))
        join_23 = graph.reporter(
            "operator_join", owner,
            inputs={"STRING1": _reporter_input(digit2, 10, "0"),
                    "STRING2": _reporter_input(digit3, 10, "0")},
        )
        return graph.reporter(
            "operator_join", owner,
            inputs={"STRING1": _reporter_input(join_23, 10, "00"),
                    "STRING2": _reporter_input(digit4, 10, "0")},
        )

    skip_up = graph.add("pen_penUp", parent=skip_check)
    skip_move = graph.add("motion_changexby", parent=skip_up)
    skip_run = run_length_expression(skip_move)
    skip_pixel = _arg(graph, skip_move, "pixel")
    skip_distance = graph.reporter(
        "operator_multiply", skip_move,
        inputs={"NUM1": _reporter_input(skip_run, 10, "001"),
                "NUM2": _reporter_input(skip_pixel, 4, "1")},
    )
    graph.data[skip_move]["inputs"]["DX"] = _reporter_input(skip_distance)

    color_choice = _build_color_choice(
        graph, skip_check,
        progress_var=("encode progress", variable_ids["encode progress"]),
        row_var=("row index", variable_ids["row index"]),
    )
    pen_down = graph.add("pen_penDown", parent=color_choice)
    draw_run = run_length_expression(pen_down)
    cell_for_run = _arg(graph, pen_down, "pixel")
    run_minus_one = graph.reporter(
        "operator_subtract", pen_down,
        inputs={"NUM1": _reporter_input(draw_run, 10, "001"), "NUM2": _num(1)},
    )
    scaled_run = graph.reporter(
        "operator_multiply", pen_down,
        inputs={"NUM1": _reporter_input(run_minus_one),
                "NUM2": _reporter_input(cell_for_run)},
    )
    move = graph.add(
        "motion_changexby", parent=pen_down,
        inputs={"DX": _reporter_input(scaled_run)},
    )
    pen_up = graph.add("pen_penUp", parent=move)
    advance_x = graph.add(
        "motion_changexby", parent=pen_up,
        inputs={"DX": _reporter_input(_arg(graph, pen_up, "pixel"))},
    )
    progress_add = graph.add(
        "data_changevariableby", parent=skip_check,
        fields={"VARIABLE": ["encode progress", variable_ids["encode progress"]]},
        inputs={"VALUE": _num(1)},
    )

    graph.substack(row_repeat_until, "SUBSTACK", skip_check)
    graph.substack(skip_check, "SUBSTACK", skip_up)
    graph.substack(skip_check, "SUBSTACK2", color_choice)
    graph.chain(skip_up, [skip_move])
    graph.chain(color_choice, [pen_down])
    graph.chain(pen_down, [move])
    graph.chain(move, [pen_up])
    graph.chain(pen_up, [advance_x])
    graph.chain(skip_check, [progress_add])
    graph.substack(row_loop, "SUBSTACK", row_repeat_until)

    # The separator itself occupies one four-character slot (/// + space).
    row_separator_skip = graph.add(
        "data_changevariableby", parent=row_loop,
        fields={"VARIABLE": ["encode progress", variable_ids["encode progress"]]},
        inputs={"VALUE": _num(1)},
    )
    row_left = _arg(graph, row_separator_skip, "width")
    row_cell = _arg(graph, row_separator_skip, "pixel")
    row_width = graph.reporter(
        "operator_multiply", row_separator_skip,
        inputs={"NUM1": _reporter_input(row_left), "NUM2": _reporter_input(row_cell)},
    )
    row_left_edge = graph.reporter(
        "operator_divide", row_separator_skip,
        inputs={"NUM1": _reporter_input(row_width), "NUM2": _num(-2)},
    )
    half_pixel_for_row = graph.reporter(
        "operator_divide", row_separator_skip,
        inputs={"NUM1": _reporter_input(_arg(graph, row_separator_skip, "pixel")), "NUM2": _num(2)},
    )
    row_left_x = graph.reporter(
        "operator_add", row_separator_skip,
        inputs={"NUM1": _reporter_input(row_left_edge), "NUM2": _reporter_input(half_pixel_for_row)},
    )
    reset_x = graph.add(
        "motion_setx", parent=row_separator_skip,
        inputs={"X": _reporter_input(row_left_x)},
    )
    y_step = graph.add(
        "motion_changeyby", parent=reset_x,
        inputs={"DY": _num(-1)},
    )
    # Scale vertical movement with pixel size.
    y_step_size = _arg(graph, y_step, "pixel")
    negative_y_step = graph.reporter(
        "operator_multiply", y_step,
        inputs={"NUM1": _reporter_input(y_step_size), "NUM2": _num(-1)},
    )
    graph.data[y_step]["inputs"]["DY"] = _reporter_input(negative_y_step)

    row_add = graph.add(
        "data_changevariableby", parent=row_loop,
        fields={"VARIABLE": ["row index", variable_ids["row index"]]},
        inputs={"VALUE": _num(1)},
    )
    graph.chain(row_repeat_until, [row_separator_skip])
    graph.chain(row_separator_skip, [reset_x, y_step, row_add])
    graph.chain(goto, [row_loop])
    graph.chain(progress_set, [row_set, goto])
    graph.chain(pen_size, [progress_set])
    graph.chain(clear_if, [pen_size])
    graph.chain(definition, [clear_if])

    return definition, arg_ids





def _build_compact_play_frame_procedure(
    graph: _Blocks,
    variable_ids: dict[str, str],
    alphabet_list_id: str,
    *,
    top_y: int,
) -> tuple[str, list[str]]:
    """Build a native Scratch decoder for F001/D001 2-bit run records."""
    definition, _prototype, arg_ids = _add_procedure_header(
        graph, "draw compact frame width %s height %s pixel %s code %s",
        ["width", "height", "pixel", "code"], warp=True, top_level=True,
    )
    graph.data[definition]["y"] = top_y

    def set_var(parent: str, key: str, value: list[Any]) -> str:
        return graph.add(
            "data_setvariableto", parent=parent,
            fields={"VARIABLE": [key, variable_ids[key]]},
            inputs={"VALUE": value},
        )

    def change_var(parent: str, key: str, value: list[Any]) -> str:
        return graph.add(
            "data_changevariableby", parent=parent,
            fields={"VARIABLE": [key, variable_ids[key]]},
            inputs={"VALUE": value},
        )

    def variable(parent: str, key: str) -> str:
        return _variable(graph, parent, key, variable_ids[key])

    def add_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_add", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def subtract_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_subtract", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def multiply_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_multiply", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def mod_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_mod", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def equals_expr(parent: str, left: str, right: int | str) -> str:
        return graph.reporter(
            "operator_equals", parent,
            inputs={
                "OPERAND1": _reporter_input(left),
                "OPERAND2": _num(right, 10 if isinstance(right, str) else 4),
            },
        )

    def alphabet_index(parent: str, char_index: str) -> str:
        char = _letter_of(graph, parent, char_index)
        item_number = graph.reporter(
            "data_itemnumoflist", parent,
            fields={"LIST": ["codec alphabet", alphabet_list_id]},
            inputs={"ITEM": _reporter_input(char, 10, "")},
        )
        return graph.reporter(
            "operator_subtract", parent,
            inputs={"NUM1": _reporter_input(item_number), "NUM2": _num(1)},
        )

    width_arg, height_arg, pixel_arg, _code_arg = arg_ids

    # F001 is a keyframe and clears the screen; D001 is painted over the prior frame.
    clear_if = graph.add(
        "control_if", parent=definition,
        inputs={"CONDITION": [2, "pending"]},
    )
    code_for_mode = _arg(graph, clear_if, "code")
    mode_char = graph.reporter(
        "operator_letter_of", clear_if,
        inputs={"STRING": _reporter_input(code_for_mode, 10, ""),
                "LETTER": _num(1)},
    )
    is_keyframe = graph.reporter(
        "operator_equals", clear_if,
        inputs={"OPERAND1": _reporter_input(mode_char, 10, "F"),
                "OPERAND2": _num("F", 10)},
    )
    graph.data[clear_if]["inputs"]["CONDITION"] = [2, is_keyframe]
    clear = graph.add("pen_clear", parent=clear_if)
    graph.substack(clear_if, "SUBSTACK", clear)
    pen_size = graph.add(
        "pen_setPenSizeTo", parent=clear_if,
        inputs={"SIZE": _reporter_input(_arg(graph, clear_if, "pixel"), 4, "1")},
    )

    progress_set = set_var(pen_size, "encode progress", _num(5))
    row_index_set = set_var(progress_set, "row index", _num(0))

    # Position at the top-left pixel center.
    width_report = _arg(graph, row_index_set, "width")
    pixel_report = _arg(graph, row_index_set, "pixel")
    scaled_width = graph.reporter(
        "operator_multiply", row_index_set,
        inputs={"NUM1": _reporter_input(width_report), "NUM2": _reporter_input(pixel_report)},
    )
    left_edge = graph.reporter(
        "operator_divide", row_index_set,
        inputs={"NUM1": _reporter_input(scaled_width), "NUM2": _num(-2)},
    )
    half_pixel = graph.reporter(
        "operator_divide", row_index_set,
        inputs={"NUM1": _reporter_input(_arg(graph, row_index_set, "pixel")),
                "NUM2": _num(2)},
    )
    left_x = graph.reporter(
        "operator_add", row_index_set,
        inputs={"NUM1": _reporter_input(left_edge), "NUM2": _reporter_input(half_pixel)},
    )
    height_report = _arg(graph, row_index_set, "height")
    scaled_height = graph.reporter(
        "operator_multiply", row_index_set,
        inputs={"NUM1": _reporter_input(height_report),
                "NUM2": _reporter_input(_arg(graph, row_index_set, "pixel"))},
    )
    top_edge = graph.reporter(
        "operator_divide", row_index_set,
        inputs={"NUM1": _reporter_input(scaled_height), "NUM2": _num(2)},
    )
    top_half_pixel = graph.reporter(
        "operator_divide", row_index_set,
        inputs={"NUM1": _reporter_input(_arg(graph, row_index_set, "pixel")),
                "NUM2": _num(2)},
    )
    top_y = graph.reporter(
        "operator_subtract", row_index_set,
        inputs={"NUM1": _reporter_input(top_edge), "NUM2": _reporter_input(top_half_pixel)},
    )
    goto = graph.add(
        "motion_gotoxy", parent=row_index_set,
        inputs={"X": _reporter_input(left_x), "Y": _reporter_input(top_y)},
    )

    row_loop = graph.add("control_repeat", parent=goto)
    graph.data[row_loop]["inputs"]["TIMES"] = _reporter_input(
        _arg(graph, row_loop, "height"), 6, "1"
    )
    row_progress_reset = set_var(row_loop, "row progress", _num(0))

    # D002 reserves token code 35 at the start of a row to mean that the
    # entire row is identical to the previous frame. Consume it and let the
    # ordinary row-end motion advance to the next scanline without painting.
    row_delta_version_if = graph.add(
        "control_if", parent=row_progress_reset,
        inputs={"CONDITION": [2, "pending"]},
    )
    code_version_char = graph.reporter(
        "operator_letter_of", row_delta_version_if,
        inputs={
            "STRING": _reporter_input(_arg(graph, row_delta_version_if, "code"), 10, ""),
            "LETTER": _num(4),
        },
    )
    is_d002 = graph.reporter(
        "operator_equals", row_delta_version_if,
        inputs={"OPERAND1": _reporter_input(code_version_char, 10, "1"),
                "OPERAND2": _num("2", 10)},
    )
    graph.data[row_delta_version_if]["inputs"]["CONDITION"] = [2, is_d002]
    row_marker_if = graph.add(
        "control_if", parent=row_delta_version_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    row_marker_value = alphabet_index(
        row_marker_if, variable(row_marker_if, "encode progress")
    )
    is_row_marker = graph.reporter(
        "operator_equals", row_marker_if,
        inputs={"OPERAND1": _reporter_input(row_marker_value),
                "OPERAND2": _num(BW_DELTA_ROW_SKIP)},
    )
    graph.data[row_marker_if]["inputs"]["CONDITION"] = [2, is_row_marker]
    consume_row_marker = change_var(
        row_marker_if, "encode progress", _num(1)
    )
    mark_row_complete = set_var(
        consume_row_marker, "row progress",
        _reporter_input(_arg(graph, consume_row_marker, "width"), 4, "1"),
    )
    graph.chain(consume_row_marker, [mark_row_complete])
    graph.substack(row_marker_if, "SUBSTACK", consume_row_marker)
    graph.substack(row_delta_version_if, "SUBSTACK", row_marker_if)

    row_repeat_until = graph.add("control_repeat_until", parent=row_progress_reset)
    row_complete = graph.reporter(
        "operator_equals", row_repeat_until,
        inputs={
            "OPERAND1": _reporter_input(variable(row_repeat_until, "row progress")),
            "OPERAND2": _reporter_input(_arg(graph, row_repeat_until, "width")),
        },
    )
    graph.data[row_repeat_until]["inputs"]["CONDITION"] = [2, row_complete]

    token_index = alphabet_index(
        row_repeat_until, variable(row_repeat_until, "encode progress")
    )
    token_code_set = set_var(
        row_repeat_until, "token code", _reporter_input(token_index)
    )
    graph.substack(row_repeat_until, "SUBSTACK", token_code_set)
    token_division = graph.reporter(
        "operator_divide", token_code_set,
        inputs={"NUM1": _reporter_input(variable(token_code_set, "token code")),
                "NUM2": _num(16)},
    )
    token_color_floor = graph.reporter(
        "operator_mathop", token_code_set,
        fields={"OPERATOR": ["floor", None]},
        inputs={"NUM": _reporter_input(token_division)},
    )
    token_color_set = set_var(
        token_code_set, "token color", _reporter_input(token_color_floor)
    )
    short_length = mod_expr(
        token_color_set, variable(token_color_set, "token code"), 16
    )
    short_length_set = set_var(
        token_color_set, "run length", _reporter_input(short_length)
    )

    extended_if = graph.add(
        "control_if_else", parent=short_length_set,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_extended = equals_expr(
        extended_if, variable(extended_if, "run length"), 0
    )
    graph.data[extended_if]["inputs"]["CONDITION"] = [2, is_extended]

    # For a long run, extension<32 is one extra symbol; extension>=32
    # carries a five-bit high part followed by a five-bit low part.
    extension_test = graph.add(
        "control_if_else", parent=extended_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    extension_first_for_test_index = add_expr(
        extension_test, variable(extension_test, "encode progress"), 1
    )
    extension_first_for_test = alphabet_index(
        extension_test, extension_first_for_test_index
    )
    extension_is_short = graph.reporter(
        "operator_lt", extension_test,
        inputs={"OPERAND1": _reporter_input(extension_first_for_test),
                "OPERAND2": _num(32)},
    )
    graph.data[extension_test]["inputs"]["CONDITION"] = [2, extension_is_short]

    extension_first_for_short_index = add_expr(
        extension_test, variable(extension_test, "encode progress"), 1
    )
    extension_first_for_short = alphabet_index(
        extension_test, extension_first_for_short_index
    )
    short_extended_length = graph.reporter(
        "operator_add", extension_test,
        inputs={"NUM1": _num(16), "NUM2": _reporter_input(extension_first_for_short)},
    )
    short_extended_set = set_var(
        extension_test, "run length", _reporter_input(short_extended_length)
    )
    short_advance = change_var(
        extension_test, "encode progress", _num(2)
    )
    graph.chain(short_extended_set, [short_advance])

    extension_low_index = add_expr(
        extension_test, variable(extension_test, "encode progress"), 2
    )
    extension_low = alphabet_index(extension_test, extension_low_index)
    extension_first_for_length_index = add_expr(
        extension_test, variable(extension_test, "encode progress"), 1
    )
    extension_first_for_length = alphabet_index(
        extension_test, extension_first_for_length_index
    )
    extension_high_adjusted = subtract_expr(
        extension_test, extension_first_for_length, 32
    )
    high_times_32 = multiply_expr(extension_test, extension_high_adjusted, 32)
    high_low_combined = graph.reporter(
        "operator_add", extension_test,
        inputs={"NUM1": _reporter_input(high_times_32),
                "NUM2": _reporter_input(extension_low)},
    )
    long_extended_length = graph.reporter(
        "operator_add", extension_test,
        inputs={"NUM1": _num(16), "NUM2": _reporter_input(high_low_combined)},
    )
    long_extended_set = set_var(
        extension_test, "run length", _reporter_input(long_extended_length)
    )
    long_advance = change_var(
        extension_test, "encode progress", _num(3)
    )
    graph.chain(long_extended_set, [long_advance])
    graph.substack(extension_test, "SUBSTACK", short_extended_set)
    graph.substack(extension_test, "SUBSTACK2", long_extended_set)
    graph.chain(token_code_set, [token_color_set])
    graph.chain(token_color_set, [short_length_set])
    graph.chain(short_length_set, [extended_if])
    graph.substack(extended_if, "SUBSTACK", extension_test)
    direct_advance = change_var(
        extended_if, "encode progress", _num(1)
    )
    graph.substack(extended_if, "SUBSTACK2", direct_advance)

    # Token 3 is an unchanged span in D001; move over it without painting.
    skip_if = graph.add(
        "control_if_else", parent=extended_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_skip = equals_expr(skip_if, variable(skip_if, "token color"), 3)
    graph.data[skip_if]["inputs"]["CONDITION"] = [2, is_skip]

    skip_up = graph.add("pen_penUp", parent=skip_if)
    skip_distance = multiply_expr(
        skip_if, variable(skip_if, "run length"), 1
    )
    skip_pixel = _arg(graph, skip_if, "pixel")
    skip_scaled = graph.reporter(
        "operator_multiply", skip_if,
        inputs={"NUM1": _reporter_input(skip_distance),
                "NUM2": _reporter_input(skip_pixel)},
    )
    skip_move = graph.add(
        "motion_changexby", parent=skip_up,
        inputs={"DX": _reporter_input(skip_scaled)},
    )
    graph.substack(skip_if, "SUBSTACK", skip_up)
    graph.chain(skip_up, [skip_move])

    color_if = graph.add(
        "control_if_else", parent=skip_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_black = equals_expr(color_if, variable(color_if, "token color"), 0)
    graph.data[color_if]["inputs"]["CONDITION"] = [2, is_black]
    black = graph.add(
        "pen_setPenColorToColor", parent=color_if,
        inputs={"COLOR": _num("#000000", 9)},
    )
    second_color_if = graph.add(
        "control_if_else", parent=color_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_white = equals_expr(second_color_if, variable(second_color_if, "token color"), 1)
    graph.data[second_color_if]["inputs"]["CONDITION"] = [2, is_white]
    white = graph.add(
        "pen_setPenColorToColor", parent=second_color_if,
        inputs={"COLOR": _num("#ffffff", 9)},
    )
    gray_if = graph.add(
        "control_if_else", parent=second_color_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    even_row = graph.reporter(
        "operator_equals", gray_if,
        inputs={
            "OPERAND1": _reporter_input(
                graph.reporter(
                    "operator_mod", gray_if,
                    inputs={"NUM1": _reporter_input(variable(gray_if, "row index")),
                            "NUM2": _num(2)},
                )
            ),
            "OPERAND2": _num(0),
        },
    )
    graph.data[gray_if]["inputs"]["CONDITION"] = [2, even_row]
    gray_black = graph.add(
        "pen_setPenColorToColor", parent=gray_if,
        inputs={"COLOR": _num("#000000", 9)},
    )
    gray_white = graph.add(
        "pen_setPenColorToColor", parent=gray_if,
        inputs={"COLOR": _num("#ffffff", 9)},
    )
    graph.substack(gray_if, "SUBSTACK", gray_black)
    graph.substack(gray_if, "SUBSTACK2", gray_white)
    graph.substack(second_color_if, "SUBSTACK", white)
    graph.substack(second_color_if, "SUBSTACK2", gray_if)
    graph.substack(color_if, "SUBSTACK", black)
    graph.substack(color_if, "SUBSTACK2", second_color_if)

    pen_down = graph.add("pen_penDown", parent=color_if)
    run_minus_one = subtract_expr(pen_down, variable(pen_down, "run length"), 1)
    drawn_distance = graph.reporter(
        "operator_multiply", pen_down,
        inputs={"NUM1": _reporter_input(run_minus_one),
                "NUM2": _reporter_input(_arg(graph, pen_down, "pixel"))},
    )
    draw_move = graph.add(
        "motion_changexby", parent=pen_down,
        inputs={"DX": _reporter_input(drawn_distance)},
    )
    pen_up = graph.add("pen_penUp", parent=draw_move)
    advance_x = graph.add(
        "motion_changexby", parent=pen_up,
        inputs={"DX": _reporter_input(_arg(graph, pen_up, "pixel"))},
    )
    graph.substack(skip_if, "SUBSTACK2", color_if)
    graph.chain(color_if, [pen_down])
    graph.chain(pen_down, [draw_move])
    graph.chain(draw_move, [pen_up])
    graph.chain(pen_up, [advance_x])

    row_progress_add = change_var(
        skip_if, "row progress",
        _reporter_input(variable(skip_if, "run length")),
    )
    graph.chain(extended_if, [skip_if])
    graph.chain(skip_if, [row_progress_add])

    # Return to the left edge and advance one full Pen pixel row.
    reset_width = _arg(graph, row_repeat_until, "width")
    reset_pixel = _arg(graph, row_repeat_until, "pixel")
    reset_scaled_width = graph.reporter(
        "operator_multiply", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_width),
                "NUM2": _reporter_input(reset_pixel)},
    )
    reset_left_edge = graph.reporter(
        "operator_divide", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_scaled_width), "NUM2": _num(-2)},
    )
    reset_half_pixel = graph.reporter(
        "operator_divide", row_repeat_until,
        inputs={"NUM1": _reporter_input(_arg(graph, row_repeat_until, "pixel")),
                "NUM2": _num(2)},
    )
    reset_left_x = graph.reporter(
        "operator_add", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_left_edge),
                "NUM2": _reporter_input(reset_half_pixel)},
    )
    reset_x = graph.add(
        "motion_setx", parent=row_repeat_until,
        inputs={"X": _reporter_input(reset_left_x)},
    )
    negative_y = graph.reporter(
        "operator_multiply", row_repeat_until,
        inputs={"NUM1": _reporter_input(_arg(graph, row_repeat_until, "pixel")),
                "NUM2": _num(-1)},
    )
    move_down = graph.add(
        "motion_changeyby", parent=reset_x,
        inputs={"DY": _reporter_input(negative_y)},
    )
    row_index_add = change_var(row_repeat_until, "row index", _num(1))

    graph.substack(row_loop, "SUBSTACK", row_progress_reset)
    graph.chain(row_progress_reset, [row_delta_version_if, row_repeat_until])
    graph.chain(row_repeat_until, [reset_x, move_down, row_index_add])
    graph.chain(goto, [row_loop])
    graph.chain(row_index_set, [goto])
    graph.chain(progress_set, [row_index_set])
    graph.chain(pen_size, [progress_set])
    graph.chain(clear_if, [pen_size])
    graph.chain(definition, [clear_if])
    return definition, arg_ids



def _build_color16_play_frame_procedure(
    graph: _Blocks,
    variable_ids: dict[str, str],
    alphabet_list_id: str,
    color_palette_list_id: str,
    packed_palette_list_id: str,
    *,
    top_y: int,
) -> tuple[str, list[str]]:
    """Build a Scratch-native decoder for C017/E017 variable-bit-depth color runs."""
    definition, _prototype, arg_ids = _add_procedure_header(
        graph, "draw frame width %s height %s pixel %s code %s",
        ["width", "height", "pixel", "code"], warp=True, top_level=True,
    )
    graph.data[definition]["y"] = top_y

    def set_var(parent: str, key: str, value: list[Any]) -> str:
        return graph.add(
            "data_setvariableto", parent=parent,
            fields={"VARIABLE": [key, variable_ids[key]]},
            inputs={"VALUE": value},
        )

    def change_var(parent: str, key: str, value: list[Any]) -> str:
        return graph.add(
            "data_changevariableby", parent=parent,
            fields={"VARIABLE": [key, variable_ids[key]]},
            inputs={"VALUE": value},
        )

    def variable(parent: str, key: str) -> str:
        return _variable(graph, parent, key, variable_ids[key])

    def add_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_add", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def subtract_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_subtract", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def multiply_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_multiply", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def equals_expr(parent: str, left: str, right: int | str) -> str:
        return graph.reporter(
            "operator_equals", parent,
            inputs={
                "OPERAND1": _reporter_input(left),
                "OPERAND2": _num(right, 10 if isinstance(right, str) else 4),
            },
        )

    def alphabet_index(parent: str, char_index: str) -> str:
        char = _letter_of(graph, parent, char_index)
        item_number = graph.reporter(
            "data_itemnumoflist", parent,
            fields={"LIST": ["codec alphabet", alphabet_list_id]},
            inputs={"ITEM": _reporter_input(char, 10, "")},
        )
        return graph.reporter(
            "operator_subtract", parent,
            inputs={"NUM1": _reporter_input(item_number), "NUM2": _num(1)},
        )

    skip_repeat_if = graph.add(
        "control_if", parent=definition,
        inputs={"CONDITION": [2, "pending"]},
    )
    repeat_code_char = graph.reporter(
        "operator_letter_of", skip_repeat_if,
        inputs={
            "STRING": _reporter_input(_arg(graph, skip_repeat_if, "code"), 10, ""),
            "LETTER": _num(1),
        },
    )
    is_repeat_frame = graph.reporter(
        "operator_equals", skip_repeat_if,
        inputs={
            "OPERAND1": _reporter_input(repeat_code_char, 10, "R"),
            "OPERAND2": _num("R", 10),
        },
    )
    not_repeat_frame = graph.reporter(
        "operator_not", skip_repeat_if,
        inputs={"OPERAND": [2, is_repeat_frame]},
    )
    graph.data[skip_repeat_if]["inputs"]["CONDITION"] = [2, not_repeat_frame]

    clear_if = graph.add(
        "control_if", parent=skip_repeat_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    code_for_mode = _arg(graph, clear_if, "code")
    mode_char = graph.reporter(
        "operator_letter_of", clear_if,
        inputs={"STRING": _reporter_input(code_for_mode, 10, ""),
                "LETTER": _num(1)},
    )
    is_keyframe = graph.reporter(
        "operator_equals", clear_if,
        inputs={"OPERAND1": _reporter_input(mode_char, 10, "C"),
                "OPERAND2": _num("C", 10)},
    )
    graph.data[clear_if]["inputs"]["CONDITION"] = [2, is_keyframe]
    clear = graph.add("pen_clear", parent=clear_if)
    graph.substack(clear_if, "SUBSTACK", clear)
    pen_size = graph.add(
        "pen_setPenSizeTo", parent=clear_if,
        inputs={"SIZE": _reporter_input(_arg(graph, clear_if, "pixel"), 4, "1")},
    )

    progress_set = set_var(pen_size, "encode progress", _num(5))
    width_report = _arg(graph, progress_set, "width")
    pixel_report = _arg(graph, progress_set, "pixel")
    scaled_width = graph.reporter(
        "operator_multiply", progress_set,
        inputs={"NUM1": _reporter_input(width_report), "NUM2": _reporter_input(pixel_report)},
    )
    left_edge = graph.reporter(
        "operator_divide", progress_set,
        inputs={"NUM1": _reporter_input(scaled_width), "NUM2": _num(-2)},
    )
    half_pixel = graph.reporter(
        "operator_divide", progress_set,
        inputs={"NUM1": _reporter_input(_arg(graph, progress_set, "pixel")),
                "NUM2": _num(2)},
    )
    left_x = graph.reporter(
        "operator_add", progress_set,
        inputs={"NUM1": _reporter_input(left_edge), "NUM2": _reporter_input(half_pixel)},
    )
    height_report = _arg(graph, progress_set, "height")
    scaled_height = graph.reporter(
        "operator_multiply", progress_set,
        inputs={"NUM1": _reporter_input(height_report),
                "NUM2": _reporter_input(_arg(graph, progress_set, "pixel"))},
    )
    top_edge = graph.reporter(
        "operator_divide", progress_set,
        inputs={"NUM1": _reporter_input(scaled_height), "NUM2": _num(2)},
    )
    top_half_pixel = graph.reporter(
        "operator_divide", progress_set,
        inputs={"NUM1": _reporter_input(_arg(graph, progress_set, "pixel")),
                "NUM2": _num(2)},
    )
    top_y = graph.reporter(
        "operator_subtract", progress_set,
        inputs={"NUM1": _reporter_input(top_edge), "NUM2": _reporter_input(top_half_pixel)},
    )
    goto = graph.add(
        "motion_gotoxy", parent=progress_set,
        inputs={"X": _reporter_input(left_x), "Y": _reporter_input(top_y)},
    )

    row_loop = graph.add("control_repeat", parent=goto)
    graph.data[row_loop]["inputs"]["TIMES"] = _reporter_input(
        _arg(graph, row_loop, "height"), 6, "1"
    )
    row_progress_reset = set_var(row_loop, "row progress", _num(0))
    row_repeat_until = graph.add("control_repeat_until", parent=row_progress_reset)
    row_complete = graph.reporter(
        "operator_equals", row_repeat_until,
        inputs={
            "OPERAND1": _reporter_input(variable(row_repeat_until, "row progress")),
            "OPERAND2": _reporter_input(_arg(graph, row_repeat_until, "width")),
        },
    )
    graph.data[row_repeat_until]["inputs"]["CONDITION"] = [2, row_complete]

    token_index = alphabet_index(
        row_repeat_until, variable(row_repeat_until, "encode progress")
    )
    token_code_set = set_var(
        row_repeat_until, "token code", _reporter_input(token_index)
    )
    graph.substack(row_repeat_until, "SUBSTACK", token_code_set)

    # A dedicated first-symbol marker skips an entire row from the previous frame.
    row_skip_if = graph.add(
        "control_if_else", parent=token_code_set,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_row_skip = equals_expr(
        row_skip_if, variable(row_skip_if, "token code"), COLOR16_ROW_SKIP
    )
    graph.data[row_skip_if]["inputs"]["CONDITION"] = [2, is_row_skip]
    row_skip_color_set = set_var(
        row_skip_if, "token color", _num(COLOR16_RUNTIME_SKIP)
    )
    row_width_arg = _arg(graph, row_skip_color_set, "width")
    row_skip_length_set = set_var(
        row_skip_color_set, "run length", _reporter_input(row_width_arg)
    )
    row_skip_advance = change_var(
        row_skip_length_set, "encode progress", _num(1)
    )
    graph.chain(row_skip_color_set, [
        row_skip_length_set, row_skip_advance,
    ])
    graph.substack(row_skip_if, "SUBSTACK", row_skip_color_set)

    # A tile marker preserves one aligned 8-pixel row segment from an unchanged 8x8 tile.
    tile_skip_if = graph.add(
        "control_if_else", parent=row_skip_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_tile_skip = equals_expr(
        tile_skip_if, variable(tile_skip_if, "token code"), COLOR16_TILE_SKIP
    )
    graph.data[tile_skip_if]["inputs"]["CONDITION"] = [2, is_tile_skip]
    tile_skip_color_set = set_var(
        tile_skip_if, "token color", _num(COLOR16_RUNTIME_SKIP)
    )
    tile_skip_length_set = set_var(
        tile_skip_color_set, "run length", _num(COLOR16_TILE_SIZE)
    )
    tile_skip_advance = change_var(
        tile_skip_length_set, "encode progress", _num(1)
    )
    graph.chain(tile_skip_color_set, [tile_skip_length_set, tile_skip_advance])
    graph.substack(tile_skip_if, "SUBSTACK", tile_skip_color_set)

    # A single alphabet symbol stores token*2 + (run_length-1) for lengths 1 or 2.
    # Symbol 63 escapes to a token and a variable-length run length.
    escape_if = graph.add(
        "control_if_else", parent=tile_skip_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_escape = equals_expr(
        escape_if, variable(escape_if, "token code"), COLOR16_ESCAPE
    )
    graph.data[escape_if]["inputs"]["CONDITION"] = [2, is_escape]

    escape_token_index = add_expr(
        escape_if, variable(escape_if, "encode progress"), 1
    )
    escape_token_code = alphabet_index(escape_if, escape_token_index)
    escape_token_set = set_var(
        escape_if, "token code", _reporter_input(escape_token_code)
    )

    packed_token_if = graph.add(
        "control_if_else", parent=escape_token_set,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_packed_token = graph.reporter(
        "operator_gt", packed_token_if,
        inputs={
            "OPERAND1": _reporter_input(variable(packed_token_if, "token code")),
            "OPERAND2": _num(COLOR16_SKIP),
        },
    )
    graph.data[packed_token_if]["inputs"]["CONDITION"] = [2, is_packed_token]
    packed_sentinel = graph.reporter(
        "operator_subtract", packed_token_if,
        inputs={
            "NUM1": _num(15),
            "NUM2": _reporter_input(variable(packed_token_if, "token code")),
        },
    )
    packed_color_set = set_var(
        packed_token_if, "token color", _reporter_input(packed_sentinel)
    )
    normal_escape_color = subtract_expr(
        packed_token_if, variable(packed_token_if, "token code"), 1
    )
    normal_color_set = set_var(
        packed_token_if, "token color", _reporter_input(normal_escape_color)
    )
    graph.substack(packed_token_if, "SUBSTACK", packed_color_set)
    graph.substack(packed_token_if, "SUBSTACK2", normal_color_set)

    escape_length_index = add_expr(
        packed_token_if, variable(packed_token_if, "encode progress"), 2
    )
    escape_length_code = alphabet_index(packed_token_if, escape_length_index)
    escape_code_set = set_var(
        packed_token_if, "token code", _reporter_input(escape_length_code)
    )

    long_length_if = graph.add(
        "control_if_else", parent=escape_code_set,
        inputs={"CONDITION": [2, "pending"]},
    )
    long_marker = equals_expr(
        long_length_if, variable(long_length_if, "token code"), 63
    )
    graph.data[long_length_if]["inputs"]["CONDITION"] = [2, long_marker]

    short_length = graph.reporter(
        "operator_add", long_length_if,
        inputs={"NUM1": _num(3),
                "NUM2": _reporter_input(variable(long_length_if, "token code"))},
    )
    short_length_set = set_var(
        long_length_if, "run length", _reporter_input(short_length)
    )
    short_advance = change_var(
        long_length_if, "encode progress", _num(3)
    )
    graph.chain(short_length_set, [short_advance])
    graph.substack(long_length_if, "SUBSTACK2", short_length_set)

    # C017/E017 use a little-endian 5-bit varint. Bit 5 means another
    # symbol follows; the remaining five bits extend the run length.
    extended_length_set = set_var(long_length_if, "run length", _num(66))
    multiplier_set = set_var(
        extended_length_set, "length multiplier", _num(1)
    )
    continuation_set = set_var(
        multiplier_set, "length continuation", _num(1)
    )
    extension_start = change_var(
        continuation_set, "encode progress", _num(3)
    )

    extension_loop = graph.add(
        "control_repeat_until", parent=extension_start,
        inputs={"CONDITION": [2, "pending"]},
    )
    extension_finished = equals_expr(
        extension_loop, variable(extension_loop, "length continuation"), 0
    )
    graph.data[extension_loop]["inputs"]["CONDITION"] = [2, extension_finished]

    extension_digit = alphabet_index(
        extension_loop, variable(extension_loop, "encode progress")
    )
    extension_digit_set = set_var(
        extension_loop, "token code", _reporter_input(extension_digit)
    )
    digit_payload = graph.reporter(
        "operator_mod", extension_digit_set,
        inputs={
            "NUM1": _reporter_input(variable(extension_digit_set, "token code")),
            "NUM2": _num(32),
        },
    )
    weighted_payload = graph.reporter(
        "operator_multiply", extension_digit_set,
        inputs={
            "NUM1": _reporter_input(digit_payload),
            "NUM2": _reporter_input(variable(extension_digit_set, "length multiplier")),
        },
    )
    updated_length = graph.reporter(
        "operator_add", extension_digit_set,
        inputs={
            "NUM1": _reporter_input(variable(extension_digit_set, "run length")),
            "NUM2": _reporter_input(weighted_payload),
        },
    )
    updated_length_set = set_var(
        extension_digit_set, "run length", _reporter_input(updated_length)
    )

    continuation_if = graph.add(
        "control_if_else", parent=updated_length_set,
        inputs={"CONDITION": [2, "pending"]},
    )
    digit_has_more = graph.reporter(
        "operator_gt", continuation_if,
        inputs={
            "OPERAND1": _reporter_input(variable(continuation_if, "token code")),
            "OPERAND2": _num(31),
        },
    )
    graph.data[continuation_if]["inputs"]["CONDITION"] = [2, digit_has_more]
    continuation_true = set_var(
        continuation_if, "length continuation", _num(1)
    )
    continuation_false = set_var(
        continuation_if, "length continuation", _num(0)
    )
    graph.substack(continuation_if, "SUBSTACK", continuation_true)
    graph.substack(continuation_if, "SUBSTACK2", continuation_false)

    next_multiplier = multiply_expr(
        continuation_if, variable(continuation_if, "length multiplier"), 32
    )
    next_multiplier_set = set_var(
        continuation_if, "length multiplier", _reporter_input(next_multiplier)
    )
    next_digit = change_var(
        continuation_if, "encode progress", _num(1)
    )
    graph.chain(extension_digit_set, [
        updated_length_set, continuation_if, next_multiplier_set, next_digit,
    ])
    graph.substack(extension_loop, "SUBSTACK", extension_digit_set)
    graph.chain(extended_length_set, [
        multiplier_set, continuation_set, extension_start,
    ])
    graph.chain(extension_start, [extension_loop])
    graph.substack(long_length_if, "SUBSTACK", extended_length_set)
    graph.chain(escape_token_set, [packed_token_if, escape_code_set, long_length_if])

    # Local-palette modes carry 2, 4, or 8 palette indices before pixel data.
    local_palette_if = graph.add(
        "control_if", parent=long_length_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    needs_local_palette = graph.reporter(
        "operator_lt", local_palette_if,
        inputs={
            "OPERAND1": _reporter_input(variable(local_palette_if, "token color")),
            "OPERAND2": _num(-2),
        },
    )
    graph.data[local_palette_if]["inputs"]["CONDITION"] = [2, needs_local_palette]

    map_count_reset = set_var(local_palette_if, "packed map count", _num(0))
    one_bit_if = graph.add(
        "control_if_else", parent=map_count_reset,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_one_bit = equals_expr(one_bit_if, variable(one_bit_if, "token color"), -3)
    graph.data[one_bit_if]["inputs"]["CONDITION"] = [2, is_one_bit]
    map_count_two = set_var(one_bit_if, "packed map count", _num(2))

    two_bit_if = graph.add(
        "control_if_else", parent=one_bit_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_two_bit = equals_expr(two_bit_if, variable(two_bit_if, "token color"), -4)
    graph.data[two_bit_if]["inputs"]["CONDITION"] = [2, is_two_bit]
    map_count_four = set_var(two_bit_if, "packed map count", _num(4))

    three_bit_if = graph.add(
        "control_if", parent=two_bit_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_three_bit = equals_expr(three_bit_if, variable(three_bit_if, "token color"), -5)
    graph.data[three_bit_if]["inputs"]["CONDITION"] = [2, is_three_bit]
    map_count_eight = set_var(three_bit_if, "packed map count", _num(8))

    graph.substack(one_bit_if, "SUBSTACK", map_count_two)
    graph.substack(one_bit_if, "SUBSTACK2", two_bit_if)
    graph.substack(two_bit_if, "SUBSTACK", map_count_four)
    graph.substack(two_bit_if, "SUBSTACK2", three_bit_if)
    graph.substack(three_bit_if, "SUBSTACK", map_count_eight)

    map_index_reset = set_var(local_palette_if, "packed map index", _num(1))
    map_loop = graph.add("control_repeat", parent=map_index_reset)
    graph.data[map_loop]["inputs"]["TIMES"] = _reporter_input(
        variable(map_loop, "packed map count"), 6, "0"
    )
    map_symbol = alphabet_index(map_loop, variable(map_loop, "encode progress"))
    map_replace = graph.add(
        "data_replaceitemoflist", parent=map_loop,
        fields={"LIST": ["packed palette", packed_palette_list_id]},
        inputs={
            "INDEX": _reporter_input(variable(map_loop, "packed map index")),
            "ITEM": _reporter_input(map_symbol),
        },
    )
    map_stream_advance = change_var(map_replace, "encode progress", _num(1))
    map_index_advance = change_var(
        map_stream_advance, "packed map index", _num(1)
    )
    graph.chain(map_replace, [map_stream_advance, map_index_advance])
    graph.substack(map_loop, "SUBSTACK", map_replace)
    graph.chain(map_count_reset, [one_bit_if, map_index_reset, map_loop])
    graph.substack(local_palette_if, "SUBSTACK", map_count_reset)
    graph.chain(long_length_if, [local_palette_if])

    # Non-escaped symbols decode to one or two pixels.
    direct_color_division = graph.reporter(
        "operator_divide", escape_if,
        inputs={"NUM1": _reporter_input(variable(escape_if, "token code")),
                "NUM2": _num(2)},
    )
    direct_color_quotient = graph.reporter(
        "operator_mathop", escape_if,
        fields={"OPERATOR": ["floor", None]},
        inputs={"NUM": _reporter_input(direct_color_division)},
    )
    direct_color = subtract_expr(escape_if, direct_color_quotient, 1)
    direct_color_set = set_var(
        escape_if, "token color", _reporter_input(direct_color)
    )
    direct_length_mod = graph.reporter(
        "operator_mod", direct_color_set,
        inputs={"NUM1": _reporter_input(variable(direct_color_set, "token code")),
                "NUM2": _num(2)},
    )
    direct_length = graph.reporter(
        "operator_add", direct_color_set,
        inputs={"NUM1": _reporter_input(direct_length_mod), "NUM2": _num(1)},
    )
    direct_length_set = set_var(
        direct_color_set, "run length", _reporter_input(direct_length)
    )
    direct_advance = change_var(
        direct_length_set, "encode progress", _num(1)
    )
    graph.chain(direct_color_set, [direct_length_set, direct_advance])
    graph.substack(escape_if, "SUBSTACK", escape_token_set)
    graph.substack(escape_if, "SUBSTACK2", direct_color_set)
    graph.substack(tile_skip_if, "SUBSTACK2", escape_if)
    graph.substack(row_skip_if, "SUBSTACK2", tile_skip_if)

    # Token 16 means "keep the pixels already on the Pen canvas".
    draw_if = graph.add(
        "control_if_else", parent=row_skip_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_skip = equals_expr(
        draw_if, variable(draw_if, "token color"), COLOR16_RUNTIME_SKIP
    )
    graph.data[draw_if]["inputs"]["CONDITION"] = [2, is_skip]

    skip_up = graph.add("pen_penUp", parent=draw_if)
    skip_distance = multiply_expr(
        draw_if, variable(draw_if, "run length"), 1
    )
    skip_scaled = graph.reporter(
        "operator_multiply", draw_if,
        inputs={"NUM1": _reporter_input(skip_distance),
                "NUM2": _reporter_input(_arg(graph, draw_if, "pixel"))},
    )
    skip_move = graph.add(
        "motion_changexby", parent=skip_up,
        inputs={"DX": _reporter_input(skip_scaled)},
    )
    graph.substack(draw_if, "SUBSTACK", skip_up)
    graph.chain(skip_up, [skip_move])

    packed_or_color_if = graph.add(
        "control_if_else", parent=draw_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_packed = graph.reporter(
        "operator_lt", packed_or_color_if,
        inputs={
            "OPERAND1": _reporter_input(variable(packed_or_color_if, "token color")),
            "OPERAND2": _num(-1),
        },
    )
    graph.data[packed_or_color_if]["inputs"]["CONDITION"] = [2, is_packed]

    packed_loop = graph.add("control_repeat", parent=packed_or_color_if)
    packed_group_count = graph.reporter(
        "operator_divide", packed_or_color_if,
        inputs={
            "NUM1": _reporter_input(variable(packed_or_color_if, "run length")),
            "NUM2": _num(3),
        },
    )
    graph.data[packed_loop]["inputs"]["TIMES"] = _reporter_input(
        packed_group_count, 6, "1"
    )

    packed_a_index = alphabet_index(
        packed_loop, variable(packed_loop, "encode progress")
    )
    packed_a_set = set_var(
        packed_loop, "packed a", _reporter_input(packed_a_index)
    )
    packed_b_position = add_expr(
        packed_a_set, variable(packed_a_set, "encode progress"), 1
    )
    packed_b_index = alphabet_index(packed_a_set, packed_b_position)
    packed_b_set = set_var(
        packed_a_set, "packed b", _reporter_input(packed_b_index)
    )

    first_division = graph.reporter(
        "operator_divide", packed_b_set,
        inputs={
            "NUM1": _reporter_input(variable(packed_b_set, "packed a")),
            "NUM2": _num(4),
        },
    )
    first_color = graph.reporter(
        "operator_mathop", packed_b_set,
        fields={"OPERATOR": ["floor", None]},
        inputs={"NUM": _reporter_input(first_division)},
    )
    first_color_set = set_var(
        packed_b_set, "packed color", _reporter_input(first_color)
    )

    def append_packed_pixel(parent: str) -> tuple[str, str]:
        palette_index = add_expr(
            parent, variable(parent, "packed color"), 1
        )
        palette_item = graph.reporter(
            "data_itemoflist", parent,
            fields={"LIST": ["color palette", color_palette_list_id]},
            inputs={"INDEX": _reporter_input(palette_index)},
        )
        set_pixel_color = graph.add(
            "pen_setPenColorToColor", parent=parent,
            inputs={"COLOR": _reporter_input(palette_item, 9, "#000000")},
        )
        pen_down = graph.add("pen_penDown", parent=set_pixel_color)
        draw_pixel = graph.add(
            "motion_changexby", parent=pen_down,
            inputs={"DX": _num(0)},
        )
        pen_up = graph.add("pen_penUp", parent=draw_pixel)
        advance_x = graph.add(
            "motion_changexby", parent=pen_up,
            inputs={"DX": _reporter_input(_arg(graph, pen_up, "pixel"))},
        )
        graph.chain(set_pixel_color, [pen_down, draw_pixel, pen_up, advance_x])
        return set_pixel_color, advance_x

    first_pixel, first_pixel_tail = append_packed_pixel(first_color_set)

    a_remainder = graph.reporter(
        "operator_mod", first_pixel_tail,
        inputs={
            "NUM1": _reporter_input(variable(first_pixel_tail, "packed a")),
            "NUM2": _num(4),
        },
    )
    a_remainder_times_four = graph.reporter(
        "operator_multiply", first_pixel_tail,
        inputs={"NUM1": _reporter_input(a_remainder), "NUM2": _num(4)},
    )
    second_division = graph.reporter(
        "operator_divide", first_pixel_tail,
        inputs={
            "NUM1": _reporter_input(variable(first_pixel_tail, "packed b")),
            "NUM2": _num(16),
        },
    )
    second_high_nibble = graph.reporter(
        "operator_mathop", first_pixel_tail,
        fields={"OPERATOR": ["floor", None]},
        inputs={"NUM": _reporter_input(second_division)},
    )
    second_color = graph.reporter(
        "operator_add", first_pixel_tail,
        inputs={
            "NUM1": _reporter_input(a_remainder_times_four),
            "NUM2": _reporter_input(second_high_nibble),
        },
    )
    second_color_set = set_var(
        first_pixel_tail, "packed color", _reporter_input(second_color)
    )
    second_pixel, second_pixel_tail = append_packed_pixel(second_color_set)

    third_color = graph.reporter(
        "operator_mod", second_pixel_tail,
        inputs={
            "NUM1": _reporter_input(variable(second_pixel_tail, "packed b")),
            "NUM2": _num(16),
        },
    )
    third_color_set = set_var(
        second_pixel_tail, "packed color", _reporter_input(third_color)
    )
    third_pixel, third_pixel_tail = append_packed_pixel(third_color_set)
    packed_stream_advance = change_var(
        third_pixel_tail, "encode progress", _num(2)
    )

    graph.chain(packed_a_set, [
        packed_b_set, first_color_set, first_pixel,
    ])
    graph.chain(first_pixel_tail, [second_color_set, second_pixel])
    graph.chain(second_pixel_tail, [third_color_set, third_pixel])
    graph.chain(third_pixel_tail, [packed_stream_advance])
    graph.substack(packed_loop, "SUBSTACK", packed_a_set)

    def build_local_palette_loop(
        parent: str,
        *,
        group_size: int,
        divisors: tuple[int, ...],
        modulus: int,
    ) -> str:
        loop = graph.add("control_repeat", parent=parent)
        group_count = graph.reporter(
            "operator_divide", parent,
            inputs={
                "NUM1": _reporter_input(variable(parent, "run length")),
                "NUM2": _num(group_size),
            },
        )
        graph.data[loop]["inputs"]["TIMES"] = _reporter_input(group_count, 6, "1")
        symbol_index = alphabet_index(loop, variable(loop, "encode progress"))
        symbol_set = set_var(loop, "packed a", _reporter_input(symbol_index))
        current = symbol_set

        for divisor in divisors:
            divided = graph.reporter(
                "operator_divide", current,
                inputs={
                    "NUM1": _reporter_input(variable(current, "packed a")),
                    "NUM2": _num(divisor),
                },
            )
            floored = graph.reporter(
                "operator_mathop", current,
                fields={"OPERATOR": ["floor", None]},
                inputs={"NUM": _reporter_input(divided)},
            )
            local_index = graph.reporter(
                "operator_mod", current,
                inputs={
                    "NUM1": _reporter_input(floored),
                    "NUM2": _num(modulus),
                },
            )
            map_index = add_expr(current, local_index, 1)
            mapped_color = graph.reporter(
                "data_itemoflist", current,
                fields={"LIST": ["packed palette", packed_palette_list_id]},
                inputs={"INDEX": _reporter_input(map_index)},
            )
            color_set = set_var(
                current, "packed color", _reporter_input(mapped_color)
            )
            pixel_block, pixel_tail = append_packed_pixel(color_set)
            graph.chain(current, [color_set, pixel_block])
            current = pixel_tail

        stream_advance = change_var(current, "encode progress", _num(1))
        graph.chain(current, [stream_advance])
        graph.substack(loop, "SUBSTACK", symbol_set)
        return loop

    one_bit_loop = build_local_palette_loop(
        packed_or_color_if,
        group_size=6, divisors=(32, 16, 8, 4, 2, 1), modulus=2,
    )
    two_bit_loop = build_local_palette_loop(
        packed_or_color_if,
        group_size=3, divisors=(16, 4, 1), modulus=4,
    )
    three_bit_loop = build_local_palette_loop(
        packed_or_color_if,
        group_size=2, divisors=(8, 1), modulus=8,
    )

    packed_mode_if = graph.add(
        "control_if_else", parent=packed_or_color_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_full_palette_pack = equals_expr(
        packed_mode_if, variable(packed_mode_if, "token color"), -2
    )
    graph.data[packed_mode_if]["inputs"]["CONDITION"] = [2, is_full_palette_pack]

    one_bit_mode_if = graph.add(
        "control_if_else", parent=packed_mode_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_one_bit_mode = equals_expr(
        one_bit_mode_if, variable(one_bit_mode_if, "token color"), -3
    )
    graph.data[one_bit_mode_if]["inputs"]["CONDITION"] = [2, is_one_bit_mode]
    two_bit_mode_if = graph.add(
        "control_if_else", parent=one_bit_mode_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_two_bit_mode = equals_expr(
        two_bit_mode_if, variable(two_bit_mode_if, "token color"), -4
    )
    graph.data[two_bit_mode_if]["inputs"]["CONDITION"] = [2, is_two_bit_mode]
    three_bit_mode_if = graph.add(
        "control_if", parent=two_bit_mode_if,
        inputs={"CONDITION": [2, "pending"]},
    )
    is_three_bit_mode = equals_expr(
        three_bit_mode_if, variable(three_bit_mode_if, "token color"), -5
    )
    graph.data[three_bit_mode_if]["inputs"]["CONDITION"] = [2, is_three_bit_mode]

    graph.substack(three_bit_mode_if, "SUBSTACK", three_bit_loop)
    graph.substack(two_bit_mode_if, "SUBSTACK", two_bit_loop)
    graph.substack(two_bit_mode_if, "SUBSTACK2", three_bit_mode_if)
    graph.substack(one_bit_mode_if, "SUBSTACK", one_bit_loop)
    graph.substack(one_bit_mode_if, "SUBSTACK2", two_bit_mode_if)
    graph.substack(packed_mode_if, "SUBSTACK", packed_loop)
    graph.substack(packed_mode_if, "SUBSTACK2", one_bit_mode_if)
    graph.substack(packed_or_color_if, "SUBSTACK", packed_mode_if)

    palette_index = add_expr(
        packed_or_color_if, variable(packed_or_color_if, "token color"), 1
    )
    palette_item = graph.reporter(
        "data_itemoflist", packed_or_color_if,
        fields={"LIST": ["color palette", color_palette_list_id]},
        inputs={"INDEX": _reporter_input(palette_index)},
    )
    set_color = graph.add(
        "pen_setPenColorToColor", parent=packed_or_color_if,
        inputs={"COLOR": _reporter_input(palette_item, 9, "#000000")},
    )
    pen_down = graph.add("pen_penDown", parent=set_color)
    run_minus_one = subtract_expr(
        pen_down, variable(pen_down, "run length"), 1
    )
    drawn_distance = graph.reporter(
        "operator_multiply", pen_down,
        inputs={"NUM1": _reporter_input(run_minus_one),
                "NUM2": _reporter_input(_arg(graph, pen_down, "pixel"))},
    )
    draw_move = graph.add(
        "motion_changexby", parent=pen_down,
        inputs={"DX": _reporter_input(drawn_distance)},
    )
    pen_up = graph.add("pen_penUp", parent=draw_move)
    advance_x = graph.add(
        "motion_changexby", parent=pen_up,
        inputs={"DX": _reporter_input(_arg(graph, pen_up, "pixel"))},
    )
    graph.substack(packed_or_color_if, "SUBSTACK2", set_color)
    graph.chain(set_color, [pen_down, draw_move, pen_up, advance_x])
    graph.substack(draw_if, "SUBSTACK2", packed_or_color_if)

    row_progress_add = change_var(
        draw_if, "row progress",
        _reporter_input(variable(draw_if, "run length")),
    )
    graph.chain(token_code_set, [row_skip_if, draw_if, row_progress_add])

    # Return to the left edge and advance one Pen pixel row.
    reset_width = _arg(graph, row_repeat_until, "width")
    reset_pixel = _arg(graph, row_repeat_until, "pixel")
    reset_scaled_width = graph.reporter(
        "operator_multiply", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_width),
                "NUM2": _reporter_input(reset_pixel)},
    )
    reset_left_edge = graph.reporter(
        "operator_divide", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_scaled_width), "NUM2": _num(-2)},
    )
    reset_half_pixel = graph.reporter(
        "operator_divide", row_repeat_until,
        inputs={"NUM1": _reporter_input(_arg(graph, row_repeat_until, "pixel")),
                "NUM2": _num(2)},
    )
    reset_left_x = graph.reporter(
        "operator_add", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_left_edge),
                "NUM2": _reporter_input(reset_half_pixel)},
    )
    reset_x = graph.add(
        "motion_setx", parent=row_repeat_until,
        inputs={"X": _reporter_input(reset_left_x)},
    )
    negative_y = graph.reporter(
        "operator_multiply", row_repeat_until,
        inputs={"NUM1": _reporter_input(_arg(graph, row_repeat_until, "pixel")),
                "NUM2": _num(-1)},
    )
    move_down = graph.add(
        "motion_changeyby", parent=reset_x,
        inputs={"DY": _reporter_input(negative_y)},
    )
    graph.chain(row_repeat_until, [reset_x, move_down])

    graph.substack(row_loop, "SUBSTACK", row_progress_reset)
    graph.chain(row_progress_reset, [row_repeat_until])
    graph.chain(goto, [row_loop])
    graph.chain(progress_set, [goto])
    graph.chain(pen_size, [progress_set])
    graph.chain(clear_if, [pen_size])
    graph.substack(skip_repeat_if, "SUBSTACK", clear_if)
    graph.chain(definition, [skip_repeat_if])
    return definition, arg_ids


def _build_bw_compact_play_frame_procedure(
    graph: _Blocks,
    variable_ids: dict[str, str],
    alphabet_list_id: str,
    color_palette_list_id: str,
    *,
    top_y: int,
) -> tuple[str, list[str]]:
    """Build a Scratch-native player for B001 alternating-run monochrome data."""
    definition, _prototype, arg_ids = _add_procedure_header(
        graph, "draw B001 frame width %s height %s pixel %s code %s",
        ["width", "height", "pixel", "code"], warp=True, top_level=True,
    )
    graph.data[definition]["y"] = top_y

    def set_var(parent: str, key: str, value: list[Any]) -> str:
        return graph.add(
            "data_setvariableto", parent=parent,
            fields={"VARIABLE": [key, variable_ids[key]]},
            inputs={"VALUE": value},
        )

    def change_var(parent: str, key: str, value: list[Any]) -> str:
        return graph.add(
            "data_changevariableby", parent=parent,
            fields={"VARIABLE": [key, variable_ids[key]]},
            inputs={"VALUE": value},
        )

    def variable(parent: str, key: str) -> str:
        return _variable(graph, parent, key, variable_ids[key])

    def add_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_add", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def subtract_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_subtract", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def multiply_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_multiply", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def mod_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_mod", parent,
            inputs={"NUM1": _reporter_input(left), "NUM2": _num(right)},
        )

    def equals_expr(parent: str, left: str, right: int) -> str:
        return graph.reporter(
            "operator_equals", parent,
            inputs={"OPERAND1": _reporter_input(left), "OPERAND2": _num(right)},
        )

    def alphabet_index(parent: str, char_index: str) -> str:
        char = _letter_of(graph, parent, char_index)
        item_number = graph.reporter(
            "data_itemnumoflist", parent,
            fields={"LIST": ["codec alphabet", alphabet_list_id]},
            inputs={"ITEM": _reporter_input(char, 10, "")},
        )
        return graph.reporter(
            "operator_subtract", parent,
            inputs={"NUM1": _reporter_input(item_number), "NUM2": _num(1)},
        )

    def extension_read(parent: str, base_length: int) -> tuple[str, str]:
        # Two base-64 digits extend a run beyond its one-character range.
        progress_for_high = variable(parent, "encode progress")
        high_char_index = add_expr(parent, progress_for_high, 1)
        high = alphabet_index(parent, high_char_index)

        progress_for_low = variable(parent, "encode progress")
        low_char_index = add_expr(parent, progress_for_low, 2)
        low = alphabet_index(parent, low_char_index)

        high_times_64 = multiply_expr(parent, high, 64)
        combined = graph.reporter(
            "operator_add", parent,
            inputs={"NUM1": _reporter_input(high_times_64), "NUM2": _reporter_input(low)},
        )
        full_length = graph.reporter(
            "operator_add", parent,
            inputs={"NUM1": _reporter_input(combined), "NUM2": _num(base_length)},
        )
        set_length = set_var(parent, "run length", _reporter_input(full_length))
        advance_three = change_var(parent, "encode progress", _num(3))
        graph.chain(set_length, [advance_three])
        return set_length, advance_three

    width_arg, height_arg, pixel_arg, _code_arg = arg_ids

    clear = graph.add("pen_clear", parent=definition)
    pen_size = graph.add(
        "pen_setPenSizeTo", parent=clear,
        inputs={"SIZE": _reporter_input(_arg(graph, clear, "pixel"), 4, "1")},
    )
    progress_set = set_var(pen_size, "encode progress", _num(5))

    # Put the sprite at the top-left pixel center.
    width_report = _arg(graph, progress_set, "width")
    pixel_report = _arg(graph, progress_set, "pixel")
    scaled_width = graph.reporter(
        "operator_multiply", progress_set,
        inputs={"NUM1": _reporter_input(width_report), "NUM2": _reporter_input(pixel_report)},
    )
    left_edge = graph.reporter(
        "operator_divide", progress_set,
        inputs={"NUM1": _reporter_input(scaled_width), "NUM2": _num(-2)},
    )
    half_pixel = graph.reporter(
        "operator_divide", progress_set,
        inputs={"NUM1": _reporter_input(_arg(graph, progress_set, "pixel")), "NUM2": _num(2)},
    )
    left_x = graph.reporter(
        "operator_add", progress_set,
        inputs={"NUM1": _reporter_input(left_edge), "NUM2": _reporter_input(half_pixel)},
    )
    height_report = _arg(graph, progress_set, "height")
    scaled_height = graph.reporter(
        "operator_multiply", progress_set,
        inputs={"NUM1": _reporter_input(height_report),
                "NUM2": _reporter_input(_arg(graph, progress_set, "pixel"))},
    )
    top_edge = graph.reporter(
        "operator_divide", progress_set,
        inputs={"NUM1": _reporter_input(scaled_height), "NUM2": _num(2)},
    )
    top_half_pixel = graph.reporter(
        "operator_divide", progress_set,
        inputs={"NUM1": _reporter_input(_arg(graph, progress_set, "pixel")), "NUM2": _num(2)},
    )
    top_y_report = graph.reporter(
        "operator_subtract", progress_set,
        inputs={"NUM1": _reporter_input(top_edge), "NUM2": _reporter_input(top_half_pixel)},
    )
    goto = graph.add(
        "motion_gotoxy", parent=progress_set,
        inputs={"X": _reporter_input(left_x), "Y": _reporter_input(top_y_report)},
    )

    row_loop = graph.add("control_repeat", parent=goto)
    graph.data[row_loop]["inputs"]["TIMES"] = _reporter_input(
        _arg(graph, row_loop, "height"), 6, "1"
    )
    row_progress_reset = set_var(row_loop, "row progress", _num(0))

    row_repeat_until = graph.add("control_repeat_until", parent=row_progress_reset)
    row_progress_for_condition = variable(row_repeat_until, "row progress")
    width_for_condition = _arg(graph, row_repeat_until, "width")
    row_complete = graph.reporter(
        "operator_equals", row_repeat_until,
        inputs={
            "OPERAND1": _reporter_input(row_progress_for_condition),
            "OPERAND2": _reporter_input(width_for_condition),
        },
    )
    graph.data[row_repeat_until]["inputs"]["CONDITION"] = [2, row_complete]

    # Decode the next symbol through the fixed 64-entry alphabet list.
    progress_for_token = variable(row_repeat_until, "encode progress")
    token_code_value = alphabet_index(row_repeat_until, progress_for_token)
    token_code_set = set_var(
        row_repeat_until, "token code", _reporter_input(token_code_value)
    )

    first_run_if = graph.add(
        "control_if_else", parent=token_code_set,
        inputs={"CONDITION": [2, "pending"]},
    )
    at_row_start = equals_expr(
        first_run_if, variable(first_run_if, "row progress"), 0
    )
    graph.data[first_run_if]["inputs"]["CONDITION"] = [2, at_row_start]

    # First run: high bit selects black/white, low five bits encode 1..31.
    first_token = variable(first_run_if, "token code")
    first_color_division = graph.reporter(
        "operator_divide", first_run_if,
        inputs={"NUM1": _reporter_input(first_token), "NUM2": _num(32)},
    )
    first_color_floor = graph.reporter(
        "operator_mathop", first_run_if,
        fields={"OPERATOR": ["floor", None]},
        inputs={"NUM": _reporter_input(first_color_division)},
    )
    first_color_set = set_var(
        first_run_if, "token color", _reporter_input(first_color_floor)
    )
    first_low = mod_expr(first_run_if, variable(first_run_if, "token code"), 32)
    first_length = add_expr(first_run_if, first_low, 1)
    first_length_set = set_var(
        first_run_if, "run length", _reporter_input(first_length)
    )
    first_extended_if = graph.add(
        "control_if_else", parent=first_length_set,
        inputs={"CONDITION": [2, "pending"]},
    )
    first_low_for_check = mod_expr(
        first_extended_if, variable(first_extended_if, "token code"), 32
    )
    first_is_extended = equals_expr(first_extended_if, first_low_for_check, 31)
    graph.data[first_extended_if]["inputs"]["CONDITION"] = [2, first_is_extended]
    first_ext_set, _first_ext_advance = extension_read(first_extended_if, 32)
    first_direct_advance = change_var(
        first_extended_if, "encode progress", _num(1)
    )
    graph.substack(first_extended_if, "SUBSTACK", first_ext_set)
    graph.substack(first_extended_if, "SUBSTACK2", first_direct_advance)
    graph.chain(first_length_set, [first_extended_if])
    graph.substack(first_run_if, "SUBSTACK", first_color_set)
    graph.chain(first_color_set, [first_length_set])

    # Later runs alternate color; a one-character token stores lengths 1..63.
    later_token = variable(first_run_if, "token code")
    color_before_toggle = variable(first_run_if, "token color")
    toggled_color = graph.reporter(
        "operator_subtract", first_run_if,
        inputs={"NUM1": _num(1), "NUM2": _reporter_input(color_before_toggle)},
    )
    later_color_set = set_var(
        first_run_if, "token color", _reporter_input(toggled_color)
    )
    later_length = add_expr(first_run_if, later_token, 1)
    later_length_set = set_var(
        first_run_if, "run length", _reporter_input(later_length)
    )
    later_extended_if = graph.add(
        "control_if_else", parent=later_length_set,
        inputs={"CONDITION": [2, "pending"]},
    )
    later_is_extended = equals_expr(
        later_extended_if, variable(later_extended_if, "token code"), 63
    )
    graph.data[later_extended_if]["inputs"]["CONDITION"] = [2, later_is_extended]
    later_ext_set, _later_ext_advance = extension_read(later_extended_if, 64)
    later_direct_advance = change_var(
        later_extended_if, "encode progress", _num(1)
    )
    graph.substack(later_extended_if, "SUBSTACK", later_ext_set)
    graph.substack(later_extended_if, "SUBSTACK2", later_direct_advance)
    graph.chain(later_length_set, [later_extended_if])
    graph.substack(first_run_if, "SUBSTACK2", later_color_set)
    graph.chain(later_color_set, [later_length_set])

    # Draw the decoded run in black or white.
    # Resolve black/white with a tiny 2-item lookup list. This avoids
    # executing an if/else and a color comparison for every horizontal run.
    palette_index = add_expr(
        first_run_if, variable(first_run_if, "token color"), 1
    )
    palette_item = graph.reporter(
        "data_itemoflist", first_run_if,
        fields={"LIST": ["color palette", color_palette_list_id]},
        inputs={"INDEX": _reporter_input(palette_index)},
    )
    set_color = graph.add(
        "pen_setPenColorToColor", parent=first_run_if,
        inputs={"COLOR": _reporter_input(palette_item, 9, "#000000")},
    )

    pen_down = graph.add("pen_penDown", parent=set_color)
    run_minus_one = subtract_expr(pen_down, variable(pen_down, "run length"), 1)
    scaled_run = graph.reporter(
        "operator_multiply", pen_down,
        inputs={
            "NUM1": _reporter_input(run_minus_one),
            "NUM2": _reporter_input(_arg(graph, pen_down, "pixel")),
        },
    )
    move = graph.add(
        "motion_changexby", parent=pen_down,
        inputs={"DX": _reporter_input(scaled_run)},
    )
    pen_up = graph.add("pen_penUp", parent=move)
    advance_x = graph.add(
        "motion_changexby", parent=pen_up,
        inputs={"DX": _reporter_input(_arg(graph, pen_up, "pixel"))},
    )
    row_progress_add = change_var(
        first_run_if, "row progress",
        _reporter_input(variable(first_run_if, "run length")),
    )

    graph.substack(row_repeat_until, "SUBSTACK", token_code_set)
    graph.chain(token_code_set, [first_run_if, set_color])
    graph.chain(set_color, [pen_down])
    graph.chain(pen_down, [move])
    graph.chain(move, [pen_up])
    graph.chain(pen_up, [advance_x])
    graph.chain(advance_x, [row_progress_add])

    # At the end of each row, move back to the left edge and down one pixel.
    reset_width = _arg(graph, row_repeat_until, "width")
    reset_pixel = _arg(graph, row_repeat_until, "pixel")
    reset_scaled_width = graph.reporter(
        "operator_multiply", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_width),
                "NUM2": _reporter_input(reset_pixel)},
    )
    reset_left_edge = graph.reporter(
        "operator_divide", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_scaled_width), "NUM2": _num(-2)},
    )
    reset_half_pixel = graph.reporter(
        "operator_divide", row_repeat_until,
        inputs={"NUM1": _reporter_input(_arg(graph, row_repeat_until, "pixel")),
                "NUM2": _num(2)},
    )
    reset_left_x = graph.reporter(
        "operator_add", row_repeat_until,
        inputs={"NUM1": _reporter_input(reset_left_edge),
                "NUM2": _reporter_input(reset_half_pixel)},
    )
    reset_x = graph.add(
        "motion_setx", parent=row_repeat_until,
        inputs={"X": _reporter_input(reset_left_x)},
    )
    negative_y = graph.reporter(
        "operator_multiply", row_repeat_until,
        inputs={"NUM1": _reporter_input(_arg(graph, row_repeat_until, "pixel")),
                "NUM2": _num(-1)},
    )
    move_down = graph.add(
        "motion_changeyby", parent=reset_x,
        inputs={"DY": _reporter_input(negative_y)},
    )

    graph.substack(row_loop, "SUBSTACK", row_progress_reset)
    graph.chain(row_progress_reset, [row_repeat_until])
    graph.chain(row_repeat_until, [reset_x, move_down])
    graph.chain(goto, [row_loop])
    graph.chain(progress_set, [goto])
    graph.chain(pen_size, [progress_set])
    graph.chain(clear, [pen_size])
    graph.chain(definition, [clear])
    return definition, arg_ids


def _call_mutation(proccode: str, arg_ids: list[str]) -> dict[str, Any]:
    return {
        "tagName": "mutation",
        "children": [],
        "proccode": proccode,
        "argumentids": json.dumps(arg_ids, separators=(",", ":")),
        "warp": "true",
    }


def _build_bw_hybrid_wrapper(
    graph: _Blocks,
    bw_arg_ids: list[str],
    compact_arg_ids: list[str],
    *,
    top_y: int,
) -> tuple[str, list[str]]:
    """Dispatch B001, R002 and temporal-delta records to their native players."""
    definition, _prototype, arg_ids = _add_procedure_header(
        graph, "draw frame width %s height %s pixel %s code %s",
        ["width", "height", "pixel", "code"], warp=True, top_level=True,
    )
    graph.data[definition]["y"] = top_y

    code_arg = _arg(graph, definition, "code")
    first_char = graph.reporter(
        "operator_letter_of", definition,
        inputs={"STRING": _reporter_input(code_arg, 10, ""),
                "LETTER": _num(1)},
    )
    is_bw_keyframe = graph.reporter(
        "operator_equals", definition,
        inputs={"OPERAND1": _reporter_input(first_char, 10, "B"),
                "OPERAND2": _num("B", 10)},
    )
    dispatch = graph.add(
        "control_if_else", parent=definition,
        inputs={"CONDITION": [2, is_bw_keyframe]},
    )

    def add_call(parent: str, proccode: str, callee_ids: list[str]) -> str:
        call = graph.add(
            "procedures_call", parent=parent,
            mutation=_call_mutation(proccode, callee_ids),
        )
        names = ("width", "height", "pixel", "code")
        defaults = ("1", "1", "1", "")
        shadows = (4, 4, 4, 10)
        graph.data[call]["inputs"] = {
            callee_id: _reporter_input(
                _arg(graph, call, name), shadow, default
            )
            for callee_id, name, shadow, default
            in zip(callee_ids, names, shadows, defaults)
        }
        return call

    bw_call = add_call(
        dispatch,
        "draw B001 frame width %s height %s pixel %s code %s",
        bw_arg_ids,
    )
    compact_call = add_call(
        dispatch,
        "draw compact frame width %s height %s pixel %s code %s",
        compact_arg_ids,
    )
    graph.substack(dispatch, "SUBSTACK", bw_call)

    # R002 means the previous frame is already displayed; intentionally do
    # nothing. All other non-B001 records go to the compact delta player.
    repeat_if = graph.add(
        "control_if_else", parent=dispatch,
        inputs={"CONDITION": [2, "pending"]},
    )
    repeat_char = graph.reporter(
        "operator_letter_of", repeat_if,
        inputs={
            "STRING": _reporter_input(_arg(graph, repeat_if, "code"), 10, ""),
            "LETTER": _num(1),
        },
    )
    is_repeat = graph.reporter(
        "operator_equals", repeat_if,
        inputs={"OPERAND1": _reporter_input(repeat_char, 10, "R"),
                "OPERAND2": _num("R", 10)},
    )
    graph.data[repeat_if]["inputs"]["CONDITION"] = [2, is_repeat]
    graph.substack(repeat_if, "SUBSTACK2", compact_call)
    graph.substack(dispatch, "SUBSTACK2", repeat_if)
    graph.chain(definition, [dispatch])
    return definition, arg_ids



def _build_main_script(
    graph: _Blocks,
    variable_ids: dict[str, str],
    list_id: str,
    frame_count: int,
    *,
    output_width: int,
    output_height: int,
    pixel_size: int,
    fps: Fraction,
    loop: bool,
    draw_arg_ids: list[str],
) -> None:
    """Build playback against absolute deadlines without resetting Scratch's timer."""
    event = graph.add("event_whenflagclicked", top_level=True)
    clear = graph.add("pen_clear", parent=event)
    set_frame = graph.add(
        "data_setvariableto", parent=clear,
        fields={"VARIABLE": ["frame", variable_ids["frame"]]},
        inputs={"VALUE": _num(1)},
    )

    def build_start_time(parent: str) -> str:
        start_time_set = graph.add(
            "data_setvariableto", parent=parent,
            fields={"VARIABLE": ["start time", variable_ids["start time"]]},
        )
        timer_value = graph.reporter("sensing_timer", start_time_set)
        graph.data[start_time_set]["inputs"]["VALUE"] = _reporter_input(timer_value, 10)
        return start_time_set

    def build_repeat(parent: str) -> str:
        repeat = graph.add("control_repeat", parent=parent)
        graph.data[repeat]["inputs"]["TIMES"] = _num(frame_count, 6)
        call = graph.add(
            "procedures_call", parent=repeat,
            mutation=_call_mutation(
                "draw frame width %s height %s pixel %s code %s",
                draw_arg_ids,
            ),
        )
        frame_reporter = _variable(graph, call, "frame", variable_ids["frame"])
        item = graph.reporter(
            "data_itemoflist", call,
            fields={"LIST": ["video data", list_id]},
            inputs={"INDEX": _reporter_input(frame_reporter, 4, "1")},
        )
        graph.data[call]["inputs"] = {
            draw_arg_ids[0]: _num(output_width, 10),
            draw_arg_ids[1]: _num(output_height, 10),
            draw_arg_ids[2]: _num(pixel_size, 4),
            draw_arg_ids[3]: _reporter_input(item, 10, ""),
        }

        # Frame numbers are 1-based. After drawing frame N, wait for the
        # absolute boundary start_time + N / fps before starting frame N+1.
        period = max(Fraction(1, 30), Fraction(1, 1) / fps)
        deadline_set = graph.add(
            "data_setvariableto", parent=call,
            fields={"VARIABLE": ["deadline", variable_ids["deadline"]]},
        )
        deadline_frame = _variable(
            graph, deadline_set, "frame", variable_ids["frame"]
        )
        frame_offset = graph.reporter(
            "operator_multiply", deadline_set,
            inputs={
                "NUM1": _reporter_input(deadline_frame),
                "NUM2": _num(float(period)),
            },
        )
        start_time_value = _variable(
            graph, deadline_set, "start time", variable_ids["start time"]
        )
        deadline_value = graph.reporter(
            "operator_add", deadline_set,
            inputs={
                "NUM1": _reporter_input(start_time_value),
                "NUM2": _reporter_input(frame_offset),
            },
        )
        graph.data[deadline_set]["inputs"]["VALUE"] = _reporter_input(deadline_value, 10)

        wait_if = graph.add("control_if", parent=deadline_set)
        condition_timer = graph.reporter("sensing_timer", wait_if)
        condition_deadline = _variable(
            graph, wait_if, "deadline", variable_ids["deadline"]
        )
        should_wait = graph.reporter(
            "operator_lt", wait_if,
            inputs={
                "OPERAND1": _reporter_input(condition_timer),
                "OPERAND2": _reporter_input(condition_deadline),
            },
        )
        graph.data[wait_if]["inputs"]["CONDITION"] = [2, should_wait]

        wait = graph.add("control_wait", parent=wait_if)
        duration_timer = graph.reporter("sensing_timer", wait)
        duration_deadline = _variable(
            graph, wait, "deadline", variable_ids["deadline"]
        )
        remaining = graph.reporter(
            "operator_subtract", wait,
            inputs={
                "NUM1": _reporter_input(duration_deadline),
                "NUM2": _reporter_input(duration_timer),
            },
        )
        graph.data[wait]["inputs"]["DURATION"] = _reporter_input(remaining)
        graph.substack(wait_if, "SUBSTACK", wait)

        inc = graph.add(
            "data_changevariableby", parent=wait_if,
            fields={"VARIABLE": ["frame", variable_ids["frame"]]},
            inputs={"VALUE": _num(1)},
        )
        graph.substack(repeat, "SUBSTACK", call)
        graph.chain(call, [deadline_set, wait_if, inc])
        return repeat

    graph.chain(clear, [set_frame])
    if loop:
        forever = graph.add("control_forever", parent=set_frame)
        reset_frame = graph.add(
            "data_setvariableto", parent=forever,
            fields={"VARIABLE": ["frame", variable_ids["frame"]]},
            inputs={"VALUE": _num(1)},
        )
        start_time_set = build_start_time(reset_frame)
        repeat = build_repeat(start_time_set)
        graph.substack(forever, "SUBSTACK", reset_frame)
        graph.chain(reset_frame, [start_time_set, repeat])
        graph.chain(set_frame, [forever])
    else:
        start_time_set = build_start_time(set_frame)
        repeat = build_repeat(start_time_set)
        graph.chain(set_frame, [start_time_set, repeat])
    graph.chain(event, [clear])


def _repair_parent_links(blocks: dict[str, dict[str, Any]]) -> None:
    """Rebuild parent pointers from Scratch block inputs and next connections."""
    for parent_id, block in blocks.items():
        next_id = block.get("next")
        if next_id is not None:
            if next_id not in blocks:
                raise PenSB3Error(f"next接続先のブロックがありません: {parent_id} -> {next_id}")
            blocks[next_id]["parent"] = parent_id

        for input_name, value in block.get("inputs", {}).items():
            if not isinstance(value, list) or len(value) < 2:
                continue
            # Scratch input type 2 is a statement/substack connection; type 3 is
            # a reporter connection with an optional shadow fallback.
            if value[0] not in (2, 3):
                continue
            child_id = value[1]
            if isinstance(child_id, str):
                if child_id not in blocks:
                    raise PenSB3Error(
                        f"入力{input_name}の接続先ブロックがありません: {parent_id} -> {child_id}"
                    )
                blocks[child_id]["parent"] = parent_id


def _validate_block_graph(blocks: dict[str, dict[str, Any]]) -> None:
    """Check graph links after parent repair, including single ownership."""
    incoming: dict[str, list[str]] = {block_id: [] for block_id in blocks}
    for block_id, block in blocks.items():
        if block.get("topLevel"):
            if block.get("parent") is not None:
                raise PenSB3Error(f"トップレベルブロックにparentがあります: {block_id}")
        elif block.get("parent") not in blocks:
            raise PenSB3Error(f"親ブロックがありません: {block_id}")

        next_id = block.get("next")
        if next_id is not None:
            if next_id not in blocks:
                raise PenSB3Error(f"next接続先がありません: {block_id} -> {next_id}")
            incoming[next_id].append(block_id)

        for input_name, value in block.get("inputs", {}).items():
            if not isinstance(value, list) or len(value) < 2 or value[0] not in (2, 3):
                continue
            child_id = value[1]
            if isinstance(child_id, str):
                if child_id not in blocks:
                    raise PenSB3Error(
                        f"入力{input_name}の接続先がありません: {block_id} -> {child_id}"
                    )
                if blocks[child_id].get("parent") != block_id:
                    raise PenSB3Error(
                        f"parent不整合: child={child_id}, expected={block_id}, "
  f"actual={blocks[child_id].get('parent')}, input={input_name}, "
                        f"child_opcode={blocks[child_id].get('opcode')}"
                    )
                incoming[child_id].append(block_id)

    # Scratch reporters and statements may only be connected to one parent slot.
    for block_id, parents in incoming.items():
        if blocks[block_id].get("topLevel"):
            if parents:
                raise PenSB3Error(f"トップレベルブロックが他のブロックに接続されています: {block_id}")
        elif len(parents) != 1:
            parent_id = blocks[block_id].get("parent")
            parent_block = blocks.get(parent_id, {})
            parent_inputs = {
                name: value[1] if isinstance(value, list) and len(value) > 1 else value
                for name, value in parent_block.get("inputs", {}).items()
            }
            raise PenSB3Error(
                f"ブロックの接続数が1ではありません: {block_id} "
                f"({blocks[block_id].get('opcode')}), count={len(parents)}, "
                f"parent={parent_id} ({parent_block.get('opcode')}), "
                f"parent_next={parent_block.get('next')}, parent_inputs={parent_inputs}"
            )

    # Ensure there are no accidental cycles in next/input links.
    state: dict[str, int] = {}
    def visit(block_id: str) -> None:
        mark = state.get(block_id, 0)
        if mark == 1:
            raise PenSB3Error(f"ブロック接続に循環があります: {block_id}")
        if mark == 2:
            return
        state[block_id] = 1
        block = blocks[block_id]
        children: list[str] = []
        if block.get("next"):
            children.append(block["next"])
        for value in block.get("inputs", {}).values():
            if isinstance(value, list) and len(value) >= 2 and value[0] in (2, 3):
                if isinstance(value[1], str):
                    children.append(value[1])
        for child in children:
            visit(child)
        state[block_id] = 2

    for block_id in blocks:
        visit(block_id)


def _make_project(
    video_data: list[str],
    *,
    width: int,
    height: int,
    pixel_size: int,
    fps: Fraction,
    loop: bool,
    bw_compact: bool = False,
    compact_codec: bool = False,
    color_palette: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    graph = _Blocks()
    variable_ids = {"frame": _uid(), "start time": _uid(), "deadline": _uid()}
    list_id = _uid()
    lists = {list_id: ["video data", video_data]}
    if color_palette is not None:
        variable_ids.update({
            "encode progress": _uid(),
            "row progress": _uid(),
            "token code": _uid(),
            "token color": _uid(),
            "run length": _uid(),
            "length multiplier": _uid(),
            "length continuation": _uid(),
            "packed a": _uid(),
            "packed b": _uid(),
            "packed color": _uid(),
            "packed map count": _uid(),
            "packed map index": _uid(),
        })
        alphabet_list_id = _uid()
        palette_list_id = _uid()
        packed_palette_list_id = _uid()
        lists[alphabet_list_id] = ["codec alphabet", list(BW_COMPACT_ALPHABET)]
        lists[palette_list_id] = ["color palette", color_palette]
        lists[packed_palette_list_id] = ["packed palette", [0] * 8]
        draw_definition, draw_arg_ids = _build_color16_play_frame_procedure(
            graph, variable_ids, alphabet_list_id, palette_list_id,
            packed_palette_list_id, top_y=30
        )
    elif compact_codec:
        variable_ids.update({
            "encode progress": _uid(),
            "row progress": _uid(),
            "token code": _uid(),
            "token color": _uid(),
            "run length": _uid(),
            # The generic D001 player uses a row counter. It is also present
            # in BW projects because the hybrid player contains both decoders.
            "row index": _uid(),
        })
        alphabet_list_id = _uid()
        lists[alphabet_list_id] = ["codec alphabet", list(BW_COMPACT_ALPHABET)]
        if bw_compact:
            palette_list_id = _uid()
            lists[palette_list_id] = ["color palette", ["#000000", "#ffffff"]]
            _bw_definition, bw_arg_ids = _build_bw_compact_play_frame_procedure(
                graph, variable_ids, alphabet_list_id, palette_list_id, top_y=30
            )
            _compact_definition, compact_arg_ids = _build_compact_play_frame_procedure(
                graph, variable_ids, alphabet_list_id, top_y=-260
            )
            draw_definition, draw_arg_ids = _build_bw_hybrid_wrapper(
                graph, bw_arg_ids, compact_arg_ids, top_y=280
            )
        else:
            draw_definition, draw_arg_ids = _build_compact_play_frame_procedure(
                graph, variable_ids, alphabet_list_id, top_y=30
            )
    else:
        variable_ids.update({
            "encode progress": _uid(),
            "row index": _uid(),
        })
        draw_definition, draw_arg_ids = _build_play_frame_procedure(
            graph, variable_ids, top_y=30
        )
    _build_main_script(
        graph, variable_ids, list_id, len(video_data),
        output_width=width, output_height=height, pixel_size=pixel_size,
        fps=fps, loop=loop, draw_arg_ids=draw_arg_ids,
    )
    _repair_parent_links(graph.data)
    _validate_block_graph(graph.data)

    stage_asset_id = hashlib.md5(BLANK_STAGE_SVG).hexdigest()
    sprite_asset_id = hashlib.md5(TRANSPARENT_SPRITE_SVG).hexdigest()
    stage = {
        "isStage": True,
        "name": "Stage",
        "variables": {},
        "lists": lists,
        "broadcasts": {},
        "blocks": {},
        "comments": {},
        "currentCostume": 0,
        "costumes": [{
            "name": "backdrop1",
            "bitmapResolution": 1,
            "dataFormat": "svg",
            "assetId": stage_asset_id,
            "md5ext": f"{stage_asset_id}.svg",
            "rotationCenterX": 240,
            "rotationCenterY": 180,
        }],
        "sounds": [],
        "volume": 100,
        "layerOrder": 0,
        "tempo": 60,
        "videoTransparency": 50,
        "videoState": "on",
        "textToSpeechLanguage": None,
    }
    stage["variables"] = {
        variable_ids["frame"]: ["frame", 1],
        variable_ids["start time"]: ["start time", 0],
        variable_ids["deadline"]: ["deadline", 0],
    }
    if color_palette is not None:
        stage["variables"].update({
            variable_ids["encode progress"]: ["encode progress", 5],
            variable_ids["row progress"]: ["row progress", 0],
            variable_ids["token code"]: ["token code", 0],
            variable_ids["token color"]: ["token color", 0],
            variable_ids["run length"]: ["run length", 1],
            variable_ids["length multiplier"]: ["length multiplier", 1],
            variable_ids["length continuation"]: ["length continuation", 0],
            variable_ids["packed a"]: ["packed a", 0],
            variable_ids["packed b"]: ["packed b", 0],
            variable_ids["packed color"]: ["packed color", 0],
            variable_ids["packed map count"]: ["packed map count", 0],
            variable_ids["packed map index"]: ["packed map index", 1],
        })
    elif compact_codec:
        stage["variables"].update({
            variable_ids["encode progress"]: ["encode progress", 5],
            variable_ids["row progress"]: ["row progress", 0],
            variable_ids["token code"]: ["token code", 0],
            variable_ids["token color"]: ["token color", 0],
            variable_ids["run length"]: ["run length", 1],
        })
        stage["variables"][variable_ids["row index"]] = ["row index", 0]
    else:
        stage["variables"].update({
            variable_ids["encode progress"]: ["encode progress", 0],
            variable_ids["row index"]: ["row index", 0],
        })
    sprite = {
        "isStage": False,
        "name": "Pen Video",
        "variables": {},
        "lists": {},
        "broadcasts": {},
        "blocks": graph.data,
        "comments": {},
        "currentCostume": 0,
        "costumes": [{
            "name": "transparent",
            "bitmapResolution": 1,
            "dataFormat": "svg",
            "assetId": sprite_asset_id,
            "md5ext": f"{sprite_asset_id}.svg",
            "rotationCenterX": 0.5,
            "rotationCenterY": 0.5,
        }],
        "sounds": [],
        "volume": 100,
        "layerOrder": 1,
        "visible": False,
        "x": 0,
        "y": 0,
        "size": 100,
        "direction": 90,
        "draggable": False,
        "rotationStyle": "all around",
    }
    project = {
        "targets": [stage, sprite],
        "monitors": [],
        "extensions": ["pen"],
        "meta": {
            "semver": "3.0.0",
            "vm": PROJECT_VM_VERSION,
            "agent": "video-to-sb3 native Scratch Pen renderer",
        },
    }
    assets = {
        f"{stage_asset_id}.svg": BLANK_STAGE_SVG,
        f"{sprite_asset_id}.svg": TRANSPARENT_SPRITE_SVG,
    }
    return project, assets


def _validate_project(project: dict[str, Any], frame_count: int) -> None:
    if project.get("extensions") != ["pen"]:
        raise PenSB3Error("生成したSB3にPen以外の拡張が含まれています。")
    if project.get("meta", {}).get("vm") != PROJECT_VM_VERSION:
        raise PenSB3Error("SB3のVMメタデータが不正です。")
    targets = project.get("targets", [])
    if len(targets) != 2 or not targets[0].get("isStage") or targets[1].get("isStage"):
        raise PenSB3Error("SB3のターゲット構造が不正です。")
    stage, sprite = targets
    list_entries = list(stage.get("lists", {}).values())
    video_entry = next((entry for entry in list_entries if entry[0] == "video data"), None)
    if video_entry is None:
        raise PenSB3Error("SB3の動画データリストがありません。")
    if len(sprite.get("costumes", [])) != 1:
        raise PenSB3Error("Penプレイヤーには動画コスチュームを作成できません。")
    data = video_entry
    if len(data[1]) != frame_count:
        raise PenSB3Error("SB3の動画フレーム数が一致しません。")
    alphabet_entry = next(
        (entry for entry in list_entries if entry[0] == "codec alphabet"), None
    )
    color_palette_entry = next(
        (entry for entry in list_entries if entry[0] == "color palette"), None
    )
    if color_palette_entry is not None:
        if len(color_palette_entry[1]) not in (2, COLOR16_COUNT) or any(
            not isinstance(color, str) or len(color) != 7 or not color.startswith("#")
            for color in color_palette_entry[1]
        ):
            raise PenSB3Error("Penカラーリストの内容が不正です。")
    if alphabet_entry is not None:
        if alphabet_entry[1] != list(BW_COMPACT_ALPHABET):
            raise PenSB3Error("白黒コンパクトRLEの文字表が一致しません。")
    blocks = sprite.get("blocks", {})
    opcodes = {block.get("opcode") for block in blocks.values()}
    required = {
        "event_whenflagclicked", "procedures_definition", "procedures_prototype",
        "procedures_call", "pen_clear", "pen_setPenSizeTo", "pen_setPenColorToColor",
        "pen_penDown", "pen_penUp", "motion_gotoxy", "motion_changexby",
        "motion_setx", "motion_changeyby", "control_repeat", "control_repeat_until",
        "control_if", "control_if_else", "control_wait", "sensing_timer",
        "operator_add", "operator_multiply", "operator_subtract", "operator_lt",
    }
    if alphabet_entry is not None:
        required.update({
            "data_itemnumoflist", "operator_mathop", "operator_mod",
            "operator_add", "operator_multiply", "operator_divide",
        })
    if color_palette_entry is not None:
        required.add("data_itemoflist")
    missing = required - opcodes
    if missing:
        raise PenSB3Error(f"SB3に必要なScratchブロックがありません: {sorted(missing)}")
    forbidden = {"vtsb3player", "operator_webgl", "operator_canvas"}
    if opcodes & forbidden:
        raise PenSB3Error("TurboWarp専用・ブラウザーAPI依存ブロックが混入しています。")
    _validate_block_graph(blocks)
    if not any(
        b.get("opcode") == "procedures_prototype" and b.get("mutation", {}).get("warp") == "true"
        for b in blocks.values()
    ):
        raise PenSB3Error("フレーム描画ブロックにwarp=trueが設定されていません。")


def build_pen_sb3(
    input_path: str | Path,
    output_path: str | Path,
    *,
    palette: str = "color16",
    threshold: int = 128,
    scale: int = 2,
    every: int = 1,
    loop: bool = False,
    overwrite: bool = False,
    max_size_bytes: int | None = None,
    max_project_json_bytes: int | None = DEFAULT_PROJECT_JSON_LIMIT,
    progress_callback: ProgressCallback | None = None,
    gpu: bool = False,
    max_frame_chars: int | None = None,
) -> PenSB3Result:
    """Build an SB3 that uses only the official Scratch Pen extension.

    VTSB3 is decoded offline to compact row-wise color runs. The default color16
    mode samples the video to build an adaptive 16-color palette. At runtime, the
    Scratch project draws those spans with native Pen and motion blocks; no JS
    extension, WebGL, Canvas, PenSkin internals, or per-frame costumes are used.
    The default scale=2 reduces 480x360 input to 240x180 and draws each sample
    as a 2x2 Pen mark, matching the supplied 100% Pen reference resolution.
    """
    if palette == "fit":
        from .fit_sb3 import build_fit_sb3

        return build_fit_sb3(
            input_path, output_path, scale=scale, every=every, loop=loop,
            overwrite=overwrite, max_size_bytes=max_size_bytes,
            max_project_json_bytes=max_project_json_bytes,
            progress_callback=progress_callback, gpu=gpu,
            max_frame_chars=max_frame_chars,
        )
    if gpu:
        raise PenSB3Error("--gpuは--palette fit専用です。")
    source = Path(input_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"入力VTSB3ファイルがありません: {source}")
    if source == output:
        raise PenSB3Error("入力ファイルと出力ファイルに同じパスは指定できません。")
    if output.exists() and not overwrite:
        raise FileExistsError(f"出力ファイルがすでに存在します: {output}")
    if (
        not isinstance(every, int) or isinstance(every, bool) or every < 1
        or not isinstance(scale, int) or isinstance(scale, bool) or scale < 1
    ):
        raise PenSB3Error("everyとscaleは1以上の整数で指定してください。")
    if palette not in {"color16", "bw", "three-tone", "ordered"}:
        raise PenSB3Error(f"未対応のPenパレットです: {palette}")
    if not 0 <= threshold <= 255:
        raise PenSB3Error("thresholdは0〜255で指定してください。")
    if max_size_bytes is not None and max_size_bytes < 1:
        raise PenSB3Error("max_size_bytesは1以上で指定してください。")
    if max_project_json_bytes is not None and max_project_json_bytes < 1:
        raise PenSB3Error("max_project_json_bytesは1以上で指定してください。")

    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=output.name + ".", suffix=".partial", dir=str(output.parent)
    )
    os.close(fd)
    temporary = Path(temp_name)

    try:
        color_palette_rgb: list[tuple[int, int, int]] | None = None
        color_lookup: list[int] | None = None
        color_palette_hex: list[str] | None = None
        if palette == "color16":
            color_palette_rgb = _build_adaptive_color16_palette(
                source, scale=scale
            )
            color_lookup = _build_color16_lookup(color_palette_rgb)
            color_palette_hex = [
                f"#{red:02x}{green:02x}{blue:02x}"
                for red, green, blue in color_palette_rgb
            ]

        with VTSB3Reader(source) as reader:
            header = reader.header
            if header.width % scale or header.height % scale:
                raise PenSB3Error("scaleはVTSB3の幅と高さを割り切れる値にしてください。")
            output_width = header.width // scale
            output_height = header.height // scale
            pixel_size_x = STAGE_WIDTH // output_width if STAGE_WIDTH % output_width == 0 else 0
            pixel_size_y = STAGE_HEIGHT // output_height if STAGE_HEIGHT % output_height == 0 else 0
            if pixel_size_x < 1 or pixel_size_x != pixel_size_y:
                raise PenSB3Error(
                    f"入力{header.width}x{header.height}を480x360ステージに等倍比率で配置できません。"
                )
            if output_width > 999:
                raise PenSB3Error("RLE形式では幅999ピクセルまでです。")
            if header.fps / every > 30:
                raise PenSB3Error(
                    f"Scratchの画面更新目標は最大30 FPSです。入力FPS/every={float(header.fps / every):.3f}。"
                    "--everyを増やして30 FPS以下にしてください。"
                )
            selected_count = (header.frame_count + every - 1) // every
            fps = header.fps / every
            video_data: list[str] = []
            encoded_bytes = 0
            last_report = -1
            previous_palette_rows = None
            for frame_index, rgb in enumerate(reader.frames()):
                if frame_index % every:
                    continue
                code, current_palette_rows = encode_pen_frame_record(
                    rgb, header.width, header.height,
                    palette=palette, threshold=threshold, scale=scale,
                    previous_rows=previous_palette_rows,
                    # Pen playback is strictly sequential. Only its first
                    # frame must be self-contained; source VTSB3 keyframes do
                    # not need to reset the native Pen delta chain.
                    force_keyframe=(len(video_data) == 0),
                    color_palette=color_palette_rgb,
                    color_lookup=color_lookup,
                )
                video_data.append(code)
                previous_palette_rows = current_palette_rows
                encoded_bytes += len(code.encode("ascii"))
                if max_project_json_bytes is not None:
                    # JSON adds quotes and commas to each item. Keep a small reserve
                    # for the fixed block graph so oversized projects fail early.
                    approximate_json_size = encoded_bytes + 2 * len(video_data) + 128 * 1024
                    if approximate_json_size > max_project_json_bytes:
                        raise PenSB3Error(
                            "動画データだけでScratchのproject.json上限に近づきました。"
                            f"概算 {approximate_json_size:,} / {max_project_json_bytes:,} bytes。"
                            " --scaleを大きくするか、--everyでフレームを間引いてください。"
                        )
                if progress_callback is not None and (
                    frame_index + 1 == header.frame_count or frame_index - last_report >= 30
                ):
                    progress_callback(frame_index + 1, header.frame_count, encoded_bytes)
                    last_report = frame_index
            if len(video_data) != selected_count:
                raise PenSB3Error(
                    f"選択フレーム数が一致しません: {len(video_data)} != {selected_count}"
                )

            project, assets = _make_project(
                video_data,
                width=output_width,
                height=output_height,
                pixel_size=pixel_size_x,
                fps=fps,
                loop=loop,
                # BW uses its compact B001 full-frame player and the shared
                # D001 player through a small header-based dispatch procedure.
                bw_compact=(palette == "bw"),
                compact_codec=True,
                color_palette=color_palette_hex,
            )
            _validate_project(project, selected_count)

            with zipfile.ZipFile(
                temporary, "w", compression=zipfile.ZIP_DEFLATED,
                compresslevel=9, allowZip64=True,
            ) as archive:
                for filename, content in assets.items():
                    archive.writestr(filename, content)
                with archive.open("project.json", "w") as stream:
                    encoder = json.JSONEncoder(
                        ensure_ascii=False, separators=(",", ":"), check_circular=False
                    )
                    written_json = 0
                    for part in encoder.iterencode(project):
                        encoded_part = part.encode("utf-8")
                        written_json += len(encoded_part)
                        if max_project_json_bytes is not None and written_json > max_project_json_bytes:
                            raise PenSB3Error(
                                "project.jsonがScratchの上限を超えました: "
                                f"> {max_project_json_bytes:,} bytes。"
                                " --scaleを大きくするか、--everyでフレームを間引いてください。"
                            )
                        stream.write(encoded_part)

        with zipfile.ZipFile(temporary, "r") as archive:
            corrupt = archive.testzip()
            if corrupt is not None:
                raise PenSB3Error(f"SB3のアセットが破損しています: {corrupt}")
            project_json_bytes = archive.getinfo("project.json").file_size
            if max_project_json_bytes is not None and project_json_bytes > max_project_json_bytes:
                raise PenSB3Error(
                    "project.jsonが指定上限を超えました: "
                    f"{project_json_bytes:,} > {max_project_json_bytes:,} bytes"
                )
            if max_size_bytes is not None and temporary.stat().st_size > max_size_bytes:
                raise PenSB3Error(
                    f"SB3が指定上限を超えました: {temporary.stat().st_size:,} > {max_size_bytes:,} bytes"
                )

        final_size = temporary.stat().st_size
        os.replace(temporary, output)
        return PenSB3Result(
            output_path=output,
            frame_count=selected_count,
            width=output_width,
            height=output_height,
            fps=fps,
            encoded_data_bytes=encoded_bytes,
            project_json_bytes=project_json_bytes,
            output_bytes=final_size,
            palette=palette,
            pixel_size=pixel_size_x,
        )
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
