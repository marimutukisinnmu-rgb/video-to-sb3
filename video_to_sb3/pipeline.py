"""One-command MP4 -> temporary VTSB3 -> native Scratch Pen SB3 pipeline."""
from __future__ import annotations

import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable

from .converter import convert_video
from .pen_sb3 import PenSB3Result, build_pen_sb3

ConversionProgressCallback = Callable[[int, int | None, float], None]
PenProgressCallback = Callable[[int, int, int], None]


@dataclass(frozen=True)
class VideoToPenResult:
    """Summary of a completed MP4-to-Pen-SB3 conversion."""

    frame_count: int
    duration_seconds: float
    vtsb3_size_bytes: int
    compression: dict[str, object]
    pen: PenSB3Result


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
    palette: str = "three-tone",
    threshold: int = 128,
    scale: int = 2,
    every: int = 1,
    loop: bool = False,
    overwrite: bool = False,
    max_size_bytes: int | None = None,
    max_project_json_bytes: int | None = 5_000_000,
    ffmpeg_path: str | None = None,
    ffprobe_path: str | None = None,
    temp_dir: str | Path | None = None,
    conversion_progress_callback: ConversionProgressCallback | None = None,
    pen_progress_callback: PenProgressCallback | None = None,
) -> VideoToPenResult:
    """Build a Pen-only SB3 from a video in one call.

    The intermediate VTSB3 is deliberately written to disk, not retained in
    memory, to keep peak memory use close to the existing two-command flow.
    It lives in a temporary directory and is removed on success or failure.
    """
    source = Path(input_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()

    if source == output:
        raise ValueError("入力動画と出力SB3に同じパスは指定できません。")
    if output.exists() and not overwrite:
        raise FileExistsError(f"出力ファイルがすでに存在します: {output}")

    temporary_parent = None
    if temp_dir is not None:
        temporary_parent_path = Path(temp_dir).expanduser().resolve()
        temporary_parent_path.mkdir(parents=True, exist_ok=True)
        temporary_parent = str(temporary_parent_path)
    with tempfile.TemporaryDirectory(
        prefix="video-to-sb3-", dir=temporary_parent
    ) as temporary_directory:
        intermediate = Path(temporary_directory) / "intermediate.vtsb3"

        conversion = convert_video(
            source,
            intermediate,
            width=width,
            height=height,
            fps=fps,
            fit=fit,
            keyframe_interval=keyframe_interval,
            compression_level=compression_level,
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            overwrite=False,
            write_manifest=False,
            progress_callback=conversion_progress_callback,
        )
        vtsb3_size = intermediate.stat().st_size

        pen_result = build_pen_sb3(
            intermediate,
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
        )

        return VideoToPenResult(
            frame_count=conversion.frame_count,
            duration_seconds=conversion.duration_seconds,
            vtsb3_size_bytes=vtsb3_size,
            compression=conversion.compression,
            pen=pen_result,
        )
