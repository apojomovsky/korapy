"""Per-area limits with priority drain.

The area lock lets one worker run per `area:` label. A limit per area
replaces the single lane: `drive.area_cap` (default 1) with per-area
overrides in `drive.area_caps`, and while a higher-priority ticket
waits on a full area no lower-priority ticket starts in that area.

Tests use plain TicketRows and board fixtures. No tracker, no network,
no subprocess, no real state or config dir.
"""

import io
import os
import tempfile
import unittest
from korapy import admission, drive, eligibility, settings
from tests.test_area_locks import (
    FakeLauncher,
    area_project,
    board_item,
    gate_candidate,
    gated_start,
    row,
)
from tests.test_drive import policy_source, stored
from tests.test_tracker import FakeTracker


def gate_with_limits(candidate, holders=(), **fields):
    values = {
        "read_labels": lambda kind, repo, number: [],
        "hold_label": "hold",
        "live": frozenset(),
        "limits": admission.Limits(total=4),
        "quota_source": drive.QuotaSource(chains={}, stale_after=10**12),
        "ledger": {},
        "now": 2000.0,
        "area_rows": list(holders),
        "area_prefix": "area:",
        "area_hold_until_merged": True,
        "area_fail_open": False,
        "area_cap": 1,
        "area_caps": {},
    }
    values.update(fields)
    return drive.gate(candidate, **values)


class AreaCapSettingsTest(unittest.TestCase):
    def test_cap_defaults_to_one(self):
        self.assertEqual(settings.REGISTRY["drive.area_cap"].default, 1)

    def test_caps_default_to_empty(self):
        self.assertEqual(settings.REGISTRY["drive.area_caps"].default, {})

    def test_a_project_setting_neither_reads_the_defaults(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-defaults-"))
        project = area_project(tmp)
        configs, errors = drive.area_configs_for([project])
        self.assertEqual(configs, {"blue": ("area:", True, False, 1, {})})
        self.assertEqual(errors, {})


class AreaCapsLayerTest(unittest.TestCase):
    def test_a_table_value_resolves_as_one_setting(self):
        resolved = settings.resolve(
            host={},
            project={"drive": {"area_caps": {"area:ci": 2}}},
            env={},
        )
        self.assertEqual(resolved["drive.area_caps"], {"area:ci": 2})

    def test_an_empty_table_reads_as_no_overrides(self):
        resolved = settings.resolve(host={}, project={"drive": {"area_caps": {}}}, env={})
        self.assertEqual(resolved["drive.area_caps"], {})

    def test_a_zero_cap_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve(host={}, project={"drive": {"area_caps": {"area:ci": 0}}}, env={})

    def test_a_bool_cap_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve(host={}, project={"drive": {"area_caps": {"area:ci": True}}}, env={})

    def test_a_non_integer_cap_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve(host={}, project={"drive": {"area_caps": {"area:ci": "2"}}}, env={})

    def test_a_zero_default_cap_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve(host={}, project={"drive": {"area_cap": 0}}, env={})

    def test_an_empty_key_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve(host={}, project={"drive": {"area_caps": {"": 2}}}, env={})


class AreaLimitTest(unittest.TestCase):
    def test_no_override_reads_the_default(self):
        self.assertEqual(
            eligibility.area_limit(("ci",), cap=2, caps={}, prefix="area:"),
            2,
        )

    def test_an_exact_override_wins(self):
        self.assertEqual(
            eligibility.area_limit(("ci",), cap=2, caps={"area:ci": 1}, prefix="area:"),
            1,
        )

    def test_a_parent_override_covers_a_child_area(self):
        self.assertEqual(
            eligibility.area_limit(("ci", "suite"), cap=2, caps={"area:ci": 1}, prefix="area:"),
            1,
        )

    def test_a_child_override_beats_a_parent_override(self):
        self.assertEqual(
            eligibility.area_limit(
                ("ci", "suite"),
                cap=3,
                caps={"area:ci": 1, "area:ci:suite": 2},
                prefix="area:",
            ),
            2,
        )

    def test_a_sibling_override_does_not_apply(self):
        self.assertEqual(
            eligibility.area_limit(
                ("ci", "lint"), cap=2, caps={"area:ci:suite": 1}, prefix="area:"
            ),
            2,
        )

    def test_an_empty_prefix_disables_every_limit(self):
        self.assertEqual(
            eligibility.area_limit(("ci",), cap=2, caps={"area:ci": 1}, prefix=""),
            2,
        )


class AreaRefusalLimitTest(unittest.TestCase):
    def test_a_second_ticket_starts_under_a_limit_of_two(self):
        candidate = gate_candidate()
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        self.assertIsNone(
            drive.area_refusal(
                candidate.row,
                [holder],
                prefix="area:",
                hold_until_merged=True,
                area_cap=2,
                area_caps={},
            )
        )

    def test_a_third_ticket_refuses_naming_the_limit(self):
        candidate = gate_candidate()
        holders = [
            row(number=34, labels=["area:ci"], agent="drive-abc"),
            row(number=35, labels=["area:ci"], agent="drive-def"),
        ]
        self.assertEqual(
            drive.area_refusal(
                candidate.row,
                holders,
                prefix="area:",
                hold_until_merged=True,
                area_cap=2,
            ),
            "app#12: area `ci` at limit 2 (held by app#34, app#35), start refused",
        )

    def test_the_limit_counts_pull_held_tickets_too(self):
        candidate = gate_candidate()
        holders = [
            row(number=34, labels=["area:ci"], agent="drive-abc"),
            row(
                number=35,
                labels=["area:ci"],
                pulls=(eligibility.LinkedPull(number=56, state="open"),),
            ),
        ]
        self.assertEqual(
            drive.area_refusal(
                candidate.row,
                holders,
                prefix="area:",
                hold_until_merged=True,
                area_cap=2,
            ),
            "app#12: area `ci` at limit 2 (held by app#34, app#35), start refused",
        )

    def test_an_override_of_one_holds_its_area_at_one(self):
        candidate = gate_candidate()
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        self.assertEqual(
            drive.area_refusal(
                candidate.row,
                [holder],
                prefix="area:",
                hold_until_merged=True,
                area_cap=2,
                area_caps={"area:ci": 1},
            ),
            "app#12: area `ci` held by app#34 (agent `drive-abc`), start refused",
        )

    def test_an_override_for_another_area_leaves_this_one_at_the_default(self):
        candidate = gate_candidate()
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        self.assertIsNone(
            drive.area_refusal(
                candidate.row,
                [holder],
                prefix="area:",
                hold_until_merged=True,
                area_cap=2,
                area_caps={"area:docs": 1},
            )
        )

    def test_a_child_area_inherits_its_parent_override(self):
        candidate = gate_candidate(row_=row(number=12, labels=["area:ci:suite"]))
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        gated = gate_with_limits(candidate, [holder], area_cap=2, area_caps={"area:ci": 1})
        self.assertEqual((gated.verdict, gated.code), ("skip", "area"))
        self.assertEqual(
            gated.reason,
            "app#12: area `ci:suite` held by app#34 (agent `drive-abc`), start refused",
        )

    def test_a_limit_of_two_starts_the_second_ticket_in_the_gate(self):
        candidate = gate_candidate()
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        gated = gate_with_limits(candidate, [holder], area_cap=2)
        self.assertEqual((gated.verdict, gated.code), ("start", ""))

    def test_a_limit_of_two_refuses_the_third_ticket_in_the_gate(self):
        candidate = gate_candidate()
        holders = [
            row(number=34, labels=["area:ci"], agent="drive-abc"),
            row(number=35, labels=["area:ci"], agent="drive-def"),
        ]
        gated = gate_with_limits(candidate, holders, area_cap=2)
        self.assertEqual((gated.verdict, gated.code), ("skip", "area"))
        self.assertEqual(
            gated.reason,
            "app#12: area `ci` at limit 2 (held by app#34, app#35), start refused",
        )

    def test_the_default_settings_keep_the_single_lane_wording(self):
        candidate = gate_candidate()
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        gated = gate_with_limits(candidate, [holder])
        self.assertEqual((gated.verdict, gated.code), ("skip", "area"))
        self.assertEqual(
            gated.reason,
            "app#12: area `ci` held by app#34 (agent `drive-abc`), start refused",
        )

    def test_a_multi_area_candidate_refuses_on_its_full_area(self):
        candidate = gate_candidate(row_=row(number=12, labels=["area:ci", "area:docs"]))
        holders = [
            row(number=34, labels=["area:ci"], agent="drive-abc"),
            row(number=35, labels=["area:ci"], agent="drive-def"),
            row(number=36, labels=["area:docs"], agent="drive-ghi"),
        ]
        self.assertEqual(
            drive.area_refusal(
                candidate.row,
                holders,
                prefix="area:",
                hold_until_merged=True,
                area_cap=2,
            ),
            "app#12: area `ci` at limit 2 (held by app#34, app#35), start refused",
        )

    def test_a_multi_area_candidate_passes_when_every_area_has_room(self):
        candidate = gate_candidate(row_=row(number=12, labels=["area:ci", "area:docs"]))
        holders = [
            row(number=34, labels=["area:ci"], agent="drive-abc"),
            row(number=36, labels=["area:docs"], agent="drive-ghi"),
        ]
        gated = gate_with_limits(candidate, holders, area_cap=2)
        self.assertEqual((gated.verdict, gated.code), ("start", ""))

    def test_a_multi_area_candidate_drains_behind_a_waiter_in_either_area(self):
        candidate = row(number=13, labels=["area:ci", "area:docs"], priority="low")
        waiter_areas = eligibility.area_paths(["area:docs"], prefix="area:")
        hit = eligibility.drain_block(
            eligibility.area_paths(["area:ci", "area:docs"], prefix="area:"),
            candidate.priority,
            [(waiter_areas, "high", "app#12")],
        )
        self.assertEqual(hit, ("docs", "app#12", "high"))


class DrainBlockTest(unittest.TestCase):
    def waiter(self, number, priority, labels=("area:ci",)):
        areas = eligibility.area_paths(list(labels), prefix="area:")
        return (areas, priority, f"app#{number}")

    def test_a_higher_waiter_blocks_a_lower_candidate(self):
        candidate = row(number=13, labels=["area:ci"], priority="low")
        hit = eligibility.drain_block(
            eligibility.area_paths(["area:ci"], prefix="area:"),
            candidate.priority,
            [self.waiter(12, "high")],
        )
        self.assertEqual(hit, ("ci", "app#12", "high"))

    def test_an_equal_priority_waiter_does_not_block(self):
        candidate = row(number=13, labels=["area:ci"], priority="low")
        self.assertIsNone(
            eligibility.drain_block(
                eligibility.area_paths(["area:ci"], prefix="area:"),
                candidate.priority,
                [self.waiter(12, "low")],
            )
        )

    def test_a_lower_waiter_does_not_block_a_higher_candidate(self):
        candidate = row(number=13, labels=["area:ci"], priority="high")
        self.assertIsNone(
            eligibility.drain_block(
                eligibility.area_paths(["area:ci"], prefix="area:"),
                candidate.priority,
                [self.waiter(12, "low")],
            )
        )

    def test_a_waiter_in_another_area_does_not_block(self):
        candidate = row(number=13, labels=["area:docs"], priority="low")
        self.assertIsNone(
            eligibility.drain_block(
                eligibility.area_paths(["area:docs"], prefix="area:"),
                candidate.priority,
                [self.waiter(12, "high")],
            )
        )

    def test_a_waiter_in_a_parent_area_blocks_its_child(self):
        candidate = row(number=13, labels=["area:ci:suite"], priority="low")
        hit = eligibility.drain_block(
            eligibility.area_paths(["area:ci:suite"], prefix="area:"),
            candidate.priority,
            [self.waiter(12, "high", labels=("area:ci",))],
        )
        self.assertEqual(hit, ("ci:suite", "app#12", "high"))

    def test_sibling_areas_drain_independently(self):
        candidate = row(number=13, labels=["area:ci:lint"], priority="low")
        self.assertIsNone(
            eligibility.drain_block(
                eligibility.area_paths(["area:ci:lint"], prefix="area:"),
                candidate.priority,
                [self.waiter(12, "high", labels=("area:ci:suite",))],
            )
        )

    def test_an_urgent_waiter_never_drains(self):
        candidate = row(number=13, labels=["area:ci"], priority="low")
        self.assertIsNone(
            eligibility.drain_block(
                eligibility.area_paths(["area:ci"], prefix="area:"),
                candidate.priority,
                [self.waiter(12, "urgent")],
            )
        )

    def test_an_urgent_candidate_never_drains(self):
        candidate = row(number=13, labels=["area:ci"], priority="urgent")
        self.assertIsNone(
            eligibility.drain_block(
                eligibility.area_paths(["area:ci"], prefix="area:"),
                candidate.priority,
                [self.waiter(12, "high")],
            )
        )

    def test_the_highest_waiter_wins(self):
        candidate = row(number=13, labels=["area:ci"], priority="low")
        hit = eligibility.drain_block(
            eligibility.area_paths(["area:ci"], prefix="area:"),
            candidate.priority,
            [self.waiter(14, "normal"), self.waiter(12, "high")],
        )
        self.assertEqual(hit, ("ci", "app#12", "high"))

    def test_an_untagged_candidate_drains_behind_a_low_waiter(self):
        candidate = row(number=13, labels=["area:ci"], priority="")
        hit = eligibility.drain_block(
            eligibility.area_paths(["area:ci"], prefix="area:"),
            candidate.priority,
            [self.waiter(12, "low")],
        )
        self.assertEqual(hit, ("ci", "app#12", "low"))

    def test_a_backlog_waiter_drains_an_untagged_candidate(self):
        candidate = row(number=13, labels=["area:ci"], priority="")
        hit = eligibility.drain_block(
            eligibility.area_paths(["area:ci"], prefix="area:"),
            candidate.priority,
            [self.waiter(12, "backlog")],
        )
        self.assertEqual(hit, ("ci", "app#12", "backlog"))

    def test_a_backlog_candidate_drains_behind_a_low_waiter(self):
        candidate = row(number=13, labels=["area:ci"], priority="backlog")
        hit = eligibility.drain_block(
            eligibility.area_paths(["area:ci"], prefix="area:"),
            candidate.priority,
            [self.waiter(12, "low")],
        )
        self.assertEqual(hit, ("ci", "app#12", "low"))

    def test_an_untagged_waiter_drains_nothing(self):
        candidate = row(number=13, labels=["area:ci"], priority="low")
        self.assertIsNone(
            eligibility.drain_block(
                eligibility.area_paths(["area:ci"], prefix="area:"),
                candidate.priority,
                [self.waiter(12, "")],
            )
        )


def gate_all(items, project, wants, area_configs, driven_repos=("app",)):
    out = io.StringIO()
    policy_path = project.eligibility.rsplit(":", 1)[0]
    with open(policy_path, "w", encoding="utf-8") as handle:
        handle.write(policy_source(wants))
    claims_by_key = {
        (item.repo, item.number): 1000.0 for item in items if getattr(item, "agent", "")
    }
    gated, problems, _, _, _, _, _ = drive._gate_all(
        items,
        [project],
        out,
        now=2000.0,
        live_set=frozenset(),
        limits=admission.Limits(total=4),
        quota_for={"blue": drive.QuotaSource(chains={}, stale_after=10**12)},
        pool=None,
        ledger_data={},
        read_labels=lambda kind, repo, number: [],
        hold_label="hold",
        index_for=drive.pulls_index_for(lambda repo: FakeTracker()),
        pulls_max_calls=20,
        claims_by_key=claims_by_key,
        driven={"blue": frozenset(driven_repos)},
        area_configs=area_configs,
    )
    assert problems == [], problems
    return [entry for entry in gated if entry.project == "blue"]


class DrainPassTest(unittest.TestCase):
    def test_a_high_waiter_drains_a_low_ticket_while_another_area_starts(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-drain-"))
        project = area_project(tmp)
        items = [
            board_item("app", 10, labels=["area:ci"], agent="drive-aaa", priority="normal"),
            board_item("app", 11, labels=["area:ci"], agent="drive-bbb", priority="normal"),
            board_item("app", 12, labels=["area:ci"], priority="high"),
            board_item("app", 13, labels=["area:ci"], priority="low"),
            board_item("app", 14, labels=["area:docs"], priority="low"),
        ]
        gated = gate_all(
            items,
            project,
            [("app", 12, "start"), ("app", 13, "start"), ("app", 14, "start")],
            {"blue": ("area:", True, False, 2, {})},
        )
        by_number = {entry.number: entry for entry in gated}
        self.assertEqual(
            (by_number[12].verdict, by_number[12].code),
            ("skip", "area"),
        )
        self.assertEqual(
            by_number[12].reason,
            "app#12: area `ci` at limit 2 (held by app#10, app#11), start refused",
        )
        self.assertEqual(
            (by_number[13].verdict, by_number[13].code),
            ("skip", "area"),
        )
        self.assertEqual(
            by_number[13].reason,
            "app#13: area `ci` drains to app#12 (priority `high` waiting), start refused",
        )
        self.assertEqual(by_number[14].verdict, "start")
        self.assertEqual(by_number[14].reason, "app#14: unclaimed, fresh start")

    def test_an_override_of_one_holds_its_area_at_one_in_the_pass(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-override-"))
        project = area_project(tmp)
        items = [
            board_item("app", 10, labels=["area:ci"], agent="drive-aaa", priority="high"),
            board_item("app", 12, labels=["area:ci"], priority="high"),
            board_item("app", 15, labels=["area:docs"], agent="drive-ccc", priority="high"),
            board_item("app", 14, labels=["area:docs"], priority="high"),
        ]
        gated = gate_all(
            items,
            project,
            [("app", 12, "start"), ("app", 14, "start")],
            {"blue": ("area:", True, False, 2, {"area:ci": 1})},
        )
        by_number = {entry.number: entry for entry in gated}
        self.assertEqual(
            (by_number[12].verdict, by_number[12].code),
            ("skip", "area"),
        )
        self.assertEqual(
            by_number[12].reason,
            "app#12: area `ci` held by app#10 (agent `drive-aaa`), start refused",
        )
        self.assertEqual(by_number[14].verdict, "start")

    def test_a_blocked_ticket_keeps_its_reason_behind_a_waiter(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-blocked-"))
        project = area_project(tmp)
        items = [
            board_item("app", 10, labels=["area:ci"], agent="drive-aaa", priority="normal"),
            board_item("app", 11, labels=["area:ci"], agent="drive-bbb", priority="normal"),
            board_item("app", 12, labels=["area:ci"], priority="high"),
            board_item(
                "app",
                13,
                labels=["area:ci"],
                priority="low",
                extra={"blocked_by": ["app#99"]},
            ),
            board_item("app", 99, labels=["ready"], priority="low"),
        ]
        gated = gate_all(
            items,
            project,
            [("app", 12, "start"), ("app", 13, "start")],
            {"blue": ("area:", True, False, 2, {})},
        )
        by_number = {entry.number: entry for entry in gated}
        self.assertEqual((by_number[13].verdict, by_number[13].code), ("skip", "blocked"))
        self.assertIn("blocked by", by_number[13].reason)
        self.assertNotIn("drains to", by_number[13].reason)

    def test_a_limit_of_two_starts_two_candidates_at_the_gate(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-two-"))
        project = area_project(tmp)
        items = [
            board_item("app", 10, labels=["area:ci"], agent="drive-aaa", priority="high"),
            board_item("app", 12, labels=["area:ci"], priority="high"),
            board_item("app", 13, labels=["area:ci"], priority="high"),
        ]
        gated = gate_all(
            items,
            project,
            [("app", 12, "start"), ("app", 13, "start")],
            {"blue": ("area:", True, False, 2, {})},
        )
        by_number = {entry.number: entry for entry in gated}
        self.assertEqual(by_number[12].verdict, "start")
        self.assertEqual(by_number[13].verdict, "start")

    def test_a_drained_ticket_does_not_drain_a_roomy_second_area(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-contended-"))
        project = area_project(tmp)
        items = [
            board_item("app", 10, labels=["area:ci"], agent="drive-aaa", priority="normal"),
            board_item("app", 12, labels=["area:ci:suite"], priority="high"),
            board_item("app", 13, labels=["area:ci", "area:docs"], priority="low"),
            board_item("app", 14, labels=["area:docs"], priority=""),
        ]
        gated = gate_all(
            items,
            project,
            [("app", 12, "start"), ("app", 13, "start"), ("app", 14, "start")],
            {"blue": ("area:", True, False, 1, {})},
        )
        by_number = {entry.number: entry for entry in gated}
        self.assertEqual(
            (by_number[12].verdict, by_number[12].code),
            ("skip", "area"),
        )
        self.assertEqual(
            by_number[12].reason,
            "app#12: area `ci:suite` held by app#10 (agent `drive-aaa`), start refused",
        )
        self.assertEqual(
            (by_number[13].verdict, by_number[13].code),
            ("skip", "area"),
        )
        self.assertEqual(
            by_number[13].reason,
            "app#13: area `ci` drains to app#12 (priority `high` waiting), start refused",
        )
        self.assertEqual(by_number[14].verdict, "start")
        self.assertEqual(by_number[14].reason, "app#14: unclaimed, fresh start")


class InPassLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-area-inpass-limit-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def claim_loop(self, store, gated_rows, area_rows, **fields):
        values = {
            "tracker_factory": None,
            "operators": [],
            "launcher": FakeLauncher(),
            "host": "host-1",
            "now": 2000.0,
            "stale_after": 3600.0,
            "area_rows": area_rows,
            "area_configs": {"blue": ("area:", True, False, 2, {})},
            "driven": {"blue": frozenset({"app"})},
        }
        values.update(fields)
        launcher = values["launcher"]
        rows, started, _blocked, _launched = drive._claim_and_launch(store, gated_rows, **values)
        return rows, started, launcher

    def test_a_limit_of_two_claims_two_and_refuses_the_third(self):
        store = stored(self.db, [("app", 12, "open"), ("app", 34, "open"), ("app", 56, "open")])
        self.addCleanup(store.close)
        labels = ("area:ci",)
        area_rows = {
            ("blue", "app", 12): row(number=12, labels=labels),
            ("blue", "app", 34): row(number=34, labels=labels),
            ("blue", "app", 56): row(number=56, labels=labels),
        }
        launcher = FakeLauncher()
        rows, started, _ = self.claim_loop(
            store,
            [gated_start(number=12), gated_start(number=34), gated_start(number=56)],
            area_rows,
            launcher=launcher,
        )
        self.assertEqual(started, 2)
        self.assertEqual([item.verdict for item in rows], ["start", "start", "skip"])
        self.assertEqual((rows[2].code, rows[2].kind), ("area", "start"))
        self.assertRegex(
            rows[2].reason,
            r"^app#56: area `ci` at limit 2 \(held by app#12, app#34\), start refused$",
        )
        self.assertEqual([call[2] for call in launcher.calls], [12, 34])
        self.assertIsNotNone(store.claim_of("app", 12))
        self.assertIsNotNone(store.claim_of("app", 34))
        self.assertIsNone(store.claim_of("app", 56))

    def test_a_drain_waiter_refuses_a_lower_start_in_the_claim_loop(self):
        store = stored(self.db, [("app", 12, "open"), ("app", 13, "open")])
        self.addCleanup(store.close)
        hold_rows = {
            ("blue", "app", 10): row(
                number=10, labels=("area:ci",), agent="drive-aaa", claimed_at=1000.0
            ),
            ("blue", "app", 11): row(
                number=11, labels=("area:ci",), agent="drive-bbb", claimed_at=1000.0
            ),
            ("blue", "app", 12): row(number=12, labels=("area:ci",), priority="high"),
            ("blue", "app", 13): row(number=13, labels=("area:ci",), priority="low"),
        }
        refused_high = drive.Gated(
            project="blue",
            repo="app",
            number=12,
            kind="start",
            verdict="skip",
            reason=("app#12: area `ci` at limit 2 (held by app#10, app#11), start refused"),
            code="area",
        )
        rows, started, launcher = self.claim_loop(
            store, [refused_high, gated_start(number=13)], hold_rows, launcher=FakeLauncher()
        )
        by_number = {entry.number: entry for entry in rows}
        self.assertEqual(started, 0)
        self.assertEqual((by_number[13].verdict, by_number[13].code), ("skip", "area"))
        self.assertEqual(
            by_number[13].reason,
            "app#13: area `ci` drains to app#12 (priority `high` waiting), start refused",
        )
        self.assertEqual(launcher.calls, [])

    def test_a_limit_refusal_carries_the_milestone_suffix(self):
        store = stored(self.db, [("app", 12, "open"), ("app", 34, "open"), ("app", 56, "open")])
        self.addCleanup(store.close)
        labels = ("area:ci",)
        area_rows = {
            ("blue", "app", 12): row(number=12, labels=labels),
            ("blue", "app", 34): row(number=34, labels=labels),
            ("blue", "app", 56): row(number=56, labels=labels),
        }
        rows, started, _ = self.claim_loop(
            store,
            [gated_start(number=12), gated_start(number=34), gated_start(number=56)],
            area_rows,
            launcher=FakeLauncher(),
            milestone_projects={"blue"},
        )
        self.assertEqual(started, 2)
        self.assertEqual(
            rows[2].reason,
            "app#56: area `ci` at limit 2 (held by app#12, app#34), start refused; milestone none",
        )

    def test_a_drain_refusal_carries_the_milestone_suffix(self):
        store = stored(self.db, [("app", 12, "open"), ("app", 13, "open")])
        self.addCleanup(store.close)
        hold_rows = {
            ("blue", "app", 10): row(
                number=10, labels=("area:ci",), agent="drive-aaa", claimed_at=1000.0
            ),
            ("blue", "app", 11): row(
                number=11, labels=("area:ci",), agent="drive-bbb", claimed_at=1000.0
            ),
            ("blue", "app", 12): row(number=12, labels=("area:ci",), priority="high"),
            ("blue", "app", 13): row(number=13, labels=("area:ci",), priority="low"),
        }
        refused_high = drive.Gated(
            project="blue",
            repo="app",
            number=12,
            kind="start",
            verdict="skip",
            reason=("app#12: area `ci` at limit 2 (held by app#10, app#11), start refused"),
            code="area",
        )
        rows, started, _ = self.claim_loop(
            store,
            [refused_high, gated_start(number=13)],
            hold_rows,
            launcher=FakeLauncher(),
            milestone_projects={"blue"},
        )
        by_number = {entry.number: entry for entry in rows}
        self.assertEqual(started, 0)
        self.assertEqual(
            by_number[13].reason,
            "app#13: area `ci` drains to app#12 (priority `high` waiting), start refused"
            "; milestone none",
        )

    def test_an_area_error_refuses_every_start_in_the_claim_loop(self):
        store = stored(self.db, [("app", 12, "open")])
        self.addCleanup(store.close)
        area_rows = {("blue", "app", 12): row(number=12, labels=("area:ci",))}
        rows, started, _ = self.claim_loop(
            store,
            [gated_start(number=12)],
            area_rows,
            launcher=FakeLauncher(),
            area_errors={"blue": "misconfigured drive.area_caps"},
        )
        self.assertEqual(started, 0)
        self.assertEqual([(item.verdict, item.code) for item in rows], [("skip", "area")])
        self.assertEqual(rows[0].reason, "app#12: area configuration invalid, start refused")

    def test_an_area_error_refusal_carries_the_milestone_suffix(self):
        store = stored(self.db, [("app", 12, "open")])
        self.addCleanup(store.close)
        area_rows = {("blue", "app", 12): row(number=12, labels=("area:ci",))}
        rows, started, _ = self.claim_loop(
            store,
            [gated_start(number=12)],
            area_rows,
            launcher=FakeLauncher(),
            area_errors={"blue": "misconfigured drive.area_caps"},
            milestone_projects={"blue"},
        )
        self.assertEqual(started, 0)
        self.assertEqual(
            rows[0].reason,
            "app#12: area configuration invalid, start refused; milestone none",
        )


class AreaConfigsValidationTest(unittest.TestCase):
    def project_with(self, tmp, body):
        from korapy import projects as projects_mod

        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(body)
        policy_path = os.path.join(tmp, "blue.py")
        with open(policy_path, "w", encoding="utf-8") as handle:
            handle.write(policy_source([("app", 12, "start")]))
        return projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=root,
            eligibility=policy_path + ":eligible",
        )

    def test_a_malformed_area_key_is_a_per_project_error(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-badkey-"))
        project = self.project_with(
            tmp, '[drive]\narea_prefix = "area:"\n[drive.area_caps]\n"area::x" = 1\n'
        )
        configs, errors = drive.area_configs_for([project])
        self.assertEqual(configs, {})
        self.assertEqual(list(errors), ["blue"])
        self.assertIn("area::x", errors["blue"])

    def test_a_key_outside_the_prefix_is_a_per_project_error(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-badkey-"))
        project = self.project_with(
            tmp, '[drive]\narea_prefix = "area:"\n[drive.area_caps]\n"other:ci" = 1\n'
        )
        configs, errors = drive.area_configs_for([project])
        self.assertEqual(configs, {})
        self.assertEqual(list(errors), ["blue"])
        self.assertIn("other:ci", errors["blue"])

    def test_caps_without_a_prefix_are_a_per_project_error(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-noprefix-"))
        project = self.project_with(tmp, '[drive.area_caps]\n"area:ci" = 1\n')
        configs, errors = drive.area_configs_for([project])
        self.assertEqual(configs, {})
        self.assertEqual(list(errors), ["blue"])
        self.assertIn("drive.area_caps", errors["blue"])

    def test_a_bad_key_fails_its_project_closed_in_the_pass(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-badkey-"))
        project = self.project_with(
            tmp, '[drive]\narea_prefix = "area:"\n[drive.area_caps]\n"other:ci" = 1\n'
        )
        out = io.StringIO()
        gated, problems, _, _, _, _, _ = drive._gate_all(
            [board_item("app", 12, labels=["area:ci"])],
            [project],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=4),
            quota_for={},
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            pulls_max_calls=20,
            claims_by_key={},
            driven={"blue": frozenset({"app"})},
            area_configs=None,
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("drive.area_caps", problems[0])
        self.assertIn("other:ci", problems[0])
        self.assertEqual(
            [
                (
                    entry.project,
                    entry.repo,
                    entry.number,
                    entry.kind,
                    entry.verdict,
                    entry.code,
                    entry.reason,
                )
                for entry in gated
            ],
            [
                (
                    "blue",
                    "app",
                    12,
                    "start",
                    "skip",
                    "area",
                    "app#12: area configuration invalid, start refused",
                ),
            ],
        )

    def test_a_bad_key_leaves_the_healthy_project_gated(self):
        from korapy import projects as projects_mod

        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-badkey-"))
        bad_root = os.path.join(tmp, "ops", "blue")
        os.makedirs(bad_root, exist_ok=True)
        with open(os.path.join(bad_root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[drive]\narea_prefix = "area:"\n[drive.area_caps]\n"other:ci" = 1\n')
        bad_policy = os.path.join(tmp, "bad.py")
        with open(bad_policy, "w", encoding="utf-8") as handle:
            handle.write(policy_source([("app", 12, "start")]))
        bad = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=bad_root,
            eligibility=bad_policy + ":eligible",
        )
        good = area_project(tmp, name="green")
        good_policy = os.path.join(tmp, "green.py")
        with open(good_policy, "w", encoding="utf-8") as handle:
            handle.write(policy_source([("api", 13, "start")]))
        good = projects_mod.Project(
            name="green",
            unit_prefix="green-agent-",
            root=good.root,
            eligibility=good_policy + ":eligible",
        )
        items = [
            board_item("app", 12, labels=["area:ci"]),
            board_item("api", 13, labels=["area:ci"]),
        ]
        out = io.StringIO()
        gated, problems, _, _, _, _, _ = drive._gate_all(
            items,
            [bad, good],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=4),
            quota_for={},
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            pulls_max_calls=20,
            claims_by_key={},
            driven={"blue": frozenset({"app"}), "green": frozenset({"api"})},
            area_configs=None,
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("other:ci", problems[0])
        by_key = {(entry.project, entry.number): entry for entry in gated}
        self.assertEqual(
            (by_key[("blue", 12)].verdict, by_key[("blue", 12)].code),
            ("skip", "area"),
        )
        self.assertEqual(
            by_key[("blue", 12)].reason,
            "app#12: area configuration invalid, start refused",
        )
        self.assertEqual(by_key[("green", 13)].verdict, "start")


class WhyDrainTest(unittest.TestCase):
    """`korapy why` names the drain as the reason when it applies.

    A hermetic pass over a board store and an ops root: two live
    holders fill the area, a high ticket waits on it, and the low
    ticket's `why` line must name the waiting ticket, exactly as
    `--plan` words it.
    """

    def setUp(self):
        from unittest import mock

        from korapy import board as board_mod
        from korapy import projects as projects_mod
        from korapy import why as why_mod
        from tests.test_drive_branch_green import FakeBranchForge

        self.why_mod = why_mod
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-area-why-drain-")
        self.addCleanup(self.tmp.cleanup)
        state = os.path.join(self.tmp.name, "state")
        config = os.path.join(self.tmp.name, "config")
        ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(os.path.join(config, "projects.d"))
        os.makedirs(ops)
        items = [
            board_item("acme/app", 10, labels=["area:ci"], priority="normal"),
            board_item("acme/app", 11, labels=["area:ci"], priority="normal"),
            board_item("acme/app", 12, labels=["area:ci"], priority="high"),
            board_item("acme/app", 13, labels=["area:ci"], priority="low"),
        ]
        self.store = board_mod.open_store(os.path.join(state, "board.sqlite"))
        self.addCleanup(self.store.close)
        for item in items:
            self.store.upsert_item(item, operators=["operator"], now=item.tracker_updated_at)
        self.store.claim("acme/app", 10, "drive-aaa", "host-1", now=2000.0)
        self.store.claim("acme/app", 11, "drive-bbb", "host-1", now=2000.0)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n'
                '\n[drive]\narea_prefix = "area:"\narea_cap = 2\n'
            )
        policy = os.path.join(ops, "policy.py")
        with open(policy, "w", encoding="utf-8") as handle:
            handle.write(policy_source([("acme/app", 12, "start"), ("acme/app", 13, "start")]))
        self.project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=ops,
            eligibility=policy + ":eligible",
        )
        env_patch = mock.patch.dict(os.environ, {"KORAPY_STATE": state, "KORAPY_CONFIG": config})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        units_patch = mock.patch("korapy.units.list_units", return_value=[])
        units_patch.start()
        self.addCleanup(units_patch.stop)
        self.forge = FakeBranchForge(green={"acme/app"})

    def setup_with(self):
        return self.why_mod.Setup(
            store=self.store,
            registered=[self.project],
            pairs=[("app", "acme/app")],
            inputs={
                "agent_states": {},
                "finished_for": {},
                "agent_roles": {},
                "agent_tickets": {},
                "live_units": frozenset(),
                "held_worktrees": {},
                "repo_map": {"blue": {"app": "acme/app"}},
                "review_reader": None,
                "driven": {"blue": ["acme/app"]},
            },
            forge=self.forge,
        )

    def test_why_names_the_waiting_ticket_for_a_drained_low(self):
        from unittest import mock as _mock

        from korapy import drive as _drive

        with _mock.patch.object(_drive, "production_pull_index", return_value=(None, None)):
            found = self.why_mod._production_plan_row(self.setup_with(), ["acme/app"], 13)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["verdict"], "skip")
        self.assertIn("drains to acme/app#12", found["reason"])
        self.assertIn("priority `high` waiting", found["reason"])

    def test_why_keeps_the_limit_reason_for_the_waiter(self):
        from unittest import mock as _mock

        from korapy import drive as _drive

        with _mock.patch.object(_drive, "production_pull_index", return_value=(None, None)):
            found = self.why_mod._production_plan_row(self.setup_with(), ["acme/app"], 12)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["verdict"], "skip")
        self.assertIn("at limit 2", found["reason"])
        self.assertNotIn("drains to", found["reason"])


class DefaultPlanUnchangedTest(unittest.TestCase):
    def test_the_default_plan_matches_the_recorded_single_lane(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-area-golden-"))
        project = area_project(tmp)
        items = [
            board_item("app", 10, labels=["area:ci"], agent="drive-aaa", priority="high"),
            board_item("app", 12, labels=["area:ci"], priority="high"),
            board_item("app", 13, labels=["ready"], priority="low"),
        ]
        gated = gate_all(
            items,
            project,
            [("app", 12, "start"), ("app", 13, "start")],
            {"blue": ("area:", True, False, 1, {})},
        )
        self.assertEqual(
            [
                (
                    entry.project,
                    entry.repo,
                    entry.number,
                    entry.kind,
                    entry.verdict,
                    entry.code,
                    entry.reason,
                )
                for entry in gated
            ],
            [
                (
                    "blue",
                    "app",
                    12,
                    "start",
                    "skip",
                    "area",
                    "app#12: area `ci` held by app#10 (agent `drive-aaa`), start refused",
                ),
                (
                    "blue",
                    "app",
                    13,
                    "start",
                    "start",
                    "",
                    "app#13: unclaimed, fresh start",
                ),
            ],
        )


if __name__ == "__main__":
    unittest.main()
