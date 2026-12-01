"""The single-source version (`src/korapy/version.py`).

`pyproject.toml` holds the only version literal: the installed metadata
(which the build backend fills from it) and the file itself must agree,
and `--version` prints that version plus the commit the package was
built from. Reading the file and importing the package touch nothing
outside the tree: no subprocess, no network, no state dir.
"""

import re
import types
import unittest

from korapy import version

PYPROJECT = (
    __import__("pathlib").Path(__file__).resolve().parent.parent / "pyproject.toml"
).read_text(encoding="utf-8")


class ParseVersion(unittest.TestCase):
    def test_the_pyproject_literal_parses(self):
        parsed = version.parse_version(PYPROJECT)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertIn(version.format_version(parsed), PYPROJECT)

    def test_a_missing_version_is_none(self):
        self.assertIsNone(version.parse_version('[project]\nname = "korapy"\n'))

    def test_a_malformed_version_is_none(self):
        for text in (
            '[project]\nversion = "1.2"\n',
            '[project]\nversion = "x.y.z"\n',
            '[project]\nname = "korapy"\n',
            "",
        ):
            with self.subTest(text=text):
                self.assertIsNone(version.parse_version(text))

    def test_format_round_trips(self):
        self.assertEqual(version.format_version((0, 2, 0)), "0.2.0")
        parsed = version.parse_version(PYPROJECT)
        assert parsed is not None
        self.assertEqual(
            version.parse_version(f'[project]\nversion = "{version.format_version(parsed)}"\n'),
            parsed,
        )

    def test_a_version_outside_the_project_section_is_ignored(self):
        text = '[tool.other]\nversion = "9.9.9"\n[project]\nname = "korapy"\n'
        self.assertIsNone(version.parse_version(text))

    def test_only_the_project_section_counts(self):
        text = '[project]\nversion = "0.1.0"\n[tool.other]\nversion = "9.9.9"\n'
        self.assertEqual(version.parse_version(text), (0, 1, 0))

    def test_the_project_span_covers_the_section_body(self):
        text = '[project]\nversion = "0.1.0"\n[tool.other]\nversion = "9.9.9"\n'
        span = version.project_span(text)
        assert span is not None
        self.assertIn('version = "0.1.0"', text[span[0] : span[1]])
        self.assertNotIn("9.9.9", text[span[0] : span[1]])

    def test_no_project_section_is_no_span(self):
        self.assertIsNone(version.project_span('[tool.other]\nversion = "9.9.9"\n'))

    def test_tree_root_holds_the_pyproject(self):
        """The bare-tree read works: the root holds a parsing pyproject."""
        text = version.pyproject_text()
        self.assertTrue(text)
        self.assertIsNotNone(version.parse_version(text))


class SelectVersion(unittest.TestCase):
    def test_installed_metadata_wins(self):
        self.assertEqual(version.select_version("0.2.0", PYPROJECT), "0.2.0")

    def test_a_bare_tree_reads_pyproject(self):
        parsed = version.parse_version(PYPROJECT)
        assert parsed is not None
        self.assertEqual(version.select_version(None, PYPROJECT), version.format_version(parsed))

    def test_neither_source_is_unknown(self):
        self.assertEqual(version.select_version(None, ""), version.UNKNOWN)

    def test_the_package_version_matches_pyproject(self):
        """The agreement: one literal, every reader through it."""
        literal = version.format_version(version.parse_version(PYPROJECT) or (0, 0, 0))
        self.assertEqual(version.package_version(), literal)
        installed = version.installed_version()
        if installed is not None:
            self.assertEqual(installed, literal)


class SelectCommit(unittest.TestCase):
    def test_the_baked_commit_wins(self):
        self.assertEqual(version.select_commit("baked", "head"), "baked")

    def test_a_checkout_reports_git_head(self):
        self.assertEqual(version.select_commit(None, "head"), "head")

    def test_neither_source_is_none(self):
        self.assertIsNone(version.select_commit(None, None))

    def test_a_baked_module_loads(self):
        module = types.SimpleNamespace(BUILD_COMMIT="deadbeef")
        self.assertEqual(version.load_build_info(load=lambda name: module), "deadbeef")

    def test_a_missing_baked_module_is_none(self):
        def missing(name):
            raise ImportError(name)

        self.assertIsNone(version.load_build_info(load=missing))

    def test_a_non_string_baked_commit_is_none(self):
        module = types.SimpleNamespace(BUILD_COMMIT=42)
        self.assertIsNone(version.load_build_info(load=lambda name: module))

    def test_git_head_reads_rev_parse(self):
        seen = []

        class Proc:
            returncode = 0
            stdout = "abc123\n"

        def run(args, cwd):
            seen.append((args, cwd))
            return Proc()

        self.assertEqual(version.run_git_head("/tree", run=run), "abc123")
        self.assertEqual(seen, [(("rev-parse", "HEAD"), "/tree")])

    def test_a_failing_git_is_none(self):
        class Proc:
            returncode = 128
            stdout = ""

        self.assertIsNone(version.run_git_head("/tree", run=lambda a, c: Proc()))

    def test_an_unrunnable_git_is_none(self):
        def run(args, cwd):
            raise OSError("no git")

        self.assertIsNone(version.run_git_head("/tree", run=run))


class VersionLine(unittest.TestCase):
    def test_the_line_names_version_and_commit(self):
        line = version.version_line("0.2.0", "deadbeef")
        self.assertTrue(line.startswith("korapy 0.2.0 (commit deadbeef)"), line)

    def test_a_missing_commit_reads_unknown(self):
        line = version.version_line("0.2.0", None)
        self.assertIn(version.UNKNOWN, line)
        self.assertNotIn("None", line)

    def test_the_line_shape_is_stable(self):
        self.assertRegex(
            version.version_line("0.2.0", "deadbeef"),
            r"^korapy \d+\.\d+\.\d+ \(commit [0-9a-f]+\)$",
        )

    def test_describe_matches_the_package(self):
        line = version.describe()
        self.assertIn(version.package_version(), line)


if __name__ == "__main__":
    unittest.main()
