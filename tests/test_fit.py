from __future__ import annotations

import json
import random
import tempfile
import unittest
import zipfile
from pathlib import Path

from video_to_sb3.container import VTSB3Reader, VTSB3Writer
from video_to_sb3.pen_sb3 import build_pen_sb3

try:
    import numpy as np

    from video_to_sb3 import fit_codec, fit_sb3
except ImportError:  # NumPy is optional for the other modes.
    np = None


class LookaheadTests(unittest.TestCase):
    @unittest.skipIf(np is None, "fitモードはNumPyが必要")
    def test_windows_cover_every_selected_frame_in_order(self):
        windows = list(fit_sb3._with_future(iter("abcdefghij"), 2))
        self.assertEqual([(i, f) for i, f, _ in windows], [(0, "a"), (2, "c"), (4, "e"), (6, "g"), (8, "i")])
        self.assertEqual(windows[0][2], ["c", "e", "g", "i"])
        self.assertEqual(windows[-1][2], [])


class KeyframeTests(unittest.TestCase):
    def test_keyframes_match_full_decode(self):
        frames = [bytes([i, i, i]) * 8 + bytes([0, i, 9]) * 8 for i in range(20)]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "in.vtsb3"
            with VTSB3Writer(source, 4, 4, fps=30, keyframe_interval=5) as writer:
                for frame in frames:
                    writer.write_frame(frame)
            with VTSB3Reader(source) as reader:
                sampled = list(reader.keyframes(5))
        self.assertEqual(sampled[0], frames[0])
        self.assertTrue(set(sampled) <= set(frames))
        self.assertGreaterEqual(len(sampled), 4)


@unittest.skipIf(np is None, "fitモードはNumPyが必要")
class FitModeTests(unittest.TestCase):
    def test_noise_stays_within_project_json_limit_and_decodes(self):
        rng = random.Random(1)
        frames = [rng.randbytes(480 * 360 * 3) for _ in range(6)]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "in.vtsb3"
            output = Path(directory) / "out.sb3"
            with VTSB3Writer(source, 480, 360, fps=30, keyframe_interval=2) as writer:
                for frame in frames:
                    writer.write_frame(frame)
            result = build_pen_sb3(
                source, output, palette="fit", scale=1, max_project_json_bytes=300_000
            )
            with zipfile.ZipFile(output) as archive:
                data = archive.read("project.json")
            self.assertLessEqual(len(data), 300_000)
            self.assertEqual(len(data), result.project_json_bytes)
            project = json.loads(data)
            lists = dict(project["targets"][0]["lists"].values())
            self.assertEqual(len(lists["video data"]), 6)

            sprite = project["targets"][1]
            self.assertEqual(len(sprite["costumes"]), len(fit_sb3.SHAPES) * 32)
            opcodes = {block["opcode"] for block in sprite["blocks"].values()}
            self.assertIn("pen_stamp", opcodes)
            self.assertIn("looks_switchcostumeto", opcodes)
            with zipfile.ZipFile(output) as archive:
                archive_names = set(archive.namelist())
            self.assertTrue(all(costume["md5ext"] in archive_names for costume in sprite["costumes"]))

    def test_decoder_matches_encoder_canvas(self):
        image = np.full((360, 480, 3), 255, dtype=np.uint8)
        palette = np.array([[i * 8, 255 - i * 8, (i * 40) % 256] for i in range(32)], dtype=np.uint8)
        encoder = fit_codec.FitEncoder(palette)
        canvas = image.copy()
        rng = np.random.default_rng(2)
        for limit in (50, 500, 3000, 3000):
            x, y = rng.integers(0, 300), rng.integers(0, 200)
            image[y:y + 101, x:x + 133] = palette[rng.integers(32)]
            code = encoder.encode(image.tobytes(), limit)
            self.assertLessEqual(len(code), limit)
            fit_codec.decode_into(code, canvas, palette)
            expected = np.rint(encoder.canvas / fit_codec.WEIGHT).astype(np.uint8)
            np.testing.assert_array_equal(canvas, expected)


class _Device(np.ndarray if np is not None else object):
    """Stand-in for cupy.ndarray: refuses to mix with host (NumPy) arrays."""

    def __array_ufunc__(self, ufunc, method, *inputs, out=None, **kwargs):
        for value in inputs:
            if type(value) is np.ndarray and value.ndim:
                raise TypeError(f"host array mixed into device {ufunc.__name__}")
        host = [v.view(np.ndarray) if isinstance(v, _Device) else v for v in inputs]
        if out is not None:
            kwargs["out"] = tuple(v.view(np.ndarray) for v in out)
        result = getattr(ufunc, method)(*host, **kwargs)
        return result.view(_Device) if isinstance(result, np.ndarray) else result

    def __getitem__(self, key):
        for part in key if isinstance(key, tuple) else (key,):
            if type(part) is np.ndarray:
                raise TypeError("host index used on a device array")
        return super().__getitem__(key)


class _FakeCupy:
    def __getattr__(self, name):
        attribute = getattr(np, name)
        if not callable(attribute) or isinstance(attribute, type):
            return attribute

        def call(*args, **kwargs):
            if name != "asarray" and any(type(a) is np.ndarray for a in args):
                raise TypeError(f"host array passed to device function {name}")
            result = attribute(*[a.view(np.ndarray) if isinstance(a, _Device) else a for a in args], **kwargs)
            if isinstance(result, tuple):
                return tuple(r.view(_Device) for r in result)
            return result.view(_Device)

        return call

    @staticmethod
    def asnumpy(array):
        return np.array(array.view(np.ndarray))


@unittest.skipIf(np is None, "fitモードはNumPyが必要")
class DevicePathTests(unittest.TestCase):
    def test_device_path_keeps_arrays_separate_and_matches_cpu(self):
        rng = np.random.default_rng(3)
        palette = rng.integers(0, 256, (32, 3)).astype(np.uint8)
        cpu = fit_codec.FitEncoder(palette)
        device = fit_codec.FitEncoder(palette, _FakeCupy())
        image = np.full((360, 480, 3), 255, dtype=np.uint8)
        for limit in (40, 600, 3000, 3000):
            x, y = rng.integers(0, 300), rng.integers(0, 200)
            image[y:y + 90, x:x + 120] = rng.integers(0, 256, (90, 120, 3))
            future = [image.tobytes(), np.roll(image, 9, 1).tobytes()]
            self.assertEqual(
                device.encode(image.tobytes(), limit, future),
                cpu.encode(image.tobytes(), limit, future),
            )


if __name__ == "__main__":
    unittest.main()
