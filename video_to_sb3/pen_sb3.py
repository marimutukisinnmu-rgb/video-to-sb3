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
t in "012":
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

