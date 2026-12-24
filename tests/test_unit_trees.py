"""One liveness reading: the cap, the doctor, `agent list` and the dashboard agree.

`registry.host_trees` reads the unit trees once and every judge of a live
agent passes them to `registry.visible`. The unit manager is the fake
`FakeSystem.tree_table` that `OpsCase` patches over `units.tree_table`.
"""

import contextlib
import io
import json
import os
import subprocess
import time
import unittest
from unittest import mock

from korapy import (
    cli,
    doctor,
    drive,
    launch,
    projects,
    registry,
    repomaps,
    settings,
    snapshot,
    tickets,
    units,
    why,
)
from tests.test_launch import OpsCase, roomy

#: The agents' units run under the default prefix while the ops root is
#: registered under another, so only the registry can count them.
PREFIX = "korapy-agent-"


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
