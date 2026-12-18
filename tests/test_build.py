"""The build backend ceiling: why `uv_build` is capped where it is.

`pyproject.toml [build-system] requires` caps `uv_build` below the next
minor. CI floats to the newest uv, so a new uv can refuse the capped
backend and break the build with no code change: uv 0.14 did, and #2263
widened the cap to `<0.15.0`. The comment above the pin is the one place
that says why the ceiling sits where it does; these tests fail when the
reason goes missing, the pin loses a bound, the comment names a stale
ceiling, or the locator reads past the `[build-system]` section.
"""

import re
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PYPROJECT = REPO / "pyproject.toml"

#: A ticket reference: the reason must point at the change that set it.
TICKET_REF = re.compile(r"#\d+")

#: The ceiling bound of the pin, e.g. `<0.15.0`.
CEILING_REF = re.compile(r",(<[^,\]]+)")


def section_lines(lines, header="[build-system]"):
    """The lines under `header`, up to the next section header."""
    start = next(i for i, line in enumerate(lines) if line.strip() == header)
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")),
        len(lines),
    )
    return lines[start + 1 : end]


def ceiling_from_entry(entry):
    """The ceiling bound (with its `<`) parsed from a build pin."""
    match = CEILING_REF.search(entry)
    if match is None:
        raise AssertionError(f"expected a capped ceiling in the build pin, found {entry!r}")
    return match.group(1)


def comment_block_above_requires():
    """The `#` lines directly above the build `requires` pin."""
    lines = PYPROJECT.read_text(encoding="utf-8").splitlines()
    section = section_lines(lines)
    matches = [i for i, line in enumerate(section) if line.strip().startswith("requires = [")]
    if len(matches) != 1:
        raise AssertionError(f"expected one build requires pin, found {len(matches)}")
    index = matches[0]
    block = []
    for line in reversed(section[:index]):
        stripped = line.strip()
        if stripped.startswith("#"):
            block.append(stripped)
        else:
            break
    return block


class CeilingReasonTest(unittest.TestCase):
    def test_the_cap_names_its_reason(self):
        """The ceiling must say which uv forced it, and in which ticket.

        A reader auditing the cap for the ticket finds the CI reason
        beside the pin instead of guessing whether the widening was
        needed: the block names uv and points at the ticket that set it.
        """
        text = "\n".join(comment_block_above_requires())
        self.assertIn("uv", text)
        self.assertRegex(text, TICKET_REF)

    def test_the_comment_names_the_current_ceiling(self):
        """The comment must name the ceiling the pin currently sets.

        A widening that bumps the pin but leaves the old reason behind
        stays green under the ticket/uv checks, so this binds the two:
        the ceiling parsed from the pin appears verbatim in the block.
        """
        with open(PYPROJECT, "rb") as handle:
            requires = tomllib.load(handle)["build-system"]["requires"]
        self.assertEqual(len(requires), 1, requires)
        ceiling = ceiling_from_entry(requires[0])
        text = "\n".join(comment_block_above_requires())
        self.assertIn(ceiling, text)

    def test_the_locator_ignores_requires_outside_the_section(self):
        """A `requires = [` line in another section must not match.

        The locator reads only the `[build-system]` section, so a later
        section adding its own `requires` line leaves the build pin
        alone instead of tripping the one-pin assertion.
        """
        lines = [
            "[build-system]",
            "# the ceiling reason cites #2263 and names <0.15.0",
            'requires = ["uv_build>=0.13.5,<0.15.0"]',
            "",
            "[project.optional]",
            'requires = ["other>=1"]',
        ]
        section = section_lines(lines)
        matches = [line for line in section if line.strip().startswith("requires = [")]
        self.assertEqual(len(matches), 1, matches)

    def test_the_pin_keeps_both_bounds(self):
        """The pin stays a floored, capped range, never an open end."""
        with open(PYPROJECT, "rb") as handle:
            requires = tomllib.load(handle)["build-system"]["requires"]
        self.assertEqual(len(requires), 1, requires)
        entry = requires[0]
        self.assertTrue(entry.startswith("uv_build>=") and ",<" in entry, entry)


if __name__ == "__main__":
    unittest.main()
