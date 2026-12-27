from __future__ import annotations

import argparse
import unittest

from video_to_sb3.cli import _add_project_json_limit_arguments, _resolve_project_json_limit
from video_to_sb3.pen_sb3 import DEFAULT_PROJECT_JSON_LIMIT


class ProjectJsonLimitCliTests(unittest.TestCase):
    def make_parser(self):
        parser = argparse.ArgumentParser()
        _add_project_json_limit_arguments(parser)
        return parser

    def test_size_is_exact_bytes(self):
        parser = self.make_parser()
        args = parser.parse_args(["--size", "5100000"])
        self.assertEqual(_resolve_project_json_limit(parser, args), 5_100_000)

    def test_default_remains_scratch_web_limit(self):
        parser = self.make_parser()
        args = parser.parse_args([])
        self.assertEqual(_resolve_project_json_limit(parser, args), DEFAULT_PROJECT_JSON_LIMIT)

    def test_mib_option_remains_supported(self):
        parser = self.make_parser()
        args = parser.parse_args(["--max-project-json-mib", "6"])
        self.assertEqual(_resolve_project_json_limit(parser, args), 6 * 1024 * 1024)

    def test_no_limit_option_remains_supported(self):
        parser = self.make_parser()
        args = parser.parse_args(["--no-project-json-limit"])
        self.assertIsNone(_resolve_project_json_limit(parser, args))

    def test_conflicting_limit_options_are_rejected(self):
        parser = self.make_parser()
        args = parser.parse_args(["--size", "5100000", "--max-project-json-mib", "6"])
        with self.assertRaises(SystemExit):
            _resolve_project_json_limit(parser, args)

    def test_size_must_be_positive(self):
        parser = self.make_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--size", "0"])


if __name__ == "__main__":
    unittest.main()
