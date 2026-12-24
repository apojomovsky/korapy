"""Tests for korapy.mergesetup: the clone's merge-driver setup.

Pure checks run over fakes at every seam. Merge behavior runs in real
temp git repos (local only, no network, no real clones, no gh): an
additive edit on both sides of a Python file merges cleanly with the
driver and conflicts without it, a union-merged file keeps both sides,
and the setup step is idempotent. The repos isolate the global and
system git configs, so the host's own driver registration never leaks
into the without-driver half of the proof.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from korapy import mergesetup
from korapy.gitenv import clean_env


def proc(stdout="", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def full_setup(**overrides):
    fields = {
        "driver_value": mergesetup.DRIVER_COMMAND,
        "available": True,
        "rerere_enabled": "true",
        "rerere_autoupdate": "true",
        "conflict_style": "zdiff3",
        "attributes_text": "\n".join(mergesetup.ATTRIBUTE_LINES) + "\n",
    }
    fields.update(overrides)
    return mergesetup.MergeSetup(**fields)


class PureCheck(unittest.TestCase):
    def test_a_complete_setup_reads_ok(self):
        row = mergesetup.check_row(full_setup())
        self.assertEqual((row.name, row.status), ("merge-setup", "ok"))
        self.assertEqual(row.fix, "")

    def test_each_gap_warns_and_names_make_setup_hooks(self):
        cases = [
            ({"driver_value": None}, "driver is not registered"),
            ({"driver_value": "other"}, "not the expected command"),
            ({"available": False}, "not on PATH"),
            ({"rerere_enabled": None}, "rerere.enabled"),
            ({"rerere_autoupdate": "false"}, "rerere.autoupdate"),
            ({"conflict_style": "merge"}, "conflictstyle"),
            ({"attributes_text": "*.py merge=mergiraf\n"}, "routing line"),
            ({"attributes_text": None}, "unreadable"),
        ]
        for override, hint in cases:
            with self.subTest(override=override):
                row = mergesetup.check_row(full_setup(**override))
                self.assertEqual(row.status, "warn")
                self.assertIn(hint, row.detail)
                self.assertIn("make setup-hooks", row.fix)

    def test_a_missing_routing_line_names_the_restore(self):
        text = "\n".join(mergesetup.ATTRIBUTE_LINES[:-1]) + "\n"
        row = mergesetup.check_row(full_setup(attributes_text=text))
        self.assertEqual(row.status, "warn")
        self.assertIn(".gitattributes", row.fix)

    def test_an_unreadable_attributes_file_names_the_restore(self):
        row = mergesetup.check_row(full_setup(attributes_text=None))
        self.assertEqual(row.status, "warn")
        self.assertIn("git checkout -- :/.gitattributes", row.fix)

    def test_comments_and_blanks_do_not_count_as_routes(self):
        text = "# a comment\n\n" + "\n".join(mergesetup.ATTRIBUTE_LINES) + "\n"
        self.assertEqual(mergesetup.missing_routes(text), ())

    def test_problems_are_empty_when_everything_is_active(self):
        self.assertEqual(mergesetup.problems(full_setup()), ())


class MisorderedRoutes(unittest.TestCase):
    def swapped_text(self):
        lines = list(mergesetup.ATTRIBUTE_LINES)
        md = lines.index("*.md merge=mergiraf")
        union = lines.index("docs/README.md merge=union")
        lines[md], lines[union] = lines[union], lines[md]
        return "\n".join(lines) + "\n"

    def test_ordered_lines_report_no_misorder(self):
        text = "\n".join(mergesetup.ATTRIBUTE_LINES) + "\n"
        self.assertEqual(mergesetup.misordered_routes(text), ())

    def test_a_union_line_above_the_md_routing_reports_both_lines(self):
        self.assertEqual(
            mergesetup.misordered_routes(self.swapped_text()),
            ("*.md merge=mergiraf", "docs/README.md merge=union"),
        )

    def test_missing_lines_are_not_misordered(self):
        self.assertEqual(mergesetup.misordered_routes(None), ())
        self.assertEqual(mergesetup.misordered_routes("*.py merge=mergiraf\n"), ())

    def test_a_swapped_union_line_warns_about_order_not_absence(self):
        text = self.swapped_text()
        self.assertEqual(mergesetup.missing_routes(text), ())
        row = mergesetup.check_row(full_setup(attributes_text=text))
        self.assertEqual(row.status, "warn")
        self.assertIn("out of order", row.detail)
        self.assertIn(".gitattributes", row.fix)
        self.assertIn("make setup-hooks", row.fix)


class Load(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write_attributes(self, text):
        with open(os.path.join(self.tmp.name, ".gitattributes"), "w", encoding="utf-8") as handle:
            handle.write(text)

    def fake_git(self, values):
        def git(args, cwd):
            if args == ["rev-parse", "--show-toplevel"]:
                return proc(self.tmp.name + "\n")
            if args[:3] == ["config", "--local", "--get"]:
                return proc((values.get(args[3], "") + "\n") if args[3] in values else "")
            raise AssertionError(f"unexpected git call: {args}")

        return git

    def test_outside_a_clone_reads_as_no_reading(self):
        git = lambda args, cwd: proc("", 1)  # noqa: E731 - one-line test fake
        self.assertIsNone(mergesetup.load(git, self.tmp.name, available_fn=lambda: True))

    def test_a_rev_parse_failure_with_clone_markers_warns_instead_of_vanishing(self):
        self.write_attributes("*.py merge=mergiraf\n")
        git = lambda args, cwd: proc("", 1)  # noqa: E731 - one-line test fake
        setup = mergesetup.load(git, self.tmp.name, available_fn=lambda: True)
        assert setup is not None
        self.assertIsNone(setup.driver_value)
        row = mergesetup.check_row(setup)
        self.assertEqual(row.status, "warn")
        self.assertIn("unreadable", row.detail)

    def test_values_flow_through_to_the_reading(self):
        self.write_attributes("*.py merge=mergiraf\n")
        values = {
            "merge.mergiraf.driver": mergesetup.DRIVER_COMMAND,
            "rerere.enabled": "true",
            "rerere.autoupdate": "true",
            "merge.conflictstyle": "zdiff3",
        }
        setup = mergesetup.load(self.fake_git(values), self.tmp.name, available_fn=lambda: False)
        assert setup is not None
        self.assertEqual(setup.driver_value, mergesetup.DRIVER_COMMAND)
        self.assertFalse(setup.available)
        self.assertEqual(mergesetup.check_row(setup).status, "warn")

    def test_a_missing_attributes_file_reads_as_unreadable(self):
        setup = mergesetup.load(self.fake_git({}), self.tmp.name, available_fn=lambda: True)
        assert setup is not None
        self.assertIsNone(setup.attributes_text)
        self.assertIn("unreadable", mergesetup.check_row(setup).detail)


@unittest.skipUnless(shutil.which("git"), "git not on PATH")
class RealGitRepo(unittest.TestCase):
    """A real temp git repo with the host configs isolated out."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.mkdir(self.repo)
        empty = os.path.join(self.tmp.name, "empty-config")
        open(empty, "w", encoding="utf-8").close()
        self.env = clean_env()
        self.env["GIT_CONFIG_GLOBAL"] = empty
        self.env["GIT_CONFIG_SYSTEM"] = empty
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.name", "suite")
        self.git("config", "user.email", "suite@korapy.invalid")

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env=self.env,
        )

    def commit(self, message):
        proc = self.git("commit", "-q", "-m", message)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def write(self, rel, text):
        full = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(text)
        self.git("add", "-A")

    def base_rename_edit_scenario(self):
        """One side renames a function, the other edits its body."""
        self.write(".gitattributes", "*.py merge=mergiraf\n")
        self.write(
            "mod.py",
            "def a():\n    return 1\n\n\ndef b():\n    return 2\n",
        )
        self.commit("base")
        self.git("checkout", "-qb", "side1")
        self.write(
            "mod.py",
            "def a():\n    return 1\n\n\ndef beta():\n    return 2\n",
        )
        self.commit("rename b to beta")
        self.git("checkout", "-q", "master")
        self.git("checkout", "-qb", "side2")
        self.write(
            "mod.py",
            "def a():\n    return 1\n\n\ndef b():\n    return 20\n",
        )
        self.commit("edit b body")
        self.git("checkout", "-q", "side1")

    def test_an_additive_edit_conflicts_without_the_driver(self):
        self.base_rename_edit_scenario()
        proc = self.git("merge", "side2")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CONFLICT", proc.stdout + proc.stderr)

    @unittest.skipUnless(shutil.which("mergiraf"), "mergiraf not on PATH")
    def test_an_additive_edit_merges_cleanly_with_the_driver(self):
        self.base_rename_edit_scenario()
        for key, value in mergesetup.DRIVER_SETTINGS:
            self.assertEqual(self.git("config", key, value).returncode, 0)
        proc = self.git("merge", "side2")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        with open(os.path.join(self.repo, "mod.py"), encoding="utf-8") as handle:
            self.assertEqual(
                handle.read(), "def a():\n    return 1\n\n\ndef beta():\n    return 20\n"
            )

    def test_a_union_file_keeps_both_sides(self):
        self.write(
            ".gitattributes",
            "docs/README.md merge=union\n",
        )
        self.write(
            "docs/README.md",
            "# Docs\n\n| Doc | What |\n| --- | --- |\n| [`00-a.md`](00-a.md) | alpha |\n",
        )
        self.commit("base")
        self.git("checkout", "-qb", "side1")
        self.write(
            "docs/README.md",
            "# Docs\n\n| Doc | What |\n| --- | --- |\n| [`00-a.md`](00-a.md) | alpha |\n"
            "| [`01-b.md`](01-b.md) | beta |\n",
        )
        self.commit("add b row")
        self.git("checkout", "-q", "master")
        self.git("checkout", "-qb", "side2")
        self.write(
            "docs/README.md",
            "# Docs\n\n| Doc | What |\n| --- | --- |\n| [`00-a.md`](00-a.md) | alpha |\n"
            "| [`02-c.md`](02-c.md) | gamma |\n",
        )
        self.commit("add c row")
        self.git("checkout", "-q", "side1")
        proc = self.git("merge", "side2")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        with open(os.path.join(self.repo, "docs/README.md"), encoding="utf-8") as handle:
            merged = handle.read()
        self.assertIn("01-b.md", merged)
        self.assertIn("02-c.md", merged)

    def config_list(self):
        proc = self.git("config", "--list")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def check_setup(self, available):
        before = self.config_list()
        root, written, skipped = mergesetup.setup_repo(
            self.repo, git=self.fake_git(), available_fn=lambda: available
        )
        self.assertEqual(root, self.repo)
        self.assertEqual(skipped, not available)
        after_first = self.config_list()
        mergesetup.setup_repo(self.repo, git=self.fake_git(), available_fn=lambda: available)
        self.assertEqual(self.config_list(), after_first)
        self.assertNotEqual(before, after_first)
        for key, value in mergesetup.ALWAYS_SETTINGS:
            self.assertIn(f"{key}={value}", after_first)
        if available:
            for key, value in mergesetup.DRIVER_SETTINGS:
                self.assertIn(f"{key}={value}", after_first)
        else:
            for key, _ in mergesetup.DRIVER_SETTINGS:
                self.assertNotIn(key, after_first)
        self.assertEqual(len(written), len(mergesetup.ALWAYS_SETTINGS) + (2 if available else 0))

    def test_the_setup_is_idempotent(self):
        self.check_setup(True)

    def test_the_setup_skips_the_driver_when_unavailable(self):
        self.check_setup(False)

    def fake_git(self):
        def git(args, cwd):
            return subprocess.run(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                env=self.env,
            )

        return git

    def test_the_setup_outside_a_clone_reports(self):
        with self.assertRaises(mergesetup.SetupError):
            mergesetup.setup_repo(self.tmp.name, git=self.fake_git(), available_fn=lambda: True)

    def test_an_undecodable_clone_path_is_refused(self):
        calls = []

        def git(args, cwd):
            calls.append(args[0])
            return subprocess.CompletedProcess(args, 0, "/w/caf\ufffd\n", "")

        with self.assertRaisesRegex(mergesetup.SetupError, "not valid UTF-8"):
            mergesetup.setup_repo("/w", git=git, available_fn=lambda: True)
        self.assertEqual(calls, ["rev-parse"])

    def test_the_setup_shares_config_across_worktrees(self):
        self.assertEqual(self.git("commit", "-q", "--allow-empty", "-m", "base").returncode, 0)
        proc = self.git("worktree", "add", "--detach", "wt")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        wt = os.path.join(self.repo, "wt")
        root, _, skipped = mergesetup.setup_repo(wt, git=self.fake_git(), available_fn=lambda: True)
        self.assertEqual(root, wt)
        self.assertFalse(skipped)
        listed = self.config_list()
        self.assertIn("rerere.enabled=true", listed)
        self.assertIn(f"merge.mergiraf.driver={mergesetup.DRIVER_COMMAND}", listed)


class Main(unittest.TestCase):
    def test_an_argument_is_a_usage_error(self):
        with mock.patch("sys.stderr"):
            self.assertEqual(mergesetup.main(["--help"]), 4)

    def test_a_setup_error_exits_4(self):
        with (
            mock.patch.object(mergesetup, "setup_repo", side_effect=mergesetup.SetupError("nope")),
            mock.patch("sys.stderr"),
            mock.patch("sys.stdout"),
        ):
            self.assertEqual(mergesetup.main([]), 4)

    def test_a_successful_setup_exits_0(self):
        for skipped in (False, True):
            with self.subTest(skipped=skipped):
                with (
                    mock.patch.object(
                        mergesetup, "setup_repo", return_value=("/root", ("a",), skipped)
                    ),
                    mock.patch("sys.stdout"),
                ):
                    self.assertEqual(mergesetup.main([]), 0)


class Availability(unittest.TestCase):
    def test_a_missing_or_unreadable_entry_reads_as_unavailable(self):
        with mock.patch("korapy.deps.load", return_value=[]):
            self.assertFalse(mergesetup.driver_available())
        with mock.patch("korapy.deps.load", side_effect=Exception("broken")):
            self.assertFalse(mergesetup.driver_available())


class AttributesAgreement(unittest.TestCase):
    def test_the_attributes_file_matches_the_module_lines_in_order(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".gitattributes"), encoding="utf-8") as handle:
            text = handle.read()
        lines = [
            line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")
        ]
        # Order is load-bearing: later lines win over earlier ones, so the
        # union indexes must stay after the *.md routing.
        self.assertEqual(lines, list(mergesetup.ATTRIBUTE_LINES))


class MakefilePointsAtTheModule(unittest.TestCase):
    def test_setup_hooks_runs_the_module(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "Makefile"), encoding="utf-8") as handle:
            makefile = handle.read()
        self.assertIn("python -m korapy.mergesetup", makefile)


def load_dep_entries():
    import tomllib

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "src", "korapy", "system_deps.toml"), "rb") as handle:
        return tomllib.load(handle)["dep"]


class DepNameAgreement(unittest.TestCase):
    def test_the_toml_still_names_the_mergiraf_entry(self):
        names = [entry["name"] for entry in load_dep_entries()]
        self.assertIn(mergesetup.MERGIRAF_DEP_NAME, names)


class CIPinsMergirafInstall(unittest.TestCase):
    def mergiraf_install(self):
        entries = load_dep_entries()
        return next(
            entry["install"] for entry in entries if entry["name"] == mergesetup.MERGIRAF_DEP_NAME
        )

    def test_ci_installs_mergiraf_through_the_documented_command(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".github", "workflows", "ci.yml"), encoding="utf-8") as handle:
            workflow = handle.read()
        self.assertIn(self.mergiraf_install(), workflow)

    def test_the_install_pins_a_mergiraf_version(self):
        self.assertRegex(self.mergiraf_install(), r"--version \d+\.\d+")


if __name__ == "__main__":
    unittest.main()
