"""Ticket 894: the ui-redesign copy paths name the next dir.

Section 8 of `docs/27-web-ui-redesign.md` builds the new UI alongside
in `src/korapy/web/next/`; the production-file headers and the section 4
copy sentence must name that dir, not the old `src/korapy/web/`.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSET_DIR = ROOT / "docs" / "assets" / "ui-redesign"
SPEC = ROOT / "docs" / "27-web-ui-redesign.md"

NEXT = "src/korapy/web/next/"
STALE_RE = re.compile(r"src/korapy/web/(?!next/)")

PRODUCTION_HEADERS = ("tokens.css", "components.css", "theme.js")
MOCKUP_HEADER = "sheet.css"


def header_text(name):
    """The file header comment: the first lines that carry the copy path."""
    lines = (ASSET_DIR / name).read_text(encoding="utf-8").splitlines()
    return "\n".join(lines[:25])


class RedesignCopyPaths(unittest.TestCase):
    def test_production_headers_name_the_next_dir(self):
        for name in PRODUCTION_HEADERS:
            with self.subTest(file=name):
                header = header_text(name)
                self.assertIn(NEXT, header, f"{name} header names no copy dir")
                self.assertIsNone(STALE_RE.search(header), f"{name} header names the old web dir")

    def test_mockup_header_names_the_next_dir(self):
        header = header_text(MOCKUP_HEADER)
        self.assertIn(NEXT, header)
        self.assertIsNone(STALE_RE.search(header))

    def test_spec_copy_sentence_names_the_next_dir(self):
        text = SPEC.read_text(encoding="utf-8")
        at = text.find("which ticket T1 copies into")
        self.assertGreater(at, -1, "copy sentence is missing from section 4")
        window = text[at : at + 200]
        self.assertIn(NEXT, window)
        self.assertIsNone(STALE_RE.search(window))


if __name__ == "__main__":
    unittest.main()
