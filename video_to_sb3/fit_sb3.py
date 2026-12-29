"""Build the Pen-only SB3 for the size-guaranteed ``fit`` codec."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
import zipfile
from collections import deque
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import pen_sb3 as base
from .container import VTSB3Reader

# Per-frame character cap: bounds Scratch's drawing work on scene changes.
# Official Scratch interprets blocks, so a lower cap plays more smoothly.
DEFAULT_MAX_FRAME_CHARS = 1500
MIN_MAX_FRAME_CHARS = 200

_BINARY = {
    "+": ("operator_add", "NUM1", "NUM2"), "-": ("operator_subtract", "NUM1", "NUM2"),
    "*": ("operator_multiply", "NUM1", "NUM2"), "/": ("operator_divide", "NUM1", "NUM2"),
    "mod": ("operator_mod", "NUM1", "NUM2"), "<": ("operator_lt", "OPERAND1", "OPERAND2"),
    ">": ("operator_gt", "OPERAND1", "OPERAND2"), "=": ("operator_equals", "OPERAND1", "OPERAND2"),
    "or": ("operator_or", "OPERAND1", "OPERAND2"),
}
_BOOLEAN = {"<", ">", "=", "or"}


class _Script:
    """Tiny compiler from nested tuples to Scratch blocks."""

    def __init__(self, variables: dict[str, str], lists: dict[str, str]) -> None:
        self.graph = base._Blocks()
        self.variables = variables
        self.lists = lists
        self.procs: dict[str, list[str]] = {}

    def value(self, expr: Any, parent: str, shadow: list[Any] | None = None) -> list[Any]:
        shadow = shadow or [10, ""]
        if not isinstance(expr, tuple):
            return [1, [10, str(expr)]]
        block = self.expression(expr, parent)
        if expr[0] in _BOOLEAN:
            return [2, block]
        return [3, block, shadow]

    def expression(self, expr: tuple, parent: str) -> str:
        g, kind = self.graph, expr[0]
        if kind == "var":
            return base._variable(g, parent, expr[1], self.variables[expr[1]])
        if kind == "arg":
            return base._arg(g, parent, expr[1])
        if kind == "timer":
            return g.add("sensing_timer", parent=parent)
        if kind in _BINARY:
            opcode, left, right = _BINARY[kind]
            block = g.add(opcode, parent=parent)
            g.data[block]["inputs"] = {left: self.value(expr[1], block), right: self.value(expr[2], block)}
        elif kind in ("floor", "ceiling"):
            block = g.add("operator_mathop", parent=parent, fields={"OPERATOR": [kind, None]})
            g.data[block]["inputs"] = {"NUM": self.value(expr[1], block)}
        elif kind in ("item", "itemnum"):
            opcode, name = ("data_itemoflist", "INDEX") if kind == "item" else ("data_itemnumoflist", "ITEM")
            block = g.add(opcode, parent=parent, fields={"LIST": [expr[1], self.lists[expr[1]]]})
            g.data[block]["inputs"] = {name: self.value(expr[2], block)}
        elif kind == "letter":
            block = g.add("operator_letter_of", parent=parent)
            g.data[block]["inputs"] = {"LETTER": self.value(expr[1], block), "STRING": self.value(expr[2], block)}
        elif kind == "length":
            block = g.add("operator_length", parent=parent)
            g.data[block]["inputs"] = {"STRING": self.value(expr[1], block)}
        else:
            raise base.PenSB3Error(f"未知の式です: {kind}")
        return block

    def body(self, statements: list[tuple], parent: str) -> list[str]:
        ids: list[str] = []
        for statement in statements:
            ids.append(self.statement(statement, ids[-1] if ids else parent))
        for first, second in zip(ids, ids[1:]):
            self.graph.connect(first, second)
        return ids

    def substack(self, block: str, name: str, statements: list[tuple]) -> None:
        ids = self.body(statements, block)
        self.graph.substack(block, name, ids[0])

    def statement(self, s: tuple, parent: str) -> str:
        g, kind = self.graph, s[0]
        if kind in ("set", "change"):
            opcode = "data_setvariableto" if kind == "set" else "data_changevariableby"
            block = g.add(opcode, parent=parent, fields={"VARIABLE": [s[1], self.variables[s[1]]]})
            g.data[block]["inputs"] = {"VALUE": self.value(s[2], block)}
        elif kind in ("if", "until"):
            block = g.add("control_if" if kind == "if" else "control_repeat_until", parent=parent)
            g.data[block]["inputs"] = {"CONDITION": self.value(s[1], block)}
            self.substack(block, "SUBSTACK", s[2])
        elif kind == "ifelse":
            block = g.add("control_if_else", parent=parent)
            g.data[block]["inputs"] = {"CONDITION": self.value(s[1], block)}
            self.substack(block, "SUBSTACK", s[2])
            self.substack(block, "SUBSTACK2", s[3])
        elif kind == "repeat":
            block = g.add("control_repeat", parent=parent)
            g.data[block]["inputs"] = {"TIMES": self.value(s[1], block)}
            self.substack(block, "SUBSTACK", s[2])
        elif kind == "forever":
            block = g.add("control_forever", parent=parent)
            self.substack(block, "SUBSTACK", s[1])
        elif kind == "call":
            proccode, arg_ids = s[1], self.procs[s[1]]
            block = g.add("procedures_call", parent=parent, mutation=base._call_mutation(proccode, arg_ids))
            g.data[block]["inputs"] = {i: self.value(a, block) for i, a in zip(arg_ids, s[2:])}
        else:
            opcode, names = {
                "clear": ("pen_clear", ()), "up": ("pen_penUp", ()), "down": ("pen_penDown", ()),
                "size": ("pen_setPenSizeTo", ("SIZE",)), "color": ("pen_setPenColorToColor", ("COLOR",)),
                "goto": ("motion_gotoxy", ("X", "Y")), "setx": ("motion_setx", ("X",)),
                "wait": ("control_wait", ("DURATION",)),
                "stamp": ("pen_stamp", ()), "hide": ("looks_hide", ()),
                "costume": ("looks_switchcostumeto", ("COSTUME",)),
            }[kind]
            block = g.add(opcode, parent=parent)
            g.data[block]["inputs"] = {
                n: self.value(a, block, [9, "#000000"] if n == "COLOR" else None)
                for n, a in zip(names, s[1:])
            }
        return block

    def define(self, proccode: str, arg_names: list[str]) -> str:
        definition, _prototype, arg_ids = base._add_procedure_header(
            self.graph, proccode, arg_names, warp=True, top_level=True
        )
        self.procs[proccode] = arg_ids
        return definition

    def fill_definition(self, definition: str, statements: list[tuple]) -> None:
        ids = self.body(statements, definition)
        self.graph.data[definition]["next"] = ids[0]


# Every node size the quadtree can produce. Each one gets its own custom block
# and its own block of 32 square costumes, so Scratch does no size arithmetic.
def _children(w: int, h: int) -> list[tuple[int, int, int, int]]:
    """(dx, dy, width, height) of TL, TR, BL, BR; same rule as the encoder."""
    a, c = w // 2, h // 2
    return [(0, 0, a, c), (a, 0, w - a, c), (0, c, a, h - c), (a, c, w - a, h - c)]


def _shapes() -> list[tuple[int, int]]:
    found = [(40, 40)]
    for w, h in found:  # grows while iterating
        for _dx, _dy, cw, ch in _children(w, h):
            if cw and ch and (cw, ch) != (w, h) and (cw, ch) not in found:
                found.append((cw, ch))
    return found


SHAPES = _shapes()


def _swatches(palette: list[int]) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
    """One solid costume per (shape, color); the anchor is its top-left corner."""
    costumes, assets = [], {}
    for w, h in SHAPES:
        for index, color in enumerate(palette):
            svg = (
                f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
                f'viewBox="0 0 {w} {h}" shape-rendering="crispEdges">'
                f'<path fill="#{color:06x}" d="M0 0h{w}v{h}H0z"/></svg>'
            ).encode("ascii")
            digest = hashlib.md5(svg).hexdigest()
            assets[f"{digest}.svg"] = svg
            costumes.append({
                "name": f"{w}x{h}-{index}", "bitmapResolution": 1, "dataFormat": "svg",
                "assetId": digest, "md5ext": f"{digest}.svg",
                "rotationCenterX": 0, "rotationCenterY": 0,
            })
    return costumes, assets


def _player_blocks(script: _Script, frame_count: int, fps: Fraction, loop: bool) -> None:
    v = lambda name: ("var", name)
    a = lambda name: ("arg", name)
    offset = lambda value, delta: value if not delta else (("+", value, delta) if delta > 0 else ("-", value, -delta))
    # 1..32 means a color, 33..47 a split mask, above 47 a run of skipped roots.
    read = ("itemnum", "codec alphabet", ("letter", v("ptr"), v("code")))
    name = lambda w, h: f"node {w}x{h} %s %s"

    render = script.define("render", [])
    definitions = {(w, h): script.define(name(w, h), ["x", "y"]) for w, h in SHAPES}
    splits = {
        (w, h): script.define(f"split {w}x{h} %s %s %s", ["x", "y", "m"])
        for w, h in SHAPES if (w, h) != (1, 1)
    }

    for number, (w, h) in enumerate(SHAPES):
        first = number * 32  # costume number = first + token (both 1-based)
        paint = [
            ("costume", ("+", v("token"), first) if first else v("token")),
            ("goto", a("x"), a("y")),
            ("stamp",),
        ]
        if (w, h) == (1, 1):
            body = [("set", "token", read), ("change", "ptr", 1), *paint]
        else:
            body = [
                ("set", "token", read), ("change", "ptr", 1),
                ("ifelse", ("<", v("token"), 33), paint,
                 [("call", f"split {w}x{h} %s %s %s", a("x"), a("y"), ("-", v("token"), 32))]),
            ]
        script.fill_definition(definitions[w, h], body)

    for (w, h), definition in splits.items():
        body = []
        for bit, (dx, dy, cw, ch) in enumerate(_children(w, h)):
            if cw and ch:
                # Screen y grows downwards but stage y grows upwards.
                call = ("call", name(cw, ch), offset(a("x"), dx), offset(a("y"), -dy))
                body.append(("if", ("=", ("item", f"bit {bit + 1}", a("m")), 1), [call]))
        script.fill_definition(definition, body)

    script.fill_definition(render, [
        # Catch up at most two frames per screen refresh: a slow computer then
        # plays slightly slower instead of freezing for long stretches.
        ("repeat", 2, [
            ("if", ("<", v("frame"), ("+", v("target"), 1)), [
                ("set", "code", ("item", "video data", v("frame"))),
                ("set", "ptr", 1),
                ("set", "root", 1),
                ("until", (">", v("ptr"), ("length", v("code"))), [
                    ("set", "token", read),
                    ("ifelse", (">", v("token"), 47), [
                        ("change", "root", ("-", v("token"), 47)),
                        ("change", "ptr", 1),
                    ], [
                        ("call", name(40, 40), ("item", "root x", v("root")), ("item", "root y", v("root"))),
                        ("change", "root", 1),
                    ]),
                ]),
                ("change", "frame", 1),
            ]),
        ]),
    ])

    playback = [
        ("clear",),
        ("up",),
        ("set", "frame", 1),
        ("set", "start time", ("timer",)),
        ("until", (">", v("frame"), frame_count), [
            # Frame due now, plus one: keeps a steady one frame per refresh even
            # when Scratch's 30 Hz tick and the timer drift against each other.
            ("set", "target", ("+", ("floor", ("*", ("-", ("timer",), v("start time")), float(fps))), 1)),
            ("if", ("<", v("frame"), ("+", v("target"), 2)), [
                ("if", (">", v("frame"), v("target")), [("set", "target", v("frame"))]),
                ("if", (">", v("target"), frame_count), [("set", "target", frame_count)]),
                ("call", "render"),
            ]),
        ]),
        ("wait", float(1 / fps)),
    ]
    event = script.graph.add("event_whenflagclicked", top_level=True)
    ids = script.body([("hide",), *([("forever", playback)] if loop else playback)], event)
    script.graph.data[event]["next"] = ids[0]


def _shorten_ids(stage: dict[str, Any], sprite: dict[str, Any]) -> None:
    """Replace 20-character block/variable ids; the bytes go to video instead."""
    ids: dict[str, str] = {}

    def short(match: re.Match) -> str:
        return ids.setdefault(match.group(), f"_{len(ids):x}")

    def rename(value: Any) -> Any:
        return json.loads(re.sub(r"[0-9a-f]{20}", short, json.dumps(value, ensure_ascii=False)))

    sprite["blocks"] = rename(sprite["blocks"])
    for kind in ("variables", "lists"):
        stage[kind] = {rename(key): value for key, value in stage[kind].items()}


def make_fit_project(
    video_data: list[str], palette: list[int], fps: Fraction, loop: bool
) -> tuple[dict[str, Any], dict[str, bytes]]:
    names = ["frame", "target", "start time", "code", "ptr", "root", "token"]
    variables = {name: base._uid() for name in names}
    contents = {
        "video data": video_data,
        "codec alphabet": list(base.BW_COMPACT_ALPHABET),
        "root x": [(r % 12) * 40 - 240 for r in range(108)],
        "root y": [180 - (r // 12) * 40 for r in range(108)],
        **{f"bit {k + 1}": [(mask >> k) & 1 for mask in range(1, 16)] for k in range(4)},
    }
    lists = {name: base._uid() for name in contents}
    script = _Script(variables, lists)
    _player_blocks(script, len(video_data), fps, loop)
    base._repair_parent_links(script.graph.data)
    base._validate_block_graph(script.graph.data)

    # Reuse the stage/sprite skeleton of the existing player.
    project, assets = base._make_project(
        [""], width=480, height=360, pixel_size=1, fps=fps, loop=False,
    )
    stage, sprite = project["targets"]
    stage["variables"] = {variables[n]: [n, 0] for n in names}
    stage["lists"] = {lists[n]: [n, contents[n]] for n in contents}
    sprite["blocks"] = script.graph.data
    sprite["visible"] = False
    costumes, swatches = _swatches(palette)
    sprite["costumes"] = costumes
    sprite["currentCostume"] = 0
    _shorten_ids(stage, sprite)
    assets = {k: val for k, val in assets.items() if k == stage["costumes"][0]["md5ext"]}
    assets.update(swatches)
    return project, assets


def _with_future(frames, every: int):
    """Yield (index, frame, next selected frames) for every ``every``-th frame."""
    window: deque = deque()
    for index, rgb in enumerate(frames):
        if index % every:
            continue
        window.append((index, rgb))
        if len(window) > fit_lookahead():
            yield (*window.popleft(), [frame for _i, frame in window])
    while window:
        yield (*window.popleft(), [frame for _i, frame in window])


def fit_lookahead() -> int:
    from .fit_codec import LOOKAHEAD  # imported late: NumPy is optional

    return LOOKAHEAD


def _dump(project: dict[str, Any]) -> bytes:
    return json.dumps(project, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


GPU_HELP = (
    'CUDA版CuPyが必要です: py -m pip install "cupy-cuda12x[ctk]" '
    "(GTX 900番台はCUDA 12系。13系は非対応です)"
)


def load_cupy() -> tuple[Any, str]:
    """Return (cupy, GPU name), failing loudly instead of falling back to CPU."""
    try:
        import cupy

        int((cupy.arange(4) * 2).sum())  # Compiles and runs a real kernel.
        name = cupy.cuda.runtime.getDeviceProperties(0)["name"]
    except Exception as exc:
        raise base.PenSB3Error(f"GPUを使えません: {exc}\n{GPU_HELP}") from exc
    return cupy, name.decode() if isinstance(name, bytes) else str(name)


def build_fit_sb3(
    input_path: str | Path,
    output_path: str | Path,
    *,
    scale: int = 1,
    every: int = 1,
    loop: bool = False,
    overwrite: bool = False,
    max_size_bytes: int | None = None,
    max_project_json_bytes: int | None = base.DEFAULT_PROJECT_JSON_LIMIT,
    progress_callback: base.ProgressCallback | None = None,
    gpu: bool = False,
    max_frame_chars: int | None = None,
) -> base.PenSB3Result:
    """Encode every frame within an equal share of the project.json budget."""
    try:
        import numpy as np
        from . import fit_codec
    except ImportError as exc:
        raise base.PenSB3Error("fitモードにはNumPyが必要です: py -m pip install numpy") from exc

    source = Path(input_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"入力VTSB3ファイルがありません: {source}")
    if source == output:
        raise base.PenSB3Error("入力ファイルと出力ファイルに同じパスは指定できません。")
    if output.exists() and not overwrite:
        raise FileExistsError(f"出力ファイルがすでに存在します: {output}")
    if scale != 1:
        raise base.PenSB3Error("fitモードは--scale 1専用です(画質は容量に合わせて自動調整します)。")
    if every < 1:
        raise base.PenSB3Error("everyは1以上の整数で指定してください。")

    cap = DEFAULT_MAX_FRAME_CHARS if max_frame_chars is None else max_frame_chars
    if cap < MIN_MAX_FRAME_CHARS:
        raise base.PenSB3Error(f"max-frame-charsは{MIN_MAX_FRAME_CHARS}以上にしてください。")

    xp = np
    if gpu:
        xp, gpu_name = load_cupy()
        print(f"\n[fit] GPUを使用: {gpu_name}", file=sys.stderr, flush=True)

    # First pass: collect pixels for the 32-color palette.
    with VTSB3Reader(source) as reader:
        header = reader.header
        if (header.width, header.height) != (480, 360):
            raise base.PenSB3Error("fitモードの入力は480x360のVTSB3にしてください。")
        if header.fps / every > 30:
            raise base.PenSB3Error("入力FPS/everyは30以下にしてください。")
        fps = header.fps / every
        count = (header.frame_count + every - 1) // every
        print("\n[fit] パレットを作成中...", file=sys.stderr, flush=True)
        samples = [
            np.frombuffer(rgb, dtype=np.uint8).reshape(360, 480, 3)[2::6, 2::6].reshape(-1, 3).copy()
            for rgb in reader.keyframes(max(1, header.frame_count // 48))
        ]
    if count < 1:
        raise base.PenSB3Error("フレームがありません。")
    palette = fit_codec.build_palette(np.concatenate(samples))
    numbers = [(int(r) << 16) | (int(g) << 8) | int(b) for r, g, b in palette]

    # Size of everything except frame characters. The alphabet needs no JSON
    # escaping, so each encoded character costs exactly one byte afterwards.
    fixed = len(_dump(make_fit_project([""] * count, numbers, fps, loop)[0]))
    if max_project_json_bytes is None:
        available = cap * count
    else:
        available = max_project_json_bytes - fixed - 64
    if available < count * 8:
        raise base.PenSB3Error("フレーム数に対してproject.jsonの上限が小さすぎます。")
    first = min(cap, available // 10)
    share = (available - first) / count
    credit = float(first)

    encoder = fit_codec.FitEncoder(palette, xp)
    video_data: list[str] = []
    used = 0
    with VTSB3Reader(source) as reader:
        read_time = encode_time = 0.0
        mark = time.perf_counter()
        for index, rgb, future in _with_future(reader.frames(), every):
            start = time.perf_counter()
            read_time += start - mark
            credit += share
            code = encoder.encode(rgb, min(cap, int(credit)), future)
            mark = time.perf_counter()
            encode_time += mark - start
            credit -= len(code)
            used += len(code)
            video_data.append(code)
            if progress_callback is not None and (len(video_data) % 30 == 0 or len(video_data) == count):
                progress_callback(index + 1, reader.header.frame_count, used)
            done = len(video_data)
            if done == 10 or done % 150 == 0:
                left = (read_time + encode_time) / done * (count - done) / 60
                print(
                    f"\n[fit] 1枚あたり 読込 {read_time / done * 1000:.0f}ms / "
                    f"変換 {encode_time / done * 1000:.0f}ms、残り約{left:.0f}分",
                    file=sys.stderr, flush=True,
                )
    if len(video_data) != count:
        raise base.PenSB3Error("選択フレーム数が一致しません。")

    project, assets = make_fit_project(video_data, numbers, fps, loop)
    data = _dump(project)
    if max_project_json_bytes is not None and len(data) > max_project_json_bytes:
        raise base.PenSB3Error(f"project.jsonが上限を超えました: {len(data):,} bytes")

    output.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=output.name + ".", suffix=".partial", dir=str(output.parent))
    os.close(fd)
    temporary = Path(name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for filename, content in assets.items():
                archive.writestr(filename, content)
            archive.writestr("project.json", data)
        size = temporary.stat().st_size
        if max_size_bytes is not None and size > max_size_bytes:
            raise base.PenSB3Error(f"SB3が指定上限を超えました: {size:,} bytes")
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return base.PenSB3Result(
        output_path=output, frame_count=count, width=480, height=360, fps=fps,
        encoded_data_bytes=used, project_json_bytes=len(data), output_bytes=size,
        palette="fit", pixel_size=1,
    )
