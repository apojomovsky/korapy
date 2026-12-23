"""Board drift: the shared finders the pass and the sweep run.

Pure moves over normalized cards plus the store reconciliation the
board step runs every poll. Fakes only: a real board store on a
scratch file, plain card data, no ``gh``, no network, no real state
dir.
"""

import os
import tempfile
import unittest
from unittest import mock

from korapy import board, boardsweep, boardstatus
from tests.test_tracker import reading


REPO = "example/demo"
T0 = 1_800_000_100.0

IDS = {
    boardstatus.AVAILABLE: "opt-a",
    boardstatus.CLAIMED: "opt-c",
    boardstatus.REVIEW: "opt-r",
    boardstatus.DONE: "opt-d",
}

NAMES = {"Available": "opt-a", "Claimed": "opt-c", "In review": "opt-r", "Done": "opt-d"}


def card(number, state="open", status="", updated_at=T0, repo=REPO):
    return boardsweep.Card(repo, number, state, status, updated_at)


def moves_for(cards, **over):
    params = {
        "names": dict(NAMES),
        "ids": dict(IDS),
        "claims": set(),
        "records": {},
        "pulls": set(),
        "merged": set(),
        "now": T0,
    }
    params.update(over)
    return boardsweep.status_moves(list(cards), **params)


class OpenIssuesTest(unittest.TestCase):
    """The one open-issue reading set behind every Status claim read."""

    def test_keeps_only_open_issues_among_cards_with_one_status(self):
        cards = [
            reading(number=7, state="open"),
            reading(number=8, state="closed"),
            reading(number=9, state="open", kind="pr"),
            reading(number=10, state="closed", kind="pr"),
            reading(number=11, state="open"),
        ]
        self.assertEqual([found.number for found in boardsweep.open_issues(cards)], [7, 11])

    def test_a_card_without_a_kind_reads_as_an_issue(self):
        cards = [card(7, status="Available"), card(8, state="closed", status="Available")]
        self.assertEqual(boardsweep.open_issues(cards), (cards[0],))

    def test_an_empty_or_missing_board_reads_as_no_cards(self):
        self.assertEqual(boardsweep.open_issues([]), ())
        self.assertEqual(boardsweep.open_issues(None), ())


class PollCardsTest(unittest.TestCase):
    def test_pull_requests_are_never_tickets(self):
        from korapy import tracker as iface

        item = iface.TrackerItem(
            repo=REPO,
            number=7,
            kind="pr",
            title="",
            body="",
            state="open",
            author="alice",
            labels=(),
            priority="",
            assignees=(),
            url="",
            updated_at=T0,
            from_fork=False,
            extra={"board_status": "Available"},
        )
        self.assertEqual(boardsweep.poll_cards([item]), [])

    def test_missing_status_reads_as_unset(self):
        from korapy import tracker as iface

        item = iface.TrackerItem(
            repo=REPO,
            number=7,
            kind="issue",
            title="",
            body="",
            state="open",
            author="alice",
            labels=(),
            priority="",
            assignees=(),
            url="",
            updated_at=T0,
            from_fork=False,
            extra={},
        )
        self.assertEqual(boardsweep.poll_cards([item]), [boardsweep.Card(REPO, 7, "open", "", T0)])

    def test_cards_sort_by_repo_and_number(self):
        found = [card(9), card(7)]
        self.assertEqual([item.number for item in boardsweep.poll_cards(found)], [7, 9])


class StatusMovesTest(unittest.TestCase):
    def test_closed_card_not_done_moves_to_done(self):
        moves, notes = moves_for([card(7, state="closed", status="Available")])
        self.assertEqual(notes, ())
        (move,) = moves
        self.assertEqual(move.kind, "set")
        self.assertEqual(move.want, "Done")
        self.assertEqual(move.derived, boardstatus.DONE)
        self.assertEqual(move.age_s, 0.0)

    def test_claimed_card_showing_available_moves_to_claimed(self):
        moves, _ = moves_for([card(7, status="Available", updated_at=T0 - 90)], claims={(REPO, 7)})
        (move,) = moves
        self.assertEqual((move.kind, move.want), ("set", "Claimed"))
        self.assertEqual(move.age_s, 90.0)

    def test_card_at_its_derived_value_with_no_record_rests(self):
        moves, _ = moves_for([card(7, status="Available")])
        self.assertEqual(moves, ())

    def test_card_at_its_derived_value_with_matching_record_rests(self):
        record = boardstatus.StatusRecord("opt-a", boardstatus.AVAILABLE)
        moves, _ = moves_for([card(7, status="Available")], records={(REPO, 7): record})
        self.assertEqual(moves, ())

    def test_manual_move_rests_until_derived_changes(self):
        record = boardstatus.StatusRecord("opt-c", boardstatus.CLAIMED)
        moves, _ = moves_for(
            [card(7, status="Available")],
            claims={(REPO, 7)},
            records={(REPO, 7): record},
        )
        self.assertEqual(moves, ())

    def test_manual_move_releases_when_derived_changes(self):
        record = boardstatus.StatusRecord("opt-c", boardstatus.CLAIMED)
        moves, _ = moves_for(
            [card(7, state="closed", status="Available")], records={(REPO, 7): record}
        )
        (move,) = moves
        self.assertEqual(move.want, "Done")

    def test_unmapped_derived_state_syncs_nothing(self):
        ids = dict(IDS)
        del ids[boardstatus.AVAILABLE]
        moves, _ = moves_for([card(7, status="Claimed")], ids=ids)
        self.assertEqual(moves, ())

    def test_open_card_rests_with_a_note_when_pulls_are_unknown(self):
        moves, notes = moves_for(
            [card(7, status="Available")],
            pulls=None,
            pulls_error="pulls lookup limited at 0 call(s)",
        )
        self.assertEqual(moves, ())
        self.assertEqual(notes, (f"{REPO}#7: pulls lookup limited at 0 call(s)",))

    def test_closed_card_needs_no_pulls(self):
        moves, notes = moves_for(
            [card(7, state="closed", status="Available")], pulls=None, pulls_error="boom"
        )
        self.assertEqual(len(moves), 1)
        self.assertEqual(notes, ())

    def test_open_pull_means_review(self):
        moves, _ = moves_for([card(7, status="Available")], pulls={7})
        (move,) = moves
        self.assertEqual(move.want, "In review")

    def test_merged_open_card_moves_to_done(self):
        moves, _ = moves_for([card(7, status="Available")], merged={7})
        (move,) = moves
        self.assertEqual((move.kind, move.want, move.derived), ("set", "Done", "done"))

    def test_merged_pull_beats_a_live_claim(self):
        moves, _ = moves_for(
            [card(7, status="Claimed")],
            claims={(REPO, 7)},
            pulls={7},
            merged={7},
        )
        (move,) = moves
        self.assertEqual(move.want, "Done")

    def test_merged_pull_beats_an_open_pull(self):
        moves, _ = moves_for([card(7, status="In review")], pulls={7}, merged={7})
        (move,) = moves
        self.assertEqual(move.want, "Done")

    def test_open_card_rests_with_a_note_when_merged_is_unknown(self):
        moves, notes = moves_for(
            [card(7, status="Available")],
            pulls=set(),
            merged=None,
            pulls_error="pulls lookup limited at 0 call(s)",
        )
        self.assertEqual(moves, ())
        self.assertEqual(notes, (f"{REPO}#7: pulls lookup limited at 0 call(s)",))

    def test_merged_card_needs_no_open_pull(self):
        moves, notes = moves_for(
            [card(7, state="open", status="Available")],
            pulls=set(),
            merged={7},
        )
        self.assertEqual(len(moves), 1)
        self.assertEqual(notes, ())

    def test_open_card_rests_when_pulls_are_unknown_despite_merged(self):
        moves, notes = moves_for(
            [card(7, state="open", status="Available")],
            pulls=None,
            merged={7},
            pulls_error="boom",
        )
        self.assertEqual(moves, ())
        self.assertEqual(notes, (f"{REPO}#7: boom",))

    def test_live_claim_beats_an_open_pull(self):
        moves, _ = moves_for([card(7, status="In review")], claims={(REPO, 7)}, pulls={7})
        (move,) = moves
        self.assertEqual(move.want, "Claimed")

    def test_ambiguous_display_name_resolves_to_neither(self):
        resolved = boardstatus.option_names(
            {"opt-a": "Available", "opt-c": "Available", "opt-r": "In review"}
        )
        self.assertEqual(resolved, {"In review": "opt-r"})


class MissingMovesTest(unittest.TestCase):
    def test_open_card_missing_from_the_board_moves_to_add(self):
        moves = boardsweep.missing_moves([card(7, updated_at=T0 - 30)], present={(REPO, 9)}, now=T0)
        (move,) = moves
        self.assertEqual((move.kind, move.want, move.derived, move.age_s), ("add", "", "", 30.0))

    def test_present_cards_and_closed_cards_rest(self):
        self.assertEqual(boardsweep.missing_moves([card(7)], present={(REPO, 7)}, now=T0), ())


class FormatMoveTest(unittest.TestCase):
    def test_add_move_names_the_board(self):
        move = boardsweep.Move(REPO, 7, "open", "", "", "add", "", 45.0)
        self.assertEqual(
            boardsweep.format_move(move),
            f"{REPO}#7: state open, add to board (drift 45s ago)",
        )

    def test_set_move_names_the_status(self):
        move = boardsweep.Move(REPO, 9, "closed", "Available", "done", "set", "Done", 600.0)
        self.assertEqual(
            boardsweep.format_move(move),
            f"{REPO}#9: state closed, set Status to 'Done' (drift 10m ago)",
        )


class BoardLineTest(unittest.TestCase):
    def test_quiet_pass_prints_nothing(self):
        self.assertIsNone(boardsweep.board_line(0, 0, 0))

    def test_changed_pass_names_what_changed(self):
        self.assertEqual(boardsweep.board_line(2, 1, 0), "board kept: 2 added, 1 status set")

    def test_found_drift_prints_the_remainder(self):
        self.assertEqual(boardsweep.board_line(0, 0, 3), "board kept: drift remaining: 3")
        self.assertEqual(boardsweep.board_line(1, 0, 2), "board kept: 1 added, drift remaining: 2")


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-boardsweep-")
        self.addCleanup(self.tmp.cleanup)
        self.store = board.open_store(os.path.join(self.tmp.name, "board.sqlite"))
        self.addCleanup(self.store.close)

    def seed(self, number, state="open", author="alice", agent=None):
        self.store.upsert_item(
            board.Item(
                repo=REPO,
                number=number,
                title="Title",
                body="Body",
                state=state,
                author=author,
                url="https://example.com/x",
                tracker_updated_at=T0,
            ),
            operators=["alice"],
            now=T0,
        )
        if agent is not None:
            self.store.claim(REPO, number, agent, "host-1", now=T0)

    def test_drifted_card_is_flagged_and_a_fixed_card_cleared(self):
        self.seed(7, state="closed")
        self.seed(9)
        self.store.note_drift(REPO, 9, now=T0 - 10)
        moves, _ = boardsweep.reconcile(
            self.store,
            REPO,
            cards=[card(7, state="closed", status="Available"), card(9, status="Available")],
            open_cards=boardsweep.store_cards(self.store.items(repo=REPO, state="open")),
            present={(REPO, 7), (REPO, 9)},
            names=dict(NAMES),
            ids=dict(IDS),
            pulls=set(),
            now=T0,
            complete=True,
            status_active=True,
            adopt_active=True,
        )
        self.assertEqual([(move.number, move.kind) for move in moves], [(7, "set")])
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, T0)])

    def test_first_sighting_wins(self):
        self.seed(7, state="closed")
        moves, _ = boardsweep.reconcile(
            self.store,
            REPO,
            cards=[card(7, state="closed", status="Available")],
            open_cards=boardsweep.store_cards(self.store.items(repo=REPO, state="open")),
            present={(REPO, 7)},
            names=dict(NAMES),
            ids=dict(IDS),
            pulls=set(),
            now=T0,
            complete=False,
            status_active=True,
            adopt_active=True,
        )
        self.assertEqual(len(moves), 1)
        boardsweep.reconcile(
            self.store,
            REPO,
            cards=[card(7, state="closed", status="Available")],
            open_cards=boardsweep.store_cards(self.store.items(repo=REPO, state="open")),
            present={(REPO, 7)},
            names=dict(NAMES),
            ids=dict(IDS),
            pulls=set(),
            now=T0 + 60,
            complete=False,
            status_active=True,
            adopt_active=True,
        )
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, T0)])

    def test_truncated_poll_leaves_missing_verdicts_alone(self):
        self.seed(7)
        self.store.note_drift(REPO, 7, now=T0 - 10)
        moves, _ = boardsweep.reconcile(
            self.store,
            REPO,
            cards=[card(9, status="Available")],
            open_cards=boardsweep.store_cards(self.store.items(repo=REPO, state="open")),
            present={(REPO, 9)},
            names=dict(NAMES),
            ids=dict(IDS),
            pulls=set(),
            now=T0,
            complete=False,
            status_active=True,
            adopt_active=True,
        )
        self.assertEqual(moves, ())
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, T0 - 10)])

    def test_complete_poll_flags_missing_and_clears_gone(self):
        self.seed(7)
        self.seed(9, state="closed")
        self.store.note_drift(REPO, 9, now=T0 - 10)
        moves, _ = boardsweep.reconcile(
            self.store,
            REPO,
            cards=[card(9, state="closed", status="Done")],
            open_cards=boardsweep.store_cards(self.store.items(repo=REPO, state="open")),
            present={(REPO, 9)},
            names=dict(NAMES),
            ids=dict(IDS),
            pulls=set(),
            now=T0,
            complete=True,
            status_active=True,
            adopt_active=True,
        )
        self.assertEqual([(move.number, move.kind) for move in moves], [(7, "add")])
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, T0)])

    def test_since_seeds_from_the_cards_last_change(self):
        self.seed(7, state="closed")
        old = T0 - 3600
        moves, _ = boardsweep.reconcile(
            self.store,
            REPO,
            cards=[card(7, state="closed", status="Available", updated_at=old)],
            open_cards=boardsweep.store_cards(self.store.items(repo=REPO, state="open")),
            present={(REPO, 7)},
            names=dict(NAMES),
            ids=dict(IDS),
            pulls=set(),
            now=T0,
            complete=True,
            status_active=True,
            adopt_active=True,
        )
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0].age_s, 3600)
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, old)])

    def test_missing_since_seeds_from_the_stored_row(self):
        self.store.upsert_item(
            board.Item(
                repo=REPO,
                number=7,
                title="Title",
                body="Body",
                state="open",
                author="alice",
                url="https://example.com/x",
                tracker_updated_at=T0 - 3600,
            ),
            operators=["alice"],
            now=T0 - 3600,
        )
        moves, _ = boardsweep.reconcile(
            self.store,
            REPO,
            cards=[],
            open_cards=boardsweep.store_cards(self.store.items(repo=REPO, state="open")),
            present=set(),
            names=dict(NAMES),
            ids=dict(IDS),
            pulls=set(),
            now=T0,
            complete=True,
            status_active=False,
            adopt_active=True,
        )
        self.assertEqual([(move.number, move.kind) for move in moves], [(7, "add")])
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, T0 - 3600)])

    def test_inactive_status_step_clears_present_flags_on_complete(self):
        self.seed(7, state="closed")
        self.store.note_drift(REPO, 7, now=T0 - 10)
        moves, _ = boardsweep.reconcile(
            self.store,
            REPO,
            cards=[card(7, state="closed", status="Available")],
            open_cards=[],
            present={(REPO, 7)},
            names=dict(NAMES),
            ids=dict(IDS),
            pulls=set(),
            now=T0,
            complete=True,
            status_active=False,
            adopt_active=True,
        )
        self.assertEqual(moves, ())
        self.assertEqual(self.store.drift_flags(), [])

    def reconcile(self, cards, *, live=None, pulls=frozenset(), merged=frozenset(), **over):
        params = {
            "open_cards": [],
            "present": {(card.repo, card.number) for card in cards},
            "names": dict(NAMES),
            "ids": dict(IDS),
            "pulls": set(pulls),
            "merged": set(merged),
            "now": T0,
            "complete": True,
            "status_active": True,
            "adopt_active": True,
        }
        params.update(over)
        return boardsweep.reconcile(self.store, REPO, cards=list(cards), live=live, **params)

    def test_unknown_liveness_reads_store_claims_as_live(self):
        self.seed(7, agent="agent-1")
        moves, _ = self.reconcile([card(7, status="Available")])
        (move,) = moves
        self.assertEqual(move.want, "Claimed")

    def test_live_claim_with_an_open_pull_moves_to_claimed(self):
        self.seed(7, agent="agent-1")
        moves, _ = self.reconcile([card(7, status="In review")], pulls={7}, live={(REPO, 7)})
        (move,) = moves
        self.assertEqual(move.want, "Claimed")
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, T0)])

    def test_dead_claim_with_an_open_pull_moves_to_review(self):
        self.seed(7, agent="agent-1")
        moves, _ = self.reconcile([card(7, status="Claimed")], pulls={7}, live=set())
        (move,) = moves
        self.assertEqual(move.want, "In review")

    def test_stale_claim_moves_to_available(self):
        self.seed(7, agent="agent-1")
        moves, _ = self.reconcile([card(7, status="Claimed")], live=set())
        (move,) = moves
        self.assertEqual(move.want, "Available")
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, T0)])

    def test_merged_open_card_with_a_gone_worker_moves_to_done(self):
        self.seed(7, agent="agent-1")
        moves, _ = self.reconcile([card(7, status="Claimed")], merged={7}, live=set())
        (move,) = moves
        self.assertEqual(move.want, "Done")
        self.assertEqual(self.store.drift_flags(), [(REPO, 7, T0)])

    def test_stale_claim_already_available_rests_and_clears_drift(self):
        self.seed(7, agent="agent-1")
        self.store.note_drift(REPO, 7, now=T0 - 10)
        moves, _ = self.reconcile([card(7, status="Available")], live=set())
        self.assertEqual(moves, ())
        self.assertEqual(self.store.drift_flags(), [])

    def test_claims_are_read_for_open_cards_only(self):
        self.seed(7, agent="agent-1")
        self.seed(8, state="closed")
        cards = [card(7, status="Available"), card(8, state="closed", status="Available")]
        with mock.patch.object(self.store, "claim_of", wraps=self.store.claim_of) as claim_of:
            moves, _ = self.reconcile(cards)
        self.assertEqual(claim_of.call_args_list, [mock.call(REPO, 7)])
        self.assertEqual(
            [(move.number, move.want) for move in moves], [(7, "Claimed"), (8, "Done")]
        )

    def test_closed_only_and_empty_polls_read_no_claims(self):
        with mock.patch.object(self.store, "claim_of", side_effect=AssertionError("claim read")):
            moves, _ = self.reconcile([card(8, state="closed", status="Available")])
            self.assertEqual([(move.number, move.want) for move in moves], [(8, "Done")])
            self.assertEqual(self.reconcile([]), ((), ()))

    def test_a_card_that_closes_between_polls_stops_reading_its_claim(self):
        self.seed(7, agent="agent-1")
        moves, _ = self.reconcile([card(7, status="Available")])
        self.assertEqual([move.want for move in moves], ["Claimed"])
        with mock.patch.object(self.store, "claim_of", side_effect=board.StoreError("corrupt")):
            moves, _ = self.reconcile([card(7, state="closed", status="Claimed")])
        self.assertEqual([move.want for move in moves], ["Done"])


if __name__ == "__main__":
    unittest.main()
