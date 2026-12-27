from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_to_sb3.container import VTSB3Writer
from video_to_sb3.pipeline import convert_video_to_pen_sb3


class VideoToPenPipelineTests(unittest.TestCase):
    def test_saves_paths_and_reuses_vtsb3_when_only_pen_settings_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.mp4"
            source.write_bytes(b"input")
            work = root / "persistent-work"
            output = root / "output.sb3"
            calls = {"convert": 0, "build": []}

            def fake_convert(_source, intermediate, **kwargs):
                calls["convert"] += 1
                intermediate = Path(intermediate)
                with VTSB3Writer(
                    intermediate,
                    kwargs["width"],
                    kwargs["height"],
                    fps=kwargs["fps"],
                    keyframe_interval=kwargs["keyframe_interval"],
                ) as writer:
                    writer.write_frame(bytes([10, 20, 30]) * kwargs["width"] * kwargs["height"])
                self.assertFalse(kwargs["write_manifest"])
                return SimpleNamespace(
                    frame_count=1,
                    duration_seconds=1 / 30,
                    compression={"output_file_bytes": intermediate.stat().st_size},
                )

            def fake_build(intermediate, destination, **kwargs):
                intermediate = Path(intermediate)
                self.assertTrue(intermediate.is_file())
                destination = Path(destination)
                destination.write_bytes(b"SB3")
                calls["build"].append(kwargs["scale"])
                return SimpleNamespace(output_path=destination, output_bytes=3)

            with (
                patch("video_to_sb3.pipeline.convert_video", side_effect=fake_convert),
                patch("video_to_sb3.pipeline.build_pen_sb3", side_effect=fake_build),
            ):
                first = convert_video_to_pen_sb3(
                    source, output, work_dir=work, width=4, height=4, scale=2
                )
                second = convert_video_to_pen_sb3(
                    source, output, work_dir=work, width=4, height=4,
                    scale=4, overwrite=True,
                )

            self.assertFalse(first.reused_vtsb3)
            self.assertTrue(second.reused_vtsb3)
            self.assertEqual(calls["convert"], 1)
            self.assertEqual(calls["build"], [2, 4])
            self.assertTrue((work / "intermediate.vtsb3").is_file())
            self.assertEqual((work / "input.txt").read_text(encoding="utf-8").strip(), str(source))
            self.assertEqual((work / "output.txt").read_text(encoding="utf-8").strip(), str(output))
            self.assertEqual(list(work.glob("*.building")), [])

    def test_completed_session_can_reuse_vtsb3_again(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.mp4"
            source.write_bytes(b"input")
            work = root / "work"
            output = root / "output.sb3"
            convert_calls = {"count": 0}

            def fake_convert(_source, intermediate, **kwargs):
                convert_calls["count"] += 1
                with VTSB3Writer(
                    intermediate, kwargs["width"], kwargs["height"],
                    fps=kwargs["fps"], keyframe_interval=kwargs["keyframe_interval"],
                ) as writer:
                    writer.write_frame(bytes([1, 2, 3]) * kwargs["width"] * kwargs["height"])
                return SimpleNamespace(frame_count=1, duration_seconds=1 / 30, compression={})

            def fake_build(_intermediate, destination, **_kwargs):
                Path(destination).write_bytes(b"SB3")
                return SimpleNamespace(output_path=Path(destination), output_bytes=3)

            with (
                patch("video_to_sb3.pipeline.convert_video", side_effect=fake_convert),
                patch("video_to_sb3.pipeline.build_pen_sb3", side_effect=fake_build),
            ):
                convert_video_to_pen_sb3(
                    source, output, work_dir=work, width=4, height=4
                )
                result = convert_video_to_pen_sb3(
                    source, output, work_dir=work, width=4, height=4,
                    overwrite=True, scale=4,
                )

            self.assertTrue(result.reused_vtsb3)
            self.assertEqual(convert_calls["count"], 1)

    def test_source_change_invalidates_cached_vtsb3(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.mp4"
            source.write_bytes(b"input")
            work = root / "work"
            output = root / "output.sb3"
            calls = {"convert": 0}

            def fake_convert(_source, intermediate, **kwargs):
                calls["convert"] += 1
                with VTSB3Writer(
                    intermediate, kwargs["width"], kwargs["height"],
                    fps=kwargs["fps"], keyframe_interval=kwargs["keyframe_interval"],
                ) as writer:
                    writer.write_frame(bytes([0, 0, 0]) * kwargs["width"] * kwargs["height"])
                return SimpleNamespace(frame_count=1, duration_seconds=1 / 30, compression={})

            def fake_build(_intermediate, destination, **_kwargs):
                Path(destination).write_bytes(b"SB3")
                return SimpleNamespace(output_path=Path(destination), output_bytes=3)

            with (
                patch("video_to_sb3.pipeline.convert_video", side_effect=fake_convert),
                patch("video_to_sb3.pipeline.build_pen_sb3", side_effect=fake_build),
            ):
                convert_video_to_pen_sb3(source, output, work_dir=work, width=4, height=4)
                source.write_bytes(b"changed input")
                convert_video_to_pen_sb3(
                    source, output, work_dir=work, width=4, height=4, overwrite=True
                )

            self.assertEqual(calls["convert"], 2)

    def test_existing_output_is_preserved_without_overwrite(self):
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

    def test_pen_failure_keeps_vtsb3_for_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.mp4"
            source.write_bytes(b"input")
            work = root / "work"
            output = root / "output.sb3"
            calls = {"convert": 0}

            def fake_convert(_source, intermediate, **kwargs):
                calls["convert"] += 1
                with VTSB3Writer(
                    intermediate, kwargs["width"], kwargs["height"],
                    fps=kwargs["fps"], keyframe_interval=kwargs["keyframe_interval"],
                ) as writer:
                    writer.write_frame(bytes([0, 0, 0]) * kwargs["width"] * kwargs["height"])
                return SimpleNamespace(frame_count=1, duration_seconds=1 / 30, compression={})

            def flaky_build(intermediate, destination, **kwargs):
                if kwargs["scale"] == 2:
                    raise ValueError("simulated project.json size limit")
                Path(destination).write_bytes(b"SB3")
                return SimpleNamespace(output_path=Path(destination), output_bytes=3)

            with (
                patch("video_to_sb3.pipeline.convert_video", side_effect=fake_convert),
                patch("video_to_sb3.pipeline.build_pen_sb3", side_effect=flaky_build),
            ):
                with self.assertRaisesRegex(ValueError, "size limit"):
                    convert_video_to_pen_sb3(
                        source, output, work_dir=work, width=4, height=4, scale=2
                    )
                result = convert_video_to_pen_sb3(
                    source, output, work_dir=work, width=4, height=4, scale=4
                )

            self.assertTrue(result.reused_vtsb3)
            self.assertEqual(calls["convert"], 1)
            self.assertTrue((work / "intermediate.vtsb3").is_file())
            import json
            state = json.loads((work / "session.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "completed")


if __name__ == "__main__":
    unittest.main()
