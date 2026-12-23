"""Refused-resume backoff and waiting-for-a-slot display (ticket 2237)."""

import io
import os
import unittest
from pathlib import Path

from korapy import dashboard, drive
from tests import support


class RefusalKindTest(unittest.TestCase):
    def test_share_reason_reads_share(self):
        self.assertEqual(
            drive.refusal_kind("launch proj/worker refused: proj over its 100 cpu_m share"), "share"
        )

    def test_ceiling_reason_reads_cap(self):
        self.assertEqual(
            drive.refusal_kind("start proj app#7 refused: proj at 4 of 4 ceiling"), "cap"
        )

    def test_load_reason_reads_load(self):
        self.assertEqual(drive.refusal_kind("refused: host load 3.1 per cpu above max 1.2"), "load")

    def test_pause_reason_reads_pause(self):
        self.assertEqual(drive.refusal_kind("drive paused: waiting for the maintainer"), "pause")

    def test_disk_reason_reads_disk(self):
        self.assertEqual(
            drive.refusal_kind("disk critically low, try later: /state has 1.2 GiB free"),
            "disk",
        )

    def test_disk_short_refusal_reads_disk(self):
        self.assertEqual(drive.refusal_kind("disk critically low, try later"), "disk")

    def test_unknown_reason_reads_slot(self):
        self.assertEqual(drive.refusal_kind("not started: boom"), "slot")


class RefusedBackoffTest(unittest.TestCase):
    def test_repeated_refusals_lengthen_the_wait(self):
        first = drive.refused_backoff_s(1, base_s=60, max_s=900)
        second = drive.refused_backoff_s(2, base_s=60, max_s=900)
        third = drive.refused_backoff_s(3, base_s=60, max_s=900)
        self.assertLess(first, second)
        self.assertLess(second, third)

    def test_the_wait_caps_at_the_bound(self):
        self.assertEqual(drive.refused_backoff_s(99, base_s=60, max_s=900), 900)

    def test_same_reason_keeps_counting(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, base_s=60, max_s=900)
        again = drive.record_refusal(
            saved, "app", 7, "share still full", now=1060.0, base_s=60, max_s=900
        )
        self.assertEqual(again[("app", 7)]["count"], 2)

    def test_a_new_reason_resets_the_count(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, base_s=60, max_s=900)
        saved = drive.record_refusal(
            saved, "app", 7, "share still full", now=1060.0, base_s=60, max_s=900
        )
        reset = drive.record_refusal(
            saved, "app", 7, "host load high", now=1120.0, base_s=60, max_s=900
        )
        self.assertEqual(reset[("app", 7)]["count"], 1)
        self.assertEqual(reset[("app", 7)]["kind"], "load")

    def test_a_waiting_ticket_stays_waiting_until_its_next_try(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, base_s=60, max_s=900)
        entry = saved[("app", 7)]
        self.assertEqual(drive.refused_plan(saved, "app", 7, now=1000.0)[0], "wait")
        self.assertEqual(
            drive.refused_plan(saved, "app", 7, now=float(entry["next_at"]) + 1)[0], "go"
        )

    def test_a_freed_slot_clears_the_projects_waiters(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, base_s=60, max_s=900)
        saved = drive.record_refusal(
            saved, "other", 9, "share full", now=1000.0, base_s=60, max_s=900
        )
        cleared = drive.reset_refusals_on_free(
            saved,
            projects_for={("app", 7): "proj", ("other", 9): "other-proj"},
            freed_projects={"proj"},
        )
        self.assertNotIn(("app", 7), cleared)
        self.assertIn(("other", 9), cleared)

    def test_identical_reasons_do_not_log_again(self):
        empty, first_log = drive.record_refusal_with_logged({}, "app", 7, "share full", now=1000.0)
        self.assertTrue(first_log)
        # Same kind while waiting: the streak lengthens but stays quiet.
        saved2, again_log = drive.record_refusal_with_logged(
            empty, "app", 7, "share still full", now=1010.0
        )
        self.assertFalse(again_log)
        self.assertEqual(saved2[("app", 7)]["count"], 2)
        # A new kind logs again.
        _, new_log = drive.record_refusal_with_logged(
            saved2, "app", 7, "host load high", now=1020.0
        )
        self.assertTrue(new_log)


class ClaimBackoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-refused-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.state = os.path.join(self.tmp.name, "refused.json")

    def launch_pass(self, launcher, now, out=None, err=None, **fields):
        from tests.test_drive import stored
        from tests.test_drive_claims import drive_pass
        from tests.test_tracker import FakeTracker, reading

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        out = out if out is not None else io.StringIO()
        err = err if err is not None else io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=launcher,
            now=now,
            refused_state_path=self.state,
            **fields,
        )
        return code, out, err

    def test_a_refused_launch_backs_off_then_retries_after_the_wait(self):
        from korapy import launch
        from tests.test_drive_claims import FakeLauncher

        failing = FakeLauncher()
        failing.errors[("app", 7)] = launch.CapFull(
            "launch blue/worker refused: blue at 1 of 1 ceiling"
        )
        code, out, err = self.launch_pass(failing, now=2000.0)
        self.assertEqual(code, 0)
        self.assertEqual(len(failing.calls), 1)
        self.assertIn("waiting for a slot (cap)", out.getvalue())
        self.assertIn("waiting for a slot (cap)", err.getvalue())

        working = FakeLauncher()
        code, out2, err2 = self.launch_pass(working, now=2010.0)
        self.assertEqual(code, 0)
        self.assertEqual(len(working.calls), 0)
        self.assertIn("waiting for a slot (cap)", out2.getvalue())
        self.assertNotIn("ceiling", err2.getvalue())

        code, out3, err3 = self.launch_pass(working, now=3000.0)
        self.assertEqual(code, 0)
        self.assertEqual(len(working.calls), 1)
        self.assertNotIn("waiting for a slot", out3.getvalue())

    def test_a_freed_slot_retries_at_once_through_the_claim_path(self):
        from korapy import launch
        from tests.test_drive_claims import FakeLauncher

        failing = FakeLauncher()
        failing.errors[("app", 7)] = launch.CapFull(
            "launch blue/worker refused: blue over its 100 cpu_m share"
        )
        code, out, err = self.launch_pass(failing, now=2000.0)
        self.assertEqual(code, 0)
        self.assertEqual(len(failing.calls), 1)
        self.assertIn("waiting for a slot (share)", out.getvalue())

        working = FakeLauncher()
        code, out2, err2 = self.launch_pass(
            working,
            now=2010.0,
            finished_for={("app", 9): ("other-agent", "worker", "ok")},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(working.calls), 1)
        self.assertNotIn("waiting for a slot", out2.getvalue())


class RefusedBackoffBoundTest(unittest.TestCase):
    def test_a_disabled_bound_retries_every_pass(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, max_s=0)
        self.assertEqual(saved[("app", 7)]["count"], 1)
        self.assertEqual(drive.refused_plan(saved, "app", 7, now=1010.0, max_s=0), ("go",))
        again = drive.record_refusal(saved, "app", 7, "share still full", now=1010.0, max_s=0)
        self.assertEqual(again[("app", 7)]["count"], 2)
        self.assertEqual(drive.refused_plan(again, "app", 7, now=1020.0, max_s=0), ("go",))

    def test_a_zero_bound_still_records_so_reenabling_keeps_the_count(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, max_s=0)
        self.assertEqual(saved[("app", 7)]["count"], 1)


class CorruptRefusedStateTest(unittest.TestCase):
    def test_unreadable_entries_read_go(self):
        bad_entries = [
            {"kind": "bogus", "reason": "share full", "count": 3, "at": 1000.0, "next_at": 2000.0},
            {"kind": "share", "reason": "", "count": 3, "at": 1000.0, "next_at": 2000.0},
            {"kind": "share", "count": 3, "at": 1000.0, "next_at": 2000.0},
            {
                "kind": "share",
                "reason": "share full",
                "count": 3,
                "at": 1000.0,
                "next_at": "soon",
            },
        ]
        for entry in bad_entries:
            with self.subTest(entry=entry):
                saved = {("app", 7): entry}
                self.assertEqual(drive.refused_plan(saved, "app", 7, now=1500.0), ("go",))

    def test_a_corrupt_file_loads_empty(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-refused-corrupt-") as tmp:
            path = os.path.join(tmp, "refused.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "app#7": {
                                "kind": "bogus",
                                "reason": "x",
                                "count": 1,
                                "at": 1.0,
                                "next_at": 2.0,
                            },
                            "nonsense": {"kind": "share"},
                            "app#x": {
                                "kind": "share",
                                "reason": "x",
                                "count": 1,
                                "at": 1.0,
                                "next_at": 2.0,
                            },
                        }
                    )
                )
            self.assertEqual(drive.load_refused_resumes(path), {})

    def test_a_missing_file_loads_empty(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-refused-missing-") as tmp:
            self.assertEqual(drive.load_refused_resumes(os.path.join(tmp, "refused.json")), {})

    def test_unusable_counts_read_as_the_first_refusal(self):
        for bad in ("many", 0, -2, True, None):
            with self.subTest(count=bad):
                self.assertEqual(
                    drive.refused_backoff_s(bad, base_s=60, max_s=900),
                    drive.refused_backoff_s(1, base_s=60, max_s=900),
                )


class WaitingDisplayTest(unittest.TestCase):
    def test_queued_wait_reads_as_waiting_for_a_slot(self):
        ticket = {
            "stage": "queued",
            "round": 0,
            "pull": None,
            "wait": "app#7: waiting for a slot (share)",
        }
        self.assertEqual(dashboard.describe_ticket(ticket), "waiting for a slot (share), round 0")

    def test_waiting_sentence_feeds_the_doing_line(self):
        ticket = {
            "stage": "queued",
            "round": 0,
            "pull": None,
            "wait": "app#7: waiting for a slot (share)",
        }
        entry = {"note": "", "last_seen": 2000.0, "ended_at": None, "outcome": None, "id": "x"}
        got = dashboard.agent_state(entry, "live", 2000.0, ticket=ticket)
        self.assertIn("waiting for a slot (share)", got["doing"])


class WaitingKindAgreementTest(unittest.TestCase):
    def test_the_kind_tuple_has_one_home(self):
        from korapy import starve

        self.assertIs(drive.REFUSED_KINDS, starve.REFUSED_KINDS)
        self.assertEqual(
            starve.REFUSED_KINDS, starve.NAMED_REFUSED_KINDS + (starve.FALLBACK_REFUSED_KIND,)
        )
        self.assertEqual(starve.NAMED_REFUSED_KINDS, ("share", "cap", "load", "pause", "disk"))
        self.assertEqual(drive.refusal_kind("boom"), starve.FALLBACK_REFUSED_KIND)

    def test_known_refused_kinds_render_verbatim(self):
        from korapy import starve

        for kind in starve.NAMED_REFUSED_KINDS:
            with self.subTest(kind=kind):
                ticket = {
                    "stage": "queued",
                    "round": 0,
                    "pull": None,
                    "wait": f"app#7: waiting for a slot ({kind})",
                }
                self.assertIn(
                    f"waiting for a slot ({kind})", dashboard.describe_ticket(ticket) or ""
                )

    def test_docstring_names_verbatim_kinds_and_slot_fallback(self):
        from korapy import starve

        doc = dashboard.describe_ticket.__doc__ or ""
        self.assertIn("(" + ", ".join(starve.NAMED_REFUSED_KINDS) + ")", doc)
        self.assertNotIn("(" + ", ".join(starve.REFUSED_KINDS) + ")", doc)
        self.assertIn("`slot` reads the generic", doc)

    def test_disk_marker_wins_over_share_and_load_markers(self):
        self.assertEqual(
            drive.refusal_kind(
                "launch blue/worker refused: blue over its 100 cpu_m share; "
                "disk critically low, try later"
            ),
            "disk",
        )

    def test_unknown_refused_shape_reads_the_generic_slot(self):
        ticket = {
            "stage": "queued",
            "round": 0,
            "pull": None,
            "wait": "app#7: waiting for a slot (slot), next try in 2m",
        }
        self.assertEqual(dashboard.describe_ticket(ticket), "waiting for a free slot, round 0")

    def test_two_kinds_read_the_first_known_kind_in_tuple_order(self):
        ticket = {
            "stage": "queued",
            "round": 0,
            "pull": None,
            "wait": "app#7: waiting for a slot (pause) waiting for a slot (share)",
        }
        self.assertEqual(dashboard.describe_ticket(ticket), "waiting for a slot (share), round 0")

    def test_two_kinds_resolve_the_same_in_every_layer(self):
        from korapy import starve

        cases = (
            # (kinds in string order, shown words, watchdog cause, waiting note)
            (("pause", "share"), "waiting for a slot (share)", "share", "resource share"),
            (("share", "pause"), "waiting for a slot (share)", "share", "resource share"),
            (("disk", "cap"), "waiting for a slot (cap)", "ceiling", "project ceiling"),
            (("slot", "disk"), "waiting for a slot (disk)", "load", None),
            (("novel", "load"), "waiting for a slot (load)", "load", "host load"),
            (("slot", "novel"), "waiting for a free slot", "no-eligible-work", None),
        )
        for kinds, words, cause, note in cases:
            with self.subTest(kinds=kinds):
                wait = "app#7: " + " ".join(f"Waiting for a slot ({kind})" for kind in kinds)
                ticket = {"stage": "queued", "round": None, "pull": None, "wait": wait}
                self.assertEqual(dashboard.describe_ticket(ticket), words)
                self.assertEqual(starve.classify_refusal("waiting", wait), cause)
                self.assertEqual(starve.transient_note("waiting", wait), note)

    def test_the_dispatch_docs_name_the_same_kinds(self):
        from korapy import starve

        path = Path(__file__).resolve().parents[1] / "docs" / "04-dispatch-loop.md"
        prose = " ".join(path.read_text(encoding="utf-8").split())
        self.assertIn("(" + ", ".join(starve.REFUSED_KINDS) + ")", prose)
        self.assertIn("(" + ", ".join(starve.NAMED_REFUSED_KINDS) + ")", prose)


class RepairBackoffQuietTest(unittest.TestCase):
    REPO = "acme/app"
    NOW = 100000.0
    GRACE = 1200

    def base_kwargs(self, **overrides):
        from korapy import forge as forgeiface
        from korapy.eligibility import LinkedPull, TicketRow

        head_sha = "a" * 40
        pulls = (LinkedPull(number=11, state="open", updated_at=self.NOW - self.GRACE - 10),)
        row = TicketRow(
            repo=self.REPO, number=7, state="open", agent="drive-abc-7", pulls=pulls, title="t"
        )
        pr = forgeiface.PullRequest(
            repo=self.REPO,
            number=11,
            state="open",
            base_ref="master",
            base_sha="b" * 40,
            head_ref="feat/7-x",
            head_sha=head_sha,
            author="a",
            from_fork=False,
            labels=(),
            checks_state="failing",
            merge_sha=None,
            merge_state="dirty",
        )

        class FakeForge:
            def pull_request(self, repo, number):
                return pr

            def total_checks(self, repo, sha):
                return 0

        kwargs = {
            "rows_by_key": {(self.REPO, 7): row},
            "projects_for": {(self.REPO, 7): "blue"},
            "live_units": {(self.REPO, 7)},
            "forge": FakeForge(),
            "launcher": lambda *args, **kwargs: ("unit-1", ""),
            "now": self.NOW,
            "grace_s": self.GRACE,
            "worker_resumes": {},
        }
        kwargs.update(overrides)
        return kwargs

    def test_a_refused_repair_logs_once_then_stays_quiet(self):
        from korapy import launch

        refused = launch.CapFull("launch blue/worker refused: blue over its 100 cpu_m share")

        def failing(*args, **kwargs):
            raise refused

        out, err = io.StringIO(), io.StringIO()
        first = drive.run_no_checks_repair(**self.base_kwargs(launcher=failing, out=out, err=err))
        self.assertEqual(first["resumed"], [])
        self.assertEqual(len(first["refused"]), 1)
        self.assertIn("waiting for a slot (share)", err.getvalue())

        def exploding(*args, **kwargs):
            raise AssertionError("must not launch inside the backoff")

        out2, err2 = io.StringIO(), io.StringIO()
        second = drive.run_no_checks_repair(
            **self.base_kwargs(
                launcher=exploding,
                out=out2,
                err=err2,
                now=self.NOW + 10.0,
                refused_resumes=first["refused_resumes"],
                worker_resumes=first["worker_resumes"],
            )
        )
        self.assertEqual(second["resumed"], [])
        self.assertEqual(len(second["refused"]), 1)
        self.assertNotIn("waiting for a slot", err2.getvalue())
        self.assertNotIn("resume refused", err2.getvalue())
        self.assertIn("waiting for a slot (share)", second["refused"][0][2])
        self.assertIn("over its 100 cpu_m share", second["refused"][0][2])


class AnswerRefusedBackoffTest(unittest.TestCase):
    """Ticket 2341: an answered-ticket resume refused for capacity backs off.

    A disk-full refusal names the gate and the reason on its first
    line, stays quiet behind a growing wait while the cause persists,
    and retries at once when a freed slot clears it. Fakes only: the
    launcher is a recording double that always refuses.
    """

    DISK = "disk critically low, try later: /state has 1.2 GiB free"

    def board_item(self):
        from korapy import board

        return board.Item(
            repo="app",
            number=12,
            kind="issue",
            title="Title 12",
            body="Body",
            state="open",
            author="operator",
            labels=[],
            priority="high",
            assignees=[],
            url="https://example.com/app/12",
            tracker_updated_at=1000.0,
            agent="drive-abc",
            extra={},
        )

    def resume_body(self):
        from korapy import answer

        marker = answer.marker_line("app", 12)
        return answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)

    def settle(self, now, launcher, **overrides):
        out, err = io.StringIO(), io.StringIO()
        params = {
            "driven": {"proj": ["app"]},
            "live_units": set(),
            "comments_for": lambda repo, number: [self.resume_body()],
            "tracker_factory": None,
            "launcher": launcher,
            "now": now,
            "out": out,
            "err": err,
        }
        params.update(overrides)
        result = drive._run_answer_settlement([self.board_item()], **params)
        return result, out.getvalue(), err.getvalue()

    def test_a_disk_refusal_names_the_reason_then_backs_off_with_a_growing_wait(self):
        first_launcher = FakeDiskLauncher(self.DISK)
        first, _out, err = self.settle(2000.0, first_launcher)
        self.assertEqual(len(first_launcher.calls), 1)
        self.assertEqual(len(first["refused"]), 1)
        self.assertIn(self.DISK, err)
        self.assertIn("waiting for a slot (disk)", err)
        entry = first["refused_resumes"][("app", 12)]
        self.assertEqual(entry["kind"], "disk")
        self.assertEqual(entry["count"], 1)
        first_wait = entry["next_at"] - 2000.0

        second_launcher = FakeDiskLauncher(self.DISK)
        second, _out2, err2 = self.settle(
            2010.0, second_launcher, refused_resumes=first["refused_resumes"]
        )
        self.assertEqual(len(second_launcher.calls), 0)
        self.assertEqual(len(second["refused"]), 1)
        self.assertIn("waiting for a slot (disk)", err2)
        self.assertIn(self.DISK, err2)
        self.assertEqual(second["refused_resumes"][("app", 12)]["count"], 1)

        third_launcher = FakeDiskLauncher(self.DISK)
        third, _out3, _err3 = self.settle(
            3000.0,
            third_launcher,
            refused_resumes=second["refused_resumes"],
            worker_resumes=second["worker_resumes"],
        )
        self.assertEqual(len(third_launcher.calls), 1)
        again = third["refused_resumes"][("app", 12)]
        self.assertEqual(again["count"], 2)
        self.assertGreater(again["next_at"] - 3000.0, first_wait)

    def test_a_freed_slot_clears_the_answer_backoff(self):
        first_launcher = FakeDiskLauncher(self.DISK)
        first, _out, _err = self.settle(2000.0, first_launcher)
        self.assertEqual(len(first_launcher.calls), 1)

        freed_launcher = FakeDiskLauncher(self.DISK)
        freed, _out2, _err2 = self.settle(
            2010.0,
            freed_launcher,
            refused_resumes=first["refused_resumes"],
            finished={("app", 99): ("other-agent", "worker", "ok")},
        )
        self.assertEqual(len(freed_launcher.calls), 1)

    def test_a_successful_answer_resume_clears_the_backoff(self):
        failing = FakeDiskLauncher(self.DISK)
        first, _out, _err = self.settle(2000.0, failing)
        self.assertIn(("app", 12), first["refused_resumes"])

        def succeeding(*args, **kwargs):
            return "unit-1"

        second, _out2, _err2 = self.settle(
            3000.0,
            succeeding,
            refused_resumes=first["refused_resumes"],
            worker_resumes=first["worker_resumes"],
        )
        self.assertEqual(second["resumed"], [("app", 12)])
        self.assertNotIn(("app", 12), second["refused_resumes"])


class FakeDiskLauncher:
    """A `launcher` double that refuses every resume with one capacity text."""

    def __init__(self, text):
        from korapy import launch

        self.calls = []
        self.error = launch.CapFull(text)

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise self.error


class DiskWaitingRowTest(unittest.TestCase):
    """Ticket 2341: a backed-off claim-table row names the gate and the reason."""

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-disk-wait-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.state = os.path.join(self.tmp.name, "refused.json")

    def launch_pass(self, launcher, now, out=None, err=None):
        from tests.test_drive import stored
        from tests.test_drive_claims import drive_pass
        from tests.test_tracker import FakeTracker, reading

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        out = out if out is not None else io.StringIO()
        err = err if err is not None else io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=launcher,
            now=now,
            refused_state_path=self.state,
        )
        return code, out, err

    def test_a_disk_refusal_wait_names_the_gate_and_the_reason(self):
        from korapy import launch
        from tests.test_drive_claims import FakeLauncher

        disk = "disk critically low, try later: /state has 1.2 GiB free"
        failing = FakeLauncher()
        failing.errors[("app", 7)] = launch.CapFull(disk)
        code, out, err = self.launch_pass(failing, now=2000.0)
        self.assertEqual(code, 0)
        self.assertIn("waiting for a slot (disk)", out.getvalue())
        self.assertIn(disk, err.getvalue())

        working = FakeLauncher()
        code, out2, err2 = self.launch_pass(working, now=2010.0)
        self.assertEqual(code, 0)
        self.assertEqual(len(working.calls), 0)
        self.assertIn("waiting for a slot (disk)", out2.getvalue())
        self.assertIn(disk, out2.getvalue())


if __name__ == "__main__":
    unittest.main()
