"""The board add budget survives stuck items: cool-down plus stall reporting.

A per-pass write budget spent on items the board can never take starves
every new issue behind them. The adopt step sets a failing item aside for
a cool-down (counted once, silent while cooling, retried after), so the
next pass spends its budget on new issues. Fakes only: a honoring adopt
double plus a temporary store. No ``gh``, no network, no real state dir.
"""

import io
import os
import tempfile
import unittest
from unittest import mock

from korapy import board, boarddoctor, boardsweep, drive, sync, tracker
from korapy.github import board as board_mod
from korapy.github.board import BoardSchema
from tests.test_board_adopt import AdoptingReader
from tests.test_board_fields import FakePacer
from tests.test_board_reader import (
    BoardFakeRun,
    config,
    full_schema_fields,
    rest_issue,
    schema_payload,
)
from tests.test_board_status import FakeStatusReader
from tests.test_board_status import card as status_card
from tests.test_board_status import schema as status_schema
from tests.test_board_sync import FakeBoardReader
from tests.test_tracker import reading

REPO = "example/demo"
T0 = 1_800_000_100.0


def schema():
    """One resolved board schema; the poll step never inspects it."""
    return BoardSchema(project_id="PVT_1", fields={})


class HonoringAdoptReader(FakeBoardReader):
    """A board poll double whose adopt honors present and the limit.

    ``candidates`` are the tracker's ``(repo, number)`` listing in order;
    ``refused_numbers`` fail every attempt like an undeletable board item.
    A repeated key is attempted once; a refused add consumes the limit on
    the attempt, the way the shared adder does.
    """

    def __init__(self, items=(), *, candidates, refused_numbers=(), limit=20):
        super().__init__(list(items))
        self.board_adopt_limit = limit
        self.candidates = list(candidates)
        self.refused_numbers = set(refused_numbers)
        self.attempts = []
        self.adopt_calls = []

    def adopt_missing(self, project_id, repo, present, *, limit, now):
        self.adopt_calls.append(set(present))
        added: list = []
        refused: list = []
        remaining = limit
        seen: set = set()
        for key in self.candidates:
            if key in seen:
                continue
            seen.add(key)
            if key in present:
                continue
            if remaining is not None and remaining <= 0:
                break
            self.attempts.append(key)
            name = f"{key[0]}#{key[1]}"
            if key[1] in self.refused_numbers:
                refused.append(board_mod.refused_add_line(name, "refused"))
            else:
                added.append(name)
            if remaining is not None:
                remaining -= 1
        return tracker.BoardAdopt(tuple(added), (), tuple(refused), None)


class StoreCooldownTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-add-cooldown-")
        self.addCleanup(self.tmp.cleanup)
        self.store = board.open_store(os.path.join(self.tmp.name, "board.sqlite"))
        self.addCleanup(self.store.close)

    def test_a_fresh_item_is_not_cooling(self):
        self.assertFalse(self.store.add_skip_cooling(REPO, 9, now=T0))

    def test_a_noted_item_cools_until_its_next_try(self):
        self.store.note_add_skip(REPO, 9, now=T0, cooldown_s=3600.0, error="boom")
        self.assertTrue(self.store.add_skip_cooling(REPO, 9, now=T0 + 10.0))
        self.assertFalse(self.store.add_skip_cooling(REPO, 9, now=T0 + 3600.0))

    def test_a_cleared_item_is_due_at_once(self):
        self.store.note_add_skip(REPO, 9, now=T0, cooldown_s=3600.0, error="boom")
        self.store.clear_add_skip(REPO, 9)
        self.assertFalse(self.store.add_skip_cooling(REPO, 9, now=T0 + 10.0))

    def test_cooling_lists_only_this_repo(self):
        self.store.note_add_skip(REPO, 9, now=T0, cooldown_s=3600.0, error="boom")
        self.assertEqual(self.store.add_cooling_for(REPO, now=T0), [(REPO, 9)])
        self.assertEqual(self.store.add_cooling_for("example/other", now=T0), [])

    def test_write_errors_reports_numbers_failures_and_last_errors(self):
        self.store.note_add_skip(REPO, 9, now=T0, cooldown_s=3600.0, error="first")
        self.store.note_add_skip(REPO, 7, now=T0, cooldown_s=3600.0, error="second")
        self.store.note_add_skip(REPO, 7, now=T0 + 1.0, cooldown_s=3600.0, error="third")
        self.assertEqual(
            self.store.write_errors(REPO),
            [(7, 2, "third"), (9, 1, "first")],
        )

    def test_write_errors_lists_only_this_repo(self):
        self.store.note_add_skip(REPO, 9, now=T0, cooldown_s=3600.0, error="boom")
        self.assertEqual(self.store.write_errors("example/other"), [])

    def test_write_errors_is_empty_without_set_asides(self):
        self.assertEqual(self.store.write_errors(REPO), [])

    def test_write_errors_forgets_cleared_rows(self):
        self.store.note_add_skip(REPO, 9, now=T0, cooldown_s=3600.0, error="boom")
        self.store.clear_add_skip(REPO, 9)
        self.assertEqual(self.store.write_errors(REPO), [])


class StoreMissingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-offboard-")
        self.addCleanup(self.tmp.cleanup)
        self.store = board.open_store(os.path.join(self.tmp.name, "board.sqlite"))
        self.addCleanup(self.store.close)

    def test_missing_counts_passes_and_keeps_its_start(self):
        self.store.note_missing(REPO, 9, now=T0)
        self.store.note_missing(REPO, 9, now=T0 + 300.0)
        self.assertEqual(self.store.missing_for(REPO), [(REPO, 9, 2, T0)])

    def test_clearing_drops_the_row(self):
        self.store.note_missing(REPO, 9, now=T0)
        self.store.clear_missing(REPO, 9)
        self.assertEqual(self.store.missing_for(REPO), [])

    def test_missing_lists_oldest_first(self):
        self.store.note_missing(REPO, 11, now=T0)
        self.store.note_missing(REPO, 9, now=T0)
        self.assertEqual([number for _, number, _, _ in self.store.missing_for(REPO)], [9, 11])


class AddBudgetFixtureTest(unittest.TestCase):
    """20 undeletable items plus 5 new issues: the new ones land in 2 passes."""

    STUCK = list(range(860, 880))
    NEW = list(range(881, 886))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-add-budget-")
        self.addCleanup(self.tmp.cleanup)
        self.store = board.open_store(os.path.join(self.tmp.name, "board.sqlite"))
        self.addCleanup(self.store.close)
        for number in self.STUCK + self.NEW:
            self.store.upsert_item(
                board.Item(
                    repo=REPO,
                    number=number,
                    title=f"Issue {number}",
                    body="Body",
                    state="open",
                    author="alice",
                    tracker_updated_at=T0 - 100.0,
                ),
                operators=["alice"],
                now=T0 - 100.0,
            )

    def reader(self):
        return HonoringAdoptReader(
            [reading(repo=REPO, number=1, updated_at=T0)],
            candidates=[(REPO, number) for number in self.STUCK + self.NEW],
            refused_numbers=set(self.STUCK),
            limit=20,
        )

    def test_new_issues_are_added_within_two_passes(self):
        reader = self.reader()
        first = sync.sync_board_repo(
            self.store,
            reader,
            schema(),
            REPO,
            operators=["alice"],
            now=T0,
            max_pages=5,
        )
        self.assertEqual(first.adopted, ())
        self.assertEqual(len(first.adopt_errors), 20)
        second = sync.sync_board_repo(
            self.store,
            reader,
            schema(),
            REPO,
            operators=["alice"],
            now=T0 + 300.0,
            max_pages=5,
        )
        self.assertEqual(second.adopted, tuple(f"{REPO}#{number}" for number in self.NEW))
        self.assertEqual(second.adopt_errors, ())
        retried = [key for key in reader.attempts if key[1] in set(self.STUCK)]
        self.assertEqual(len(retried), 20)

    def test_the_cool_down_expires_and_retries(self):
        reader = self.reader()
        sync.sync_board_repo(
            self.store, reader, schema(), REPO, operators=["alice"], now=T0, max_pages=5
        )
        attempts_before = len(reader.attempts)
        sync.sync_board_repo(
            self.store,
            reader,
            schema(),
            REPO,
            operators=["alice"],
            now=T0 + sync.BOARD_ADD_COOLDOWN_S,
            max_pages=5,
        )
        self.assertGreater(len(reader.attempts), attempts_before)

    def test_missing_tracks_the_still_off_board_issues(self):
        reader = self.reader()
        sync.sync_board_repo(
            self.store, reader, schema(), REPO, operators=["alice"], now=T0, max_pages=5
        )
        missing = self.store.missing_for(REPO)
        self.assertEqual(len(missing), 25)
        self.assertEqual(missing[0][1], min(self.STUCK))

    def test_landed_issues_leave_the_missing_set(self):
        reader = self.reader()
        sync.sync_board_repo(
            self.store, reader, schema(), REPO, operators=["alice"], now=T0, max_pages=5
        )
        sync.sync_board_repo(
            self.store,
            reader,
            schema(),
            REPO,
            operators=["alice"],
            now=T0 + 300.0,
            max_pages=5,
        )
        self.assertEqual(
            [number for _, number, _, _ in self.store.missing_for(REPO)],
            sorted(self.STUCK),
        )

    def test_the_sweep_ignores_the_cool_down(self):
        reader = self.reader()
        sync.sync_board_repo(
            self.store, reader, schema(), REPO, operators=["alice"], now=T0, max_pages=5
        )
        attempts_before = len(reader.attempts)
        report = sync.sync_board_repo(
            self.store,
            reader,
            schema(),
            REPO,
            operators=["alice"],
            now=T0 + 300.0,
            max_pages=5,
            uncapped=True,
        )
        self.assertGreater(len(reader.attempts), attempts_before)
        retried = {key[1] for key in reader.attempts[attempts_before:]}
        self.assertTrue(set(self.STUCK) <= retried)
        self.assertEqual(report.adopted, tuple(f"{REPO}#{number}" for number in self.NEW))


def closed_card(number, status="Available"):
    return status_card(number, state="closed", status=status, repo=REPO)


class StatusCooldownTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-status-cooldown-")
        self.addCleanup(self.tmp.cleanup)
        self.store = board.open_store(os.path.join(self.tmp.name, "board.sqlite"))
        self.addCleanup(self.store.close)

    def test_an_unknown_board_item_is_reported_once_then_cools(self):
        numbers = [901, 902, 903, 904, 905]
        reader = FakeStatusReader(
            write_errors={
                (REPO, number): tracker.TrackerError(
                    f"{board_mod.UNKNOWN_BOARD_ITEM} {REPO}#{number}"
                )
                for number in numbers
            }
        )
        cards = [closed_card(number) for number in numbers]
        first = sync.sync_board_status(self.store, reader, status_schema(), REPO, cards, now=T0)
        self.assertEqual(len(first.status_errors), 5)
        writes_before = list(reader.writes)
        second = sync.sync_board_status(
            self.store, reader, status_schema(), REPO, cards, now=T0 + 300.0
        )
        self.assertEqual(second.status_errors, ())
        self.assertEqual(reader.writes, writes_before)


class BoardLineOldestTest(unittest.TestCase):
    def test_oldest_off_board_rides_the_kept_line(self):
        self.assertEqual(
            boardsweep.board_line(5, 0, 3, oldest=f"{REPO}#881"),
            f"board kept: 5 added, drift remaining: 3, oldest off-board: {REPO}#881",
        )

    def test_no_oldest_reads_as_before(self):
        self.assertEqual(boardsweep.board_line(2, 1, 0), "board kept: 2 added, 1 status set")


def site(repo=REPO):
    return boarddoctor.BoardSite(
        repo=repo,
        variant="board",
        board=None,
        drift_max_age_s=600,
    )


class DoctorOffboardTest(unittest.TestCase):
    def test_no_missing_reads_ok(self):
        row = boarddoctor.offboard_row(site(), [], now=T0)
        self.assertEqual(row.status, "ok")

    def test_recently_missing_reads_ok(self):
        missing = [(REPO, 881, 2, T0)]
        row = boarddoctor.offboard_row(site(), missing, now=T0 + 600.0)
        self.assertEqual(row.status, "ok")

    def test_missing_past_three_passes_warns(self):
        missing = [(REPO, 881, 4, T0), (REPO, 882, 5, T0)]
        row = boarddoctor.offboard_row(site(), missing, now=T0 + 3600.0)
        self.assertEqual(row.status, "warn")
        self.assertIn("#881", row.detail)


class DriveOldestLineTest(unittest.TestCase):
    """The pass summary names the oldest issue still off the board."""

    def test_board_kept_line_names_oldest_off_board(self):
        from tests.test_board_adopt import AdoptingBoardTracker
        from tests.test_drive import hermetic_pass, stored

        tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-oldest-")
        self.addCleanup(tmp.cleanup)
        store = stored(
            os.path.join(tmp.name, "board.sqlite"),
            [(REPO, 7, "open"), (REPO, 8, "open"), (REPO, 9, "open")],
        )
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        fake = AdoptingBoardTracker(
            items=[reading(repo=REPO, number=7, updated_at=2000.0)],
            board_items=[reading(repo=REPO, number=7, updated_at=2000.0)],
            adopt_report=tracker.BoardAdopt((f"{REPO}#8",), (), (), None),
        )
        code = hermetic_pass(
            store,
            os.path.join(tmp.name, "drive.lock"),
            out,
            err,
            plan=False,
            tracker_factory=lambda repo: fake,
        )
        self.assertEqual(code, drive.OK)
        self.assertIn(
            f"korapy drive: board kept: 1 added, drift remaining: 2, oldest off-board: {REPO}#9",
            err.getvalue(),
        )


class ClosedItemFallbackTest(unittest.TestCase):
    def tracker_with_unknown(self, run):
        from korapy import trackers

        run.script("BoardSchemaByNumber", [schema_payload(*full_schema_fields())])
        tracker_obj = trackers.BoardBackedTracker(
            config(), run, pacer=FakePacer(), max_pages=5, adopt_limit=20
        )
        patcher = mock.patch.object(
            type(tracker_obj),
            "_fetch_single",
            side_effect=tracker.TrackerError(board_mod.UNKNOWN_BOARD_ITEM),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return tracker_obj

    def test_a_closed_issue_missing_from_the_board_reads_closed(self):
        run = BoardFakeRun()
        rest_issue(run, 7, repo=REPO, state="closed")
        found = self.tracker_with_unknown(run).item(REPO, 7)
        self.assertEqual(found.state, "closed")

    def test_an_open_issue_missing_from_the_board_still_raises(self):
        run = BoardFakeRun()
        rest_issue(run, 8, repo=REPO, state="open")
        with self.assertRaises(tracker.TrackerError):
            self.tracker_with_unknown(run).item(REPO, 8)


class BatchAdoptRefusalTest(unittest.TestCase):
    """A repo-level adopt refusal retries uncooled: loud, never silent.

    Only per-item refusals name a stuck card to set aside; a batch
    rejection carries no target, so the step surfaces one refused line
    every pass and tries the whole adopt again next pass. The missing
    set still counts the rows and the doctor warns past the stall
    bound, so the stall stays visible instead of cooling invisible.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-batch-refusal-")
        self.addCleanup(self.tmp.cleanup)
        self.store = board.open_store(os.path.join(self.tmp.name, "board.sqlite"))
        self.addCleanup(self.store.close)

    def poll(self, reader, now):
        return sync.sync_board_repo(
            self.store,
            reader,
            schema(),
            REPO,
            operators=["alice"],
            now=now,
            max_pages=5,
        )

    def test_a_batch_rejection_is_refused_uncooled_and_retried(self):
        reader = AdoptingReader(
            [reading(repo=REPO, number=1, updated_at=T0)],
            adopt_report=tracker.TrackerRejected("board rejected: []"),
        )
        first = self.poll(reader, T0)
        self.assertEqual(first.refused, (f"{REPO}: board rejected: []",))
        self.assertEqual(first.adopted, ())
        self.assertEqual(self.store.add_cooling_for(REPO, now=T0), [])
        second = self.poll(reader, T0 + 300.0)
        self.assertEqual(second.refused, first.refused)
        self.assertEqual(len(reader.adopt_calls), 2)


class StatusCoolingScopeTest(unittest.TestCase):
    """Only persistent write refusals cool; transient failures retry next pass."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-status-scope-")
        self.addCleanup(self.tmp.cleanup)
        self.count = 0

    def attempt(self, text, *, now=T0):
        self.count += 1
        store = board.open_store(os.path.join(self.tmp.name, f"scope-{self.count}.sqlite"))
        self.addCleanup(store.close)
        reader = FakeStatusReader(
            write_errors={(REPO, 901): tracker.TrackerError(text)},
        )
        cards = [closed_card(901)]
        return (
            store,
            reader,
            sync.sync_board_status(store, reader, status_schema(), REPO, cards, now=now),
        )

    def test_transient_errors_retry_every_pass(self):
        for text in (
            "boom (HTTP 500)",
            "read timed out after 30s",
            "unusable board answer: '<html>not json</html>'",
        ):
            with self.subTest(text=text):
                store, reader, first = self.attempt(text)
                self.assertEqual(len(first.status_errors), 1)
                self.assertEqual(store.add_cooling_for(REPO, now=T0 + 300.0), [])
                second = sync.sync_board_status(
                    store,
                    reader,
                    status_schema(),
                    REPO,
                    [closed_card(901)],
                    now=T0 + 300.0,
                )
                self.assertEqual(len(second.status_errors), 1)
                self.assertEqual(len(reader.writes), 2)

    def test_persistent_errors_cool_for_an_hour(self):
        for text in (
            f"{board_mod.UNKNOWN_BOARD_ITEM} {REPO}#901",
            "board field 'Status' for board_status is missing",
            "bad board option 'OPT_9' for 'board_status'",
            "board option 'OPT_9' is not on field 'Status'",
            f"board item {REPO}#901 not found within 5 pages",
            'board rejected: [{"type": "FORBIDDEN"}]',
            "board value for a select field is text",
            "unusable board answer: board value for PVTF_1 is not text",
            "unusable board answer: board value for PVTF_1 is not a select",
            "unusable board answer: board item is not an object: 7",
            "unusable board answer: board field values are not a list",
        ):
            with self.subTest(text=text):
                store, reader, first = self.attempt(text)
                self.assertEqual(len(first.status_errors), 1)
                self.assertTrue(store.add_skip_cooling(REPO, 901, now=T0 + 300.0))
                second = sync.sync_board_status(
                    store,
                    reader,
                    status_schema(),
                    REPO,
                    [closed_card(901)],
                    now=T0 + 300.0,
                )
                self.assertEqual(second.status_errors, ())
                self.assertEqual(len(reader.writes), 1)


class SharedMarkerPinTest(unittest.TestCase):
    """The real refused line parses to its real target: one marker, one fact."""

    def test_the_real_adder_line_parses_to_its_target(self):
        from tests.test_board_provision import ProvisionFakeRun
        from korapy.github import gh

        run = ProvisionFakeRun()
        run.script("AddItem", [gh.GhError("other", "boom")])
        report = board_mod.add_missing_issues(
            run,
            FakePacer(),
            project_id="PVT_1",
            present=set(),
            candidates=[("I_2", "I_2", f"{REPO}#2")],
            limit=None,
        )
        self.assertEqual(len(report.refused), 1)
        self.assertIn(board_mod.ADD_REFUSED_PREFIX.strip(), report.refused[0])
        self.assertIn(board_mod.ADD_REFUSED_SEPARATOR.strip(), report.refused[0])
        self.assertEqual(board_mod.refused_add_target(report.refused[0]), (REPO, 2))

    def test_the_unknown_item_marker_is_one_constant(self):
        self.assertIn(board_mod.UNKNOWN_BOARD_ITEM, f"{board_mod.UNKNOWN_BOARD_ITEM} {REPO}#7")
        self.assertTrue(sync._coolable_status_error(f"{board_mod.UNKNOWN_BOARD_ITEM} {REPO}#7"))


class DriveOldestScopeTest(unittest.TestCase):
    """The pass summary names the oldest off-board issue of a driven repo."""

    def test_an_undriven_repo_never_names_the_stall(self):
        from tests.test_board_adopt import AdoptingBoardTracker
        from tests.test_drive import hermetic_pass, stored

        tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-oldest-scope-")
        self.addCleanup(tmp.cleanup)
        store = stored(
            os.path.join(tmp.name, "board.sqlite"),
            [(REPO, 7, "open"), (REPO, 8, "open"), (REPO, 9, "open")],
        )
        self.addCleanup(store.close)
        store.note_missing("example/other", 1, now=1500.0)
        out, err = io.StringIO(), io.StringIO()
        fake = AdoptingBoardTracker(
            items=[reading(repo=REPO, number=7, updated_at=2000.0)],
            board_items=[reading(repo=REPO, number=7, updated_at=2000.0)],
            adopt_report=tracker.BoardAdopt((f"{REPO}#8",), (), (), None),
        )
        code = hermetic_pass(
            store,
            os.path.join(tmp.name, "drive.lock"),
            out,
            err,
            plan=False,
            tracker_factory=lambda repo: fake,
            driven={"proj": frozenset([REPO])},
        )
        self.assertEqual(code, drive.OK)
        self.assertIn(f"oldest off-board: {REPO}#9", err.getvalue())
        self.assertNotIn("example/other#1", err.getvalue())


if __name__ == "__main__":
    unittest.main()
