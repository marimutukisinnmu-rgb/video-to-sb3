"""Estimate the amount of native Scratch Pen work needed for VTSB3 frames."""
from __future__ import annotations

import argparse
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from video_to_sb3.container import VTSB3Reader


@dataclass(frozen=True)
class PenFrameStats:
    frame_index: int
    horizontal_spans: int
    single_pixel_spans: int


def _numpy_module():
    try:
        import numpy
    except ImportError:
        return None
    return numpy


def count_horizontal_spans(
    rgb: bytes,
    width: int,
    height: int,
) -> tuple[int, int]:
    """Count exact-color horizontal runs without joining across row boundaries."""
    expected = width * height * 3
    if len(rgb) != expected:
        raise ValueError(f"RGB24 size mismatch: {len(rgb)} != {expected}")
    if width < 1 or height < 1:
        raise ValueError("width and height must be positive")

    np = _numpy_module()
    total_spans = 0
    single_pixel_spans = 0

    if np is not None:
        pixels = np.frombuffer(rgb, dtype=np.uint8).reshape(height, width, 3)
        for row in pixels:
            boundaries = np.flatnonzero(np.any(row[1:] != row[:-1], axis=1)) + 1
            starts = np.concatenate((np.array([0]), boundaries))
            ends = np.concatenate((boundaries, np.array([width])))
            lengths = ends - starts
            total_spans += int(lengths.size)
            single_pixel_spans += int(np.count_nonzero(lengths == 1))
        return total_spans, single_pixel_spans

    view = memoryview(rgb)
    row_bytes = width * 3
    for y in range(height):
        row_start = y * row_bytes
        run_length = 1
        for x in range(1, width):
            current = row_start + x * 3
            previous = current - 3
            if (
                view[current] == view[previous]
                and view[current + 1] == view[previous + 1]
                and view[current + 2] == view[previous + 2]
            ):
                run_length += 1
            else:
                total_spans += 1
                single_pixel_spans += int(run_length == 1)
                run_length = 1
        total_spans += 1
        single_pixel_spans += int(run_length == 1)

    return total_spans, single_pixel_spans


def analyze_vtsb3(path: Path, sample_every: int = 30) -> dict:
    if sample_every < 1:
        raise ValueError("sample_every must be >= 1")

    sampled: list[PenFrameStats] = []
    with VTSB3Reader(path) as reader:
        header = reader.header
        for frame_index, rgb in enumerate(reader.frames()):
            if frame_index % sample_every:
                continue
            spans, singles = count_horizontal_spans(
                rgb, header.width, header.height
            )
            sampled.append(PenFrameStats(frame_index, spans, singles))

    if not sampled:
        raise ValueError("No frames were sampled")

    values = [item.horizontal_spans for item in sampled]
    single_values = [item.single_pixel_spans for item in sampled]
    average_spans = statistics.fmean(values)
    # A practical first-pass estimate: one color update and one horizontal move
    # per span, plus four row setup/teardown blocks per image row.
    estimated_blocks = average_spans * 2 + header.height * 4

    return {
        "width": header.width,
        "height": header.height,
        "fps": float(header.fps),
        "frame_count": header.frame_count,
        "sample_every": sample_every,
        "sampled_frames": len(sampled),
        "average_spans": average_spans,
        "median_spans": statistics.median(values),
        "minimum_spans": min(values),
        "maximum_spans": max(values),
        "average_single_pixel_spans": statistics.fmean(single_values),
        "average_single_pixel_ratio": (
            statistics.fmean(single_values) / average_spans
            if average_spans else 0.0
        ),
        "estimated_pen_blocks_per_frame": estimated_blocks,
        "estimated_pen_blocks_per_second": estimated_blocks * float(header.fps),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Estimate horizontal Pen drawing spans in a VTSB3 file."
    )
    parser.add_argument("input", type=Path, help="Input .vtsb3 file")
    parser.add_argument(
        "--sample-every",
        type=int,
        default=30,
        help="Analyze one frame every N frames (default: 30; use 1 for every frame)",
    )
    args = parser.parse_args(argv)

    try:
        result = analyze_vtsb3(args.input, args.sample_every)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print("Native Scratch Pen analysis")
    print(f"Input: {args.input}")
    print(f"Resolution: {result['width']}x{result['height']}")
    print(f"FPS: {result['fps']:.3f}")
    print(f"Frames: {result['frame_count']:,}")
    print(
        f"Sampled: {result['sampled_frames']:,} "
        f"(every {result['sample_every']} frames)"
    )
    print(f"Average horizontal spans/frame: {result['average_spans']:,.1f}")
    print(f"Median spans/frame: {result['median_spans']:,.1f}")
    print(
        f"Min / max spans/frame: {result['minimum_spans']:,} / "
        f"{result['maximum_spans']:,}"
    )
    print(
        "Single-pixel spans: "
        f"{result['average_single_pixel_spans']:,.1f} per frame "
        f"({result['average_single_pixel_ratio']:.1%})"
    )
    print(
        "Estimated Pen block executions/frame: "
        f"{result['estimated_pen_blocks_per_frame']:,.0f}"
    )
    print(
        "Estimated Pen block executions/second: "
        f"{result['estimated_pen_blocks_per_second']:,.0f}"
    )
    print(
        "Note: this counts exact RGB runs. It does not guarantee playback FPS; "
        "the actual Scratch VM must be benchmarked."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
