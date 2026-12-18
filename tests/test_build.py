"""The build backend ceiling: why `uv_build` is capped where it is.

`pyproject.toml [build-system] requires` caps `uv_build` below the next
minor. CI floats to the newest uv (`astral-sh/setup-uv@v6`), so a new uv
can refuse the capped backend and break the build with no code change:
uv 0.14 did, and #2263 widened the cap to `<0.15.0`. The comment above
the pin is the one place that says why the ceiling sits where it does;
these tests fail when the reason goes missing or the pin loses a bound.
"""

import re
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PYPROJECT = REPO / "pyproject.toml"

#: A ticket reference: the reason must point at the change that set it.
TICKET_REF = re.compile(r"#\d+")


def comment_block_above_requires():
    """The `#` lines directly above the build `requires` pin."""
    lines = PYPROJECT.read_text(encoding="utf-8").splitlines()
    matches = [i for i, line in enumerate(lines) if line.strip().startswith("requires = [")]
    if len(matches) != 1:
        raise AssertionError(f"expected one build requires pin, found {len(matches)}")
    index = matches[0]
    block = []
    for line in reversed(lines[:index]):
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

    def test_the_pin_keeps_both_bounds(self):
        """The pin stays a floored, capped range, never an open end."""
        with open(PYPROJECT, "rb") as handle:
            requires = tomllib.load(handle)["build-system"]["requires"]
        self.assertEqual(len(requires), 1, requires)
        entry = requires[0]
        self.assertTrue(entry.startswith("uv_build>=") and ",<" in entry, entry)


if __name__ == "__main__":
    unittest.main()
