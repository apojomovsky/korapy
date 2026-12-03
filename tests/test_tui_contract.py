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


def read_built_pair(text):
    """The built-for pair from the Rust constants file."""
    api = re.search(r"BUILT_API_VERSION\s*:\s*u\w+\s*=\s*(\d+)", text)
    schema = re.search(r"BUILT_SCHEMA_VERSION\s*:\s*u\w+\s*=\s*(\d+)", text)
    assert api is not None, "BUILT_API_VERSION missing in constants.rs"
    assert schema is not None, "BUILT_SCHEMA_VERSION missing in constants.rs"
    return int(api.group(1)), int(schema.group(1))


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
