"""The type check gate: one command, one pinned rule set, one record.

`make typecheck` and the pre-push hook run the same `uv check` command;
`pyproject.toml [tool.ty.rules]` declares exactly the rule severities the
contributor guide names. A ty or uv version bump is its own PR with the
diagnostic diff in the body (CONTRIBUTING.md); the lockfile is the one
place the version lives, verified by `make check`.
"""

import os
import re
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

LEVELS = ("error", "warn", "ignore")


def read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as handle:
        return handle.read()


# The gate command is `uv check` plus `--flag [value]` pairs; values never
# lead with a digit, which keeps the hook's `2>&1` redirect out of the match.
def check_commands(text):
    return re.findall(
        r"uv check((?: --[a-z-]+(?: [^\d\s\"'$;|&()`<>][^\s\"'$;|&()`<>]*)?)+)",
        text,
    )


def make_recipe(text, target):
    lines = text.splitlines()
    start = next(
        i for i, line in enumerate(lines) if re.match(r"^" + re.escape(target) + r":(?:\s|$)", line)
    )
    out = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        out.append(line.strip())
    return out


def make_deps(text, target):
    for line in text.splitlines():
        match = re.match(r"^" + re.escape(target) + r":(.*)$", line)
        if match:
            return match.group(1)
    raise AssertionError(f"no {target} target")


def documented_rules(text):
    start = text.index("<!-- ty-rules:start -->")
    end = text.index("<!-- ty-rules:end -->")
    found = {}
    for line in text[start:end].splitlines():
        match = re.match(r"^\|\s*`([^`]+)`\s*\|\s*(\w+)\s*\|", line)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def pyproject_rules():
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as handle:
        return tomllib.load(handle)["tool"]["ty"]["rules"]


class CheckCommandAgreement(unittest.TestCase):
    def test_make_typecheck_and_pre_push_run_the_same_command(self):
        make_command = check_commands("\n".join(make_recipe(read("Makefile"), "typecheck")))
        hook_command = check_commands(read(".githooks/pre-push"))
        self.assertEqual(len(make_command), 1)
        self.assertEqual(len(hook_command), 1)
        self.assertEqual(make_command, hook_command)

    def test_no_ty_version_flag_outside_the_lockfile(self):
        self.assertNotIn("--ty-version", read("Makefile"))
        self.assertNotIn("--ty-version", read(".githooks/pre-push"))

    def test_make_check_verifies_the_lockfile(self):
        makefile = read("Makefile")
        self.assertIn("lockcheck", make_deps(makefile, "check"))
        self.assertIn("uv lock --check", make_recipe(makefile, "lockcheck"))


class TyRulesAgreement(unittest.TestCase):
    def test_pyproject_declares_exactly_the_documented_rules(self):
        self.assertEqual(pyproject_rules(), documented_rules(read("CONTRIBUTING.md")))

    def test_documented_levels_are_ty_severities(self):
        for rule, level in documented_rules(read("CONTRIBUTING.md")).items():
            self.assertIn(level, LEVELS, rule)

    def test_locked_ty_matches_the_dev_pin(self):
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as handle:
            deps = tomllib.load(handle)["dependency-groups"]["dev"]
        pin = next(d for d in deps if d == "ty" or d.startswith("ty=="))
        self.assertTrue(pin.startswith("ty=="), pin)
        with open(os.path.join(ROOT, "uv.lock"), "rb") as handle:
            locked = next(
                p["version"] for p in tomllib.load(handle)["package"] if p["name"] == "ty"
            )
        self.assertEqual(pin, f"ty=={locked}")


if __name__ == "__main__":
    unittest.main()
