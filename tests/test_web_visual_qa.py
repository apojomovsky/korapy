"""861: the visual QA pass against the mockups.

Section 4 of `docs/27-web-ui-redesign.md` fixes the look and section 5
the mockups that show it. The pass rendered every `/next` view over
`korapy serve --snapshot-file docs/assets/dashboard-fixture.json`, in
light and dark at desktop and phone widths, beside its mockup. This
module locks what a screenshot cannot: the preview parameter the
screenshots use, the freshness emphasis the mockups draw, and the
source discipline the mockups keep (so the shipped
content-security-policy holds unchanged).

Offline: source reads over the packaged `korapy/web/next/` files and
the design copies. No `gh`, no network beyond loopback, no real state
dirs.
"""

import re
import unittest

from tests.test_web_next import DESIGN, next_bytes

MOCKUP_PAGES = ("home.html", "tickets.html", "limits.html", "agent.html")


def next_text(name):
    return next_bytes(name).decode("utf-8")


def design_text(name):
    return (DESIGN / name).read_text(encoding="utf-8")


def function_body(source, name):
    """The brace-balanced body of `function <name>() {...}` in source."""
    matches = list(re.finditer(r"function\s+" + re.escape(name) + r"\s*\(\)", source))
    if len(matches) != 1:
        raise AssertionError("want exactly one definition of " + name)
    open_at = source.index("{", matches[0].end())
    depth = 0
    for pos in range(open_at, len(source)):
        if source[pos] == "{":
            depth += 1
        elif source[pos] == "}":
            depth -= 1
            if depth == 0:
                return source[open_at:pos]
    raise AssertionError("unbalanced braces in " + name)


class PreviewParam(unittest.TestCase):
    """The `?theme=` preview the QA screenshots use (spec section 4)."""

    def test_preview_reads_the_theme_query_parameter(self):
        theme = next_text("theme.js")
        self.assertIn("window.location.search", theme)
        self.assertIn('.get("theme")', theme)

    def test_preview_honors_only_the_three_preferences(self):
        theme = next_text("theme.js")
        self.assertIn("PREFS.includes(value) ? value : null", theme)

    def test_preview_beats_storage_and_defaults_to_light(self):
        theme = next_text("theme.js")
        self.assertIn('preview() || read() || "light"', theme)

    def test_preview_is_never_stored(self):
        theme = next_text("theme.js")
        self.assertEqual(theme.count("setItem"), 1)
        click_at = theme.index('document.addEventListener("click"')
        self.assertGreater(theme.index("setItem"), click_at)

    def test_nothing_in_the_ui_links_to_the_preview_parameter(self):
        for name in ("index.html", "app.js", "home.js", "agent.js", "words.js"):
            with self.subTest(file=name):
                self.assertNotIn("?theme=", next_text(name), name)


class FreshnessEmphasis(unittest.TestCase):
    """The mockups draw the clock time bold; the shell must too."""

    def test_mockups_wrap_the_clock_time_in_bold(self):
        for name in MOCKUP_PAGES:
            with self.subTest(page=name):
                text = design_text(name)
                self.assertIsNotNone(
                    re.search(r"as of <b>[^<]+</b>", text),
                    name + " draws the clock time plain",
                )

    def test_mockups_use_the_spec_lowercase_data_as_of(self):
        for name in MOCKUP_PAGES:
            with self.subTest(page=name):
                self.assertIn("data as of <b>", design_text(name), name)

    def test_shell_renders_the_clock_time_in_bold(self):
        body = function_body(next_text("app.js"), "renderFreshness")
        self.assertIn('createElement("b")', body)
        self.assertIn("formatTime", body)
        self.assertIn('"data as of "', body)

    def test_shell_keeps_the_unavailable_wording(self):
        body = function_body(next_text("app.js"), "renderFreshness")
        self.assertIn('"data as of --"', body)

    def test_bold_time_rule_lives_in_the_shipped_css(self):
        self.assertIsNotNone(
            re.search(r"\.freshness b\s*\{", next_text("components.css")),
            ".freshness b has no rule in the shipped CSS",
        )


class MockupDiscipline(unittest.TestCase):
    """Mockups load only the visual-system files, like the shipped UI."""

    def test_mockups_load_only_the_visual_system_files(self):
        for name in MOCKUP_PAGES:
            with self.subTest(page=name):
                text = design_text(name)
                sheets = re.findall(r'<link rel="stylesheet" href="([^"]+)"', text)
                self.assertEqual(sheets, ["tokens.css", "components.css"], name)
                scripts = re.findall(r'<script src="([^"]+)"></script>', text)
                self.assertEqual(scripts, ["theme.js"], name)
        text = design_text("components.html")
        sheets = re.findall(r'<link rel="stylesheet" href="([^"]+)"', text)
        self.assertEqual(sheets, ["tokens.css", "components.css", "sheet.css"])
        scripts = re.findall(r'<script src="([^"]+)"></script>', text)
        self.assertEqual(scripts, ["theme.js"], "components.html")

    def test_mockups_have_no_inline_style_or_script(self):
        for name in MOCKUP_PAGES + ("components.html",):
            with self.subTest(page=name):
                text = design_text(name)
                self.assertNotIn("style=", text, name)
                self.assertNotIn("<style", text, name)
                for match in re.finditer(r"<script\b[^>]*>(.*?)</script>", text, re.S):
                    self.assertEqual(match.group(1).strip(), "", name)

    def test_mockups_have_no_external_references(self):
        for name in MOCKUP_PAGES + ("components.html",):
            with self.subTest(page=name):
                text = design_text(name)
                self.assertNotIn("http://", text, name)
                self.assertNotIn("https://", text, name)


if __name__ == "__main__":
    unittest.main()
