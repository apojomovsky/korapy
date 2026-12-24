"""One liveness reading: the cap, the doctor, `agent list` and the dashboard agree.

`registry.host_trees` reads the unit trees once and every judge of a live
agent passes them to `registry.visible`. The unit manager is the fake
`FakeSystem.tree_table` that `OpsCase` patches over `units.tree_table`.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import time
import unittest
from unittest import mock

from korapy import (
    cli,
    doctor,
    drive,
    launch,
    launchcli,
    projects,
    registry,
    repomaps,
    settings,
    snapshot,
    tickets,
    units,
    why,
)
from tests.test_drive import stored
from tests.test_launch import OpsCase, roomy

#: The agents' units run under the default prefix while the ops root is
#: registered under another, so only the registry can count them.
PREFIX = "korapy-agent-"

#: The production reader, kept before `OpsCase` patches the fake over it.
TREE_TABLE = units.tree_table


class TreesCase(OpsCase):
    def setUp(self):
        super().setUp()
        os.makedirs(projects.projects_dir(), exist_ok=True)
        with open(os.path.join(projects.projects_dir(), "ops.toml"), "w", encoding="utf-8") as h:
            h.write(
                f'name = "ops"\nunit_prefix = "ops-agent-"\nroot = "{self.root}"\nceiling = 2\n'
            )

    def agent(self, unit, number, *, age=0, state="active", busy=False):
        """Register `unit` on lib#`number`, last seen `age` seconds ago."""
        registry.register(
            unit,
            "omp",
            ticket=registry.make_ticket("lib", number, "ops"),
            now=time.time() - age,
        )
        self.system.units[unit] = state
        if busy:
            self.system.procs[unit] = [
                {"pid": 101, "age_s": age - 60, "cpu_s": 5.0, "argv": ["make", "check"]}
            ]

    def listed(self, prefix):
        """The manager's listing under one prefix, as `list-units PREFIX*` answers."""
        return [row for row in self.system.list_fn(prefix) if row[0].startswith(prefix)]

    def admit(self, number=5):
        return launch.admit(
            self.target(),
            number,
            list_fn=self.listed,
            usage=roomy,
            host_ledger_fn=self.system.host_ledger_fn,
        )

    def counted(self):
        return registry.counted_tickets(trees=registry.host_trees())

    def listing(self):
        """`{id: state}` as `korapy agent list --json` prints it."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["agent", "list", "--json"]), 0)
        return {row["id"]: row["status"] for row in json.loads(out.getvalue())}

    def doctor_rows(self):
        rows, error = doctor.load_registry_rows(PREFIX, registry.config())
        self.assertIsNone(error)
        return {entry["id"]: state for entry, state in rows}


class CapReadsUnitTrees(TreesCase):
    """Ticket 1118: a busy agent past `registry.stale_s` keeps its slot."""

    def two_busy_agents(self):
        for number in (8, 9):
            self.agent(f"{PREFIX}lib-{number}", number, age=900, busy=True)

    def test_busy_agents_past_stale_keep_the_cap_full(self):
        self.two_busy_agents()
        with self.assertRaises(launch.CapFull) as caught:
            self.admit()
        self.assertEqual(caught.exception.exit_code, 75)

    def test_a_busy_agent_past_stale_still_holds_its_own_ticket(self):
        self.agent(f"{PREFIX}lib-5", 5, age=900, busy=True)
        with self.assertRaises(units.UnitExists):
            self.admit(5)

    def test_an_idle_agent_past_stale_frees_its_slot(self):
        self.two_busy_agents()
        self.system.procs.clear()
        self.admit()

    def test_a_dead_unit_frees_its_slot(self):
        for age in (10, 900):
            with self.subTest(age=age):
                self.agent(f"{PREFIX}lib-8", 8, age=900, busy=True)
                self.agent(f"{PREFIX}lib-9", 9, age=age, state="inactive", busy=True)
                self.assertEqual(self.counted(), {("lib", 8)})
                self.admit()

    def test_an_unreadable_manager_reads_the_heartbeat(self):
        # Never alive: the busy agents past stale_s free their slots.
        # Never dead: the fresh one keeps its own, whatever its unit is.
        self.two_busy_agents()
        self.agent(f"{PREFIX}lib-7", 7, age=10, state="inactive")
        self.system.manager_down = True
        self.assertIsNone(registry.host_trees())
        self.assertEqual(self.counted(), {("lib", 7)})
        self.admit()
        with self.assertRaises(units.UnitExists):
            self.admit(7)

    def test_a_host_without_a_unit_manager_reads_the_heartbeat(self):
        self.agent(f"{PREFIX}lib-7", 7, age=10)
        self.agent(f"{PREFIX}lib-8", 8, age=900, busy=True)
        with mock.patch.object(units, "tree_table", side_effect=FileNotFoundError("systemctl")):
            self.assertEqual(self.counted(), {("lib", 7)})

    def test_two_units_on_one_ticket_hold_one_slot_until_both_are_idle(self):
        self.agent(f"{PREFIX}lib-8", 8, age=900, state="inactive")
        self.agent(f"{PREFIX}lib-8-r1", 8, age=900, busy=True)
        self.assertEqual(self.counted(), {("lib", 8)})
        self.admit()
        self.system.procs.clear()
        self.assertEqual(self.counted(), set())

    def test_an_agent_that_is_no_unit_reads_its_heartbeat(self):
        registry.register("codex-1", "codex", ticket=registry.make_ticket("lib", 6))
        with mock.patch.object(units, "tree_table", wraps=units.tree_table) as table:
            self.assertEqual(self.counted(), {("lib", 6)})
        table.assert_called_once_with([])

    def test_project_counts_and_the_drive_gate_read_the_same_trees(self):
        self.two_busy_agents()
        registered = projects.load_all()
        cfg = registry.config()
        self.assertEqual(launch.project_live_counts(registered, self.listed, cfg), {"ops": 2})
        with mock.patch.object(units, "list_units", self.listed):
            live = drive._default_live(registered, mapping={"ops": {"lib": "example/lib"}})
        self.assertEqual({number for _project, _repo, number in live}, {8, 9})


class ReadersAgree(TreesCase):
    """Ticket 1119: doctor and `agent list` read what the dashboard reads."""

    def seed(self):
        self.agent(f"{PREFIX}lib-1", 1, age=900, busy=True)
        self.agent(f"{PREFIX}lib-2", 2, age=900)
        self.agent(f"{PREFIX}lib-3", 3, age=900, state="inactive")
        self.agent(f"{PREFIX}lib-4", 4, age=10)

    def dashboard(self):
        trees = registry.host_trees()
        now = time.time()
        rows = registry.visible(now, cfg=registry.config(), trees=trees)
        settings_view = {"admission.total_cap": 9, "admission.repo_cap": 9}
        capacity = snapshot._capacity(rows, settings_view, rows[0][0]["host"])
        return {entry["id"]: state for entry, state in rows}, capacity["live"]

    def test_the_agent_list_reads_a_busy_agent_live(self):
        self.seed()
        self.assertEqual(
            self.listing(),
            {
                f"{PREFIX}lib-1": registry.LIVE,
                f"{PREFIX}lib-2": registry.STALE,
                f"{PREFIX}lib-4": registry.LIVE,
            },
        )

    def test_every_reader_agrees_with_the_dashboard(self):
        self.seed()
        for down in (False, True):
            with self.subTest(manager_down=down):
                self.system.manager_down = down
                states, live = self.dashboard()
                self.assertEqual(self.doctor_rows(), states)
                self.assertEqual(self.listing(), states)
                self.assertEqual(len(self.counted()), live)
                shown = why._production_agents(None, "lib", 1, [], "lib")
                self.assertEqual([row["state"] for row in shown], [states[f"{PREFIX}lib-1"]])

    def test_an_unreadable_manager_leaves_the_heartbeat_words(self):
        self.seed()
        self.system.manager_down = True
        states = {
            f"{PREFIX}lib-1": registry.STALE,
            f"{PREFIX}lib-2": registry.STALE,
            f"{PREFIX}lib-3": registry.STALE,
            f"{PREFIX}lib-4": registry.LIVE,
        }
        self.assertEqual(self.doctor_rows(), states)
        self.assertEqual(self.listing(), states)

    def test_a_broken_registry_is_an_error_row_not_a_traceback(self):
        with mock.patch.object(registry, "visible", side_effect=registry.RegistryError("gone")):
            self.assertEqual(doctor.load_registry_rows(PREFIX, registry.config()), ((), "gone"))


class ProjectFilePrefix(TreesCase):
    """An unregistered ops root names its prefix in korapy.toml: every reader uses it."""

    UNIT = "solo-agent-lib-1"

    def setUp(self):
        super().setUp()
        # The one registration belongs to another root, so nothing but
        # this root's korapy.toml names the prefix.
        with open(os.path.join(projects.projects_dir(), "ops.toml"), "w", encoding="utf-8") as h:
            h.write(f'name = "ops"\nunit_prefix = "ops-agent-"\nroot = "{self.tmp}/other"\n')
        path = os.path.join(self.root, settings.PROJECT_FILE)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text.replace("[agents]\n", '[agents]\nunit_prefix = "solo-agent-"\n'))
        self.enterContext(contextlib.chdir(self.root))
        self.agent(self.UNIT, 1, age=900, busy=True)

    def test_the_doctor_reads_it(self):
        rows, _error = doctor.load_registry_rows("solo-agent-", registry.config())
        self.assertEqual([state for _entry, state in rows], [registry.LIVE])

    def test_the_agent_list_reads_it(self):
        self.assertEqual(self.listing(), {self.UNIT: registry.LIVE})

    def test_why_reads_it(self):
        (row,) = why._production_agents(None, "lib", 1, [], "lib")
        self.assertEqual(row["state"], registry.LIVE)

    def test_the_project_counts_read_it(self):
        counts = launch.project_live_counts(projects.load_all(), self.listed, registry.config())
        self.assertEqual(counts, {"ops": 1})

    def test_the_drive_gate_reads_it(self):
        maps = {"ops": {"lib": "example/lib"}}
        with mock.patch.object(units, "list_units", self.listed):
            live = drive._default_live(projects.load_all(), mapping=maps)
        self.assertEqual(live, {("ops", "example/lib", 1)})

    def test_the_ticket_section_reads_it(self):
        store = mock.Mock()
        store.poll_snapshot.return_value = []
        store.claims_all.return_value = {}
        maps = {"ops": {"lib": "example/lib"}}
        with mock.patch.object(repomaps, "production_repo_maps", return_value=maps):
            found = tickets.gather(
                now=time.time(), drive_view={}, store=store, project_by_repo={}, record_lists={}
            )
        self.assertEqual(found["live_workers"], {("example/lib", 1)})


class HostTrees(TreesCase):
    def test_a_broken_project_registry_still_reads_the_own_prefix(self):
        self.agent(f"{PREFIX}lib-8", 8, age=900, busy=True)
        with mock.patch.object(projects, "load_all", side_effect=projects.ProjectsError("bad")):
            trees = registry.host_trees()
        assert trees is not None
        self.assertEqual(list(trees), [f"{PREFIX}lib-8"])

    def test_unreadable_settings_read_no_trees(self):
        with mock.patch.object(settings, "load", side_effect=settings.SettingsError("bad")):
            self.assertIsNone(registry.host_trees())


class EarlierPrefix(TreesCase):
    """Ticket 2438: a prefix change never hides a ticket's running unit.

    The project's first agent starts under one prefix, then the project
    registers `ops-agent-`. The listing answers one prefix at a time, as
    the manager does, so only the ticket's own session logs name the
    earlier unit.
    """

    #: Registered before the change and named by no setting afterwards.
    OLD = "old-agent-"

    def register(self, prefix, name="ops", root=None):
        path = os.path.join(projects.projects_dir(), f"{name}.toml")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                f'name = "{name}"\nunit_prefix = "{prefix}"\n'
                f'root = "{root or self.root}"\nceiling = 3\n'
            )

    def seams(self):
        return {
            "list_fn": self.listed,
            "run": self.system.run,
            "usage": roomy,
            "host_ledger_fn": self.system.host_ledger_fn,
        }

    def start(self, number=5, repo="lib"):
        """Launch and leave a resumable session behind."""
        unit, _workdir, _note = launch.launch(
            self.target(repo), number, "do the thing", title="feat: add the thing", **self.seams()
        )
        with open(os.path.join(self.leaf(repo, number), "chat.jsonl"), "w", encoding="utf-8"):
            pass
        return unit

    def resume(self, number=5):
        unit, _workdir, _note = launch.resume(
            self.target(),
            number,
            "keep going",
            hold_reason_fn=lambda tgt, number: None,
            **self.seams(),
        )
        return unit

    def moved(self, old=OLD):
        """The earlier unit of lib#5, once the project has moved to `ops-agent-`."""
        self.register(old)
        unit = self.start()
        self.register("ops-agent-")
        self.assertEqual(self.target().prefix, "ops-agent-")
        return unit

    def silence(self, unit, age):
        """The agent's last heartbeat was `age` seconds ago."""
        registry.heartbeat(unit, now=time.time() - age)

    def ended(self, unit):
        found = registry.entry(unit)
        assert found is not None
        return found["ended_at"] is not None

    def live_units(self):
        return sorted(
            unit
            for unit, state in self.system.units.items()
            if state in units.LIVE_STATES and "agent-" in unit
        )

    def assert_refused(self, *running):
        for verb in (self.start, self.resume):
            with self.subTest(verb=verb.__name__):
                with self.assertRaises(units.UnitExists) as caught:
                    verb()
                self.assertEqual(caught.exception.exit_code, 2)
                self.assertEqual(self.live_units(), sorted(running))
                self.assertEqual([self.ended(unit) for unit in running], [False] * len(running))
        return str(caught.exception)

    def test_a_running_unit_under_an_earlier_prefix_refuses_the_ticket(self):
        for old in (self.OLD, PREFIX):
            with self.subTest(old=old):
                unit = self.moved(old)
                self.assertIn(unit, self.assert_refused(unit))
                self.system.finish(unit)
                registry.done(unit)

    def test_a_silent_running_unit_refuses_the_ticket_too(self):
        # Idle past stale_s, then past gone_s: the registry no longer
        # counts it, the manager still says it runs.
        unit = self.moved()
        for age in (900, 7200):
            with self.subTest(age=age):
                self.silence(unit, age)
                self.assert_refused(unit)

    def test_a_running_unit_refuses_when_the_registry_takes_no_slots(self):
        unit = self.moved()
        with open(os.path.join(self.root, settings.PROJECT_FILE), "a", encoding="utf-8") as h:
            h.write("\n[registry]\ncount_toward_cap = false\n")
        self.assert_refused(unit)

    def test_a_dead_unit_under_an_earlier_prefix_is_closed_and_relaunched(self):
        for verb in (self.start, self.resume):
            with self.subTest(verb=verb.__name__):
                unit = self.moved()
                self.system.finish(unit)
                started = verb()
                self.assertTrue(started.startswith("ops-agent-lib-5-r"))
                self.assertTrue(self.ended(unit))
                self.assertEqual(self.live_units(), [started])
                self.system.finish(started)

    def test_the_same_prefix_behaves_as_before(self):
        self.register("ops-agent-")
        unit = self.start()
        self.assertEqual(self.assert_refused(unit), "#5 of lib already has a live agent")
        self.system.finish(unit)
        self.assertEqual(self.resume(), "ops-agent-lib-5-r1")
        self.assertTrue(self.ended(unit))

    def test_an_unreadable_manager_never_closes_the_entry(self):
        unit = self.moved()
        self.system.manager_down = True
        self.assert_refused(unit)

    def test_failed_tree_reads_and_a_stale_heartbeat_still_refuse(self):
        # Ticket 2455: admission counts nothing here, so only the
        # worktree holder check still sees the ticket's own unit.
        unit = self.moved()
        self.silence(unit, 900)
        self.system.manager_down = True
        self.assertIn(f"is held by live unit {unit}", self.assert_refused(unit))

    def test_the_refusal_names_the_way_out(self):
        unit = self.moved()
        self.assertIn(f"`systemctl --user stop {unit}`", self.assert_refused(unit))
        self.system.finish(unit)
        self.start()
        self.assertTrue(self.ended(unit))

    def test_a_failed_unit_is_dead_and_a_starting_or_stopping_one_is_alive(self):
        def table(names):
            return TREE_TABLE(names, run=self.system.run)

        unit = self.moved()
        with mock.patch.object(units, "tree_table", table):
            for state in ("activating", "deactivating"):
                with self.subTest(state=state):
                    self.system.units[unit] = state
                    self.assertIs(table([unit])[unit]["alive"], True)
                    self.assert_refused(unit)
            self.system.units[unit] = "failed"
            self.assertIs(table([unit])[unit]["alive"], False)
            self.assertEqual(self.start(), "ops-agent-lib-5-r1")
            self.assertTrue(self.ended(unit))

    def test_a_unit_the_manager_does_not_answer_for_is_never_closed(self):
        unit = self.moved()
        with mock.patch.object(units, "tree_table", return_value={}):
            self.assert_refused(unit)

    def test_only_the_dead_one_of_two_earlier_units_is_closed(self):
        self.register(self.OLD)
        dead = self.start()
        self.system.finish(dead)
        live = self.start()
        self.assertEqual(live, "old-agent-lib-5-r1")
        self.register("ops-agent-")
        self.assert_refused(live)
        self.assertTrue(self.ended(dead))

    def test_the_same_number_in_another_repo_neither_blocks_nor_closes(self):
        unit = self.moved()
        self.register("web-agent-", name="web", root=os.path.join(self.tmp, "web"))
        other = "web-agent-my-repo-5"
        registry.register(other, "omp", ticket=registry.make_ticket("my-repo", 5, "web"))
        self.system.units[other] = "active"
        self.assertNotIn(other, self.assert_refused(unit, other))
        self.system.finish(unit)
        started = self.start()
        self.assertEqual(self.live_units(), sorted([started, other]))
        self.assertTrue(self.ended(unit))
        self.assertFalse(self.ended(other))

    def stop(self, number=5):
        """`korapy stop lib NUMBER` over fakes: (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        seams = self.system.seams()._replace(list_fn=self.listed)
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = launchcli.run_verb(["stop", "lib", str(number), "--root", self.root], seams)
        return code, out.getvalue(), err.getvalue()

    def log(self, *names, number=5):
        """Append unit names to the ticket's own session log, each one running."""
        with open(
            os.path.join(self.leaf("lib", number), units.UNITS_LOG), "a", encoding="utf-8"
        ) as handle:
            handle.write("".join(name + "\n" for name in names))
        for name in names:
            self.system.units[name] = "active"

    def assert_left_running(self, unit):
        code, out, err = self.stop()
        self.assertEqual(code, 2)
        self.assertNotIn(unit, out)
        self.assertIn(f"not stopped: {unit}", err)
        self.assertNotIn(unit, self.system.stopped)
        self.assertEqual(self.system.units[unit], "active")

    def test_stop_ends_a_unit_under_an_earlier_prefix(self):
        # Ticket 2454: whether a setting still names the old prefix or not.
        for old in (self.OLD, PREFIX):
            with self.subTest(old=old):
                unit = self.moved(old)
                self.assertEqual(self.stop(), (0, f"stopped {unit}\n", ""))
                self.assertTrue(self.ended(unit))
                self.assertEqual(self.stop()[0], 1)
                started = self.start()
                self.assertEqual(self.live_units(), [started])
                self.system.finish(started)

    def test_stop_ends_the_units_of_both_prefixes(self):
        old = self.moved()
        new = "ops-agent-lib-5-r1"
        self.log(new)
        registry.register(new, "omp", ticket=registry.make_ticket("lib", 5, "ops"))
        code, _out, err = self.stop()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.system.stopped, [old, new])
        self.assertTrue(self.ended(old) and self.ended(new))

    def test_stop_leaves_a_unit_no_session_log_names(self):
        unit = self.moved()
        others = ["old-agent-lib-5-r7", "old-agent-lib-6", "old-agent-my-repo-5"]
        for other in others:
            self.system.units[other] = "active"
        self.assertEqual(self.stop()[0], 0)
        self.assertEqual(self.system.stopped, [unit])
        self.assertEqual(self.live_units(), others)

    def test_stop_fails_closed_when_the_manager_does_not_answer(self):
        unit = self.moved()
        for answer in (None, {}):
            with (
                self.subTest(answer=answer),
                mock.patch.object(units, "tree_table", return_value=answer),
            ):
                self.assertEqual(self.stop()[0], 3)
                self.assertEqual(self.system.stopped, [])
                self.assertFalse(self.ended(unit))

    def test_stop_leaves_another_projects_unit_on_the_same_repo_and_number(self):
        # Two projects that share a repository name share the session dir,
        # so the log alone does not say whose unit it is.
        mine = self.moved()
        self.register("web-agent-", name="web", root=os.path.join(self.tmp, "web"))
        entry = registry.make_ticket("lib", 5, "web")
        # Under web's prefix today, and under one web has since dropped.
        for theirs in ("web-agent-lib-5-r1", "was-web-agent-lib-5-r2"):
            with self.subTest(theirs=theirs):
                self.log(theirs)
                registry.register(theirs, "omp", ticket=entry)
                self.assert_left_running(theirs)
                self.assertFalse(self.ended(theirs))
                self.system.finish(theirs)
        self.assertEqual(self.system.stopped, [mine])

    def test_stop_reads_the_prefix_when_no_entry_names_the_project(self):
        self.moved()
        self.register("web-agent-", name="web", root=os.path.join(self.tmp, "web"))
        self.log("web-agent-lib-5-r1")
        self.assert_left_running("web-agent-lib-5-r1")

    def test_stop_ends_its_own_unit_under_a_prefix_another_project_took_over(self):
        unit = self.moved()
        self.register(self.OLD, name="web", root=os.path.join(self.tmp, "web"))
        self.assertEqual(self.stop()[0], 0)
        self.assertEqual(self.system.stopped, [unit])

    def test_stop_leaves_a_logged_unit_of_another_ticket(self):
        mine = self.moved()
        for other in ("old-agent-lib-6", "old-agent-lib-55", "old-agent-my-repo-5"):
            with self.subTest(other=other):
                self.log(other)
                self.assert_left_running(other)
                self.system.finish(other)
        # The name could be repo "lib" under a longer prefix; the entry
        # says it is another repository's.
        other = "old-agent-my-lib-5"
        self.log(other)
        registry.register(other, "omp", ticket=registry.make_ticket("my-lib", 5, "ops"))
        self.assert_left_running(other)
        self.assertEqual(self.system.stopped, [mine])

    def side_root(self, prefix="side-agent-"):
        """A second ops root over the same repo name, with its own prefix setting."""
        side = os.path.join(self.tmp, "side")
        shutil.copytree(self.root, side)
        path = os.path.join(side, settings.PROJECT_FILE)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertEqual(text.count("[agents]\n"), 1)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text.replace("[agents]\n", f'[agents]\nunit_prefix = "{prefix}"\n'))
        return side

    def start_from(self, root):
        return launch.launch(
            launch.target(root, "lib"), 5, "do it", title="feat: add it", **self.seams()
        )[0]

    def drop_entry(self, unit):
        """The registry forgets a silent agent: the next `register` collects its entry."""
        self.silence(unit, 7200)
        registry.register("elsewhere", "omp")
        self.assertIsNone(registry.entry(unit))

    def test_stop_leaves_the_worker_of_an_unregistered_root(self):
        # Its entry records no project, and the log and ticket are shared.
        unit = self.start_from(self.side_root())
        self.assertEqual(unit, "side-agent-lib-5")
        found = registry.entry(unit)
        assert found is not None
        self.assertEqual(found["ticket"]["project"], "")
        self.assert_left_running(unit)
        self.assertFalse(self.ended(unit))

    def test_stop_leaves_another_projects_worker_whose_entry_is_gone(self):
        side = self.side_root()
        self.register("web-agent-", name="web", root=side)
        unit = self.start_from(side)
        self.register("web-two-agent-", name="web", root=side)
        self.assert_left_running(unit)
        self.drop_entry(unit)
        self.assert_left_running(unit)

    def test_stop_without_an_entry_leaves_a_unit_under_an_earlier_prefix(self):
        # No other project is registered, and the log still does not say
        # whose unit it is: an unregistered root may have started it.
        unit = self.moved()
        self.drop_entry(unit)
        self.assert_left_running(unit)

    def test_stop_without_an_entry_ends_a_unit_under_the_current_prefix(self):
        self.register("ops-agent-")
        unit = self.start()
        self.drop_entry(unit)
        self.assertEqual(self.stop()[0], 0)
        self.assertEqual(self.system.stopped, [unit])

    def test_stop_leaves_an_unregistered_roots_worker_whose_entry_is_gone(self):
        unit = self.start_from(self.side_root())
        self.drop_entry(unit)
        self.assert_left_running(unit)

    def test_stop_from_an_unregistered_root_leaves_another_ones_worker(self):
        os.unlink(os.path.join(projects.projects_dir(), "ops.toml"))
        self.assertEqual(projects.load_all(), [])
        unit = self.start_from(self.side_root())
        self.assertEqual(self.target().prefix, PREFIX)
        self.assert_left_running(unit)
        self.drop_entry(unit)
        self.assert_left_running(unit)

    def test_stop_leaves_a_unit_under_the_current_prefix_another_project_started(self):
        self.moved()
        theirs = "ops-agent-lib-5-r1"
        self.log(theirs)
        registry.register(theirs, "omp", ticket=registry.make_ticket("lib", 5, "web"))
        self.assert_left_running(theirs)
        self.assertFalse(self.ended(theirs))

    def test_ownership_of_a_logged_unit(self):
        def held(project, repo="lib", number=5):
            return {"ticket": {"project": project, "repo": repo, "number": number}}

        old, now, web = "old-agent-lib-5", "ops-agent-lib-5", "web-agent-lib-5"
        for unit, project, entry, own in (
            # Under the current prefix: ours unless the entry says otherwise.
            (now, "ops", None, True),
            (now, "ops", {"ticket": None}, True),
            (now, "ops", held("ops"), True),
            (now, "ops", held(""), True),
            (now, "", held(""), True),
            (now, "ops", held("web"), False),
            (now, "", held("web"), False),
            (now, "ops", held("ops", number=6), False),
            # Under another prefix: the entry must name this project.
            (old, "ops", held("ops"), True),
            (web, "ops", held("ops"), True),
            (old, "ops", held("web"), False),
            (old, "ops", held(""), False),
            (old, "", held("web"), False),
            (old, "", held(""), False),
            (old, "ops", None, False),
            (old, "ops", {"ticket": None}, False),
            (old, "", None, False),
            (old, "ops", held("ops", repo="my-lib"), False),
            (old, "ops", held("ops", number=6), False),
            # Another ticket's name is never ours.
            ("ops-agent-lib-55", "ops", held("ops"), False),
            ("ops-agent-my-5", "ops", held("ops"), False),
            ("side-agent-my-lib-5", "ops", None, False),
        ):
            with self.subTest(unit=unit, project=project, entry=entry):
                found = launch._is_own(
                    unit, "lib", 5, prefix="ops-agent-", project=project, entry=entry
                )
                self.assertIs(found, own)

    def two_logged(self):
        """Two live units of the ticket, one under each prefix, both registered."""
        old, new = self.moved(), "ops-agent-lib-5-r1"
        self.log(new)
        registry.register(new, "omp", ticket=registry.make_ticket("lib", 5, "ops"))
        return old, new

    def test_stop_fails_closed_when_the_manager_answers_for_one_unit_only(self):
        old, new = self.two_logged()
        for answered in (old, new):
            with (
                self.subTest(answered=answered),
                mock.patch.object(
                    units, "tree_table", return_value={answered: {"alive": True, "procs": []}}
                ),
            ):
                self.assertEqual(self.stop()[0], 3)
                self.assertEqual(self.system.stopped, [])
                self.assertFalse(self.ended(old) or self.ended(new))

    def test_a_failed_stop_keeps_its_entry_open(self):
        unit = self.moved()

        def failing(name):
            raise units.UnitsError("refused")

        with self.assertRaises(units.UnitsError) as caught:
            launch.stop(self.target(), 5, stop_fn=failing)
        self.assertEqual(caught.exception.exit_code, 4)
        self.assertFalse(self.ended(unit))

    def test_stop_ignores_a_malformed_log_line(self):
        unit = self.moved()
        junk = ["not a unit", "--all", "old-agent-lib-5-r0", "\x00"]
        self.log(*junk)

        def table(names):
            self.assertEqual([name for name in names if name in junk], [])
            return self.system.tree_table(names)

        with mock.patch.object(units, "tree_table", table):
            self.assertEqual(self.stop(), (0, f"stopped {unit}\n", ""))
        self.assertEqual(self.system.stopped, [unit])

    def test_admission_ignores_a_malformed_log_line_too(self):
        unit = self.moved()
        self.log(f"{unit}.service")
        for verb in (self.start, self.resume):
            with self.assertRaises(units.UnitExists):
                verb()
        self.system.finish(unit)

        def table(names):
            # One name the manager refuses fails the whole batched read.
            if not all(units.well_formed(name) for name in names):
                return None
            return self.system.tree_table(names)

        with mock.patch.object(units, "tree_table", table):
            self.assertEqual(self.start(), "ops-agent-lib-5-r1")
        self.assertTrue(self.ended(unit))

    def loop_stop(self):
        """The dispatch loop's own stop seam for lib, over the fake manager."""
        self.enterContext(mock.patch.object(units, "default_run", self.system.run))
        self.enterContext(mock.patch.object(drive, "production_stuck_project", return_value="ops"))
        self.enterContext(mock.patch.object(drive, "_local_repo", return_value="lib"))
        return drive.production_stopper(projects.load_all(), mapping={}, git=None)

    def test_the_loop_keeps_a_stale_claim_while_a_disowned_unit_runs(self):
        unit = self.start_from(self.side_root())
        store = stored(os.path.join(self.tmp, "board.sqlite"), [("lib", 5, "open")])
        self.addCleanup(store.close)
        store.claim("lib", 5, "agent-1", "host-1", now=1.0)
        stop = self.loop_stop()

        def drop():
            out = io.StringIO()
            done = drive.drop_stale_claim(store, "lib", 5, stop_unit=stop, out=out, now=2.0)
            return done, out.getvalue()

        done, said = drop()
        self.assertFalse(done)
        self.assertIn(f"not stopped: {unit}", said)
        self.assertIsNotNone(store.claim_of("lib", 5))
        self.assertEqual(self.system.units[unit], "active")
        self.system.finish(unit)
        self.assertTrue(drop()[0])
        self.assertIsNone(store.claim_of("lib", 5))

    def test_stop_names_what_it_stopped_when_the_next_read_fails(self):
        unit = self.moved()
        down = units.Unreachable("no bus")
        with mock.patch.object(launch, "unproven", side_effect=down):
            code, out, err = self.stop()
        self.assertEqual((code, out), (3, f"stopped {unit}\n"))
        self.assertIn("no bus", err)


class PartialAnswer(unittest.TestCase):
    """A unit the manager's answer leaves out is unread, never dead."""

    def test_only_answered_units_are_judged(self):
        answered, stateless, missing = (f"{PREFIX}lib-{n}" for n in (1, 2, 3))
        text = (
            f"Id={answered}.service\nLoadState=not-found\nActiveState=inactive\nMainPID=0\n\n"
            f"Id={stateless}.service\nMainPID=0\n"
        )

        def run(argv, timeout):
            return subprocess.CompletedProcess(argv, 0, text, "")

        table = units.tree_table([answered, stateless, missing], run=run)
        self.assertEqual(table, {answered: {"alive": False, "procs": []}})


if __name__ == "__main__":
    unittest.main()
