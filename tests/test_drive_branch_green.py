"""The default-branch-green gate: pause fresh starts and auto-merge on red.

A red default branch refuses fresh starts and auto-merge for that
repository only; green passes; an unreadable status fails closed for
merge and fresh starts and open for resumes. A head whose checks are
all still running reads as running (never red): running and unknown
both pass, with one `still running` or `no signal` line per
repository per pass. One cached gate read (branch name, status, check
runs) per repository per pass. Fakes only: a temporary board store,
stub policies, an in-memory tracker and forge. No `gh`, no systemd,
no network, no real state dir.
"""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import drive
from korapy.eligibility import LinkedPull, TicketRow, StartRequest
from korapy import forge as forgeiface
from korapy.github import forge as ghforge
from tests.test_drive import stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_tracker import FakeTracker, reading


REPO = "acme/app"
OTHER = "acme/other"
NOW = 2000.0


def candidate(project="blue", repo=REPO, number=7, kind="start"):
    row = TicketRow(repo=repo, number=number, state="open", pulls=())
    request = StartRequest(repo, number, kind)
    return drive.GateInput(project, request, row)


def gated_kind(project="blue", repo=REPO, number=7, kind="start", holder=""):
    row = TicketRow(repo=repo, number=number, state="open", pulls=(), agent=holder)
    request = StartRequest(repo, number, kind if holder else kind)
    return drive.GateInput(project, request, row)


class FakeBranchForge:
    """A forge double for the default-branch check, counting calls."""

    def __init__(self, green=(), red=(), unreadable=(), unknown=(), running=()):
        self.green = set(green)
        self.red = set(red)
        self.unreadable = set(unreadable)
        self.unknown = set(unknown)
        self.running = set(running)
        self.calls = []

    def default_branch_green(self, repo):
        self.calls.append(repo)
        if repo in self.unreadable:
            raise forgeiface.ForgeError(f"forge unreachable for {repo}")
        if repo in self.green:
            return True
        if repo in self.red:
            return False
        if repo in self.unknown:
            return None
        if repo in self.running:
            return forgeiface.RUNNING
        raise forgeiface.ForgeError(f"no such repo: {repo}")


class BranchGreenGateTest(unittest.TestCase):
    def run_gate(self, gate_input, branch_green):
        return drive.gate(
            gate_input,
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            live=frozenset(),
            limits=drive.admission.Limits(total=4),
            quota_source=drive.EMPTY_QUOTA,
            ledger={},
            now=NOW,
            branch_green=branch_green,
        )

    def test_green_passes_fresh_start(self):
        verdict = self.run_gate(candidate(), {REPO: True})
        self.assertEqual(verdict.verdict, "start")
        self.assertEqual(verdict.code, "")

    def test_red_refuses_fresh_start(self):
        verdict = self.run_gate(candidate(), {REPO: False})
        self.assertEqual(verdict.verdict, "skip")
        self.assertEqual(verdict.code, "branch-green")
        self.assertIn(REPO, verdict.reason)
        self.assertIn("default branch", verdict.reason)

    def test_unreadable_refuses_fresh_start(self):
        verdict = self.run_gate(candidate(), {REPO: None})
        self.assertEqual(verdict.verdict, "skip")
        self.assertEqual(verdict.code, "branch-green")

    def test_red_is_per_repo_only(self):
        verdict = self.run_gate(candidate(repo=OTHER), {REPO: False, OTHER: True})
        self.assertEqual(verdict.verdict, "start")
        self.assertEqual(verdict.code, "")

    def test_red_allows_resume(self):
        gate_input = gated_kind(kind="resume", holder="drive-abc-7")
        verdict = self.run_gate(gate_input, {REPO: False})
        self.assertNotEqual(verdict.code, "branch-green")

    def test_unreadable_allows_resume(self):
        gate_input = gated_kind(kind="resume", holder="drive-abc-7")
        verdict = self.run_gate(gate_input, {REPO: None})
        self.assertNotEqual(verdict.code, "branch-green")

    def test_unknown_passes_fresh_start(self):
        verdict = self.run_gate(candidate(), {REPO: drive.BRANCH_UNKNOWN})
        self.assertEqual(verdict.verdict, "start")
        self.assertEqual(verdict.code, "")

    def test_unknown_passes_research(self):
        gate_input = candidate(kind="research")
        verdict = self.run_gate(gate_input, {REPO: drive.BRANCH_UNKNOWN})
        self.assertEqual(verdict.verdict, "research")
        self.assertEqual(verdict.code, "")

    def test_running_passes_fresh_start(self):
        verdict = self.run_gate(candidate(), {REPO: drive.BRANCH_RUNNING})
        self.assertEqual(verdict.verdict, "start")
        self.assertEqual(verdict.code, "")

    def test_running_passes_research(self):
        gate_input = candidate(kind="research")
        verdict = self.run_gate(gate_input, {REPO: drive.BRANCH_RUNNING})
        self.assertEqual(verdict.verdict, "research")
        self.assertEqual(verdict.code, "")

    def test_running_allows_resume(self):
        gate_input = gated_kind(kind="resume", holder="drive-abc-7")
        verdict = self.run_gate(gate_input, {REPO: drive.BRANCH_RUNNING})
        self.assertNotEqual(verdict.code, "branch-green")

    def test_running_allows_claimed_fix_and_review(self):
        for kind in ("fix", "review"):
            with self.subTest(kind=kind):
                gate_input = gated_kind(kind=kind, holder="drive-abc-7")
                verdict = self.run_gate(gate_input, {REPO: drive.BRANCH_RUNNING})
                self.assertNotEqual(verdict.code, "branch-green")

    def test_unknown_allows_resume(self):
        gate_input = gated_kind(kind="resume", holder="drive-abc-7")
        verdict = self.run_gate(gate_input, {REPO: drive.BRANCH_UNKNOWN})
        self.assertNotEqual(verdict.code, "branch-green")

    def test_red_refuses_research(self):
        gate_input = candidate(kind="research")
        verdict = self.run_gate(gate_input, {REPO: False})
        self.assertEqual(verdict.verdict, "skip")
        self.assertEqual(verdict.code, "branch-green")
        self.assertIn("default branch", verdict.reason)

    def test_unreadable_refuses_research(self):
        gate_input = candidate(kind="research")
        verdict = self.run_gate(gate_input, {REPO: None})
        self.assertEqual(verdict.verdict, "skip")
        self.assertEqual(verdict.code, "branch-green")

    def test_green_passes_research(self):
        gate_input = candidate(kind="research")
        verdict = self.run_gate(gate_input, {REPO: True})
        self.assertEqual(verdict.verdict, "research")
        self.assertEqual(verdict.code, "")

    def test_red_allows_claimed_fix_and_review(self):
        for kind in ("fix", "review"):
            with self.subTest(kind=kind):
                gate_input = gated_kind(kind=kind, holder="drive-abc-7")
                verdict = self.run_gate(gate_input, {REPO: False})
                self.assertNotEqual(verdict.code, "branch-green")

    def test_unreadable_allows_claimed_fix_and_review(self):
        for kind in ("fix", "review"):
            with self.subTest(kind=kind):
                gate_input = gated_kind(kind=kind, holder="drive-abc-7")
                verdict = self.run_gate(gate_input, {REPO: None})
                self.assertNotEqual(verdict.code, "branch-green")

    def test_no_map_is_no_check(self):
        verdict = self.run_gate(candidate(), None)
        self.assertEqual(verdict.verdict, "start")
        self.assertEqual(verdict.code, "")


class BranchGreenPassTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory(prefix="korapy-branch-green-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        os.environ["KORAPY_SESSIONS"] = os.path.join(self.tmp, "sessions")
        os.environ["KORAPY_STATE"] = os.path.join(self.tmp, "state")
        os.environ["KORAPY_CONFIG"] = os.path.join(self.tmp, "config")
        self.db = os.path.join(self.tmp, "board.sqlite")
        self.lock = os.path.join(self.tmp, "drive.lock")
        self.policies = os.path.join(self.tmp, "policies")
        os.makedirs(self.policies)

    def run_branch(self, rows, wants, fake_tracker, forge, **fields):
        store = stored(self.db, rows)
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", wants)],
            policy_dir=self.policies,
            fake_tracker=fake_tracker,
            launcher=launcher,
            forge=forge,
            now=NOW,
            **fields,
        )
        return code, out.getvalue(), err.getvalue(), launcher, store

    def test_red_refuses_fresh_start_for_that_repo_only(self):
        fake_tracker = FakeTracker(
            [
                reading(repo=REPO, number=7, updated_at=1900.0),
                reading(repo=OTHER, number=8, updated_at=1900.0),
            ]
        )
        forge = FakeBranchForge(red={REPO}, green={OTHER})
        code, out, _, launcher, _ = self.run_branch(
            [(REPO, 7, "open"), (OTHER, 8, "open")],
            [(REPO, 7, "start"), (OTHER, 8, "start")],
            fake_tracker,
            forge,
        )
        self.assertEqual(code, 0)
        started = {(repo, number) for _, repo, number, _, _, _, _ in launcher.calls}
        self.assertNotIn((REPO, 7), started)
        self.assertIn((OTHER, 8), started)
        self.assertIn("default branch", out)

    def test_green_passes(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(green={REPO})
        _, _, _, launcher, _ = self.run_branch(
            [(REPO, 7, "open")],
            [(REPO, 7, "start")],
            fake_tracker,
            forge,
        )
        self.assertEqual(len(launcher.calls), 1)

    def test_unreadable_blocks_fresh_but_allows_resume(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, 7, agent="drive-abc-7", host="host-1", now=NOW - 10.0)
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(unreadable={REPO})
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(REPO, 7, "resume")])],
            policy_dir=self.policies,
            fake_tracker=fake_tracker,
            launcher=launcher,
            forge=forge,
            now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)

    def test_unreadable_blocks_fresh_start(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(unreadable={REPO})
        _, out, _, launcher, _ = self.run_branch(
            [(REPO, 7, "open")],
            [(REPO, 7, "start")],
            fake_tracker,
            forge,
        )
        self.assertEqual(launcher.calls, [])
        self.assertIn("default branch", out)

    def test_one_read_per_repo_per_pass(self):
        fake_tracker = FakeTracker(
            [
                reading(repo=REPO, number=7, updated_at=1900.0),
                reading(repo=REPO, number=8, updated_at=1900.0),
            ]
        )
        forge = FakeBranchForge(green={REPO})
        self.run_branch(
            [(REPO, 7, "open"), (REPO, 8, "open")],
            [(REPO, 7, "start"), (REPO, 8, "start")],
            fake_tracker,
            forge,
        )
        self.assertEqual(forge.calls, [REPO])

    def test_plan_names_branch_green_reason(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(red={REPO})
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(REPO, 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake_tracker,
            launcher=FakeLauncher(),
            forge=forge,
            now=NOW,
            plan=True,
        )
        self.assertEqual(code, 0)
        self.assertIn("default branch is red", out.getvalue())
        self.assertIn("branch-green", out.getvalue())

    def test_running_passes_fresh_starts(self):
        fake_tracker = FakeTracker(
            [
                reading(repo=REPO, number=7, updated_at=1900.0),
                reading(repo=REPO, number=8, updated_at=1900.0),
            ]
        )
        forge = FakeBranchForge(running={REPO})
        code, out, _, launcher, _ = self.run_branch(
            [(REPO, 7, "open"), (REPO, 8, "open")],
            [(REPO, 7, "start"), (REPO, 8, "start")],
            fake_tracker,
            forge,
        )
        self.assertEqual(code, 0)
        started = {(repo, number) for _, repo, number, _, _, _, _ in launcher.calls}
        self.assertIn((REPO, 7), started)
        self.assertIn((REPO, 8), started)
        self.assertNotIn("default branch is red", out)

    def test_plan_names_running_once_per_repo(self):
        fake_tracker = FakeTracker(
            [
                reading(repo=REPO, number=7, updated_at=1900.0),
                reading(repo=REPO, number=8, updated_at=1900.0),
            ]
        )
        forge = FakeBranchForge(running={REPO})
        store = stored(self.db, [(REPO, 7, "open"), (REPO, 8, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(REPO, 7, "start"), (REPO, 8, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake_tracker,
            launcher=FakeLauncher(),
            forge=forge,
            now=NOW,
            plan=True,
        )
        self.assertEqual(code, 0)
        self.assertIn("start", out.getvalue())
        self.assertNotIn("default branch is red", out.getvalue())
        lines = [line for line in err.getvalue().splitlines() if "still running" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn(REPO, lines[0])

    def test_summary_names_the_running_reading(self):
        fake_tracker = FakeTracker(
            [
                reading(repo=REPO, number=7, updated_at=1900.0),
                reading(repo=OTHER, number=8, updated_at=1900.0),
            ]
        )
        forge = FakeBranchForge(running={REPO}, green={OTHER})
        _, out, _, _, _ = self.run_branch(
            [(REPO, 7, "open"), (OTHER, 8, "open")],
            [(REPO, 7, "start"), (OTHER, 8, "start")],
            fake_tracker,
            forge,
        )
        line = [line for line in out.splitlines() if line.startswith("default branch:")]
        self.assertEqual(len(line), 1)
        self.assertIn(f"{REPO} running", line[0])
        self.assertIn(f"{OTHER} green", line[0])

    def test_summary_names_red_and_unreadable_readings(self):
        text = drive.render(
            [
                drive.Candidate(
                    project="b", repo=REPO, number=7, kind="start", verdict="skip", reason="x"
                )
            ],
            label="pass",
            plan=False,
            branch_green={REPO: False, OTHER: None},
        )
        line = [line for line in text.splitlines() if line.startswith("default branch:")]
        self.assertEqual(len(line), 1)
        self.assertIn(f"{REPO} red", line[0])
        self.assertIn(f"{OTHER} unreadable", line[0])

    def test_summary_omits_the_reading_line_without_a_gate_map(self):
        text = drive.render(
            [
                drive.Candidate(
                    project="b", repo=REPO, number=7, kind="start", verdict="start", reason="fresh"
                )
            ],
            label="plan",
        )
        self.assertFalse([line for line in text.splitlines() if line.startswith("default branch:")])

    def test_running_is_journaled_for_the_doctor(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(running={REPO})
        journal_path = os.path.join(self.tmp, "journal.jsonl")
        self.run_branch(
            [(REPO, 7, "open")],
            [(REPO, 7, "start")],
            fake_tracker,
            forge,
            journal_path=journal_path,
        )
        with open(journal_path, encoding="utf-8") as handle:
            events = [json.loads(line) for line in handle if line.strip()]
        running_events = [entry for entry in events if entry.get("event") == "branch_running"]
        self.assertEqual(len(running_events), 1)
        self.assertEqual(running_events[0]["repos"], [REPO])

    def test_repo_without_rows_costs_no_read(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(green={REPO, OTHER})
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(REPO, 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake_tracker,
            launcher=launcher,
            forge=forge,
            driven={"blue": (REPO, OTHER)},
            now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(forge.calls, [REPO])
        self.assertIn("branch-green calls 1", out.getvalue())

    def test_unknown_lets_the_start_through(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(unknown={REPO})
        _, out, err, launcher, _ = self.run_branch(
            [(REPO, 7, "open")],
            [(REPO, 7, "start")],
            fake_tracker,
            forge,
        )
        self.assertEqual(len(launcher.calls), 1)
        self.assertNotIn("default branch is red", out)
        self.assertIn(f"default branch: {REPO} unknown", out)
        self.assertIn(f"{REPO}: no signal on the default branch", err)

    def test_plan_names_no_signal_and_still_proceeds(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(unknown={REPO})
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(REPO, 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake_tracker,
            launcher=FakeLauncher(),
            forge=forge,
            now=NOW,
            plan=True,
        )
        self.assertEqual(code, 0)
        self.assertIn("start", out.getvalue())
        self.assertNotIn("default branch is red", out.getvalue())
        self.assertIn(f"default branch: {REPO} unknown", out.getvalue())
        self.assertIn(f"{REPO}: no signal on the default branch", err.getvalue())

    def test_unknown_is_journaled_for_the_doctor(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(unknown={REPO})
        journal_path = os.path.join(self.tmp, "journal.jsonl")
        self.run_branch(
            [(REPO, 7, "open")],
            [(REPO, 7, "start")],
            fake_tracker,
            forge,
            journal_path=journal_path,
        )
        with open(journal_path, encoding="utf-8") as handle:
            events = [json.loads(line) for line in handle if line.strip()]
        unknown_events = [entry for entry in events if entry.get("event") == "branch_unknown"]
        self.assertEqual(len(unknown_events), 1)
        self.assertEqual(unknown_events[0]["repos"], [REPO])

    def test_known_branches_journal_an_empty_unknown_list(self):
        fake_tracker = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        forge = FakeBranchForge(green={REPO})
        journal_path = os.path.join(self.tmp, "journal.jsonl")
        self.run_branch(
            [(REPO, 7, "open")],
            [(REPO, 7, "start")],
            fake_tracker,
            forge,
            journal_path=journal_path,
        )
        with open(journal_path, encoding="utf-8") as handle:
            events = [json.loads(line) for line in handle if line.strip()]
        unknown_events = [entry for entry in events if entry.get("event") == "branch_unknown"]
        self.assertEqual(len(unknown_events), 1)
        self.assertEqual(unknown_events[0]["repos"], [])


class BranchReadingsJournalTest(unittest.TestCase):
    """The pass journals the per-repo readings the status bar shows.

    Ticket 2307: the TUI status bar omits the default-branch segment
    because no snapshot field carries per-project branch state. The
    pass journals one `branch_readings` event with the word per repo
    (green/red/unreadable/unknown/running); `drive_status` surfaces
    it and the drive section carries it to the snapshot.
    """

    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory(prefix="korapy-branch-readings-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        os.environ["KORAPY_SESSIONS"] = os.path.join(self.tmp, "sessions")
        os.environ["KORAPY_STATE"] = os.path.join(self.tmp, "state")
        os.environ["KORAPY_CONFIG"] = os.path.join(self.tmp, "config")
        self.db = os.path.join(self.tmp, "board.sqlite")
        self.lock = os.path.join(self.tmp, "drive.lock")
        self.policies = os.path.join(self.tmp, "policies")
        os.makedirs(self.policies)

    def journaled_readings(self, rows, wants, fake_tracker, forge):
        store = stored(self.db, rows)
        self.addCleanup(store.close)
        self.journal_seq = getattr(self, "journal_seq", 0) + 1
        journal_path = os.path.join(self.tmp, f"journal-{self.journal_seq}.jsonl")
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", wants)],
            policy_dir=self.policies,
            fake_tracker=fake_tracker,
            launcher=FakeLauncher(),
            forge=forge,
            journal_path=journal_path,
            now=NOW,
        )
        self.assertEqual(code, 0)
        with open(journal_path, encoding="utf-8") as handle:
            events = [json.loads(line) for line in handle if line.strip()]
        readings = [entry for entry in events if entry.get("event") == "branch_readings"]
        self.assertEqual(len(readings), 1)
        return readings[0]["readings"]

    def readings_of(self, **forge_kwargs):
        fake_tracker = FakeTracker(
            [
                reading(repo=REPO, number=7, updated_at=1900.0),
                reading(repo=OTHER, number=8, updated_at=1900.0),
            ]
        )
        forge = FakeBranchForge(**forge_kwargs)
        return self.journaled_readings(
            [(REPO, 7, "open"), (OTHER, 8, "open")],
            [(REPO, 7, "start"), (OTHER, 8, "start")],
            fake_tracker,
            forge,
        )

    def test_red_and_green_journal_their_words(self):
        self.assertEqual(
            self.readings_of(red={REPO}, green={OTHER}),
            {REPO: "red", OTHER: "green"},
        )

    def test_unreadable_unknown_and_running_journal_their_words(self):
        fake_tracker = FakeTracker(
            [
                reading(repo=REPO, number=7, updated_at=1900.0),
                reading(repo=OTHER, number=8, updated_at=1900.0),
            ]
        )
        forge = FakeBranchForge(unreadable={REPO}, running={OTHER})
        got = self.journaled_readings(
            [(REPO, 7, "open"), (OTHER, 8, "open")],
            [(REPO, 7, "start"), (OTHER, 8, "start")],
            fake_tracker,
            forge,
        )
        self.assertEqual(got, {REPO: "unreadable", OTHER: "running"})
        unknown_forge = FakeBranchForge(unknown={REPO}, green={OTHER})
        got = self.journaled_readings(
            [(REPO, 7, "open"), (OTHER, 8, "open")],
            [(REPO, 7, "start"), (OTHER, 8, "start")],
            FakeTracker(
                [
                    reading(repo=REPO, number=7, updated_at=1900.0),
                    reading(repo=OTHER, number=8, updated_at=1900.0),
                ]
            ),
            unknown_forge,
        )
        self.assertEqual(got, {REPO: "unknown", OTHER: "green"})

    def test_branch_readings_maps_every_gate_verdict(self):
        self.assertEqual(drive.branch_readings(None), {})
        self.assertEqual(drive.branch_readings({}), {})
        self.assertEqual(
            drive.branch_readings(
                {
                    REPO: True,
                    OTHER: False,
                    "acme/null": None,
                    "acme/que": drive.BRANCH_UNKNOWN,
                    "acme/run": drive.BRANCH_RUNNING,
                }
            ),
            {
                REPO: "green",
                OTHER: "red",
                "acme/null": "unreadable",
                "acme/que": "unknown",
                "acme/run": "running",
            },
        )

    def test_branch_readings_names_an_unexpected_verdict_unreadable(self):
        self.assertEqual(drive.branch_readings({REPO: "bogus"}), {REPO: "unreadable"})


class BranchReadingsStatusTest(unittest.TestCase):
    """`drive_status` surfaces the last journaled readings map."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-branch-status-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.journal = os.path.join(self.tmp, "journal.jsonl")
        self.day = os.path.join(self.tmp, "starts.json")
        self.lock = os.path.join(self.tmp, "drive.lock")
        self.pause = os.path.join(self.tmp, "drive.pause")
        self.hard_pause = os.path.join(self.tmp, "drive.pause.hard")

    def write_journal(self, events):
        with open(self.journal, "w", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event) + "\n")

    def status(self):
        from korapy import drivestate

        return drivestate.drive_status(
            now=4600.0,
            max_starts=50,
            journal_path=self.journal,
            pause_path=self.pause,
            hard_pause_path=self.hard_pause,
            freeze_path=None,
            day_path=self.day,
            lock_path=self.lock,
        )

    def test_status_carries_no_readings_without_an_event(self):
        self.write_journal(
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1001.0, "exit": 0},
            ]
        )
        self.assertEqual(self.status()["branch_readings"], {})

    def test_status_carries_the_last_readings_event(self):
        self.write_journal(
            [
                {"event": "pass_start", "at": 1000.0},
                {
                    "event": "branch_readings",
                    "readings": {REPO: "green"},
                    "at": 1001.0,
                },
                {
                    "event": "branch_readings",
                    "readings": {REPO: "red", OTHER: "green"},
                    "at": 1002.0,
                },
                {"event": "pass_end", "at": 1003.0, "exit": 0},
            ]
        )
        self.assertEqual(self.status()["branch_readings"], {REPO: "red", OTHER: "green"})

    def test_status_ignores_a_malformed_readings_event(self):
        self.write_journal(
            [
                {"event": "pass_start", "at": 1000.0},
                {
                    "event": "branch_readings",
                    "readings": {REPO: "green"},
                    "at": 1001.0,
                },
                {"event": "branch_readings", "readings": ["not", "a", "map"], "at": 1002.0},
                {"event": "pass_end", "at": 1003.0, "exit": 0},
            ]
        )
        self.assertEqual(self.status()["branch_readings"], {REPO: "green"})

    def test_status_ignores_non_string_readings(self):
        self.write_journal(
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "branch_readings", "readings": {REPO: 5}, "at": 1001.0},
                {"event": "pass_end", "at": 1002.0, "exit": 0},
            ]
        )
        self.assertEqual(self.status()["branch_readings"], {})

    def test_status_drops_readings_from_an_earlier_pass(self):
        self.write_journal(
            [
                {"event": "pass_start", "at": 1000.0},
                {
                    "event": "branch_readings",
                    "readings": {REPO: "red"},
                    "at": 1001.0,
                },
                {"event": "pass_end", "at": 1002.0, "exit": 0},
                {"event": "pass_start", "at": 2000.0},
                {"event": "pass_end", "at": 2001.0, "exit": 0},
            ]
        )
        self.assertEqual(self.status()["branch_readings"], {})

    def test_status_prefers_the_current_pass_readings(self):
        self.write_journal(
            [
                {"event": "pass_start", "at": 1000.0},
                {
                    "event": "branch_readings",
                    "readings": {REPO: "red"},
                    "at": 1001.0,
                },
                {"event": "pass_end", "at": 1002.0, "exit": 0},
                {"event": "pass_start", "at": 2000.0},
                {
                    "event": "branch_readings",
                    "readings": {REPO: "green"},
                    "at": 2001.0,
                },
                {"event": "pass_end", "at": 2002.0, "exit": 0},
            ]
        )
        self.assertEqual(self.status()["branch_readings"], {REPO: "green"})


class BranchWordsAgreementTest(unittest.TestCase):
    """The TUI renders the server's reading words verbatim.

    `drive.BRANCH_READING_WORDS` owns the vocabulary; the status bar
    repeats it in Rust with a fail-closed fallback. This pins the two
    copies to agree, the way other cross-artifact copies are pinned:
    change the words on both sides together.
    """

    def test_tui_segment_repeats_the_server_words(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        text = (root / "tui" / "src" / "statusbar.rs").read_text(encoding="utf-8")
        self.assertIn(
            '"green" | "red" | "running" | "unknown" | "unreadable" => word,',
            text,
        )
        self.assertEqual(
            set(drive.BRANCH_READING_WORDS.values()),
            {"green", "red", "running", "unknown", "unreadable"},
        )


class BranchGreenAutoMergeTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory(prefix="korapy-branch-merge-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.sessions = os.path.join(self.tmp, "sessions")
        os.environ["KORAPY_SESSIONS"] = self.sessions
        os.environ["KORAPY_STATE"] = os.path.join(self.tmp, "state")
        os.environ["KORAPY_CONFIG"] = os.path.join(self.tmp, "config")
        self.db = os.path.join(self.tmp, "board.sqlite")
        self.lock = os.path.join(self.tmp, "drive.lock")
        self.policies = os.path.join(self.tmp, "policies")
        os.makedirs(self.policies)

    def test_red_blocks_auto_merge(self):
        from korapy import reviewrecord
        from tests.test_forge import FakeForge, make_pr
        from tests.test_reviewrecord import prove_reviewer
        from korapy.eligibility import LinkedPull

        HEAD = "b" * 40
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        leaf = prove_reviewer("app", 7, "reviewer-1", self.sessions)
        reviewrecord.write_record(
            "app",
            7,
            HEAD,
            reviewer="reviewer-1",
            author="worker-1",
            verdict="approve",
            findings=[],
            session=leaf,
            sessions_root=self.sessions,
        )
        fake = FakeForge(
            pulls=[
                make_pr(repo=REPO, number=9, base_sha="a" * 40, head_sha=HEAD, body="Closes #7")
            ],
            files={(REPO, 9): ("tests/test_x.py",)},
        )
        merged = []

        def merge_run(candidate):
            merged.append(candidate)
            return drive.MergeOutcome(merged=True, merge_sha="d" * 40)

        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(REPO, 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)]),
            launcher=FakeLauncher(),
            review_reader=lambda repo, number: {
                "repo": "app",
                "number": 7,
                "commit": HEAD,
                "reviewer": "reviewer-1",
                "author": "worker-1",
                "verdict": "approve",
                "findings": [],
            },
            index_for=lambda repo, budget, *, merged_since=None: (
                {7: (LinkedPull(number=9, state="open"),)},
                1,
                True,
            ),
            merge_run=merge_run,
            merge_auto=True,
            forge=FakeBranchForge(red={REPO}),
            now=NOW,
        )
        _ = fake
        self.assertEqual(code, 0)
        self.assertEqual(merged, [])
        self.assertIn("default branch", err.getvalue())

    def test_unreadable_blocks_auto_merge(self):
        from korapy import reviewrecord
        from tests.test_reviewrecord import prove_reviewer
        from korapy.eligibility import LinkedPull

        HEAD = "b" * 40
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        leaf = prove_reviewer("app", 7, "reviewer-1", self.sessions)
        reviewrecord.write_record(
            "app",
            7,
            HEAD,
            reviewer="reviewer-1",
            author="worker-1",
            verdict="approve",
            findings=[],
            session=leaf,
            sessions_root=self.sessions,
        )
        merged = []

        def merge_run(candidate):
            merged.append(candidate)
            return drive.MergeOutcome(merged=True, merge_sha="d" * 40)

        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(REPO, 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)]),
            launcher=FakeLauncher(),
            review_reader=lambda repo, number: {
                "repo": "app",
                "number": 7,
                "commit": HEAD,
                "reviewer": "reviewer-1",
                "author": "worker-1",
                "verdict": "approve",
                "findings": [],
            },
            index_for=lambda repo, budget, *, merged_since=None: (
                {7: (LinkedPull(number=9, state="open"),)},
                1,
                True,
            ),
            merge_run=merge_run,
            merge_auto=True,
            forge=FakeBranchForge(unreadable={REPO}),
            now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(merged, [])
        self.assertIn("default branch", err.getvalue())

    def _merge_harness(self, forge):
        from korapy import reviewrecord
        from tests.test_reviewrecord import prove_reviewer
        from korapy.eligibility import LinkedPull

        HEAD = "b" * 40
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        leaf = prove_reviewer("app", 7, "reviewer-1", self.sessions)
        reviewrecord.write_record(
            "app",
            7,
            HEAD,
            reviewer="reviewer-1",
            author="worker-1",
            verdict="approve",
            findings=[],
            session=leaf,
            sessions_root=self.sessions,
        )
        merged = []

        def merge_run(candidate):
            merged.append(candidate)
            return drive.MergeOutcome(merged=True, merge_sha="d" * 40)

        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(REPO, 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)]),
            launcher=FakeLauncher(),
            review_reader=lambda repo, number: {
                "repo": "app",
                "number": 7,
                "commit": HEAD,
                "reviewer": "reviewer-1",
                "author": "worker-1",
                "verdict": "approve",
                "findings": [],
            },
            index_for=lambda repo, budget, *, merged_since=None: (
                {7: (LinkedPull(number=9, state="open"),)},
                1,
                True,
            ),
            merge_run=merge_run,
            merge_auto=True,
            forge=forge,
            now=NOW,
        )
        return code, out, err, merged

    def test_green_allows_auto_merge(self):
        code, _out, err, merged = self._merge_harness(FakeBranchForge(green={REPO}))
        self.assertEqual(code, 0)
        self.assertEqual(len(merged), 1)
        self.assertNotIn("default branch", err.getvalue())

    def test_unknown_allows_auto_merge(self):
        code, _out, err, merged = self._merge_harness(FakeBranchForge(unknown={REPO}))
        self.assertEqual(code, 0)
        self.assertEqual(len(merged), 1)
        self.assertNotIn("auto-merge paused", err.getvalue())

    def test_running_allows_auto_merge(self):
        code, _out, err, merged = self._merge_harness(FakeBranchForge(running={REPO}))
        self.assertEqual(code, 0)
        self.assertEqual(len(merged), 1)
        self.assertNotIn("auto-merge paused", err.getvalue())

    def test_red_blocks_only_that_repo_merge(self):
        from tests.test_forge import FakeForge

        fake = FakeForge(branch_green={REPO: False, OTHER: True})
        result, calls = drive.branch_green_map([REPO, OTHER], fake, cache={})
        self.assertEqual(result, {REPO: False, OTHER: True})
        self.assertEqual(calls, 2)


def check_runs_payload(*runs):
    """A check-runs answer from (status, conclusion) pairs."""
    return {
        "total_count": len(runs),
        "check_runs": [{"status": status, "conclusion": conclusion} for status, conclusion in runs],
    }


class DefaultBranchGreenAdapterTest(unittest.TestCase):
    def run_branch(
        self,
        branch="master",
        state="success",
        posted=0,
        runs=(),
        pages=None,
        status_states=None,
    ):
        calls = []
        posted_statuses = (
            [{"state": name} for name in status_states]
            if status_states is not None
            else [{"state": "success"}] * posted
        )

        def run(args):
            calls.append(list(args))
            key = tuple(args)
            if key == ("api", "repos/acme/app", "--jq", ".default_branch"):
                return branch
            if key == ("api", "repos/acme/app/commits/master/status"):
                return json.dumps({"state": state, "statuses": posted_statuses})
            wanted = [list(runs)] if pages is None else [list(page) for page in pages]
            for index, page_runs in enumerate(wanted, start=1):
                if key == (
                    "api",
                    f"repos/acme/app/commits/master/check-runs?per_page=100&page={index}",
                ):
                    return json.dumps(check_runs_payload(*page_runs))
            raise AssertionError(f"unexpected call {args}")

        result = ghforge.GithubForge(run).default_branch_green("acme/app")
        return result, calls

    def test_success_with_no_checks_is_green(self):
        green, calls = self.run_branch(state="success", posted=1, runs=())
        self.assertTrue(green)
        self.assertEqual(len(calls), 3)

    def test_success_with_passing_runs_is_green(self):
        green, calls = self.run_branch(
            state="success",
            posted=2,
            runs=[("completed", "success"), ("completed", "neutral"), ("completed", "skipped")],
        )
        self.assertTrue(green)
        self.assertEqual(len(calls), 3)

    def test_success_with_pending_run_is_running(self):
        green, _ = self.run_branch(
            state="success",
            posted=1,
            runs=[("completed", "success"), ("in_progress", None)],
        )
        self.assertIs(green, forgeiface.RUNNING)

    def test_all_runs_in_progress_is_running(self):
        green, _ = self.run_branch(
            state="success",
            posted=1,
            runs=[("queued", None), ("in_progress", None)],
        )
        self.assertIs(green, forgeiface.RUNNING)

    def test_known_in_flight_statuses_read_as_running(self):
        for status in ("queued", "in_progress", "waiting", "requested", "pending"):
            with self.subTest(status=status):
                self.assertIsNone(
                    ghforge._check_runs_green(check_runs_payload((status, None)), "acme/app")
                )

    def test_bogus_run_status_is_forge_error(self):
        with self.assertRaises(forgeiface.ForgeError):
            self.run_branch(state="success", posted=1, runs=[("bogus", None)])

    def test_mixed_bogus_and_red_page_raises_either_way(self):
        red_first = check_runs_payload(("completed", "failure"), ("bogus", None))
        with self.assertRaises(forgeiface.ForgeError):
            ghforge._check_runs_green(red_first, "acme/app")
        bogus_first = check_runs_payload(("bogus", None), ("completed", "failure"))
        with self.assertRaises(forgeiface.ForgeError):
            ghforge._check_runs_green(bogus_first, "acme/app")

    def test_success_with_failing_run_is_red(self):
        green, _ = self.run_branch(
            state="success",
            posted=1,
            runs=[("completed", "success"), ("completed", "failure")],
        )
        self.assertFalse(green)

    def test_failing_run_plus_running_runs_is_red(self):
        green, _ = self.run_branch(
            state="success",
            posted=1,
            runs=[("in_progress", None), ("completed", "failure"), ("queued", None)],
        )
        self.assertFalse(green)

    def test_failure_with_green_runs_is_red(self):
        green, calls = self.run_branch(state="failure", posted=2, runs=[("completed", "success")])
        self.assertFalse(green)
        self.assertEqual(len(calls), 2)

    def test_error_with_green_runs_is_red(self):
        green, calls = self.run_branch(state="error", posted=1, runs=[("completed", "success")])
        self.assertFalse(green)
        self.assertEqual(len(calls), 2)

    def test_pending_with_posted_successes_is_unknown(self):
        green, calls = self.run_branch(state="pending", posted=2, runs=())
        self.assertIsNone(green)
        self.assertEqual(len(calls), 3)

    def test_pending_with_a_posted_failure_is_red(self):
        green, calls = self.run_branch(
            state="pending", status_states=["success", "failure"], runs=()
        )
        self.assertFalse(green)
        self.assertEqual(len(calls), 2)

    def test_pending_with_only_posted_pending_is_unknown(self):
        green, calls = self.run_branch(
            state="pending", status_states=["pending", "pending"], runs=()
        )
        self.assertIsNone(green)
        self.assertEqual(len(calls), 3)

    def test_running_head_does_not_read_the_previous_commit(self):
        green, calls = self.run_branch(
            state="pending",
            posted=0,
            runs=[("in_progress", None)],
        )
        self.assertIs(green, forgeiface.RUNNING)
        self.assertEqual(len(calls), 3)

    def test_pending_without_statuses_defers_to_passing_runs(self):
        green, calls = self.run_branch(state="pending", posted=0, runs=[("completed", "success")])
        self.assertTrue(green)
        self.assertEqual(len(calls), 3)

    def test_pending_without_statuses_and_failing_run_is_red(self):
        green, _ = self.run_branch(state="pending", posted=0, runs=[("completed", "failure")])
        self.assertFalse(green)

    def test_pending_without_statuses_or_runs_is_unknown(self):
        green, calls = self.run_branch(state="pending", posted=0, runs=())
        self.assertIsNone(green)
        self.assertEqual(len(calls), 3)

    def test_no_signal_shapes(self):
        """Empty, all-running, one-red and all-green check-run lists.

        With a pending status carrying no posted statuses the runs
        decide: no runs at all is unknown (never pauses), running
        runs with no completed red are running (never pauses), a
        completed red is red, and all green is green.
        """
        cases = [
            ((), None),
            ([("in_progress", None), ("queued", None)], forgeiface.RUNNING),
            ([("completed", "success"), ("completed", "failure")], False),
            ([("completed", "success"), ("completed", "neutral")], True),
        ]
        for runs, want in cases:
            with self.subTest(runs=runs):
                green, _ = self.run_branch(state="pending", posted=0, runs=runs)
                self.assertIs(green, want)

    def test_success_without_runs_is_unknown(self):
        green, calls = self.run_branch(state="success", posted=0, runs=())
        self.assertIsNone(green)
        self.assertEqual(len(calls), 3)

    def test_empty_page_is_true_but_zero_total_defers_to_status(self):
        """An empty check-runs page reads True; zero runs defer to status.

        The page helper is vacuously green on an empty list, while the
        gate maps zero runs across all pages to None: a posted success
        still reads green, and only a head with no status signal either
        reads as unknown (never pausing the gate).
        """
        self.assertTrue(ghforge._check_runs_green({"check_runs": []}, "acme/app"))
        green, _ = self.run_branch(state="success", posted=1, runs=())
        self.assertTrue(green)
        unknown, _ = self.run_branch(state="pending", posted=0, runs=())
        self.assertIsNone(unknown)

    def test_expected_without_statuses_defers_to_runs(self):
        green, _ = self.run_branch(state="expected", posted=0, runs=[("completed", "success")])
        self.assertTrue(green)

    def test_pending_without_status_list_is_forge_error(self):
        def run(args):
            key = tuple(args)
            if key == ("api", "repos/acme/app", "--jq", ".default_branch"):
                return "master"
            if key == ("api", "repos/acme/app/commits/master/status"):
                return json.dumps({"state": "pending"})
            raise AssertionError(f"unexpected call {args}")

        with self.assertRaises(forgeiface.ForgeError):
            ghforge.GithubForge(run).default_branch_green("acme/app")

    def test_pending_with_opaque_total_count_is_forge_error(self):
        def run(args):
            key = tuple(args)
            if key == ("api", "repos/acme/app", "--jq", ".default_branch"):
                return "master"
            if key == ("api", "repos/acme/app/commits/master/status"):
                return json.dumps({"state": "pending", "total_count": 2})
            raise AssertionError(f"unexpected call {args}")

        with self.assertRaises(forgeiface.ForgeError):
            ghforge.GithubForge(run).default_branch_green("acme/app")

    def test_success_without_status_list_is_forge_error(self):
        def run(args):
            key = tuple(args)
            if key == ("api", "repos/acme/app", "--jq", ".default_branch"):
                return "master"
            if key == ("api", "repos/acme/app/commits/master/status"):
                return json.dumps({"state": "success"})
            if key == (
                "api",
                "repos/acme/app/commits/master/check-runs?per_page=100&page=1",
            ):
                return json.dumps(check_runs_payload())
            raise AssertionError(f"unexpected call {args}")

        with self.assertRaises(forgeiface.ForgeError):
            ghforge.GithubForge(run).default_branch_green("acme/app")

    def test_full_first_page_reads_the_second(self):
        first = [("completed", "success")] * 100
        green, calls = self.run_branch(state="success", posted=1, pages=[first, []])
        self.assertTrue(green)
        self.assertEqual(len(calls), 4)

    def test_red_run_past_the_first_page_is_red(self):
        first = [("completed", "success")] * 100
        green, calls = self.run_branch(
            state="success", posted=1, pages=[first, [("completed", "failure")]]
        )
        self.assertFalse(green)
        self.assertEqual(len(calls), 4)

    def test_red_first_page_skips_the_second(self):
        first = [("completed", "failure")] + [("completed", "success")] * 99
        green, calls = self.run_branch(
            state="success", posted=1, pages=[first, [("completed", "success")]]
        )
        self.assertFalse(green)
        self.assertEqual(len(calls), 3)

    def test_running_first_page_reads_the_second(self):
        first = [("in_progress", None)] * 100
        green, calls = self.run_branch(state="success", posted=1, pages=[first, []])
        self.assertIs(green, forgeiface.RUNNING)
        self.assertEqual(len(calls), 4)

    def test_red_run_past_a_running_first_page_is_red(self):
        first = [("in_progress", None)] * 100
        green, calls = self.run_branch(
            state="success", posted=1, pages=[first, [("completed", "failure")]]
        )
        self.assertFalse(green)
        self.assertEqual(len(calls), 4)

    def test_branch_name_is_read_fresh_each_gate_read(self):
        calls = []

        def run(args):
            calls.append(list(args))
            key = tuple(args)
            if key == ("api", "repos/acme/app", "--jq", ".default_branch"):
                return "master"
            if key == ("api", "repos/acme/app/commits/master/status"):
                return json.dumps({"state": "success", "statuses": [{"state": "success"}]})
            if key == (
                "api",
                "repos/acme/app/commits/master/check-runs?per_page=100&page=1",
            ):
                return json.dumps(check_runs_payload())
            raise AssertionError(f"unexpected call {args}")

        gate = ghforge.GithubForge(run)
        self.assertTrue(gate.default_branch_green("acme/app"))
        self.assertTrue(gate.default_branch_green("acme/app"))
        branch_reads = [
            call for call in calls if call == ["api", "repos/acme/app", "--jq", ".default_branch"]
        ]
        self.assertEqual(len(branch_reads), 2)
        self.assertEqual(len(calls), 6)

    def test_bad_check_runs_shape_is_forge_error(self):
        def run(args):
            key = tuple(args)
            if key == ("api", "repos/acme/app", "--jq", ".default_branch"):
                return "master"
            if key == ("api", "repos/acme/app/commits/master/status"):
                return json.dumps({"state": "success"})
            if key == (
                "api",
                "repos/acme/app/commits/master/check-runs?per_page=100&page=1",
            ):
                return json.dumps({"check_runs": [{"status": "completed"}]})
            raise AssertionError(f"unexpected call {args}")

        with self.assertRaises(forgeiface.ForgeError):
            ghforge.GithubForge(run).default_branch_green("acme/app")

    def test_bad_repo_is_forge_error(self):
        with self.assertRaises(forgeiface.ForgeError):
            ghforge.GithubForge(lambda args: "").default_branch_green("not-a-repo")

    def test_runner_failure_is_forge_error(self):
        def run(args):
            raise RuntimeError("boom")

        with self.assertRaises(forgeiface.ForgeError):
            ghforge.GithubForge(run).default_branch_green("acme/app")

    def test_branch_map_caches_one_read_per_repo(self):
        from tests.test_forge import FakeForge

        fake = FakeForge(branch_green={REPO: True, OTHER: False})
        cache: dict = {}
        first, first_calls = drive.branch_green_map([REPO, OTHER], fake, cache=cache)
        second, second_calls = drive.branch_green_map([REPO, OTHER], fake, cache=cache)
        self.assertEqual(first, {REPO: True, OTHER: False})
        self.assertEqual(second, first)
        self.assertEqual(first_calls, 2)
        self.assertEqual(second_calls, 0)
        self.assertEqual(sorted(fake.branch_requested), [REPO, OTHER])

    def test_branch_map_unreadable_is_none(self):
        from tests.test_forge import FakeForge

        fake = FakeForge()
        result, calls = drive.branch_green_map([REPO], fake, cache={})
        self.assertEqual(result, {REPO: None})
        self.assertEqual(calls, 1)

    def test_branch_map_unknown_is_sentinel(self):
        from tests.test_forge import FakeForge

        fake = FakeForge(branch_green={REPO: None})
        cache: dict = {}
        result, calls = drive.branch_green_map([REPO], fake, cache=cache)
        self.assertEqual(result, {REPO: drive.BRANCH_UNKNOWN})
        self.assertEqual(calls, 1)
        again, again_calls = drive.branch_green_map([REPO], fake, cache=cache)
        self.assertEqual(again, {REPO: drive.BRANCH_UNKNOWN})
        self.assertEqual(again_calls, 0)

    def test_branch_map_running_is_sentinel(self):
        from tests.test_forge import FakeForge

        fake = FakeForge(branch_green={REPO: forgeiface.RUNNING})
        cache: dict = {}
        result, calls = drive.branch_green_map([REPO], fake, cache=cache)
        self.assertEqual(result, {REPO: drive.BRANCH_RUNNING})
        self.assertEqual(calls, 1)
        again, again_calls = drive.branch_green_map([REPO], fake, cache=cache)
        self.assertEqual(again, {REPO: drive.BRANCH_RUNNING})
        self.assertEqual(again_calls, 0)


def check_run_entry(
    name,
    status="completed",
    conclusion="success",
    app="ci",
    run_id=1,
    head_sha="a" * 40,
    completed_at="2026-12-01T00:00:00+00:00",
):
    """One canned check-runs entry with per-job identity."""
    return {
        "id": run_id,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
        "name": name,
        "html_url": f"https://example.com/acme/app/actions/runs/{run_id}",
        "completed_at": completed_at,
        "app": {"slug": app},
    }


def branch_checks_run(pages, branch="master"):
    """A `gh` runner fake serving canned check-runs pages."""
    calls = []

    def run(args):
        calls.append(list(args))
        key = tuple(args)
        if key == ("api", "repos/acme/app", "--jq", ".default_branch"):
            return branch
        for index, page in enumerate(pages, start=1):
            if key == (
                "api",
                f"repos/acme/app/commits/master/check-runs?per_page=100&page={index}",
            ):
                return json.dumps({"total_count": len(page), "check_runs": page})
        raise AssertionError(f"unexpected call {args}")

    return run, calls


class BranchChecksAdapterTest(unittest.TestCase):
    def checks(self, pages):
        run, calls = branch_checks_run(pages)
        result = ghforge.GithubForge(run).branch_checks("acme/app")
        return result, calls

    def test_red_beside_running_reads_red(self):
        result, _ = self.checks(
            [
                [
                    check_run_entry("tests", conclusion="failure", run_id=101),
                    check_run_entry(
                        "lint",
                        status="in_progress",
                        conclusion=None,
                        run_id=102,
                        completed_at=None,
                    ),
                ]
            ]
        )
        self.assertTrue(result.complete)
        (failed,) = result.checks
        self.assertEqual(failed.repo, "acme/app")
        self.assertEqual(failed.workflow, "ci")
        self.assertEqual(failed.check, "tests")
        self.assertEqual(failed.conclusion, "failure")
        self.assertEqual(failed.head_sha, "a" * 40)
        self.assertEqual(failed.run_url, "https://example.com/acme/app/actions/runs/101")
        self.assertEqual(failed.run_id, 101)

    def test_red_beside_running_across_pages_reads_red(self):
        running = [
            check_run_entry(
                f"slow-{i}",
                status="in_progress",
                conclusion=None,
                run_id=1000 + i,
                completed_at=None,
            )
            for i in range(100)
        ]
        red = check_run_entry("tests", conclusion="failure", run_id=101)
        tail = [
            check_run_entry(
                "lint",
                status="in_progress",
                conclusion=None,
                run_id=9999,
                completed_at=None,
            )
        ]
        red_first = [[red] + running[:99], tail]
        red_last = [running, [red]]
        for pages in (red_first, red_last):
            with self.subTest(pages=[len(page) for page in pages]):
                result, _ = self.checks(pages)
                self.assertTrue(result.complete)
                self.assertEqual([check.check for check in result.checks], ["tests"])

    def test_passed_rerun_beside_failed_attempt_stays_red(self):
        old = check_run_entry(
            "tests",
            conclusion="failure",
            run_id=101,
            completed_at="2026-12-01T00:00:00+00:00",
        )
        new = check_run_entry(
            "tests",
            conclusion="success",
            run_id=102,
            completed_at="2026-12-01T01:00:00+00:00",
        )
        for pages in ([[old, new]], [[new, old]]):
            with self.subTest(order=[run["id"] for run in pages[0]]):
                result, _ = self.checks(pages)
                self.assertTrue(result.complete)
                (failed,) = result.checks
                self.assertEqual(failed.run_id, 101)
                self.assertEqual(failed.conclusion, "failure")

    def test_failed_rerun_beside_passed_attempt_stays_red(self):
        old = check_run_entry(
            "tests",
            conclusion="success",
            run_id=101,
            completed_at="2026-12-01T00:00:00+00:00",
        )
        new = check_run_entry(
            "tests",
            conclusion="failure",
            run_id=102,
            completed_at="2026-12-01T01:00:00+00:00",
        )
        result, _ = self.checks([[old, new]])
        self.assertTrue(result.complete)
        (failed,) = result.checks
        self.assertEqual(failed.run_id, 102)

    def test_running_rerun_never_beats_a_completed_failure(self):
        failed = check_run_entry(
            "tests",
            conclusion="failure",
            run_id=101,
            completed_at="2026-12-01T00:00:00+00:00",
        )
        rerun = check_run_entry(
            "tests",
            status="in_progress",
            conclusion=None,
            run_id=102,
            completed_at=None,
        )
        for pages in ([[failed, rerun]], [[rerun, failed]]):
            with self.subTest(order=[run["id"] for run in pages[0]]):
                result, _ = self.checks(pages)
                self.assertTrue(result.complete)
                self.assertEqual([check.run_id for check in result.checks], [101])

    def test_same_job_name_under_two_workflows_keys_separately(self):
        red = check_run_entry("tests", app="ci-a", conclusion="failure", run_id=101)
        green = check_run_entry("tests", app="ci-b", conclusion="success", run_id=202)
        result, _ = self.checks([[red, green]])
        self.assertTrue(result.complete)
        (failed,) = result.checks
        self.assertEqual(failed.workflow, "ci-a")

    def test_green_head_lists_nothing_complete(self):
        result, calls = self.checks([[check_run_entry("tests", conclusion="success", run_id=101)]])
        self.assertTrue(result.complete)
        self.assertEqual(list(result.checks), [])
        self.assertEqual(len(calls), 2)

    def test_empty_head_lists_nothing_complete(self):
        result, _ = self.checks([[]])
        self.assertTrue(result.complete)
        self.assertEqual(list(result.checks), [])

    def test_truncated_listing_reports_incomplete_with_red_seen_so_far(self):
        green_page = [check_run_entry(f"job-{i}", run_id=1000 + i) for i in range(100)]
        pages = [list(green_page) for _ in range(5)]
        pages[2][7] = check_run_entry(
            "tests",
            conclusion="failure",
            run_id=4242,
            completed_at="2026-12-01T02:00:00+00:00",
        )
        result, calls = self.checks(pages)
        self.assertFalse(result.complete)
        self.assertEqual([check.check for check in result.checks], ["tests"])
        check_calls = [call for call in calls if "check-runs" in call[1]]
        self.assertEqual(len(check_calls), 5)

    def test_red_past_the_page_bound_lists_nothing_and_reports_incomplete(self):
        green_page = [check_run_entry(f"job-{i}", run_id=1000 + i) for i in range(100)]
        pages = [list(green_page) for _ in range(5)]
        pages.append(
            [
                check_run_entry(
                    "tests",
                    conclusion="failure",
                    run_id=4242,
                    completed_at="2026-12-01T02:00:00+00:00",
                )
            ]
        )
        result, calls = self.checks(pages)
        self.assertFalse(result.complete)
        self.assertEqual(list(result.checks), [])
        check_calls = [call for call in calls if "check-runs" in call[1]]
        self.assertEqual(len(check_calls), 5)

    def test_malformed_entries_are_forge_error(self):
        good = check_run_entry("tests", run_id=101)
        bads = [
            dict(good, id="101"),
            dict(good, head_sha="short"),
            dict(good, status="bogus"),
            dict(good, conclusion=None),
            dict(good, name=""),
            dict(good, html_url=""),
            dict(good, completed_at="not-a-time"),
        ]
        for bad in bads:
            with self.subTest(bad={k: bad[k] for k in ("id", "head_sha", "status", "name")}):
                run, _ = branch_checks_run([[bad]])
                with self.assertRaises(forgeiface.ForgeError):
                    ghforge.GithubForge(run).branch_checks("acme/app")
        with self.subTest(bad="check_runs-not-a-list"):
            run, _ = branch_checks_run([None])
            with self.assertRaises(forgeiface.ForgeError):
                ghforge.GithubForge(run).branch_checks("acme/app")

    def test_bad_repo_is_forge_error(self):
        with self.assertRaises(forgeiface.ForgeError):
            ghforge.GithubForge(lambda args: "").branch_checks("not-a-repo")

    def test_runner_failure_is_forge_error(self):
        def run(args):
            raise RuntimeError("boom")

        with self.assertRaises(forgeiface.ForgeError):
            ghforge.GithubForge(run).branch_checks("acme/app")


if __name__ == "__main__":
    unittest.main()
