"""Opt-in dispatch through `board.ready` (ticket 811).

When `board.ready` is non-empty for a project, `policies.basic` selects
only tickets carrying that label; when it is empty (the default for
existing projects) every startable ticket selects as before. `korapy
init` writes `board.ready = "ready"` for new projects. Tests use a real
project root with a `korapy.toml` plus the ready-made basic policy: no
tracker, no network, no subprocess.
"""

import io
import os
import tempfile
import unittest

from korapy import admission, drive, settings
from korapy import projects as projects_mod
from tests.test_area_locks import board_item


def ready_project(tmp, name="blue", ready="ready"):
    """A basic-policy project whose file sets top-level `board.ready`."""
    root = os.path.join(tmp, "ops", name)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
        handle.write(f'[board]\nready = "{ready}"\n')
    return projects_mod.Project(
        name=name,
        unit_prefix=name + "-agent-",
        root=root,
        eligibility="korapy.policies:basic",
    )


def plain_project(tmp, name="blue"):
    """A basic-policy project with no `board.ready` anywhere."""
    root = os.path.join(tmp, "ops", name)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
        handle.write('[drive]\nperiod = "*:0/5"\n')
    return projects_mod.Project(
        name=name,
        unit_prefix=name + "-agent-",
        root=root,
        eligibility="korapy.policies:basic",
    )


def gate(items, project):
    out = io.StringIO()
    gated, problems, requested, _, _, _, _ = drive._gate_all(
        items,
        [project],
        out,
        now=2000.0,
        live_set=frozenset(),
        limits=admission.Limits(total=4),
        quota_for={"blue": drive.QuotaSource(chains={}, stale_after=10**12)},
        pool=None,
        ledger_data={},
        read_labels=lambda kind, repo, number: [],
        hold_label="hold",
        driven={"blue": frozenset({"app"})},
    )
    return gated, problems, requested


class ReadySettingTest(unittest.TestCase):
    def test_default_is_empty_with_a_str_type(self):
        self.assertIs(settings.REGISTRY["board.ready"].type, str)
        self.assertEqual(settings.REGISTRY["board.ready"].default, "")

    def test_top_level_ready_in_the_project_file_opts_in(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-"))
        project = ready_project(tmp)
        self.assertEqual(drive.ready_labels_for([project]), {"blue": "ready"})

    def test_absent_setting_reads_as_empty(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-"))
        project = plain_project(tmp)
        self.assertEqual(drive.ready_labels_for([project]), {"blue": ""})

    def test_broken_project_file_opts_out(self):
        # Like the area configs: a project whose settings fail to load
        # is left out of the map, and the pass reads it as opted out.
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("not = [valid toml\n")
        project = projects_mod.Project(name="blue", unit_prefix="blue-agent-", root=root)
        self.assertEqual(drive.ready_labels_for([project]), {})
        self.assertNotIn("blue", drive.ready_labels_for([project]))


class ReadyGateTest(unittest.TestCase):
    def test_set_ready_selects_only_labelled_tickets(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-gate-"))
        project = ready_project(tmp)
        gated, problems, requested = gate(
            [board_item("app", 7, labels=[]), board_item("app", 9)],
            project,
        )
        self.assertEqual(problems, [])
        self.assertEqual([(row.repo, row.number) for row in gated], [("app", 9)])
        self.assertEqual(requested, {("app", 9)})

    def test_empty_ready_selects_as_before(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-gate-"))
        project = plain_project(tmp)
        gated, problems, requested = gate(
            [board_item("app", 7, labels=[]), board_item("app", 9)],
            project,
        )
        self.assertEqual(problems, [])
        self.assertEqual([(row.repo, row.number) for row in gated], [("app", 7), ("app", 9)])
        self.assertEqual(requested, {("app", 7), ("app", 9)})

    def test_two_projects_keep_their_own_labels(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-gate-"))
        blue = ready_project(tmp, name="blue", ready="ready")
        green = plain_project(tmp, name="green")
        out = io.StringIO()
        gated, problems, requested, _, _, _, _ = drive._gate_all(
            [board_item("app", 7, labels=[]), board_item("app", 9)],
            [blue, green],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=4),
            quota_for={
                "blue": drive.QuotaSource(chains={}, stale_after=10**12),
                "green": drive.QuotaSource(chains={}, stale_after=10**12),
            },
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            driven={
                "blue": frozenset({"app"}),
                "green": frozenset({"app"}),
            },
        )
        self.assertEqual(problems, [])
        by_project = [(row.project, row.repo, row.number) for row in gated]
        self.assertIn(("blue", "app", 9), by_project)
        self.assertNotIn(("blue", "app", 7), by_project)
        self.assertIn(("green", "app", 7), by_project)
        self.assertIn(("green", "app", 9), by_project)
        self.assertEqual(requested, {("app", 7), ("app", 9)})


if __name__ == "__main__":
    unittest.main()
