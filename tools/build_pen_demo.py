"""Generate a tiny native-Scratch Pen demo SB3 for editor smoke testing."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from video_to_sb3.container import VTSB3Writer
from video_to_sb3.pen_sb3 import build_pen_sb3


def make_demo_frame(width: int, height: int, frame_index: int) -> bytes:
    """Create a simple moving three-tone pattern with large horizontal runs."""
    data = bytearray(width * height * 3)
    bar_x = (frame_index * 24) % width
    for y in range(height):
        band_y = y // 45
        for x in range(width):
            band_x = x // 60
            palette = (band_x + band_y) % 3
            if abs(x - bar_x) < 12:
                palette = 1
            if palette == 0:
                value = 0
            elif palette == 1:
                value = 255
            else:
                value = 128
            offset = (y * width + x) * 3
            data[offset] = value
            data[offset + 1] = value
            data[offset + 2] = value
    return bytes(data)


def main() -> int:
    width, height, fps, frame_count = 480, 360, 30, 12
    output = ROOT / "dist" / "native_scratch_pen_demo.sb3"
    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="vtsb3-pen-demo-") as directory:
        source = Path(directory) / "pen-demo.vtsb3"
        with VTSB3Writer(
            source, width, height, fps=fps, keyframe_interval=6
        ) as writer:
            for frame_index in range(frame_count):
                writer.write_frame(make_demo_frame(width, height, frame_index))

        result = build_pen_sb3(
            source,
            output,
            palette="three-tone",
            scale=2,
            every=1,
            loop=True,
            overwrite=True,
        )

    print("Native Scratch Pen demo generated")
    print(f"SB3: {result.output_path}")
    print(f"Size: {result.output_bytes:,} bytes")
    print(f"project.json: {result.project_json_bytes:,} bytes")
    print(f"Frames: {result.frame_count} @ {float(result.fps):.1f} FPS")
    print(f"Pen resolution: {result.width}x{result.height}")
    print(f"Pen size: {result.pixel_size}")
    print("Extensions: pen only")
    print("Video costumes: 0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
