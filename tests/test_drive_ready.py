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
from tests.test_tracker import FakeTracker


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
        handle.write("[drive]\nperiod = '5min'\n")
    return projects_mod.Project(
        name=name,
        unit_prefix=name + "-agent-",
        root=root,
        eligibility="korapy.policies:basic",
    )


def hold_project(tmp, name="blue", hold_label="paused"):
    """A basic-policy project whose entry sets `[repo.board] hold_label`."""
    root = os.path.join(tmp, "ops", name)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
        handle.write('[[repo]]\nname = "demo"\n\n[repo.board]\n')
        handle.write(f'hold_label = "{hold_label}"\n')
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
        self.assertEqual(drive.ready_labels_for([project]), ({"blue": "ready"}, {}))

    def test_absent_setting_reads_as_empty(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-"))
        project = plain_project(tmp)
        self.assertEqual(drive.ready_labels_for([project]), ({"blue": ""}, {}))

    def test_broken_project_file_is_left_out(self):
        # Like the area configs: a project whose settings fail to load
        # is left out of the map, and the pass skips it (the pre-pass
        # spends no pulls lookups on it; the main loop reports the
        # quota problem for the same file).
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("not = [valid toml\n")
        project = projects_mod.Project(name="blue", unit_prefix="blue-agent-", root=root)
        labels, errors = drive.ready_labels_for([project])
        self.assertEqual(labels, {})
        self.assertNotIn("blue", labels)
        self.assertIn("blue", errors)
        self.assertIn("korapy.toml", str(errors["blue"]))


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


class HoldGateTest(unittest.TestCase):
    """`_gate_all` threads the resolved hold label into the policy.

    The AR-26(b) scenario: with the hold label resolved to `paused`,
    the policy withdraws `paused` rows itself (else it requests rows
    the gate then refuses every pass), while `hold` rows select again.
    `requested` names the policy output, so a withdrawal here proves
    the policy saw the label, not just the gate.
    """

    def gate_with_hold(self, items, project, hold_label):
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
            hold_label=hold_label,
            hold_labels={"blue": hold_label},
            driven={"blue": frozenset({"app"})},
        )
        return gated, problems, requested

    def test_resolved_hold_label_reaches_the_policy(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-gate-"))
        project = plain_project(tmp)
        items = [
            board_item("app", 7, labels=["hold"]),
            board_item("app", 9, labels=["paused"]),
        ]
        gated, problems, requested = self.gate_with_hold(items, project, "paused")
        self.assertEqual(problems, [])
        self.assertEqual(requested, {("app", 7)})
        self.assertEqual([(row.repo, row.number) for row in gated], [("app", 7)])

    def test_default_hold_label_holds_as_before(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-gate-"))
        project = plain_project(tmp)
        items = [
            board_item("app", 7, labels=["hold"]),
            board_item("app", 9, labels=["paused"]),
        ]
        gated, problems, requested = self.gate_with_hold(items, project, "hold")
        self.assertEqual(problems, [])
        self.assertEqual(requested, {("app", 9)})
        self.assertEqual([(row.repo, row.number) for row in gated], [("app", 9)])

    def test_broken_settings_project_spends_no_pulls_lookups(self):
        # The pre-pass skips a project absent from the ready map instead
        # of reading it as opted out: its unlabelled tickets join no
        # fetch keys, so the pass spends no tracker calls on rows the
        # main loop skips anyway (one quota problem names the file).
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-broken-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("not = [valid toml\n")
        project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=root,
            eligibility="korapy.policies:basic",
        )
        fake = FakeTracker()
        out = io.StringIO()
        gated, problems, requested, pulls_calls, pulls_limited, _, _ = drive._gate_all(
            [board_item("app", 7, labels=[])],
            [project],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=4),
            quota_for={},
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            driven={"blue": frozenset({"app"})},
            index_for=drive.pulls_index_for(lambda repo: fake),
            pulls_max_calls=10,
        )
        self.assertEqual(gated, [])
        self.assertEqual(requested, set())
        self.assertEqual(pulls_calls, 0)
        self.assertFalse(pulls_limited)
        self.assertEqual([call for call in fake.calls if call[0] == "pulls_index"], [])
        self.assertEqual(len(problems), 1)
        self.assertIn("korapy.toml", problems[0])

    def test_broken_settings_with_preseeded_quota_selects_nothing(self):
        # The main loop mirrors the pre-pass skip: a project absent
        # from the ready map (its settings fail to load) is skipped
        # fail-closed instead of reading as opted out, even when its
        # quota was pre-seeded and the quota read is skipped. The
        # failure is reported once, naming the file.
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-broken-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("not = [valid toml\n")
        project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=root,
            eligibility="korapy.policies:basic",
        )
        out = io.StringIO()
        gated, problems, requested, _, _, _, _ = drive._gate_all(
            [board_item("app", 7, labels=[])],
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
        self.assertEqual(gated, [])
        self.assertEqual(requested, set())
        self.assertEqual(len(problems), 1)
        self.assertIn("korapy.toml", problems[0])

    def test_repaired_file_reports_captured_error_not_reread(self):
        # The main-loop skip reports the already-captured snapshot
        # error instead of re-loading the file, so a project file
        # repaired between the snapshot and the main loop still
        # reports the snapshot failure the gating decision used.
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-repaired-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("not = [valid toml\n")
        project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=root,
            eligibility="korapy.policies:basic",
        )
        labels, errors = drive.ready_labels_for([project])
        self.assertEqual(labels, {})
        self.assertIn("blue", errors)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("[drive]\nperiod = '5min'\n")
        out = io.StringIO()
        gated, problems, requested, _, _, _, _ = drive._gate_all(
            [board_item("app", 7, labels=[])],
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
            ready_labels=labels,
            ready_errors=errors,
            driven={"blue": frozenset({"app"})},
        )
        self.assertEqual(gated, [])
        self.assertEqual(requested, set())
        self.assertEqual(len(problems), 1)
        self.assertIn("korapy.toml", problems[0])
        self.assertNotIn("missing", problems[0])

    def test_healthy_project_missing_from_injected_map_skips_loudly(self):
        # A project absent from a hand-threaded ready map is still
        # skipped fail-closed when its own settings load fine: the
        # skip reports the project by name instead of running it as
        # opted out. Unreachable in production (the pass builds the
        # map from the same project list), so the map is injected.
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-ready-partial-"))
        project = plain_project(tmp)
        out = io.StringIO()
        gated, problems, requested, _, _, _, _ = drive._gate_all(
            [board_item("app", 7, labels=[])],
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
            ready_labels={},
            driven={"blue": frozenset({"app"})},
        )
        self.assertEqual(gated, [])
        self.assertEqual(requested, set())
        self.assertEqual(len(problems), 1)
        self.assertIn("blue", problems[0])
        self.assertIn("ready labels", problems[0])


class HoldLabelsForTest(unittest.TestCase):
    """`hold_labels_for` resolves each project's entry label.

    The production resolver the passes thread into the policy and the
    gate: a per-entry `[repo.board] hold_label` wins, a project with no
    entries reads the top-level value, an unreadable project stays out
    of both maps like the ready labels, and a project whose entries
    disagree is named in the disagreements map.
    """

    def test_per_entry_labels_resolve_per_project(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-labels-"))
        blue = hold_project(tmp, "blue", "paused")
        green = plain_project(tmp, "green")
        self.assertEqual(
            drive.hold_labels_for([blue, green]), ({"blue": "paused", "green": "hold"}, {})
        )

    def test_top_level_hold_label_covers_an_entryless_project(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-labels-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[board]\nhold_label = "stopped"\n')
        project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=root,
            eligibility="korapy.policies:basic",
        )
        self.assertEqual(drive.hold_labels_for([project]), ({"blue": "stopped"}, {}))

    def test_disagreeing_entries_leave_the_project_out(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-labels-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "a"\n\n[repo.board]\nhold_label = "paused"\n\n'
                '[[repo]]\nname = "b"\n\n[repo.board]\nhold_label = "stopped"\n'
            )
        project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=root,
            eligibility="korapy.policies:basic",
        )
        self.assertEqual(drive.hold_labels_for([project]), ({}, {"blue": ["paused", "stopped"]}))

    def test_disagreeing_entries_are_reported_once(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-labels-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "a"\n\n[repo.board]\nhold_label = "paused"\n\n'
                '[[repo]]\nname = "b"\n\n[repo.board]\nhold_label = "stopped"\n'
            )
        project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=root,
            eligibility="korapy.policies:basic",
        )
        labels, disagreed = drive.hold_labels_for([project])
        self.assertEqual(labels, {})
        self.assertEqual(disagreed, {"blue": ["paused", "stopped"]})

    def test_broken_settings_stays_out_of_the_map(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-labels-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("not = [valid toml\n")
        project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=root,
            eligibility="korapy.policies:basic",
        )
        self.assertEqual(drive.hold_labels_for([project]), ({}, {}))


class PerProjectHoldGateTest(unittest.TestCase):
    """Policy and gate hold each project's own label in one pass.

    Goes through production resolution: the labels come from
    `hold_labels_for` over real project files, never an injected value.
    `blue` holds `paused` while `green` holds the default `hold`.
    """

    def test_each_project_holds_its_own_label(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-gate-"))
        blue = hold_project(tmp, "blue", "paused")
        green = plain_project(tmp, "green")
        labels, disagreed = drive.hold_labels_for([blue, green])
        self.assertEqual(labels, {"blue": "paused", "green": "hold"})
        self.assertEqual(disagreed, {})
        live = {
            ("app", 7): ["hold"],
            ("app", 9): ["paused"],
            ("app", 11): ["paused"],
            ("app", 12): ["hold"],
        }
        items = [
            board_item("app", 7, labels=["hold"]),
            board_item("app", 9, labels=["paused"]),
            board_item("app", 11, labels=[]),
            board_item("app", 12, labels=[]),
        ]
        out = io.StringIO()
        gated, problems, requested, _, _, _, _ = drive._gate_all(
            items,
            [blue, green],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=100),
            quota_for={
                "blue": drive.QuotaSource(chains={}, stale_after=10**12),
                "green": drive.QuotaSource(chains={}, stale_after=10**12),
            },
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: live.get((repo, number), []),
            hold_label="hold",
            hold_labels=labels,
            driven={"blue": frozenset({"app"}), "green": frozenset({"app"})},
        )
        self.assertEqual(problems, [])
        self.assertEqual(requested, {("app", 7), ("app", 9), ("app", 11), ("app", 12)})
        by_project = {(row.project, row.repo, row.number): row for row in gated}
        self.assertNotIn(("blue", "app", 9), by_project)
        self.assertNotIn(("green", "app", 7), by_project)
        self.assertEqual(by_project[("blue", "app", 11)].code, "hold")
        self.assertIn("paused", by_project[("blue", "app", 11)].reason)
        self.assertEqual(by_project[("green", "app", 12)].code, "hold")
        self.assertIn("hold", by_project[("green", "app", 12)].reason)
        self.assertEqual(by_project[("blue", "app", 7)].verdict, "start")
        self.assertEqual(by_project[("green", "app", 9)].verdict, "start")
        self.assertEqual(by_project[("green", "app", 11)].verdict, "start")
        self.assertEqual(by_project[("blue", "app", 12)].verdict, "start")


def disagreeing_project(tmp, name="blue"):
    """A basic-policy project whose entries disagree on `board.hold_label`."""
    root = os.path.join(tmp, "ops", name)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
        handle.write(
            '[[repo]]\nname = "a"\n\n[repo.board]\nhold_label = "paused"\n\n'
            '[[repo]]\nname = "b"\n\n[repo.board]\nhold_label = "stopped"\n'
        )
    return projects_mod.Project(
        name=name,
        unit_prefix=name + "-agent-",
        root=root,
        eligibility="korapy.policies:basic",
    )


def no_git(*argv, **kwargs):
    """A git seam that must never spawn: explicit `tracker.repo` needs no origin read."""
    raise AssertionError("no git spawn for an explicit tracker.repo")


def shared_project(tmp, name, hold_label):
    """A basic-policy project driving one shared tracker repo with its own hold label."""
    root = os.path.join(tmp, "ops", name)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
        handle.write(
            '[[repo]]\nname = "demo"\ntracker.repo = "acme/app"\n\n[repo.board]\n'
            f'hold_label = "{hold_label}"\n'
        )
    return projects_mod.Project(
        name=name,
        unit_prefix=name + "-agent-",
        root=root,
        eligibility="korapy.policies:basic",
    )


class SharedHoldLabelTest(unittest.TestCase):
    """Two projects sharing one tracker repo must agree on `board.hold_label`.

    Goes through production resolution with no injected map: each
    entry resolves its own label through the REPO layer and the
    tracker repo through the shared explicit `tracker.repo`, so no
    git spawns. Matching values pass, clashing values refuse with
    both projects and both values named, and a single project is
    unaffected.
    """

    def test_matching_labels_across_projects_pass(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-shared-"))
        blue = shared_project(tmp, "blue", "paused")
        green = shared_project(tmp, "green", "paused")
        self.assertIsNone(drive.shared_hold_label_problem([blue, green], no_git))

    def test_clashing_labels_refuse_naming_both_sides(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-shared-"))
        blue = shared_project(tmp, "blue", "paused")
        green = shared_project(tmp, "green", "hold")
        problem = drive.shared_hold_label_problem([blue, green], no_git)
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("blue", problem)
        self.assertIn("green", problem)
        self.assertIn("acme/app", problem)
        self.assertIn("paused", problem)
        self.assertIn("hold", problem)

    def test_a_single_project_is_unaffected(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-shared-"))
        blue = shared_project(tmp, "blue", "paused")
        self.assertIsNone(drive.shared_hold_label_problem([blue], no_git))

    def test_different_tracker_repos_never_clash(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-shared-"))
        blue = shared_project(tmp, "blue", "paused")
        green = shared_project(tmp, "green", "hold")
        resolved = {
            blue.root: {"demo": ("acme/app", [])},
            green.root: {"demo": ("acme/other", [])},
        }
        self.assertIsNone(drive.shared_hold_label_problem([blue, green], no_git, resolved=resolved))


class DisagreeingHoldEntriesTest(unittest.TestCase):
    """A project whose entries disagree is skipped loudly, end to end.

    Goes through production resolution with no injected map: `blue`
    drives entries holding `paused` and `stopped` while `green` holds
    the default. The pass reports one problem naming `blue` and
    selects nothing for it, so a held ticket can never start under
    the shared fallback label; `green` still dispatches.
    """

    def test_disagreeing_project_is_skipped_with_one_loud_problem(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-hold-disagree-"))
        blue = disagreeing_project(tmp, "blue")
        green = plain_project(tmp, "green")
        live = {
            ("app", 7): ["paused"],
            ("app", 9): ["stopped"],
            ("app", 11): [],
        }
        items = [
            board_item("app", 7, labels=["paused"]),
            board_item("app", 9, labels=["stopped"]),
            board_item("app", 11, labels=[]),
        ]
        out = io.StringIO()
        gated, problems, requested, _, _, _, _ = drive._gate_all(
            items,
            [blue, green],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=100),
            quota_for={
                "blue": drive.QuotaSource(chains={}, stale_after=10**12),
                "green": drive.QuotaSource(chains={}, stale_after=10**12),
            },
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: live.get((repo, number), []),
            hold_label="hold",
            driven={"blue": frozenset({"app"}), "green": frozenset({"app"})},
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("blue", problems[0])
        self.assertIn("conflicting", problems[0])
        by_project = {(row.project, row.repo, row.number) for row in gated}
        self.assertFalse(any(project == "blue" for project, _, _ in by_project))
        self.assertTrue(any(project == "green" for project, _, _ in by_project))


if __name__ == "__main__":
    unittest.main()
