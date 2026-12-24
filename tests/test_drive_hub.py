"""The drive hub-mode pass: hub claim first, reconcile, hub-down, single-host. Fakes only.

The hub client is a recording double: scripted receipts, conflicts and
outages, never a socket. The lock is a real `flock`, but only over
files inside temporary directories; the store is a temporary board
store; policies are stub modules written to a temporary directory; the
tracker is an in-memory double; the launcher and stop seam are
recording fakes. No `gh`, no systemd, no network, no real state dir.
"""

import argparse
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from korapy import (
    board,
    dashboardapi,
    drive,
    drivehub,
    hub,
    paths,
    pressure,
    registry,
    settings,
    trackers,
    units,
)
from korapy import tracker as tracker_iface
from tests.test_drive import policy_source, stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_drive_stuck import AGENT, FakeStop, claimed
from tests.test_tracker import FakeTracker, item_payload, pull_payload, reading

NOW = 2000.0
HOST = "host-1"
LEASE = 90.0


def hub_row(repo, number, agent, *, host_id=HOST, epoch=1, lease=NOW + LEASE):
    """One hub claims-table row, as `HubClient.claims` returns it."""
    return {
        "repo": repo,
        "number": number,
        "host_id": host_id,
        "agent": agent,
        "epoch": epoch,
        "lease_expires": lease,
        "updated_at": NOW - 10.0,
    }


class FakeHub:
    """A hub-client double: scripted receipts, conflicts and outages.

    `rows` is the `claims()` table; `receipts` maps (repo, number) to
    the epoch propose and renew grant; `conflicts` maps (repo, number)
    to the (agent, host_id, epoch) holder the call refuses with;
    `unreachable` makes every call raise `HubUnreachable`. Every call
    is recorded in `calls`, and `seen` pairs each call with the local
    agent `peek` reported at that moment, so tests can assert the hub
    was proposed before the local row was claimed.
    """

    def __init__(self, *, host_id=HOST):
        self.host_id = host_id
        self.calls = []
        self.seen = []
        self.rows = []
        self.receipts = {}
        self.conflicts = {}
        self.unreachable = False
        self.peek = lambda repo, number: None
        self.releases = []
        self.release_errors = {}
        self.hub_now: float | None = NOW
        self.beat_refusals: set = set()

    def _check(self, op, repo, number, agent):
        try:
            local = self.peek(repo, number)
        except Exception:
            local = "unreadable"
        self.seen.append((op, repo, number, local))
        self.calls.append((op, repo, number, agent))
        if self.unreachable:
            raise hub.HubUnreachable("hub away")
        if (repo, number) in self.conflicts:
            holder = self.conflicts[(repo, number)]
            raise hub.Conflict(repo, number, *holder)

    def propose(self, repo, number, agent):
        self._check("propose", repo, number, agent)
        epoch = self.receipts.get((repo, number), 1)
        return hub.Receipt(repo, number, agent, self.host_id, epoch, NOW + LEASE)

    def renew(self, repo, number, agent, epoch):
        self._check("renew", repo, number, agent)
        kept = self.receipts.get((repo, number), epoch)
        return hub.Receipt(repo, number, agent, self.host_id, kept, NOW + LEASE)

    def release(self, repo, number, agent, epoch):
        self._check("release", repo, number, agent)
        self.releases.append((repo, number, agent, epoch))
        if (repo, number) in self.release_errors:
            raise self.release_errors[(repo, number)]
        return epoch

    def claims(self):
        self.calls.append(("claims",))
        if self.unreachable:
            raise hub.HubUnreachable("hub away")
        return [dict(row) for row in self.rows]

    def claims_with_now(self):
        """The claims table plus the hub clock, like `HubClient.claims_with_now`."""
        self.calls.append(("claims",))
        if self.unreachable:
            raise hub.HubUnreachable("hub away")
        return [dict(row) for row in self.rows], self.hub_now

    def heartbeat(self, renewals):
        """One beat: renew every entry, refusing the scripted ones, like the hub.

        Granted entries extend their row's lease from the fake hub
        clock, so repeated beats prove a lease never lapses while the
        agent runs. A renewal the server guards refuse answers ``ok``
        false with the refusing holder: an unknown or cleared row
        answers an empty holder, a lapsed lease or a wrong agent or
        epoch answers the row's holder. Scripted ``beat_refusals``
        answer the foreign shape instead (no holder key), like a row
        another live host holds.
        """
        entries = [(entry["repo"], entry["number"]) for entry in renewals]
        self.calls.append(("heartbeat", entries))
        if self.unreachable:
            raise hub.HubUnreachable("hub away")
        answers = []
        base = self.hub_now if self.hub_now is not None else NOW
        for entry in renewals:
            if (entry["repo"], entry["number"]) in self.beat_refusals:
                answers.append({**entry, "ok": False, "status": 409, "error": "taken"})
                continue
            row = next(
                (
                    found
                    for found in self.rows
                    if (found["repo"], found["number"]) == (entry["repo"], entry["number"])
                ),
                None,
            )
            if row is None or not row["agent"]:
                answers.append(
                    {
                        **entry,
                        "ok": False,
                        "status": 409,
                        "error": "unknown",
                        "holder": {"agent": "", "host_id": "", "epoch": 0},
                    }
                )
                continue
            if (
                row["agent"] != entry["agent"]
                or row["epoch"] != entry["epoch"]
                or row["lease_expires"] <= base
            ):
                answers.append(
                    {
                        **entry,
                        "ok": False,
                        "status": 409,
                        "error": "held",
                        "holder": {
                            "agent": row["agent"],
                            "host_id": row["host_id"],
                            "epoch": row["epoch"],
                        },
                    }
                )
                continue
            row["lease_expires"] = base + LEASE
            answers.append({**entry, "ok": True})
        return {"membership_epoch": 0, "now": self.hub_now, "renewals": answers}


def hub_pass(
    store,
    lock_path,
    out,
    err,
    found,
    fake_tracker,
    launcher,
    fake_hub,
    policy_dir,
    **fields,
):
    """`drive_pass` with the hub conversation injected."""
    return drive_pass(
        store,
        lock_path,
        out,
        err,
        found=found,
        policy_dir=policy_dir,
        fake_tracker=fake_tracker,
        launcher=launcher,
        hub_client=fake_hub,
        hub_host_id=HOST,
        **fields,
    )


class HubComposeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-hub-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def test_hub_grant_is_adopted_locally_and_mirrored(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        launcher = FakeLauncher()
        hub_fake = FakeHub()
        hub_fake.receipts[("app", 7)] = 5
        hub_fake.peek = lambda repo, number: (
            found.agent if (found := store.claim_of(repo, number)) else None
        )
        out, err = io.StringIO(), io.StringIO()
        code = hub_pass(
            store,
            self.lock,
            out,
            err,
            [("blue", [("app", 7, "start")])],
            fake,
            launcher,
            hub_fake,
            self.policies,
        )
        self.assertEqual(code, 0)
        proposes = [call for call in hub_fake.calls if call[0] == "propose"]
        self.assertEqual(len(proposes), 1)
        agent = proposes[0][3]
        seen_propose = [seen for seen in hub_fake.seen if seen[0] == "propose"]
        self.assertEqual(seen_propose, [("propose", "app", 7, None)])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual((found.agent, found.epoch), (agent, 5))
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(
            [call for call in fake.calls if call[0] == "write"],
            [("write", "app", 7, "agent", agent)],
        )

    def test_hub_conflict_skips_and_moves_to_the_next_candidate(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker(
            [
                reading(repo="app", number=7, updated_at=1900.0),
                reading(repo="app", number=8, updated_at=1900.0),
            ]
        )
        launcher = FakeLauncher()
        hub_fake = FakeHub()
        hub_fake.conflicts[("app", 7)] = ("drive-other", "host-2", 3)
        out, err = io.StringIO(), io.StringIO()
        code = hub_pass(
            store,
            self.lock,
            out,
            err,
            [("blue", [("app", 7, "start"), ("app", 8, "start")])],
            fake,
            launcher,
            hub_fake,
            self.policies,
        )
        self.assertEqual(code, 0)
        self.assertIsNone(store.claim_of("app", 7))
        self.assertIsNotNone(store.claim_of("app", 8))
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][1:3], ("app", 8))
        self.assertIn("race lost", out.getvalue())
        self.assertIn("app#7", out.getvalue())

    def test_local_race_after_a_hub_grant_releases_the_hub_row(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        holder = claimed(store, "app", 7, at=1000.0)
        hub_fake = FakeHub()
        hub_fake.receipts[("app", 7)] = 4
        mode = drivehub.HubMode(hub_fake, HOST)
        gated = drive.Gated(
            project="blue",
            repo="app",
            number=7,
            kind="start",
            verdict="start",
            reason="app#7: unclaimed, start slot",
            code="",
        )
        agent, skipped = drive._mint_claim(store, gated, host=HOST, now=NOW, hub=mode)
        self.assertIsNone(agent)
        assert skipped is not None
        self.assertEqual(skipped.code, "claim")
        self.assertIn("race lost", skipped.reason)
        proposes = [call for call in hub_fake.calls if call[0] == "propose"]
        self.assertEqual(len(proposes), 1)
        self.assertEqual(hub_fake.releases, [("app", 7, proposes[0][3], 4)])
        kept = store.claim_of("app", 7)
        assert kept is not None
        self.assertEqual((kept.agent, kept.epoch), (holder.agent, holder.epoch))

    def test_local_race_releases_best_effort_when_the_hub_is_gone(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7, at=1000.0)
        hub_fake = FakeHub()
        hub_fake.receipts[("app", 7)] = 4
        hub_fake.release_errors[("app", 7)] = drive.HubGone("hub away")
        mode = drivehub.HubMode(hub_fake, HOST)
        gated = drive.Gated(
            project="blue",
            repo="app",
            number=7,
            kind="start",
            verdict="start",
            reason="app#7: unclaimed, start slot",
            code="",
        )
        agent, skipped = drive._mint_claim(store, gated, host=HOST, now=NOW, hub=mode)
        self.assertIsNone(agent)
        assert skipped is not None
        self.assertEqual(skipped.code, "claim")
        self.assertIn("race lost", skipped.reason)

    def test_hub_down_skips_new_claims_resumes_held_work_and_exits_3(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 9, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7, at=1000.0)
        store.enqueue("app", 9, "status", "working", now=1000.0)
        fake = FakeTracker(
            [
                reading(repo="app", number=7, updated_at=1900.0),
                reading(repo="app", number=9, updated_at=1900.0),
            ]
        )
        launcher = FakeLauncher()
        hub_fake = FakeHub()
        hub_fake.unreachable = True
        out, err = io.StringIO(), io.StringIO()
        code = hub_pass(
            store,
            self.lock,
            out,
            err,
            [("blue", [("app", 9, "start"), ("app", 7, "resume")])],
            fake,
            launcher,
            hub_fake,
            self.policies,
            agent_states={made.agent: (registry.LIVE, 1990.0)},
        )
        self.assertEqual(code, 3)
        self.assertEqual(hub_fake.calls, [("claims",)])
        self.assertIsNone(store.claim_of("app", 9))
        self.assertIn("hub unreachable", out.getvalue())
        resumed = [call for call in launcher.calls if call[3] == "resume"]
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0][1:3], ("app", 7))
        self.assertIn(("write", "app", 9, "status", "working"), fake.calls)

    def test_single_host_pass_mints_locally_with_zero_hub_calls(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        launcher = FakeLauncher()
        counter = FakeHub()
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=launcher,
            now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(counter.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, 1)
        self.assertEqual(len(launcher.calls), 1)

    def test_plan_makes_no_hub_calls(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        launcher = FakeLauncher()
        hub_fake = FakeHub()
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=launcher,
            hub_client=hub_fake,
            hub_host_id=HOST,
            now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(hub_fake.calls, [])
        self.assertIsNone(store.claim_of("app", 7))

    def test_empty_hub_host_id_is_a_usage_error_that_keeps_claims(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        launcher = FakeLauncher()
        fake_hub = FakeHub(host_id="")
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch + 1)]
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=launcher,
            hub_client=fake_hub,
            hub_host_id="",
            now=NOW,
        )
        self.assertEqual(code, 4)
        self.assertEqual(fake_hub.calls, [])
        self.assertIn("host", err.getvalue())
        kept = store.claim_of("app", 7)
        assert kept is not None
        self.assertEqual((kept.agent, kept.epoch), (made.agent, made.epoch))

    def test_local_store_error_after_a_hub_grant_releases_the_hub_row(self):
        for failure in (
            board.StoreError("disk locked"),
            board.ExternalItem("app#7 is external"),
            sqlite3.Error("database is locked"),
        ):
            with self.subTest(failure=type(failure).__name__):
                store = stored(self.db, [("app", 7, "open")])
                self.addCleanup(store.close)
                hub_fake = FakeHub()
                hub_fake.receipts[("app", 7)] = 4
                mode = drivehub.HubMode(hub_fake, HOST)
                gated = drive.Gated(
                    project="blue",
                    repo="app",
                    number=7,
                    kind="start",
                    verdict="start",
                    reason="app#7: unclaimed, start slot",
                    code="",
                )
                with mock.patch.object(store, "claim", side_effect=failure):
                    agent, skipped = drive._mint_claim(store, gated, host=HOST, now=NOW, hub=mode)
                self.assertIsNone(agent)
                assert skipped is not None
                self.assertEqual(skipped.code, "claim")
                self.assertIn("claim refused", skipped.reason)
                proposes = [call for call in hub_fake.calls if call[0] == "propose"]
                self.assertEqual(len(proposes), 1)
                self.assertEqual(hub_fake.releases, [("app", 7, proposes[0][3], 4)])
                self.assertIsNone(store.claim_of("app", 7))

    def test_hub_error_is_a_usage_error(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        launcher = FakeLauncher()

        class BadHub(FakeHub):
            def propose(self, repo, number, agent):
                self.calls.append(("propose", repo, number, agent))
                raise hub.HubError("hub refused this host")

        out, err = io.StringIO(), io.StringIO()
        code = hub_pass(
            store,
            self.lock,
            out,
            err,
            [("blue", [("app", 7, "start")])],
            fake,
            launcher,
            BadHub(),
            self.policies,
        )
        self.assertEqual(code, 4)
        self.assertIsNone(store.claim_of("app", 7))
        self.assertEqual(launcher.calls, [])


class HubReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-reconcile-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def reconcile(self, store, fake_hub, **fields):
        stop = fields.pop("stop", FakeStop())
        out = fields.pop("out", io.StringIO())
        values = {"stop_unit": stop, "out": out, "err": io.StringIO(), "now": NOW}
        values.update(fields)
        hub = drivehub.HubMode(fake_hub, HOST)
        table = hub.reconcile(store, **values)
        return table, stop, out.getvalue()

    def test_fence_drops_the_superseded_row(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        other = claimed(store, "app", 8)
        fake_hub = FakeHub()
        fake_hub.rows = [
            hub_row("app", 7, "drive-elsewhere", host_id="host-2", epoch=4),
            hub_row("app", 8, other.agent, epoch=other.epoch),
        ]
        table, stop, logged = self.reconcile(store, fake_hub)
        self.assertEqual(stop.calls, [("app", 7)])
        self.assertIsNone(store.claim_of("app", 7))
        kept = store.claim_of("app", 8)
        assert kept is not None
        self.assertEqual(kept.epoch, other.epoch)
        self.assertEqual(table[("app", 7)], 4)
        self.assertIn("app#7", logged)

    def test_live_row_renews_when_the_lease_is_live(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        table, stop, _ = self.reconcile(store, fake_hub)
        self.assertEqual(fake_hub.calls[0], ("claims",))
        self.assertIn(("renew", "app", 7, made.agent), fake_hub.calls)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)
        self.assertEqual(table[("app", 7)], made.epoch)

    def test_lapsed_row_regrants_and_adopts_the_bumped_epoch(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch, lease=NOW - 1.0)]
        fake_hub.receipts[("app", 7)] = made.epoch + 1
        table, stop, logged = self.reconcile(store, fake_hub)
        self.assertIn(("propose", "app", 7, made.agent), fake_hub.calls)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch + 1)
        self.assertEqual(table[("app", 7)], made.epoch + 1)
        self.assertIn("re-grant", logged)

    def test_renew_conflict_fences(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        fake_hub.conflicts[("app", 7)] = ("drive-other", "host-2", 9)
        table, stop, logged = self.reconcile(store, fake_hub)
        self.assertEqual(stop.calls, [("app", 7)])
        self.assertIsNone(store.claim_of("app", 7))
        self.assertIn("app#7", logged)

    def test_regrant_conflict_fences(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch, lease=NOW - 1.0)]
        fake_hub.conflicts[("app", 7)] = ("drive-other", "host-2", 9)
        _, stop, _ = self.reconcile(store, fake_hub)
        self.assertEqual(stop.calls, [("app", 7)])
        self.assertIsNone(store.claim_of("app", 7))

    def test_extra_hub_row_with_no_local_record_is_released(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, "drive-old", epoch=3)]
        table, stop, logged = self.reconcile(store, fake_hub)
        self.assertIn(("release", "app", 7, "drive-old"), fake_hub.calls)
        self.assertEqual(stop.calls, [])
        self.assertIn("app#7", logged)

    def test_missing_hub_row_keeps_the_local_claim(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = []
        _, stop, logged = self.reconcile(store, fake_hub)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)
        self.assertIn("no row", logged)

    def test_older_hub_epoch_keeps_the_local_claim(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        first = claimed(store, "app", 7)
        store.release("app", 7, first.agent, first.epoch, now=1000.0)
        made = store.claim("app", 7, first.agent, HOST, now=1000.0)
        assert made.epoch > 1
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=1)]
        _, stop, logged = self.reconcile(store, fake_hub)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)
        self.assertIn("older", logged)

    def test_reconcile_continues_when_a_drop_fails(self):
        failures = {
            "race": board.Claimed("app#7 is held"),
            "missing row": board.StoreError("unknown item app#7"),
            "write failure": sqlite3.Error("database is locked"),
        }
        for name, failure in failures.items():
            with self.subTest(name):
                db = os.path.join(self.tmp.name, f"drop-{name.replace(' ', '-')}.sqlite")
                store = stored(db, [("app", 7, "open"), ("app", 8, "open")])
                self.addCleanup(store.close)
                first = claimed(store, "app", 7)
                second = claimed(store, "app", 8)
                fake_hub = FakeHub()
                fake_hub.rows = [
                    hub_row("app", 7, first.agent, epoch=first.epoch + 1),
                    hub_row("app", 8, second.agent, epoch=second.epoch + 1),
                ]
                real_release = store.release

                def flaky(repo, number, agent, epoch, *, now, _failure=failure):
                    if number == 7:
                        raise _failure
                    return real_release(repo, number, agent, epoch, now=now)

                stop = FakeStop()
                out = io.StringIO()
                with mock.patch.object(store, "release", side_effect=flaky):
                    table, _, logged = self.reconcile(store, fake_hub, stop=stop, out=out)
                self.assertEqual(stop.calls, [("app", 7), ("app", 8)])
                kept = store.claim_of("app", 7)
                assert kept is not None
                self.assertEqual(kept.epoch, first.epoch)
                self.assertIsNone(store.claim_of("app", 8))
                self.assertIn("left held", logged)

    def test_fence_never_touches_a_foreign_local_claim(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "someone-else", "elsewhere", now=1000.0)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, "drive-mine", epoch=2)]
        _, stop, logged = self.reconcile(store, fake_hub)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.agent, "someone-else")
        self.assertIn("foreign", logged)

    def test_fence_runs_before_renew_before_new_propose(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        stale = claimed(store, "app", 7)
        live = claimed(store, "app", 8)
        fake_hub = FakeHub()
        fake_hub.rows = [
            hub_row("app", 7, stale.agent, epoch=stale.epoch + 1),
            hub_row("app", 8, live.agent, epoch=live.epoch),
        ]
        order = []
        fake_hub.calls = order

        class OrderStop:
            def __call__(self, repo, number):
                order.append(("stop", repo, number))
                return [f"stopped-{repo}-{number}"]

        self.reconcile(store, fake_hub, stop=OrderStop())
        self.assertEqual(
            order,
            [
                ("claims",),
                ("stop", "app", 7),
                ("renew", "app", 8, live.agent),
            ],
        )


class HubSkewedClockTest(unittest.TestCase):
    """The reconcile verdict follows the hub clock, never the local one.

    A host whose clock runs fast must not re-grant a lease the hub
    still holds live; a host whose clock runs slow must not renew a
    lease the hub already lapsed. With no hub clock (an older hub),
    the verdict falls back to the local clock.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-hub-skew-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def reconcile(self, store, fake_hub, **fields):
        stop = fields.pop("stop", FakeStop())
        out = fields.pop("out", io.StringIO())
        hub_now = fields.pop("hub_now", NOW)
        fake_hub.hub_now = hub_now
        values = {"stop_unit": stop, "out": out, "err": io.StringIO(), "now": NOW}
        values.update(fields)
        mode = drivehub.HubMode(fake_hub, HOST)
        table = mode.reconcile(store, **values)
        return table, stop, out.getvalue()

    def test_live_hub_lease_renews_when_the_local_clock_runs_fast(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        table, stop, _ = self.reconcile(store, fake_hub, now=NOW + 500.0)
        self.assertIn(("renew", "app", 7, made.agent), fake_hub.calls)
        self.assertEqual([call for call in fake_hub.calls if call[0] == "propose"], [])
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)
        self.assertEqual(table[("app", 7)], made.epoch)

    def test_lapsed_hub_lease_regrants_when_the_local_clock_runs_slow(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch, lease=NOW - 1.0)]
        fake_hub.receipts[("app", 7)] = made.epoch + 1
        table, stop, logged = self.reconcile(store, fake_hub, now=NOW - 500.0)
        self.assertIn(("propose", "app", 7, made.agent), fake_hub.calls)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch + 1)
        self.assertIn("re-grant", logged)

    def test_missing_hub_clock_falls_back_to_the_local_clock(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        table, stop, _ = self.reconcile(store, fake_hub, hub_now=None)
        self.assertIn(("renew", "app", 7, made.agent), fake_hub.calls)
        self.assertEqual(stop.calls, [])
        self.assertEqual(table[("app", 7)], made.epoch)


class HubHeartbeatTest(unittest.TestCase):
    """One beat renews every locally held managed claim, between passes.

    The heartbeat carries one renewal entry per held claim, so a
    lease never lapses while its agent runs even when passes run
    minutes apart. A refusal naming a live other holder stops the
    units and drops the local claim, exactly like the reconnect
    fence; a refusal with an empty holder or naming this host is
    kept for the pass, like the reconnect rule.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-hub-beat-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def beat(self, store, fake_hub, **fields):
        stop = fields.pop("stop", FakeStop())
        out = fields.pop("out", io.StringIO())
        values = {"stop_unit": stop, "out": out, "err": io.StringIO(), "now": NOW}
        values.update(fields)
        mode = drivehub.HubMode(fake_hub, HOST)
        hub_now = mode.heartbeat(store, **values)
        return hub_now, stop, out.getvalue()

    def test_beat_renews_every_held_managed_claim(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        first = claimed(store, "app", 7)
        second = claimed(store, "app", 8)
        fake_hub = FakeHub()
        fake_hub.rows = [
            hub_row("app", 7, first.agent, epoch=first.epoch),
            hub_row("app", 8, second.agent, epoch=second.epoch),
        ]
        hub_now, stop, _ = self.beat(store, fake_hub)
        self.assertEqual(hub_now, NOW)
        beats = [call for call in fake_hub.calls if call[0] == "heartbeat"]
        self.assertEqual(len(beats), 1)
        self.assertEqual(sorted(beats[0][1]), [("app", 7), ("app", 8)])
        self.assertEqual(stop.calls, [])
        self.assertIsNotNone(store.claim_of("app", 7))
        self.assertIsNotNone(store.claim_of("app", 8))

    def test_beat_skips_unclaimed_and_foreign_rows(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        store.claim("app", 8, "someone-else", "elsewhere", now=1000.0)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        self.beat(store, fake_hub)
        beats = [call for call in fake_hub.calls if call[0] == "heartbeat"]
        self.assertEqual(len(beats), 1)
        self.assertEqual(beats[0][1], [("app", 7)])

    def test_beat_with_no_held_claims_posts_empty_renewals(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake_hub = FakeHub()
        hub_now, stop, _ = self.beat(store, fake_hub)
        self.assertEqual(hub_now, NOW)
        beats = [call for call in fake_hub.calls if call[0] == "heartbeat"]
        self.assertEqual(beats, [("heartbeat", [])])
        self.assertEqual(stop.calls, [])

    def test_refused_renewal_stops_and_drops_the_local_claim(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        fake_hub.beat_refusals = {("app", 7)}
        _, stop, logged = self.beat(store, fake_hub)
        self.assertEqual(stop.calls, [("app", 7)])
        self.assertIsNone(store.claim_of("app", 7))
        self.assertIn("app#7", logged)

    def test_beat_keeps_a_claim_the_hub_shows_no_row_for(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = []
        _, stop, logged = self.beat(store, fake_hub)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)
        self.assertIn("no live holder", logged)

    def test_beat_keeps_a_cleared_row_for_the_pass(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        row = hub_row("app", 7, made.agent, epoch=made.epoch)
        row["agent"] = ""
        row["host_id"] = ""
        fake_hub.rows = [row]
        _, stop, logged = self.beat(store, fake_hub)
        self.assertEqual(stop.calls, [])
        self.assertIsNotNone(store.claim_of("app", 7))
        self.assertIn("no live holder", logged)

    def test_beat_keeps_a_self_held_lapsed_lease_for_the_pass(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch, lease=NOW - 1.0)]
        _, stop, logged = self.beat(store, fake_hub)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)
        self.assertIn("this host", logged)

    def test_beat_fences_a_claim_another_holder_took(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, "someone-else", host_id="host-2")]
        _, stop, logged = self.beat(store, fake_hub)
        self.assertEqual(stop.calls, [("app", 7)])
        self.assertIsNone(store.claim_of("app", 7))
        self.assertIn("app#7", logged)

    def test_malformed_beat_reply_is_a_config_error(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        mode = drivehub.HubMode(fake_hub, HOST)
        with mock.patch.object(
            fake_hub,
            "heartbeat",
            return_value={"membership_epoch": 0, "now": NOW},
        ):
            with self.assertRaises(drive.HubConfigError):
                mode.heartbeat(
                    store, stop_unit=FakeStop(), out=io.StringIO(), err=io.StringIO(), now=NOW
                )

    def test_refusal_after_a_concurrent_regrant_leaves_the_new_epoch_held(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]

        def regrant_mid_beat(renewals):
            store.claim("app", 7, made.agent, HOST, now=NOW, epoch=made.epoch + 1)
            entry = dict(renewals[0])
            return {"membership_epoch": 0, "now": NOW, "renewals": [{**entry, "ok": False}]}

        mode = drivehub.HubMode(fake_hub, HOST)
        stop = FakeStop()
        with mock.patch.object(fake_hub, "heartbeat", side_effect=regrant_mid_beat):
            out = io.StringIO()
            mode.heartbeat(store, stop_unit=stop, out=out, err=io.StringIO(), now=NOW)
        self.assertEqual(stop.calls, [])
        self.assertIn("left held", out.getvalue())
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch + 1)

    def test_unanswered_entry_is_left_held(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        with mock.patch.object(
            fake_hub,
            "heartbeat",
            return_value={"membership_epoch": 0, "now": NOW, "renewals": []},
        ):
            hub_now, stop, logged = self.beat(store, fake_hub)
        self.assertEqual(hub_now, NOW)
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)
        self.assertIn("left held", logged)

    def test_unreadable_store_skips_the_beat(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        fake_hub = FakeHub()
        with mock.patch.object(store, "items", side_effect=board.StoreError("database is locked")):
            hub_now, _, _ = self.beat(store, fake_hub)
        self.assertIsNone(hub_now)
        self.assertEqual(fake_hub.calls, [])

    def test_unreachable_hub_marks_the_mode_down(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.unreachable = True
        mode = drivehub.HubMode(fake_hub, HOST)
        with self.assertRaises(drive.HubGone):
            mode.heartbeat(
                store, stop_unit=FakeStop(), out=io.StringIO(), err=io.StringIO(), now=NOW
            )
        self.assertTrue(mode.down)
        beats = [call for call in fake_hub.calls if call[0] == "heartbeat"]
        with self.assertRaises(drive.HubGone):
            mode.heartbeat(
                store, stop_unit=FakeStop(), out=io.StringIO(), err=io.StringIO(), now=NOW
            )
        self.assertEqual([call for call in fake_hub.calls if call[0] == "heartbeat"], beats)

    def test_repeated_beats_keep_the_lease_live_between_passes(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        mode = drivehub.HubMode(fake_hub, HOST)
        stop = FakeStop()
        for step in range(6):
            fake_hub.hub_now = NOW + step * 30.0
            hub_now = mode.heartbeat(
                store, stop_unit=stop, out=io.StringIO(), err=io.StringIO(), now=NOW
            )
            self.assertEqual(hub_now, NOW + step * 30.0)
        beats = [call for call in fake_hub.calls if call[0] == "heartbeat"]
        self.assertEqual(len(beats), 6)
        for beat in beats:
            self.assertEqual(beat[1], [("app", 7)])
        self.assertEqual(stop.calls, [])
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)
        self.assertGreater(fake_hub.rows[0]["lease_expires"], fake_hub.hub_now)


class HubStuckWiringTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-hub-stuck-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def stuck_hub_pass(self, store, fake_hub, **fields):
        out, err = io.StringIO(), io.StringIO()
        values = {
            "agent_states": {},
            "present_agents": frozenset({AGENT}),
            "live_units": frozenset(),
            "gone_s": 3600.0,
            "stale_s": 600.0,
            "stop_unit": FakeStop(),
            "restarter": FakeLauncher(),
            "stuck_project": lambda repo, number: "blue",
            "driven": {"blue": frozenset({"app"})},
        }
        values.update(fields)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            tracker_factory=None,
            operators=(),
            launcher=FakeLauncher(),
            hub_client=fake_hub,
            hub_host_id=HOST,
            now=NOW,
            **values,
        )
        return code, out.getvalue(), err.getvalue()

    def test_matching_epoch_restarts_as_today(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7, at=1000.0)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch)]
        code, logged, _ = self.stuck_hub_pass(store, fake_hub)
        self.assertEqual(code, 0)
        self.assertIn("restarted", logged)

    def test_superseded_epoch_skips_when_the_drop_fails(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7, at=1000.0)
        fake_hub = FakeHub()
        fake_hub.rows = [hub_row("app", 7, made.agent, epoch=made.epoch + 1)]
        stop = FakeStop()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(
            store,
            "release",
            side_effect=board.Claimed("item app#7 is held by somebody-else"),
        ):
            code = drive_pass(
                store,
                self.lock,
                out,
                err,
                tracker_factory=None,
                operators=(),
                launcher=FakeLauncher(),
                hub_client=fake_hub,
                hub_host_id=HOST,
                now=NOW,
                agent_states={},
                present_agents=frozenset({AGENT}),
                live_units=frozenset(),
                gone_s=3600.0,
                stale_s=600.0,
                stop_unit=stop,
                restarter=FakeLauncher(),
                stuck_project=lambda repo, number: "blue",
            )
        self.assertEqual(code, 0)
        self.assertEqual(stop.calls, [("app", 7)])
        self.assertIn("supersedes", out.getvalue())

    def test_hub_down_skips_stuck_restarts(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        made = claimed(store, "app", 7, at=1000.0)
        fake_hub = FakeHub()
        fake_hub.unreachable = True
        code, logged, _ = self.stuck_hub_pass(store, fake_hub)
        self.assertEqual(code, 3)
        self.assertIn("unreadable", logged)
        found = store.claim_of("app", 7)
        assert found is not None
        self.assertEqual(found.epoch, made.epoch)


def resolved_with(hub_url="", hub_host_id=""):
    """A real `settings.Resolved`, so a dict can no longer stand in at the seam."""
    return settings.resolve(host={"hub": {"url": hub_url, "host_id": hub_host_id}}, env={})


class HubClientForTest(unittest.TestCase):
    def test_no_url_means_no_client(self):
        self.assertIsNone(drivehub.hub_client_for(resolved_with(), token_path="/t"))

    def test_url_without_host_id_is_refused(self):
        with self.assertRaises(drive.HubConfigError):
            drivehub.hub_client_for(resolved_with(hub_url="http://host-1:8000"), token_path="/t")

    def test_client_carries_url_host_and_token_path(self):
        client = drivehub.hub_client_for(
            resolved_with(hub_url="http://host-1:8000", hub_host_id="host-1"),
            token_path="/t/hub-token",
        )
        assert client is not None
        self.assertEqual(
            (client.url, client.host_id, client.token_path),
            ("http://host-1:8000", "host-1", "/t/hub-token"),
        )


class CmdDriveHubBuildTest(unittest.TestCase):
    """`cmd_drive` hub setup over a real temporary root: plan prints, hub claims.

    The store, host config, project registry and ops root are real
    files in temporary directories; the seeded rows stand for
    tracker-synced state (the pulls seam is faked with no index, so
    the hermetic plan lists nothing). The systemd seam reads empty
    through a stubbed `units.list_units`,
    and agent state reads empty from the fresh temp state dir. With
    no hub configured no hub client is ever built; with `hub.url`
    set the plan still makes zero hub calls, while the claiming pass
    proposes through a recording fake standing at the client seam,
    with stubbed tracker and launch seams. A non-plan pass maps hub
    setup failures to exit 4 and closes the store it opened.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-cmd-")
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.config = os.path.join(self.tmp.name, "config")
        self.ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(os.path.join(self.config, "projects.d"))
        os.makedirs(self.ops)
        store = stored(os.path.join(self.state, "board.sqlite"), [("acme/app", 7, "open")])
        store.close()
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n')
        with open(os.path.join(self.ops, "policy.py"), "w", encoding="utf-8") as handle:
            handle.write(policy_source([("acme/app", 7, "start")]))
        with open(
            os.path.join(self.config, "projects.d", "blue.toml"), "w", encoding="utf-8"
        ) as handle:
            handle.write(
                "name = 'blue'\n"
                "unit_prefix = 'blue-agent-'\n"
                f"root = {self.ops!r}\n"
                "eligibility = 'policy.py:eligible'\n"
            )
        env = {"KORAPY_STATE": self.state, "KORAPY_CONFIG": self.config}
        self._env_patch = mock.patch.dict(os.environ, env)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        units_patch = mock.patch("korapy.units.list_units", return_value=[])
        units_patch.start()
        self.addCleanup(units_patch.stop)
        branch_patch = mock.patch.object(
            drive,
            "branch_green_map",
            side_effect=lambda repos, forge=None, cache=None: (
                dict.fromkeys(repos, True),
                0,
            ),
        )
        branch_patch.start()
        self.addCleanup(branch_patch.stop)
        self._branch_patch = branch_patch
        all_patch = mock.patch("korapy.units.list_all", return_value=[])
        all_patch.start()
        self.addCleanup(all_patch.stop)
        # The dashboard API seam reports no unit and no client, so the
        # pass names the API as not installed without probing it.
        api_patch = mock.patch.object(dashboardapi, "production_installed", return_value=False)
        api_patch.start()
        self.addCleanup(api_patch.stop)
        # The load gate reads live pressure in production; the tests pin
        # a quiet host so starts never depend on the machine's load.
        quiet = mock.patch(
            "korapy.pressure.production_read",
            return_value=pressure.Reading(load_per_cpu=0.1, mem_available_pct=80.0),
        )
        quiet.start()
        self.addCleanup(quiet.stop)
        # Ticket 2305: production `--plan` lists pulls through
        # `production_pull_index`; these hermetic tests fake that seam
        # with no index so the plan lists nothing, like before.
        pulls_patch = mock.patch.object(drive, "production_pull_index", return_value=(None, None))
        pulls_patch.start()
        self.addCleanup(pulls_patch.stop)

    def run_plan(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=True, drive_verb=None))
        return code, out.getvalue(), err.getvalue()

    def run_non_plan(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, drive_verb=None))
        return code, out.getvalue(), err.getvalue()

    def recording_open_store(self):
        """`board.open_store` double that records `close` on the real store.

        The spy wraps the real store's bound `close`, so the recording
        sees the close whether the pass calls it directly or the store's
        context manager calls it while unwinding an early return.
        """
        opened = []
        real_open = board.open_store

        def spy(*args, **kwargs):
            real = real_open(*args, **kwargs)
            real.close = mock.MagicMock(wraps=real.close)
            opened.append(real)
            return real

        patcher = mock.patch.object(board, "open_store", side_effect=spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return opened

    def test_plan_with_no_hub_configured_exits_zero(self):
        class BombClient:
            def __init__(self, *args, **kwargs):
                raise AssertionError("single-host plan must not build a hub client")

        with mock.patch.object(drivehub.hubmod, "HubClient", BombClient):
            code, logged, errors = self.run_plan()
        self.assertEqual(code, 0)
        self.assertIn("acme/app#7", logged)
        self.assertEqual(errors, "korapy drive: sync order: blue\n")

    def test_plan_with_hub_configured_makes_zero_hub_calls(self):
        with open(os.path.join(self.config, "config.toml"), "w", encoding="utf-8") as handle:
            handle.write('[hub]\nurl = "http://host-1:8000"\nhost_id = "host-1"\n')

        class FakeHubClient:
            built = []

            def __init__(self, url, host_id, token_path, **kwargs):
                FakeHubClient.built.append((url, host_id, token_path))
                self.calls = []

        with mock.patch.object(drivehub.hubmod, "HubClient", FakeHubClient):
            code, logged, errors = self.run_plan()
        self.assertEqual(code, 0)
        self.assertIn("acme/app#7", logged)
        self.assertEqual(errors, "korapy drive: sync order: blue\n")
        self.assertEqual(FakeHubClient.built, [])

    def test_plan_with_unreachable_units_treats_finished_rows_as_released(self):
        seen = {}
        real_run = drive.run_pass

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return real_run(*args, **kwargs)

        with (
            mock.patch.object(
                drive, "production_orphan_inputs", side_effect=units.Unreachable("no bus")
            ),
            mock.patch.object(drive, "run_pass", side_effect=spy),
        ):
            code, logged, errors = self.run_plan()
        self.assertEqual(code, 0)
        self.assertIn("cannot read live units", errors)
        self.assertIn("plan treats finished rows as released", errors)
        self.assertEqual(seen.get("live_units"), frozenset())
        self.assertTrue(seen.get("plan"))
        self.assertIn("acme/app#7", logged)

    def test_plan_hands_a_non_none_driven_to_run_pass(self):
        seen = {}

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return 0

        with mock.patch.object(drive, "run_pass", side_effect=spy):
            code, _logged, _errors = self.run_plan()
        self.assertEqual(code, 0)
        self.assertIsNotNone(seen.get("driven"))
        self.assertEqual(seen["driven"], {"blue": frozenset({"acme/app"})})

    def test_plan_consults_forge_red_refuses_start(self):
        from tests.test_forge import FakeForge

        fake = FakeForge(branch_green={"acme/app": False})
        self._branch_patch.stop()
        self.addCleanup(self._branch_patch.start)
        with mock.patch.object(drivehub, "in_pass_forge", return_value=fake):
            code, logged, _errors = self.run_plan()
        self.assertEqual(code, 0)
        self.assertIn("acme/app#7", logged)
        self.assertIn("branch-green", logged)
        self.assertIn("default branch", logged)
        self.assertEqual(fake.branch_requested, ["acme/app"])

    def test_plan_without_forge_wiring_would_pass_silently(self):
        seen = {}

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return 0

        with mock.patch.object(drive, "run_pass", side_effect=spy):
            code, _logged, _errors = self.run_plan()
        self.assertEqual(code, 0)
        self.assertIsNotNone(seen.get("forge"))

    def test_claiming_pass_hands_a_non_none_driven_to_run_pass(self):
        seen = {}

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return 0

        with mock.patch.object(drive, "run_pass", side_effect=spy):
            code, _logged, _errors = self.run_non_plan()
        self.assertEqual(code, 0)
        self.assertIsNotNone(seen.get("driven"))
        self.assertEqual(seen["driven"], {"blue": frozenset({"acme/app"})})

    def test_claiming_pass_hands_forge_to_run_pass(self):
        seen = {}

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return 0

        with mock.patch.object(drive, "run_pass", side_effect=spy):
            code, _logged, _errors = self.run_non_plan()
        self.assertEqual(code, 0)
        self.assertIsNotNone(seen.get("forge"))

    def test_claiming_consults_forge_red_refuses_start(self):
        from tests.test_forge import FakeForge

        fake = FakeForge(branch_green={"acme/app": False})
        fake_tracker = FakeTracker(
            [reading(repo="acme/app", number=7, author="operator", updated_at=1900.0)]
        )
        launcher = FakeLauncher()
        entry = trackers.RepoTracker(
            name="app",
            tracker_repo="acme/app",
            operators=["operator"],
            variant="labels",
            tracker=fake_tracker,
        )
        out, err = io.StringIO(), io.StringIO()
        self._branch_patch.stop()
        self.addCleanup(self._branch_patch.start)
        with (
            mock.patch.object(drivehub, "in_pass_forge", return_value=fake),
            mock.patch.object(
                drive, "production_operators", return_value=({"acme/app": ["operator"]}, None)
            ),
            mock.patch.object(
                trackers, "production_trackers", return_value=({"acme/app": entry}, None)
            ),
            mock.patch.object(drive, "production_launcher", return_value=launcher),
            mock.patch.object(drive, "production_stopper", return_value=FakeStop()),
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, drive_verb=None))
        self.assertEqual(code, 0)
        logged = out.getvalue()
        self.assertIn("acme/app#7", logged)
        self.assertIn("branch-green", logged)
        self.assertIn("default branch", logged)
        self.assertEqual(launcher.calls, [])
        self.assertEqual(fake.branch_requested, ["acme/app"])

    def test_board_mode_reads_linked_pull_labels_from_repository_rest(self):
        board_tracker = mock.Mock()
        entry = trackers.RepoTracker("app", "acme/app", [], "board", board_tracker)
        payloads = {
            "repos/acme/app/issues/12": item_payload(
                12, labels=[{"name": "hold"}], pull_request={}
            ),
            "repos/acme/app/pulls/12": pull_payload(12),
        }

        def run_pass(**kwargs):
            self.assertEqual(kwargs["read_labels"]("pr", "acme/app", 12), ["hold"])
            return 0

        with (
            mock.patch.object(trackers, "production_trackers", return_value=({"app": entry}, None)),
            mock.patch.object(
                drivehub,
                "in_pass_gh_run",
                side_effect=lambda args, **_: json.dumps(payloads[args[1]]),
            ) as run,
            mock.patch.object(drive, "run_pass", side_effect=run_pass),
        ):
            code, _logged, errors = self.run_non_plan()
        self.assertEqual(code, 0, errors)
        self.assertIn("repos/acme/app/issues/12", run.call_args_list[0].args[0])
        board_tracker.item.assert_not_called()

    def test_linked_pull_label_reads_log_the_drive_caller(self):
        board_tracker = mock.Mock()
        entry = trackers.RepoTracker("app", "acme/app", [], "board", board_tracker)
        payloads = {
            "repos/acme/app/issues/12": item_payload(
                12, labels=[{"name": "hold"}], pull_request={}
            ),
            "repos/acme/app/pulls/12": pull_payload(12),
        }
        calls = []

        def fake_run(args, **kwargs):
            calls.append((list(args), dict(kwargs)))
            return json.dumps(payloads[args[1]])

        def run_pass(**kwargs):
            self.assertEqual(kwargs["read_labels"]("pr", "acme/app", 12), ["hold"])
            return 0

        with (
            mock.patch.object(trackers, "production_trackers", return_value=({"app": entry}, None)),
            mock.patch.object(drivehub, "in_pass_gh_run", side_effect=fake_run),
            mock.patch.object(drive, "run_pass", side_effect=run_pass),
        ):
            code, _logged, errors = self.run_non_plan()
        self.assertEqual(code, 0, errors)
        self.assertTrue(calls, "the pull-label read must reach in_pass_gh_run")
        for _args, kwargs in calls:
            self.assertEqual(kwargs.get("caller"), "drive")

    def test_linked_pull_run_forwards_a_priority_keyword(self):
        from korapy.github import gh

        board_tracker = mock.Mock()
        entry = trackers.RepoTracker("app", "acme/app", [], "board", board_tracker)
        real_tracker = trackers.production_tracker
        captured = []

        def spy_tracker(**kwargs):
            captured.append(kwargs["run"])
            return real_tracker(**kwargs)

        seen = {}

        def fake_run(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(pull_payload(12))

        def run_pass(**kwargs):
            return 0

        with (
            mock.patch.object(trackers, "production_trackers", return_value=({"app": entry}, None)),
            mock.patch.object(trackers, "production_tracker", side_effect=spy_tracker),
            mock.patch.object(drivehub, "in_pass_gh_run", side_effect=fake_run),
            mock.patch.object(drive, "run_pass", side_effect=run_pass),
        ):
            code, _logged, errors = self.run_non_plan()
            self.assertEqual(code, 0, errors)
            self.assertTrue(captured, "the pass must build pull-label trackers")
            captured[-1](["api", "repos/acme/app/pulls/12"], priority=gh.AGENT_PRIORITY)
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_linked_pull_label_reads_spend_the_rest_budget(self):
        board_tracker = mock.Mock()
        entry = trackers.RepoTracker("app", "acme/app", [], "board", board_tracker)
        seen_trackers: dict = {}
        seen_run: dict = {}

        def recording_trackers(*args, **kwargs):
            seen_trackers.update(kwargs)
            return ({"app": entry}, None)

        def spy_run_pass(**kwargs):
            seen_run.update(kwargs)
            return 0

        def fake_run(args, **kwargs):
            path = args[1]
            number = int(path.rsplit("/", 1)[-1])
            if "/pulls/" in path:
                return json.dumps(pull_payload(number))
            return json.dumps(item_payload(number, labels=[{"name": "hold"}], pull_request={}))

        with (
            mock.patch.object(trackers, "production_trackers", side_effect=recording_trackers),
            mock.patch.object(drivehub, "in_pass_gh_run", side_effect=fake_run) as run,
            mock.patch.object(drive, "run_pass", side_effect=spy_run_pass),
        ):
            code, _logged, errors = self.run_non_plan()
            self.assertEqual(code, 0, errors)
            budget = seen_trackers.get("rest_budget")
            self.assertIsInstance(budget, trackers.RestBudget)
            assert isinstance(budget, trackers.RestBudget)
            read_labels = seen_run["read_labels"]
            self.assertEqual(budget.spent, 0)
            # A linked-pull read goes through REST and spends the
            # budget, so without the wrap this stays at zero and the
            # cap never trips.
            self.assertEqual(read_labels("pr", "acme/app", 12), ["hold"])
            self.assertGreater(budget.spent, 0)
            # Past the cap the next pull read raises instead of running,
            # which the hold gate reports as an unreadable skip.
            spent_err: Exception | None = None
            for number in range(13, 13 + budget.max_calls):
                try:
                    read_labels("pr", "acme/app", number)
                except tracker_iface.TrackerError as err:
                    spent_err = err
                    break
            self.assertIsNotNone(spent_err, "a spent budget must stop linked-pull reads")
            self.assertIn("rest budget spent", str(spent_err))
            calls_at_cap = run.call_count
            with self.assertRaises(tracker_iface.TrackerError):
                read_labels("pr", "acme/app", 999999)
            self.assertEqual(run.call_count, calls_at_cap)

    def test_non_plan_with_unusable_token_path_is_a_usage_error(self):
        with open(os.path.join(self.config, "config.toml"), "w", encoding="utf-8") as handle:
            handle.write('[hub]\nurl = "http://host-1:8000"\nhost_id = "host-1"\n')
        problem = paths.PathError("KORAPY_CONFIG='relative' must be an absolute path")
        opened = self.recording_open_store()

        class BombClient:
            def __init__(self, *args, **kwargs):
                raise AssertionError("no client without a token path")

        with (
            mock.patch.object(paths, "hub_token_path", side_effect=problem),
            mock.patch.object(drivehub.hubmod, "HubClient", BombClient),
        ):
            code, logged, errors = self.run_non_plan()
        self.assertEqual(code, 4)
        self.assertIn("korapy drive: KORAPY_CONFIG=", errors)
        self.assertEqual(logged, "")
        self.assertEqual(len(opened), 1)
        opened[0].close.assert_called_once_with()

    def test_non_plan_with_hub_url_and_no_host_id_is_a_usage_error(self):
        with open(os.path.join(self.config, "config.toml"), "w", encoding="utf-8") as handle:
            handle.write('[hub]\nurl = "http://host-1:8000"\n')
        opened = self.recording_open_store()
        code, logged, errors = self.run_non_plan()
        self.assertEqual(code, 4)
        self.assertIn("korapy drive: hub.url is set but hub.host_id is empty", errors)
        self.assertEqual(logged, "")
        self.assertEqual(len(opened), 1)
        opened[0].close.assert_called_once_with()

    def test_non_plan_with_unreadable_settings_closes_the_store(self):
        opened = self.recording_open_store()
        with mock.patch.object(
            drivehub.settings,
            "load",
            side_effect=settings.SettingsError("bad settings"),
        ):
            code, logged, errors = self.run_non_plan()
        self.assertEqual(code, 4)
        self.assertIn("korapy drive: bad settings", errors)
        self.assertEqual(logged, "")
        self.assertEqual(len(opened), 1)
        opened[0].close.assert_called_once_with()

    def test_non_plan_with_hub_configured_claims_through_the_hub(self):
        url, host_id = "http://host-1:8000", "host-1"
        with open(os.path.join(self.config, "config.toml"), "w", encoding="utf-8") as handle:
            handle.write(f'[hub]\nurl = "{url}"\nhost_id = "{host_id}"\n')
        fake_tracker = FakeTracker(
            [reading(repo="acme/app", number=7, author="operator", updated_at=1900.0)]
        )
        launcher = FakeLauncher()

        class RecordingHub(FakeHub):
            built = []
            instance = None

            def __init__(self, url, hub_host_id, token_path, **kwargs):
                super().__init__(host_id=hub_host_id)
                RecordingHub.built.append((url, hub_host_id, token_path))
                RecordingHub.instance = self
                self.receipts[("acme/app", 7)] = 5

        entry = trackers.RepoTracker(
            name="app",
            tracker_repo="acme/app",
            operators=["operator"],
            variant="labels",
            tracker=fake_tracker,
        )
        modes = []
        real_mode = drivehub.HubMode

        class RecordingMode(real_mode):
            def __init__(self, client, mode_host_id):
                super().__init__(client, mode_host_id)
                modes.append(self)

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(drivehub.hubmod, "HubClient", RecordingHub),
            mock.patch.object(drivehub, "HubMode", RecordingMode),
            mock.patch.object(
                drive, "production_operators", return_value=({"acme/app": ["operator"]}, None)
            ),
            mock.patch.object(
                trackers, "production_trackers", return_value=({"acme/app": entry}, None)
            ),
            mock.patch.object(drive, "production_launcher", return_value=launcher),
            mock.patch.object(drive, "production_stopper", return_value=FakeStop()),
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, drive_verb=None))
        self.assertEqual(code, 0)
        self.assertEqual(
            err.getvalue(),
            "korapy drive: dashboard api not installed\n"
            "korapy drive: bucket start graphql unknown/330 core unknown/330\n"
            "korapy drive: sync order: blue\n"
            "korapy drive: REST spend 0 call(s) (cap 300)\n"
            "korapy drive: bucket end graphql unknown/330 core unknown/330\n"
            "korapy drive: revalidated 0 call(s) (304, served from cache)\n",
        )
        self.assertEqual(
            RecordingHub.built, [(url, host_id, os.path.join(self.config, "hub-token"))]
        )
        self.assertEqual(len(modes), 1)
        self.assertEqual(modes[0].host_id, host_id)
        hub_fake = RecordingHub.instance
        assert hub_fake is not None
        self.assertIs(modes[0].client, hub_fake)
        proposes = [call for call in hub_fake.calls if call[0] == "propose"]
        self.assertEqual(len(proposes), 1)
        agent = proposes[0][3]
        store = board.open_store(os.path.join(self.state, "board.sqlite"))
        try:
            found = store.claim_of("acme/app", 7)
        finally:
            store.close()
        assert found is not None
        self.assertEqual((found.agent, found.epoch), (agent, 5))
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][1:4], ("acme/app", 7, "start"))
        self.assertEqual(
            [call for call in fake_tracker.calls if call[0] == "write"],
            [("write", "acme/app", 7, "agent", agent)],
        )

    def test_claiming_pass_shares_one_transport_and_closes_it(self):
        from korapy.github import transport as ghtransport

        built = []
        real = ghtransport.HttpTransport

        def spy(*args, **kwargs):
            inst = real(*args, **kwargs)
            inst.close = mock.MagicMock(wraps=inst.close)
            built.append(inst)
            return inst

        fake_tracker = FakeTracker(
            [reading(repo="acme/app", number=7, author="operator", updated_at=1900.0)]
        )
        launcher = FakeLauncher()
        entry = trackers.RepoTracker(
            name="app",
            tracker_repo="acme/app",
            operators=["operator"],
            variant="labels",
            tracker=fake_tracker,
        )
        seen = {}

        def recording_trackers(*args, **kwargs):
            seen.update(kwargs)
            return ({"acme/app": entry}, None)

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(ghtransport, "HttpTransport", side_effect=spy),
            mock.patch.object(trackers, "production_trackers", side_effect=recording_trackers),
            mock.patch.object(drive, "production_launcher", return_value=launcher),
            mock.patch.object(drive, "production_stopper", return_value=FakeStop()),
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, drive_verb=None))
        self.assertEqual(code, 0)
        # One transport for the whole pass: the entries and the pass
        # forge share it, so one token subprocess and one keep-alive
        # set cover every read, and the pass closes it at the end.
        self.assertEqual(len(built), 1)
        self.assertIs(seen.get("carried"), built[0])
        built[0].close.assert_called_once_with()
        # The 304-vs-spent split prints with the pass summary.
        self.assertIn(
            "korapy drive: revalidated 0 call(s) (304, served from cache)\n",
            err.getvalue(),
        )

    def test_non_plan_threads_read_slices_into_trackers_and_pass(self):
        red_ops = os.path.join(self.tmp.name, "red-ops")
        os.makedirs(red_ops)
        with open(os.path.join(red_ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("")
        with open(
            os.path.join(self.config, "projects.d", "red.toml"), "w", encoding="utf-8"
        ) as handle:
            handle.write(f"name = 'red'\nunit_prefix = 'red-agent-'\nroot = {red_ops!r}\n")
        fake_tracker = FakeTracker(
            [reading(repo="acme/app", number=7, author="operator", updated_at=1900.0)]
        )
        entry = trackers.RepoTracker(
            name="app",
            tracker_repo="acme/app",
            operators=["operator"],
            variant="labels",
            tracker=fake_tracker,
        )
        seen_trackers: dict = {}
        seen_run: dict = {}

        def recording_trackers(*args, **kwargs):
            seen_trackers[args[0]] = kwargs.get("rest_budget")
            return ({"acme/app": entry}, None)

        def spy_run_pass(*args, **kwargs):
            seen_run.update(kwargs)
            return 0

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(trackers, "production_trackers", side_effect=recording_trackers),
            mock.patch.object(drive, "run_pass", side_effect=spy_run_pass),
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, drive_verb=None))
        self.assertEqual(code, 0)
        # The pass allowance is divided between the active projects
        # only: the idle red project lends its share, so blue's slice
        # is the whole allowance, and the pass takes the slices, the
        # order and the starvation path instead of one shared budget.
        budget = seen_trackers.get(self.ops)
        self.assertIsNone(seen_trackers.get(red_ops))
        self.assertIsInstance(budget, trackers.RestBudget)
        assert isinstance(budget, trackers.RestBudget)
        self.assertEqual(budget.max_calls, 300)
        self.assertEqual(budget.project, "blue")
        budgets = seen_run.get("project_budgets")
        self.assertIsNotNone(budgets)
        assert isinstance(budgets, dict)
        self.assertEqual(set(budgets), {"blue"})
        self.assertIs(budgets["blue"], budget)
        self.assertIsNone(seen_run.get("rest_budget"))
        self.assertEqual(seen_run.get("project_order"), ["blue", "red"])
        self.assertEqual(seen_run.get("read_starvation_path"), drive.read_starvation_path())

    def test_non_plan_with_hub_url_but_no_host_id_is_a_usage_error(self):
        with open(os.path.join(self.config, "config.toml"), "w", encoding="utf-8") as handle:
            handle.write('[hub]\nurl = "http://host-1:8000"\n')

        class BombClient:
            def __init__(self, *args, **kwargs):
                raise AssertionError("no client without a host id")

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(drivehub.hubmod, "HubClient", BombClient),
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, drive_verb=None))
        self.assertEqual(code, 4)
        self.assertIn("host_id", err.getvalue())


class CmdDriveHardGateTest(unittest.TestCase):
    """The `cmd_drive` hard-pause gate stands before the store opens. Fakes only.

    The hard file lives in the temporary state dir; `board.open_store`
    is a bomb, so any open (even a read) fails the test. One held
    test pins the exit code and the single line; a path-error and an
    unreadable-file test pin the two failure branches to exit 4.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-hard-gate-")
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.config = os.path.join(self.tmp.name, "config")
        os.makedirs(os.path.join(self.config, "projects.d"))
        env = {"KORAPY_STATE": self.state, "KORAPY_CONFIG": self.config}
        self._env_patch = mock.patch.dict(os.environ, env)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def run_drive(self, **over):
        args = argparse.Namespace(plan=False, drive_verb=None)
        for key, value in over.items():
            setattr(args, key, value)
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(
                board,
                "open_store",
                side_effect=AssertionError("hard pause must not open the store"),
            ) as opened,
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(args)
        return code, out.getvalue(), err.getvalue(), opened

    def test_hard_pause_stops_before_the_store_opens(self):
        from korapy import drivestate

        hard_path = drivestate.hard_pause_path()
        os.makedirs(os.path.dirname(hard_path), exist_ok=True)
        with open(hard_path, "w", encoding="utf-8") as handle:
            handle.write("protect the budget\n")
        for plan in (False, True):
            code, logged, errors, opened = self.run_drive(plan=plan)
            self.assertEqual(code, 0)
            self.assertEqual(
                errors.strip().splitlines(), ["korapy drive: hard paused: protect the budget"]
            )
            self.assertEqual(logged, "")
            opened.assert_not_called()

    def test_hard_pause_path_error_is_a_usage_error(self):
        from korapy import drivestate

        problem = paths.PathError("state dir misconfigured")
        with mock.patch.object(drivestate, "hard_pause_path", side_effect=problem):
            code, logged, errors, opened = self.run_drive()
        self.assertEqual(code, 4)
        self.assertIn("korapy drive: state dir misconfigured", errors)
        self.assertEqual(logged, "")
        opened.assert_not_called()

    def test_unreadable_hard_pause_is_a_usage_error(self):
        from korapy import drivestate

        hard_path = drivestate.hard_pause_path()
        os.makedirs(hard_path, exist_ok=True)
        code, logged, errors, opened = self.run_drive()
        self.assertEqual(code, 4)
        self.assertIn("korapy drive: cannot read the hard pause file", errors)
        self.assertEqual(logged, "")
        opened.assert_not_called()


class HubVersionMappingTest(unittest.TestCase):
    def test_a_newer_hub_major_on_the_claim_path_is_a_config_error(self):
        class OldHost(FakeHub):
            def propose(self, repo, number, agent):
                raise hub.HubVersionError(
                    f"hub speaks api {hub.HUB_API + 1}, this host speaks api {hub.HUB_API}:"
                    " upgrade the hub and the hosts in lockstep"
                )

        mode = drivehub.HubMode(OldHost(), HOST)
        with self.assertRaises(drive.HubConfigError) as caught:
            mode.propose("app", 7, "drive-aaa")
        self.assertIn(str(hub.HUB_API + 1), str(caught.exception))
        self.assertIn(str(hub.HUB_API), str(caught.exception))


class InPassForgePriorityTest(unittest.TestCase):
    """The pass's own forge merges on the agent share.

    A rate-limited merge is left for the next pass, but a merely busy
    loop share must not stop it: the in-pass runner spends the reserve
    the loop's own reads stop at. Pinned end to end: one in-pass call
    into a recording bucket asserts ``AGENT_PRIORITY`` reaches
    ``acquire``.
    """

    def test_in_pass_run_draws_the_agent_share(self):
        from korapy.github import gh

        priorities = []

        class RecordingPacer:
            def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
                priorities.append(priority)

            def cooldown(self, seconds):
                return None

        out = drivehub.in_pass_gh_run(
            ["api", "repos/acme/app/merges"],
            run=lambda args, **kwargs: "{}",
            pacer=RecordingPacer(),
        )
        self.assertEqual(out, "{}")
        self.assertEqual(priorities, [gh.AGENT_PRIORITY])

    def test_in_pass_run_tags_drive_merge(self):
        from unittest import mock

        from korapy.github import gh

        seen = {}
        with mock.patch.object(
            drivehub,
            "paced_run_with_reset_wait",
            side_effect=lambda args, **kwargs: seen.update(kwargs) or "{}",
        ):
            out = drivehub.in_pass_gh_run(
                ["api", "repos/acme/app/merges"],
                run=lambda args, **kwargs: "{}",
                pacer=mock.Mock(),
            )
        self.assertEqual(out, "{}")
        self.assertEqual(seen.get("caller"), "drive-merge")
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)
        self.assertEqual(seen.get("budget_s"), drivehub.DRIVE_MERGE_BUDGET_S)

    def test_in_pass_run_threads_a_caller_override(self):
        from unittest import mock

        seen = {}
        with mock.patch.object(
            drivehub,
            "paced_run_with_reset_wait",
            side_effect=lambda args, **kwargs: seen.update(kwargs) or "{}",
        ):
            out = drivehub.in_pass_gh_run(
                ["api", "repos/acme/app/issues/12"],
                caller="drive",
                run=lambda args, **kwargs: "{}",
                pacer=mock.Mock(),
            )
        self.assertEqual(out, "{}")
        self.assertEqual(seen.get("caller"), "drive")

    def test_in_pass_run_forwards_extra_keywords(self):
        from unittest import mock

        seen = {}
        with mock.patch.object(
            drivehub,
            "paced_run_with_reset_wait",
            side_effect=lambda args, **kwargs: seen.update(kwargs) or "{}",
        ):
            out = drivehub.in_pass_gh_run(
                ["api", "repos/acme/app/merges"],
                run=lambda args, **kwargs: "{}",
                pacer=mock.Mock(),
                timeout=7,
            )
        self.assertEqual(out, "{}")
        self.assertEqual(seen.get("timeout"), 7)
        self.assertEqual(seen.get("budget_s"), drivehub.DRIVE_MERGE_BUDGET_S)

    def test_in_pass_run_honors_a_budget_override(self):
        from unittest import mock

        seen = {}
        with mock.patch.object(
            drivehub,
            "paced_run_with_reset_wait",
            side_effect=lambda args, **kwargs: seen.update(kwargs) or "{}",
        ):
            out = drivehub.in_pass_gh_run(
                ["api", "repos/acme/app/merges"],
                run=lambda args, **kwargs: "{}",
                pacer=mock.Mock(),
                budget_s=30,
            )
        self.assertEqual(out, "{}")
        self.assertEqual(seen.get("budget_s"), 30)

    def test_in_pass_forge_http_run_forwards_keywords(self):
        from unittest import mock

        from korapy.github import gh, transport as ghtransport

        seen = {}
        carried = lambda args, **kwargs: "{}"  # noqa: E731 - one-line test fake
        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            forge = drivehub.in_pass_forge(carried=carried)
        with mock.patch.object(
            drivehub,
            "in_pass_gh_run",
            side_effect=lambda args, **kwargs: seen.update(kwargs) or "{}",
        ):
            forge._run(["api", "repos/acme/app"], priority=gh.AGENT_PRIORITY)
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)


class InPassForgeBranchCacheTest(unittest.TestCase):
    """`in_pass_forge` keeps no branch-name cache on the forge."""

    def test_builds_a_forge_with_no_branch_name_cache(self):
        from korapy.github import forge as ghforge

        forged = drivehub.in_pass_forge(resolved={"github.transport": "gh"})
        self.assertIsInstance(forged, ghforge.GithubForge)
        self.assertFalse(hasattr(forged, "_branch_cache"))


class DriveReclaimVerbTest(unittest.TestCase):
    """`korapy drive reclaim`: the loop's bounded sweep on demand. Fakes only."""

    IMAGE_ID = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    OPS_TOML = (
        "[hygiene.acme-builds]\n"
        'repo = "acme"\nkind = "dir"\nbase = "cache"\n'
        'path = "builds"\nselector = "worktree"\n'
        'owner = "worktree"\ntemplate = "build-{worktree}"\n'
        "[hygiene.acme-dev]\n"
        'repo = "acme"\nkind = "image"\n'
        'prefix = "acme-dev"\nselector = "unreferenced"\nolder_than_days = 3\n'
        'tag_script = "bin/acme-tags"\n'
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-drive-reclaim-")
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "cache")
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.cache)
        os.makedirs(self.state)

    def write_ops(self):
        ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(self.OPS_TOML)
        return ops

    def old_build_dir(self):
        import time

        target = os.path.join(self.cache, "builds", "build-1102-slug")
        os.makedirs(target)
        with open(os.path.join(target, "out.bin"), "wb") as handle:
            handle.write(b"z" * 128)
        old = time.time() - 9 * 3600
        for root, _dirs, files in os.walk(target):
            for name in files:
                os.utime(os.path.join(root, name), (old, old))
            os.utime(root, (old, old))
        return target

    def run_reclaim(self, ops, entries, images, args):
        # `tests.test_disk` poisons `diskcli.production_remove` at import
        # for the whole suite, so the verb test injects its own
        # deleting remover over the temp dirs, the same way the
        # `disk --apply` tests do.
        def fake_make_remove(roots):
            def remove(path):
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)

            return remove

        rmi = []
        with mock.patch.dict(os.environ, {"KORAPY_STATE": self.state, "KORAPY_CACHE": self.cache}):
            with mock.patch.object(drivehub.diskcli, "production_remove", fake_make_remove):
                with mock.patch.object(
                    drivehub.settings,
                    "load",
                    return_value={
                        "git.worktrees": ".worktrees/",
                        "reclaim.max_paths": 25,
                    },
                ):
                    with mock.patch.object(
                        drivehub.projects,
                        "load_all",
                        return_value=[argparse.Namespace(name="acme", root=ops)],
                    ):
                        with mock.patch.object(
                            drivehub.drive,
                            "production_registry_entries",
                            return_value=entries,
                        ):
                            with mock.patch.object(
                                drivehub.diskcli, "production_live", return_value=set()
                            ):
                                with mock.patch.object(
                                    drivehub.gc,
                                    "git",
                                    side_effect=AssertionError("no git spawn"),
                                ):
                                    with mock.patch.object(
                                        drivehub.diskcli,
                                        "production_list_images",
                                        return_value=list(images),
                                    ):
                                        with mock.patch.object(
                                            drivehub.diskcli,
                                            "production_list_containers",
                                            return_value=[],
                                        ):
                                            with mock.patch.object(
                                                drivehub.diskcli,
                                                "production_remove_image",
                                                rmi.append,
                                            ):
                                                with mock.patch.object(
                                                    drivehub.diskcli,
                                                    "production_live_tags",
                                                    return_value=set(),
                                                ):
                                                    out, err = io.StringIO(), io.StringIO()
                                                    with redirect_stdout(out), redirect_stderr(err):
                                                        code = drivehub.cmd_drive(args)
        return code, out.getvalue(), err.getvalue(), rmi

    def test_reclaim_rereads_live_units_and_entries_before_removing(self):
        target = self.old_build_dir()
        with mock.patch.object(
            drivehub.drive, "manual_reclaim", return_value=drivehub.drive.OK
        ) as manual:
            self.run_reclaim(
                self.write_ops(),
                ["entry"],
                [],
                argparse.Namespace(drive_verb="reclaim", plan=False, json=False, max_paths=None),
            )
        passed = manual.call_args.kwargs
        self.assertEqual(passed["entries_fn"](), ["entry"])
        self.assertEqual(passed["live_fn"](), set())
        self.assertTrue(os.path.exists(target))

    def test_reclaim_sweeps_dirs_and_images_then_stamps(self):
        import time

        from korapy import hygiene
        from tests.test_drive import finished_entry

        target = self.old_build_dir()
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=self.IMAGE_ID,
                created=time.time() - 8 * 24 * 3600,
                size=2_000_000_000,
            )
        ]
        code, out, err, rmi = self.run_reclaim(
            self.write_ops(),
            [finished_entry("acme", 1102)],
            images,
            argparse.Namespace(drive_verb="reclaim", plan=False, json=False, max_paths=None),
        )
        self.assertEqual(code, drive.OK)
        self.assertFalse(os.path.exists(target))
        self.assertEqual(rmi, [self.IMAGE_ID])
        self.assertIn(target, out)
        self.assertIn(self.IMAGE_ID, out)
        self.assertEqual(err, "")
        stamp = os.path.join(self.state, "drive-reclaim.json")
        with open(stamp, encoding="utf-8") as handle:
            doc = json.load(handle)
        self.assertGreater(doc["last_sweep"], time.time() - 60)

    def test_reclaim_max_paths_override_bounds_the_sweep(self):
        import time

        from korapy import hygiene
        from tests.test_drive import finished_entry

        target = self.old_build_dir()
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=self.IMAGE_ID,
                created=time.time() - 8 * 24 * 3600,
                size=2_000_000_000,
            )
        ]
        code, _out, _err, rmi = self.run_reclaim(
            self.write_ops(),
            [finished_entry("acme", 1102)],
            images,
            argparse.Namespace(drive_verb="reclaim", plan=False, json=False, max_paths=1),
        )
        self.assertEqual(code, drive.OK)
        self.assertEqual(rmi, [])
        self.assertFalse(os.path.exists(target))

    def test_reclaim_json_output_parses(self):
        from tests.test_drive import finished_entry

        code, out, _err, _rmi = self.run_reclaim(
            self.write_ops(),
            [finished_entry("acme", 1102)],
            [],
            argparse.Namespace(drive_verb="reclaim", plan=False, json=True, max_paths=None),
        )
        self.assertEqual(code, drive.OK)
        doc = json.loads(out)
        self.assertTrue(doc["swept"])
        self.assertIsInstance(doc["removed"], list)
        self.assertIsInstance(doc["notes"], list)

    def test_reclaim_with_plan_is_refused(self):
        code, _out, _err, _rmi = self.run_reclaim(
            self.write_ops(),
            [],
            [],
            argparse.Namespace(drive_verb="reclaim", plan=True, json=False, max_paths=None),
        )
        self.assertEqual(code, drive.USAGE)

    def test_parser_wires_the_reclaim_verb(self):
        from korapy import cli

        args = cli.build_parser().parse_args(["drive", "reclaim", "--max-paths", "5"])
        self.assertEqual(args.drive_verb, "reclaim")
        self.assertEqual(args.max_paths, 5)
        self.assertIs(args.func, drivehub.cmd_drive)
        args = cli.build_parser().parse_args(["drive", "reclaim"])
        self.assertIsNone(args.max_paths)
        self.assertFalse(args.json)


if __name__ == "__main__":
    unittest.main()
