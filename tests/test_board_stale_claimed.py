"""Stale claimed cards: the shared check, the hold rule and the attention text.

A card in Claimed with no live agent and no open pull request older
than ``board.claimed_max_age_s`` is listed with its age and the last
agent event; a held card is never Claimed. Fakes only: plain row
dicts, no store, no network.
"""

import unittest

from korapy import boardsweep, boardstatus


REPO = "example/demo"
NOW = 1_800_000_000.0
DAY = 86400.0


def row(number, *, age_s=3 * DAY, agent="drive-abc-7", labels=(), last_event="", **over):
    params = {
        "repo": REPO,
        "number": number,
        "claimed_at": NOW - age_s,
        "agent": agent,
        "labels": list(labels),
        "last_event": last_event,
    }
    params.update(over)
    return params


class ClaimedWindowTest(unittest.TestCase):
    def test_default_window_is_24_hours(self):
        self.assertEqual(boardsweep.DEFAULT_CLAIMED_MAX_AGE_S, 86400)

    def test_unreadable_window_reads_as_default(self):
        for bad in (None, True, "x", float("nan"), 0, -5):
            self.assertEqual(boardsweep.claimed_window_or_default(bad), 86400)

    def test_readable_window_passes_through(self):
        self.assertEqual(boardsweep.claimed_window_or_default(60), 60)

    def test_setting_is_registered_once(self):
        from korapy import settings

        self.assertIn("korapy.boardsweep", settings.PROVIDERS)
        self.assertEqual(settings.REGISTRY["board.claimed_max_age_s"].default, 86400)


class StaleClaimedTest(unittest.TestCase):
    def test_a_stale_card_with_no_agent_and_no_pull_is_listed(self):
        (found,) = boardsweep.stale_claimed(
            [row(7, last_event="last run failed")],
            live=set(),
            pulls=set(),
            now=NOW,
        )
        self.assertEqual((found.repo, found.number), (REPO, 7))
        self.assertEqual(found.age_s, 3 * DAY)
        self.assertEqual(found.last_event, "last run failed")

    def test_a_card_with_a_live_agent_rests(self):
        self.assertEqual(
            boardsweep.stale_claimed([row(7)], live={(REPO, 7)}, pulls=set(), now=NOW),
            (),
        )

    def test_a_card_with_an_open_pull_rests(self):
        self.assertEqual(
            boardsweep.stale_claimed([row(7)], live=set(), pulls={(REPO, 7)}, now=NOW),
            (),
        )

    def test_a_held_card_rests(self):
        self.assertEqual(
            boardsweep.stale_claimed([row(7, labels=["hold"])], live=set(), pulls=set(), now=NOW),
            (),
        )

    def test_a_young_claim_rests(self):
        self.assertEqual(
            boardsweep.stale_claimed([row(7, age_s=60)], live=set(), pulls=set(), now=NOW),
            (),
        )

    def test_a_review_round_rests(self):
        self.assertEqual(
            boardsweep.stale_claimed([row(7, review_round=True)], live=set(), pulls=set(), now=NOW),
            (),
        )

    def test_an_unclaimed_row_rests(self):
        self.assertEqual(
            boardsweep.stale_claimed([row(7, agent="")], live=set(), pulls=set(), now=NOW),
            (),
        )

    def test_unknown_liveness_lists_nothing(self):
        self.assertEqual(
            boardsweep.stale_claimed([row(7)], live=None, pulls=set(), now=NOW),
            (),
        )

    def test_unknown_pulls_does_not_rest_the_card(self):
        (found,) = boardsweep.stale_claimed([row(7)], live=set(), pulls=None, now=NOW)
        self.assertEqual(found.number, 7)

    def test_malformed_rows_are_skipped(self):
        self.assertEqual(
            boardsweep.stale_claimed(
                [{"repo": REPO}, None, "x"],
                live=set(),
                pulls=set(),
                now=NOW,
            ),
            (),
        )

    def test_missing_last_event_names_the_missing_entry(self):
        (found,) = boardsweep.stale_claimed([row(7)], live=set(), pulls=set(), now=NOW)
        self.assertEqual(found.last_event, "no registry entry")

    def test_results_sort_by_repo_and_number(self):
        found = boardsweep.stale_claimed([row(9), row(7)], live=set(), pulls=set(), now=NOW)
        self.assertEqual([item.number for item in found], [7, 9])


class DeriveHeldTest(unittest.TestCase):
    def test_a_held_live_claim_is_never_claimed(self):
        self.assertEqual(
            boardstatus.derive("open", False, True, held=True),
            boardstatus.AVAILABLE,
        )

    def test_a_held_live_claim_with_a_pull_reads_review(self):
        self.assertEqual(
            boardstatus.derive("open", True, True, held=True),
            boardstatus.REVIEW,
        )

    def test_a_held_closed_card_still_reads_done(self):
        self.assertEqual(
            boardstatus.derive("closed", False, True, held=True),
            boardstatus.DONE,
        )

    def test_unheld_cards_read_as_before(self):
        self.assertEqual(boardstatus.derive("open", False, True), boardstatus.CLAIMED)
        self.assertEqual(boardstatus.derive("open", True, True), boardstatus.CLAIMED)
        self.assertEqual(boardstatus.derive("open", True, False), boardstatus.REVIEW)


class StatusMovesHeldTest(unittest.TestCase):
    def test_a_held_claim_derives_available(self):
        names = {"Available": "opt-a", "Claimed": "opt-c"}
        ids = {boardstatus.AVAILABLE: "opt-a", boardstatus.CLAIMED: "opt-c"}
        card = boardsweep.Card(REPO, 7, "open", "Claimed", NOW)
        moves, _ = boardsweep.status_moves(
            [card],
            names=names,
            ids=ids,
            claims={(REPO, 7)},
            records={},
            pulls=set(),
            merged=set(),
            now=NOW,
            held={(REPO, 7)},
        )
        (move,) = moves
        self.assertEqual(move.want, "Available")

    def test_an_unheld_claim_still_derives_claimed(self):
        names = {"Available": "opt-a", "Claimed": "opt-c"}
        ids = {boardstatus.AVAILABLE: "opt-a", boardstatus.CLAIMED: "opt-c"}
        card = boardsweep.Card(REPO, 7, "open", "Available", NOW)
        moves, _ = boardsweep.status_moves(
            [card],
            names=names,
            ids=ids,
            claims={(REPO, 7)},
            records={},
            pulls=set(),
            merged=set(),
            now=NOW,
        )
        (move,) = moves
        self.assertEqual(move.want, "Claimed")


class DoctorStaleTest(unittest.TestCase):
    """The worker-stalled row skips held cards and cards with an open pull."""

    def seed(self, directory, number, agent, age_s, labels=()):
        import os

        from korapy import board as store

        handle = store.open_store(os.path.join(directory, "board.sqlite"))
        try:
            handle.upsert_item(
                store.Item(
                    repo="app",
                    number=number,
                    author="op",
                    state="open",
                    labels=list(labels),
                    priority="low",
                    title=f"Title {number}",
                    body="Body",
                    tracker_updated_at=NOW,
                ),
                operators=["op"],
                now=NOW,
            )
            handle.claim("app", number, agent, "host-1", now=NOW - age_s)
        finally:
            handle.close()

    def open_store(self, directory):
        import os

        from korapy import board as store

        return lambda: store.open_store(os.path.join(directory, "board.sqlite"))

    def test_a_held_card_is_not_stalled(self):
        import tempfile

        from korapy import doctor

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["hold"])
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s=DAY,
                now=NOW,
                hold_label="hold",
            )
        self.assertEqual(row.status, "ok")

    def test_a_card_with_an_open_pull_is_not_stalled(self):
        import tempfile

        from korapy import doctor

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s=DAY,
                now=NOW,
                pulls={("app", 7)},
            )
        self.assertEqual(row.status, "ok")

    def test_a_stale_card_without_a_pull_warns_with_its_age(self):
        import tempfile

        from korapy import doctor

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s=DAY,
                now=NOW,
                pulls=set(),
                hold_label="hold",
            )
        self.assertEqual(row.status, "warn")
        self.assertIn("app#7", row.detail)
        self.assertIn("no registry entry", row.detail)

    def test_no_hold_label_keeps_the_row_as_today(self):
        import tempfile

        from korapy import doctor

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["hold"])
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s=DAY,
                now=NOW,
            )
        self.assertEqual(row.status, "warn")

    def test_a_repo_hold_label_card_is_not_stalled(self):
        import tempfile

        from korapy import doctor

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["paused"])
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s=DAY,
                now=NOW,
                pulls=set(),
                hold_label="hold",
                hold_labels={"app": "paused"},
            )
        self.assertEqual(row.status, "ok")

    def test_a_repo_label_wins_over_the_host_label(self):
        import tempfile

        from korapy import doctor

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["hold"])
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s=DAY,
                now=NOW,
                pulls=set(),
                hold_label="hold",
                hold_labels={"app": "paused"},
            )
        self.assertEqual(row.status, "warn")

    def test_a_disagreed_repo_never_warns(self):
        import tempfile

        from korapy import doctor

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s=DAY,
                now=NOW,
                pulls=set(),
                hold_label="hold",
                hold_labels={"app": None},
            )
        self.assertEqual(row.status, "ok")

    def test_an_unmapped_repo_falls_back_to_the_host_label(self):
        import tempfile

        from korapy import doctor

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["hold"])
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s=DAY,
                now=NOW,
                pulls=set(),
                hold_label="hold",
                hold_labels={"other": "paused"},
            )
        self.assertEqual(row.status, "ok")

    def test_an_unreadable_window_reads_as_the_claimed_default(self):
        import tempfile

        from korapy import boardsweep, doctor

        self.assertEqual(boardsweep.DEFAULT_CLAIMED_MAX_AGE_S, 86400)
        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3600)
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [],
                max_age_s="many",
                now=NOW,
            )
        self.assertEqual(row.status, "ok")

    def test_a_newer_reviewer_entry_is_never_stalled(self):
        import tempfile

        from korapy import doctor

        worker = (
            {
                "id": "unit-7",
                "role": "worker",
                "outcome": "failed",
                "ended_at": NOW - 3 * DAY,
                "ticket": {"project": "", "repo": "app", "number": 7},
            },
            "finished",
        )
        reviewer = (
            {
                "id": "unit-9",
                "role": "reviewer",
                "outcome": None,
                "ended_at": NOW - DAY,
                "ticket": {"project": "", "repo": "app", "number": 7},
            },
            "finished",
        )
        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            (row,) = doctor.check_worker_stalled(
                self.open_store(directory),
                [worker, reviewer],
                max_age_s=DAY,
                now=NOW,
                pulls=set(),
                hold_label="hold",
            )
        self.assertEqual(row.status, "ok")


class DriveReleaseTest(unittest.TestCase):
    """The loop releases stale managed claims with a ticket comment."""

    def seed(self, directory, number, agent, age_s, labels=(), repo="app"):
        import os

        from korapy import board as store

        handle = store.open_store(os.path.join(directory, "board.sqlite"))
        handle.upsert_item(
            store.Item(
                repo=repo,
                number=number,
                author="op",
                state="open",
                labels=list(labels),
                priority="low",
                title=f"Title {number}",
                body="Body",
                tracker_updated_at=NOW,
            ),
            operators=["op"],
            now=NOW,
        )
        handle.claim(repo, number, agent, "host-1", now=NOW - age_s)
        return handle

    def release(self, handle, **over):
        import io

        from korapy import drive

        out = io.StringIO()
        events: list = []
        count = drive.release_stale_claims(
            handle,
            items=over.get("items", list(handle.items())),
            live_units=over.get("live_units", set()),
            agent_states=over.get("agent_states", {}),
            agent_tickets=over.get("agent_tickets", {}),
            pulls_by_key=over.get("pulls_by_key", {("app", 7): ()}),
            hold_label=over.get("hold_label", "hold"),
            hold_labels=over.get("hold_labels"),
            hold_disagreements=over.get("hold_disagreements"),
            stuck_project=over.get("stuck_project"),
            driven=over.get("driven"),
            finished=over.get("finished"),
            agent_roles=over.get("agent_roles"),
            tracker_factory=over.get("tracker_factory"),
            now=over.get("now", NOW),
            max_age_s=over.get("max_age_s", DAY),
            out=out,
            events=events,
            sync_failed_repos=over.get("sync_failed_repos"),
            budget_skipped_repos=over.get("budget_skipped_repos"),
        )
        return count, out.getvalue(), events

    def test_releases_a_stale_claim_with_a_comment(self):
        import tempfile

        bodies = []

        class FakeTracker:
            def comment(self, repo, number, body):
                bodies.append((repo, number, body))

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, _, events = self.release(handle, tracker_factory=lambda repo: FakeTracker())
            finally:
                handle.close()
        self.assertEqual(count, 1)
        [(repo, number, body)] = bodies
        self.assertEqual((repo, number), ("app", 7))
        self.assertIn("drive-aaa-7", body)
        self.assertIn("no live agent", body)
        self.assertIn("no open pull", body)
        [event] = events
        self.assertEqual(event["cause"], "stale-claim")
        self.assertEqual(event["ticket"], "app#7")

    def test_released_claim_is_cleared(self):
        import tempfile

        class FakeTracker:
            def comment(self, repo, number, body):
                pass

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                self.release(handle, tracker_factory=lambda repo: FakeTracker())
                claim = handle.claim_of("app", 7)
            finally:
                handle.close()
        self.assertTrue(claim is None or not claim.agent)

    def test_an_open_pull_keeps_the_claim(self):
        import tempfile

        from korapy.eligibility import LinkedPull

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, _, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    pulls_by_key={("app", 7): (LinkedPull(number=9, state="open"),)},
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])
        self.assertTrue(kept)

    def test_a_merged_pull_alone_does_not_keep_the_claim(self):
        import tempfile

        from korapy.eligibility import LinkedPull

        class FakeTracker:
            def comment(self, repo, number, body):
                pass

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, _, _ = self.release(
                    handle,
                    tracker_factory=lambda repo: FakeTracker(),
                    pulls_by_key={("app", 7): (LinkedPull(number=9, state="merged"),)},
                )
            finally:
                handle.close()
        self.assertEqual(count, 1)

    def test_a_held_claim_is_kept(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["hold"])
            try:
                count, _, events = self.release(handle, tracker_factory=lambda repo: None)
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])

    def test_a_live_claim_is_kept(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, _, _ = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    live_units={("app", 7)},
                )
            finally:
                handle.close()
        self.assertEqual(count, 0)

    def test_unknown_liveness_prints_one_line_and_keeps(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, out, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    live_units=None,
                    agent_states=None,
                    agent_tickets=None,
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])
        self.assertTrue(kept)
        self.assertIn("liveness unknown, claims kept", out)

    def test_a_row_without_a_pulls_entry_prints_one_line_and_is_kept(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, out, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    pulls_by_key={},
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])
        self.assertTrue(kept)
        self.assertIn("app#7: pulls not checked this pass, claim kept", out)

    def test_a_young_claim_is_kept(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 60)
            try:
                count, _, _ = self.release(handle, tracker_factory=lambda repo: None)
            finally:
                handle.close()
        self.assertEqual(count, 0)

    def test_a_foreign_claim_is_kept(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "manual-9", 3 * DAY)
            try:
                count, _, events = self.release(handle, tracker_factory=lambda repo: None)
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])

    def test_unknown_pulls_keeps_the_claim(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, _, _ = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    pulls_by_key={},
                )
            finally:
                handle.close()
        self.assertEqual(count, 0)

    def test_no_tracker_defers_the_release(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, text, _ = self.release(handle, tracker_factory=None)
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertIn("deferred", text)
        self.assertTrue(kept)

    def test_a_failed_comment_keeps_the_claim(self):
        import tempfile

        from korapy import tracker as iface

        class FailingTracker:
            def comment(self, repo, number, body):
                raise iface.TrackerError("boom")

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, text, _ = self.release(handle, tracker_factory=lambda repo: FailingTracker())
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertIn("claim kept", text)
        self.assertTrue(kept)

    def test_a_release_race_keeps_the_new_claim(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)

            class RacingTracker:
                def comment(self, repo, number, body):
                    claim = handle.claim_of(repo, number)
                    handle.release(repo, number, claim.agent, claim.epoch, now=NOW)
                    handle.claim(repo, number, "drive-new-7", "host-1", now=NOW)

            try:
                count, text, events = self.release(
                    handle, tracker_factory=lambda repo: RacingTracker()
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertIn("raced a re-claim", text)
        self.assertEqual(kept, "drive-new-7")
        self.assertEqual(events, [])

    def test_a_failed_repo_refuses_with_its_claims_kept(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, text, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    sync_failed_repos={"app"},
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertIn("refused", text)
        self.assertIn("claims kept", text)
        self.assertTrue(kept)
        self.assertEqual(events, [])

    def test_a_research_row_awaiting_settlement_is_kept(self):
        import tempfile

        from korapy import tracker as iface

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=[iface.RESEARCH])
            try:
                count, _, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    finished={("app", 7): ("drive-aaa-7", "research", "ok")},
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertTrue(kept)
        self.assertEqual(events, [])

    def test_mixed_open_and_merged_pulls_keep_the_claim(self):
        import tempfile

        from korapy.eligibility import LinkedPull

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, _, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    pulls_by_key={
                        ("app", 7): (
                            LinkedPull(number=9, state="open"),
                            LinkedPull(number=10, state="merged"),
                        )
                    },
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertTrue(kept)
        self.assertEqual(events, [])

    def test_a_reviewer_round_is_never_released(self):
        import tempfile

        class FakeTracker:
            def comment(self, repo, number, body):
                pass

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, _, events = self.release(
                    handle,
                    tracker_factory=lambda repo: FakeTracker(),
                    agent_states={"unit-9": ("finished", NOW - 3 * DAY)},
                    agent_tickets={"unit-9": ("app", 7)},
                    agent_roles={"unit-9": "reviewer"},
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertTrue(kept)
        self.assertEqual(events, [])

    def test_a_per_project_hold_label_holds_its_cards(self):
        import tempfile

        def owners(repo, number):
            return "blue"

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["paused"])
            try:
                count, _, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    stuck_project=owners,
                    driven={"blue": ["app"]},
                    hold_labels={"blue": "paused"},
                )
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])

    def test_a_default_label_does_not_hold_a_custom_project(self):
        import tempfile

        def owners(repo, number):
            return "blue"

        class FakeTracker:
            def comment(self, repo, number, body):
                pass

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["hold"])
            try:
                count, _, events = self.release(
                    handle,
                    tracker_factory=lambda repo: FakeTracker(),
                    stuck_project=owners,
                    driven={"blue": ["app"]},
                    hold_labels={"blue": "paused"},
                )
            finally:
                handle.close()
        self.assertEqual(count, 1)
        self.assertEqual(len(events), 1)

    def test_a_disagreed_hold_label_keeps_the_claim(self):
        import tempfile

        bodies = []

        def owners(repo, number):
            return "blue"

        class FakeTracker:
            def comment(self, repo, number, body):
                bodies.append((repo, number, body))

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY, labels=["paused"])
            try:
                count, text, events = self.release(
                    handle,
                    tracker_factory=lambda repo: FakeTracker(),
                    stuck_project=owners,
                    driven={"blue": ["app"]},
                    hold_labels={"blue": "paused"},
                    hold_disagreements={"blue": ["paused", "stopped"]},
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])
        self.assertEqual(bodies, [])
        self.assertIn("left held", text)
        self.assertTrue(kept)

    def test_a_driven_membership_skip_logs_a_line_and_keeps(self):
        import tempfile

        def owners(repo, number):
            return "blue"

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, text, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    pulls_by_key={("app", 7): ()},
                    stuck_project=owners,
                    driven={"blue": ["other-repo"]},
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])
        self.assertTrue(kept)
        self.assertIn("app#7", text)
        self.assertIn("blue", text)
        self.assertIn("left held", text)

    def test_an_owner_with_no_driven_map_is_kept_like_the_stuck_path(self):
        import tempfile

        def owners(repo, number):
            return "blue"

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            try:
                count, text, events = self.release(
                    handle,
                    tracker_factory=lambda repo: None,
                    pulls_by_key={("app", 7): ()},
                    stuck_project=owners,
                    driven=None,
                )
                kept = handle.claim_of("app", 7).agent
            finally:
                handle.close()
        self.assertEqual(count, 0)
        self.assertEqual(events, [])
        self.assertTrue(kept)
        self.assertIn("app#7", text)
        self.assertIn("left held", text)

    def test_a_store_error_in_one_release_still_releases_the_rest(self):
        import tempfile

        from korapy import board as store

        commented = []

        class FakeTracker:
            def comment(self, repo, number, body):
                commented.append((repo, number))

        with tempfile.TemporaryDirectory(prefix="korapy-stale-") as directory:
            handle = self.seed(directory, 7, "drive-aaa-7", 3 * DAY)
            handle.upsert_item(
                store.Item(
                    repo="app",
                    number=8,
                    author="op",
                    state="open",
                    labels=[],
                    priority="low",
                    title="Title 8",
                    body="Body",
                    tracker_updated_at=NOW,
                ),
                operators=["op"],
                now=NOW,
            )
            handle.claim("app", 8, "drive-bbb-8", "host-1", now=NOW - 3 * DAY)
            real_release = handle.release

            def flaky_release(repo, number, agent, epoch, *, now):
                if (repo, number) == ("app", 7):
                    raise store.StoreError("row deleted mid-pass")
                return real_release(repo, number, agent, epoch, now=now)

            handle.release = flaky_release
            try:
                count, text, events = self.release(
                    handle,
                    tracker_factory=lambda repo: FakeTracker(),
                    pulls_by_key={("app", 7): (), ("app", 8): ()},
                )
            finally:
                handle.close()
        self.assertEqual(count, 1)
        self.assertIn(("app", 8), commented)
        self.assertIn("app#7", text)
        self.assertEqual([event["ticket"] for event in events], ["app#8"])

    def test_a_managed_claim_outside_policy_still_fetches_pulls(self):
        import io
        import os
        import tempfile

        from korapy import admission, board, drive
        from korapy import projects as projects_mod
        from tests.test_drive import policy_source
        from tests.test_tracker import FakeTracker

        with tempfile.TemporaryDirectory(prefix="korapy-stale-fetch-") as tmp:
            root = os.path.join(tmp, "ops", "blue")
            os.makedirs(root, exist_ok=True)
            with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[drive]\narea_prefix = ""\n')
            policy_path = os.path.join(tmp, "blue.py")
            with open(policy_path, "w", encoding="utf-8") as handle:
                handle.write(policy_source([]))
            project = projects_mod.Project(
                name="blue",
                unit_prefix="blue-agent-",
                root=root,
                eligibility=policy_path + ":eligible",
            )
            items = [
                board.Item(
                    repo="app",
                    number=7,
                    kind="issue",
                    title="Title 7",
                    body="Body",
                    state="open",
                    author="operator",
                    labels=[],
                    priority="high",
                    assignees=[],
                    url="https://example.com/app/7",
                    tracker_updated_at=1000.0,
                    extra={},
                    agent="drive-aaa-7",
                )
            ]
            fake = FakeTracker()
            out = io.StringIO()
            _, _, _, _, _, pulls_by_key, _ = drive._gate_all(
                items,
                [project],
                out,
                now=NOW,
                live_set=frozenset(),
                limits=admission.Limits(total=4),
                quota_for={"blue": drive.QuotaSource(chains={}, stale_after=10**12)},
                pool=None,
                ledger_data={},
                read_labels=lambda kind, repo, number: [],
                hold_label="hold",
                index_for=drive.pulls_index_for(lambda repo: fake),
                pulls_max_calls=20,
                claims_by_key={("app", 7): NOW - 3 * DAY},
                driven={"blue": frozenset({"app"})},
            )
        self.assertIsNotNone(pulls_by_key)
        self.assertIn(("app", 7), pulls_by_key or {})


if __name__ == "__main__":
    unittest.main()
