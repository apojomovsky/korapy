"""The drive gate order: managed holders, priority rank, candidate ordering.

Pure functions over plain data, no store, no network, no subprocess.
The pass tests use a temporary board store, stub policy modules written
to a temporary directory, and injected plain-data inputs for every
host read, so nothing reaches the network, subprocesses or real dirs.
"""

import calendar
import inspect
import io
import os
import re
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from korapy import (
    accounts,
    admission,
    backfill,
    board,
    drive,
    eligibility,
    ordering,
    policies,
    projects,
    registry,
)
from korapy import tracker as iface
from korapy.eligibility import LinkedPull, StartRequest, TicketRow
from korapy.github import tracker as ghtracker
from tests.test_drive import assert_quiet_except_bucket, driven_for, policy_source, stored
from tests.test_eligibility import item as board_item
from tests.test_tracker import FakeRun, FakeTracker, pr_payload, reading


DISPATCH_LOOP = Path(__file__).resolve().parent.parent / "docs" / "04-dispatch-loop.md"


def request(repo="app", number=7, kind="start", weight=0.0):
    return StartRequest(repo=repo, number=number, kind=kind, weight=weight)


def row(
    repo="app",
    number=7,
    state="open",
    agent="",
    priority="",
    labels=(),
    external=False,
    pulls=(),
    claimed_at=None,
):
    return TicketRow(
        repo=repo,
        number=number,
        state=state,
        agent=agent,
        priority=priority,
        labels=labels,
        external=external,
        pulls=pulls,
        claimed_at=claimed_at,
    )


def open_pull(number):
    return LinkedPull(number=number, state="open")


def our_pull(number):
    """An open pull by a maintainer, from the repository itself."""
    return LinkedPull(number=number, state="open", author="alice")


def requests_of(items):
    """The requests of ordered candidates, asserting none is withdrawn."""
    answered = []
    for item in items:
        assert item.request is not None
        answered.append(item.request)
    return answered


def entry(project="blue", req=None, row_=None, number=7, kind="start", wait=1000.0):
    return drive.GateInput(
        project=project,
        request=req if req is not None else request(number=number, kind=kind),
        row=row_ if row_ is not None else row(number=number),
        wait=wait,
    )


class ManagedAgentTest(unittest.TestCase):
    def test_drive_prefix_is_managed(self):
        self.assertTrue(
            drive.is_managed_agent(drive.mint_agent("acme/app", 7, host="host-1", now=2000.0))
        )
        self.assertTrue(drive.is_managed_agent("drive-"))

    def test_a_previously_minted_shape_stays_managed(self):
        self.assertTrue(drive.is_managed_agent("drive-host-1-1700000000-app--7"))

    def test_anything_else_is_foreign(self):
        self.assertFalse(drive.is_managed_agent("agent-1"))
        self.assertFalse(drive.is_managed_agent("drivex-1"))
        self.assertFalse(drive.is_managed_agent(""))
        self.assertFalse(drive.is_managed_agent(None))

    def test_prefix_is_the_single_shared_constant(self):
        self.assertEqual(drive.MANAGED_PREFIX, "drive-")


class PriorityRankTest(unittest.TestCase):
    """The priority rank lives in one place: `tracker.priority_rank`.

    The dispatch sort and the policy weights both read it, so the two
    can never disagree; `drive` keeps no second formula.
    """

    def test_higher_first_following_the_tracker_order(self):
        ranks = [iface.priority_rank(name) for name in ("urgent", "high", "normal", "low")]
        self.assertEqual(ranks, sorted(ranks, reverse=True))
        self.assertEqual(len(set(ranks)), 4)

    def test_unknown_priorities_sort_last(self):
        self.assertEqual(iface.priority_rank(""), 0)
        self.assertEqual(iface.priority_rank("someday"), 0)
        self.assertGreater(iface.priority_rank("low"), 0)

    def test_drive_keeps_no_second_formula(self):
        self.assertFalse(hasattr(drive, "priority_rank"))
        self.assertFalse(hasattr(ordering, "priority_rank"))
        self.assertIn("tracker.priority_rank", inspect.getsource(ordering._section3_key))


class OrderingReexportsTest(unittest.TestCase):
    """`drive` re-exports exactly the ordering names readers still use.

    `KIND_GROUP`, `row_milestone` and `milestone_sort_key` live in
    `ordering` only; the module docstring names the three re-exported
    names instead of promising every public name.
    """

    def test_drive_reexports_the_consumed_order_names(self):
        self.assertIs(drive.GateInput, ordering.GateInput)
        self.assertIs(drive.milestone_suffix, ordering.milestone_suffix)
        self.assertIs(drive.order, ordering.order)

    def test_drive_leaves_the_rest_in_ordering(self):
        self.assertFalse(hasattr(drive, "KIND_GROUP"))
        self.assertFalse(hasattr(drive, "row_milestone"))
        self.assertFalse(hasattr(drive, "milestone_sort_key"))

    def test_ordering_doc_names_the_reexports(self):
        doc = ordering.__doc__ or ""
        self.assertIn("GateInput", doc)
        self.assertIn("milestone_suffix", doc)
        self.assertIn("order", doc)
        self.assertNotIn("public names", doc)


class RouteKindTest(unittest.TestCase):
    def test_unclaimed_resume_and_fix_reclassify_as_start(self):
        self.assertEqual(drive.route_kind("resume", ""), "start")
        self.assertEqual(drive.route_kind("fix", ""), "start")

    def test_claimed_kinds_and_plain_starts_pass_through(self):
        self.assertEqual(drive.route_kind("resume", "drive-x"), "resume")
        self.assertEqual(drive.route_kind("fix", "drive-x"), "fix")
        self.assertEqual(drive.route_kind("start", ""), "start")
        self.assertEqual(drive.route_kind("review", ""), "review")
        self.assertEqual(drive.route_kind("start", "drive-x"), "start")


class OrderTest(unittest.TestCase):
    def test_resume_fix_and_review_come_before_new_starts(self):
        ordered = drive.order(
            [
                entry(number=4, kind="start"),
                entry(number=3, kind="review"),
                entry(number=2, kind="fix"),
                entry(number=1, kind="resume"),
            ]
        )
        self.assertEqual(
            [r.kind for r in requests_of(ordered)],
            ["resume", "fix", "review", "start"],
        )

    def test_higher_priority_first(self):
        ordered = drive.order(
            [
                entry(req=request(number=1, kind="start"), row_=row(number=1, priority="low")),
                entry(req=request(number=2, kind="start"), row_=row(number=2, priority="high")),
            ]
        )
        self.assertEqual([r.number for r in requests_of(ordered)], [2, 1])

    def test_longer_wait_first_within_a_kind(self):
        ordered = drive.order(
            [
                entry(req=request(number=1, kind="start"), wait=2000.0),
                entry(req=request(number=2, kind="start"), wait=1000.0),
            ]
        )
        self.assertEqual([r.number for r in requests_of(ordered)], [2, 1])

    def test_ties_break_by_project_repo_number(self):
        ordered = drive.order(
            [
                entry(project="blue", req=request(repo="app", number=9, kind="start")),
                entry(project="amber", req=request(repo="app", number=9, kind="start")),
                entry(project="amber", req=request(repo="app", number=7, kind="start")),
            ]
        )
        self.assertEqual(
            [(item.project, r.repo, r.number) for item, r in zip(ordered, requests_of(ordered))],
            [("amber", "app", 7), ("amber", "app", 9), ("blue", "app", 9)],
        )

    def test_missing_rows_sort_with_unknown_priority_and_zero_wait(self):
        ordered = drive.order(
            [
                drive.GateInput(project="blue", request=request(number=1), row=None),
                entry(number=2, kind="start"),
            ]
        )
        self.assertEqual([r.number for r in requests_of(ordered)], [1, 2])


def limits(total=4, floor=0, ceiling=None, repo_cap=0, project="blue"):
    return admission.Limits(
        total=total,
        projects={project: {"floor": floor, "ceiling": ceiling}},
        repo_cap=repo_cap,
    )


def quota_source(chains=None, **fields):
    values = {"stale_after": 900.0, "low_pct": 90, "unknown_blocks": False}
    values.update(fields)
    return drive.QuotaSource(chains=chains or {}, **values)


def labels_for(mapping):
    def read(kind, repo, number):
        key = (kind, repo, number)
        if key not in mapping:
            raise AssertionError(f"unexpected label read {key}")
        value = mapping[key]
        if isinstance(value, Exception):
            raise value
        return value

    return read


def empty_labels(kind, repo, number):
    return []


def gate(candidate, **fields):
    values = {
        "read_labels": empty_labels,
        "hold_label": "hold",
        "live": frozenset(),
        "limits": limits(),
        "quota_source": quota_source(),
        "ledger": {},
        "now": 2000.0,
        "operators": ("alice",),
    }
    values.update(fields)
    return drive.gate(candidate, **values)


class RowGateTest(unittest.TestCase):
    def test_a_request_with_no_store_row_skips_as_withdrawn(self):
        gated = gate(drive.GateInput(project="blue", request=request(number=7), row=None))
        self.assertEqual(gated.verdict, "skip")
        self.assertEqual(gated.code, "row")
        self.assertIn("no store row", gated.reason)

    def test_a_closed_row_skips_as_not_open(self):
        gated = gate(entry(row_=row(state="closed")))
        self.assertEqual(gated.verdict, "skip")
        self.assertEqual(gated.code, "row")
        self.assertIn("closed", gated.reason)
        self.assertIn("not open", gated.reason)

    def test_an_external_row_skips(self):
        gated = gate(entry(row_=row(external=True)))
        self.assertEqual(gated.verdict, "skip")
        self.assertEqual(gated.code, "row")
        self.assertIn("externally owned", gated.reason)

    def test_a_claimed_row_no_project_requested_skips_as_withdrawn(self):
        candidate = drive.GateInput(
            project="",
            request=None,
            row=row(agent="drive-host-1-x"),
            wait=1000.0,
        )
        gated = gate(candidate)
        self.assertEqual(gated.verdict, "skip")
        self.assertEqual(gated.code, "row")
        self.assertIn("withdrawn", gated.reason)


class ClaimRoutingTest(unittest.TestCase):
    def test_a_start_on_a_claimed_row_skips_naming_the_holder(self):
        gated = gate(entry(row_=row(agent="drive-host-1-x")))
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("already claimed by `drive-host-1-x`", gated.reason)

    def test_a_review_on_a_claimed_row_waits_for_release(self):
        gated = gate(entry(kind="review", row_=row(agent="drive-host-1-x")))
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("still holds", gated.reason)

    def test_a_resume_on_a_managed_holder_proceeds(self):
        gated = gate(entry(kind="resume", row_=row(agent="drive-host-1-x")))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("resume", "resume", ""))
        self.assertIn("drive-host-1-x", gated.reason)

    def test_a_fix_on_a_managed_holder_proceeds(self):
        gated = gate(entry(kind="fix", row_=row(agent="drive-host-1-x")))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("fix", "fix", ""))

    def test_a_fix_behind_a_reviewer_holder_skips_with_the_claim_kept(self):
        gated = gate(
            entry(kind="fix", row_=row(agent="drive-host-1-x")),
            agent_states={"drive-host-1-x": (registry.LIVE, 1990.0)},
            agent_roles={"drive-host-1-x": "reviewer"},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("waits for release", gated.reason)

    def test_a_resume_behind_a_reviewer_holder_skips_with_the_claim_kept(self):
        gated = gate(
            entry(kind="resume", row_=row(agent="drive-host-1-x")),
            agent_states={"drive-host-1-x": (registry.LIVE, 1990.0)},
            agent_roles={"drive-host-1-x": "reviewer"},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("waits for release", gated.reason)

    def test_a_fix_behind_a_worker_holder_proceeds(self):
        gated = gate(
            entry(kind="fix", row_=row(agent="drive-host-1-x")),
            agent_states={"drive-host-1-x": (registry.LIVE, 1990.0)},
            agent_roles={"drive-host-1-x": "worker"},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("fix", "fix", ""))

    def test_a_fix_behind_a_live_reviewer_waits_through_the_ticket_resolver(self):
        holder, unit = "drive-a1b2c3d4-7", "blue-agent-app-7-r1"
        gated = gate(
            entry(kind="fix", row_=row(agent=holder)),
            agent_states={unit: (registry.LIVE, 1990.0)},
            agent_tickets={unit: ("app", 7)},
            agent_roles={unit: "reviewer"},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("waits for release", gated.reason)
        self.assertIn(holder, gated.reason)

    def test_a_resume_behind_a_live_reviewer_waits_through_the_ticket_resolver(self):
        holder, unit = "drive-a1b2c3d4-7", "blue-agent-app-7-r1"
        gated = gate(
            entry(kind="resume", row_=row(agent=holder)),
            agent_states={unit: (registry.LIVE, 1990.0)},
            agent_tickets={unit: ("app", 7)},
            agent_roles={unit: "reviewer"},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("waits for release", gated.reason)

    def test_a_reviewer_role_on_another_ticket_does_not_block_a_fix(self):
        holder, unit = "drive-a1b2c3d4-7", "blue-agent-app-8-r1"
        gated = gate(
            entry(kind="fix", row_=row(agent=holder)),
            agent_states={unit: (registry.LIVE, 1990.0)},
            agent_tickets={unit: ("app", 8)},
            agent_roles={unit: "reviewer"},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("fix", "fix", ""))

    def test_a_resume_on_a_foreign_holder_skips_as_foreign_claim(self):
        gated = gate(entry(kind="resume", row_=row(agent="operator-hand")))
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("foreign claim", gated.reason)

    def test_a_fix_on_a_foreign_holder_skips_as_foreign_claim(self):
        gated = gate(entry(kind="fix", row_=row(agent="other-host-agent")))
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("foreign claim", gated.reason)

    def test_an_unclaimed_resume_reclassifies_as_a_start(self):
        gated = gate(entry(kind="resume"))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))
        self.assertIn("fresh start", gated.reason)

    def test_an_unclaimed_fix_reclassifies_as_a_start(self):
        gated = gate(entry(kind="fix"))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_an_unclaimed_start_proceeds(self):
        gated = gate(entry(kind="start"))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_an_unclaimed_review_with_a_finished_worker_proceeds(self):
        gated = gate(entry(kind="review"), finished={("app", 7): ("drive-w-1", "worker")})
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))
        self.assertIn("review slot", gated.reason)

    def test_a_review_without_a_finished_worker_is_not_pr_ready(self):
        gated = gate(entry(kind="review"))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("nothing to review", gated.reason)

    def test_a_review_after_a_review_is_merge_ready(self):
        gated = gate(entry(kind="review"), finished={("app", 7): ("drive-r-1", "reviewer")})
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_a_fix_after_the_fix_landed_is_skipped(self):
        gated = gate(entry(kind="fix"), finished={("app", 7): ("drive-w-2", "worker")})
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("fix already landed", gated.reason)

    def test_a_fix_after_a_review_starts_fresh(self):
        gated = gate(entry(kind="fix"), finished={("app", 7): ("drive-r-1", "reviewer")})
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))
        self.assertIn("fresh start", gated.reason)

    def test_a_start_on_a_finished_holder_is_taken_over_by_a_reviewer(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker")},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))
        self.assertIn("takes over", gated.reason)
        self.assertIn("drive-w-1", gated.reason)

    def test_a_start_on_a_finished_holder_with_an_unknown_role_is_taken_over(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", None)},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))
        self.assertIn("takes over", gated.reason)

    def test_a_review_on_a_finished_holder_is_taken_over_by_a_reviewer(self):
        gated = gate(
            entry(kind="review", row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker")},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))
        self.assertIn("takes over", gated.reason)

    def test_a_start_on_a_live_holder_is_still_already_claimed(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-9", "worker")},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("already claimed by `drive-w-1`", gated.reason)

    def test_a_takeover_needs_the_finished_entry_to_name_the_holder(self):
        gated = gate(
            entry(row_=row(agent="drive-w-2")),
            finished={("app", 7): ("drive-w-1", "worker")},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("already claimed by `drive-w-2`", gated.reason)

    def test_a_finished_reviewer_holder_is_never_taken_over(self):
        for kind in ("start", "review"):
            gated = gate(
                entry(kind=kind, row_=row(agent="drive-r-1")),
                finished={("app", 7): ("drive-r-1", "reviewer")},
            )
            self.assertEqual(gated.verdict, "skip")
            self.assertNotIn("takes over", gated.reason)

    def test_a_takeover_never_touches_a_foreign_holder(self):
        gated = gate(
            entry(kind="review", row_=row(agent="operator-hand")),
            finished={("app", 7): ("operator-hand", "worker")},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertNotIn("takes over", gated.reason)

    def test_a_takeover_still_gates_on_hold_labels(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker")},
            read_labels=labels_for({("issue", "app", 7): ["hold"]}),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
        self.assertNotIn("takes over", gated.reason)


class HeldWorktreeGateTest(unittest.TestCase):
    def test_an_unclaimed_start_on_a_held_worktree_skips_as_foreign_held(self):
        gated = gate(entry(), held_worktrees={("app", 7): "other-launcher-app-7"})
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("other-launcher-app-7", gated.reason)
        self.assertIn("foreign", gated.reason)

    def test_a_held_worktree_skips_for_every_unclaimed_kind(self):
        for kind in ("start", "research", "resume", "fix", "review"):
            with self.subTest(kind=kind):
                gated = gate(entry(kind=kind), held_worktrees={("app", 7): "other-launcher-app-7"})
                self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
                self.assertIn("other-launcher-app-7", gated.reason)

    def test_a_foreign_claim_still_wins_over_the_held_worktree(self):
        gated = gate(
            entry(kind="fix", row_=row(agent="operator-hand")),
            held_worktrees={("app", 7): "other-launcher-app-7"},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("foreign claim", gated.reason)

    def test_a_different_repo_or_number_is_not_held(self):
        maps = ({("app", 8): "other-launcher-app-8"}, {("lib", 7): "other-launcher-lib-7"})
        for held in maps:
            with self.subTest(held=held):
                gated = gate(entry(), held_worktrees=held)
                self.assertEqual((gated.verdict, gated.kind), ("start", "start"))
                self.assertIn("fresh start", gated.reason)

    def test_no_held_map_starts_as_before(self):
        gated = gate(entry())
        self.assertEqual((gated.verdict, gated.kind), ("start", "start"))
        self.assertIn("fresh start", gated.reason)


def outside_work_rule():
    """The dispatch-loop paragraph on work started outside the loop."""
    for paragraph in DISPATCH_LOOP.read_text(encoding="utf-8").split("\n\n"):
        if paragraph.startswith("Work started outside the loop"):
            return paragraph
    raise AssertionError("docs/04-dispatch-loop.md lost its outside-the-loop paragraph")


class HoldGateTest(unittest.TestCase):
    def test_a_hold_label_on_the_ticket_skips(self):
        gated = gate(
            entry(),
            read_labels=labels_for({("issue", "app", 7): ["hold"]}),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
        self.assertIn("hold", gated.reason)

    def test_hold_keeps_every_documented_kind_off_the_ticket(self):
        rule = outside_work_rule()
        spans = re.findall(r"`([^`]+)`", rule)
        self.assertEqual({span for span in spans if span in admission.KINDS}, set(admission.KINDS))
        self.assertIn("board.hold_label", spans)
        worker = drive.mint_agent("app", 7, host="host-1", now=1000.0)
        for kind in admission.KINDS:
            agent = worker if kind in ("resume", "fix", "review") else ""
            fields = (
                {"finished": {("app", 7): (worker, "worker", "ok")}} if kind == "review" else {}
            )
            for labels, held in ((["hold"], True), ([], False)):
                with self.subTest(kind=kind, labels=labels):
                    gated = gate(
                        entry(kind=kind, row_=row(agent=agent)),
                        read_labels=labels_for({("issue", "app", 7): labels}),
                        **fields,
                    )
                    self.assertEqual(gated.code == "hold", held, gated.reason)
                    self.assertEqual(gated.verdict == "skip", held, gated.reason)

    def test_the_documented_backfill_exception_to_hold_is_real(self):
        rule = outside_work_rule()
        self.assertIn("`drive.backfill.enabled`", rule)
        self.assertIn("`drive.backfill.classes`", rule)
        config = backfill.BackfillConfig(enabled=True)
        for priority, released in (("low", True), ("normal", False)):
            with self.subTest(priority=priority):
                ticket = backfill.HeldTicket(
                    project="blue", repo="app", number=7, labels=("hold",), priority=priority
                )
                self.assertEqual(backfill.static_reason(ticket, config) is None, released)

    def test_unreadable_ticket_labels_skip_fail_closed(self):
        gated = gate(
            entry(),
            read_labels=labels_for({("issue", "app", 7): ValueError("boom")}),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
        self.assertIn("unreadable", gated.reason)

    def test_malformed_label_answers_skip_fail_closed(self):
        gated = gate(
            entry(),
            read_labels=labels_for({("issue", "app", 7): ["hold", 7]}),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
        self.assertIn("unreadable", gated.reason)

    def test_a_hold_label_on_a_linked_pull_skips(self):
        candidate = entry(
            row_=drive_row_with_pulls(row(), (("app", 12),)),
        )
        gated = gate(
            candidate,
            read_labels=labels_for(
                {
                    ("issue", "app", 7): [],
                    ("pr", "app", 12): ["hold"],
                }
            ),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
        self.assertIn("hold", gated.reason)

    def test_needs_decision_never_starts(self):
        gated = gate(entry(row_=row(labels=["needs-decision"])))
        self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
        self.assertIn("needs-decision", gated.reason)


def drive_row_with_pulls(base, pulls):
    return TicketRow(
        repo=base.repo,
        number=base.number,
        title=base.title,
        labels=base.labels,
        priority=base.priority,
        state=base.state,
        agent=base.agent,
        status=base.status,
        external=base.external,
        pulls=tuple(LinkedPull(number=number) for _, number in pulls),
    )


class AdmissionGateTest(unittest.TestCase):
    def test_a_project_ceiling_skips(self):
        gated = gate(
            entry(),
            live=frozenset({("blue", "app", 1), ("blue", "app", 2)}),
            limits=limits(ceiling=2),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "project-ceiling"))

    def test_a_repo_cap_skips(self):
        gated = gate(
            entry(),
            live=frozenset({("blue", "app", 1)}),
            limits=limits(repo_cap=1),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "repo-cap"))

    def test_a_full_total_skips_a_project_at_its_floor(self):
        gated = gate(
            entry(),
            live=frozenset({("blue", "app", 1)}),
            limits=limits(total=1, floor=0),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "total-full"))

    def test_a_floor_project_is_admitted_at_a_full_total(self):
        gated = gate(
            entry(),
            live=frozenset({("blue", "app", 1)}),
            limits=limits(total=1, floor=2),
        )
        self.assertEqual((gated.verdict, gated.code), ("start", ""))
        self.assertIn("floor", gated.reason)


class ReserveGateTest(unittest.TestCase):
    """The reserve holds fresh starts back while resumes proceed.

    With `admission.reserve_for_resumes` slots held back, a fresh
    start at one slot below the cap skips with the reserve code while
    a resume, fix or review at the same point still proceeds. The
    refusal names the reserve; the journal skip event carries the
    row's code and `--plan --json` carries the reason, so the
    coordinator reads it as waiting, not failure.
    """

    def reserve_limits(self, total=4, floor=0, ceiling=None, repo_cap=0, reserve=0, project="blue"):
        return admission.Limits(
            total=total,
            projects={project: {"floor": floor, "ceiling": ceiling}},
            repo_cap=repo_cap,
            reserve=reserve,
        )

    def test_a_fresh_start_is_refused_one_slot_below_the_cap(self):
        gated = gate(
            entry(),
            live=frozenset({("blue", "app", 1), ("blue", "app", 2), ("blue", "app", 3)}),
            limits=self.reserve_limits(reserve=1),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "reserve"))
        self.assertIn("reserve", gated.reason)
        self.assertIn("admission.reserve_for_resumes", gated.reason)

    def test_a_resume_is_admitted_where_a_fresh_start_is_refused(self):
        live = frozenset({("blue", "app", 1), ("blue", "app", 2), ("blue", "app", 3)})
        for kind in ("resume", "fix"):
            with self.subTest(kind=kind):
                held = row(agent="drive-host-1-x")
                gated = gate(
                    entry(kind=kind, row_=held),
                    live=live | frozenset({("blue", "app", 7)}),
                    limits=self.reserve_limits(total=5, reserve=1),
                )
                self.assertEqual((gated.verdict, gated.kind), (kind, kind))
                self.assertEqual(gated.code, "")

    def test_a_review_is_admitted_where_a_fresh_start_is_refused(self):
        live = frozenset({("blue", "app", 1), ("blue", "app", 2), ("blue", "app", 3)})
        newest = {("app", 7): ("drive-host-1-x", "worker")}
        gated = gate(
            entry(kind="review"),
            live=live,
            limits=self.reserve_limits(reserve=1),
            finished=newest,
        )
        self.assertEqual((gated.verdict, gated.kind), ("review", "review"))
        self.assertEqual(gated.code, "")

    def test_zero_reserve_reads_as_before(self):
        gated = gate(
            entry(),
            live=frozenset({("blue", "app", 1), ("blue", "app", 2), ("blue", "app", 3)}),
            limits=self.reserve_limits(reserve=0),
        )
        self.assertEqual((gated.verdict, gated.code), ("start", ""))


class LoadGateTest(unittest.TestCase):
    """No fresh agent starts while the host load sits above the factor.

    The load skip reports like any other refusal, so `drive --plan`
    and the pass summary name it; resumes and fixes are never gated by
    it. Unknown load never blocks below the blind-pass limit, then
    refuses like any other load gate, so a dead sensor cannot wedge
    the fleet open forever.
    """

    def test_a_quiet_host_starts(self):
        gated = gate(entry(), load_per_cpu=0.4, max_load_factor=1.2)
        self.assertEqual((gated.verdict, gated.code), ("start", ""))

    def test_a_hot_host_skips_a_fresh_start(self):
        gated = gate(entry(), load_per_cpu=2.5, max_load_factor=1.2)
        self.assertEqual((gated.verdict, gated.code), ("skip", "load"))
        self.assertIn("host load 2.5 per cpu above max 1.2", gated.reason)
        self.assertIn("app#7", gated.reason)

    def test_a_hot_host_skips_research_too(self):
        gated = gate(entry(kind="research"), load_per_cpu=2.5, max_load_factor=1.2)
        self.assertEqual((gated.verdict, gated.code), ("skip", "load"))

    def test_a_hot_host_still_resumes_and_fixes(self):
        # A resume or fix with a holder keeps its kind; a holderless one
        # routes to a fresh start (and waits like one).
        held = row(agent="drive-host-1-x")
        for kind in ("resume", "fix"):
            with self.subTest(kind=kind):
                gated = gate(
                    entry(kind=kind, row_=held),
                    load_per_cpu=2.5,
                    max_load_factor=1.2,
                    live=frozenset({("blue", "app", 7)}),
                )
                self.assertNotEqual(gated.code, "load")
        for kind in ("review", "restart"):
            with self.subTest(kind=kind):
                gated = gate(
                    entry(kind=kind),
                    load_per_cpu=2.5,
                    max_load_factor=1.2,
                    live=frozenset({("blue", "app", 7)}),
                )
                self.assertNotEqual(gated.code, "load")

    def test_a_holderless_resume_routes_to_a_fresh_start_and_waits(self):
        gated = gate(entry(kind="resume"), load_per_cpu=2.5, max_load_factor=1.2)
        self.assertEqual((gated.verdict, gated.code), ("skip", "load"))

    def test_unknown_load_never_blocks(self):
        gated = gate(entry(), load_per_cpu=None, max_load_factor=1.2)
        self.assertEqual((gated.verdict, gated.code), ("start", ""))

    def test_a_short_blind_run_starts(self):
        gated = gate(entry(), load_per_cpu=None, max_load_factor=1.2, unknown_passes=2)
        self.assertEqual((gated.verdict, gated.code), ("start", ""))

    def test_a_blind_run_past_the_limit_skips_like_a_hot_host(self):
        gated = gate(
            entry(),
            load_per_cpu=None,
            max_load_factor=1.2,
            unknown_passes=3,
            max_unknown_passes=3,
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "load"))
        self.assertIn("app#7", gated.reason)
        self.assertIn("unreadable for 3 consecutive passes", gated.reason)

    def test_a_blind_run_past_the_limit_skips_research_too(self):
        gated = gate(
            entry(kind="research"),
            load_per_cpu=None,
            max_load_factor=1.2,
            unknown_passes=3,
            max_unknown_passes=3,
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "load"))

    def test_a_blind_run_past_the_limit_still_resumes_and_fixes(self):
        held = row(agent="drive-host-1-x")
        for kind in ("resume", "fix"):
            with self.subTest(kind=kind):
                gated = gate(
                    entry(kind=kind, row_=held),
                    load_per_cpu=None,
                    max_load_factor=1.2,
                    unknown_passes=3,
                    max_unknown_passes=3,
                    live=frozenset({("blue", "app", 7)}),
                )
                self.assertNotEqual(gated.code, "load")

    def test_a_blind_holderless_resume_routes_to_a_fresh_start_and_waits(self):
        gated = gate(
            entry(kind="resume"),
            load_per_cpu=None,
            max_load_factor=1.2,
            unknown_passes=3,
            max_unknown_passes=3,
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "load"))

    def test_an_unusable_factor_is_a_configuration_error(self):
        with self.assertRaises(admission.LimitsError):
            gate(entry(), load_per_cpu=0.1, max_load_factor=0)


def exhausted_ledger(provider, now):
    return {
        "readings": {provider: {"windows": {"hour": {"used_pct": 100}}, "read_at": now}},
        "marks": {},
    }


class QuotaGateTest(unittest.TestCase):
    def test_an_exhausted_chain_skips(self):
        gated = gate(
            entry(),
            quota_source=quota_source(chains={"worker": ["tired/model"]}),
            ledger=exhausted_ledger("tired", 2000.0),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "quota"))
        self.assertIn("quota", gated.reason)
        self.assertIn("worker", gated.reason)

    def test_a_project_without_chains_passes_the_quota_gate(self):
        gated = gate(entry(), ledger=exhausted_ledger("tired", 2000.0))
        self.assertEqual((gated.verdict, gated.code), ("start", ""))


class ProjectQuotaTest(unittest.TestCase):
    def test_project_quota_uses_the_chained_provider_bound(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-quota-pool-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[profiles.default]\nruntime = "omp"\n'
                '[profiles.default.models.default]\nchain = ["tired/model"]\n'
            )
        project = projects.Project(name="blue", unit_prefix="blue-agent", root=root)
        pool = [accounts.Provider(name="tired", reader="pkg:Reader", stale_after_s=60.0)]
        source = drive._project_quota(project, pool)
        self.assertEqual(source.chains, {"default": ["tired/model"]})
        self.assertEqual(source.stale_after, 60.0)

    def test_project_quota_ignores_unchained_pool_providers(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-quota-pool-"))
        root = os.path.join(tmp, "ops", "blue")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[profiles.default]\nruntime = "omp"\n'
                '[profiles.default.models.default]\nchain = ["fresh/model"]\n'
            )
        project = projects.Project(name="blue", unit_prefix="blue-agent", root=root)
        pool = [
            accounts.Provider(name="fresh", reader="pkg:Reader", stale_after_s=3600.0),
            accounts.Provider(name="other", reader="pkg:Reader", stale_after_s=30.0),
        ]
        self.assertEqual(drive._project_quota(project, pool).stale_after, 3600.0)


class StoreLabelsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-labels-"))
        self.db = os.path.join(self.tmp, "board.sqlite")

    def test_a_pull_read_fails_closed(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        with self.assertRaises(board.StoreError):
            drive.store_labels(store, 2000.0)("pr", "app", 12)

    def test_a_row_with_a_linked_pull_skips_as_unreadable(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        candidate = entry(row_=drive_row_with_pulls(row(), (("app", 12),)))
        gated = gate(candidate, read_labels=drive.store_labels(store, 2000.0))
        self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
        self.assertIn("unreadable", gated.reason)

    def test_the_live_reader_checks_pull_holds_and_leaves_issue_reads_cached(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        live = mock.Mock()
        read = drive.store_labels(store, 2000.0, pull_labels=live)
        self.assertEqual(read("issue", "app", 7), [])
        live.assert_not_called()
        candidate = entry(row_=drive_row_with_pulls(row(), (("app", 12), ("app", 13))))
        for second, reason in (
            ([], None),
            (["hold"], "carries hold on app#13"),
            (ValueError("unavailable"), "unreadable"),
        ):
            with self.subTest(second=second):
                live.reset_mock()
                live.side_effect = [[], second]
                gated = gate(candidate, read_labels=read)
                self.assertEqual(live.call_args_list, [mock.call("app", 12), mock.call("app", 13)])
                if reason is None:
                    self.assertEqual(
                        (gated.verdict, gated.kind, gated.code), ("start", "start", "")
                    )
                else:
                    self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
                    self.assertIn(reason, gated.reason)


class PassWiringTest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-gates-"))
        self.db = os.path.join(self.tmp, "board.sqlite")
        self.lock = os.path.join(self.tmp, "drive.lock")
        self.policies = os.path.join(self.tmp, "policies")
        os.makedirs(self.policies)

    def write_policy(self, name, wants):
        path = os.path.join(self.policies, name + ".py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(policy_source(wants))
        return path + ":eligible"

    def project(self, name, entry=None, root=None):
        return projects.Project(
            name=name,
            unit_prefix=name + "-agent-",
            root=root or os.path.join(self.tmp, "ops", name),
            eligibility=entry,
        )

    def run_pass(self, store, found, **fields):
        out, err = io.StringIO(), io.StringIO()
        values = {
            "plan": True,
            "store": store,
            "lock_path": self.lock,
            "out": out,
            "err": err,
            "now": 2000.0,
            "projects_fn": lambda: found,
            "live": frozenset(),
            "limits": admission.Limits(
                total=4, projects={p.name: {"floor": 0, "ceiling": None} for p in found}
            ),
            "quotas": {p.name: drive.QuotaSource(chains={}) for p in found},
            "ledger": {},
            "read_labels": lambda kind, repo, number: [],
            "hold_label": "hold",
            "present_agents": frozenset(),
            "live_units": frozenset(),
            "gone_s": 3600.0,
        }
        values.update(fields)
        values.setdefault("driven", driven_for(found, store))
        code = drive.run_pass(**values)
        return code, out.getvalue(), err.getvalue()

    def test_requests_join_their_rows_and_print_verdicts(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 9, "open")])
        self.addCleanup(store.close)
        entry = self.write_policy("blue_policy", [("app", 7, "start")])
        code, out, err = self.run_pass(store, [self.project("blue", entry)])
        self.assertEqual(code, 0)
        assert_quiet_except_bucket(self, err)
        self.assertIn("app#7: start", out)
        self.assertNotIn("app#9", out)
        self.assertIn("would start 1", out)

    def test_a_project_without_an_entry_registers_no_candidates(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, err = self.run_pass(store, [self.project("blue")])
        self.assertEqual(code, 0)
        self.assertIn("blue", out)
        self.assertIn("would start 0", out)
        self.assertNotIn("app#7: start", out)

    def test_an_unreadable_accounts_file_is_exit_four(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        entry = self.write_policy("blue_policy", [("app", 7, "start")])
        with mock.patch.object(
            accounts,
            "providers",
            side_effect=accounts.AccountsError("accounts.toml: boom"),
        ):
            code, _, err = self.run_pass(store, [self.project("blue", entry)], quotas={}, pool=None)
        self.assertEqual(code, 4)
        self.assertIn("korapy drive:", err)
        self.assertIn("accounts.toml", err)

    def test_a_bad_entry_is_exit_four_naming_project_and_entry(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        good = self.write_policy("good_policy", [("app", 7, "start")])
        code, out, err = self.run_pass(
            store,
            [self.project("blue", "missing_module_xyz:eligible"), self.project("red", good)],
        )
        self.assertEqual(code, 4)
        self.assertIn("blue", err)
        self.assertIn("missing_module_xyz:eligible", err)
        self.assertIn("app#7: start", out)

    def test_a_claimed_row_no_project_requested_skips_as_withdrawn(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1500.0)
        entry = self.write_policy("blue_policy", [])
        code, out, _ = self.run_pass(store, [self.project("blue", entry)])
        self.assertEqual(code, 0)
        self.assertIn("app#7: skip", out)
        self.assertIn("withdrawn", out)

    def test_a_full_total_stops_new_starts_but_still_scans_resumes(self):
        store = stored(self.db, [("app", 1, "open"), ("app", 2, "open"), ("app", 5, "open")])
        self.addCleanup(store.close)
        store.claim("app", 1, "drive-host-1-x", "host-1", now=1500.0)
        blue = self.write_policy("blue_policy", [("app", 1, "resume"), ("app", 2, "start")])
        red = self.write_policy("red_policy", [("app", 5, "start")])
        code, out, _ = self.run_pass(
            store,
            [self.project("blue", blue), self.project("red", red)],
            live=frozenset({("blue", "app", 1)}),
            limits=admission.Limits(
                total=1,
                projects={
                    "blue": {"floor": 0, "ceiling": None},
                    "red": {"floor": 1, "ceiling": None},
                },
            ),
        )
        self.assertEqual(code, 0)
        self.assertIn("app#1: skip", out)
        self.assertIn("host full", out)
        self.assertIn("app#2: skip", out)
        self.assertIn("new starts stop here", out)
        # The below-floor fresh start waits while the resume waits only
        # on capacity, naming it: in-flight work first.
        self.assertIn("app#5: skip", out)
        skipped = [line for line in out.splitlines() if "app#5: skip" in line]
        self.assertEqual(len(skipped), 1)
        self.assertIn("app#1 waits on capacity", skipped[0])

    def test_a_resume_without_a_store_row_skips_as_row_under_a_full_total(self):
        store = board.open_store(self.db)
        self.addCleanup(store.close)
        store.upsert_item(
            board.Item(
                repo="app",
                number=1,
                kind="issue",
                title="Title 1",
                body="Body",
                state="open",
                author="operator",
                labels=[],
                priority="high",
                assignees=[],
                url="https://example.com/app/1",
                tracker_updated_at=1000.0,
                extra={},
            ),
            operators=["operator"],
            now=1000.0,
        )
        store.claim("app", 1, "drive-host-1-x", "host-1", now=1500.0)
        blue = self.write_policy("blue_policy", [("app", 1, "fix"), ("app", 9, "resume")])
        code, out, _ = self.run_pass(
            store,
            [self.project("blue", blue)],
            live=frozenset({("blue", "app", 1)}),
            limits=admission.Limits(total=1, projects={"blue": {"floor": 0, "ceiling": None}}),
        )
        self.assertEqual(code, 0)
        self.assertIn("app#1: skip", out)
        self.assertIn("host full", out)
        self.assertIn("app#9: skip", out)
        self.assertIn("no store row", out)
        self.assertNotIn("new starts stop here", out)

    def test_a_project_ceiling_skips_and_the_pass_continues(self):
        store = stored(self.db, [("app", 2, "open"), ("app", 5, "open")])
        self.addCleanup(store.close)
        blue = self.write_policy("blue_policy", [("app", 2, "start")])
        red = self.write_policy("red_policy", [("app", 5, "start")])
        code, out, _ = self.run_pass(
            store,
            [self.project("blue", blue), self.project("red", red)],
            live=frozenset({("blue", "app", 1)}),
            limits=admission.Limits(
                total=4,
                projects={
                    "blue": {"floor": 0, "ceiling": 1},
                    "red": {"floor": 0, "ceiling": None},
                },
            ),
        )
        self.assertEqual(code, 0)
        self.assertIn("app#2: skip", out)
        self.assertIn("ceiling", out)
        self.assertIn("app#5: start", out)

    def test_a_quota_refusal_skips_one_candidate_only(self):
        store = stored(self.db, [("app", 2, "open"), ("app", 5, "open")])
        self.addCleanup(store.close)
        blue = self.write_policy("blue_policy", [("app", 2, "start")])
        red = self.write_policy("red_policy", [("app", 5, "start")])
        quotas = {
            "blue": drive.QuotaSource(chains={"worker": ["tired/model"]}),
            "red": drive.QuotaSource(chains={}),
        }
        code, out, _ = self.run_pass(
            store,
            [self.project("blue", blue), self.project("red", red)],
            quotas=quotas,
            ledger={
                "readings": {"tired": {"windows": {"hour": {"used_pct": 100}}, "read_at": 2000.0}},
                "marks": {},
            },
        )
        self.assertEqual(code, 0)
        self.assertIn("app#2: skip", out)
        self.assertIn("quota", out)
        self.assertIn("app#5: start", out)

    def test_the_non_plan_pass_claims_its_candidate(self):
        store = stored(self.db, [("app", 7, "open")])
        store.enqueue("app", 7, "status", "working", now=1500.0)
        self.addCleanup(store.close)
        entry = self.write_policy("blue_policy", [("app", 7, "start")])
        code, out, err = self.run_pass(store, [self.project("blue", entry)], plan=False)
        self.assertEqual(code, 0)
        self.assertIn("pass: 1 candidate(s)", out)
        self.assertIn("app#7: start", out)
        self.assertIn("launch skipped (no launcher)", out)
        row, _ = store.item("app", 7, now=2000.0)
        self.assertTrue(row.agent.startswith(drive.MANAGED_PREFIX))
        self.assertEqual(len(store.outbox_rows()), 2)

    def test_host_defaults_resolve_without_touching_the_real_dirs(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        entry = self.write_policy("blue_policy", [("app", 7, "start")])
        kept = {k: v for k, v in os.environ.items() if not k.startswith("KORAPY_")}
        env = dict(
            kept,
            KORAPY_CONFIG=os.path.join(self.tmp, "config"),
            KORAPY_STATE=os.path.join(self.tmp, "state"),
        )
        with mock.patch.dict(os.environ, env, clear=True):
            out, err = io.StringIO(), io.StringIO()
            code = drive.run_pass(
                plan=True,
                store=store,
                lock_path=self.lock,
                out=out,
                err=err,
                now=2000.0,
                projects_fn=lambda: [self.project("blue", entry)],
                live=frozenset(),
                driven={"blue": frozenset({"app"})},
            )
        self.assertEqual(code, 0)
        assert_quiet_except_bucket(self, err.getvalue())
        self.assertIn("app#7: start", out.getvalue())


def lows_record():
    return {
        "verdict": "approve-with-findings",
        "reviewer": "reviewer-1",
        "author": "author-1",
        "findings": [{"severity": "low", "text": "t"}],
    }


def normal_record():
    return {
        "verdict": "approve-with-findings",
        "reviewer": "reviewer-1",
        "author": "author-1",
        "findings": [{"severity": "normal", "text": "t"}],
    }


class OpenPullGateTest(unittest.TestCase):
    """The gate reads linked pulls from the row, never live.

    Rows arrive with pulls populated from the tracker; the gate has no
    pull seam of its own, so policies and the gate cannot disagree.
    """

    def test_a_fresh_start_with_an_open_linked_pull_skips(self):
        gated = gate(entry(row_=row(pulls=(open_pull(9),))))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("pull #9 is open", gated.reason)
        self.assertIn("not a fresh start", gated.reason)

    def test_an_unclaimed_fix_with_an_open_linked_pull_skips(self):
        gated = gate(entry(kind="fix", row_=row(pulls=(open_pull(9),))))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("skip", "start", "row"))
        self.assertIn("pull #9 is open", gated.reason)

    def test_an_unclaimed_resume_with_an_open_linked_pull_skips(self):
        gated = gate(entry(kind="resume", row_=row(pulls=(open_pull(9),))))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("pull #9 is open", gated.reason)

    def test_a_fix_on_a_claimed_row_proceeds_despite_an_open_pull(self):
        gated = gate(entry(kind="fix", row_=row(agent="drive-host-1-x", pulls=(open_pull(9),))))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("fix", "fix", ""))
        self.assertNotIn("pull #", gated.reason)

    def test_a_review_proceeds_despite_an_open_pull(self):
        gated = gate(
            entry(kind="review", row_=row(pulls=(open_pull(9),))),
            finished={("app", 7): ("drive-w-1", "worker")},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))

    def test_a_closed_linked_pull_does_not_block_a_start(self):
        gated = gate(entry(row_=row(pulls=(LinkedPull(number=9, state="closed"),))))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_a_start_with_a_merged_linked_pull_is_withdrawn(self):
        gated = gate(entry(row_=row(pulls=(LinkedPull(number=9, state="merged"),))))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_a_review_with_a_merged_linked_pull_is_withdrawn(self):
        gated = gate(
            entry(kind="review", row_=row(pulls=(LinkedPull(number=9, state="merged"),))),
            finished={("app", 7): ("drive-w-1", "worker")},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)

    def test_a_fix_on_a_claimed_row_with_a_merged_pull_is_withdrawn(self):
        gated = gate(
            entry(
                kind="fix",
                row_=row(agent="drive-host-1-x", pulls=(LinkedPull(number=9, state="merged"),)),
            )
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)

    def test_a_closed_row_is_withdrawn_as_merged(self):
        gated = gate(entry(row_=row(state="closed")))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)

    def test_two_open_linked_pulls_are_both_named(self):
        closed = LinkedPull(number=2, state="closed")
        gated = gate(entry(row_=row(pulls=(open_pull(9), closed, open_pull(4)))))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("skip", "start", "row"))
        self.assertIn("pulls #9, #4 are open, not a fresh start", gated.reason)
        self.assertNotIn("#2", gated.reason)

    def test_a_released_finished_worker_with_an_open_pull_gates_to_review(self):
        # The block and the approval that still wants a fix are both
        # older than the finished worker: its new work needs a review.
        block = {**normal_record(), "verdict": "block"}
        for reviews in (None, {}, {("app", 7): block}, {("app", 7): normal_record()}):
            for outcome in ("ok", "stopped", None):
                with self.subTest(reviews=reviews, outcome=outcome):
                    gated = gate(
                        entry(row_=row(pulls=(our_pull(9),))),
                        finished={("app", 7): ("agent-7", "worker", outcome)},
                        reviews=reviews,
                    )
                    self.assertEqual(
                        (gated.verdict, gated.kind, gated.code), ("review", "review", "")
                    )
                    self.assertIn("worker `agent-7` finished with pull #9 open", gated.reason)

    def test_a_released_finished_worker_with_two_open_pulls_is_refused(self):
        gated = gate(
            entry(row_=row(pulls=(our_pull(9), our_pull(4)))),
            finished={("app", 7): ("agent-7", "worker", "ok")},
            reviews={},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("skip", "start", "row"))
        self.assertIn("pulls #9, #4 are open", gated.reason)

    def test_a_released_finished_worker_with_an_approving_record_is_merge_ready(self):
        gated = gate(
            entry(row_=row(pulls=(our_pull(9),))),
            finished={("app", 7): ("agent-7", "worker", "ok")},
            reviews={("app", 7): lows_record()},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_only_a_finished_worker_of_this_ticket_hands_to_a_reviewer(self):
        cases = {
            "none": {},
            "failed": {("app", 7): ("agent-7", "worker", "failed")},
            "timed out": {("app", 7): ("agent-7", "worker", "timed-out")},
            "research": {("app", 7): ("agent-7", "research", "ok")},
            "no role": {("app", 7): ("agent-7", "", "ok")},
            "no id": {("app", 7): ("", "worker", "ok")},
            "failed reviewer": {("app", 7): ("agent-7", "reviewer", "failed")},
            "other ticket": {("app", 8): ("agent-7", "worker", "ok")},
            "other repo": {("lib", 7): ("agent-7", "worker", "ok")},
        }
        for name, finished in cases.items():
            with self.subTest(name):
                gated = gate(entry(row_=row(pulls=(our_pull(9),))), finished=finished, reviews={})
                self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
                self.assertIn("pull #9 is open, not a fresh start", gated.reason)

    def test_a_released_finished_worker_without_an_open_pull_gates_as_before(self):
        finished = {("app", 7): ("agent-7", "worker", "ok")}
        gated = gate(entry(), finished=finished, reviews={})
        self.assertEqual((gated.verdict, gated.code), ("start", ""))
        gated = gate(entry(row_=row(pulls=None)), finished=finished, reviews={})
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("unreadable", gated.reason)

    def test_a_routed_review_still_waits_on_a_hold(self):
        held = row(pulls=(our_pull(9),), labels=(iface.NEEDS_DECISION,))
        gated = gate(
            entry(row_=held), finished={("app", 7): ("agent-7", "worker", "ok")}, reviews={}
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("skip", "review", "hold"))

    def test_a_research_row_never_routes_to_a_reviewer(self):
        # A research start ignores pulls, so a finished worker entry
        # behind it must not turn its open pull into a review.
        research = row(pulls=(our_pull(9),), labels=(iface.RESEARCH,))
        gated = gate(
            entry(row_=research), finished={("app", 7): ("agent-7", "worker", "ok")}, reviews={}
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_a_gate_with_no_operators_routes_nothing(self):
        gated = gate(
            entry(row_=row(pulls=(our_pull(9),))),
            finished={("app", 7): ("agent-7", "worker", "ok")},
            operators=None,
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("skip", "start", "row"))
        self.assertIn("outside the maintainers", gated.reason)

    def test_two_merged_linked_pulls_name_the_first(self):
        pulls = (
            LinkedPull(number=9, state="merged"),
            LinkedPull(number=4, state="merged"),
        )
        gated = gate(entry(row_=row(pulls=pulls)))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("pull #9", gated.reason)
        self.assertIn("merged", gated.reason)
        self.assertNotIn("#4", gated.reason)

    def test_a_merged_pull_wins_over_an_open_pull(self):
        pulls = (open_pull(9), LinkedPull(number=4, state="merged"))
        gated = gate(entry(row_=row(pulls=pulls)))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("pull #4", gated.reason)
        self.assertIn("merged", gated.reason)

    def test_a_resume_with_a_merged_linked_pull_is_withdrawn(self):
        gated = gate(
            entry(
                kind="resume",
                row_=row(agent="drive-host-1-x", pulls=(LinkedPull(number=9, state="merged"),)),
            )
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_a_fix_on_an_unclaimed_row_with_a_merged_pull_is_withdrawn(self):
        gated = gate(
            entry(
                kind="fix",
                row_=row(pulls=(LinkedPull(number=9, state="merged"),)),
            )
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_a_merged_pull_names_merged_on_an_externally_owned_row(self):
        # Gate order only: the pass never lists pulls for external rows,
        # so production rows never carry both flags. The listed-row order
        # still checks the merged link before external ownership.
        gated = gate(entry(row_=row(external=True, pulls=(LinkedPull(number=9, state="merged"),))))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_an_unreadable_pull_lookup_refuses_the_start(self):
        gated = gate(entry(row_=row(pulls=None)))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("unreadable", gated.reason)

    def test_an_unreadable_pull_lookup_refuses_a_review(self):
        gated = gate(
            entry(kind="review", row_=row(pulls=None)),
            finished={("app", 7): ("drive-w-1", "worker")},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("unreadable", gated.reason)

    def test_an_unreadable_pull_lookup_refuses_a_fix(self):
        gated = gate(entry(kind="fix", row_=row(agent="drive-host-1-x", pulls=None)))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("unreadable", gated.reason)

    def test_an_unreadable_pull_lookup_refuses_a_resume(self):
        gated = gate(entry(kind="resume", row_=row(agent="drive-host-1-x", pulls=None)))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("unreadable", gated.reason)

    def test_an_unreadable_pull_lookup_names_the_cause(self):
        candidate = entry(
            row_=replace(row(pulls=None), pulls_error="tracker down"),
        )
        gated = gate(candidate)
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("unreadable", gated.reason)
        self.assertIn("tracker down", gated.reason)

    def test_no_linked_pulls_means_a_fresh_start(self):
        gated = gate(entry(row_=row(pulls=())))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))


class PullsIndexMapTest(unittest.TestCase):
    """One listing per repo feeds every ticket in the pass."""

    def test_many_tickets_share_a_single_repo_listing(self):
        fake = FakeTracker()
        fake.index["app"] = {7: [reading("app", 9, kind="pr", state="open")]}
        index_for = drive.pulls_index_for(lambda repo: fake)
        keys = [("app", 7), ("app", 8), ("app", 9)]
        found, calls, limited = drive.linked_pulls_map(
            keys, index_for, max_calls=20, now=9_000_000.0
        )
        self.assertEqual([pull.number for pull in found[("app", 7)]], [9])
        self.assertEqual([pull.state for pull in found[("app", 7)]], ["open"])
        self.assertEqual(found[("app", 8)], ())
        self.assertEqual(found[("app", 9)], ())
        self.assertEqual(calls, 1)
        self.assertFalse(limited)
        self.assertEqual(fake.calls, [("pulls_index", "app", 20)])

    def test_each_repo_lists_once(self):
        fake = FakeTracker()
        index_for = drive.pulls_index_for(lambda repo: fake)
        found, calls, limited = drive.linked_pulls_map(
            [("app", 7), ("api", 2)], index_for, max_calls=20, now=9_000_000.0
        )
        self.assertEqual(found[("app", 7)], ())
        self.assertEqual(found[("api", 2)], ())
        self.assertEqual(calls, 2)
        self.assertFalse(limited)
        self.assertEqual(
            sorted(call[1] for call in fake.calls if call[0] == "pulls_index"),
            ["api", "app"],
        )

    def test_an_unreadable_repo_maps_its_tickets_to_none(self):
        fake = FakeTracker()
        fake.index_errors["app"] = "tracker down"
        index_for = drive.pulls_index_for(lambda repo: fake)
        errors: dict = {}
        found, calls, limited = drive.linked_pulls_map(
            [("app", 7)], index_for, max_calls=20, errors=errors, now=9_000_000.0
        )
        self.assertIsNone(found[("app", 7)])
        self.assertEqual(errors[("app", 7)], "tracker down")
        self.assertFalse(limited)

    def test_a_readable_repo_records_no_error(self):
        fake = FakeTracker()
        index_for = drive.pulls_index_for(lambda repo: fake)
        errors: dict = {}
        found, calls, limited = drive.linked_pulls_map(
            [("app", 7)], index_for, max_calls=20, errors=errors, now=9_000_000.0
        )
        self.assertEqual(found[("app", 7)], ())
        self.assertEqual(errors, {})
        self.assertFalse(limited)

    def test_non_pull_links_never_reach_the_row(self):
        fake = FakeTracker()
        fake.index["app"] = {7: [reading("app", 9, kind="issue", state="open")]}
        index_for = drive.pulls_index_for(lambda repo: fake)
        found, _, _ = drive.linked_pulls_map([("app", 7)], index_for, max_calls=20, now=9_000_000.0)
        self.assertEqual(found[("app", 7)], ())

    def test_a_repo_without_a_tracker_reads_as_no_pulls(self):
        def missing(repo):
            raise KeyError(repo)

        index_for = drive.pulls_index_for(missing)
        found, calls, limited = drive.linked_pulls_map(
            [("app", 7)], index_for, max_calls=20, now=9_000_000.0
        )
        self.assertEqual(found[("app", 7)], ())
        self.assertEqual(calls, 0)
        self.assertFalse(limited)

    def test_an_exhausted_budget_refuses_the_remaining_repos(self):
        fake = FakeTracker()
        index_for = drive.pulls_index_for(lambda repo: fake)
        errors: dict = {}
        found, calls, limited = drive.linked_pulls_map(
            [("app", 7), ("api", 2)],
            index_for,
            max_calls=1,
            errors=errors,
            now=9_000_000.0,
        )
        self.assertEqual(calls, 1)
        self.assertTrue(limited)
        refused = [key for key in (("app", 7), ("api", 2)) if found[key] is None]
        self.assertEqual(len(refused), 1)
        for key in refused:
            self.assertIn("pulls lookup limited", errors[key])

    def test_an_incomplete_listing_refuses_its_repo(self):
        fake = FakeTracker()
        fake.index["app"] = {7: [reading("app", 9, kind="pr", state="open")]}
        fake.index_truncated.add("app")
        index_for = drive.pulls_index_for(lambda repo: fake)
        errors: dict = {}
        found, calls, limited = drive.linked_pulls_map(
            [("app", 7)], index_for, max_calls=20, errors=errors, now=9_000_000.0
        )
        self.assertIsNone(found[("app", 7)])
        self.assertIn("pulls lookup limited", errors[("app", 7)])
        self.assertTrue(limited)


class MergedSinceTest(unittest.TestCase):
    """Each repo's closed-pull listing is cut at its oldest live claim.

    The map builder derives the cutoff from the claim starts, per
    repo: the older of the oldest claim start and the horizon behind
    the pass bounds the listing (never past the hard maximum), and a
    repo with no live claim falls back to the horizon, so a recently
    merged pull still lists instead of starting a fresh round on
    landed work.
    """

    def listing(self, seen):
        def index_for(repo, budget, *, merged_since=None):
            seen[repo] = merged_since
            return {}, 1, True

        return index_for

    def test_recent_claims_fall_back_to_the_horizon(self):
        seen: dict = {}
        now = 9_000_000.0
        found, calls, limited = drive.linked_pulls_map(
            [("app", 7), ("app", 8)],
            self.listing(seen),
            max_calls=20,
            claims_by_key={("app", 7): now - 86400, ("app", 8): now - 2 * 86400},
            now=now,
        )
        self.assertEqual(seen, {"app": now - drive.MERGED_SINCE_HORIZON_DAYS * 86400})
        self.assertEqual(found[("app", 7)], ())
        self.assertEqual(calls, 1)
        self.assertFalse(limited)

    def test_each_repo_reads_its_own_oldest_claim(self):
        seen: dict = {}
        now = 9_000_000.0
        drive.linked_pulls_map(
            [("app", 7), ("api", 2)],
            self.listing(seen),
            max_calls=20,
            claims_by_key={("app", 7): now - 60 * 86400, ("api", 2): now - 90 * 86400},
            now=now,
        )
        self.assertEqual(seen, {"app": now - 60 * 86400, "api": now - 90 * 86400})

    def test_a_repo_with_no_live_claim_falls_back_to_the_horizon(self):
        seen: dict = {}
        now = 9_000_000.0
        drive.linked_pulls_map(
            [("app", 7), ("app", 8)],
            self.listing(seen),
            max_calls=20,
            claims_by_key={("app", 7): None, ("app", 8): None},
            now=now,
        )
        self.assertEqual(seen, {"app": now - drive.MERGED_SINCE_HORIZON_DAYS * 86400})

    def test_no_claims_map_falls_back_to_the_horizon(self):
        seen: dict = {}
        now = 9_000_000.0
        drive.linked_pulls_map([("app", 7)], self.listing(seen), max_calls=20, now=now)
        self.assertEqual(seen, {"app": now - drive.MERGED_SINCE_HORIZON_DAYS * 86400})

    def test_a_claim_older_than_the_horizon_extends_the_cutoff(self):
        seen: dict = {}
        now = 9_000_000.0
        drive.linked_pulls_map(
            [("app", 7)],
            self.listing(seen),
            max_calls=20,
            claims_by_key={("app", 7): now - 60 * 86400},
            now=now,
        )
        self.assertEqual(seen, {"app": now - 60 * 86400})

    def test_a_claim_older_than_the_hard_maximum_is_capped(self):
        seen: dict = {}
        now = 9_000_000.0
        drive.linked_pulls_map(
            [("app", 7)],
            self.listing(seen),
            max_calls=20,
            claims_by_key={("app", 7): now - 400 * 86400},
            now=now,
        )
        self.assertEqual(seen, {"app": now - drive.MERGED_SINCE_MAX_DAYS * 86400})

    def test_a_recent_claim_falls_back_to_the_horizon(self):
        seen: dict = {}
        now = 9_000_000.0
        drive.linked_pulls_map(
            [("app", 7)],
            self.listing(seen),
            max_calls=20,
            claims_by_key={("app", 7): now - 86400},
            now=now,
        )
        self.assertEqual(seen, {"app": now - drive.MERGED_SINCE_HORIZON_DAYS * 86400})

    def test_the_gate_doc_names_the_hard_maximum_listing_exception(self):
        doc = drive._gate_all.__doc__ or ""
        self.assertIn("every merge the scope", doc)
        self.assertIn("except merges older than the hard maximum", doc)

    def test_the_listing_docs_name_the_hard_maximum_listing_exception(self):
        for func in (
            drive.pulls_index_for,
            drive.merged_since_for,
            ghtracker.GithubTracker.pulls_index,
        ):
            flat = " ".join((func.__doc__ or "").split())
            self.assertIn("except merges older than the hard maximum", flat)
            self.assertNotIn("always lists", flat)

    def test_the_horizon_comment_names_the_hard_maximum_listing_exception(self):
        from korapy import eligibility

        source = inspect.getsource(eligibility)
        start = source.index("#: How far back the merged-pull listing pages")
        block = source[start : source.index("MERGED_SINCE_HORIZON_DAYS = ", start)]
        flat = " ".join(block.replace("#:", "").split())
        self.assertIn("except merges older than the hard maximum", flat)
        self.assertNotIn("always lists", flat)

    def test_the_pass_time_is_a_required_keyword(self):
        for func in (drive.merged_since_for, drive.linked_pulls_map):
            param = inspect.signature(func).parameters["now"]
            self.assertIs(param.kind, inspect.Parameter.KEYWORD_ONLY)
            self.assertIs(param.default, inspect.Parameter.empty)
        with self.assertRaises(TypeError):
            drive.merged_since_for("app", [7], {("app", 7): 2000.0}, now=None)  # ty: ignore[invalid-argument-type]

    def test_an_omitted_now_fails_instead_of_paging_history(self):
        seen: dict = {}
        with self.assertRaises(TypeError):
            drive.linked_pulls_map(  # ty: ignore[missing-argument]
                [("app", 7)],
                self.listing(seen),
                max_calls=20,
                claims_by_key={("app", 7): 2000.0},
            )
        # The cutoff never computed, so the listing never ran.
        self.assertEqual(seen, {})
        with self.assertRaises(TypeError):
            drive.linked_pulls_map(  # ty: ignore[missing-argument]
                [("app", 7)],
                self.listing(seen),
                max_calls=20,
                claims_by_key={("app", 7): None},
            )
        self.assertEqual(seen, {})


class PullsCheckNeededTest(unittest.TestCase):
    """Only tickets a check could still start trigger a listing."""

    def check(self, item, hold_label="hold"):
        rows = eligibility.rows_from_items([item])
        return drive.pulls_check_needed(rows[0], hold_label=hold_label)

    def test_an_open_unclaimed_ticket_needs_the_check(self):
        self.assertTrue(self.check(board_item()))

    def test_a_closed_ticket_needs_no_check(self):
        self.assertFalse(self.check(board_item(state="closed")))

    def test_an_externally_owned_ticket_needs_no_check(self):
        self.assertFalse(self.check(board_item(external=True)))

    def test_a_held_ticket_needs_no_check(self):
        self.assertFalse(self.check(board_item(labels=["hold"])))

    def test_a_ticket_waiting_on_the_maintainer_needs_no_check(self):
        self.assertFalse(self.check(board_item(labels=["needs-decision"])))
        self.assertFalse(self.check(board_item(labels=["needs-triage"])))

    def test_a_hardware_only_ticket_needs_no_check(self):
        self.assertFalse(self.check(board_item(labels=["needs-hardware"])))

    def test_a_ticket_claimed_by_a_managed_agent_needs_the_check(self):
        self.assertTrue(self.check(board_item(agent="drive-host-1-abc-7")))

    def test_a_foreign_claim_needs_no_check(self):
        self.assertFalse(self.check(board_item(agent="human-1")))

    def test_a_wanted_key_with_no_row_needs_no_check(self):
        self.assertFalse(drive.pulls_check_needed(None, hold_label="hold"))


class LinkedPullAgreementTest(unittest.TestCase):
    """Policy and gate read the one tracker-sourced row pulls.

    A ticket with an open linked pull is startable by neither: the
    policy requests it and the gate skips naming the pull, so the row
    stays visible instead of reading as withdrawn.
    """

    def tracked_rows(self, state="open"):
        fake = FakeTracker()
        fake.index["app"] = {7: [reading("app", 9, kind="pr", state=state)]}
        index_for = drive.pulls_index_for(lambda repo: fake)
        items = [board_item()]
        found, _, _ = drive.linked_pulls_map([("app", 7)], index_for, max_calls=20, now=9_000_000.0)
        rows = eligibility.rows_from_items(items, pulls_by_key=found)
        return fake, rows

    def test_an_open_linked_pull_is_requested_but_not_startable(self):
        _, rows = self.tracked_rows()
        (request,) = policies.basic(rows, now=1000.0)
        self.assertEqual((request.repo, request.number, request.kind), ("app", 7, "start"))
        gated = gate(entry(row_=rows[0]))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("pull #9 is open", gated.reason)

    def test_a_merged_linked_pull_is_withdrawn_by_policy_and_gate(self):
        _, rows = self.tracked_rows(state="merged")
        self.assertEqual(policies.basic(rows, now=1000.0), [])
        gated = gate(entry(row_=rows[0]))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_policy_and_gate_share_a_single_repo_listing(self):
        fake, rows = self.tracked_rows()
        policies.basic(rows, now=1000.0)
        gate(entry(row_=rows[0]))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][0], "pulls_index")

    def test_the_gate_takes_no_pull_seam(self):
        self.assertNotIn("pulls_for", inspect.signature(drive.gate).parameters)
        self.assertNotIn("index_for", inspect.signature(drive.gate).parameters)

    def test_a_hold_label_on_a_linked_pull_names_the_pull(self):
        fake = FakeTracker()
        fake.index["app"] = {7: [reading("app", 12, kind="pr", state="closed")]}
        index_for = drive.pulls_index_for(lambda repo: fake)
        items = [board_item()]
        found, _, _ = drive.linked_pulls_map([("app", 7)], index_for, max_calls=20, now=9_000_000.0)
        (built,) = eligibility.rows_from_items(items, pulls_by_key=found)
        gated = gate(
            entry(row_=built),
            read_labels=labels_for({("issue", "app", 7): [], ("pr", "app", 12): ["hold"]}),
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "hold"))
        self.assertIn("app#12", gated.reason)


class RealPullsChainTest(unittest.TestCase):
    """Merged state through the production linked-pulls path. Real adapter, fake `gh`.

    The listings the pass already reads carry merged pulls, so an open
    ticket whose pull merged withdraws instead of starting a new round.
    The `gh` seam is faked at the adapter boundary; everything above it
    (the index, the row building, the policy and the gate) is production.
    """

    OPEN = "repos/app/pulls?state=open&sort=updated&direction=asc&per_page=100"
    CLOSED = "repos/app/pulls?state=closed&sort=updated&direction=desc&per_page=100"
    MERGE_ISO = "2026-11-07T12:00:00Z"
    MERGE_AT = float(calendar.timegm((2026, 11, 7, 12, 0, 0, 0, 0, 0)))

    def tracked_rows(self, claims=None):
        if claims is None:
            claims = {("app", 7): self.MERGE_AT - 100.0}
        gh = FakeRun()
        gh.add(self.OPEN, [pr_payload(10, "Work in flight.\n\nCloses #8")])
        gh.add(
            self.CLOSED,
            [
                pr_payload(
                    9,
                    "Landed.\n\nCloses #7",
                    state="closed",
                    updated_at=self.MERGE_ISO,
                    merged_at=self.MERGE_ISO,
                ),
                pr_payload(11, "Abandoned.\n\nCloses #6", state="closed"),
            ],
        )
        adapter = ghtracker.GithubTracker(gh)
        index_for = drive.pulls_index_for(lambda repo: adapter)
        keys = [("app", 6), ("app", 7), ("app", 8)]
        found, calls, limited = drive.linked_pulls_map(
            keys, index_for, max_calls=20, claims_by_key=claims, now=self.MERGE_AT
        )
        items = [board_item(number=number) for _, number in keys]
        rows = eligibility.rows_from_items(items, pulls_by_key=found, claims_by_key=claims)
        return gh, calls, limited, dict(zip(("six", "seven", "eight"), rows))

    def test_the_listing_costs_two_calls(self):
        gh, calls, limited, _ = self.tracked_rows()
        self.assertEqual(calls, 2)
        self.assertFalse(limited)
        self.assertEqual(gh.paths(), [self.OPEN, self.CLOSED])

    def test_no_live_claim_still_lists_a_recently_merged_pull(self):
        gh, calls, limited, rows = self.tracked_rows(claims={})
        self.assertEqual(calls, 2)
        self.assertFalse(limited)
        self.assertEqual(gh.paths(), [self.OPEN, self.CLOSED])
        self.assertEqual(
            rows["seven"].pulls,
            (
                LinkedPull(
                    number=9,
                    state="merged",
                    updated_at=self.MERGE_AT,
                    merged_at=self.MERGE_AT,
                    author="alice",
                ),
            ),
        )

    def test_an_unclaimed_merged_ticket_withdraws_instead_of_restarting(self):
        _, _, _, rows = self.tracked_rows(claims={})
        ordered = [rows["six"], rows["seven"], rows["eight"]]
        self.assertEqual(
            [(request.repo, request.number) for request in policies.basic(ordered, now=1000.0)],
            [("app", 6), ("app", 8)],
        )
        gated = gate(entry(number=7, row_=rows["seven"]))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_a_merged_pull_reaches_the_row_as_merged(self):
        _, _, _, rows = self.tracked_rows()
        self.assertEqual(
            rows["seven"].pulls,
            (
                LinkedPull(
                    number=9,
                    state="merged",
                    updated_at=self.MERGE_AT,
                    merged_at=self.MERGE_AT,
                    author="alice",
                ),
            ),
        )

    def test_a_closed_unmerged_pull_never_reaches_the_row(self):
        _, _, _, rows = self.tracked_rows()
        self.assertEqual(rows["six"].pulls, ())

    def test_only_the_merged_ticket_withdraws_the_open_one_is_requested(self):
        _, _, _, rows = self.tracked_rows()
        ordered = [rows["six"], rows["seven"], rows["eight"]]
        self.assertEqual(
            [(request.repo, request.number) for request in policies.basic(ordered, now=1000.0)],
            [("app", 6), ("app", 8)],
        )
        gated = gate(entry(number=7, row_=rows["seven"]))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_the_open_ticket_still_refuses_as_open(self):
        _, _, _, rows = self.tracked_rows()
        gated = gate(entry(number=8, row_=rows["eight"]))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("pull #10 is open", gated.reason)

    def test_the_closed_unmerged_ticket_still_starts(self):
        _, _, _, rows = self.tracked_rows()
        gated = gate(entry(number=6, row_=rows["six"]))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))


class MergedScopeTest(unittest.TestCase):
    """Merged scope through the production linked-pulls path.

    The pass lists each repo once and builds every row from that one
    map, so these tests program the tracker double (the merge time on
    the pull, the claim start beside the row) and let the real
    `pulls_index_for`, `linked_pulls_map`, `rows_from_items`, policy
    and gate decide. A merge newer than the ticket's claim start
    withdraws every kind; a merge older than the claim start reads as
    landed-before-this-round, so a re-claimed ticket stays startable.
    A ticket with no claim withdraws, as before.
    """

    MERGE_AT = 3000.0
    CLAIM_AT = 2000.0

    def scoped_rows(self, merge_at, claimed_at=CLAIM_AT, agent="drive-host-1-x", pulled_at=None):
        fake = FakeTracker()
        fake.index["app"] = {
            7: [
                reading(
                    "app",
                    9,
                    kind="pr",
                    state="merged",
                    updated_at=merge_at if pulled_at is None else pulled_at,
                    merged_at=merge_at,
                )
            ]
        }
        index_for = drive.pulls_index_for(lambda repo: fake)
        found, _, _ = drive.linked_pulls_map(
            [("app", 7)],
            index_for,
            max_calls=20,
            claims_by_key={("app", 7): claimed_at} if claimed_at is not None else None,
            now=self.CLAIM_AT + 86400.0,
        )
        items = [board_item(number=7, agent=agent)]
        claims = {("app", 7): claimed_at} if claimed_at is not None else None
        return eligibility.rows_from_items(items, pulls_by_key=found, claims_by_key=claims)

    def test_a_newer_merge_withdraws_a_claimed_fix(self):
        (row_,) = self.scoped_rows(self.MERGE_AT)
        self.assertEqual(policies.basic([row_], now=1000.0), [])
        gated = gate(entry(number=7, kind="fix", row_=row_))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_an_older_merge_lets_the_reclaimed_round_proceed(self):
        (row_,) = self.scoped_rows(self.CLAIM_AT - 1000.0)
        self.assertEqual(
            [(request.repo, request.number) for request in policies.basic([row_], now=1000.0)],
            [("app", 7)],
        )
        gated = gate(entry(number=7, kind="fix", row_=row_))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("fix", "fix", ""))
        self.assertNotIn("merged", gated.reason)

    def test_a_merge_with_no_claim_withdraws(self):
        (row_,) = self.scoped_rows(self.MERGE_AT, claimed_at=None, agent="")
        self.assertEqual(policies.basic([row_], now=1000.0), [])
        gated = gate(entry(number=7, row_=row_))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)

    def test_a_merge_older_than_the_horizon_but_newer_than_the_claim_withdraws(self):
        # The listing cutoff is the older of the oldest live claim and
        # the horizon behind the pass, so a merge newer than an older
        # claim lists even when the claim is older than the horizon:
        # the row carries the pull and the gate withdraws instead of
        # starting a fresh round on landed work. The listing double
        # drops merged pulls older than the cutoff the way the real
        # adapter does.
        now = 9_000_000.0
        claim_at = now - 60 * 86400
        merge_at = now - 40 * 86400
        pull = LinkedPull(number=9, state="merged", updated_at=merge_at, merged_at=merge_at)

        def index_for(repo, budget, *, merged_since=None):
            self.assertEqual(merged_since, claim_at)
            assert merged_since is not None
            kept = tuple(item for item in (pull,) if item.updated_at >= merged_since)
            return {7: kept}, 2, True

        found, _, _ = drive.linked_pulls_map(
            [("app", 7)],
            index_for,
            max_calls=20,
            claims_by_key={("app", 7): claim_at},
            now=now,
        )
        self.assertEqual(found[("app", 7)], (pull,))
        (row_,) = eligibility.rows_from_items(
            [board_item(number=7, agent="drive-host-1-x")],
            pulls_by_key=found,
            claims_by_key={("app", 7): claim_at},
        )
        self.assertEqual(policies.basic([row_], now=1000.0), [])
        gated = gate(entry(number=7, kind="fix", row_=row_))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)

    def test_the_pull_times_reach_the_row(self):
        (row_,) = self.scoped_rows(self.MERGE_AT)
        self.assertEqual(
            row_.pulls,
            (
                LinkedPull(
                    number=9,
                    state="merged",
                    updated_at=self.MERGE_AT,
                    merged_at=self.MERGE_AT,
                    author="alice",
                ),
            ),
        )

    def test_a_later_update_does_not_rearm_an_old_merge(self):
        (row_,) = self.scoped_rows(self.CLAIM_AT - 1000.0, pulled_at=self.MERGE_AT)
        self.assertEqual(
            [(request.repo, request.number) for request in policies.basic([row_], now=1000.0)],
            [("app", 7)],
        )
        gated = gate(entry(number=7, kind="fix", row_=row_))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("fix", "fix", ""))
        self.assertNotIn("merged", gated.reason)


class MergedScopeRealListingTest(unittest.TestCase):
    """Merge time through the real adapter listing, faked `gh` below it.

    End to end: the payload's `merged_at` rides the parse, the
    per-repo index, the row and the gate. A pull merged before the
    claim start proceeds even when a later comment moved its
    `updated_at` past the claim, while a pull merged since the claim
    start withdraws. The `gh` seam is faked at the adapter boundary;
    everything above it is production.
    """

    OPEN = "repos/app/pulls?state=open&sort=updated&direction=asc&per_page=100"
    CLOSED = "repos/app/pulls?state=closed&sort=updated&direction=desc&per_page=100"
    MERGE_ISO = "2026-11-07T12:00:00Z"
    CLAIM_ISO = "2026-11-08T12:00:00Z"
    TOUCH_ISO = "2026-11-09T12:00:00Z"

    def tracked_row(self, claimed_at, merged_iso, updated_iso):
        gh = FakeRun()
        gh.add(self.OPEN, [])
        gh.add(
            self.CLOSED,
            [
                pr_payload(
                    9,
                    "Landed.\n\nCloses #7",
                    state="closed",
                    merged_at=merged_iso,
                    updated_at=updated_iso,
                ),
            ],
        )
        adapter = ghtracker.GithubTracker(gh)
        index_for = drive.pulls_index_for(lambda repo: adapter)
        found, _, _ = drive.linked_pulls_map(
            [("app", 7)],
            index_for,
            max_calls=20,
            claims_by_key={("app", 7): claimed_at},
            now=claimed_at + 100.0,
        )
        items = [board_item(number=7, agent="drive-host-1-x")]
        (row_,) = eligibility.rows_from_items(
            items, pulls_by_key=found, claims_by_key={("app", 7): claimed_at}
        )
        return gh, row_

    def test_a_merge_before_the_claim_proceeds_despite_a_later_update(self):
        merge_at = float(calendar.timegm((2026, 11, 7, 12, 0, 0, 0, 0, 0)))
        touch_at = float(calendar.timegm((2026, 11, 9, 12, 0, 0, 0, 0, 0)))
        claim_at = float(calendar.timegm((2026, 11, 8, 12, 0, 0, 0, 0, 0)))
        gh, row_ = self.tracked_row(claim_at, self.MERGE_ISO, self.TOUCH_ISO)
        self.assertEqual(gh.paths(), [self.OPEN, self.CLOSED])
        self.assertEqual(
            row_.pulls,
            (
                LinkedPull(
                    number=9,
                    state="merged",
                    updated_at=touch_at,
                    merged_at=merge_at,
                    author="alice",
                ),
            ),
        )
        gated = gate(entry(number=7, kind="fix", row_=row_))
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("fix", "fix", ""))
        self.assertNotIn("merged", gated.reason)

    def test_a_merge_since_the_claim_withdraws_through_the_real_listing(self):
        claim_at = float(calendar.timegm((2026, 11, 8, 12, 0, 0, 0, 0, 0)))
        touch_at = float(calendar.timegm((2026, 11, 9, 12, 0, 0, 0, 0, 0)))
        gh, row_ = self.tracked_row(claim_at, self.TOUCH_ISO, self.TOUCH_ISO)
        self.assertEqual(gh.paths(), [self.OPEN, self.CLOSED])
        self.assertEqual(
            row_.pulls,
            (
                LinkedPull(
                    number=9,
                    state="merged",
                    updated_at=touch_at,
                    merged_at=touch_at,
                    author="alice",
                ),
            ),
        )
        gated = gate(entry(number=7, kind="fix", row_=row_))
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merged", gated.reason)
        self.assertIn("pull #9", gated.reason)


class ReviewThresholdGateTest(unittest.TestCase):
    def reviewed(self, role="reviewer"):
        return {("app", 7): ("drive-r-1", role)}

    def test_a_fix_after_a_lows_only_review_is_merge_ready(self):
        gated = gate(
            entry(kind="fix"),
            finished=self.reviewed(),
            reviews={("app", 7): lows_record()},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_a_start_after_a_lows_only_review_is_merge_ready(self):
        gated = gate(
            entry(),
            finished=self.reviewed(),
            reviews={("app", 7): lows_record()},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_a_review_after_a_lows_only_review_is_merge_ready(self):
        gated = gate(
            entry(kind="review"),
            finished=self.reviewed(),
            reviews={("app", 7): lows_record()},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_a_plain_approve_is_merge_ready(self):
        gated = gate(
            entry(kind="fix"),
            finished=self.reviewed(),
            reviews={
                ("app", 7): {
                    "verdict": "approve",
                    "reviewer": "reviewer-1",
                    "author": "author-1",
                    "findings": [],
                }
            },
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_a_normal_finding_still_opens_a_fix_round(self):
        gated = gate(
            entry(kind="fix"),
            finished=self.reviewed(),
            reviews={("app", 7): normal_record()},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))
        self.assertIn("fresh start", gated.reason)

    def test_a_normal_finding_below_a_high_threshold_is_merge_ready(self):
        gated = gate(
            entry(kind="fix"),
            finished=self.reviewed(),
            reviews={("app", 7): normal_record()},
            fix_threshold="high",
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_a_falsy_threshold_falls_back_to_the_default(self):
        gated = gate(
            entry(kind="fix"),
            finished=self.reviewed(),
            reviews={("app", 7): lows_record()},
            fix_threshold="",
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_an_unset_threshold_grades_against_the_default(self):
        gated = gate(
            entry(kind="fix"),
            finished=self.reviewed(),
            reviews={("app", 7): lows_record()},
            fix_threshold=None,
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_a_block_verdict_still_opens_a_fix_round(self):
        gated = gate(
            entry(kind="fix"),
            finished=self.reviewed(),
            reviews={("app", 7): {"verdict": "block", "findings": []}},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_a_low_threshold_keeps_lows_fixing(self):
        gated = gate(
            entry(kind="fix"),
            finished=self.reviewed(),
            reviews={("app", 7): lows_record()},
            fix_threshold="low",
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_new_work_after_a_lows_review_is_not_merge_ready(self):
        gated = gate(
            entry(kind="review"),
            finished={("app", 7): ("drive-w-2", "worker")},
            reviews={("app", 7): lows_record()},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))

    def test_a_fix_on_a_claimed_row_ignores_the_threshold(self):
        gated = gate(
            entry(kind="fix", row_=row(agent="drive-host-1-x")),
            finished={("app", 7): ("drive-r-1", "reviewer")},
            reviews={("app", 7): lows_record()},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("fix", "fix", ""))

    def test_no_record_keeps_todays_fix_round(self):
        gated = gate(entry(kind="fix"), finished=self.reviewed())
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))


class MissingReviewRecordGateTest(unittest.TestCase):
    def reviewed_ok(self):
        return {("app", 7): ("drive-r-1", "reviewer", "ok")}

    def test_a_start_with_a_finished_reviewer_and_no_record_is_review_missing(self):
        gated = gate(entry(), finished=self.reviewed_ok(), reviews={})
        self.assertEqual((gated.verdict, gated.code), ("skip", "review-missing"))
        self.assertIn("reviewer finished without a review record", gated.reason)
        self.assertIn("review missing", gated.reason)

    def test_review_fix_and_resume_with_no_record_never_open_work(self):
        for kind in ("review", "fix", "resume"):
            with self.subTest(kind=kind):
                gated = gate(entry(kind=kind), finished=self.reviewed_ok(), reviews={})
                self.assertEqual((gated.verdict, gated.code), ("skip", "review-missing"))
                self.assertIn("review missing", gated.reason)

    def test_a_finished_reviewer_with_a_record_stays_merge_ready(self):
        gated = gate(
            entry(),
            finished=self.reviewed_ok(),
            reviews={("app", 7): lows_record()},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "row"))
        self.assertIn("merge-ready", gated.reason)

    def test_a_failed_reviewer_without_a_record_keeps_todays_behavior(self):
        gated = gate(
            entry(kind="fix"),
            finished={("app", 7): ("drive-r-1", "reviewer", "failed")},
            reviews={},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_no_review_map_means_no_missing_record_check(self):
        gated = gate(entry(kind="fix"), finished=self.reviewed_ok())
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_a_pair_without_an_outcome_keeps_todays_behavior(self):
        gated = gate(
            entry(),
            finished={("app", 7): ("drive-r-1", "reviewer")},
            reviews={},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))

    def test_a_kept_claim_never_skips_as_review_missing(self):
        for kind in ("start", "review", "fix", "resume"):
            with self.subTest(kind=kind):
                gated = gate(
                    entry(kind=kind, row_=row(agent="drive-r-1")),
                    finished=self.reviewed_ok(),
                    reviews={},
                )
                self.assertNotEqual(gated.code, "review-missing")

    def test_a_short_finished_entry_reads_as_unreviewed(self):
        gated = gate(entry(), finished={("app", 7): ("drive-r-1",)}, reviews={})
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("start", "start", ""))


class MissingReviewRecordsTest(unittest.TestCase):
    def finished_ok(self):
        return {("app", 7): ("drive-r-1", "reviewer", "ok")}

    def test_an_unheld_open_row_lists_the_finished_reviewer(self):
        found = drive.missing_review_records(self.finished_ok(), {}, {("app", 7): row()})
        self.assertEqual(found, [("app", 7, "drive-r-1")])

    def test_a_kept_claim_lists_nothing(self):
        found = drive.missing_review_records(
            self.finished_ok(), {}, {("app", 7): row(agent="drive-r-1")}
        )
        self.assertEqual(found, [])

    def test_a_closed_row_lists_nothing(self):
        found = drive.missing_review_records(
            self.finished_ok(), {}, {("app", 7): row(state="closed")}
        )
        self.assertEqual(found, [])

    def test_an_external_row_lists_nothing(self):
        found = drive.missing_review_records(
            self.finished_ok(), {}, {("app", 7): row(external=True)}
        )
        self.assertEqual(found, [])

    def test_a_ticket_without_a_row_lists_nothing(self):
        self.assertEqual(drive.missing_review_records(self.finished_ok(), {}, {}), [])

    def test_a_recorded_review_lists_nothing(self):
        found = drive.missing_review_records(
            self.finished_ok(), {("app", 7): lows_record()}, {("app", 7): row()}
        )
        self.assertEqual(found, [])

    def test_a_failed_reviewer_lists_nothing(self):
        finished = {("app", 7): ("drive-r-1", "reviewer", "failed")}
        found = drive.missing_review_records(finished, {}, {("app", 7): row()})
        self.assertEqual(found, [])

    def test_no_review_map_lists_nothing(self):
        found = drive.missing_review_records(self.finished_ok(), None, {("app", 7): row()})
        self.assertEqual(found, [])

    def test_no_finished_map_lists_nothing(self):
        found = drive.missing_review_records(None, {}, {("app", 7): row()})
        self.assertEqual(found, [])

    def test_a_row_outside_the_driven_repos_lists_nothing(self):
        finished = {("foreign", 7): ("drive-r-1", "reviewer", "ok")}
        rows = {("foreign", 7): row(repo="foreign", number=7)}
        found = drive.missing_review_records(finished, {}, rows, driven={"blue": ("app",)})
        self.assertEqual(found, [])

    def test_a_row_inside_the_driven_repos_still_lists(self):
        finished = {("app", 7): ("drive-r-1", "reviewer", "ok")}
        rows = {("app", 7): row(repo="app", number=7)}
        found = drive.missing_review_records(finished, {}, rows, driven={"blue": ("app",)})
        self.assertEqual(found, [("app", 7, "drive-r-1")])

    def test_a_row_outside_a_two_project_union_lists_nothing(self):
        finished = {("third", 7): ("drive-r-1", "reviewer", "ok")}
        rows = {("third", 7): row(repo="third", number=7)}
        found = drive.missing_review_records(
            finished, {}, rows, driven={"blue": ("app",), "green": ("other",)}
        )
        self.assertEqual(found, [])

    def test_a_row_in_the_second_project_repo_still_lists(self):
        finished = {("other", 7): ("drive-r-1", "reviewer", "ok")}
        rows = {("other", 7): row(repo="other", number=7)}
        found = drive.missing_review_records(
            finished, {}, rows, driven={"blue": ("app",), "green": ("other",)}
        )
        self.assertEqual(found, [("other", 7, "drive-r-1")])

    def test_only_unheld_open_rows_list_in_ticket_order(self):
        finished = {
            ("app", 9): ("drive-r-9", "reviewer", "ok"),
            ("app", 7): ("drive-r-1", "reviewer", "ok"),
            ("app", 8): ("drive-r-8", "reviewer", "ok"),
        }
        rows = {
            ("app", 9): row(number=9),
            ("app", 7): row(agent="drive-r-1"),
            ("app", 8): row(number=8),
        }
        self.assertEqual(
            drive.missing_review_records(finished, {}, rows),
            [("app", 8, "drive-r-8"), ("app", 9, "drive-r-9")],
        )

    def test_log_skips_a_row_outside_the_driven_repos(self):
        out = io.StringIO()
        count = drive.log_missing_reviews(
            out,
            {("foreign", 7): ("drive-r-1", "reviewer", "ok")},
            {},
            {("foreign", 7): row(repo="foreign", number=7)},
            driven={"blue": ("app",)},
        )
        self.assertEqual(count, 0)
        self.assertEqual(out.getvalue(), "")


class BlockedByGateTest(unittest.TestCase):
    def blocked(self, extra, states, number=7, repo="app"):
        candidate = drive.GateInput(
            project="blue",
            request=request(repo=repo, number=number),
            row=replace(row(repo=repo, number=number), extra=extra),
            wait=1000.0,
        )
        return gate(candidate, blocked_states=states)

    def test_open_dependency_skips_naming_the_blocker(self):
        gated = self.blocked({"blocked_by": ["app#2"]}, {("app", 2): "open"})
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))
        self.assertIn("blocked by #2", gated.reason)
        self.assertTrue(gated.reason.startswith("app#7:"))

    def test_closed_dependency_proceeds(self):
        gated = self.blocked({"blocked_by": ["app#2"]}, {("app", 2): "closed"})
        self.assertEqual((gated.verdict, gated.code), ("start", ""))

    def test_first_open_dependency_is_named(self):
        gated = self.blocked(
            {"blocked_by": ["app#2", "app#3"]},
            {("app", 2): "closed", ("app", 3): "open"},
        )
        self.assertEqual(gated.verdict, "skip")
        self.assertIn("blocked by #3", gated.reason)

    def test_cross_repository_reference_blocks_fail_closed(self):
        gated = self.blocked({"blocked_by": ["other/repo#5"]}, {("other/repo", 5): "closed"})
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))
        self.assertIn("other/repo#5", gated.reason)

    def test_three_segment_reference_blocks_as_another_repository(self):
        gated = self.blocked({"blocked_by": ["a/b/c#5"]}, {})
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))
        self.assertIn("a/b/c#5 (another repository)", gated.reason)

    def test_unknown_reference_blocks_as_not_found(self):
        gated = self.blocked({"blocked_by": ["app#9"]}, {})
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))
        self.assertIn("blocked by #9", gated.reason)
        self.assertIn("not found", gated.reason)

    def test_raw_blocked_by_blocks_naming_the_text(self):
        gated = self.blocked({"blocked_by": "someday maybe"}, {})
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))
        self.assertIn("someday maybe", gated.reason)

    def test_whole_list_with_a_non_string_entry_blocks(self):
        gated = self.blocked({"blocked_by": [5]}, {})
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))
        self.assertIn("5", gated.reason)

    def test_whole_list_with_an_unresolvable_entry_blocks(self):
        gated = self.blocked({"blocked_by": ["someday"]}, {})
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))
        self.assertIn("someday", gated.reason)

    def test_malformed_blocked_by_blocks_fail_closed(self):
        gated = self.blocked({"blocked_by": 5}, {})
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))

    def test_empty_and_missing_blocked_by_proceed(self):
        self.assertEqual(self.blocked({"blocked_by": []}, {}).verdict, "start")
        self.assertEqual(self.blocked({}, {}).verdict, "start")

    def test_missing_states_map_blocks_fail_closed(self):
        candidate = drive.GateInput(
            project="blue",
            request=request(number=7),
            row=replace(row(number=7), extra={"blocked_by": ["app#2"]}),
            wait=1000.0,
        )
        gated = gate(candidate)
        self.assertEqual((gated.verdict, gated.code), ("skip", "blocked"))
        self.assertIn("blocked by #2", gated.reason)

    def test_plan_names_the_blocker(self):
        gated = self.blocked({"blocked_by": ["app#2"]}, {("app", 2): "open"})
        text = drive.render([gated], label="drive", plan=True)
        self.assertIn("blocked by #2", text)


class FailedWorkerGateTest(unittest.TestCase):
    def test_a_failed_worker_is_resumed_not_reviewed(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker", "failed")},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("resume", "resume", ""))
        self.assertIn("failed", gated.reason)
        self.assertIn("resume 1 of 3", gated.reason)

    def test_a_timed_out_worker_is_resumed_not_reviewed(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker", "timed-out")},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("resume", "resume", ""))
        self.assertIn("timed-out", gated.reason)
        self.assertIn("resume 1 of 3", gated.reason)

    def test_an_ok_worker_is_still_taken_over_by_a_reviewer(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker", "ok")},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))
        self.assertIn("takes over", gated.reason)

    def test_a_stopped_worker_keeps_todays_takeover(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker", "stopped")},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))
        self.assertIn("takes over", gated.reason)

    def test_a_worker_without_an_outcome_keeps_todays_takeover(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker")},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("review", "review", ""))
        self.assertIn("takes over", gated.reason)

    def test_a_failed_reviewer_is_never_a_worker_resume(self):
        gated = gate(
            entry(row_=row(agent="drive-r-1")),
            finished={("app", 7): ("drive-r-1", "reviewer", "failed")},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("already claimed", gated.reason)

    def test_a_failed_entry_for_another_holder_never_resumes(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-9", "worker", "failed")},
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "claim"))
        self.assertIn("already claimed by `drive-w-1`", gated.reason)

    def test_a_failed_worker_in_backoff_waits_for_its_next_try(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker", "failed")},
            worker_resumes={("app", 7): {"agent": "drive-w-1", "count": 1, "at": 1900.0}},
            worker_resume_backoff_s=600,
        )
        self.assertEqual((gated.verdict, gated.code), ("skip", "worker-retry"))
        self.assertIn("resume 2 of 3", gated.reason)
        self.assertIn("next try in 8 min", gated.reason)

    def test_a_failed_worker_past_its_backoff_resumes_again(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker", "failed")},
            worker_resumes={("app", 7): {"agent": "drive-w-1", "count": 1, "at": 1000.0}},
            worker_resume_backoff_s=600,
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("resume", "resume", ""))
        self.assertIn("resume 2 of 3", gated.reason)

    def test_an_exhausted_failed_worker_is_held_for_the_maintainer(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker", "failed")},
            worker_resumes={("app", 7): {"agent": "drive-w-1", "count": 3, "at": 1000.0}},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("resume", "resume", ""))
        self.assertIn("held for the maintainer", gated.reason)

    def test_retries_restart_when_the_holder_changes(self):
        gated = gate(
            entry(row_=row(agent="drive-w-1")),
            finished={("app", 7): ("drive-w-1", "worker", "failed")},
            worker_resumes={("app", 7): {"agent": "drive-w-9", "count": 3, "at": 1000.0}},
        )
        self.assertEqual((gated.verdict, gated.kind, gated.code), ("resume", "resume", ""))
        self.assertIn("resume 1 of 3", gated.reason)


class WorkerResumeStateTest(unittest.TestCase):
    def test_first_failure_plans_the_first_resume(self):
        plan = drive.worker_resume_plan({}, "app", 7, "drive-w-1", now=2000.0)
        self.assertEqual(plan, ("resume", 1))

    def test_a_recent_resume_waits_out_the_backoff(self):
        saved = {("app", 7): {"agent": "drive-w-1", "count": 1, "at": 1900.0}}
        plan = drive.worker_resume_plan(saved, "app", 7, "drive-w-1", now=2000.0, backoff_s=600)
        self.assertEqual(plan, ("wait", 500.0, 2))

    def test_a_spent_budget_is_exhausted(self):
        saved = {("app", 7): {"agent": "drive-w-1", "count": 3, "at": 1000.0}}
        plan = drive.worker_resume_plan(saved, "app", 7, "drive-w-1", now=2000.0)
        self.assertEqual(plan, ("exhausted", 3))

    def test_a_changed_holder_restarts_the_count(self):
        saved = {("app", 7): {"agent": "drive-w-9", "count": 3, "at": 1000.0}}
        plan = drive.worker_resume_plan(saved, "app", 7, "drive-w-1", now=2000.0)
        self.assertEqual(plan, ("resume", 1))

    def test_recording_counts_resumes_per_holder(self):
        saved = drive.record_worker_resume({}, "app", 7, "drive-w-1", now=2000.0)
        self.assertEqual(saved, {("app", 7): {"agent": "drive-w-1", "count": 1, "at": 2000.0}})
        saved = drive.record_worker_resume(saved, "app", 7, "drive-w-1", now=2100.0)
        self.assertEqual(saved[("app", 7)]["count"], 2)
        saved = drive.record_worker_resume(saved, "app", 7, "drive-w-9", now=2200.0)
        self.assertEqual(saved[("app", 7)], {"agent": "drive-w-9", "count": 1, "at": 2200.0})

    def test_pruning_keeps_only_failed_tickets(self):
        saved = {
            ("app", 7): {"agent": "drive-w-1", "count": 1, "at": 2000.0},
            ("app", 8): {"agent": "drive-w-2", "count": 2, "at": 2000.0},
            ("app", 9): {"agent": "drive-w-3", "count": 3, "at": 2000.0},
        }
        finished = {
            ("app", 7): ("drive-w-1", "worker", "failed"),
            ("app", 8): ("drive-w-2", "worker", "ok"),
        }
        pruned = drive.prune_worker_resumes(saved, finished)
        self.assertEqual(pruned, {("app", 7): {"agent": "drive-w-1", "count": 1, "at": 2000.0}})

    def test_state_round_trips_through_a_file(self):
        with tempfile.TemporaryDirectory(prefix="korapy-worker-resumes-") as tmp:
            path = os.path.join(tmp, "resumes.json")
            saved = {("app", 7): {"agent": "drive-w-1", "count": 2, "at": 2000.0}}
            drive.save_worker_resumes(path, saved)
            self.assertEqual(drive.load_worker_resumes(path), saved)

    def test_a_missing_or_corrupt_file_reads_empty(self):
        with tempfile.TemporaryDirectory(prefix="korapy-worker-resumes-") as tmp:
            missing = os.path.join(tmp, "missing.json")
            self.assertEqual(drive.load_worker_resumes(missing), {})
            corrupt = os.path.join(tmp, "corrupt.json")
            with open(corrupt, "w", encoding="utf-8") as handle:
                handle.write("not json")
            self.assertEqual(drive.load_worker_resumes(corrupt), {})

    def test_only_failed_and_timed_out_count_as_worker_failures(self):
        self.assertTrue(drive.worker_failed_outcome("failed"))
        self.assertTrue(drive.worker_failed_outcome("timed-out"))
        self.assertFalse(drive.worker_failed_outcome("ok"))
        self.assertFalse(drive.worker_failed_outcome("stopped"))
        self.assertFalse(drive.worker_failed_outcome(None))

    def test_limits_keep_ints_and_fall_back_on_anything_else(self):
        self.assertEqual(drive.worker_limit(3, 9), 3)
        self.assertEqual(drive.worker_limit(0, 9), 0)
        for bad in (True, False, "3", 3.0, None):
            self.assertEqual(drive.worker_limit(bad, 9), 9)


class BlindStreakTest(unittest.TestCase):
    """The consecutive-blind-load count the load gate fails closed on.

    Pure step over the prior count and the fresh reading, plus the
    once-a-pass state file beside the other drive state: a readable
    load clears the run, a blind one extends it, and a missing or
    broken counter reads as no run, so the count self-heals on the
    next recorded pass.
    """

    def test_a_reading_clears_the_run(self):
        self.assertEqual(drive.next_unknown_streak(2, 0.4), 0)
        self.assertEqual(drive.next_unknown_streak(0, 0.4), 0)

    def test_a_blind_reading_extends_the_run(self):
        self.assertEqual(drive.next_unknown_streak(0, None), 1)
        self.assertEqual(drive.next_unknown_streak(2, None), 3)

    def test_an_unusable_prior_count_starts_a_new_run(self):
        for bad in (True, "2", 2.0, -1, None):
            with self.subTest(prior=bad):
                self.assertEqual(drive.next_unknown_streak(bad, None), 1)

    def test_state_round_trips_through_a_file(self):
        with tempfile.TemporaryDirectory(prefix="korapy-load-unknown-") as tmp:
            path = os.path.join(tmp, "streak.json")
            drive.save_unknown_streak(path, 2)
            self.assertEqual(drive.load_unknown_streak(path), 2)

    def test_a_missing_or_corrupt_file_reads_no_run(self):
        with tempfile.TemporaryDirectory(prefix="korapy-load-unknown-") as tmp:
            missing = os.path.join(tmp, "missing.json")
            self.assertEqual(drive.load_unknown_streak(missing), 0)
            corrupt = os.path.join(tmp, "corrupt.json")
            with open(corrupt, "w", encoding="utf-8") as handle:
                handle.write("not json")
            self.assertEqual(drive.load_unknown_streak(corrupt), 0)

    def test_an_unusable_file_reads_no_run(self):
        with tempfile.TemporaryDirectory(prefix="korapy-load-unknown-") as tmp:
            for bad in ('"streak"', "[1]", '{"unknown_passes": true}', '{"unknown_passes": -1}'):
                path = os.path.join(tmp, "streak.json")
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(bad)
                with self.subTest(doc=bad):
                    self.assertEqual(drive.load_unknown_streak(path), 0)

    def test_the_streak_path_is_the_only_join(self):
        self.assertEqual(
            drive.unknown_streak_path(),
            os.path.join(drive.paths.state_dir(), drive.UNKNOWN_STREAK_NAME),
        )


class ReviewCommitReadyTest(unittest.TestCase):
    def test_matching_tips_mean_no_commit(self):
        self.assertEqual(drive.review_commit_cause("abc", "abc"), "the branch has no commit")

    def test_a_missing_tip_is_unreadable(self):
        self.assertEqual(drive.review_commit_cause("", "abc"), "the branch tip is unreadable")

    def test_a_missing_base_is_unreadable(self):
        self.assertEqual(drive.review_commit_cause("abc", ""), "the branch tip is unreadable")

    def test_a_moved_tip_is_ready(self):
        self.assertIsNone(drive.review_commit_cause("abc", "def"))

    def test_the_resume_note_names_the_failure_and_committing_first(self):
        message = drive.worker_resume_message("app", 7, "failed")
        self.assertIn("failed", message)
        self.assertIn("Commit", message)
        self.assertIn("app#7", message)


if __name__ == "__main__":
    unittest.main()
