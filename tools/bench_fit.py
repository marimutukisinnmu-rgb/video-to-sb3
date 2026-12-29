"""Compare CPU and GPU speed of the fit encoder on real frames of a VTSB3."""
from __future__ import annotations

import argparse
import platform
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

from video_to_sb3 import fit_codec, fit_sb3
from video_to_sb3.container import VTSB3Reader

WARMUP = 10


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vtsb3")
    parser.add_argument("--frames", type=int, default=100)
    args = parser.parse_args()
    print(f"Python {platform.python_version()} / NumPy {np.__version__}", flush=True)

    start = time.perf_counter()
    frames = []
    with VTSB3Reader(args.vtsb3) as reader:
        for rgb in reader.frames():
            frames.append(rgb)
            if len(frames) >= args.frames + WARMUP:
                break
    print(f"読込: {(time.perf_counter() - start) / len(frames) * 1000:.0f} ms/枚", flush=True)
    sample = np.frombuffer(b"".join(frames[::10]), dtype=np.uint8).reshape(-1, 3)[::37]
    palette = fit_codec.build_palette(sample)

    def run(label: str, xp) -> None:
        encoder = fit_codec.FitEncoder(palette, xp)
        warm = min(WARMUP, len(frames) - 1)
        begin = time.perf_counter()
        for rgb in frames[:warm]:
            encoder.encode(rgb, 550)
        print(f"{label} 準備({warm}枚): {time.perf_counter() - begin:.1f} 秒", flush=True)
        begin = time.perf_counter()
        for rgb in frames[warm:]:
            encoder.encode(rgb, 550)
        each = (time.perf_counter() - begin) / (len(frames) - warm)
        print(f"{label} 圧縮: {each * 1000:.0f} ms/枚（9000枚で約{each * 150:.0f}分）", flush=True)

    run("CPU", np)
    try:
        cupy, name = fit_sb3.load_cupy()
    except Exception as exc:
        print(exc)
        return
    print(f"GPU: {name}")
    run("GPU", cupy)


if __name__ == "__main__":
    main()
