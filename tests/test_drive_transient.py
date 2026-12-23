"""Ticket 1417: a transient refusal never holds a ticket for the maintainer.

A restart or start refused for a transient admission reason (repo cap,
host cap, cpu or memory share, the daily start cap, the GitHub pacer,
the quota gate) keeps the claim, journals a wait and is retried on the
next pass; only a permanent reason holds a ticket for the maintainer. Fakes
only: the store is temporary, the stop and relaunch seams are recording
doubles, the tracker is an in-memory double. No `gh`, no systemd, no
network, no real state dir.
"""

import io
import os
import tempfile
import unittest
from types import SimpleNamespace

from korapy import admission, board, doctor, drive, drivestate, launch, starve, why
from tests.test_drive import stored
from tests.test_drive_claims import FakeLauncher
from tests.test_drive_stuck import (
    AGENT,
    GONE_S,
    HOST,
    NOW,
    OLD,
    STALE_S,
    FakeStop,
    claimed,
)
from tests.test_tracker import FakeTracker, reading

REPO_CAP = "refused: acme/app at 3 of 2 repo cap, start refused"
CPU_SHARE = "refused: blue over its 500m cpu share, start refused"
HOST_FULL = "refused: host full for worker; try a smaller role or wait"
QUOTA = "app#7: quota refuses worker: skipped"
PACER = "graphql: API rate limit exceeded, retry after 60s"
EXHAUSTED = "role 'default' has no live provider (no reset known): try later"


class TransientNoteTest(unittest.TestCase):
    def test_gate_capacity_codes_read_transient(self):
        self.assertEqual(
            starve.transient_note(drivestate.DAY_CAP_CODE, "day cap reached"), "daily start cap"
        )
        self.assertEqual(
            starve.transient_note(drivestate.QUOTA_CODE, "quota refuses"), "provider quota"
        )
        self.assertEqual(starve.transient_note(admission.REPO_CAP, "at cap"), "repo cap")
        self.assertEqual(
            starve.transient_note(admission.PROJECT_CEILING, "at ceiling"), "project ceiling"
        )
        self.assertEqual(starve.transient_note(admission.TOTAL_FULL, "host full"), "host full")
        self.assertEqual(starve.transient_note(admission.RESERVE, "reserve held"), "host reserve")
        self.assertEqual(starve.transient_note(admission.LOAD, "host load"), "host load")

    def test_launch_texts_read_transient(self):
        cases = [
            (REPO_CAP, "repo cap"),
            (CPU_SHARE, "resource share"),
            (HOST_FULL, "host full"),
            (
                "start a r#1 refused: host full (3 of 4); reserve 1 slot(s) "
                "held for resumes and reviews (admission.reserve_for_resumes)",
                "host reserve",
            ),
            ("host saturated (load 9.1 per cpu): launches wait", "host full"),
            ("host load 9.1 per cpu above 1.2, start refused", "host load"),
            ("project at 4 of 3 ceiling, start refused", "project ceiling"),
            ("app#7: day cap reached (3 of 3), not started", "daily start cap"),
            (QUOTA, "provider quota"),
            (EXHAUSTED, "provider quota"),
            (PACER, "GitHub pacer"),
            ("graphql: RATE_LIMITED, reset at 12:00", "GitHub pacer"),
            ("pacer stalled at the shared bucket, waiting", "GitHub pacer"),
        ]
        for text, note in cases:
            with self.subTest(text=text):
                self.assertEqual(starve.transient_text(text), note)
                self.assertEqual(starve.transient_note("launch", f"not started: {text}"), note)

    def test_ticket_level_skips_read_permanent(self):
        for code, reason in [
            ("hold", "app#7 carries hold: held for the maintainer, no resume"),
            ("human", "app#7 carries needs-decision, waiting on the maintainer, never started"),
            ("blocked", "app#7: blocked by app#3, start refused"),
            ("area", "app#7: area `ci` held by app#9, start refused"),
            ("branch-green", "app#7: default branch is red, fresh start refused"),
            ("row", "app#7: linked pulls unreadable, start refused"),
            ("claim", "app#7: claim unreadable, fix refused (locked)"),
            ("launch", "race lost, already live (blue-agent-app-7)"),
            ("launch", "not started: no bus"),
            ("launch", "not started: boom"),
            (None, QUOTA),
            ("", ""),
        ]:
            with self.subTest(code=code):
                self.assertIsNone(starve.transient_note(code, reason))
        self.assertIsNone(starve.transient_text(None))
        self.assertIsNone(starve.transient_text("disk critically low, try later"))

    def test_the_wait_partition_is_narrower_than_the_watchdog_by_design(self):
        from korapy import starve as watchdog

        disk_low = "not started: disk critically low, try later: /state has 1 free"
        self.assertEqual(watchdog.classify_refusal("launch", disk_low), "load")
        self.assertIsNone(watchdog.transient_note("launch", disk_low))
        self.assertEqual(
            watchdog.classify_refusal("launch", "not started: boom"), "no-eligible-work"
        )
        self.assertIsNone(watchdog.transient_note("launch", "not started: boom"))


class WaitingCodeTest(unittest.TestCase):
    def test_waiting_code_classifies_through_the_parenthesized_kind(self):
        cases = {
            "share": "share",
            "cap": "ceiling",
            "load": "load",
            "pause": "pause",
            "disk": "load",
        }
        for kind, cause in cases.items():
            with self.subTest(kind=kind):
                reason = f"start admitted; app#7: waiting for a slot ({kind}), next try in 2m"
                self.assertEqual(starve.classify_refusal("waiting", reason), cause)

    def test_waiting_code_without_a_known_kind_reads_no_eligible_work(self):
        for reason in (
            "app#7: waiting for a slot (slot), next try in 2m",
            "app#7: waiting for a slot",
            "",
        ):
            with self.subTest(reason=reason):
                self.assertEqual(starve.classify_refusal("waiting", reason), "no-eligible-work")

    def test_waiting_code_notes_through_the_parenthesized_kind(self):
        cases = {
            "share": "resource share",
            "cap": "project ceiling",
            "load": "host load",
            "pause": "pause file",
        }
        for kind, note in cases.items():
            with self.subTest(kind=kind):
                reason = f"start admitted; app#7: waiting for a slot ({kind}), next try in 2m"
                self.assertEqual(starve.transient_note("waiting", reason), note)

    def test_waiting_code_without_a_known_kind_reads_no_note(self):
        for reason in (
            "app#7: waiting for a slot (slot), next try in 2m",
            "app#7: waiting for a slot (disk), next try in 2m: disk critically low, try later",
            "",
        ):
            with self.subTest(reason=reason):
                self.assertIsNone(starve.transient_note("waiting", reason))

    def test_waiting_skips_keep_startable_pressure(self):
        line = starve.summarize(
            [
                (
                    "skip",
                    "waiting",
                    "start admitted; app#7: waiting for a slot (share), next try in 2m",
                )
            ],
            started=0,
            live=0,
            cap=4,
        )
        self.assertEqual(line["startable"], 1)
        self.assertEqual(line["causes"], {"share": 1})


class HandleStuckTransientTest(unittest.TestCase):
    """Transient stop/launch failures keep the claim, stamp nothing and journal a wait."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-transient-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.budget = os.path.join(self.tmp.name, "restarts.json")

    def sweep(self, store, **over):
        values = {
            "agent_states": {},
            "stale_s": STALE_S,
            "gone_s": GONE_S,
            "live_units": frozenset(),
            "now": NOW,
            "host": HOST,
            "stuck_project": lambda repo, number: "blue",
            "stop_unit": FakeStop(),
            "restarter": FakeLauncher(),
            "tracker_factory": lambda repo: self.fake,
            "restarts_path": self.budget,
            "read_labels": lambda kind, repo, number: [],
            "hold_label": "hold",
            "requested": {("app", 7)},
            "driven": {"blue": frozenset({"app"})},
        }
        values.update(over)
        out, err = io.StringIO(), io.StringIO()
        events = values.pop("events", None)
        if events is None:
            events = []
        result = drive.handle_stuck(store, out=out, err=err, events=events, **values)
        return result, out.getvalue(), events

    def test_repeated_transient_failures_never_stamp_or_hold(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        self.fake = FakeTracker([reading(repo="app", number=7, updated_at=OLD)])
        launcher = FakeLauncher()
        launcher.errors[("app", 7)] = launch.CapFull(REPO_CAP)
        events: list = []
        for step in range(3):
            (restarted, _capped), text, events = self.sweep(
                store, restarter=launcher, now=NOW + step * 10.0, events=events
            )
            self.assertEqual((restarted, _capped), (0, False))
            self.assertIn("restart launch failed", text)
            self.assertIn("claim kept", text)
        self.assertEqual(drive.load_restarts(self.budget), {})
        self.assertFalse(any(call[0] == "add_label" for call in self.fake.calls))
        self.assertFalse(any(call[0] == "comment" for call in self.fake.calls))
        kept = store.claim_of("app", 7)
        assert kept is not None
        self.assertEqual(kept.agent, AGENT)
        waits = [event for event in events if event.get("event") == "waiting"]
        self.assertEqual(len(waits), 3)
        self.assertTrue(all(event["ticket"] == "app#7" for event in waits))
        self.assertTrue(all(event["reason"] == "repo cap" for event in waits))

    def test_each_transient_family_journals_its_wait(self):
        cases = [
            (REPO_CAP, "repo cap"),
            (CPU_SHARE, "resource share"),
            (HOST_FULL, "host full"),
            (QUOTA, "provider quota"),
            (PACER, "GitHub pacer"),
            (EXHAUSTED, "provider quota"),
        ]
        for text, note in cases:
            with self.subTest(note=note):
                tmp = tempfile.TemporaryDirectory(prefix="korapy-transient-case-")
                self.addCleanup(tmp.cleanup)
                db = os.path.join(tmp.name, "board.sqlite")
                store = stored(db, [("app", 7, "open")])
                self.addCleanup(store.close)
                claimed(store, "app", 7)
                self.fake = FakeTracker([reading(repo="app", number=7, updated_at=OLD)])
                launcher = FakeLauncher()
                launcher.errors[("app", 7)] = launch.CapFull(text)
                (_restarted, _capped), _text, events = self.sweep(store, restarter=launcher)
                waits = [event for event in events if event.get("event") == "waiting"]
                self.assertEqual(
                    [(event["ticket"], event["reason"]) for event in waits],
                    [("app#7", note)],
                )
                self.assertIsNotNone(store.claim_of("app", 7))

    def test_a_permanent_launch_failure_journals_no_wait(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        self.fake = FakeTracker([reading(repo="app", number=7, updated_at=OLD)])
        launcher = FakeLauncher()
        launcher.errors[("app", 7)] = RuntimeError("boom")
        (_restarted, _capped), text, events = self.sweep(store, restarter=launcher)
        self.assertIn("claim kept", text)
        self.assertEqual(events, [])
        self.assertEqual(drive.load_restarts(self.budget), {})

    def test_a_freed_cap_restarts_on_the_next_pass(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        self.fake = FakeTracker([reading(repo="app", number=7, updated_at=OLD)])
        launcher = FakeLauncher()
        launcher.errors[("app", 7)] = launch.CapFull(REPO_CAP)
        (restarted, _capped), _text, _events = self.sweep(store, restarter=launcher)
        self.assertEqual(restarted, 0)
        del launcher.errors[("app", 7)]
        (restarted, _capped), _text, events = self.sweep(store, restarter=launcher, now=NOW + 10.0)
        self.assertEqual(restarted, 1)
        self.assertTrue(any(event.get("event") == "restart" for event in events))

    def test_the_give_up_comment_names_the_clearing_step(self):
        body = drive.give_up_body(
            "app", 7, observed="no registry entry and no live unit", restarts=3
        )
        self.assertIn("needs-decision", body)
        self.assertIn("remove the needs-decision label", body)


class WhyWaitingTest(unittest.TestCase):
    T0 = 1_800_000_000.0

    def test_transient_skips_read_waiting_with_age(self):
        journal = [
            {
                "event": "skip",
                "at": self.T0 - 100.0,
                "ticket": "owner/app#12",
                "code": "quota",
                "reason": "owner/app#12: quota refuses worker: skipped",
            }
        ]
        waiting = why.waiting_from_journal(journal, 12, self.T0)
        self.assertEqual(waiting, {"reason": "provider quota", "age_s": 100})

    def test_waiting_events_extend_the_wait_and_rerender(self):
        journal = [
            {
                "event": "waiting",
                "at": self.T0 - 300.0,
                "ticket": "owner/app#12",
                "reason": "repo cap",
            },
            {
                "event": "waiting",
                "at": self.T0 - 10.0,
                "ticket": "owner/app#12",
                "reason": "resource share",
            },
        ]
        doc = why.explain("app", 12, journal=journal, now=self.T0)
        self.assertEqual(doc["waiting"], {"reason": "resource share", "age_s": 300})
        text = why.render_text(doc)
        self.assertIn("waiting: resource share, retried each pass (waiting 300s)", text)

    def test_a_waiting_backoff_skip_reads_waiting_with_age(self):
        journal = [
            {
                "event": "skip",
                "at": self.T0 - 100.0,
                "ticket": "owner/app#12",
                "code": "waiting",
                "reason": "start admitted; owner/app#12: waiting for a slot (share), "
                "next try in 2m",
            }
        ]
        waiting = why.waiting_from_journal(journal, 12, self.T0)
        self.assertEqual(waiting, {"reason": "resource share", "age_s": 100})

    def test_a_start_and_a_permanent_skip_end_the_wait(self):
        journal = [
            {
                "event": "waiting",
                "at": self.T0 - 300.0,
                "ticket": "owner/app#12",
                "reason": "repo cap",
            },
            {
                "event": "skip",
                "at": self.T0 - 10.0,
                "ticket": "owner/app#12",
                "code": "blocked",
                "reason": "x",
            },
        ]
        self.assertIsNone(why.waiting_from_journal(journal, 12, self.T0))
        journal = [
            {
                "event": "waiting",
                "at": self.T0 - 300.0,
                "ticket": "owner/app#12",
                "reason": "repo cap",
            },
            {"event": "start", "at": self.T0 - 10.0, "ticket": "owner/app#12"},
        ]
        self.assertIsNone(why.waiting_from_journal(journal, 12, self.T0))

    def test_other_tickets_and_malformed_rows_are_ignored(self):
        journal = [
            {
                "event": "waiting",
                "at": self.T0 - 50.0,
                "ticket": "owner/app#77",
                "reason": "repo cap",
            },
            "not a row",
            {"event": "waiting", "at": self.T0 - 50.0, "ticket": None, "reason": "repo cap"},
            {"event": "waiting", "at": self.T0 - 50.0, "ticket": "owner/app#12", "reason": ""},
        ]
        self.assertIsNone(why.waiting_from_journal(journal, 12, self.T0))
        doc = why.explain("app", 99, now=self.T0)
        self.assertIsNone(doc["waiting"])
        self.assertNotIn("waiting:", why.render_text(doc))

    def test_a_longer_number_never_matches_its_suffix(self):
        journal = [
            {
                "event": "waiting",
                "at": self.T0 - 50.0,
                "ticket": "owner/app#12",
                "reason": "repo cap",
            },
        ]
        self.assertIsNone(why.waiting_from_journal(journal, 2, self.T0))
        self.assertEqual(
            why.waiting_from_journal(journal, 12, self.T0),
            {"reason": "repo cap", "age_s": 50},
        )

    def test_unreadable_clocks_read_an_unknown_age(self):
        journal = [{"event": "waiting", "ticket": "owner/app#12", "reason": "repo cap"}]
        self.assertEqual(
            why.waiting_from_journal(journal, 12, self.T0),
            {"reason": "repo cap", "age_s": None},
        )
        doc = why.explain("app", 12, journal=journal, now=self.T0)
        self.assertIn("waiting: repo cap, retried each pass", why.render_text(doc))


class FakeOpenStore:
    """An open-store double yielding namespace rows through a context manager."""

    def __init__(self, rows):
        self.rows = rows

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def items(self, state=None):
        del state
        return list(self.rows)


def held_row(repo, number):
    return SimpleNamespace(repo=repo, number=number, labels=["hold"])


class DoctorStrandedTest(unittest.TestCase):
    def test_a_held_ticket_with_a_transient_note_warns(self):
        store = FakeOpenStore([held_row("app", 7)])
        tail = [{"event": "waiting", "at": 1.0, "ticket": "app#7", "reason": "repo cap"}]
        rows = doctor.check_held_transient("hold", store, tail)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].name, "held-transient")
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("app#7", rows[0].detail)
        self.assertIn("repo cap", rows[0].detail)
        self.assertIn("hold label", rows[0].fix)

    def test_a_transient_skip_note_also_strands(self):
        store = FakeOpenStore([held_row("app", 7)])
        tail = [
            {
                "event": "skip",
                "at": 1.0,
                "ticket": "app#7",
                "code": "launch",
                "reason": "not started: graphql: API rate limit exceeded",
            }
        ]
        rows = doctor.check_held_transient("hold", store, tail)
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("GitHub pacer", rows[0].detail)

    def test_a_waiting_backoff_skip_also_strands(self):
        store = FakeOpenStore([held_row("app", 7)])
        tail = [
            {
                "event": "skip",
                "at": 1.0,
                "ticket": "app#7",
                "code": "waiting",
                "reason": "start admitted; app#7: waiting for a slot (share), next try in 2m",
            }
        ]
        rows = doctor.check_held_transient("hold", store, tail)
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("resource share", rows[0].detail)

    def test_held_without_a_note_and_notes_without_hold_read_ok(self):
        store = FakeOpenStore([held_row("app", 7)])
        tail = [
            {"event": "waiting", "at": 1.0, "ticket": "app#9", "reason": "repo cap"},
            {"event": "skip", "at": 1.0, "ticket": "app#7", "code": "blocked", "reason": "x"},
        ]
        rows = doctor.check_held_transient("hold", store, tail)
        self.assertEqual([(row.name, row.status) for row in rows], [("held-transient", "ok")])

    def test_missing_seams_read_no_row(self):
        store = FakeOpenStore([held_row("app", 7)])
        tail = [{"event": "waiting", "at": 1.0, "ticket": "app#7", "reason": "repo cap"}]
        self.assertEqual(doctor.check_held_transient(None, store, tail), [])
        self.assertEqual(doctor.check_held_transient("hold", None, tail), [])
        self.assertEqual(doctor.check_held_transient("hold", store, None), [])

    def test_a_broken_store_fails_the_row(self):
        def broken():
            raise board.StoreError("locked")

        rows = doctor.check_held_transient(
            "hold", broken, [{"event": "waiting", "ticket": "app#7", "reason": "repo cap"}]
        )
        self.assertEqual([(row.name, row.status) for row in rows], [("held-transient", "fail")])


if __name__ == "__main__":
    unittest.main()
