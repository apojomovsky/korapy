"""The check-matrix stamp: a green `make check` proves the tree once.

The stamp is one line under the cache dir, `<tree> <pythons...> <epoch>`,
written by the matrix after every leg passes. `pre-pr-check --test`
reuses it for the identical tree and interpreter set instead of running
the suite again. `stamp_status` is the pure core: the file text, the
tree hash and the clock all arrive as arguments, so no test runs the
suite or touches git.
"""

import os
import re
import unittest
from pathlib import Path

from korapy import checkstamp

TREE = "9" * 40
OTHER_TREE = "8" * 40
PYTHONS = ["3.11", "3.14"]
NOW = 1_800_000_000


def status(text, *, tree=TREE, pythons=PYTHONS, now=NOW):
    return checkstamp.stamp_status(text, tree=tree, pythons=pythons, now=now)


def fresh_text(tree=TREE, pythons=PYTHONS, now=NOW):
    return checkstamp.format_stamp(tree, pythons, now)


class Status(unittest.TestCase):
    def test_a_fresh_stamp_for_the_same_tree_reuses_the_proof(self):
        self.assertEqual(status(fresh_text()), "fresh")

    def test_a_missing_stamp_runs_the_suite(self):
        self.assertEqual(status(""), "missing")
        self.assertEqual(status(None), "missing")
        self.assertEqual(status("   \n"), "missing")

    def test_a_stale_stamp_runs_the_suite(self):
        old = NOW - checkstamp.STAMP_MAX_AGE_S - 1
        self.assertEqual(status(fresh_text(now=old)), "stale")

    def test_a_stamp_at_the_age_limit_still_counts(self):
        edge = NOW - checkstamp.STAMP_MAX_AGE_S
        self.assertEqual(status(fresh_text(now=edge)), "fresh")

    def test_a_stamp_from_the_future_runs_the_suite(self):
        self.assertEqual(status(fresh_text(now=NOW + 60)), "stale")

    def test_a_different_tree_runs_the_suite(self):
        self.assertEqual(status(fresh_text(tree=OTHER_TREE)), "different-tree")

    def test_an_unresolvable_tree_never_reuses(self):
        self.assertEqual(status(fresh_text(), tree=""), "different-tree")

    def test_different_interpreters_run_the_suite(self):
        self.assertEqual(status(fresh_text(pythons=["3.11"])), "different-pythons")
        self.assertEqual(status(fresh_text(), pythons=["3.11"]), "different-pythons")

    def test_interpreter_order_does_not_matter(self):
        self.assertEqual(status(fresh_text(pythons=["3.14", "3.11"])), "fresh")

    def test_no_expected_interpreters_never_reuses(self):
        self.assertEqual(status(fresh_text(), pythons=None), "different-pythons")

    def test_a_corrupt_stamp_runs_the_suite(self):
        for text in ("only-a-tree", f"{TREE} 3.11 not-an-epoch\n"):
            with self.subTest(text=text):
                self.assertEqual(status(text), "corrupt")


class OneProof(unittest.TestCase):
    """One proof per tree: every later stage reads the same stamp file.

    Each tree keeps its own file, so agents on other trees never evict
    it. The stamp records the interpreter set that ran; a reader
    needing a subset reuses a superset's proof, so the pinned local
    run, the matrix, the takeoff ritual and the push gate all read one
    file per tree. A subset proof never covers a superset need, and a
    hook-shaped line is corrupt, never proof.
    """

    def covers(self, text, *, required=("3.14",)):
        return checkstamp.stamp_covers(text, TREE, required, NOW)

    def test_a_pinned_stamp_covers_the_pinned_need(self):
        self.assertTrue(self.covers(fresh_text(pythons=["3.14"])))

    def test_a_matrix_stamp_covers_the_pinned_need(self):
        self.assertTrue(self.covers(fresh_text()))

    def test_a_pinned_stamp_never_covers_the_matrix_need(self):
        text = fresh_text(pythons=["3.14"])
        self.assertFalse(checkstamp.stamp_covers(text, TREE, ["3.11", "3.14"], NOW))

    def test_a_missing_stamp_covers_nothing(self):
        self.assertFalse(self.covers(""))
        self.assertFalse(self.covers(None))

    def test_a_hook_shaped_line_is_corrupt_never_proof(self):
        digest = "d" * 40
        self.assertFalse(self.covers(f"{TREE} {digest}\n"))

    def test_a_stale_stamp_covers_nothing(self):
        old = NOW - checkstamp.STAMP_MAX_AGE_S - 1
        self.assertFalse(self.covers(fresh_text(now=old)))

    def test_a_foreign_tree_covers_nothing(self):
        self.assertFalse(self.covers(fresh_text(tree=OTHER_TREE)))

    def test_no_required_interpreters_covers_nothing(self):
        self.assertFalse(checkstamp.stamp_covers(fresh_text(), TREE, None, NOW))
        self.assertFalse(checkstamp.stamp_covers(fresh_text(), TREE, [], NOW))


def matrix_section():
    lines = (
        (Path(__file__).resolve().parent.parent / "Makefile")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    start = next(i for i, line in enumerate(lines) if line.startswith("test-matrix:"))
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i] and not lines[i].startswith((" ", "\t"))
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


class MatrixIsolation(unittest.TestCase):
    """Two concurrent `make check` runs must not share leg status."""

    def test_each_run_gets_a_private_log_dir(self):
        self.assertIn("mktemp -d", matrix_section())

    def test_no_shared_status_file_is_cleared_or_reused(self):
        self.assertNotIn("rm -f", matrix_section())

    def test_the_stamped_tree_is_taken_before_the_legs_start(self):
        section = matrix_section()
        first_tree = section.index("rev-parse")
        self.assertLess(first_tree, section.index("wait"))
        self.assertIn("tree_before", section)

    def test_a_tree_changed_mid_run_gets_no_stamp(self):
        section = matrix_section()
        self.assertIn("tree_after", section)
        self.assertLess(section.index("tree_after"), section.index(checkstamp.STAMP_NAME))


def pinned_section():
    lines = (
        (Path(__file__).resolve().parent.parent / "Makefile")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    start = next(i for i, line in enumerate(lines) if line.startswith("test-pinned:"))
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i] and not lines[i].startswith((" ", "\t"))
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


class MatrixFailureReport(unittest.TestCase):
    """A failed matrix leg prints its log tail, so the job names the test.

    Each leg runs in the background with stdout captured per Python; the
    recipe used to print only the log path on failure, which names no
    test on a CI runner where that path means nothing. The tail keeps
    the unittest failure summary while a full log would flood or
    truncate the job output; the full log survives as a CI artifact.
    """

    def test_a_failed_leg_prints_the_log_tail(self):
        self.assertIn('tail -n 80 "$$logdir/python-$$v.log"', matrix_section())

    def test_a_failed_leg_never_dumps_the_whole_log(self):
        self.assertNotIn('cat "$$logdir/python-$$v.log"', matrix_section())

    def test_a_leg_missing_its_log_stays_quiet(self):
        self.assertIn("2>/dev/null || true", matrix_section())

    def test_the_failure_branch_keeps_naming_which_python_failed(self):
        self.assertIn("Python $$v failed", matrix_section())


class PinnedFailureReport(unittest.TestCase):
    """The pinned run has the same duty: a failure prints the log tail."""

    def test_a_failed_pinned_run_prints_the_log_tail(self):
        self.assertIn('tail -n 80 "$$logdir/python-pinned.log"', pinned_section())

    def test_a_failed_pinned_run_never_dumps_the_whole_log(self):
        self.assertNotIn('cat "$$logdir/python-pinned.log"', pinned_section())

    def test_a_pinned_run_missing_its_log_stays_quiet(self):
        self.assertIn("2>/dev/null || true", pinned_section())


def ci_text():
    return (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8"
    )


class FailedLegArtifact(unittest.TestCase):
    """A red leg keeps its full log as a short-lived CI artifact.

    The job output carries only the tail, so the per-leg logs the
    matrix keeps on the runner are staged into the workspace and
    uploaded when the job fails. The retention stays short: the logs
    are debugging scratch, and the suite runs against fakes, so they
    carry no secrets worth keeping.
    """

    def test_the_workflow_uploads_check_logs_on_failure(self):
        text = ci_text()
        self.assertIn("actions/upload-artifact", text)
        self.assertIn("if: failure()", text)
        self.assertIn("check-logs", text)

    def test_the_artifact_keeps_a_short_retention(self):
        match = re.search(r"retention-days:\s*(\d+)", ci_text())
        self.assertIsNotNone(match)
        assert match is not None
        self.assertLessEqual(int(match.group(1)), 30)

    def test_a_missing_log_dir_uploads_nothing_loud(self):
        self.assertIn("if-no-files-found: ignore", ci_text())


class PinnedIsolation(unittest.TestCase):
    """The pinned proof run is isolated the same way the matrix run is."""

    def test_the_pinned_run_gets_a_private_log_dir(self):
        self.assertIn("mktemp -d", pinned_section())

    def test_the_pinned_run_stamps_the_pinned_interpreter(self):
        self.assertIn("$(PINNED)", pinned_section())

    def test_a_tree_changed_mid_run_gets_no_stamp(self):
        section = pinned_section()
        self.assertIn("tree_after", section)
        self.assertLess(section.index("tree_after"), section.index(checkstamp.STAMP_NAME))

    def test_the_pinned_run_only_stamps_a_clean_tree(self):
        self.assertIn("git status --porcelain", pinned_section())

    def test_the_pinned_run_takes_a_lane_slot(self):
        self.assertIn("$(LANE_TESTS)", pinned_section())


class TreeHashAgreement(unittest.TestCase):
    """Every `HEAD^{tree}` resolver must spell the same invocation."""

    def test_all_three_resolvers_name_the_same_tree(self):
        root = Path(__file__).resolve().parent.parent
        holders = [
            root / "Makefile",
            root / "scripts" / "pre_pr_check.py",
            root / "src" / "korapy" / "push.py",
        ]
        for holder in holders:
            with self.subTest(holder=holder.name):
                text = holder.read_text(encoding="utf-8")
                self.assertIn("rev-parse", text)
                self.assertIn("HEAD^{tree}", text)


class SuiteCommandAgreement(unittest.TestCase):
    """Takeoff runs the same suite the Makefile defines, in one spelling."""

    def test_takeoff_names_the_makefile_unittest(self):
        import importlib.util

        script = Path(__file__).resolve().parent.parent / "scripts" / "pre_pr_check.py"
        spec = importlib.util.spec_from_file_location("pre_pr_check_unittest", script)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        makefile = (Path(__file__).resolve().parent.parent / "Makefile").read_text(encoding="utf-8")
        definition = next(line for line in makefile.splitlines() if line.startswith("UNITTEST = "))
        self.assertEqual(definition.removeprefix("UNITTEST = ").split(), list(module.SUITE_ARGV))


class MatrixPythonsAgreement(unittest.TestCase):
    """The proof check covers the interpreters the matrix stamps.

    The Makefile owns `PYTHONS`; `checkstamp.MATRIX_PYTHONS` repeats it
    for the gates that cannot query make at gate time. The two must
    agree, or a matrix proof would read as foreign interpreters.
    """

    def test_the_matrix_pythons_match_the_makefile(self):
        makefile = Path(__file__).resolve().parent.parent / "Makefile"
        definition = next(
            line
            for line in makefile.read_text(encoding="utf-8").splitlines()
            if line.startswith("PYTHONS ")
        )
        self.assertEqual(
            definition.removeprefix("PYTHONS ?= ").split(), list(checkstamp.MATRIX_PYTHONS)
        )


class PinnedPythonAgreement(unittest.TestCase):
    """The local gates need the pinned interpreter `make check` stamps.

    `.python-version` owns it; `checkstamp.LOCAL_PYTHONS` repeats it
    for the pre-push hook and the takeoff ritual, which cannot query
    make at gate time. The two must agree, or a pinned proof would
    read as foreign interpreters.
    """

    def test_the_pinned_python_matches_the_version_file(self):
        root = Path(__file__).resolve().parent.parent
        pinned = (root / ".python-version").read_text(encoding="utf-8").split()
        self.assertEqual(pinned, list(checkstamp.LOCAL_PYTHONS))

    def test_the_makefile_derives_its_pinned_proof_from_the_version_file(self):
        makefile = Path(__file__).resolve().parent.parent / "Makefile"
        self.assertIn(".python-version", makefile.read_text(encoding="utf-8"))


class StampPath(unittest.TestCase):
    def test_each_tree_keeps_its_own_stamp_file(self):
        env = {"KORAPY_CACHE": "/tmp/cache-for-a-stamp-test"}
        self.assertEqual(
            checkstamp.stamp_path(TREE, env),
            os.path.join("/tmp/cache-for-a-stamp-test", f"{checkstamp.STAMP_NAME}-{TREE}"),
        )
        self.assertNotEqual(
            checkstamp.stamp_path(TREE, env), checkstamp.stamp_path(OTHER_TREE, env)
        )

    def test_a_foreign_tree_proof_never_reads_as_this_tree(self):
        # Two agents on different trees write side by side: neither
        # evicts the other, and each tree reads only its own file.
        seen = {}

        def read(path):
            if path not in seen:
                raise OSError("no stamp")
            return seen[path]

        env = {"KORAPY_CACHE": "/tmp/cache-for-a-stamp-test"}
        seen[checkstamp.stamp_path(OTHER_TREE, env)] = fresh_text(tree=OTHER_TREE)
        self.assertEqual(checkstamp.read_stamp(TREE, env, read), "")
        seen[checkstamp.stamp_path(TREE, env)] = fresh_text()
        self.assertTrue(
            checkstamp.stamp_covers(checkstamp.read_stamp(TREE, env, read), TREE, PYTHONS, NOW)
        )

    def test_the_makefile_writes_the_same_stamp_name(self):
        makefile = Path(__file__).resolve().parent.parent / "Makefile"
        self.assertIn(checkstamp.STAMP_NAME, makefile.read_text(encoding="utf-8"))

    def test_the_makefile_stamps_the_pinned_line_in_order(self):
        makefile = (Path(__file__).resolve().parent.parent / "Makefile").read_text(encoding="utf-8")
        self.assertRegex(
            makefile,
            r"printf '%s %s %s\\n' \"\$\$tree_before\" \"\$\(PINNED\)\" \"\$\$now\" "
            r">\"\$\$cache/korapy-check-stamp-\$\$tree_before\"",
        )

    def test_the_makefile_stamps_the_matrix_line_in_order(self):
        makefile = (Path(__file__).resolve().parent.parent / "Makefile").read_text(encoding="utf-8")
        self.assertRegex(
            makefile,
            r"printf '%s %s %s\\n' \"\$\$tree_before\" \"\$\(PYTHONS\)\" \"\$\$now\" "
            r">\"\$\$cache/korapy-check-stamp-\$\$tree_before\"",
        )

    def test_the_stamp_line_parses_as_tree_pythons_epoch(self):
        self.assertEqual(
            checkstamp.parse_stamp(checkstamp.format_stamp(TREE, PYTHONS, NOW)),
            (TREE, sorted(PYTHONS), NOW),
        )

    def test_the_makefile_keeps_a_busy_lane_distinct(self):
        makefile = (Path(__file__).resolve().parent.parent / "Makefile").read_text(encoding="utf-8")
        self.assertRegex(
            makefile,
            r'"\$\$code" = "75"[^\n]*test-pinned: test lane busy[^\n]*exit 75',
        )
        self.assertRegex(
            makefile,
            r'"\$\$code" = "75"[^\n]*test-matrix: Python \$\$v lane busy[^\n]*busy=1',
        )
        self.assertRegex(
            makefile,
            r"\$\$busy != 0[^\n]*test-matrix: test lane busy[^\n]*exit 75",
        )

    def test_the_makefile_passes_the_pinned_python_to_pre_pr_check(self):
        makefile = Path(__file__).resolve().parent.parent / "Makefile"
        self.assertIn('--pythons "$(PINNED)"', makefile.read_text(encoding="utf-8"))

    def test_the_makefile_only_stamps_a_clean_tree(self):
        makefile = Path(__file__).resolve().parent.parent / "Makefile"
        self.assertIn("git status --porcelain", makefile.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
