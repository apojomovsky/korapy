"""The drive backfill: release held low tickets when slots sit idle.

The loop holds low-priority review findings with the hold label so a
burst of them cannot collide; when slots sit idle and nothing else can
start, the backfill releases a bounded few per pass through the tracker
interface. Fakes only: no tracker, no store, no network.
"""

import hashlib
import io
import os
import tempfile
import unittest
from typing import Any

from korapy import admission, backfill, board, drive, settings
from korapy import tracker as iface
from tests.test_tracker import FakeTracker, reading


def held(number, **over):
    """One held low-priority candidate with sane defaults."""
    params: dict[str, Any] = {
        "project": "acme",
        "repo": "acme/app",
        "number": number,
        "priority": "low",
        "labels": ("hold", "priority:low"),
        "areas": (),
        "title": f"Finding {number}",
        "body_hash": backfill.body_hash(f"body {number}"),
        "updated_at": float(1000 + number),
    }
    params.update(over)
    return backfill.HeldTicket(**params)


def config(**over):
    """One enabled backfill config with sane defaults."""
    params: dict[str, Any] = {
        "enabled": True,
        "min_free_slots": 1,
        "max_per_pass": 3,
        "max_per_day": 20,
        "classes": ("low",),
        "require_green": True,
    }
    params.update(over)
    return backfill.BackfillConfig(**params)


def base(**over):
    """One pick context with idle slots and nothing startable."""
    params: dict[str, Any] = {
        "free_slots": {"acme": 8},
        "startable_exists": False,
        "branch_ok": {"acme/app": True},
        "claimed_areas": {"acme": set()},
        "used_today": 0,
    }
    params.update(over)
    return params


class SettingsTest(unittest.TestCase):
    def test_defaults_are_off_and_bounded(self):
        self.assertIs(settings.REGISTRY["drive.backfill.enabled"].default, False)
        self.assertEqual(settings.REGISTRY["drive.backfill.min_free_slots"].default, 1)
        self.assertEqual(settings.REGISTRY["drive.backfill.max_per_pass"].default, 3)
        self.assertEqual(settings.REGISTRY["drive.backfill.max_per_day"].default, 20)
        self.assertEqual(settings.REGISTRY["drive.backfill.classes"].default, "low")
        self.assertIs(
            settings.REGISTRY["drive.backfill.require_green_default_branch"].default, True
        )

    def test_classes_reject_unknown_ranks(self):
        with self.assertRaises(ValueError):
            backfill.parse_classes("low, urgent-ish")
        with self.assertRaises(ValueError):
            backfill.parse_classes("")


class EligibilityTest(unittest.TestCase):
    def test_eligible_low_ticket_passes(self):
        self.assertIsNone(
            backfill.ineligible_reason(held(7), config(), branch_ok={"acme/app": True})
        )

    def test_wrong_class_is_refused(self):
        ticket = held(7, priority="normal")
        reason = backfill.ineligible_reason(ticket, config(), branch_ok={"acme/app": True})
        self.assertIn("normal", reason or "")

    def test_blocked_labels_are_refused(self):
        for label in ("design", "security", "public-interface", "needs-decision"):
            with self.subTest(label=label):
                ticket = held(7, labels=("hold", "priority:low", label))
                reason = backfill.ineligible_reason(ticket, config(), branch_ok={"acme/app": True})
                self.assertIn(label, reason or "")

    def test_area_overlap_is_refused(self):
        ticket = held(7, areas=(("ci",),))
        ctx = base(claimed_areas={"acme": {("ci", "suite")}})
        reason = backfill.ineligible_reason(
            ticket, config(), branch_ok=ctx["branch_ok"], claimed_areas=ctx["claimed_areas"]["acme"]
        )
        self.assertIn("ci", reason or "")

    def test_red_branch_is_refused(self):
        ctx = base(branch_ok={"acme/app": False})
        reason = backfill.ineligible_reason(held(7), config(), branch_ok=ctx["branch_ok"])
        self.assertIn("green", reason or "")

    def test_unreadable_branch_is_refused(self):
        ctx = base(branch_ok={})
        reason = backfill.ineligible_reason(held(7), config(), branch_ok=ctx["branch_ok"])
        self.assertIn("green", reason or "")

    def test_unknown_and_running_branches_fail_closed(self):
        for sentinel in (drive.BRANCH_UNKNOWN, drive.BRANCH_RUNNING):
            with self.subTest(sentinel=sentinel):
                reason = backfill.ineligible_reason(
                    held(7), config(), branch_ok={"acme/app": sentinel}
                )
                self.assertIn("unreadable", reason or "")


class PickTest(unittest.TestCase):
    def test_oldest_first(self):
        tickets = [held(9), held(7), held(8)]
        found = backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **base()
        )
        self.assertEqual([t.number for t in found.picked], [7, 8, 9])

    def test_one_per_distinct_area(self):
        tickets = [
            held(7, areas=(("ci",),), updated_at=1007.0),
            held(8, areas=(("ci", "suite"),), updated_at=1008.0),
            held(9, areas=(("docs",),), updated_at=1009.0),
        ]
        found = backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **base()
        )
        self.assertEqual([t.number for t in found.picked], [7, 9])
        self.assertTrue(any("area" in reason for _, reason in found.skipped))

    def test_max_per_pass_bounds_releases(self):
        tickets = [held(n) for n in (7, 8, 9, 10)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(max_per_pass=2),
            **base(),
        )
        self.assertEqual([t.number for t in found.picked], [7, 8])

    def test_daily_bound_exhausted_releases_nothing(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(used_today=20),
        )
        self.assertEqual(found.picked, ())
        self.assertTrue(any("daily" in reason for _, reason in found.skipped))

    def test_startable_work_stands_the_pass_down(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(startable_exists=True),
        )
        self.assertEqual(found.picked, ())
        self.assertTrue(any("startable" in reason for _, reason in found.skipped))

    def test_no_free_slots_releases_nothing(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(free_slots={"acme": 0}),
        )
        self.assertEqual(found.picked, ())
        self.assertTrue(any("slot" in reason for _, reason in found.skipped))

    def test_duplicates_fold_and_report_once(self):
        first = held(7, title="Same finding", body_hash=backfill.body_hash("same"))
        second = held(8, title="Same finding", body_hash=backfill.body_hash("same"))
        third = held(9)
        tickets = [first, second, third]
        found = backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **base()
        )
        self.assertEqual([t.number for t in found.picked], [9])
        self.assertEqual(len(found.duplicate_groups), 1)
        group = found.duplicate_groups[0]
        self.assertEqual(group.key, ("Same finding", backfill.body_hash("same")))
        self.assertEqual(len(group.refs), 2)
        dup_skips = [reason for _, reason in found.skipped if "duplicate" in reason]
        self.assertEqual(len(dup_skips), 2)

    def test_duplicate_against_an_unheld_open_ticket(self):
        ticket = held(7, title="Shared", body_hash=backfill.body_hash("shared"))
        other = backfill.OpenTicket(
            repo="acme/app", number=21, title="Shared", body_hash=backfill.body_hash("shared")
        )
        found = backfill.pick(
            [ticket], [backfill.open_of(ticket), other], config=config(), **base()
        )
        self.assertEqual(found.picked, ())
        self.assertEqual(len(found.duplicate_groups), 1)

    def test_project_without_free_slots_keeps_other_projects(self):
        mine = held(7)
        other = held(8, project="other", repo="acme/other")
        tickets = [mine, other]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(
                free_slots={"acme": 0, "other": 2},
                branch_ok={"acme/app": True, "acme/other": True},
                claimed_areas={"acme": set(), "other": set()},
            ),
        )
        self.assertEqual([(t.project, t.number) for t in found.picked], [("other", 8)])


class FreeSlotsTest(unittest.TestCase):
    def test_free_slots_take_the_tighter_bound(self):
        self.assertEqual(
            backfill.free_slots(live_project=1, live_total=2, ceiling=4, total_cap=10), 3
        )
        self.assertEqual(
            backfill.free_slots(live_project=3, live_total=2, ceiling=4, total_cap=10), 1
        )

    def test_missing_ceiling_reads_the_host_bound(self):
        self.assertEqual(
            backfill.free_slots(live_project=1, live_total=9, ceiling=None, total_cap=10), 1
        )

    def test_full_host_reads_zero(self):
        self.assertEqual(
            backfill.free_slots(live_project=2, live_total=10, ceiling=4, total_cap=10), 0
        )


class ReleaseTest(unittest.TestCase):
    def test_release_comments_and_removes_the_hold(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["hold", "priority:low"])])
        outcome = backfill.release(tracker, "acme/app", 7, hold_label="hold", free_slots=8)
        self.assertEqual(outcome, "released")
        self.assertEqual(
            tracker.posted_comments[("acme/app", 7)],
            ["released by backfill: 8 free slots, no startable work"],
        )
        self.assertIn(("remove_label", "acme/app", 7, "hold"), tracker.calls)

    def test_rerun_without_the_hold_is_a_noop(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["priority:low"])])
        outcome = backfill.release(tracker, "acme/app", 7, hold_label="hold", free_slots=8)
        self.assertEqual(outcome, "already-released")
        self.assertNotIn(("acme/app", 7), tracker.posted_comments)
        self.assertNotIn(("remove_label", "acme/app", 7, "hold"), tracker.calls)

    def test_rerun_with_the_comment_posted_skips_the_comment(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["hold", "priority:low"])])
        tracker.comment_bodies[("acme/app", 7)] = [
            "released by backfill: 8 free slots, no startable work"
        ]
        outcome = backfill.release(tracker, "acme/app", 7, hold_label="hold", free_slots=8)
        self.assertEqual(outcome, "released")
        self.assertNotIn(("acme/app", 7), tracker.posted_comments)
        self.assertIn(("remove_label", "acme/app", 7, "hold"), tracker.calls)

    def test_tracker_errors_propagate(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["hold", "priority:low"])])
        tracker.comment_errors[("acme/app", 7)] = iface.TrackerError("boom")
        with self.assertRaises(iface.TrackerError):
            backfill.release(tracker, "acme/app", 7, hold_label="hold", free_slots=8)


class WhyTest(unittest.TestCase):
    def test_eligible_line_waits_for_a_slot(self):
        self.assertEqual(
            backfill.why_line(held(7), config=config(), **base()),
            "held: eligible for backfill, waiting for slot",
        )

    def test_ineligible_line_names_the_reason(self):
        ticket = held(7, priority="normal")
        line = backfill.why_line(ticket, config=config(), **base())
        self.assertTrue(line.startswith("held: backfill not eligible:"))
        self.assertIn("normal", line or "")


class StaticWhyTest(unittest.TestCase):
    def test_eligible_line_needs_no_pass_context(self):
        self.assertEqual(
            backfill.static_why_line(held(7), config()),
            "held: eligible for backfill, waiting for slot",
        )

    def test_static_refusal_names_the_cause(self):
        ticket = held(7, priority="normal")
        line = backfill.static_why_line(ticket, config())
        self.assertTrue(line.startswith("held: backfill not eligible:"))
        self.assertIn("normal", line or "")

    def test_duplicate_is_a_static_refusal(self):
        ticket = held(7, title="Shared", body_hash=backfill.body_hash("shared"))
        line = backfill.static_why_line(
            ticket, config(), duplicate_keys={("Shared", backfill.body_hash("shared"))}
        )
        self.assertEqual(line, "held: backfill not eligible: duplicate of another open ticket")

    def test_unheld_ticket_reports_not_held(self):
        ticket = held(7, labels=("priority:low",))
        line = backfill.static_why_line(ticket, config())
        self.assertIn("not held", line)

    def test_per_ticket_hold_label_wins(self):
        ticket = held(7, labels=("paused", "priority:low"), hold="paused")
        self.assertIsNone(backfill.static_reason(ticket, config()))
        self.assertIsNone(backfill.static_reason(ticket, config(), hold_label="other"))
        missing = held(7, labels=("priority:low",), hold="paused")
        self.assertIn("'paused'", backfill.static_reason(missing, config()) or "")


class DoctorTest(unittest.TestCase):
    def test_duplicate_groups_count_distinct_keys_once(self):
        first = backfill.OpenTicket(
            repo="acme/app", number=7, title="Same", body_hash=backfill.body_hash("same")
        )
        second = backfill.OpenTicket(
            repo="acme/app", number=8, title="Same", body_hash=backfill.body_hash("same")
        )
        third = backfill.OpenTicket(
            repo="acme/app", number=9, title="Other", body_hash=backfill.body_hash("other")
        )
        groups = backfill.duplicate_groups([first, second, third])
        self.assertEqual(len(groups), 1)
        self.assertEqual(sorted(groups[0].refs), ["acme/app#7", "acme/app#8"])

    def test_no_duplicates_reads_empty(self):
        self.assertEqual(backfill.duplicate_groups([]), [])


class DayCountTest(unittest.TestCase):
    def test_used_count_roundtrips_per_day(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            self.assertEqual(backfill.read_used(path, "2026-12-03"), 0)
            backfill.record_release(path, "2026-12-03")
            backfill.record_release(path, "2026-12-03")
            self.assertEqual(backfill.read_used(path, "2026-12-03"), 2)
            self.assertEqual(backfill.read_used(path, "2026-12-04"), 0)


class BodyHashTest(unittest.TestCase):
    def test_body_hash_is_stable_hex(self):
        self.assertEqual(backfill.body_hash("same"), hashlib.sha256(b"same").hexdigest())


def bitem(number, **over):
    """One open board item with hold-friendly defaults."""
    params: dict[str, Any] = {
        "repo": "acme/app",
        "number": number,
        "kind": "issue",
        "title": f"Finding {number}",
        "body": f"body {number}",
        "state": "open",
        "author": "op",
        "labels": ["hold", "priority:low"],
        "priority": "low",
        "assignees": [],
        "url": f"https://example.com/acme/app/{number}",
        "tracker_updated_at": float(1000 + number),
        "fetched_at": float(1000 + number),
        "extra": {},
    }
    params.update(over)
    return board.Item(**params)


def bskip(number=7, code="hold", verdict="skip", project="acme"):
    return drive.Gated(
        project=project,
        repo="acme/app",
        number=number,
        kind="start",
        verdict=verdict,
        reason="x",
        code=code,
    )


def blimits(total=10, ceiling=4):
    return admission.Limits(total=total, projects={"acme": {"floor": 0, "ceiling": ceiling}})


def btracker(number, **over):
    params: dict[str, Any] = {
        "repo": "acme/app",
        "number": number,
        "labels": ["hold", "priority:low"],
        "priority": "low",
        "title": f"Finding {number}",
        "body": f"body {number}",
    }
    params.update(over)
    return reading(**params)


class RunBackfillTest(unittest.TestCase):
    def run_step(self, tmp, **over):
        out, err, events = io.StringIO(), io.StringIO(), []
        params: dict[str, Any] = {
            "config": config(),
            "items": [bitem(7)],
            "gated": [bskip()],
            "started": 0,
            "live_set": set(),
            "limits": blimits(),
            "driven": {"acme": ["acme/app"]},
            "hold_label": "hold",
            "hold_labels": {},
            "branch_green": {"acme/app": True},
            "area_configs": {},
            "tracker_factory": lambda repo: FakeTracker(items=[btracker(7)]),
            "backfill_path": os.path.join(tmp, "backfill-day.json"),
            "today": "2026-12-03",
            "now": 1796236800.0,
            "out": out,
            "err": err,
            "note": events.append,
        }
        params.update(over)
        released = drive.run_backfill(**params)
        return released, out.getvalue(), err.getvalue(), events

    def test_idle_pass_releases_the_held_ticket(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, err, events = self.run_step(tmp)
        self.assertEqual(released, 1)
        self.assertIn("backfill: released acme/app#7 (4 free slots", out)
        self.assertEqual(err, "")
        kinds = [entry["event"] for entry in events]
        self.assertIn("backfill-release", kinds)

    def test_release_writes_comment_and_count(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            tracker = FakeTracker(items=[btracker(7)])
            released, _, _, _ = self.run_step(tmp, tracker_factory=lambda repo: tracker)
            self.assertEqual(released, 1)
            self.assertEqual(
                tracker.posted_comments[("acme/app", 7)],
                ["released by backfill: 4 free slots, no startable work"],
            )
            self.assertEqual(
                backfill.read_used(os.path.join(tmp, "backfill-day.json"), "2026-12-03"), 1
            )

    def test_disabled_config_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, err, events = self.run_step(tmp, config=config(enabled=False))
        self.assertEqual(released, 0)
        self.assertEqual(out, "")
        self.assertEqual(events, [])

    def test_proceeding_rows_stand_the_pass_down(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, _, events = self.run_step(tmp, gated=[bskip(verdict="start", code="")])
        self.assertEqual(released, 0)
        self.assertEqual(out, "")
        self.assertEqual(events, [])

    def test_started_pass_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, _, _ = self.run_step(tmp, started=1)
        self.assertEqual(released, 0)
        self.assertEqual(out, "")

    def test_full_host_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            live = {("acme", "acme/app", n) for n in range(1, 11)}
            released, out, _, _ = self.run_step(tmp, live_set=live)
        self.assertEqual(released, 0)
        self.assertEqual(out, "")

    def test_daily_bound_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            for _ in range(20):
                backfill.record_release(path, "2026-12-03")
            released, out, _, _ = self.run_step(tmp)
        self.assertEqual(released, 0)
        self.assertEqual(out, "")

    def test_red_branch_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, _, _ = self.run_step(tmp, branch_green={"acme/app": False})
        self.assertEqual(released, 0)
        self.assertEqual(out, "")

    def test_area_overlap_with_a_claim_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            items = [
                bitem(7, labels=["hold", "priority:low", "area:ci"]),
                bitem(8, labels=["area:ci"], priority="low"),
            ]
            items[1] = bitem(8, labels=["area:ci"], priority="low", agent="drive-abc-8")
            released, out, _, _ = self.run_step(
                tmp,
                items=items,
                tracker_factory=lambda repo: FakeTracker(items=[btracker(7)]),
                area_configs={"acme": ("area:", True, False)},
            )
        self.assertEqual(released, 0)
        self.assertEqual(out, "")

    def test_duplicates_report_once_and_stay_held(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            items = [
                bitem(7, title="Same", body="same"),
                bitem(8, title="Same", body="same"),
            ]
            released, out, _, events = self.run_step(
                tmp,
                items=items,
                tracker_factory=lambda repo: FakeTracker(
                    items=[btracker(7, title="Same", body="same")]
                ),
            )
        self.assertEqual(released, 0)
        self.assertIn("duplicate group 'Same'", out)
        self.assertIn("backfill-duplicates", [entry["event"] for entry in events])

    def test_tracker_errors_warn_and_continue(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            both = FakeTracker(items=[btracker(7), btracker(9, title="Finding 9", body="body 9")])
            both.comment_errors[("acme/app", 7)] = iface.TrackerError("boom")
            released, out, err, _ = self.run_step(
                tmp,
                items=[bitem(7), bitem(9, title="Finding 9", body="body 9")],
                tracker_factory=lambda repo: both,
            )
        self.assertEqual(released, 1)
        self.assertIn("backfill: released acme/app#9", out)
        self.assertIn("cannot release acme/app#7", err)

    def test_rerun_after_release_finds_nothing_held(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            tracker = FakeTracker(items=[btracker(7)])
            released, _, _, _ = self.run_step(tmp, tracker_factory=lambda repo: tracker)
            self.assertEqual(released, 1)
            again, out, _, _ = self.run_step(
                tmp,
                items=[bitem(7, labels=["priority:low"])],
                tracker_factory=lambda repo: tracker,
            )
        self.assertEqual(again, 0)
        self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
