"""`korapy board sweep`: the drift moves listed and written on demand.

Plan mode lists every out-of-step card without writing; apply mode
runs the board step uncapped until a round fixes nothing. Fakes only:
a scripted board tracker plus a real board store on a scratch file,
no ``gh``, no network, no real state dir.
"""

import contextlib
import io
import os
import tempfile
import unittest
from collections.abc import Iterable
from unittest import mock

from korapy import board, boardcli, boardstatus, drive, registry, repomaps, settings, sync, units
from korapy import tracker as iface
from korapy import projects as projects_mod
from korapy.github.board import BoardSchema, FieldDef
from korapy.trackers import SetupEntry
from tests.test_drive_claims import drive_pass
from tests.test_tracker import reading


REPO = "example/demo"
T0 = 1_800_000_100.0

IDS = {
    boardstatus.AVAILABLE: "opt-a",
    boardstatus.CLAIMED: "opt-c",
    boardstatus.REVIEW: "opt-r",
    boardstatus.DONE: "opt-d",
}

OPTIONS = {"opt-a": "Available", "opt-c": "Claimed", "opt-r": "In review", "opt-d": "Done"}


def schema():
    return BoardSchema(
        project_id="PVT_1",
        fields={"board_status": FieldDef(id="F_wf", kind="single_select", options=dict(OPTIONS))},
    )


def card(number, state="open", status="", updated_at=T0, **over):
    params = {"repo": REPO, "number": number, "state": state, "updated_at": updated_at}
    if status or "extra" not in over:
        params["extra"] = {"board_status": status} if status else {}
    params.update(over)
    return reading(**params)


class FakeBoardTracker:
    """A scripted board tracker: poll pages, pulls, recorded writes."""

    board_poll_pages = 5

    def __init__(
        self,
        items,
        *,
        limit=20,
        adopt_limit=20,
        ids=None,
        pulls=None,
        added: Iterable[str] = (),
        refused=(),
        stopped=None,
        write_errors=None,
        schema_error=None,
        poll_error=None,
        pulls_error=None,
        pages=None,
    ):
        self._items = list(items)
        self._pages = pages
        self.board_status_limit = limit
        self.board_adopt_limit = adopt_limit
        self.board_status_ids = dict(ids) if ids is not None else dict(IDS)
        self.pulls = dict(pulls or {})
        self.added: list[str] = list(added)
        self.refused = list(refused)
        self.stopped = stopped
        self.write_errors = dict(write_errors or {})
        self.schema_error = schema_error
        self.poll_error = poll_error
        self.pulls_error = pulls_error
        self.writes = []
        self.write_option_calls = []
        self.adopt_calls = []
        self.pulls_calls = []

    def board_schema(self):
        if self.schema_error is not None:
            raise self.schema_error
        return schema()

    def poll(self, found_schema, *, after=None, max_pages=5, stored=None):
        if self.poll_error is not None:
            raise self.poll_error
        if self._pages is not None:
            for token, items, resume in self._pages:
                if token == after:
                    return list(items), resume
            raise AssertionError(f"unexpected poll cursor {after!r}")
        return list(self._items), None

    def pulls_index(self, repo, max_calls, *, merged_since=None):
        self.pulls_calls.append((repo, max_calls))
        if self.pulls_error is not None:
            raise self.pulls_error
        by_issue = {}
        for (key_repo, number), linked in self.pulls.items():
            if key_repo == repo:
                by_issue[number] = list(linked)
        return iface.PullsIndex(by_issue, 1, True)

    def write_option(self, repo, number, option_id):
        self.writes.append((repo, number, option_id))
        self.write_option_calls.append((repo, number, option_id))
        if (repo, number) in self.write_errors:
            raise self.write_errors[(repo, number)]

    def adopt_missing(self, project_id, repo, present, *, limit, now):
        self.adopt_calls.append((project_id, repo, set(present), limit))
        if limit is not None and limit <= 0:
            return iface.BoardAdopt((), (), (), None)
        # NOTE: BoardAdopt is (added, kept, refused, stopped): refused
        # lines ride third, kept stays empty in this fake.
        if not hasattr(self, "_adopted_done"):
            # Typed: `name in <untyped set>` reads as always true.
            self._adopted_done: set[str] = set()
        present_numbers = {number for key_repo, number in present if key_repo == repo}
        added = []
        for name in self.added:
            key_repo, _, number = name.rpartition("#")
            if (
                key_repo != repo
                or not number.isdigit()
                or int(number) in present_numbers
                or name in self._adopted_done
            ):
                continue
            added.append(name)
            self._adopted_done.add(name)
            if limit is not None and len(added) >= limit:
                break
        return iface.BoardAdopt(tuple(added), (), tuple(self.refused), self.stopped)


class FakePassTracker(FakeBoardTracker):
    """The board tracker a whole claiming pass syncs through."""

    def item(self, repo, number):
        for found in self._items:
            if (found.repo, found.number) == (repo, number):
                return found
        raise iface.TrackerError(f"unknown item {repo}#{number}")

    def changes(self, repo, cursor):
        return [], None

    def write(self, repo, number, field, value):
        """The mirror drain's outbox push: accepted, nothing kept."""


class OpenLock:
    """A free drive lock: the default seam for sweep tests not about locking."""

    def __init__(self):
        self.paths = []

    def __call__(self, path):
        self.paths.append(path)
        return contextlib.nullcontext()


class WatchingBoardTracker(FakeBoardTracker):
    """Records whether the drive lock was held while the poll ran."""

    def __init__(self, items, *, lock, seen, **over):
        super().__init__(items, **over)
        self._lock = lock
        self._seen = seen

    def poll(self, found_schema, *, after=None, max_pages=5, stored=None):
        self._seen["held"] = self._lock.held
        return super().poll(found_schema, after=after, max_pages=max_pages, stored=stored)


class NoAdoptTracker(FakeBoardTracker):
    """A board tracker with no adopt seam: missing issues are refused."""

    adopt_missing = None  # type: ignore[assignment]


class NeverAppearingTracker(FakeBoardTracker):
    """An adopt that never lands: every round looks like progress.

    The poll never shows the adopted issue, so the sweep would loop
    forever without the round cap.
    """

    def poll(self, found_schema, *, after=None, max_pages=5, stored=None):
        return [], None

    def adopt_missing(self, project_id, repo, present, *, limit, now):
        self.adopt_calls.append((project_id, repo, set(present), limit))
        return iface.BoardAdopt((f"{repo}#8",), (), (), None)


_DEFAULT_LOCK = object()


def entry(name="app", tracker_repo=REPO, variant="board"):
    return SetupEntry(
        name=name,
        tracker_repo=tracker_repo,
        operators=["alice"],
        variant=variant,
        board=object(),
        max_pages=5,
        adopt_limit=20,
    )


class SweepCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-board-sweep-")
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "board.sqlite")
        with open(os.path.join(self.tmp.name, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "app"\n[repo.tracker]\nrepo = "example/demo"\n'
                '[repo.clone]\npath = "app"\n'
                '[[repo]]\nname = "api"\n[repo.tracker]\nrepo = "example/api"\n'
                '[repo.clone]\npath = "api"\n'
            )
        self.out = io.StringIO()
        self.err = io.StringIO()

    def open_store(self):
        return board.open_store(self.path)

    def seed(self, number, state="open"):
        store = board.open_store(self.path)
        try:
            store.upsert_item(
                board.Item(
                    repo=REPO,
                    number=number,
                    title="Title",
                    body="Body",
                    state=state,
                    author="alice",
                    url="https://example.com/x",
                    tracker_updated_at=T0,
                ),
                operators=["alice"],
                now=T0,
            )
        finally:
            store.close()

    def claim(self, number, agent="agent-1"):
        store = board.open_store(self.path)
        try:
            store.claim(REPO, number, agent, "host-1", now=T0)
        finally:
            store.close()

    def sweep(
        self,
        entries,
        trackers,
        *,
        plan=True,
        names=None,
        live=None,
        lock=_DEFAULT_LOCK,
        lock_path="/state/drive.lock",
        production_live=False,
    ):
        table = {candidate.name: tracker for candidate, tracker in zip(entries, trackers)}

        def entry_factory(name):
            for candidate in entries:
                if candidate.name == name:
                    return candidate
            raise ValueError(f"unknown repo {name!r}")

        if lock is _DEFAULT_LOCK:
            lock = OpenLock()
        return boardcli.sweep_root(
            self.tmp.name,
            names if names is not None else [entry.name for entry in entries],
            entry_factory=entry_factory,
            tracker_factory=lambda entry: table[entry.name],
            open_store=self.open_store,
            out=self.out,
            err=self.err,
            now=T0,
            plan=plan,
            live=live,
            lock=lock,
            lock_path=lock_path,
            production_live=production_live,
        )


class PlanTest(SweepCase):
    def test_clean_board_plans_nothing_and_exits_zero(self):
        self.seed(7)
        code = self.sweep([entry()], [FakeBoardTracker([card(7, status="Available")])], plan=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.out.getvalue(), "")

    def test_drifted_card_lists_its_state_and_move_and_exits_one(self):
        self.seed(7, state="closed")
        code = self.sweep(
            [entry()],
            [FakeBoardTracker([card(7, state="closed", status="Available")])],
            plan=True,
        )
        self.assertEqual(code, 1)
        text = self.out.getvalue()
        self.assertIn(f"{REPO}#7: state closed, set Status to 'Done'", text)

    def test_missing_open_issue_lists_an_add_move(self):
        self.seed(8)
        code = self.sweep([entry()], [FakeBoardTracker([card(7, status="Available")])], plan=True)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#8: state open, add to board", self.out.getvalue())

    def test_plan_writes_nothing(self):
        self.seed(7, state="closed")
        tracker = FakeBoardTracker([card(7, state="closed", status="Available")])
        self.sweep([entry()], [tracker], plan=True)
        self.assertEqual(tracker.writes, [])
        store = board.open_store(self.path)
        try:
            self.assertEqual(store.drift_flags(), [])
        finally:
            store.close()

    def test_unreachable_tracker_exits_three(self):
        code = self.sweep(
            [entry()],
            [FakeBoardTracker([], poll_error=iface.TrackerError("boom"))],
            plan=True,
        )
        self.assertEqual(code, 3)
        self.assertIn("boom", self.err.getvalue())

    def test_broken_schema_age_setting_exits_four(self):
        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "many"}):
            code = self.sweep([entry()], [FakeBoardTracker([])], plan=True)
        self.assertEqual(code, 4)
        self.assertIn("KORAPY_BOARD_SCHEMA_MAX_AGE_S", self.err.getvalue())

    def test_schema_age_failure_in_plan_exits_four(self):
        # The schema-age read itself fails (the entry resolved fine):
        # the plan reports a usage line, never an outage line.
        with mock.patch.object(
            sync,
            "cached_board_schema",
            side_effect=settings.SettingsError("board.schema_max_age_s is broken"),
        ):
            code = self.sweep([entry()], [FakeBoardTracker([])], plan=True)
        self.assertEqual(code, 4)
        self.assertIn("board.schema_max_age_s", self.err.getvalue())

    def test_rejected_poll_exits_one(self):
        code = self.sweep(
            [entry()],
            [FakeBoardTracker([], poll_error=iface.TrackerRejected("nope"))],
            plan=True,
        )
        self.assertEqual(code, 1)

    def test_unknown_repo_exits_four(self):
        code = boardcli.sweep_root(
            self.tmp.name,
            ["ghost"],
            entry_factory=lambda name: (_ for _ in ()).throw(ValueError("unknown")),
            tracker_factory=lambda entry: None,
            open_store=self.open_store,
            out=self.out,
            err=self.err,
            now=T0,
            plan=True,
            git=None,
            lock=None,
            lock_path="/state/drive.lock",
        )
        self.assertEqual(code, 4)

    def test_labels_variant_exits_four(self):
        code = self.sweep([entry(variant="labels")], [FakeBoardTracker([])], plan=True)
        self.assertEqual(code, 4)
        self.assertIn("labels", self.err.getvalue())

    def test_tracker_spelling_resolves_to_the_entry(self):
        code = self.sweep(
            [entry()],
            [FakeBoardTracker([card(7, status="Available")])],
            plan=True,
            names=[REPO],
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.out.getvalue(), "")


class ApplyTest(SweepCase):
    def test_apply_sets_the_status_and_clears_the_flag(self):
        self.seed(7, state="closed")
        tracker = FakeBoardTracker([card(7, state="closed", status="Available")])
        code = self.sweep([entry()], [tracker], plan=False)
        self.assertEqual(code, 0)
        self.assertEqual(tracker.writes, [(REPO, 7, "opt-d")])
        self.assertIn(f"set Status on {REPO}#7", self.out.getvalue())
        store = board.open_store(self.path)
        try:
            self.assertEqual(store.drift_flags(), [])
        finally:
            store.close()

    def test_apply_adopts_missing_issues(self):
        self.seed(8)
        tracker = FakeBoardTracker([card(7, status="Available")], added=[f"{REPO}#8"])
        code = self.sweep([entry()], [tracker], plan=False)
        self.assertEqual(code, 0)
        self.assertIn(f"added {REPO}#8 to the board", self.out.getvalue())

    def test_apply_runs_to_completion_without_the_cap(self):
        self.seed(7, state="closed")
        self.seed(9, state="closed")
        tracker = FakeBoardTracker(
            [
                card(7, state="closed", status="Available"),
                card(9, state="closed", status="Available"),
            ],
            limit=1,
        )
        code = self.sweep([entry()], [tracker], plan=False)
        self.assertEqual(code, 0)
        self.assertEqual(len(tracker.writes), 2)

    def test_apply_outage_with_nothing_applied_exits_three(self):
        code = self.sweep(
            [entry()],
            [FakeBoardTracker([], poll_error=iface.TrackerError("boom"))],
            plan=False,
        )
        self.assertEqual(code, 3)

    def test_apply_broken_schema_age_setting_exits_four(self):
        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "many"}):
            code = self.sweep([entry()], [FakeBoardTracker([])], plan=False)
        self.assertEqual(code, 4)
        self.assertIn("KORAPY_BOARD_SCHEMA_MAX_AGE_S", self.err.getvalue())

    def test_schema_age_failure_in_apply_exits_four(self):
        # The schema-age read itself fails (the entry resolved fine):
        # the apply reports a usage line, never an outage line.
        with mock.patch.object(
            sync,
            "cached_board_schema",
            side_effect=settings.SettingsError("board.schema_max_age_s is broken"),
        ):
            code = self.sweep([entry()], [FakeBoardTracker([])], plan=False)
        self.assertEqual(code, 4)
        self.assertIn("board.schema_max_age_s", self.err.getvalue())

    def test_apply_refused_with_nothing_applied_exits_one(self):
        code = self.sweep(
            [entry()],
            [FakeBoardTracker([], poll_error=iface.TrackerRejected("nope"))],
            plan=False,
        )
        self.assertEqual(code, 1)

    def test_apply_failed_add_with_nothing_applied_exits_one(self):
        self.seed(8)
        tracker = FakeBoardTracker([card(7, status="Available")], refused=[f"{REPO}#8: locked"])
        code = self.sweep([entry()], [tracker], plan=False)
        self.assertEqual(code, 1)
        self.assertIn(REPO, self.err.getvalue())


class SweepLockTest(SweepCase):
    def test_apply_with_a_held_lock_exits_two_and_writes_nothing(self):
        from tests.test_reponame import HeldLock

        self.seed(7, state="closed")
        tracker = FakeBoardTracker([card(7, state="closed", status="Available")])
        code = self.sweep([entry()], [tracker], plan=False, lock=HeldLock())
        self.assertEqual(code, 2)
        self.assertIn("another drive pass", self.err.getvalue())
        self.assertIn("/state/drive.lock", self.err.getvalue())
        self.assertEqual(tracker.writes, [])
        self.assertEqual(tracker.adopt_calls, [])

    def test_apply_without_a_lock_fails_closed(self):
        self.seed(7, state="closed")
        tracker = FakeBoardTracker([card(7, state="closed", status="Available")])
        code = self.sweep([entry()], [tracker], plan=False, lock=None)
        self.assertEqual(code, 4)
        self.assertIn("lock", self.err.getvalue())
        self.assertEqual(tracker.writes, [])
        self.assertEqual(tracker.adopt_calls, [])

    def test_plan_never_takes_the_lock(self):
        from tests.test_reponame import HeldLock

        held = HeldLock()
        self.seed(7, state="closed")
        code = self.sweep(
            [entry()],
            [FakeBoardTracker([card(7, state="closed", status="Available")])],
            plan=True,
            lock=held,
        )
        self.assertEqual(code, 1)
        self.assertEqual(held.calls, [])

    def test_apply_writes_run_under_the_lock(self):
        from tests.test_reponame import RecordingLock

        rec = RecordingLock()
        seen = {}
        watching = WatchingBoardTracker(
            [card(7, state="closed", status="Available")], lock=rec, seen=seen
        )
        self.seed(7, state="closed")
        code = self.sweep([entry()], [watching], plan=False, lock=rec)
        self.assertEqual(code, 0)
        self.assertTrue(seen.get("held"))
        self.assertEqual(rec.paths, ["/state/drive.lock"])


class SweepAdoptSeamTest(SweepCase):
    def test_apply_without_an_adopt_seam_reports_refused(self):
        self.seed(8)
        tracker = NoAdoptTracker([card(7, status="Available")])
        code = self.sweep([entry()], [tracker], plan=False)
        self.assertEqual(code, 1)
        self.assertIn("adopt", self.err.getvalue())


class SharedPullsAccessorTest(SweepCase):
    """The plan and the pass resolve Status pulls through one public accessor."""

    def test_plan_and_pass_share_the_status_pulls_accessor(self):
        tracker = FakeBoardTracker([card(7, status="Available")])
        self.seed(7)
        seen = []
        real = sync.status_pulls

        def spy(
            reader,
            field_schema,
            repo,
            cards,
            *,
            pulls_max_calls,
            uncapped=False,
            claims_by_key=None,
            now=None,
        ):
            seen.append((reader, repo, uncapped))
            return real(
                reader,
                field_schema,
                repo,
                cards,
                pulls_max_calls=pulls_max_calls,
                uncapped=uncapped,
                claims_by_key=claims_by_key,
                now=now,
            )

        store = self.open_store()
        try:
            with mock.patch.object(sync, "status_pulls", side_effect=spy):
                plan_code = self.sweep([entry()], [tracker], plan=True)
                sync.sync_board_repo(
                    store,
                    tracker,
                    schema(),
                    REPO,
                    operators=["alice"],
                    now=T0,
                    max_pages=5,
                )
        finally:
            store.close()
        self.assertEqual(plan_code, 0)
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0][0], tracker)
        self.assertIs(seen[1][0], tracker)
        self.assertTrue(seen[0][2])
        self.assertFalse(seen[1][2])
        self.assertEqual(len(tracker.pulls_calls), 2)

    def test_plan_with_only_closed_cards_lists_no_pulls(self):
        self.seed(7, state="closed")
        tracker = FakeBoardTracker([card(7, state="closed", status="Available")])
        code = self.sweep([entry()], [tracker], plan=True)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state closed, set Status to 'Done'", self.out.getvalue())
        self.assertEqual(tracker.pulls_calls, [])

    def test_plan_with_an_open_card_lists_pulls_once(self):
        self.seed(7)
        tracker = FakeBoardTracker(
            [card(7, status="Available")],
            pulls={(REPO, 7): [reading(repo=REPO, number=9, kind="pr")]},
        )
        code = self.sweep([entry()], [tracker], plan=True)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'In review'", self.out.getvalue())
        self.assertEqual(len(tracker.pulls_calls), 1)

    def test_plan_with_a_merged_pull_lists_done(self):
        self.seed(7)
        tracker = FakeBoardTracker(
            [card(7, status="Available")],
            pulls={(REPO, 7): [reading(repo=REPO, number=9, kind="pr", state="merged")]},
        )
        code = self.sweep([entry()], [tracker], plan=True)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Done'", self.out.getvalue())
        self.assertEqual(len(tracker.pulls_calls), 1)

    def test_plan_and_apply_share_the_merged_derivation(self):
        self.seed(7)
        planned = FakeBoardTracker(
            [card(7, status="Available")],
            pulls={(REPO, 7): [reading(repo=REPO, number=9, kind="pr", state="merged")]},
        )
        code = self.sweep([entry()], [planned], plan=True)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Done'", self.out.getvalue())
        applied = FakeBoardTracker(
            [card(7, status="Available")],
            pulls={(REPO, 7): [reading(repo=REPO, number=9, kind="pr", state="merged")]},
        )
        code = self.sweep([entry()], [applied], plan=False)
        self.assertEqual(code, 0)
        self.assertIn("set Status on example/demo#7", self.out.getvalue())
        self.assertEqual(applied.writes, [(REPO, 7, "opt-d")])

    def test_plan_stale_claimed_card_lists_available_with_no_live_agent(self):
        self.seed(7)
        self.claim(7)
        tracker = FakeBoardTracker([card(7, status="Claimed")])
        code = self.sweep([entry()], [tracker], plan=True, live=set())
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Available'", self.out.getvalue())

    def test_plan_held_card_lists_available_despite_a_live_claim(self):
        self.seed(7)
        self.claim(7)
        tracker = FakeBoardTracker([card(7, status="Claimed", labels=["hold"])])
        code = self.sweep([entry()], [tracker], plan=True, live={(REPO, 7)})
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Available'", self.out.getvalue())

    def test_plan_custom_hold_label_derives_available(self):
        with open(os.path.join(self.tmp.name, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "app"\n[repo.tracker]\nrepo = "example/demo"\n'
                '[repo.clone]\npath = "app"\n'
                '[repo.board]\nproject_owner = "example"\nproject_number = 7\n'
                'hold_label = "paused"\n'
            )
        self.seed(7)
        self.claim(7)
        tracker = FakeBoardTracker([card(7, status="Claimed", labels=["paused"])])
        code = self.sweep([entry()], [tracker], plan=True, live={(REPO, 7)})
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Available'", self.out.getvalue())

    def test_plan_live_claim_with_an_open_pull_lists_claimed(self):
        self.seed(7)
        self.claim(7)
        tracker = FakeBoardTracker(
            [card(7, status="In review")],
            pulls={(REPO, 7): [reading(repo=REPO, number=9, kind="pr")]},
        )
        code = self.sweep([entry()], [tracker], plan=True, live={(REPO, 7)})
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Claimed'", self.out.getvalue())

    def test_plan_unknown_liveness_reads_claims_as_live(self):
        self.seed(7)
        self.claim(7)
        tracker = FakeBoardTracker([card(7, status="Available")])
        code = self.sweep([entry()], [tracker], plan=True)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Claimed'", self.out.getvalue())

    def test_plan_with_rate_limited_pulls_notes_and_lists_no_moves(self):
        self.seed(7)
        tracker = FakeBoardTracker(
            [card(7, status="Available")],
            pulls_error=iface.TrackerRateLimited("slow down", 45.0),
        )
        code = self.sweep([entry()], [tracker], plan=True)
        self.assertEqual(code, 0)
        self.assertEqual(
            self.out.getvalue(),
            f"{REPO}#7: board pulls rate limited, retry after 45s (slow down)\n",
        )
        self.assertEqual(len(tracker.pulls_calls), 1)

    def test_plan_with_failing_pulls_notes_the_cause_and_lists_no_moves(self):
        self.seed(7)
        tracker = FakeBoardTracker(
            [card(7, status="Available")],
            pulls_error=iface.TrackerError("boom"),
        )
        code = self.sweep([entry()], [tracker], plan=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.out.getvalue(), f"{REPO}#7: boom\n")
        self.assertEqual(len(tracker.pulls_calls), 1)


class SweepCapTest(SweepCase):
    def test_adds_that_never_appear_stop_at_the_round_cap(self):
        self.seed(8)
        tracker = NeverAppearingTracker([])
        code = self.sweep([entry()], [tracker], plan=False)
        self.assertEqual(code, 0)
        self.assertEqual(len(tracker.adopt_calls), boardcli.MAX_APPLY_ROUNDS)
        self.assertIn(f"{REPO}#8: state open, add to board", self.err.getvalue())
        self.assertIn("rounds", self.err.getvalue())

    def test_the_round_cap_is_generous(self):
        self.assertGreaterEqual(boardcli.MAX_APPLY_ROUNDS, 20)


class LiveAgreementCase(SweepCase):
    """The sweep and the plan inputs agree on which claims are live. Fakes only.

    The "loop" side is `drive.production_plan_inputs`, the builder
    behind `drive --plan` and `korapy why`. The claiming pass, which
    writes Status, is compared in `ClaimingPassAgreementTest`.

    The project names its repo short (``app``) while the board store
    claims the tracker spelling (``example/demo``); the registry and
    the unit names carry the short spelling too. A recording fake
    stands in for the unit listing, real registry files in a scratch
    dir for the registry, and a real scratch board store for the
    claims. No ``gh``, no network, no real state dir.
    """

    SHORT = "app"
    UNIT = "blue-agent-app-7"

    def setUp(self):
        super().setUp()
        self.regdir = os.path.join(self.tmp.name, "agents")
        os.makedirs(self.regdir)
        self.registered = [
            projects_mod.Project(name="blue", unit_prefix="blue-agent-", root=self.tmp.name)
        ]
        self.cfg = registry.default_config()
        self.listed = []
        for patcher in (
            mock.patch("korapy.projects.load_all", return_value=self.registered),
            mock.patch.object(repomaps.registry, "config", return_value=dict(self.cfg)),
            mock.patch.object(
                repomaps.units, "list_units", side_effect=lambda *a, **k: list(self.listed)
            ),
            mock.patch.object(
                repomaps.syncli, "git", side_effect=AssertionError("the map is explicit")
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def register_at(self, agent_id, at):
        registry.register(
            agent_id,
            "muse",
            ticket=registry.make_ticket(self.SHORT, 7, "blue"),
            role="worker",
            now=at,
            path=self.regdir,
        )

    def loop_live(self, store, now):
        """The live set the plan inputs give over the store's claims.

        Built by the real `drive.production_plan_inputs` (`drive
        --plan` and `korapy why`), so a change to how it degrades or
        keys liveness shows up here. This is not the claiming pass's
        Status live set (see the class docstring). Only the foreign
        worktree read is faked: it asks the host's service manager.
        """
        with (
            mock.patch.dict(os.environ, {"KORAPY_STATE": self.tmp.name}),
            mock.patch.object(drive, "foreign_worktree_holders", return_value={}),
        ):
            inputs, _note, problem = drive.production_plan_inputs(now=now)
        self.assertIsNone(problem)
        assert inputs is not None
        return drive.status_live_keys(
            store.claims_all(),
            live_units=inputs["live_units"],
            agent_states=inputs["agent_states"],
            agent_tickets=inputs["agent_tickets"],
        )

    def break_units(self):
        """The systemd listing reads as down for the rest of the test."""
        broken = mock.patch.object(
            repomaps.units, "list_units", side_effect=units.Unreachable("boom")
        )
        broken.start()
        self.addCleanup(broken.stop)

    def sweep_live(self, store, now):
        return boardcli._production_live(store, now=now, path=self.regdir)

    def test_short_spelled_live_unit_agrees_with_the_loop(self):
        self.listed.append((self.UNIT, "active", "running"))
        self.seed(7)
        self.claim(7)
        with self.open_store() as store:
            self.assertEqual(self.sweep_live(store, T0), {(REPO, 7)})
            self.assertEqual(self.loop_live(store, T0), {(REPO, 7)})

    def test_stale_registry_entry_counts_for_both(self):
        self.register_at(self.UNIT, T0 - self.cfg["stale_s"] - 1.0)
        self.seed(7)
        self.claim(7)
        with self.open_store() as store:
            self.assertEqual(self.sweep_live(store, T0), {(REPO, 7)})
            self.assertEqual(self.loop_live(store, T0), {(REPO, 7)})

    def test_finished_registry_entry_counts_for_neither(self):
        self.register_at(self.UNIT, T0 - self.cfg["stale_s"] - 1.0)
        registry.done(self.UNIT, now=T0 - 1.0, path=self.regdir)
        self.seed(7)
        self.claim(7)
        with self.open_store() as store:
            self.assertEqual(self.sweep_live(store, T0), set())
            self.assertEqual(self.loop_live(store, T0), set())

    def test_empty_claims_read_as_no_live_keys(self):
        self.listed.append((self.UNIT, "active", "running"))
        with self.open_store() as store:
            self.assertEqual(self.sweep_live(store, T0), set())

    def test_unit_outage_keeps_a_registry_live_claim_for_both(self):
        self.break_units()
        self.register_at(self.UNIT, T0)
        self.seed(7)
        self.claim(7)
        err = io.StringIO()
        with mock.patch("sys.stderr", err), self.open_store() as store:
            live = self.sweep_live(store, T0)
            self.assertEqual(live, {(REPO, 7)})
            self.assertEqual(live, self.loop_live(store, T0))
        self.assertIn("cannot read live units", err.getvalue())

    def test_unit_outage_keeps_a_stale_registry_claim_for_both(self):
        self.break_units()
        self.register_at(self.UNIT, T0 - self.cfg["stale_s"] - 1.0)
        self.seed(7)
        self.claim(7)
        err = io.StringIO()
        with mock.patch("sys.stderr", err), self.open_store() as store:
            live = self.sweep_live(store, T0)
            self.assertEqual(live, {(REPO, 7)})
            self.assertEqual(live, self.loop_live(store, T0))
        self.assertIn("cannot read live units", err.getvalue())

    def test_unit_outage_newest_registry_entry_wins_for_both(self):
        self.break_units()
        self.register_at(self.UNIT, T0 - self.cfg["stale_s"] - 1.0)
        other = "blue-agent-app-8"
        registry.register(
            other,
            "muse",
            ticket=registry.make_ticket(self.SHORT, 7, "blue"),
            role="worker",
            now=T0,
            path=self.regdir,
        )
        registry.done(other, now=T0 - 0.5, path=self.regdir)
        self.seed(7)
        self.claim(7)
        err = io.StringIO()
        with mock.patch("sys.stderr", err), self.open_store() as store:
            live = self.sweep_live(store, T0)
            self.assertEqual(live, set())
            self.assertEqual(live, self.loop_live(store, T0))
        tracker = FakeBoardTracker([card(7, status="Claimed")])
        code = self.sweep([entry()], [tracker], plan=True, live=live)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Available'", self.out.getvalue())

    def test_unit_outage_demotes_a_dead_claim_like_the_loop(self):
        self.break_units()
        self.register_at(self.UNIT, T0 - self.cfg["stale_s"] - 1.0)
        registry.done(self.UNIT, now=T0 - 1.0, path=self.regdir)
        self.seed(7)
        self.claim(7)
        err = io.StringIO()
        with mock.patch("sys.stderr", err), self.open_store() as store:
            live = self.sweep_live(store, T0)
            self.assertEqual(live, set())
            self.assertEqual(live, self.loop_live(store, T0))
        tracker = FakeBoardTracker([card(7, status="Claimed")])
        code = self.sweep([entry()], [tracker], plan=True, live=live)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Available'", self.out.getvalue())

    def test_unreadable_host_state_reads_as_unknown(self):
        err = io.StringIO()
        self.seed(7)
        self.claim(7)
        with (
            mock.patch("korapy.projects.load_all", side_effect=ValueError("nope")),
            mock.patch("sys.stderr", err),
            self.open_store() as store,
        ):
            self.assertIsNone(self.sweep_live(store, T0))
        self.assertIn("live state unreadable", err.getvalue())

    def test_sweep_plan_with_production_live_keeps_a_working_claim(self):
        self.listed.append((self.UNIT, "active", "running"))
        self.seed(7)
        self.claim(7)
        with self.open_store() as store:
            live = self.sweep_live(store, T0)
        self.assertEqual(live, {(REPO, 7)})
        tracker = FakeBoardTracker(
            [card(7, status="Available")],
            pulls={(REPO, 7): [reading(repo=REPO, number=9, kind="pr")]},
        )
        code = self.sweep([entry()], [tracker], plan=True, live=live)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'Claimed'", self.out.getvalue())

    def test_sweep_plan_with_production_live_demotes_a_finished_claim(self):
        self.register_at(self.UNIT, T0 - self.cfg["stale_s"] - 1.0)
        registry.done(self.UNIT, now=T0 - 1.0, path=self.regdir)
        self.seed(7)
        self.claim(7)
        with self.open_store() as store:
            live = self.sweep_live(store, T0)
        self.assertEqual(live, set())
        tracker = FakeBoardTracker(
            [card(7, status="Claimed")],
            pulls={(REPO, 7): [reading(repo=REPO, number=9, kind="pr")]},
        )
        code = self.sweep([entry()], [tracker], plan=True, live=live)
        self.assertEqual(code, 1)
        self.assertIn(f"{REPO}#7: state open, set Status to 'In review'", self.out.getvalue())

    def test_production_live_flag_computes_only_when_uninjected(self):
        err = io.StringIO()
        self.seed(7)
        self.claim(7)
        tracker = FakeBoardTracker([card(7, status="Available")])
        with (
            mock.patch("korapy.projects.load_all", side_effect=ValueError("nope")),
            mock.patch("sys.stderr", err),
        ):
            code = self.sweep(
                [entry()], [tracker], plan=True, live={(REPO, 7)}, production_live=True
            )
        self.assertEqual(code, 1)
        self.assertNotIn("live state unreadable", err.getvalue())
        self.assertIn(f"{REPO}#7: state open, set Status to 'Claimed'", self.out.getvalue())

    def test_production_live_flag_degrades_to_unknown_on_host_failure(self):
        err = io.StringIO()
        self.seed(7)
        self.claim(7)
        tracker = FakeBoardTracker([card(7, status="Available")])
        with (
            mock.patch("korapy.projects.load_all", side_effect=ValueError("nope")),
            mock.patch("sys.stderr", err),
        ):
            code = self.sweep([entry()], [tracker], plan=True, production_live=True)
        self.assertEqual(code, 1)
        self.assertIn("live state unreadable", err.getvalue())
        self.assertIn(f"{REPO}#7: state open, set Status to 'Claimed'", self.out.getvalue())


class ClaimingPassAgreementTest(unittest.TestCase):
    """The claiming pass and the sweep derive one Status live set. Fakes only.

    Each case runs a whole claiming pass the way `cmd_drive` wires it
    (registry inputs given, `live_units` and `gone_s` left to the
    host) and the sweep's own resolver over the same scratch registry,
    unit listing and store. Every case names its literal live set and
    the Status written, so the two agreeing on a wrong answer fails.
    Two repos of one project both claim ticket 7.
    """

    API = "example/api"
    APP_UNIT = "blue-agent-app-7"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pass-live-")
        self.addCleanup(self.tmp.cleanup)
        self.regdir = os.path.join(self.tmp.name, "agents")
        os.makedirs(self.regdir)
        self.registered = [
            projects_mod.Project(name="blue", unit_prefix="blue-agent-", root=self.tmp.name)
        ]
        self.repo_map = {"blue": {"app": REPO, "api": self.API}}
        self.cfg = registry.default_config()
        self.unit_answers = []
        self.reads = 0
        self.store = board.open_store(os.path.join(self.tmp.name, "board.sqlite"))
        self.addCleanup(self.store.close)
        for repo in (REPO, self.API):
            self.store.upsert_item(
                board.Item(
                    repo=repo,
                    number=7,
                    title="Title",
                    body="Body",
                    state="open",
                    author="alice",
                    url="https://example.com/x",
                    tracker_updated_at=T0,
                ),
                operators=["alice"],
                now=T0,
            )
            self.store.claim(repo, 7, "agent-1", "host-1", now=T0)
        for patcher in (
            mock.patch("korapy.projects.load_all", return_value=self.registered),
            mock.patch.object(repomaps.registry, "config", return_value=dict(self.cfg)),
            mock.patch.object(repomaps, "production_repo_maps", return_value=self.repo_map),
            mock.patch.object(repomaps.units, "list_units", side_effect=self.list_units),
            mock.patch.object(drive, "foreign_worktree_holders", return_value={}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def list_units(self, *_args, **_kwargs):
        """The next scripted listing; the last one repeats."""
        self.reads += 1
        answer = self.unit_answers[min(self.reads, len(self.unit_answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return [(name, "active", "running") for name in answer]

    def register(self, *, at=T0, done=False):
        registry.register(
            self.APP_UNIT,
            "muse",
            ticket=registry.make_ticket("app", 7, "blue"),
            role="worker",
            now=at,
            path=self.regdir,
        )
        if done:
            registry.done(self.APP_UNIT, now=T0 - 1.0, path=self.regdir)

    def run_pass(self, *, pulls=frozenset(), **over):
        """`(live, {repo: status written}, exit code, stderr)` of one claiming pass."""
        states, stale_s, tickets = repomaps.production_stuck_inputs(
            self.registered, now=T0, path=self.regdir, mapping=self.repo_map
        )
        trackers = {
            repo: FakePassTracker(
                [card(7, repo=repo)],
                pulls={
                    (repo, 7): [reading(repo=repo, number=9, kind="pr")] if repo in pulls else []
                },
            )
            for repo in (REPO, self.API)
        }
        fields = {
            "agent_states": states,
            "agent_tickets": tickets,
            "stale_s": stale_s,
            "present_agents": None,
            "live_units": None,
            "gone_s": None,
            "repo_map": self.repo_map,
        }
        fields.update(over)
        self.reads = 0
        err = io.StringIO()
        with mock.patch.object(drive, "sync_all", wraps=drive.sync_all) as synced:
            code = drive_pass(
                self.store,
                os.path.join(self.tmp.name, "drive.lock"),
                io.StringIO(),
                err,
                now=T0,
                projects_fn=lambda: list(self.registered),
                tracker_factory=lambda repo: trackers[repo],
                driven={"blue": frozenset({REPO, self.API})},
                **fields,
            )
        written = {
            repo: OPTIONS[option]
            for tracker in trackers.values()
            for repo, _number, option in tracker.writes
        }
        return synced.call_args.kwargs["live"], written, code, err.getvalue()

    def sweep_live(self):
        self.reads = 0
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            live = boardcli._production_live(self.store, now=T0, path=self.regdir)
        return live, err.getvalue()

    def check(self, expected, app_status, **over):
        live, written, code, err = self.run_pass(**over)
        self.assertEqual(code, 0, err)
        self.assertEqual(live, expected)
        self.assertEqual(self.sweep_live()[0], expected)
        # The api ticket shares the number and never has an agent.
        self.assertEqual(written, {REPO: app_status, self.API: "Available"})
        return err

    def test_a_live_unit_with_no_registry_entry_reads_claimed(self):
        self.unit_answers = [[self.APP_UNIT]]
        self.check({(REPO, 7)}, "Claimed")

    def test_a_live_unit_with_no_registry_entry_beats_an_open_pull(self):
        self.unit_answers = [[self.APP_UNIT]]
        self.check({(REPO, 7)}, "Claimed", pulls={REPO})

    def test_a_live_unit_with_a_gone_registry_entry_reads_claimed(self):
        self.register(at=T0 - self.cfg["gone_s"] - 1.0)
        self.unit_answers = [[self.APP_UNIT]]
        self.check({(REPO, 7)}, "Claimed")

    def test_a_live_unit_with_a_finished_registry_entry_reads_claimed(self):
        self.register(at=T0 - 10.0, done=True)
        self.unit_answers = [[self.APP_UNIT]]
        self.check({(REPO, 7)}, "Claimed")

    def test_a_live_registry_entry_with_a_unit_reads_claimed(self):
        self.register()
        self.unit_answers = [[self.APP_UNIT]]
        self.check({(REPO, 7)}, "Claimed")

    def test_a_live_registry_entry_without_a_unit_reads_claimed(self):
        self.register()
        self.unit_answers = [[]]
        self.check({(REPO, 7)}, "Claimed")

    def test_no_unit_and_no_registry_entry_keeps_todays_status(self):
        self.unit_answers = [[]]
        self.check(set(), "Available")

    def test_no_unit_and_no_registry_entry_with_a_pull_reads_in_review(self):
        self.unit_answers = [[]]
        self.check(set(), "In review", pulls={REPO})

    def test_a_unit_outage_reads_the_registry_and_skips_orphan_recovery(self):
        self.unit_answers = [units.Unreachable("no bus")]
        with mock.patch.object(drive, "release_orphans") as recovered:
            err = self.check(set(), "Available")
        recovered.assert_not_called()
        self.assertIn("orphan recovery skipped (no bus)", err)
        note = "cannot read live units, liveness reads from the registry (no bus)"
        self.assertIn(f"korapy drive: {note}", err)
        self.assertIn(note, self.sweep_live()[1])

    def test_a_unit_outage_keeps_a_registry_live_claim(self):
        self.register()
        self.unit_answers = [units.Unreachable("no bus")]
        self.check({(REPO, 7)}, "Claimed")

    def test_orphan_recovery_reads_its_own_later_listing(self):
        self.unit_answers = [[self.APP_UNIT], []]
        with mock.patch.object(drive, "release_orphans", return_value=0) as recovered:
            live, _written, code, err = self.run_pass()
        self.assertEqual(code, 0, err)
        self.assertEqual(live, {(REPO, 7)})
        self.assertEqual(self.reads, 2)
        self.assertEqual(recovered.call_args.kwargs["live_units"], set())

    def test_bad_settings_keep_the_registry_inputs_and_exit_4(self):
        self.register()
        with mock.patch.object(
            drive, "production_orphan_inputs", side_effect=settings.SettingsError("bad registry")
        ):
            live, _written, code, err = self.run_pass()
        self.assertEqual(code, 4)
        self.assertEqual(live, {(REPO, 7)})
        self.assertEqual(err.count("bad registry"), 1)

    def test_a_pass_with_no_registry_inputs_keeps_liveness_unknown(self):
        self.unit_answers = [[]]
        live, _written, code, err = self.run_pass(agent_states=None, agent_tickets=None)
        self.assertEqual(code, 0, err)
        self.assertIsNone(live)

    def test_injected_units_are_used_as_given(self):
        live, _written, code, err = self.run_pass(
            present_agents=frozenset(), live_units=frozenset({(self.API, 7)}), gone_s=3600.0
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(live, {(self.API, 7)})
        self.assertEqual(self.reads, 0)


class PlanClaimScopeTest(SweepCase):
    """The sweep plan only reads claims behind open issues."""

    def plan_with_store(self, items, store):
        tracker = FakeBoardTracker(list(items))
        return boardcli._plan_repo(
            entry(),
            tracker,
            store=store,
            now=T0,
            pulls_max_calls=20,
            live=None,
            root=self.tmp.name,
        )

    def test_plan_skips_closed_and_pr_claim_lookups(self):
        store = board.open_store(self.path)
        try:
            real_claim_of = store.claim_of
            seen = []
            with mock.patch.object(
                store,
                "claim_of",
                side_effect=lambda repo, number: seen.append(number) or real_claim_of(repo, number),
            ):
                self.plan_with_store(
                    [
                        card(7, status="Available"),
                        card(8, state="closed", status="Available"),
                        card(9, status="Available", kind="pr"),
                    ],
                    store,
                )
        finally:
            store.close()
        self.assertIn(7, seen)
        self.assertNotIn(8, seen)
        self.assertNotIn(9, seen)

    def test_plan_closed_only_poll_makes_no_claim_reads(self):
        store = board.open_store(self.path)
        try:
            with mock.patch.object(store, "claim_of", side_effect=AssertionError("no claim read")):
                moves, notes, blocked, _ = self.plan_with_store(
                    [card(8, state="closed", status="Available")], store
                )
        finally:
            store.close()
        self.assertEqual(blocked, "")
        self.assertTrue(any(move.number == 8 for move in moves))

    def test_plan_tolerates_corrupt_closed_claim_row(self):
        store = board.open_store(self.path)
        try:
            real_claim_of = store.claim_of

            def flaky(repo, number):
                if number == 8:
                    raise board.StoreError("corrupt claim row")
                return real_claim_of(repo, number)

            with mock.patch.object(store, "claim_of", side_effect=flaky):
                moves, notes, blocked, _ = self.plan_with_store(
                    [
                        card(7, status="Available"),
                        card(8, state="closed", status="Available"),
                    ],
                    store,
                )
        finally:
            store.close()
        self.assertEqual(blocked, "")
        self.assertTrue(any(move.number == 8 for move in moves))


if __name__ == "__main__":
    unittest.main()
