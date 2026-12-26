from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_to_sb3.pipeline import convert_video_to_pen_sb3


class VideoToPenPipelineTests(unittest.TestCase):
    def test_uses_disk_intermediate_and_removes_it_after_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.mp4"
            source.write_bytes(b"input")
            temp_root = root / "temp"
            output = root / "output.sb3"
            observed: dict[str, Path] = {}

            def fake_convert(_source, intermediate, **kwargs):
                intermediate = Path(intermediate)
                intermediate.write_bytes(b"temporary VTSB3")
                observed["intermediate"] = intermediate
                self.assertFalse(kwargs["write_manifest"])
                return SimpleNamespace(
                    frame_count=3,
                    duration_seconds=0.1,
                    compression={"output_file_bytes": intermediate.stat().st_size},
                )

            def fake_build(intermediate, destination, **kwargs):
                intermediate = Path(intermediate)
                self.assertTrue(intermediate.is_file())
                self.assertEqual(intermediate.read_bytes(), b"temporary VTSB3")
                destination = Path(destination)
                destination.write_bytes(b"SB3")
                return SimpleNamespace(output_path=destination, output_bytes=3)

            with (
                patch("video_to_sb3.pipeline.convert_video", side_effect=fake_convert),
                patch("video_to_sb3.pipeline.build_pen_sb3", side_effect=fake_build),
            ):
                result = convert_video_to_pen_sb3(
                    source, output, temp_dir=temp_root
                )

            self.assertEqual(result.frame_count, 3)
            self.assertEqual(result.vtsb3_size_bytes, len(b"temporary VTSB3"))
            self.assertTrue(output.is_file())
            self.assertEqual(output.read_bytes(), b"SB3")
            self.assertFalse(observed["intermediate"].exists())
            self.assertTrue(temp_root.is_dir())
            self.assertEqual(list(temp_root.iterdir()), [])

    def test_refuses_to_overwrite_existing_output_before_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.mp4"
            source.write_bytes(b"input")
            output = root / "output.sb3"
            output.write_bytes(b"keep")

            with patch("video_to_sb3.pipeline.convert_video") as convert:
                with self.assertRaises(FileExistsError):
                    convert_video_to_pen_sb3(source, output)
                convert.assert_not_called()

            self.assertEqual(output.read_bytes(), b"keep")

    def test_cleans_temporary_vtsb3_when_pen_build_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.mp4"
            source.write_bytes(b"input")
            temp_root = root / "temp"
            temp_root.mkdir()

            def fake_convert(_source, intermediate, **_kwargs):
                Path(intermediate).write_bytes(b"temporary VTSB3")
                return SimpleNamespace(
                    frame_count=1,
                    duration_seconds=1 / 30,
                    compression={},
                )

            with (
                patch("video_to_sb3.pipeline.convert_video", side_effect=fake_convert),
                patch(
                    "video_to_sb3.pipeline.build_pen_sb3",
                    side_effect=ValueError("simulated Pen build failure"),
                ),
            ):
                with self.assertRaisesRegex(ValueError, "simulated"):
                    convert_video_to_pen_sb3(
                        source, root / "output.sb3", temp_dir=temp_root
                    )

            self.assertEqual(list(temp_root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
