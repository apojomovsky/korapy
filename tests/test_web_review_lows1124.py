"""Ticket 1124: the review lows from #855 stay fixed.

The #855 review left three lows, none blocking:

- the palette input sets `outline: none` with no replacement, so the
  focused input shows no ring (only the caret);
- the keys-help button still carries `hide-phone`, so on a phone the
  shortcut help is unreachable (no keyboard for `?`, no button);
- none of the smoke screenshots shows the agent pane open as a sheet,
  so a phone-sheet regression would ship undetected.

Offline: source reads over the packaged `korapy/web/next/` files plus
the committed screenshots. No `gh`, no network beyond loopback, no
real state dirs.
"""

import re
import struct
import unittest
from importlib import resources
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "docs" / "assets"

SHEET_SHOTS = (
    "next-agent-sheet-phone-dark.png",
    "next-agent-sheet-phone-light.png",
)

PHONE_WIDTH = 390
PHONE_HEIGHT = 844


def next_text(name):
    return resources.files("korapy").joinpath(f"web/next/{name}").read_text(encoding="utf-8")


def phone_block(css):
    at = css.find("@media (max-width: 760px)")
    assert at != -1, "the stylesheet holds one phone breakpoint"
    return css[at:]


def png_size(raw):
    """The (width, height) of a PNG from its IHDR chunk, stdlib only."""
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    length, kind = struct.unpack(">I4s", raw[8:16])
    assert kind == b"IHDR", "first chunk is not IHDR"
    assert length == 13, "bad IHDR length"
    width, height = struct.unpack(">II", raw[16:24])
    return width, height


class PaletteFocusRing(unittest.TestCase):
    def test_field_shows_a_ring_when_the_input_has_focus(self):
        css = next_text("components.css")
        match = re.search(r"\.palette__field:focus-within\s*\{([^}]*)\}", css)
        self.assertIsNotNone(match, "the field draws a ring around the focused input")
        assert match is not None
        self.assertIn("outline: 2px solid var(--focus)", match.group(1))
        # The field is a flush child of `.palette`, which sets
        # `overflow: hidden`: an outward offset would clip on the
        # top/left/right, so the ring draws inset.
        self.assertIn("outline-offset: -2px", match.group(1))

    def test_input_keeps_its_borderless_field_look(self):
        css = next_text("components.css")
        match = re.search(r"\.palette__input\s*\{([^}]*)\}", css)
        self.assertIsNotNone(match, "the input rule is still there")
        assert match is not None
        # The ring moved to the field wrapper: the input itself stays
        # borderless instead of drawing a second ring.
        self.assertIn("outline: none", match.group(1))


class KeysHelpOnPhones(unittest.TestCase):
    def test_keys_help_stays_visible_on_phones(self):
        shell = next_text("index.html")
        match = re.search(r'<button[^>]*id="keys-help"[^>]*>', shell)
        self.assertIsNotNone(match, "the shell holds a keys-help button")
        assert match is not None
        # Phones have no keyboard for "?": the button must not hide.
        self.assertNotIn("hide-phone", match.group(0))

    def test_phone_block_keeps_keys_help_at_tap_size(self):
        block = phone_block(next_text("components.css"))
        self.assertIn("#keys-help", block)
        match = re.search(r"#keys-help\s*\{([^}]*)\}", block)
        if match is None:
            match = re.search(r"#go-to,\s*#keys-help\s*\{([^}]*)\}", block)
        self.assertIsNotNone(match, "the phone block sizes the icon-only keys-help")
        assert match is not None
        self.assertIn("width: var(--tap)", match.group(1))


class AgentSheetShot(unittest.TestCase):
    def test_sheet_shots_exist_for_dark_and_light(self):
        for name in SHEET_SHOTS:
            with self.subTest(shot=name):
                path = ASSETS / name
                self.assertTrue(path.is_file(), f"{name} is attached")
                self.assertGreater(path.stat().st_size, 0, f"{name} is non-empty")

    def test_sheet_shots_are_phone_sized_pngs(self):
        for name in SHEET_SHOTS:
            with self.subTest(shot=name):
                size = png_size((ASSETS / name).read_bytes())
                self.assertEqual(size, (PHONE_WIDTH, PHONE_HEIGHT), name)

    def test_sheet_shots_differ_across_themes(self):
        dark = (ASSETS / SHEET_SHOTS[0]).read_bytes()
        light = (ASSETS / SHEET_SHOTS[1]).read_bytes()
        self.assertNotEqual(dark, light, "identical shots prove the theme never switched")


if __name__ == "__main__":
    unittest.main()
