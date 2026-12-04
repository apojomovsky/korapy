"""The ruff check configuration: enabled families, seam bans, and proofs.

Ticket 1173 runs ``ruff check`` from ``make lint`` with a measured rule
set. ``[tool.ruff.lint]`` selects the families with the fewest findings
(``C4``, ``TID``); ``[tool.ruff.lint.flake8-tidy-imports]`` bans
the outside-world modules, and ``per-file-ignores`` names every seam.
The larger families stay off until their own follow-up tickets land.

These tests pin the configuration: the select set, the banned-api
table, the exemption set against the layering test's ``SEAMS``, and
the live behavior on fixture files through the locked ruff binary.
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import tomllib
import unittest

from tests.test_layering import SEAMS, banned_api_hits

REPO = pathlib.Path(__file__).resolve().parents[1]
PYPROJECT = REPO / "pyproject.toml"
SRC = REPO / "src"
SCRIPTS = REPO / "scripts"

#: The measured families this ticket enables: zero-finding TID plus
#: the one family with 30 or fewer findings, fixed in the same PR.
#: Every other family stays off until its own follow-up ticket lands.
SELECTED = frozenset({"C4", "TID"})

#: The banned outside-world modules, with the ticket's wording.
BANNED = frozenset({"subprocess", "socket", "urllib.request", "http.client", "shutil.rmtree"})


def read_pyproject():
    """The parsed ``pyproject.toml``."""
    with open(PYPROJECT, "rb") as handle:
        return tomllib.load(handle)


def read_lint_config():
    """The ``[tool.ruff.lint]`` table."""
    return read_pyproject()["tool"]["ruff"]["lint"]


def read_banned_api():
    """The ``banned-api`` table: dotted name to ``{\"msg\": ...}``."""
    return read_pyproject()["tool"]["ruff"]["lint"]["flake8-tidy-imports"]["banned-api"]


def read_per_file_ignores():
    """The ``per-file-ignores`` table: pattern to ignored rules."""
    return read_pyproject()["tool"]["ruff"]["lint"].get("per-file-ignores", {})


class SelectTest(unittest.TestCase):
    def test_select_is_the_measured_set(self):
        self.assertEqual(set(read_lint_config().get("select", [])), SELECTED)

    def test_no_unmeasured_family_is_selected(self):
        for family in ("F", "B", "UP", "SIM", "S", "T20", "PERF", "RUF"):
            self.assertNotIn(
                family,
                read_lint_config().get("select", []),
                f"{family} stays off until its follow-up lands",
            )


class BannedApiTest(unittest.TestCase):
    def test_banned_api_is_the_ticket_list(self):
        self.assertEqual(set(read_banned_api()), BANNED)

    def test_every_ban_names_its_reason(self):
        for name, entry in read_banned_api().items():
            self.assertTrue(
                isinstance(entry, dict) and entry.get("msg", "").strip(),
                f"banned-api {name} carries no message",
            )


class SeamAgreementTest(unittest.TestCase):
    def test_exemptions_equal_the_layering_seams(self):
        ignores = read_per_file_ignores()
        explicit = {path for path, rules in ignores.items() if "TID251" in rules}
        explicit -= {"tests/**"}
        self.assertEqual(
            explicit,
            set(SEAMS),
            "the lint exemptions must equal the layering SEAMS (one fact, one place):\n"
            f"only in config: {sorted(explicit - set(SEAMS))}\n"
            f"only in SEAMS: {sorted(set(SEAMS) - explicit)}",
        )

    def test_tests_stay_exempt_as_the_fakes_side(self):
        ignores = read_per_file_ignores()
        self.assertEqual(ignores.get("tests/**"), ["TID251"])

    def test_every_seam_exists(self):
        missing = [path for path in SEAMS if not (REPO / path).is_file()]
        self.assertEqual(missing, [], f"seam exemptions with no file: {missing}")

    def test_every_seam_needs_its_exemption(self):
        banned = read_banned_api()
        stale = []
        for path in sorted(SEAMS):
            source = (REPO / path).read_text(encoding="utf-8")
            if not banned_api_hits(source, banned):
                stale.append(path)
        self.assertEqual(stale, [], f"exempted files with no banned use: {stale}")

    def test_every_banned_use_has_an_exemption(self):
        banned = read_banned_api()
        missing = []
        for base in (SRC, SCRIPTS):
            for path in sorted(base.rglob("*.py")):
                rel = str(path.relative_to(REPO))
                if rel in SEAMS:
                    continue
                hits = banned_api_hits(path.read_text(encoding="utf-8"), banned)
                if hits:
                    missing.append(f"{rel}: {hits[0][1]}")
        self.assertEqual(missing, [], f"banned uses with no seam exemption: {missing}")


def locked_ruff():
    """The locked ruff binary, beside the running interpreter.

    The suite runs through ``uv run --locked``, so the interpreter's
    directory is the locked environment: resolving ruff there checks
    the binary ``make lint`` uses, never whatever ``ruff`` names on
    PATH. A missing binary fails naming the fix.
    """
    ruff = pathlib.Path(sys.executable).parent / "ruff"
    if not (ruff.is_file() and os.access(ruff, os.X_OK)):
        raise AssertionError(f"no ruff beside {sys.executable} (run: make bootstrap)")
    return str(ruff)


def run_ruff(*args):
    """``ruff check`` with the repo configuration, never cached."""
    proc = subprocess.run(
        [locked_ruff(), "check", "--no-cache", "--config", str(PYPROJECT), *args],
        capture_output=True,
        text=True,
        cwd=str(REPO),
    )
    return proc


class RuffBehaviorTest(unittest.TestCase):
    def test_a_forbidden_import_fails_on_a_fixture(self):
        with tempfile.TemporaryDirectory(prefix="korapy-lint-") as tmp:
            fixture = pathlib.Path(tmp) / "probe.py"
            fixture.write_text("import subprocess\n", encoding="utf-8")
            proc = run_ruff("--select", "TID251", str(fixture))
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("TID251", proc.stdout)

    def test_a_seam_file_passes(self):
        proc = run_ruff("--select", "TID251", "src/korapy/units.py")
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_a_justified_ignore_passes(self):
        with tempfile.TemporaryDirectory(prefix="korapy-lint-") as tmp:
            fixture = pathlib.Path(tmp) / "probe.py"
            fixture.write_text(
                "import subprocess  # noqa: TID251 - the seam owns this call\n",
                encoding="utf-8",
            )
            proc = run_ruff("--select", "TID251", str(fixture))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_tree_is_clean_for_the_enabled_ban_and_comprehension_rules(self):
        proc = run_ruff("--select", "TID251,C4", "src", "scripts", "tests")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_checker_is_the_locked_one(self):
        proc = subprocess.run([locked_ruff(), "--version"], capture_output=True, text=True)
        self.assertEqual(proc.stdout.strip(), f"ruff {locked_pin()}")

    def test_the_checker_resolves_beside_the_running_interpreter(self):
        self.assertEqual(
            pathlib.Path(locked_ruff()).parent,
            pathlib.Path(sys.executable).parent,
            "locked ruff comes from the locked environment, never from PATH",
        )


def locked_pin():
    """The pinned ruff version from the dev dependencies."""
    groups = read_pyproject().get("dependency-groups", {})
    for spec in groups.get("dev", []):
        name, _, version = spec.partition("==")
        if name.strip() == "ruff":
            return version.strip()
    raise AssertionError("no pinned ruff in [dependency-groups] dev")


def locked_version():
    """The ruff version the lockfile pins."""
    with open(REPO / "uv.lock", "rb") as handle:
        lock = tomllib.load(handle)
    for package in lock.get("package", []):
        if package.get("name") == "ruff":
            return package.get("version")
    raise AssertionError("no ruff in uv.lock (run: uv lock)")


class PinTest(unittest.TestCase):
    def test_the_dev_pin_matches_the_lockfile(self):
        self.assertEqual(
            locked_pin(),
            locked_version(),
            "pyproject and uv.lock disagree on ruff (run: uv lock)",
        )


if __name__ == "__main__":
    unittest.main()
