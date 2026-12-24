"""A worktree held by another launcher's live unit blocks the start.

`drive.foreign_worktree_holders` maps those worktrees to their holders
from the systemd units' working directories; the gate turns the map
into a foreign-held skip, and the launch path refuses the same way.
Fakes only: no systemd, no network, no real clones.
"""

import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from korapy import drive, projects, units, worktrees
from tests.test_drive import stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_tracker import FakeTracker, reading
from tests.test_units import show_like_systemd

TOML = """\
[[repo]]
name = "lib"
clone = { path = "clones/lib" }
tracker.repo = "acme/lib"

[[repo]]
name = "my-repo"
clone = { path = "clones/my-repo" }
tracker.repo = "acme/my-repo"
"""


def done(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


#: The maintainers the plan inputs carry to the gate.
OPERATORS = {"acme/lib": ["alice"]}


class TableRun:
    """A `run` fake answering list-units and show from a unit table."""

    def __init__(self, states, workdirs=None, error=None):
        self.states = states
        self.workdirs = workdirs or {}
        self.error = error
        self.calls = []

    def __call__(self, argv, timeout=None):
        self.calls.append(list(argv))
        if self.error is not None:
            raise self.error
        if argv[2] == "list-units":
            lines = [
                f"{name}.service loaded {state} running" for name, state in self.states.items()
            ]
            return done(argv, stdout="".join(line + "\n" for line in lines))
        assert argv[2] == "show"
        blocks = []
        for name in argv[3:]:
            if name.startswith("--"):
                continue
            short = name[: -len(".service")] if name.endswith(".service") else name
            blocks.append(
                f"Id={short}.service\n"
                f"ActiveState={self.states.get(short, 'inactive')}\n"
                f"WorkingDirectory={self.workdirs.get(short, '')}"
            )
        return done(argv, stdout="".join(block + "\n\n" for block in blocks))


def porcelain(entries):
    """Porcelain `git worktree list` output for `{path: branch}` entries."""
    lines = []
    for path, branch in entries:
        lines.append(f"worktree {path}")
        if branch:
            lines.append(f"branch refs/heads/{branch}")
        lines.append("")
    return "\n".join(lines)


class ForeignHoldersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-held-")
        self.addCleanup(self.tmp.cleanup)
        self.ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(self.ops)
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML)
        self.clones = {}
        for short in ("lib", "my-repo"):
            clone = os.path.join(self.ops, "clones", short)
            os.makedirs(os.path.join(clone, ".git"))
            self.clones[short] = os.path.realpath(clone)
        self.registered = [projects.Project(name="blue", unit_prefix="blue-agent-", root=self.ops)]
        self.driven = {"blue": ("acme/lib", "acme/my-repo")}
        self.lists = {}

    def worktree(self, short, number, slug):
        return os.path.join(self.clones[short], ".worktrees", f"{number}-{slug}")

    def git(self, args, cwd):
        assert args[:2] == ["worktree", "list"], args
        return done(args, stdout=self.lists.get(cwd, ""))

    def holders(self, states, workdirs=None, live_units=frozenset(), lists=None):
        if lists is not None:
            self.lists = lists
        return drive.foreign_worktree_holders(
            self.registered,
            self.driven,
            live_units,
            run=TableRun(states, workdirs),
            git=self.git,
        )

    def test_a_foreign_live_holder_of_a_listed_worktree_is_reported(self):
        path = self.worktree("lib", 5, "add-the-thing")
        lists = {self.clones["lib"]: porcelain([(path, "feat/5-add-the-thing")])}
        found = self.holders({"foreign-u": "active"}, {"foreign-u": path}, lists=lists)
        self.assertEqual(found, {("acme/lib", 5): "foreign-u"})

    def test_a_git_that_cannot_run_skips_the_repo(self):
        def broken(args, cwd):
            raise worktrees.WorktreeError("git worktree in /w: cannot run git: No such file")

        found = drive.foreign_worktree_holders(
            self.registered,
            self.driven,
            frozenset(),
            run=TableRun({"foreign-u": "active"}, {"foreign-u": "/w"}),
            git=broken,
        )
        self.assertEqual(found, {})

    def test_an_unreadable_listing_skips_the_repo(self):
        path = self.worktree("lib", 5, "a") + "\nb"
        lists = {self.clones["lib"]: porcelain([(path, "feat/5-a")])}
        found = self.holders({"foreign-u": "active"}, {"foreign-u": path}, lists=lists)
        self.assertEqual(found, {})

    def test_a_symlinked_unit_dir_still_holds_the_worktree(self):
        path = self.worktree("lib", 5, "add-the-thing")
        os.makedirs(path, exist_ok=True)
        link = os.path.join(self.tmp.name, "linked-clone")
        os.symlink(self.clones["lib"], link)
        logical = os.path.join(link, ".worktrees", "5-add-the-thing")
        lists = {self.clones["lib"]: porcelain([(path, "feat/5-add-the-thing")])}
        found = self.holders({"foreign-u": "active"}, {"foreign-u": logical}, lists=lists)
        self.assertEqual(found, {("acme/lib", 5): "foreign-u"})

    def test_an_inactive_holder_is_ignored(self):
        path = self.worktree("lib", 5, "add-the-thing")
        lists = {self.clones["lib"]: porcelain([(path, "feat/5-add-the-thing")])}
        found = self.holders({"foreign-u": "inactive"}, {"foreign-u": path}, lists=lists)
        self.assertEqual(found, {})

    def test_a_same_ticket_registered_live_unit_is_not_foreign(self):
        path = self.worktree("lib", 5, "add-the-thing")
        lists = {self.clones["lib"]: porcelain([(path, "feat/5-add-the-thing")])}
        found = self.holders(
            {"blue-agent-lib-5": "active"},
            {"blue-agent-lib-5": path},
            live_units=frozenset({("acme/lib", 5)}),
            lists=lists,
        )
        self.assertEqual(found, {})

    def test_a_holder_outside_any_listed_worktree_is_ignored(self):
        lists = {self.clones["lib"]: porcelain([])}
        found = self.holders({"foreign-u": "active"}, {"foreign-u": "/elsewhere/5-x"}, lists=lists)
        self.assertEqual(found, {})

    def test_the_same_number_in_another_repo_is_not_confused(self):
        lib = self.worktree("lib", 5, "add-the-thing")
        repo = self.worktree("my-repo", 5, "other-thing")
        lists = {
            self.clones["lib"]: porcelain([(lib, "feat/5-add-the-thing")]),
            self.clones["my-repo"]: porcelain([(repo, "feat/5-other-thing")]),
        }
        found = self.holders({"foreign-u": "active"}, {"foreign-u": repo}, lists=lists)
        self.assertEqual(found, {("acme/my-repo", 5): "foreign-u"})

    def test_detached_and_bare_entries_are_skipped(self):
        path = self.worktree("lib", 5, "add-the-thing")
        lists = {self.clones["lib"]: porcelain([(path, "")])}
        found = self.holders({"foreign-u": "active"}, {"foreign-u": path}, lists=lists)
        self.assertEqual(found, {})

    def test_a_failed_worktree_listing_skips_only_that_repo(self):
        repo = self.worktree("my-repo", 5, "other-thing")

        def git(args, cwd):
            if cwd == self.clones["lib"]:
                return done(args, returncode=1, stderr="nope")
            return done(args, stdout=porcelain([(repo, "feat/5-other-thing")]))

        found = drive.foreign_worktree_holders(
            self.registered,
            self.driven,
            frozenset(),
            run=TableRun({"foreign-u": "active"}, {"foreign-u": repo}),
            git=git,
        )
        self.assertEqual(found, {("acme/my-repo", 5): "foreign-u"})

    def test_an_unreachable_bus_propagates(self):
        with self.assertRaises(units.Unreachable):
            drive.foreign_worktree_holders(
                self.registered,
                self.driven,
                frozenset(),
                run=TableRun({}, error=OSError("no bus")),
                git=self.git,
            )

    def test_a_root_mount_in_the_table_never_reaches_the_show_call(self):
        """The real `list-units --all --plain` shape, root mount first.

        Padded columns like the server prints them: the mount must not
        refuse the start, and only the live service is asked about.
        """
        path = self.worktree("lib", 5, "add-the-thing")
        self.lists = {self.clones["lib"]: porcelain([(path, "feat/5-add-the-thing")])}
        listing = (
            "-.mount                       loaded active   mounted   Root Mount\n"
            "system.slice                   loaded active   active    System Slice\n"
            "dbus.socket                    loaded active   listening D-Bus Socket\n"
            "foreign-u.service              loaded active   running   foreign\n"
            "blue-agent-lib-6.service       loaded inactive dead      ours\n"
        )
        calls = []

        def run(argv, timeout=None):
            calls.append(list(argv))
            if argv[2] == "list-units":
                return done(argv, stdout=listing)
            self.assertEqual(argv[:3], ["systemctl", "--user", "show"])
            return show_like_systemd(argv, {"foreign-u": path})

        found = drive.foreign_worktree_holders(
            self.registered,
            self.driven,
            frozenset(),
            run=run,
            git=self.git,
        )
        self.assertEqual(found, {("acme/lib", 5): "foreign-u"})
        shows = [argv for argv in calls if argv[2] == "show"]
        self.assertEqual(len(shows), 1)
        names = shows[0][shows[0].index("--") + 1 :]
        self.assertEqual(names, ["foreign-u"])
        self.assertNotIn("-.mount", shows[0])

    def test_a_failed_show_read_refuses_without_guessing_holders(self):
        """Fail closed: an unreadable directory read refuses, never {}."""

        def run(argv, timeout=None):
            if argv[2] == "list-units":
                return done(argv, stdout="foreign-u.service loaded active running foreign\n")
            return done(argv, returncode=1, stderr="D-Bus boom")

        with self.assertRaises(units.Unreachable) as caught:
            drive.foreign_worktree_holders(
                self.registered,
                self.driven,
                frozenset(),
                run=run,
                git=self.git,
            )
        self.assertIn("cannot read unit directories", str(caught.exception))
        self.assertIn("boom", str(caught.exception))

    def test_a_degraded_live_units_read_skips_the_holders_read(self):
        project = projects.Project(name="blue", unit_prefix="blue-agent-", root="/ops")
        with (
            mock.patch.object(drive.projects, "load_all", return_value=[project]),
            mock.patch.object(drive.settings, "repo_names", return_value=["lib"]),
            mock.patch.object(drive.syncli, "repo_operators", return_value=({}, None)),
            mock.patch.object(drive, "production_operators", return_value=(None, None)),
            mock.patch.object(drive, "shared_hold_label_problem", return_value=None),
            mock.patch.object(drive, "production_repo_maps", return_value={}),
            mock.patch.object(drive, "production_stuck_inputs", return_value=(None, None, None)),
            mock.patch.object(drive, "production_finished_for", return_value={}),
            mock.patch.object(drive, "production_agent_roles", return_value={}),
            mock.patch.object(drive, "production_review_reader", return_value=None),
            mock.patch.object(drive, "driven_repos", return_value=("acme/lib",)),
            mock.patch.object(
                drive,
                "production_orphan_inputs",
                side_effect=units.Unreachable("no bus"),
            ),
            mock.patch.object(drive, "foreign_worktree_holders") as holders,
        ):
            inputs, note, problem = drive.production_plan_inputs(
                now=123.0, git=lambda *args: done(args)
            )
        self.assertIsNone(problem)
        holders.assert_not_called()
        self.assertEqual(inputs["held_worktrees"], {})
        self.assertEqual(inputs["live_units"], frozenset())
        self.assertIn("cannot read live units", note)

    def test_a_failed_holders_read_is_a_single_summary_line(self):
        """Fail closed with one line: the cause once, not once per candidate."""
        project = projects.Project(name="blue", unit_prefix="blue-agent-", root="/ops")
        with (
            mock.patch.object(drive.projects, "load_all", return_value=[project]),
            mock.patch.object(drive.settings, "repo_names", return_value=["lib"]),
            mock.patch.object(drive.syncli, "repo_operators", return_value=({}, None)),
            mock.patch.object(drive, "production_operators", return_value=(OPERATORS, None)),
            mock.patch.object(drive, "shared_hold_label_problem", return_value=None),
            mock.patch.object(drive, "production_repo_maps", return_value={}),
            mock.patch.object(drive, "production_stuck_inputs", return_value=(None, None, None)),
            mock.patch.object(drive, "production_finished_for", return_value={}),
            mock.patch.object(drive, "production_agent_roles", return_value={}),
            mock.patch.object(drive, "production_review_reader", return_value=None),
            mock.patch.object(drive, "driven_repos", return_value=("acme/lib",)),
            mock.patch.object(
                drive,
                "production_orphan_inputs",
                return_value=(frozenset(), frozenset(), 3600.0),
            ),
            mock.patch.object(
                drive,
                "foreign_worktree_holders",
                side_effect=units.Unreachable("cannot read unit directories: boom"),
            ),
        ):
            inputs, note, problem = drive.production_plan_inputs(
                now=123.0, git=lambda *args: done(args)
            )
        self.assertIsNone(problem)
        self.assertEqual(inputs["operators"], OPERATORS)
        self.assertEqual(inputs["held_worktrees"], {})
        self.assertNotIn("\n", note)
        self.assertIn("cannot read unit directories", note)
        self.assertEqual(note.count("boom"), 1)


class HeldPlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-held-plan-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def test_plan_names_the_foreign_holder_instead_of_a_fresh_start(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, title="Title 7", updated_at=1900.0)])
        launcher = FakeLauncher()
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=launcher,
            held_worktrees={("app", 7): "foreign-u"},
        )
        self.assertEqual(code, 0)
        self.assertIn("foreign", out.getvalue())
        self.assertIn("foreign-u", out.getvalue())
        self.assertNotIn("fresh start", out.getvalue())
        self.assertEqual(launcher.calls, [])

    def test_the_claiming_pass_never_launches_into_a_held_worktree(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, title="Title 7", updated_at=1900.0)])
        launcher = FakeLauncher()
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=launcher,
            held_worktrees={("app", 7): "foreign-u"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("foreign-u", out.getvalue())

    def test_a_failed_holders_read_prints_one_line_for_many_candidates(self):
        """The unreadable-holder warning lands once per pass, not per row."""
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker(
            [
                reading(repo="app", number=7, title="Title 7", updated_at=1900.0),
                reading(repo="app", number=8, title="Title 8", updated_at=1900.0),
            ]
        )
        launcher = FakeLauncher()
        out, err = io.StringIO(), io.StringIO()
        listing = (
            "-.mount                       loaded active   mounted   Root Mount\n"
            "foreign-u.service              loaded active   running   foreign\n"
        )

        def run(argv, timeout=None):
            if argv[2] == "list-units":
                return done(argv, stdout=listing)
            return done(argv, returncode=1, stderr="systemctl: invalid option")

        with (
            mock.patch.object(
                drive,
                "production_orphan_inputs",
                return_value=(frozenset(), frozenset(), 3600.0),
            ),
            mock.patch.object(drive.units, "default_run", run),
        ):
            code = drive_pass(
                store,
                self.lock,
                out,
                err,
                found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
                policy_dir=self.policies,
                fake_tracker=fake,
                launcher=launcher,
                gone_s=None,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 2)
        self.assertEqual(err.getvalue().count("cannot read worktree holders"), 1)
        self.assertIn("cannot read unit directories", err.getvalue())
