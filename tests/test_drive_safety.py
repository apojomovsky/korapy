"""The drive safety pass: journal, snapshot section, pause file, day cap. Fakes only.

The store is a temporary board store; every host read (projects, live
state, limits, quotas, ledger, labels) is injected plain data; the
journal, pause file and day counter live in temporary directories,
never the real state dir. No tracker, no network, no subprocess.
"""

import errno
import fcntl
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import admission, drive, drivestate, registry, snapshot
from korapy import projects as projects_mod
from tests.test_drive import policy_source, stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_drive_stuck import FakeStop
from tests.test_tracker import FakeTracker, reading

NOW = 20000.0
WORKER = "drive-host-1-16000-acme--app-7"
FINISHED = registry.FINISHED


def safety_paths(tmp):
    """Temporary journal, pause and day-counter paths plus a max-starts cap."""
    return {
        "journal_path": os.path.join(tmp, "drive", "journal.jsonl"),
        "pause_path": os.path.join(tmp, "drive.pause"),
        "day_path": os.path.join(tmp, "drive.starts.json"),
        "max_starts": 50,
    }


def journal_lines(path):
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle.read().splitlines() if line.strip()]


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-safety-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.paths = safety_paths(self.tmp.name)

    def passing(self, store, **fields):
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        params.update(fields)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            policy_dir=self.policies,
            launcher=FakeLauncher(),
            **params,
        )
        return code, out.getvalue(), err.getvalue()

    def test_pass_appends_well_formed_lines(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, _ = self.passing(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        entries = journal_lines(self.paths["journal_path"])
        self.assertGreaterEqual(len(entries), 2)
        for entry in entries:
            self.assertIsInstance(entry, dict)
            self.assertIn("event", entry)
            self.assertIn("at", entry)
        self.assertEqual(entries[0]["event"], "pass_start")
        self.assertEqual(entries[-1]["event"], "pass_end")
        self.assertEqual(entries[-1]["exit"], 0)

    def test_starts_and_skips_are_journaled_with_ticket_and_reason(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 9, "closed")])
        self.addCleanup(store.close)
        code, _, _ = self.passing(
            store, found=[("blue", [("app", 7, "start"), ("app", 9, "start")])]
        )
        self.assertEqual(code, 0)
        entries = journal_lines(self.paths["journal_path"])
        starts = [e for e in entries if e["event"] == "start"]
        skips = [e for e in entries if e["event"] == "skip"]
        self.assertEqual([s["ticket"] for s in starts], ["app#7"])
        self.assertTrue(skips)
        for entry in skips:
            self.assertIn("ticket", entry)
            self.assertTrue(entry["reason"])

    def test_plan_writes_no_journal(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            **params,
        )
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.paths["journal_path"]))

    def test_orphan_release_is_journaled(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-1000-acme--app-7", "host-1", now=NOW - 8000.0)
        code, _, _ = self.passing(store, now=NOW)
        self.assertEqual(code, 0)
        entries = journal_lines(self.paths["journal_path"])
        releases = [e for e in entries if e["event"] == "release"]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]["ticket"], "app#7")

    def test_pass_end_carries_verdict_counts(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, _ = self.passing(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        entries = journal_lines(self.paths["journal_path"])
        end = entries[-1]
        self.assertEqual(end["started"], 1)
        self.assertEqual(end["released"], 0)
        self.assertEqual(end["gave_up"], 0)

    def test_pass_end_carries_wall_clock_at_and_duration(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        ticks = [3000.0, 3410.5]
        clock = lambda: ticks.pop(0) if len(ticks) > 1 else ticks[0]
        code, _, _ = self.passing(
            store, found=[("blue", [("app", 7, "start")])], now=NOW, clock=clock
        )
        self.assertEqual(code, 0)
        entries = journal_lines(self.paths["journal_path"])
        start = entries[0]
        end = entries[-1]
        self.assertEqual(start["event"], "pass_start")
        self.assertEqual(start["at"], NOW)
        self.assertEqual(end["event"], "pass_end")
        self.assertEqual(end["at"], 3410.5)
        self.assertEqual(end["duration_s"], 410.5)

    def test_no_launcher_journals_no_start_rows(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            launcher=None,
            **self.paths,
        )
        self.assertEqual(code, 0)
        entries = journal_lines(self.paths["journal_path"])
        self.assertEqual([entry for entry in entries if entry["event"] == "start"], [])
        end = entries[-1]
        self.assertEqual(end["event"], "pass_end")
        self.assertEqual(end["started"], 0)


class PauseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-pause-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.paths = safety_paths(self.tmp.name)

    def passing(self, store, **fields):
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        params = dict(self.paths)
        params.update(fields)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            policy_dir=self.policies,
            launcher=launcher,
            **params,
        )
        return code, out.getvalue(), err.getvalue(), launcher

    def test_pause_file_exits_one_with_the_files_reason_and_starts_nothing(self):
        with open(self.paths["pause_path"], "w", encoding="utf-8") as handle:
            handle.write("operator break\nsecond line\n")
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, err, launcher = self.passing(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 1)
        self.assertIn("operator break", err)
        self.assertEqual(launcher.calls, [])
        self.assertIsNone(store.claim_of("app", 7))
        self.assertFalse(os.path.exists(self.paths["journal_path"]))

    def test_pause_file_also_stops_a_plan(self):
        with open(self.paths["pause_path"], "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            **params,
        )
        self.assertEqual(code, 1)
        self.assertIn("operator break", err.getvalue())

    def test_missing_pause_file_passes_normally(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, _, launcher = self.passing(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)


class DayCapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-cap-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.paths = safety_paths(self.tmp.name)

    def passing(self, store, **fields):
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        params = dict(self.paths)
        params.update(fields)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            policy_dir=self.policies,
            launcher=launcher,
            **params,
        )
        return code, out.getvalue(), err.getvalue(), launcher

    def test_cap_counts_starts_and_stops_the_pass_with_exit_one(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        code, out, _, launcher = self.passing(
            store,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            max_starts=1,
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(launcher.calls), 1)
        self.assertIn("day cap", out)
        with open(self.paths["day_path"], encoding="utf-8") as handle:
            counted = json.load(handle)
        self.assertEqual(counted["starts"], 1)
        entries = journal_lines(self.paths["journal_path"])
        self.assertTrue(any(e["event"] == "cap" for e in entries))

    def test_capped_pass_starts_nothing_when_nothing_remains(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        drive.write_day_count(
            self.paths["day_path"], drivestate._day_string(NOW), self.paths["max_starts"]
        )
        code, _, _, launcher = self.passing(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 1)
        self.assertEqual(launcher.calls, [])

    def test_zero_disables_the_cap_and_writes_no_counter(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, err, launcher = self.passing(
            store, found=[("blue", [("app", 7, "start")])], max_starts=0
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertNotIn("cap", out)
        self.assertNotIn("cap", err)
        self.assertFalse(os.path.exists(self.paths["day_path"]))

    def test_plan_consumes_no_day_starts(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        params["max_starts"] = 1
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            **params,
        )
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.paths["day_path"]))

    def test_counter_resets_on_date_change(self):
        import datetime

        yesterday = (
            (
                datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc)
                - datetime.timedelta(days=1)
            )
            .date()
            .isoformat()
        )
        with open(self.paths["day_path"], "w", encoding="utf-8") as handle:
            json.dump({"date": yesterday, "starts": 50}, handle)
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, _, launcher = self.passing(
            store, found=[("blue", [("app", 7, "start")])], now=NOW, max_starts=50
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)

    def test_negative_cap_is_a_usage_error(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, err, launcher = self.passing(
            store, found=[("blue", [("app", 7, "start")])], max_starts=-1
        )
        self.assertEqual(code, 4)
        self.assertEqual(launcher.calls, [])


class CrashTest(unittest.TestCase):
    """A crash mid-pass keeps the start journal and the day count. Fakes only.

    The store is a temporary board store; the stuck sweep is replaced
    with a raising double to cut the pass right after the launches, so
    the test proves the starts and the day count are already durable
    when the pass dies, and that the pass still closes with `pass_end`.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-crash-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.paths = safety_paths(self.tmp.name)

    def passing(self, store, launcher, **fields):
        crash = fields.pop("crash_after_launch", False)
        mirror_crash = fields.pop("crash_in_mirror", False)
        interrupt = fields.pop("interrupt_after_launch", False)
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        params.update(fields)

        def call():
            return drive_pass(
                store,
                self.lock,
                out,
                err,
                plan=False,
                policy_dir=self.policies,
                launcher=launcher,
                **params,
            )

        if crash:
            with mock.patch.object(drive, "handle_stuck", side_effect=RuntimeError("boom")):
                code = call()
        elif mirror_crash:
            with mock.patch.object(drive.mirror, "push_repos", side_effect=RuntimeError("boom")):
                code = call()
        elif interrupt:
            with mock.patch.object(drive, "handle_stuck", side_effect=KeyboardInterrupt("stopped")):
                code = call()
        else:
            code = call()
        return code, out.getvalue(), err.getvalue()

    def test_crash_after_launches_keeps_starts_day_count_and_ends_pass(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        code, _, err = self.passing(
            store,
            launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            now=NOW,
            agent_states={},
            crash_after_launch=True,
        )
        self.assertEqual(code, 4)
        self.assertIn("boom", err)
        entries = journal_lines(self.paths["journal_path"])
        self.assertEqual(entries[0]["event"], "pass_start")
        starts = [entry for entry in entries if entry["event"] == "start"]
        self.assertEqual([entry["ticket"] for entry in starts], ["app#7", "app#8"])
        end = entries[-1]
        self.assertEqual(end["event"], "pass_end")
        self.assertEqual(end["exit"], 4)
        with open(self.paths["day_path"], encoding="utf-8") as handle:
            counted = json.load(handle)
        self.assertEqual(counted["date"], drivestate._day_string(NOW))
        self.assertEqual(counted["starts"], 2)

    def test_failed_launch_returns_its_day_count_unit(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        launcher.errors[("app", 7)] = RuntimeError("no unit today")
        code, _, _ = self.passing(
            store,
            launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            now=NOW,
        )
        self.assertEqual(code, 0)
        with open(self.paths["day_path"], encoding="utf-8") as handle:
            counted = json.load(handle)
        self.assertEqual(counted["starts"], 1)
        entries = journal_lines(self.paths["journal_path"])
        starts = [entry for entry in entries if entry["event"] == "start"]
        self.assertEqual([entry["ticket"] for entry in starts], ["app#8"])
        skips = [entry for entry in entries if entry["event"] == "skip"]
        self.assertEqual(len(skips), 1)
        self.assertEqual(skips[0]["ticket"], "app#7")
        self.assertEqual(skips[0]["code"], "launch")

    def test_crash_after_failed_launch_counts_only_the_success(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        launcher.errors[("app", 7)] = RuntimeError("no unit today")
        code, _, _ = self.passing(
            store,
            launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            now=NOW,
            agent_states={},
            crash_after_launch=True,
        )
        self.assertEqual(code, 4)
        entries = journal_lines(self.paths["journal_path"])
        starts = [entry for entry in entries if entry["event"] == "start"]
        self.assertEqual([entry["ticket"] for entry in starts], ["app#8"])
        end = entries[-1]
        self.assertEqual(end["event"], "pass_end")
        self.assertEqual(end["exit"], 4)
        with open(self.paths["day_path"], encoding="utf-8") as handle:
            counted = json.load(handle)
        self.assertEqual(counted["starts"], 1)

    def test_crash_after_restart_counts_only_the_fresh_start_and_ends_pass(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-old-holder-7", "host-1", now=NOW - 5000.0)
        launcher, stop = FakeLauncher(), FakeStop()
        code, _, err = self.passing(
            store,
            launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            now=NOW,
            agent_states={},
            stop_unit=stop,
            stuck_project=lambda repo, number: "blue",
            fake_tracker=FakeTracker(
                [
                    reading(repo="app", number=7, updated_at=19000.0),
                    reading(repo="app", number=8, updated_at=19000.0),
                ]
            ),
            crash_in_mirror=True,
        )
        self.assertEqual(code, 4)
        self.assertIn("boom", err)
        self.assertEqual(stop.calls, [("app", 7)])
        entries = journal_lines(self.paths["journal_path"])
        kinds = [(entry["event"], entry.get("ticket")) for entry in entries]
        self.assertEqual(kinds[0], ("pass_start", None))
        self.assertIn(("start", "app#8"), kinds)
        self.assertIn(("restart", "app#7"), kinds)
        end = entries[-1]
        self.assertEqual(end["event"], "pass_end")
        self.assertEqual(end["exit"], 4)
        self.assertEqual(end["started"], 2)
        with open(self.paths["day_path"], encoding="utf-8") as handle:
            counted = json.load(handle)
        self.assertEqual(counted["starts"], 1)

    def test_crash_path_pass_end_counts_orphan_releases_only(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-1000-acme--app-7", "host-1", now=NOW - 8000.0)
        store.claim("app", 8, WORKER, "host-1", now=NOW - 100.0)
        launcher = FakeLauncher()
        code, _, err = self.passing(
            store,
            launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            now=NOW,
            agent_states={WORKER: (FINISHED, NOW)},
            finished_for={("app", 8): (WORKER, "reviewer", "ok")},
            crash_after_launch=True,
        )
        self.assertEqual(code, 4)
        self.assertIn("boom", err)
        entries = journal_lines(self.paths["journal_path"])
        releases = [entry for entry in entries if entry.get("event") == "release"]
        self.assertEqual(len(releases), 2)
        self.assertEqual(sorted(entry["cause"] for entry in releases), ["orphan", "reviewed"])
        end = entries[-1]
        self.assertEqual(end["event"], "pass_end")
        self.assertEqual(end["exit"], 4)
        self.assertEqual(end["released"], 1)

    def test_pass_after_a_crash_reruns_without_relaunching(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        first, _, _ = self.passing(
            store,
            launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            now=NOW,
            agent_states={},
            crash_after_launch=True,
        )
        self.assertEqual(first, 4)
        self.assertEqual(len(launcher.calls), 2)
        second, _, _ = self.passing(
            store,
            launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            now=NOW,
            agent_states={},
        )
        self.assertEqual(second, 0)
        self.assertEqual(len(launcher.calls), 2)
        entries = journal_lines(self.paths["journal_path"])
        starts = [index for index, entry in enumerate(entries) if entry["event"] == "pass_start"]
        self.assertEqual(len(starts), 2)
        tail = entries[starts[1] + 1 :]
        self.assertEqual([entry["event"] for entry in tail][-1], "pass_end")
        self.assertEqual([entry for entry in tail if entry["event"] in ("start", "restart")], [])
        with open(self.paths["day_path"], encoding="utf-8") as handle:
            counted = json.load(handle)
        self.assertEqual(counted["starts"], 2)

    def test_no_launcher_clean_and_crash_passes_agree_on_skips(self):
        first_db = os.path.join(self.tmp.name, "board-one.sqlite")
        first = stored(first_db, [("app", 7, "open")])
        self.addCleanup(first.close)
        code, _, _ = self.passing(
            first,
            None,
            found=[("blue", [("app", 7, "start")])],
            now=NOW,
        )
        self.assertEqual(code, 0)
        clean_end = journal_lines(self.paths["journal_path"])[-1]
        self.assertEqual(clean_end["event"], "pass_end")
        self.assertEqual(clean_end["started"], 0)

        os.remove(self.paths["journal_path"])
        second_db = os.path.join(self.tmp.name, "board-two.sqlite")
        second = stored(second_db, [("app", 7, "open")])
        self.addCleanup(second.close)
        code, _, err = self.passing(
            second,
            None,
            found=[("blue", [("app", 7, "start")])],
            now=NOW,
            agent_states={},
            crash_after_launch=True,
        )
        self.assertEqual(code, 4)
        self.assertIn("boom", err)
        crash_end = journal_lines(self.paths["journal_path"])[-1]
        self.assertEqual(crash_end["event"], "pass_end")
        self.assertEqual(crash_end["started"], 0)
        self.assertEqual(crash_end["skipped_by_reason"], clean_end["skipped_by_reason"])
        self.assertEqual(clean_end["skipped_by_reason"], {"skip": 1})

    def test_interrupt_after_launches_ends_pass_and_reraises(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        with self.assertRaises(KeyboardInterrupt):
            self.passing(
                store,
                launcher,
                found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
                now=NOW,
                agent_states={},
                interrupt_after_launch=True,
            )
        entries = journal_lines(self.paths["journal_path"])
        starts = [entry for entry in entries if entry["event"] == "start"]
        self.assertEqual([entry["ticket"] for entry in starts], ["app#7", "app#8"])
        end = entries[-1]
        self.assertEqual(end["event"], "pass_end")
        self.assertEqual(end["exit"], 4)
        self.assertEqual(end["started"], 2)

    def test_crash_without_journal_returns_usage_and_writes_nothing(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        code, _, err = self.passing(
            store,
            launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            now=NOW,
            agent_states={},
            crash_after_launch=True,
            journal_path=None,
        )
        self.assertEqual(code, 4)
        self.assertIn("boom", err)
        self.assertFalse(os.path.exists(self.paths["journal_path"]))


class OrphanReleaseCountTest(unittest.TestCase):
    def test_mixed_release_causes_count_orphans_only(self):
        events = [
            {"event": "release", "cause": "orphan", "ticket": "app#7"},
            {"event": "release", "cause": "reviewed", "ticket": "app#8"},
            {"event": "release", "cause": "takeover", "ticket": "app#9"},
            {"event": "release", "cause": "stuck", "ticket": "app#10"},
            {"event": "release", "cause": "research", "ticket": "app#11"},
        ]
        self.assertEqual(drive._orphan_release_count(events), 1)

    def test_non_release_events_and_untagged_releases_count_nothing(self):
        events = [
            {"event": "start", "ticket": "app#7"},
            {"event": "skip", "ticket": "app#8"},
            {"event": "restart", "ticket": "app#9"},
            {"event": "give_up", "ticket": "app#10"},
            {"event": "release", "ticket": "app#11"},
        ]
        self.assertEqual(drive._orphan_release_count(events), 0)

    def test_no_events_counts_zero(self):
        self.assertEqual(drive._orphan_release_count([]), 0)


class RotationTest(unittest.TestCase):
    def test_past_the_max_oldest_lines_move_to_a_dated_archive(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-journal-")
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "drive", "journal.jsonl")
        for seq in range(drive.JOURNAL_MAX + 5):
            drive.log_event(path, {"event": "skip", "at": float(NOW), "seq": seq})
        with open(path, encoding="utf-8") as handle:
            live = [line for line in handle.read().splitlines() if line.strip()]
        self.assertEqual(len(live), drive.JOURNAL_MAX)
        names = os.listdir(os.path.join(tmp.name, "drive"))
        archives = [n for n in names if n.startswith("journal-") and n.endswith(".jsonl")]
        self.assertEqual(len(archives), 1)
        with open(os.path.join(tmp.name, "drive", archives[0]), encoding="utf-8") as handle:
            self.assertEqual(len(handle.read().splitlines()), 5)
        for line in live:
            json.loads(line)


class DriveShowTest(unittest.TestCase):
    def test_human_output_names_last_pass_and_starts(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        out, err = io.StringIO(), io.StringIO()
        doc = snapshot.build(
            NOW,
            "host-1",
            [],
            {},
            {"admission.total_cap": 4, "admission.repo_cap": 0},
            drive_view={
                "last_pass_at": NOW,
                "last_exit": 1,
                "lock_held": False,
                "paused": True,
                "pause_reason": "operator break",
                "starts_today": 50,
                "starts_remaining": 0,
                "max_starts_per_day": 50,
                "started": 0,
                "skipped_by_reason": {"cap": 2},
                "released": 0,
                "gave_up": 0,
            },
        )
        with redirect_stdout(out), redirect_stderr(err):
            snapshot._show(doc)
        self.assertIn("drive: last pass", out.getvalue())
        self.assertIn("50/50 starts today", out.getvalue())
        self.assertIn("paused: operator break", out.getvalue())
        self.assertIn("skip cap: 2", out.getvalue())


class DriveStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-status-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.paths = safety_paths(self.tmp.name)

    def status(self, **over):
        params = {
            "now": NOW,
            "max_starts": 50,
            "journal_path": self.paths["journal_path"],
            "pause_path": self.paths["pause_path"],
            "day_path": self.paths["day_path"],
            "lock_path": self.lock,
        }
        params.update(over)
        return drive.drive_status(**params)

    def test_status_reports_the_section_six_fields(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            launcher=FakeLauncher(),
            **params,
        )
        self.assertEqual(code, 0)
        status = self.status()
        self.assertEqual(status["last_exit"], 0)
        self.assertIsNotNone(status["last_pass_at"])
        self.assertFalse(status["lock_held"])
        self.assertFalse(status["paused"])
        self.assertIsNone(status["pause_reason"])
        self.assertEqual(status["starts_today"], 1)
        self.assertEqual(status["starts_remaining"], 49)
        self.assertEqual(status["started"], 1)
        self.assertEqual(status["released"], 0)
        self.assertEqual(status["gave_up"], 0)

    def test_missing_journal_is_a_section_error_not_a_crash(self):
        with self.assertRaises(drive.JournalError):
            self.status()
        doc = snapshot.build(
            NOW,
            "host-1",
            [],
            {},
            {"admission.total_cap": 4, "admission.repo_cap": 0},
            drive_view=drive.JournalError("no drive passes recorded yet"),
        )
        self.assertEqual(doc["drive"], {"error": "no drive passes recorded yet"})

    def test_corrupt_journal_is_a_section_error_not_a_crash(self):
        os.makedirs(os.path.dirname(self.paths["journal_path"]), exist_ok=True)
        with open(self.paths["journal_path"], "w", encoding="utf-8") as handle:
            handle.write('{"event": "pass_start", "at": 1}\n')
            handle.write("not json at all\n")
        with self.assertRaises(drive.JournalError):
            self.status()

    def test_pass_end_without_exit_is_a_section_error_not_a_crash(self):
        os.makedirs(os.path.dirname(self.paths["journal_path"]), exist_ok=True)
        with open(self.paths["journal_path"], "w", encoding="utf-8") as handle:
            handle.write('{"event": "pass_start", "at": 1}\n')
            handle.write('{"event": "pass_end", "at": 2}\n')
        with self.assertRaises(drive.JournalError):
            self.status()

    def test_pass_end_with_non_int_exit_is_a_section_error(self):
        os.makedirs(os.path.dirname(self.paths["journal_path"]), exist_ok=True)
        with open(self.paths["journal_path"], "w", encoding="utf-8") as handle:
            handle.write('{"event": "pass_start", "at": 1}\n')
            handle.write('{"event": "pass_end", "at": 2, "exit": "zero"}\n')
        with self.assertRaises(drive.JournalError):
            self.status()
        with self.assertRaises(drive.JournalError) as raised:
            self.status()
        doc = snapshot.build(
            NOW,
            "host-1",
            [],
            {},
            {"admission.total_cap": 4, "admission.repo_cap": 0},
            drive_view=raised.exception,
        )
        self.assertIn("error", doc["drive"])

    def test_pause_file_shows_in_status(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            launcher=FakeLauncher(),
            **params,
        )
        self.assertEqual(code, 0)
        with open(self.paths["pause_path"], "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        status = self.status()
        self.assertTrue(status["paused"])
        self.assertEqual(status["pause_reason"], "operator break")

    def test_status_lists_waited_tickets_in_journal_order(self):
        os.makedirs(os.path.dirname(self.paths["journal_path"]), exist_ok=True)
        with open(self.paths["journal_path"], "w", encoding="utf-8") as handle:
            handle.write('{"event": "pass_start", "at": 1}\n')
            handle.write(
                '{"event": "skip", "at": 2, "project": "p", "ticket": "app#7",'
                ' "code": "cap",'
                ' "reason": "app#7: day cap reached (1 of 1 today), not started"}\n'
            )
            handle.write(
                '{"event": "skip", "at": 3, "project": "p", "ticket": "app#9",'
                ' "code": "cap",'
                ' "reason": "app#9: day cap reached (1 of 1 today), not started"}\n'
            )
            handle.write(
                '{"event": "pass_end", "at": 4, "exit": 0, "started": 0,'
                ' "skipped_by_reason": {}, "released": 0, "gave_up": 0}\n'
            )
        status = self.status()
        self.assertEqual(status["skipped_by_reason"], {"cap": 2})
        self.assertEqual(
            status["waits"],
            [
                {
                    "ticket": "app#7",
                    "code": "cap",
                    "reason": "app#7: day cap reached (1 of 1 today), not started",
                },
                {
                    "ticket": "app#9",
                    "code": "cap",
                    "reason": "app#9: day cap reached (1 of 1 today), not started",
                },
            ],
        )

    def test_held_lock_shows_in_status(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            launcher=FakeLauncher(),
            **params,
        )
        self.assertEqual(code, 0)
        with open(self.lock, "w") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            self.assertTrue(self.status()["lock_held"])
        self.assertFalse(self.status()["lock_held"])

    def test_status_counts_only_orphan_releases(self):
        os.makedirs(os.path.dirname(self.paths["journal_path"]), exist_ok=True)
        with open(self.paths["journal_path"], "w", encoding="utf-8") as handle:
            handle.write('{"event": "pass_start", "at": 1}\n')
            handle.write(
                '{"event": "release", "at": 2, "ticket": "app#7",'
                ' "agent": "drive-host-1-1-a", "cause": "orphan"}\n'
            )
            handle.write(
                '{"event": "release", "at": 3, "ticket": "app#8",'
                ' "agent": "drive-host-1-2-b", "cause": "takeover"}\n'
            )
            handle.write(
                '{"event": "release", "at": 4, "ticket": "app#9",'
                ' "agent": "drive-host-1-3-c", "cause": "reviewed"}\n'
            )
            handle.write(
                '{"event": "release", "at": 5, "ticket": "app#10",'
                ' "agent": "drive-host-1-4-d", "cause": "stuck"}\n'
            )
            handle.write(
                '{"event": "release", "at": 6, "ticket": "app#11",'
                ' "agent": "drive-host-1-5-e", "cause": "research"}\n'
            )
            handle.write(
                '{"event": "pass_end", "at": 7, "exit": 0, "started": 0,'
                ' "skipped_by_reason": {}, "released": 1, "gave_up": 0}\n'
            )
        self.assertEqual(self.status()["released"], 1)

    def test_status_ignores_untagged_releases(self):
        os.makedirs(os.path.dirname(self.paths["journal_path"]), exist_ok=True)
        with open(self.paths["journal_path"], "w", encoding="utf-8") as handle:
            handle.write('{"event": "pass_start", "at": 1}\n')
            handle.write('{"event": "release", "at": 2, "ticket": "app#7"}\n')
            handle.write(
                '{"event": "pass_end", "at": 3, "exit": 0, "started": 0,'
                ' "skipped_by_reason": {}, "released": 0, "gave_up": 0}\n'
            )
        self.assertEqual(self.status()["released"], 0)


class CheckLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-check-lock-")
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "drive.lock")
        with open(self.path, "w", encoding="utf-8"):
            pass

    def test_unexpected_flock_error_still_closes_the_fd(self):
        real_close = os.close

        def broken(_fd, _op):
            raise RuntimeError("flock exploded")

        with (
            mock.patch.object(drivestate, "_flock", side_effect=broken),
            mock.patch("os.close", side_effect=real_close, autospec=True) as closed,
        ):
            with self.assertRaises(RuntimeError):
                drive.check_lock(self.path)
        self.assertEqual(closed.call_count, 1)

    def test_non_contention_flock_error_closes_the_fd_and_raises(self):
        real_close = os.close

        def broken(_fd, _op):
            raise OSError(errno.EINTR, "interrupted")

        with (
            mock.patch.object(drivestate, "_flock", side_effect=broken),
            mock.patch("os.close", side_effect=real_close, autospec=True) as closed,
        ):
            with self.assertRaises(OSError):
                drive.check_lock(self.path)
        self.assertEqual(closed.call_count, 1)


class DriveSettingsTest(unittest.TestCase):
    def test_max_starts_per_day_defaults_to_fifty(self):
        from korapy import settings

        self.assertIn("korapy.drive", settings.PROVIDERS)
        resolved = settings.resolve(host={}, project={}, env={})
        self.assertEqual(resolved["drive.max_starts_per_day"], 50)


class HardPauseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-hard-pause-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.paths = safety_paths(self.tmp.name)
        self.paths["hard_pause_path"] = os.path.join(self.tmp.name, "drive.pause.hard")
        self.paths["freeze_path"] = os.path.join(self.tmp.name, "drive.freeze")

    def passing(self, store, **fields):
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        params = dict(self.paths)
        params.update(fields)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            policy_dir=self.policies,
            launcher=launcher,
            **params,
        )
        return code, out.getvalue(), err.getvalue(), launcher

    def test_hard_pause_exits_zero_with_one_line_and_starts_nothing(self):
        from tests.test_drive import stored

        with open(self.paths["hard_pause_path"], "w", encoding="utf-8") as handle:
            handle.write("protect the budget\nsecond line\n")
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, err, launcher = self.passing(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        self.assertEqual(
            err.strip().splitlines(), ["korapy drive: hard paused: protect the budget"]
        )
        self.assertEqual(launcher.calls, [])
        self.assertIsNone(store.claim_of("app", 7))
        self.assertFalse(os.path.exists(self.paths["journal_path"]))

    def test_hard_pause_also_stops_a_plan(self):
        from tests.test_drive import stored

        with open(self.paths["hard_pause_path"], "w", encoding="utf-8") as handle:
            handle.write("protect the budget\n")
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        params = dict(self.paths)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            **params,
        )
        self.assertEqual(code, 0)
        self.assertIn("protect the budget", err.getvalue())

    def test_hard_pause_never_touches_the_tracker_or_the_freeze(self):
        from types import SimpleNamespace

        from korapy import freeze as freeze_mod
        from tests.test_drive import stored

        freeze_mod.write_freeze(
            self.paths["freeze_path"],
            reason="sweep",
            until=["app#7"],
            now=1000.0,
            owned_pause=False,
        )
        with open(self.paths["hard_pause_path"], "w", encoding="utf-8") as handle:
            handle.write("protect the budget\n")

        class ClosedTracker:
            def __init__(self):
                self.calls = []

            def item(self, repo, number):
                self.calls.append((repo, number))
                return SimpleNamespace(state="closed")

        tracker = ClosedTracker()
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, err, _ = self.passing(
            store,
            found=[("blue", [("app", 7, "start")])],
            tracker_factory=lambda repo: tracker,
        )
        self.assertEqual(code, 0)
        self.assertIn("hard paused", err)
        self.assertEqual(tracker.calls, [])
        self.assertTrue(os.path.exists(self.paths["freeze_path"]))

    def test_hard_pause_takes_no_lock(self):
        from tests.test_drive import stored

        with open(self.paths["hard_pause_path"], "w", encoding="utf-8") as handle:
            handle.write("protect the budget\n")
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        with drivestate.drive_lock(self.lock):
            code, _, err, _ = self.passing(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        self.assertIn("hard paused", err)

    def test_both_pauses_report_the_hard_hold(self):
        from tests.test_drive import stored

        with open(self.paths["pause_path"], "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        with open(self.paths["hard_pause_path"], "w", encoding="utf-8") as handle:
            handle.write("protect the budget\n")
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, _, err, launcher = self.passing(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        self.assertEqual(
            err.strip().splitlines(), ["korapy drive: hard paused: protect the budget"]
        )
        self.assertEqual(launcher.calls, [])
        self.assertIsNone(store.claim_of("app", 7))

    def test_status_names_the_hard_pause_first(self):
        journal = os.path.join(self.tmp.name, "journal.jsonl")
        with open(journal, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "pass_start", "at": NOW}) + "\n")
            handle.write(json.dumps({"event": "pass_end", "at": NOW, "exit": 0}) + "\n")
        with open(self.paths["pause_path"], "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        with open(self.paths["hard_pause_path"], "w", encoding="utf-8") as handle:
            handle.write("protect the budget\n")
        status = drive.drive_status(
            now=NOW,
            max_starts=50,
            journal_path=journal,
            pause_path=self.paths["pause_path"],
            hard_pause_path=self.paths["hard_pause_path"],
            day_path=self.paths["day_path"],
            lock_path=self.lock,
        )
        self.assertTrue(status["paused"])
        self.assertEqual(status["pause_reason"], "protect the budget")


if __name__ == "__main__":
    unittest.main()
