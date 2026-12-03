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
DOC = ROOT / "docs" / "20-tui-dashboard.md"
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


#: The doc's built-for schema claims, each holding literals that must
#: name the live `snapshot.SCHEMA_VERSION`, with how many sites state
#: each claim today. The T0 ticket narrative (`bumps the schema to 11`,
#: `schema 10 reads`) is history of the 10 to 11 bump and stays
#: literal, so no pattern here reaches it.
SCHEMA_CLAIMS = (
    (r"`snapshot\.SCHEMA_VERSION` is (\d+) in the tree", 1),
    (r"fixture carries\s+`schema_version`\s+(\d+)", 1),
    (r"built for API 1, schema (\d+)", 2),
    (r"\(schema version (\d+) in the tree\)", 1),
    (r"\(API 1, schema (\d+)", 1),
)


def stated_schema_versions(text):
    """Every `(claim, version)` pair the doc's built-for claims state.

    Each claim must state its versions exactly as often as today: a
    reword that drops a number, or deletes one of a duplicated claim's
    sites, fails here instead of silently leaving the contract.
    Reading the file touches nothing outside the tree.
    """
    found = []
    for pattern, expected in SCHEMA_CLAIMS:
        matches = re.findall(pattern, text)
        if len(matches) != expected:
            raise AssertionError(
                f"doc states the built-for schema {len(matches)} times, not {expected} ({pattern})"
            )
        found.extend((pattern, int(match)) for match in matches)
    return found


class TuiDocSchema(unittest.TestCase):
    """`docs/20` states the built-for schema in prose; pin it to the server.

    Five hardcoded literals re-staled silently twice (4 to 5 to 6,
    #886); each claim below names the live `snapshot.SCHEMA_VERSION`,
    so the next bump fails here until the doc is re-synced.
    """

    def test_the_doc_states_the_live_schema(self):
        for pattern, version in stated_schema_versions(DOC.read_text(encoding="utf-8")):
            with self.subTest(claim=pattern):
                self.assertEqual(version, snapshot.SCHEMA_VERSION)

    def test_a_staled_doc_disagrees_with_the_server(self):
        """The ticket's failing scenario: the next bump re-stales the doc."""
        live = snapshot.SCHEMA_VERSION
        stale = DOC.read_text(encoding="utf-8").replace(str(live), str(live - 1))
        versions = {version for _, version in stated_schema_versions(stale)}
        self.assertNotEqual(versions, {live})

    def test_a_reworded_claim_does_not_leave_silently(self):
        """Dropping a built-for number fails instead of unpinning the doc."""
        text = DOC.read_text(encoding="utf-8")
        without = re.sub(
            r"\(schema version \d+ in the tree\)", "(schema version in the tree)", text
        )
        with self.assertRaises(AssertionError):
            stated_schema_versions(without)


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
