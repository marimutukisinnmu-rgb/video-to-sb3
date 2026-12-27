"""Estimate native Scratch Pen rendering work and project.json size for VTSB3."""
from __future__ import annotations

import argparse
import math
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from video_to_sb3.container import VTSB3Reader
from video_to_sb3.pen_sb3 import (
    _build_adaptive_color16_palette,
    _build_color16_lookup,
    encode_pen_frame,
    encode_pen_frame_record,
)

SCRATCH_PROJECT_JSON_LIMIT = 5_000_000
PROJECT_JSON_FIXED_RESERVE = 128 * 1024


@dataclass(frozen=True)
class PenFrameStats:
    frame_index: int
    horizontal_spans: int
    single_pixel_spans: int
    encoded_bytes: int


def count_rle_spans(code: str) -> tuple[int, int]:
    """Count run tokens and one-pixel runs in the reference-compatible RLE text."""
    total = 0
    single = 0
    rows = code.split("///")
    if len(rows) < 2:
        raise ValueError("Pen RLE data has no row terminators")
    for row in rows[:-1]:
        row = row.strip()
        if not row or len(row) % 4:
            raise ValueError("Pen RLE row has an invalid token length")
        total += len(row) // 4
        for offset in range(0, len(row), 4):
            if row[offset] not in "012" or not row[offset + 1:offset + 4].isdigit():
                raise ValueError("Pen RLE row has an invalid token")
            if row[offset + 1:offset + 4] == "001":
                single += 1
    return total, single


def analyze_vtsb3(
    path: Path,
    *,
    sample_every: int = 30,
    every: int = 1,
    scale: int = 2,
    palette: str = "color16",
    threshold: int = 128,
) -> dict:
    if sample_every < 1 or every < 1:
        raise ValueError("sample_every and every must be >= 1")
    if scale < 1:
        raise ValueError("scale must be >= 1")

    color_palette = None
    color_lookup = None
    if palette == "color16":
        color_palette = _build_adaptive_color16_palette(path, scale=scale)
        color_lookup = _build_color16_lookup(color_palette)

    sampled: list[PenFrameStats] = []
    previous_rows = None
    with VTSB3Reader(path) as reader:
        header = reader.header
        if header.width % scale or header.height % scale:
            raise ValueError("scale must divide both VTSB3 dimensions")
        output_width = header.width // scale
        output_height = header.height // scale
        if output_width > 999:
            raise ValueError("RLE width must be at most 999 pixels")
        selected_count = (header.frame_count + every - 1) // every
        output_fps = header.fps / every
        selected_index = 0

        for frame_index, rgb in enumerate(reader.frames()):
            if frame_index % every:
                continue
            if palette == "color16":
                code, current_rows = encode_pen_frame_record(
                    rgb, header.width, header.height,
                    palette="color16", scale=scale,
                    previous_rows=previous_rows,
                    force_keyframe=(selected_index % header.keyframe_interval == 0),
                    color_palette=color_palette,
                    color_lookup=color_lookup,
                )
                row_values = current_rows.tolist() if hasattr(current_rows, "tolist") else current_rows
                spans = 0
                single_spans = 0
                for row in row_values:
                    start = 0
                    for x in range(1, len(row) + 1):
                        if x == len(row) or row[x] != row[start]:
                            run_length = x - start
                            spans += 1
                            if run_length == 1:
                                single_spans += 1
                            start = x
                previous_rows = current_rows
                encoded_bytes = len(code.encode("ascii"))
            elif selected_index % sample_every == 0:
                code = encode_pen_frame(
                    rgb, header.width, header.height,
                    palette=palette, threshold=threshold, scale=scale,
                )
                spans, single_spans = count_rle_spans(code)
                encoded_bytes = len(code.encode("ascii"))
            if selected_index % sample_every == 0:
                sampled.append(PenFrameStats(
                    frame_index=frame_index,
                    horizontal_spans=spans,
                    single_pixel_spans=single_spans,
                    encoded_bytes=encoded_bytes,
                ))
            selected_index += 1

    if not sampled:
        raise ValueError("No frames were sampled")

    spans = [item.horizontal_spans for item in sampled]
    singles = [item.single_pixel_spans for item in sampled]
    encoded_sizes = [item.encoded_bytes for item in sampled]
    average_spans = statistics.fmean(spans)
    average_encoded = statistics.fmean(encoded_sizes)
    estimated_data_bytes = math.ceil(average_encoded * selected_count)
    estimated_json_bytes = estimated_data_bytes + selected_count * 3 + PROJECT_JSON_FIXED_RESERVE
    # 6 command blocks per run: set color, pen down, move, pen up, advance to the
    # next pixel center, and increment the RLE token counter. Add row maintenance
    # and fixed overhead. Reporter evaluations are excluded, so this remains a
    # lower-bound command count rather than a VM cost estimate.
    command_blocks_per_frame = average_spans * 6 + output_height * 4 + 8
    pixel_size_x = 480 // output_width if output_width and 480 % output_width == 0 else 0
    pixel_size_y = 360 // output_height if output_height and 360 % output_height == 0 else 0
    stage_fit = pixel_size_x > 0 and pixel_size_x == pixel_size_y

    return {
        "source_width": header.width,
        "source_height": header.height,
        "output_width": output_width,
        "output_height": output_height,
        "pixel_size": pixel_size_x if stage_fit else None,
        "stage_fit": stage_fit,
        "source_fps": float(header.fps),
        "output_fps": float(output_fps),
        "source_frame_count": header.frame_count,
        "output_frame_count": selected_count,
        "every": every,
        "scale": scale,
        "palette": palette,
        "sample_every": sample_every,
        "sampled_frames": len(sampled),
        "average_spans": average_spans,
        "median_spans": statistics.median(spans),
        "minimum_spans": min(spans),
        "maximum_spans": max(spans),
        "average_single_pixel_spans": statistics.fmean(singles),
        "average_single_pixel_ratio": (
            statistics.fmean(singles) / average_spans if average_spans else 0.0
        ),
        "average_encoded_bytes": average_encoded,
        "estimated_data_bytes": estimated_data_bytes,
        "estimated_project_json_bytes": estimated_json_bytes,
        "fits_project_json_limit": estimated_json_bytes <= SCRATCH_PROJECT_JSON_LIMIT,
        "estimated_pen_commands_per_frame": command_blocks_per_frame,
        "estimated_pen_commands_per_second": command_blocks_per_frame * float(output_fps),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Estimate native Scratch Pen RLE size and drawing work for a VTSB3 file."
    )
    parser.add_argument("input", type=Path, help="Input .vtsb3 file")
    parser.add_argument("--sample-every", type=int, default=30,
                        help="Analyze one selected frame every N frames (default: 30)")
    parser.add_argument("--every", type=int, default=1,
                        help="Match build-pen frame skipping (default: 1)")
    parser.add_argument("--scale", type=int, default=2,
                        help="Average-downsample factor (default: 2; 480x360 becomes 240x180)")
    parser.add_argument("--palette", choices=("color16", "bw", "three-tone", "ordered"),
                        default="color16")
    parser.add_argument("--threshold", type=int, default=128,
                        help="Monochrome threshold for --palette bw (0..255)")
    args = parser.parse_args(argv)

    try:
        if not 0 <= args.threshold <= 255:
            raise ValueError("threshold must be between 0 and 255")
        result = analyze_vtsb3(
            args.input,
            sample_every=args.sample_every,
            every=args.every,
            scale=args.scale,
            palette=args.palette,
            threshold=args.threshold,
        )
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print("Native Scratch Pen analysis")
    print(f"Input: {args.input}")
    print(
        f"Resolution: {result['source_width']}x{result['source_height']} -> "
        f"{result['output_width']}x{result['output_height']}"
    )
    print(f"Pixel size on Scratch stage: {result['pixel_size'] or 'not an integer 4:3 fit'}")
    print(f"FPS: {result['source_fps']:.3f} -> {result['output_fps']:.3f}")
    print(f"Frames: {result['source_frame_count']:,} -> {result['output_frame_count']:,}")
    print(f"Palette: {result['palette']} | scale={result['scale']} | every={result['every']}")
    print(f"Sampled: {result['sampled_frames']:,} selected frames")
    print(f"Average horizontal spans/frame: {result['average_spans']:,.1f}")
    print(f"Median spans/frame: {result['median_spans']:,.1f}")
    print(f"Min / max spans/frame: {result['minimum_spans']:,} / {result['maximum_spans']:,}")
    print(
        "Single-pixel spans: "
        f"{result['average_single_pixel_spans']:,.1f} per frame "
        f"({result['average_single_pixel_ratio']:.1%})"
    )
    print(f"Average RLE bytes/frame: {result['average_encoded_bytes']:,.1f}")
    print(f"Estimated RLE data: {result['estimated_data_bytes']:,} bytes")
    print(
        f"Estimated project.json: {result['estimated_project_json_bytes']:,} bytes "
        f"/ {SCRATCH_PROJECT_JSON_LIMIT:,} byte web limit"
    )
    print(f"Within estimated Scratch web limit: {'yes' if result['fits_project_json_limit'] else 'no'}")
    print(f"Estimated Pen command blocks/frame: {result['estimated_pen_commands_per_frame']:,.0f}")
    print(f"Estimated Pen command blocks/second: {result['estimated_pen_commands_per_second']:,.0f}")
    print("Note: command count excludes reporter evaluations and is not a playback benchmark.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
