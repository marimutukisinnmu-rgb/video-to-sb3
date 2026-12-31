"""Lossless (after 16-color quantization) quadtree codec rendered with Scratch Pen.

Unlike the original fit codec, this module never averages a node to fit a
budget. A node is collapsed only when every quantized pixel in it has the same
palette index. Otherwise it is split down to individual pixels.
"""
from __future__ import annotations

import json
import os
import tempfile
import zipfile
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import pen_sb3 as base
from . import fit_sb3
from .container import VTSB3Reader

try:
    import numpy as np
except ImportError:  # pragma: no cover - reported by the public entry point
    np = None

WIDTH = 480
HEIGHT = 360
ROOT = 40
COLS = WIDTH // ROOT
ROWS = HEIGHT // ROOT
ROOT_COUNT = COLS * ROWS
COLOR_COUNT = 16
SPLIT_BASE = 15       # tokens 16..30 represent non-empty child masks 1..15
SKIP_BASE = 46        # tokens 47..62 represent root skips of 1..16
ALPHABET = base.BW_COMPACT_ALPHABET
DEFAULT_JSON_LIMIT = base.DEFAULT_PROJECT_JSON_LIMIT


class PenFit16Error(base.PenSB3Error):
    """Raised when exact Pen Quadtree-16 encoding cannot be completed."""


class _Geometry:
    """Precomputed 40x40-root quadtree geometry for the 480x360 stage."""

    def __init__(self) -> None:
        self.x0: list[int] = []
        self.y0: list[int] = []
        self.x1: list[int] = []
        self.y1: list[int] = []
        self.children: list[list[tuple[int, int]]] = []
        self.roots: list[int] = []

        def add_node(x: int, y: int, w: int, h: int) -> int:
            node_id = len(self.x0)
            self.x0.append(x)
            self.y0.append(y)
            self.x1.append(x + w)
            self.y1.append(y + h)
            self.children.append([])
            if w == 1 and h == 1:
                return node_id
            for bit, (dx, dy, child_w, child_h) in enumerate(fit_sb3._children(w, h)):
                if child_w <= 0 or child_h <= 0:
                    continue
                child_id = add_node(x + dx, y + dy, child_w, child_h)
                self.children[node_id].append((bit, child_id))
            return node_id

        for root_index in range(ROOT_COUNT):
            root_x = (root_index % COLS) * ROOT
            root_y = (root_index // COLS) * ROOT
            self.roots.append(add_node(root_x, root_y, ROOT, ROOT))

        self.x0_array = np.asarray(self.x0, dtype=np.int32)
        self.y0_array = np.asarray(self.y0, dtype=np.int32)
        self.x1_array = np.asarray(self.x1, dtype=np.int32)
        self.y1_array = np.asarray(self.y1, dtype=np.int32)
        self.area_array = (self.x1_array - self.x0_array) * (self.y1_array - self.y0_array)
        self.root_x = [(-240.0 + (r % COLS) * ROOT + 0.5) for r in range(ROOT_COUNT)]
        self.root_y = [(180.0 - (r // COLS) * ROOT - 0.5) for r in range(ROOT_COUNT)]


_GEOMETRY: _Geometry | None = None


def _integral(values: Any, dtype: Any):
    summed = values.cumsum(axis=0, dtype=dtype).cumsum(axis=1, dtype=dtype)
    return np.pad(summed, ((1, 0), (1, 0)), mode="constant")


def _rect_sums(integral: Any, geometry: _Geometry):
    x0, y0 = geometry.x0_array, geometry.y0_array
    x1, y1 = geometry.x1_array, geometry.y1_array
    return (
        integral[y1, x1]
        - integral[y0, x1]
        - integral[y1, x0]
        + integral[y0, x0]
    )


def encode_quadtree_frame(indices: Any, previous: Any = None, geometry: _Geometry | None = None) -> str:
    """Encode a 480x360 array of palette indices without losing any pixel."""
    if np is None:
        raise PenFit16Error("pen-fit16にはNumPyが必要です: python -m pip install numpy")
    if geometry is None:
        geometry = _get_geometry()
    pixels = np.asarray(indices, dtype=np.uint8)
    if pixels.shape != (HEIGHT, WIDTH):
        raise PenFit16Error(f"入力画像は{WIDTH}x{HEIGHT}である必要があります: {pixels.shape}")
    if int(pixels.max(initial=0)) >= COLOR_COUNT:
        raise PenFit16Error("16色パレットの範囲外の画素があります。")

    # A block is exactly uniform iff area * sum(pixel**2) == sum(pixel)**2.
    # This avoids 16 separate integral images and never approximates its color.
    values = pixels.astype(np.int64, copy=False)
    sums_i = _integral(values, np.int64)
    squares_i = _integral(values * values, np.int64)
    sums = _rect_sums(sums_i, geometry)
    squares = _rect_sums(squares_i, geometry)
    areas = geometry.area_array.astype(np.int64, copy=False)
    uniform = squares * areas == sums * sums
    colors = pixels[geometry.y0_array, geometry.x0_array]

    if previous is None:
        unchanged = np.zeros(len(geometry.x0), dtype=bool)
    else:
        previous_pixels = np.asarray(previous, dtype=np.uint8)
        if previous_pixels.shape != pixels.shape:
            raise PenFit16Error("差分元フレームのサイズが一致しません。")
        changed_i = _integral((pixels != previous_pixels).astype(np.int32), np.int64)
        unchanged = _rect_sums(changed_i, geometry) == 0

    tokens: list[str] = []

    def encode_node(node_id: int) -> list[int]:
        if unchanged[node_id]:
            return []
        if uniform[node_id] or not geometry.children[node_id]:
            return [int(colors[node_id])]

        child_payloads: list[tuple[int, list[int]]] = []
        mask = 0
        for bit, child_id in geometry.children[node_id]:
            payload = encode_node(child_id)
            if payload:
                mask |= 1 << bit
                child_payloads.append((bit, payload))
        if mask == 0:
            return []
        out = [SPLIT_BASE + mask]
        for _bit, payload in child_payloads:
            out.extend(payload)
        return out

    last_root = -1
    for root_index, root_node in enumerate(geometry.roots):
        payload = encode_node(root_node)
        if not payload:
            continue
        gap = root_index - last_root - 1
        while gap:
            run = min(gap, 16)
            tokens.append(ALPHABET[SKIP_BASE + run])
            gap -= run
        last_root = root_index
        tokens.extend(ALPHABET[token] for token in payload)
    return "".join(tokens)


def decode_quadtree_frame(code: str, previous: Any = None) -> Any:
    """Reference decoder used by tests; mirrors the Scratch node format."""
    if np is None:
        raise PenFit16Error("pen-fit16にはNumPyが必要です。")
    if previous is None:
        pixels = np.zeros((HEIGHT, WIDTH), dtype=np.uint8)
    else:
        pixels = np.asarray(previous, dtype=np.uint8).copy()
    values = [ALPHABET.index(character) for character in code]
    pointer = 0
    root_index = 0

    def decode_node(x: int, y: int, w: int, h: int) -> None:
        nonlocal pointer
        if pointer >= len(values):
            raise PenFit16Error("四分木データが途中で終わっています。")
        token = values[pointer]
        pointer += 1
        if token < COLOR_COUNT:
            pixels[y:y + h, x:x + w] = token
            return
        mask = token - SPLIT_BASE
        if not 1 <= mask <= 15 or (w == 1 and h == 1):
            raise PenFit16Error(f"不正な四分木トークンです: {token}")
        for bit, (dx, dy, child_w, child_h) in enumerate(fit_sb3._children(w, h)):
            if child_w and child_h and (mask & (1 << bit)):
                decode_node(x + dx, y + dy, child_w, child_h)

    while pointer < len(values):
        token = values[pointer]
        if token > SKIP_BASE:
            root_index += token - SKIP_BASE
            pointer += 1
            if root_index > ROOT_COUNT:
                raise PenFit16Error("四分木データのroot skipが範囲外です。")
            continue
        if token >= 31:
            raise PenFit16Error(f"未使用のトークンです: {token}")
        if root_index >= ROOT_COUNT:
            raise PenFit16Error("四分木データに余分なrootがあります。")
        x = (root_index % COLS) * ROOT
        y = (root_index // COLS) * ROOT
        decode_node(x, y, ROOT, ROOT)
        root_index += 1
    return pixels


def _get_geometry() -> _Geometry:
    global _GEOMETRY
    if _GEOMETRY is None:
        if np is None:
            raise PenFit16Error("pen-fit16にはNumPyが必要です。")
        _GEOMETRY = _Geometry()
    return _GEOMETRY


def _build_player_blocks(script: Any, frame_count: int, fps: Fraction) -> None:
    v = lambda name: ("var", name)
    a = lambda name: ("arg", name)
    plus = lambda left, right: ("+", left, right)
    minus = lambda left, right: ("-", left, right)
    node_name = lambda w, h: f"node {w}x{h} %s %s"
    split_name = lambda w, h: f"split {w}x{h} %s %s %s"
    fill_name = "fill rect %s %s %s %s %s"

    # Fill a rectangle with horizontal 1px Pen strokes; no stamp or costumes.
    fill_definition = script.define(fill_name, ["x", "y", "w", "h", "color"])
    script.fill_definition(fill_definition, [
        ("color", ("item", "color palette", a("color"))),
        ("set", "paint y", a("y")),
        ("repeat", a("h"), [
            ("goto", a("x"), v("paint y")),
            ("down",),
            ("setx", plus(a("x"), minus(a("w"), 1))),
            ("up",),
            ("change", "paint y", -1),
        ]),
    ])

    shapes = fit_sb3.SHAPES
    node_definitions = {
        shape: script.define(node_name(*shape), ["x", "y"])
        for shape in shapes
    }
    split_definitions = {
        shape: script.define(split_name(*shape), ["x", "y", "mask"])
        for shape in shapes if shape != (1, 1)
    }

    read_token = ("itemnum", "codec alphabet", ("letter", v("ptr"), v("code")))
    for w, h in shapes:
        definition = node_definitions[(w, h)]
        statements: list[tuple] = [
            ("set", "token", read_token),
            ("change", "ptr", 1),
        ]
        fill_call = ("call", fill_name, a("x"), a("y"), w, h, v("token"))
        if (w, h) == (1, 1):
            statements.append(fill_call)
        else:
            statements.append(("ifelse", ("<", v("token"), COLOR_COUNT + 1),
                [fill_call],
                [("call", split_name(w, h), a("x"), a("y"), minus(v("token"), SPLIT_BASE + 1))],
            ))
        script.fill_definition(definition, statements)

    for (w, h), definition in split_definitions.items():
        statements = []
        for bit, (dx, dy, child_w, child_h) in enumerate(fit_sb3._children(w, h)):
            if not child_w or not child_h:
                continue
            child_x = a("x") if not dx else plus(a("x"), dx)
            child_y = a("y") if not dy else minus(a("y"), dy)
            statements.append(("if", ("=", ("item", f"bit {bit + 1}", a("mask")), 1), [
                ("call", node_name(child_w, child_h), child_x, child_y),
            ]))
        script.fill_definition(definition, statements)

    render_definition = script.define("render frame", [])
    script.fill_definition(render_definition, [
        ("repeat", 2, [
            ("if", ("<", v("frame"), plus(v("target"), 1)), [
                ("set", "code", ("item", "video data", v("frame"))),
                ("set", "ptr", 1),
                ("set", "root", 1),
                ("until", (">", v("ptr"), ("length", v("code"))), [
                    ("set", "token", read_token),
                    ("ifelse", (">", v("token"), SKIP_BASE + 1), [
                        ("change", "root", minus(v("token"), SKIP_BASE + 1)),
                        ("change", "ptr", 1),
                    ], [
                        ("call", node_name(ROOT, ROOT),
                            ("item", "root x", v("root")),
                            ("item", "root y", v("root"))),
                        ("change", "root", 1),
                    ]),
                ]),
                ("change", "frame", 1),
            ]),
        ]),
    ])

    playback = [
        ("clear",), ("up",), ("size", 1),
        ("set", "frame", 1),
        ("set", "start time", ("timer",)),
        ("until", (">", v("frame"), frame_count), [
            ("set", "target", plus(("floor", ("*", ("-", ("timer",), v("start time")), float(fps))), 1)),
            ("if", ("<", v("frame"), plus(v("target"), 2)), [
                ("if", (">", v("frame"), v("target")), [("set", "target", v("frame"))]),
                ("if", (">", v("target"), frame_count), [("set", "target", frame_count)]),
                ("call", "render frame"),
            ]),
        ]),
        ("wait", float(Fraction(1, 1) / fps)),
    ]
    event = script.graph.add("event_whenflagclicked", top_level=True)
    body = [("hide",)]
    body.extend([("forever", playback)])
    # loop is authored below so the same code path can be selected by caller.
    ids = script.body(body, event)
    if ids:
        script.graph.data[event]["next"] = ids[0]
        script.graph.data[ids[0]]["parent"] = event


def _shorten_block_ids(sprite: dict[str, Any]) -> None:
    """Shorten only actual Scratch block IDs, never arbitrary video-data strings."""
    blocks = sprite.get("blocks", {})
    mapping = {old: f"_{index:x}" for index, old in enumerate(blocks)}
    shortened: dict[str, dict[str, Any]] = {}
    for old_id, original in blocks.items():
        block = dict(original)
        if block.get("parent") in mapping:
            block["parent"] = mapping[block["parent"]]
        if block.get("next") in mapping:
            block["next"] = mapping[block["next"]]
        new_inputs = {}
        for name, value in block.get("inputs", {}).items():
            if isinstance(value, list) and len(value) >= 2 and isinstance(value[1], str) and value[1] in mapping:
                value = list(value)
                value[1] = mapping[value[1]]
            new_inputs[name] = value
        block["inputs"] = new_inputs
        shortened[mapping[old_id]] = block
    sprite["blocks"] = shortened


def _make_project(video_data: list[str], palette_hex: list[str], fps: Fraction, loop: bool) -> tuple[dict[str, Any], dict[str, bytes]]:
    names = ["frame", "target", "start time", "code", "ptr", "root", "token", "paint y"]
    variable_ids = {name: base._uid() for name in names}
    contents: dict[str, list[Any]] = {
        "video data": video_data,
        "codec alphabet": list(ALPHABET),
        "color palette": palette_hex,
        "root x": _get_geometry().root_x,
        "root y": _get_geometry().root_y,
        **{f"bit {bit + 1}": [(mask >> bit) & 1 for mask in range(1, 16)] for bit in range(4)},
    }
    list_ids = {name: base._uid() for name in contents}
    script = fit_sb3._Script(variable_ids, list_ids)
    _build_player_blocks(script, len(video_data), fps)
    base._repair_parent_links(script.graph.data)
    base._validate_block_graph(script.graph.data)

    project, assets = base._make_project(
        [""], width=WIDTH, height=HEIGHT, pixel_size=1, fps=fps, loop=False
    )
    stage, sprite = project["targets"]
    stage["variables"] = {variable_ids[name]: [name, 0] for name in names}
    stage["lists"] = {list_ids[name]: [name, contents[name]] for name in contents}
    sprite["blocks"] = script.graph.data
    sprite["visible"] = False

    opcodes = {block.get("opcode") for block in sprite["blocks"].values()}
    if "pen_stamp" in opcodes or "looks_switchcostumeto" in opcodes:
        raise PenFit16Error("pen-fit16にStampまたはコスチューム切替が混入しました。")
    if project.get("extensions") != ["pen"] or len(sprite.get("costumes", [])) != 1:
        raise PenFit16Error("Pen-onlyプロジェクトの構造が不正です。")
    _shorten_block_ids(sprite)
    return project, assets


def build_pen_fit16_sb3(
    input_path: str | Path,
    output_path: str | Path,
    *,
    scale: int = 1,
    every: int = 1,
    loop: bool = False,
    overwrite: bool = False,
    max_size_bytes: int | None = None,
    max_project_json_bytes: int | None = DEFAULT_JSON_LIMIT,
    progress_callback: Any = None,
) -> base.PenSB3Result:
    """Build a 16-color, 1px-exact, Stamp-free quadtree Pen SB3."""
    if np is None:
        raise PenFit16Error("pen-fit16にはNumPyが必要です: python -m pip install numpy")
    if scale != 1:
        raise PenFit16Error("pen-fit16は1px精度を維持するため--scale 1専用です。")
    if not isinstance(every, int) or every < 1:
        raise PenFit16Error("everyは1以上の整数で指定してください。")

    source = Path(input_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"入力VTSB3ファイルがありません: {source}")
    if source == output:
        raise PenFit16Error("入力ファイルと出力SB3に同じパスは指定できません。")
    if output.exists() and not overwrite:
        raise FileExistsError(f"出力ファイルがすでに存在します: {output}")
    if max_project_json_bytes is not None and max_project_json_bytes < 1:
        raise PenFit16Error("project.jsonのサイズ上限は1以上にしてください。")
    if max_size_bytes is not None and max_size_bytes < 1:
        raise PenFit16Error("SB3サイズ上限は1以上にしてください。")

    with VTSB3Reader(source) as reader:
        header = reader.header
        if (header.width, header.height) != (WIDTH, HEIGHT):
            raise PenFit16Error(f"pen-fit16は{WIDTH}x{HEIGHT}の動画専用です: {header.width}x{header.height}")
        if header.fps / every > 30:
            raise PenFit16Error("Scratchの上限に合わせ、FPS/everyは30以下にしてください。")
        frame_count = (header.frame_count + every - 1) // every
        fps = header.fps / every

    palette_rgb = base._build_adaptive_color16_palette(source, scale=1)
    color_lookup = base._build_color16_lookup(palette_rgb)
    palette_hex = [f"#{r:02x}{g:02x}{b:02x}" for r, g, b in palette_rgb]
    geometry = _get_geometry()
    video_data: list[str] = [""] * frame_count
    project, assets = _make_project(video_data, palette_hex, fps, loop)
    baseline_json_bytes = len(fit_sb3._dump(project))
    available_data_bytes = (
        None if max_project_json_bytes is None
        else max_project_json_bytes - baseline_json_bytes
    )
    if available_data_bytes is not None and available_data_bytes < 0:
        raise PenFit16Error(
            f"Penプレイヤーだけでproject.jsonが上限を超えています: "
            f"{baseline_json_bytes:,} > {max_project_json_bytes:,} bytes"
        )

    previous = None
    encoded_bytes = 0
    last_report = -1
    selected_index = 0

    with VTSB3Reader(source) as reader:
        for frame_index, rgb in enumerate(reader.frames()):
            if frame_index % every:
                continue
            indices, out_width, out_height = base._quantize_color16(
                rgb, WIDTH, HEIGHT, scale=1, lookup=color_lookup
            )
            if (out_width, out_height) != (WIDTH, HEIGHT):
                raise PenFit16Error("color16量子化後の解像度が一致しません。")
            code = encode_quadtree_frame(indices, previous, geometry)
            video_data[selected_index] = code
            selected_index += 1
            previous = np.asarray(indices, dtype=np.uint8).copy()
            encoded_bytes += len(code)
            if available_data_bytes is not None and encoded_bytes > available_data_bytes:
                raise PenFit16Error(
                    "完全な1px精度の四分木データがproject.json上限を超えます。"
                    f"動画データ {encoded_bytes:,} bytes / 利用可能 {available_data_bytes:,} bytes。"
                    "この方式はピクセルを省略・近似しないため、自動で画質を落としません。"
                )
            if progress_callback is not None and (
                selected_index == frame_count or frame_index - last_report >= 30
            ):
                progress_callback(frame_index + 1, header.frame_count, encoded_bytes)
                last_report = frame_index

    if selected_index != frame_count:
        raise PenFit16Error(f"フレーム数が一致しません: {selected_index} != {frame_count}")
    json_encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), check_circular=False)

    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=output.name + ".", suffix=".partial", dir=str(output.parent))
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True) as archive:
            for filename, content in assets.items():
                archive.writestr(filename, content)
            with archive.open("project.json", "w") as stream:
                written = 0
                for part in json_encoder.iterencode(project):
                    encoded_part = part.encode("utf-8")
                    written += len(encoded_part)
                    if max_project_json_bytes is not None and written > max_project_json_bytes:
                        raise PenFit16Error(
                            f"project.jsonが上限を超えました: {written:,} > {max_project_json_bytes:,} bytes。"
                            "1px精度は維持したままでは、この動画は指定容量に収まりません。"
                        )
                    stream.write(encoded_part)
        with zipfile.ZipFile(temporary, "r") as archive:
            corrupt = archive.testzip()
            if corrupt is not None:
                raise PenFit16Error(f"SB3アセットが破損しています: {corrupt}")
            project_json_bytes = archive.getinfo("project.json").file_size
        final_size = temporary.stat().st_size
        if max_size_bytes is not None and final_size > max_size_bytes:
            raise PenFit16Error(f"SB3が指定上限を超えました: {final_size:,} > {max_size_bytes:,} bytes")
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

    return base.PenSB3Result(
        output_path=output,
        frame_count=frame_count,
        width=WIDTH,
        height=HEIGHT,
        fps=fps,
        encoded_data_bytes=encoded_bytes,
        project_json_bytes=project_json_bytes,
        output_bytes=final_size,
        palette="pen-fit16",
        pixel_size=1,
    )
