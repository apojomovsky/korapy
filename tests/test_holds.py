"""Ticket 848: the holds snapshot section.

Pure-builder tests for `dashboard.holds`, the build wiring in
`snapshot.build`, and the contract over
`docs/assets/dashboard-fixture.json`. Offline: every source is canned,
the contract serves the fixture on loopback. No `gh`, no live host.
"""

import copy
import json
import unittest
from pathlib import Path

from korapy import dashboard, snapshot
from tests.test_serve import DRIVE, ServeCase, healthy_doc
from tests.test_snapshot import T0, config, doc_limits, doc_pressure, entry, quota_view, usage, view

LOOP_UNKNOWN = {
    "paused": "unknown",
    "frozen": "unknown",
    "reason": "unknown",
    "since": "unknown",
    "pause_kind": "unknown",
}


def drive_view(**overrides):
    """A drive section with the holds inputs, paused and unfrozen by default."""
    found: dict = dict(DRIVE)
    found.update(
        {
            "paused": False,
            "pause_reason": None,
            "pause_kind": None,
            "frozen": False,
            "freeze_until": [],
            "freeze_error": None,
        }
    )
    found.update(overrides)
    return found


def holds_view(**overrides):
    """A collected holds view: no freeze, no pause time, no rows, no maps."""
    found = {
        "freeze_created": None,
        "pause_since": None,
        "hold_label": "hold",
        "rows": [],
        "repo_maps": {},
        "project_prefix": {},
    }
    found.update(overrides)
    return found


def project_maps(**projects):
    """Per-project short-to-tracker maps, as `production_repo_maps` returns."""
    return dict(projects)


def row(repo, number, labels=(), agent="", external=False):
    """One collected open board row, shaped like `collect_holds_view` shapes it."""
    return {
        "repo": repo,
        "number": number,
        "labels": list(labels),
        "agent": agent,
        "external": external,
    }


class HoldsLoop(unittest.TestCase):
    def test_running_loop_reads_empty(self):
        self.assertEqual(
            dashboard.holds(drive_view(), holds_view()),
            {
                "loop": {
                    "paused": False,
                    "frozen": False,
                    "reason": None,
                    "since": None,
                    "pause_kind": None,
                },
                "tickets": [],
                "area_locks": [],
            },
        )

    def test_paused_loop_names_the_reason_and_the_pause_time(self):
        got = dashboard.holds(
            drive_view(paused=True, pause_reason="paused by operator", pause_kind="soft"),
            holds_view(pause_since=T0 - 60),
        )
        self.assertEqual(
            got["loop"],
            {
                "paused": True,
                "frozen": False,
                "reason": "paused by operator",
                "since": T0 - 60,
                "pause_kind": "soft",
            },
        )
        self.assertEqual(got["tickets"], [])
        self.assertEqual(got["area_locks"], [])

    def test_hard_pause_names_its_kind(self):
        got = dashboard.holds(
            drive_view(paused=True, pause_reason="protect the budget", pause_kind="hard"),
            holds_view(pause_since=T0 - 60),
        )
        self.assertEqual(got["loop"]["pause_kind"], "hard")
        self.assertEqual(got["loop"]["reason"], "protect the budget")

    def test_wrong_typed_pause_kind_reads_unknown(self):
        self.assertEqual(
            dashboard.holds(drive_view(paused=True, pause_kind="stopped"), holds_view())["loop"],
            LOOP_UNKNOWN,
        )

    def test_frozen_loop_reads_the_freeze_time(self):
        got = dashboard.holds(
            drive_view(paused=True, pause_reason="frozen: sweep", frozen=True),
            holds_view(freeze_created=T0 - 3600, pause_since=T0 - 60),
        )
        self.assertEqual(
            got["loop"],
            {
                "paused": True,
                "frozen": True,
                "reason": "frozen: sweep",
                "since": T0 - 3600,
                "pause_kind": None,
            },
        )

    def test_frozen_loop_without_a_freeze_time_falls_back_to_the_pause(self):
        got = dashboard.holds(
            drive_view(paused=True, pause_reason="frozen: sweep", frozen=True),
            holds_view(freeze_created=None, pause_since=T0 - 60),
        )
        self.assertEqual(got["loop"]["since"], T0 - 60)

    def test_missing_drive_reads_an_unknown_loop(self):
        self.assertEqual(dashboard.holds(None, holds_view())["loop"], LOOP_UNKNOWN)
        self.assertEqual(
            dashboard.holds(ValueError("journal unreadable"), holds_view())["loop"], LOOP_UNKNOWN
        )
        self.assertEqual(dashboard.holds({"error": "broken"}, holds_view())["loop"], LOOP_UNKNOWN)

    def test_wrong_typed_drive_flags_read_unknown(self):
        self.assertEqual(
            dashboard.holds(drive_view(paused="yes"), holds_view())["loop"], LOOP_UNKNOWN
        )


class HoldsTickets(unittest.TestCase):
    def test_one_held_ticket_names_its_ref_and_project(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                rows=[row("repo-a", 43, labels=["hold"])],
                repo_maps=project_maps(**{"proj-a": {"repo-a": "repo-a"}}),
            ),
        )
        self.assertEqual(
            got["tickets"],
            [{"ref": "repo-a#43", "project": "proj-a", "by": None, "since": None, "reason": None}],
        )

    def test_short_and_tracker_spellings_join_through_the_maps(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                rows=[row("owner/repo-a", 43, labels=["hold"])],
                repo_maps=project_maps(**{"proj-a": {"repo-a": "owner/repo-a"}}),
            ),
        )
        self.assertEqual(got["tickets"][0]["project"], "proj-a")

    def test_ambiguous_tracker_reads_a_null_project(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                rows=[row("owner/repo-a", 43, labels=["hold"])],
                repo_maps=project_maps(
                    **{"proj-a": {"repo-a": "owner/repo-a"}, "proj-b": {"repo-b": "owner/repo-a"}}
                ),
            ),
        )
        self.assertEqual(got["tickets"][0]["project"], None)

    def test_unheld_rows_stay_unlisted(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(rows=[row("repo-a", 41, labels=[])]),
        )
        self.assertEqual(got["tickets"], [])

    def test_custom_hold_label(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                hold_label="paused",
                rows=[row("repo-a", 41, labels=["hold"]), row("repo-a", 43, labels=["paused"])],
            ),
        )
        self.assertEqual([ticket["ref"] for ticket in got["tickets"]], ["repo-a#43"])

    def test_unmapped_repo_reads_a_null_project(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(rows=[row("repo-x", 7, labels=["hold"])]),
        )
        self.assertEqual(got["tickets"][0]["project"], None)

    def test_flat_maps_name_no_project(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                rows=[row("repo-a", 7, labels=["hold"])],
                repo_maps={"repo-a": "repo-a"},
            ),
        )
        self.assertEqual(got["tickets"][0]["project"], None)

    def test_malformed_rows_are_skipped(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                rows=[
                    {"repo": "repo-a", "number": "43", "labels": ["hold"]},
                    row("repo-a", 44, labels=["hold"]),
                ]
            ),
        )
        self.assertEqual([ticket["ref"] for ticket in got["tickets"]], ["repo-a#44"])

    def test_unreadable_board_reads_unknown_tickets_and_locks(self):
        for missing in (None, ValueError("store unreadable")):
            got = dashboard.holds(drive_view(), missing)
            self.assertEqual(got["tickets"], "unknown")
            self.assertEqual(got["area_locks"], "unknown")
        got = dashboard.holds(drive_view(), holds_view(rows="unknown"))
        self.assertEqual(got["tickets"], "unknown")
        self.assertEqual(got["area_locks"], "unknown")


class HoldsAreaLocks(unittest.TestCase):
    def test_one_claim_held_area_reads_its_holder(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                rows=[row("repo-a", 12, labels=["area:ci"], agent="drive-abc")],
                repo_maps=project_maps(**{"proj-a": {"repo-a": "repo-a"}}),
                project_prefix={"proj-a": "area:"},
            ),
        )
        self.assertEqual(got["area_locks"], [{"area": "ci", "holder": "repo-a#12"}])

    def test_unclaimed_and_prefixless_rows_hold_nothing(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                rows=[
                    row("repo-a", 12, labels=["area:ci"]),
                    row("repo-a", 34, labels=["area:ci"], agent="drive-abc"),
                ],
                repo_maps=project_maps(**{"proj-a": {"repo-a": "repo-a"}}),
                project_prefix={},
            ),
        )
        self.assertEqual(got["area_locks"], [])

    def test_rows_no_project_drives_hold_no_area(self):
        got = dashboard.holds(
            drive_view(),
            holds_view(
                rows=[row("repo-x", 12, labels=["area:ci"], agent="drive-abc")],
                repo_maps={},
                project_prefix={"proj-a": "area:"},
            ),
        )
        self.assertEqual(got["area_locks"], [])


class HoldsBuild(unittest.TestCase):
    def test_build_defaults_to_unknown_holds(self):
        doc = snapshot.build(
            T0,
            "host-1",
            view((entry("a1"), "live")),
            quota_view(),
            config(),
            usage,
            copy.deepcopy(DRIVE),
            resources_view=ValueError("limits unreadable"),
        )
        self.assertEqual(
            doc["holds"],
            {"loop": LOOP_UNKNOWN, "tickets": "unknown", "area_locks": "unknown"},
        )

    def test_build_carries_a_ready_section(self):
        rows = view((entry("a1"), "live"))
        resources = snapshot.resources_section(
            rows,
            "host-1",
            doc_limits(),
            doc_pressure(),
            [],
            lambda *args: None,
            live_by_owner={"proj-a": ["a1"]},
            project_names={"proj-a"},
        )
        doc = snapshot.build(
            T0,
            "host-1",
            rows,
            quota_view(),
            config(),
            usage,
            drive_view(),
            resources_view=resources,
            holds_view=holds_view(),
        )
        self.assertEqual(
            doc["holds"],
            {
                "loop": {
                    "paused": False,
                    "frozen": False,
                    "reason": None,
                    "since": None,
                    "pause_kind": None,
                },
                "tickets": [],
                "area_locks": [],
            },
        )


class HeldAttentionBuild(unittest.TestCase):
    def test_build_lists_held_high_priority_and_long_held_tickets(self):
        rows = view((entry("a1"), "live"))
        doc = snapshot.build(
            T0,
            "host-1",
            rows,
            quota_view(),
            config(),
            usage,
            drive_view(),
            resources_view=ValueError("limits unreadable"),
            holds_view=holds_view(
                hold_max_age_s=14 * 86400,
                rows=[
                    {
                        **row("repo-a", 43, labels=["hold", "priority:high"]),
                        "priority": "high",
                        "tracker_updated_at": T0 - 100,
                    },
                    {
                        **row("repo-a", 44, labels=["hold"]),
                        "priority": "low",
                        "tracker_updated_at": T0 - 21 * 86400,
                    },
                    {
                        **row("repo-a", 45, labels=["hold"]),
                        "priority": "low",
                        "tracker_updated_at": T0 - 100,
                    },
                ],
            ),
        )
        self.assertEqual(
            doc["attention"]["held_attention"],
            [
                {"ref": "repo-a#43", "reason": "priority high"},
                {"ref": "repo-a#44", "reason": "held 21 days"},
            ],
        )

    def test_build_reads_unknown_without_a_holds_reading(self):
        doc = snapshot.build(
            T0,
            "host-1",
            view((entry("a1"), "live")),
            quota_view(),
            config(),
            usage,
            copy.deepcopy(DRIVE),
            resources_view=ValueError("limits unreadable"),
        )
        self.assertEqual(doc["attention"]["held_attention"], "unknown")

    def test_build_reads_unknown_when_the_holds_reading_breaks(self):
        class BrokenView(dict):
            def get(self, key, default=None):
                raise RuntimeError("broken holds")

        doc = snapshot.build(
            T0,
            "host-1",
            view((entry("a1"), "live")),
            quota_view(),
            config(),
            usage,
            drive_view(),
            resources_view=ValueError("limits unreadable"),
            holds_view=BrokenView(holds_view()),
        )
        self.assertEqual(doc["attention"]["held_attention"], "unknown")


class HoldsFixtureContract(ServeCase):
    """The committed fixture carries a holds section the API serves unchanged."""

    @staticmethod
    def fixture():
        root = Path(__file__).resolve().parent.parent
        with open(root / "docs" / "assets" / "dashboard-fixture.json", encoding="utf-8") as handle:
            return json.load(handle)

    def served(self, doc):
        from korapy import serve

        server, _ = self.start_server(serve.fixture_build(self.write_fixture(doc)))
        status, _, body = self.fetch(server, "GET", "/v1/snapshot")
        self.assertEqual(status, 200)
        return json.loads(body)

    @staticmethod
    def write_fixture(doc):
        import tempfile

        tmp = tempfile.NamedTemporaryFile(
            prefix="korapy-holds-fixture-", suffix=".json", delete=False, mode="w"
        )
        json.dump(doc, tmp)
        tmp.close()
        return tmp.name

    def test_fixture_schema_matches_the_snapshot_module(self):
        self.assertEqual(self.fixture()["schema_version"], snapshot.SCHEMA_VERSION)

    def test_fixture_holds_shape(self):
        holds = self.fixture()["holds"]
        self.assertEqual(set(holds), {"loop", "tickets", "area_locks"})
        loop = holds["loop"]
        self.assertIsInstance(loop["paused"], bool)
        self.assertIsInstance(loop["frozen"], bool)
        self.assertTrue(loop["reason"] is None or isinstance(loop["reason"], str))
        self.assertTrue(loop["since"] is None or isinstance(loop["since"], (int, float)))
        self.assertTrue(holds["tickets"])
        for ticket in holds["tickets"]:
            self.assertEqual(
                set(ticket), {"ref", "project", "by", "since", "reason"}, ticket.get("ref")
            )
            self.assertIsInstance(ticket["ref"], str)
        self.assertTrue(holds["area_locks"])
        for lock in holds["area_locks"]:
            self.assertEqual(set(lock), {"area", "holder"})
            self.assertIsInstance(lock["area"], str)
            self.assertIsInstance(lock["holder"], str)

    def test_served_snapshot_carries_the_fixture_holds(self):
        self.assertEqual(self.served(self.fixture())["holds"], self.fixture()["holds"])

    def test_healthy_doc_contract(self):
        holds = self.served(healthy_doc())["holds"]
        self.assertEqual(set(holds), {"loop", "tickets", "area_locks"})


if __name__ == "__main__":
    unittest.main()
