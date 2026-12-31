"""Resumable MP4 -> persistent VTSB3 -> native Scratch Pen SB3 pipeline."""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable

from .container import VTSB3Reader
from .converter import convert_video
from .pen_sb3 import PenSB3Result, build_pen_sb3

ConversionProgressCallback = Callable[[int, int | None, float], None]
PenProgressCallback = Callable[[int, int, int], None]
StatusCallback = Callable[[str], None]


@dataclass(frozen=True)
class VideoToPenResult:
    """Summary of a completed MP4-to-Pen-SB3 conversion."""

    frame_count: int
    duration_seconds: float
    vtsb3_size_bytes: int
    compression: dict[str, object]
    pen: PenSB3Result
    work_dir: Path
    vtsb3_path: Path
    reused_vtsb3: bool


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".partial", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, data: dict[str, object]) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _source_fingerprint(source: Path) -> dict[str, object]:
    stat = source.stat()
    return {
        "path": str(source),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }


def _read_state(path: Path) -> dict[str, object] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _cached_vtsb3_is_usable(
    vtsb3_path: Path,
    state_path: Path,
    *,
    source_fingerprint: dict[str, object],
    conversion_settings: dict[str, object],
) -> bool:
    state = _read_state(state_path)
    if not state:
        return False
    if state.get("status") not in {"vtsb3_ready", "building_pen", "completed"}:
        return False
    if state.get("source") != source_fingerprint:
        return False
    if state.get("conversion") != conversion_settings:
        return False
    if not vtsb3_path.is_file():
        return False
    try:
        with VTSB3Reader(vtsb3_path) as reader:
            header = reader.header
            if header.width != conversion_settings["width"]:
                return False
            if header.height != conversion_settings["height"]:
                return False
            expected_fps = Fraction(str(conversion_settings["fps"]))
            if header.fps != expected_fps:
                return False
            if header.keyframe_interval != conversion_settings["keyframe_interval"]:
                return False
            return header.frame_count > 0
    except (OSError, ValueError, ZeroDivisionError):
        return False


def convert_video_to_pen_sb3(
    input_path: str | Path,
    output_path: str | Path,
    *,
    width: int = 480,
    height: int = 360,
    fps: Fraction | int | float | str = Fraction(30, 1),
    fit: str = "contain",
    keyframe_interval: int = 30,
    compression_level: int = 1,
    palette: str = "color16",
    threshold: int = 128,
    scale: int = 2,
    every: int = 1,
    loop: bool = False,
    overwrite: bool = False,
    rebuild_vtsb3: bool = False,
    max_size_bytes: int | None = None,
    max_project_json_bytes: int | None = 5_000_000,
    ffmpeg_path: str | None = None,
    ffprobe_path: str | None = None,
    work_dir: str | Path | None = None,
    conversion_progress_callback: ConversionProgressCallback | None = None,
    pen_progress_callback: PenProgressCallback | None = None,
    status_callback: StatusCallback | None = None,
    gpu: bool = False,
    max_frame_chars: int | None = None,
    parallel_workers: int = 0,
) -> VideoToPenResult:
    """Build a Pen-only SB3, keeping a validated VTSB3 for later retries.

    Input/output paths are recorded in input.txt and output.txt. The VTSB3
    cache is reused when the source file and MP4-to-VTSB3 settings still match.
    Pen-only settings such as scale/every/palette do not invalidate the cache.
    """
    source = Path(input_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()

    if not source.is_file():
        raise FileNotFoundError(f"入力動画がありません: {source}")
    if source == output:
        raise ValueError("入力動画と出力SB3に同じパスは指定できません。")
    if output.exists() and not overwrite:
        raise FileExistsError(f"出力ファイルがすでに存在します: {output}")

    if work_dir is None:
        working = output.parent / f"{output.name}.work"
    else:
        working = Path(work_dir).expanduser().resolve()
    working.mkdir(parents=True, exist_ok=True)

    input_record = working / "input.txt"
    output_record = working / "output.txt"
    state_path = working / "session.json"
    vtsb3_path = working / "intermediate.vtsb3"
    staging_vtsb3 = working / "intermediate.vtsb3.building"

    _atomic_write_text(input_record, str(source) + "\n")
    _atomic_write_text(output_record, str(output) + "\n")

    source_fingerprint = _source_fingerprint(source)
    target_fps = fps if isinstance(fps, Fraction) else Fraction(str(fps))
    conversion_settings: dict[str, object] = {
        "width": width,
        "height": height,
        "fps": str(target_fps),
        "fit": fit,
        "keyframe_interval": keyframe_interval,
        "compression_level": compression_level,
    }

    reused_vtsb3 = (
        not rebuild_vtsb3
        and _cached_vtsb3_is_usable(
            vtsb3_path,
            state_path,
            source_fingerprint=source_fingerprint,
            conversion_settings=conversion_settings,
        )
    )

    if reused_vtsb3:
        with VTSB3Reader(vtsb3_path) as reader:
            header = reader.header
            frame_count = header.frame_count
            duration_seconds = header.duration_seconds
        compression: dict[str, object] = {}
        if status_callback is not None:
            status_callback(f"既存VTSB3を再利用します: {vtsb3_path}")
    else:
        if status_callback is not None:
            status_callback("MP4からVTSB3を生成します。")
        _atomic_write_json(state_path, {
            "schema": 1,
            "status": "converting",
            "input": str(source),
            "output": str(output),
            "source": source_fingerprint,
            "conversion": conversion_settings,
            "vtsb3": str(vtsb3_path),
        })
        staging_vtsb3.unlink(missing_ok=True)
        conversion = convert_video(
            source,
            staging_vtsb3,
            width=width,
            height=height,
            fps=target_fps,
            fit=fit,
            keyframe_interval=keyframe_interval,
            compression_level=compression_level,
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            overwrite=False,
            write_manifest=False,
            progress_callback=conversion_progress_callback,
        )
        os.replace(staging_vtsb3, vtsb3_path)
        frame_count = conversion.frame_count
        duration_seconds = conversion.duration_seconds
        compression = conversion.compression
        _atomic_write_json(state_path, {
            "schema": 1,
            "status": "vtsb3_ready",
            "input": str(source),
            "output": str(output),
            "source": source_fingerprint,
            "conversion": conversion_settings,
            "vtsb3": str(vtsb3_path),
            "frame_count": frame_count,
        })
        if status_callback is not None:
            status_callback(f"VTSB3を保存しました: {vtsb3_path}")

    vtsb3_size = vtsb3_path.stat().st_size
    if status_callback is not None:
        status_callback(f"Pen SB3を生成します（scale={scale}, every={every}）。")

    _atomic_write_json(state_path, {
        "schema": 1,
        "status": "building_pen",
        "input": str(source),
        "output": str(output),
        "source": source_fingerprint,
        "conversion": conversion_settings,
        "vtsb3": str(vtsb3_path),
        "frame_count": frame_count,
        "last_pen_settings": {
            "palette": palette,
            "threshold": threshold,
            "scale": scale,
            "every": every,
            "loop": loop,
        },
    })

    pen_result = build_pen_sb3(
        vtsb3_path,
        output,
        palette=palette,
        threshold=threshold,
        scale=scale,
        every=every,
        loop=loop,
        overwrite=overwrite,
        max_size_bytes=max_size_bytes,
        max_project_json_bytes=max_project_json_bytes,
        progress_callback=pen_progress_callback,
        **({"gpu": True} if gpu else {}),
        **({"max_frame_chars": max_frame_chars} if max_frame_chars is not None else {}),
        parallel_workers=parallel_workers,
    )

    _atomic_write_json(state_path, {
        "schema": 1,
        "status": "completed",
        "input": str(source),
        "output": str(output),
        "source": source_fingerprint,
        "conversion": conversion_settings,
        "vtsb3": str(vtsb3_path),
        "frame_count": frame_count,
        "last_pen_settings": {
            "palette": palette,
            "threshold": threshold,
            "scale": scale,
            "every": every,
            "loop": loop,
        },
    })

    return VideoToPenResult(
        frame_count=frame_count,
        duration_seconds=duration_seconds,
        vtsb3_size_bytes=vtsb3_size,
        compression=compression,
        pen=pen_result,
        work_dir=working,
        vtsb3_path=vtsb3_path,
        reused_vtsb3=reused_vtsb3,
    )
