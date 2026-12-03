"""The TUI built-for contract (docs/20, T1).

The Rust TUI names the API and schema pair it was built against in
one constants file (`tui/src/constants.rs`). This test pins those
constants to the server's own versions (`serve.API_VERSION` and
`snapshot.SCHEMA_VERSION`), so a schema bump without a TUI rebuild
fails here first.
"""

import re
import unittest
from pathlib import Path

from korapy import serve, snapshot

ROOT = Path(__file__).resolve().parent.parent
CONSTANTS = ROOT / "tui" / "src" / "constants.rs"
DOCKERFILE = ROOT / "tui" / "Dockerfile"
MAKEFILE = ROOT / "Makefile"
TUI_README = ROOT / "tui" / "README.md"


def read_built_pair(text):
    """The built-for pair from the Rust constants file."""
    api = re.search(r"BUILT_API_VERSION\s*:\s*u\w+\s*=\s*(\d+)", text)
    schema = re.search(r"BUILT_SCHEMA_VERSION\s*:\s*u\w+\s*=\s*(\d+)", text)
    assert api is not None, "BUILT_API_VERSION missing in constants.rs"
    assert schema is not None, "BUILT_SCHEMA_VERSION missing in constants.rs"
    return int(api.group(1)), int(schema.group(1))


class TuiReleaseExport(unittest.TestCase):
    """The T6 export path, named once per file, agreeing everywhere."""

    def test_the_image_export_and_its_proof_agree(self):
        """The `cp` destination is the path the `--version` proof runs."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        match = re.search(r"cp\s+target/release/korapy-tui\s+(\S*korapy-tui)", text)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group(1), "/repo/korapy-tui")
        self.assertIn(match.group(1) + " --version", text)

    def test_the_version_proof_pins_the_built_pair(self):
        """The image proof greps the literal pair from constants.rs."""
        built_api, built_schema = read_built_pair(CONSTANTS.read_text(encoding="utf-8"))
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertIn(f"(api {built_api} schema {built_schema})", text)

    def test_make_tui_extracts_the_image_binary_to_the_host_target(self):
        """`make tui` copies the in-image path out to `tui/target/`."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^tui:.*\n((?:\t.*\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        recipe = match.group(1)
        self.assertIn(":/repo/korapy-tui", recipe)
        self.assertIn("tui/target/korapy-tui", recipe)

    def test_make_tui_extraction_leaves_no_partial_binary(self):
        """A failed `docker cp` never leaves a truncated host binary."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^tui:.*\n((?:\t.*\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        recipe = match.group(1)
        self.assertIn("korapy-tui.tmp", recipe)
        self.assertIn("mv ", recipe)

    def test_the_readme_installs_the_host_target(self):
        """The documented install copies the file `make tui` leaves."""
        text = TUI_README.read_text(encoding="utf-8")
        self.assertIn("tui/target/korapy-tui", text)


class TuiLane(unittest.TestCase):
    """The Rust build runs under the host test lane (docs/20, section 7)."""

    def test_make_tui_builds_under_the_test_lane(self):
        """`make tui` takes the lane before compiling in Docker."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^tui:.*\n((?:\t.*\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertIn("$(LANE_TESTS)", match.group(1))

    def test_make_tui_check_runs_under_the_test_lane_offline(self):
        """`make tui-check` queues on the lane and stays offline."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^tui-check:.*\n((?:\t.*\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        recipe = match.group(1)
        self.assertIn("$(LANE_TESTS)", recipe)
        self.assertIn("--offline", recipe)
        self.assertIn("--locked", recipe)


class TuiBuiltFor(unittest.TestCase):
    def test_the_rust_constants_match_the_server(self):
        """The TUI builds for this API and schema, exactly."""
        text = CONSTANTS.read_text(encoding="utf-8")
        built_api, built_schema = read_built_pair(text)
        self.assertEqual(built_api, serve.API_VERSION)
        self.assertEqual(built_schema, snapshot.SCHEMA_VERSION)

    def test_the_fixture_schema_matches_the_server(self):
        """The committed fixture stays on the server's schema."""
        import json

        fixture = ROOT / "docs" / "assets" / "dashboard-fixture.json"
        doc = json.loads(fixture.read_text(encoding="utf-8"))
        self.assertEqual(doc["schema_version"], snapshot.SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
