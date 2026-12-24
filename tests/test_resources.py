"""Host resource budgets: the pure admission decision over CPU, memory and pids.

Plain data in, a verdict with a reason string out, shaped like
``admission.admit``: no subprocess, no clock reads, no state dir. Every
refusal names its level (host, project or role cost) with the numbers, and
every refusal maps to exit 75 at the launch seam. Configuration mistakes
raise ``LimitsError`` (exit 4).
"""

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from korapy import pressure as P
from korapy import prompts
from korapy import resources as R

NOW = 1_000_000.0

WORKER = {"cpu_m": 1000, "memory_mb": 2048, "pids": 100}
REVIEWER = {"cpu_m": 500, "memory_mb": 1024, "pids": 50}


def triple(cpu_m=0, memory_mb=0, pids=0):
    return {"cpu_m": cpu_m, "memory_mb": memory_mb, "pids": pids}


def req(project="web", role="worker"):
    return R.Request(project=project, role=role)


def limits(
    host=(8000, 16000, 4096), projects=None, roles=None, foreign=(), gone_s=600.0, pressure=None
):
    if host is not None:
        host = triple(*host)
    if roles is None:
        roles = {"worker": dict(WORKER), "reviewer": dict(REVIEWER)}
    kwargs = {}
    if pressure is not None:
        kwargs["pressure"] = pressure
    return R.Limits(
        host=host,
        projects=dict(projects or {}),
        roles=dict(roles),
        foreign=list(foreign),
        gone_s=gone_s,
        **kwargs,
    )


def charged(total=(0, 0, 0), by_project=None):
    return R.Charged(
        total=triple(*total),
        by_project={name: triple(*used) for name, used in (by_project or {}).items()},
    )


def claim(name="desktop", cpu_m=0, memory_mb=0, pids=0, at=NOW):
    return {"name": name, "cpu_m": cpu_m, "memory_mb": memory_mb, "pids": pids, "claimed_at": at}


class UnsetHost(unittest.TestCase):
    def test_no_host_budget_passes_everything(self):
        verdict = R.admit(req(), charged((8000, 16000, 4096)), limits(host=None), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertIn("no host budget", verdict.reason)

    def test_no_host_budget_warns_instead_of_enforcing(self):
        verdict = R.admit(req("web", "worker"), charged(), limits(host=None), NOW)
        self.assertTrue(verdict.allowed)
        self.assertTrue(verdict.reason)


class EmptyHost(unittest.TestCase):
    def test_an_empty_host_allows_a_start(self):
        verdict = R.admit(req(), charged(), limits(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertTrue(verdict.reason)

    def test_an_unknown_project_reads_floor_zero_and_no_ceiling(self):
        verdict = R.admit(req("newcomer"), charged(), limits(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_an_unknown_project_gets_a_default_weight_share(self):
        host = limits(host=(1000, 16000, 4096))
        verdict = R.admit(req("newcomer"), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertIn("1000", verdict.reason)

    def test_an_unknown_role_is_a_configuration_error(self):
        with self.assertRaises(R.LimitsError) as caught:
            R.admit(req("web", "auditor"), charged(), limits(), NOW)
        self.assertIn("auditor", str(caught.exception))
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_the_verdict_carries_the_numbers_it_was_decided_from(self):
        verdict = R.admit(
            req(),
            charged(total=(1000, 2048, 100), by_project={"web": (1000, 2048, 100)}),
            limits(),
            NOW,
        )
        self.assertEqual(verdict.charged, R.Usage(1000, 2048, 100))
        self.assertEqual(verdict.project, R.Usage(1000, 2048, 100))
        self.assertEqual(verdict.cost, R.Usage(1000, 2048, 100))


class RoleCosts(unittest.TestCase):
    def test_a_cheaper_role_fits_where_the_worker_does_not(self):
        host = limits(host=(2000, 16000, 4096))
        load = charged(total=(1500, 0, 0), by_project={"web": (1500, 0, 0)})
        refused = R.admit(req("web", "worker"), load, host, NOW)
        self.assertEqual((refused.allowed, refused.code), (False, "project-share"))
        self.assertIn("2000", refused.reason)
        allowed = R.admit(req("web", "reviewer"), load, host, NOW)
        self.assertEqual((allowed.allowed, allowed.code), (True, "ok"))

    def test_a_charge_exactly_at_the_share_is_allowed(self):
        host = limits(host=(2000, 16000, 4096))
        load = charged(total=(1000, 0, 0), by_project={"web": (1000, 0, 0)})
        verdict = R.admit(req("web", "reviewer"), load, host, NOW)
        self.assertTrue(verdict.allowed)
        self.assertIn("2000", verdict.reason)

    def test_a_charge_bigger_than_the_pool_is_a_role_cost_refusal(self):
        host = limits(host=(800, 16000, 4096))
        verdict = R.admit(req("web", "worker"), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "role-cost"))
        self.assertIn("1000", verdict.reason)
        self.assertIn("800", verdict.reason)

    def test_a_role_cost_refusal_names_the_memory_dimension(self):
        host = limits(host=(64000, 1000, 4096))
        verdict = R.admit(req("web", "worker"), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "role-cost"))
        self.assertIn("memory_mb", verdict.reason)


class Floors(unittest.TestCase):
    def host(self):
        return limits(
            projects={"a": {"weight": 1, "cpu_floor_m": 4000}, "b": {"weight": 1}},
        )

    def test_below_its_floor_a_project_starts_past_a_full_pool(self):
        load = charged(total=(8000, 0, 0), by_project={"b": (8000, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertIn("4000", verdict.reason)

    def test_at_its_floor_a_project_waits_for_a_full_pool(self):
        load = charged(total=(8000, 0, 0), by_project={"a": (4000, 0, 0), "b": (4000, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))
        self.assertIn("8000", verdict.reason)
        self.assertIn("4000", verdict.reason)

    def test_a_project_without_a_floor_waits_for_a_full_pool(self):
        load = charged(total=(8000, 0, 0), by_project={"a": (8000, 0, 0)})
        verdict = R.admit(req("b"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))

    def test_a_zero_weight_keeps_only_its_floor(self):
        floors = {"weight": 0, "cpu_floor_m": 500, "memory_floor_mb": 1024, "pids_floor": 50}
        host = limits(projects={"a": floors, "b": {"weight": 1}})
        allowed = R.admit(req("a", "reviewer"), charged(), host, NOW)
        self.assertEqual((allowed.allowed, allowed.code), (True, "ok"))
        refused = R.admit(req("a", "worker"), charged(), host, NOW)
        self.assertEqual((refused.allowed, refused.code), (False, "project-share"))
        self.assertIn("500", refused.reason)


class Ceilings(unittest.TestCase):
    def host(self):
        return limits(projects={"a": {"weight": 1, "cpu_ceiling_m": 1000}})

    def test_a_project_at_its_ceiling_is_refused(self):
        load = charged(total=(1000, 0, 0), by_project={"a": (1000, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-ceiling"))
        self.assertIn("1000", verdict.reason)
        self.assertIn("ceiling", verdict.reason)

    def test_a_charge_exactly_at_the_ceiling_is_allowed(self):
        verdict = R.admit(req("a"), charged(), self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_ceiling_caps_the_weight_share(self):
        load = charged(total=(500, 0, 0), by_project={"a": (500, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-ceiling"))


class Weights(unittest.TestCase):
    def host(self):
        return limits(projects={"a": {"weight": 3}, "b": {"weight": 1}})

    def test_the_remainder_splits_by_weight(self):
        load = charged(total=(5000, 0, 0), by_project={"a": (5000, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertIn("6000", verdict.reason)

    def test_one_unit_past_the_weight_share_is_refused(self):
        load = charged(total=(5001, 0, 0), by_project={"a": (5001, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("6000", verdict.reason)

    def test_the_small_share_gets_only_its_quarter(self):
        load = charged(total=(1000, 0, 0), by_project={"b": (1000, 0, 0)})
        verdict = R.admit(req("b"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        over = charged(total=(1001, 0, 0), by_project={"b": (1001, 0, 0)})
        refused = R.admit(req("b"), over, self.host(), NOW)
        self.assertEqual((refused.allowed, refused.code), (False, "project-share"))
        self.assertIn("2000", refused.reason)


class HostFull(unittest.TestCase):
    def host(self):
        return limits(projects={"a": {"weight": 3}, "b": {"weight": 1}})

    def test_neighbors_fill_the_pool_but_not_the_share(self):
        load = charged(total=(8000, 0, 0), by_project={"a": (3000, 0, 0), "b": (5000, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))
        self.assertIn("8000", verdict.reason)

    def test_total_plus_cost_exactly_at_available_is_allowed(self):
        load = charged(total=(7000, 0, 0), by_project={"a": (0, 0, 0), "b": (7000, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_one_unit_past_available_is_host_full(self):
        load = charged(total=(7001, 0, 0), by_project={"a": (0, 0, 0), "b": (7001, 0, 0)})
        verdict = R.admit(req("a"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))

    def test_a_full_memory_pool_names_memory(self):
        host = limits(
            host=(64000, 3000, 4096),
            projects={"a": {"weight": 3}, "b": {"weight": 1}},
        )
        load = charged(total=(0, 3000, 0), by_project={"b": (0, 3000, 0)})
        verdict = R.admit(req("a"), load, host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))
        self.assertIn("memory_mb", verdict.reason)
        self.assertIn("3000", verdict.reason)


class Reserve(unittest.TestCase):
    """`reserve` slots and their matching memory never go to fresh starts.

    A fresh request keeps one whole same-sized agent free (the count
    and every resource dimension), while a resume at the same point
    is still admitted. With the reserve at `0` the gate reads exactly
    as before.
    """

    def test_a_fresh_start_keeps_one_matching_memory_free(self):
        host = limits(host=(8000, 3000, 4096))
        verdict = R.admit(req(), charged(), host, NOW, fresh=True, reserve=1)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))
        self.assertIn("reserve", verdict.reason)
        self.assertIn("memory_mb", verdict.reason)

    def test_a_resume_is_admitted_where_a_fresh_start_is_refused(self):
        host = limits(host=(8000, 3000, 4096))
        verdict = R.admit(req(), charged(), host, NOW, fresh=False, reserve=1)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_zero_reserve_reads_as_before(self):
        host = limits(host=(8000, 3000, 4096))
        verdict = R.admit(req(), charged(), host, NOW, fresh=True, reserve=0)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_the_reserve_wins_over_the_floor(self):
        host = limits(
            host=(8000, 4000, 4096),
            projects={
                "a": {"weight": 1, "cpu_floor_m": 1000, "memory_floor_mb": 1000},
                "b": {"weight": 1},
            },
            roles={"small": {"cpu_m": 100, "memory_mb": 100, "pids": 10}},
        )
        load = charged(
            total=(7900, 3500, 0),
            by_project={"a": (500, 500, 0), "b": (7400, 3000, 0)},
        )
        verdict = R.admit(req("a", "small"), load, host, NOW, fresh=True, reserve=1)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))
        self.assertIn("reserve", verdict.reason)

    def test_a_bad_reserve_is_a_configuration_error(self):
        for bad in (-1, True, 2.5, "1"):
            with self.subTest(reserve=bad):
                with self.assertRaises(R.LimitsError) as caught:
                    R.admit(req(), charged(), limits(), NOW, fresh=True, reserve=bad)
                self.assertIn("reserve", str(caught.exception).lower())
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_a_bad_fresh_flag_is_a_configuration_error(self):
        with self.assertRaises(R.LimitsError):
            R.admit(req(), charged(), limits(), NOW, fresh="yes", reserve=1)


class ShareReserve(unittest.TestCase):
    """Ticket 2214: reviews and resumes outrank fresh starts in a full share.

    Five fresh workers fill a project's whole share while the host pool
    still has room. Today the reviewer and the send-back resume are
    refused with `project-share` exactly like a fresh start, and the
    fresh start that follows a freed slot wins the share again. The
    `reserve_for_resumes` slice must hold inside the share too: a fresh
    start waits past it, while a resume, fix or review may use it, up
    to the reserve. With the reserve at `0` the gate reads as before.
    """

    def host(self):
        return limits(
            host=(8000, 64000, 4096),
            projects={"web": {"weight": 1}, "other": {"weight": 1}},
        )

    def full(self):
        # web's 4000 cpu_m share held by four fresh workers; the pool
        # still has room, so only the share binds.
        return charged(
            total=(5000, 10240, 500),
            by_project={"web": (4000, 8192, 400), "other": (1000, 2048, 100)},
        )

    def freed(self):
        # One web worker finished: 3000 of the 4000 share used.
        return charged(
            total=(4000, 8192, 400),
            by_project={"web": (3000, 6144, 300), "other": (1000, 2048, 100)},
        )

    def test_a_reviewer_is_admitted_when_the_share_is_full_of_fresh_workers(self):
        verdict = R.admit(
            req("web", "reviewer"), self.full(), self.host(), NOW, fresh=False, reserve=1
        )
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_resume_is_admitted_when_the_share_is_full_of_fresh_workers(self):
        verdict = R.admit(
            req("web", "worker"), self.full(), self.host(), NOW, fresh=False, reserve=1
        )
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_second_waiter_past_the_reserve_is_refused(self):
        used = charged(
            total=(5500, 11264, 550),
            by_project={"web": (4500, 9216, 450), "other": (1000, 2048, 100)},
        )
        verdict = R.admit(req("web", "reviewer"), used, self.host(), NOW, fresh=False, reserve=1)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))

    def test_a_fresh_start_is_refused_past_the_reserved_share(self):
        verdict = R.admit(
            req("web", "worker"), self.freed(), self.host(), NOW, fresh=True, reserve=1
        )
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("reserve", verdict.reason)
        self.assertIn("admission.reserve_for_resumes", verdict.reason)

    def test_a_fresh_over_cap_refusal_omits_the_reserve_band(self):
        verdict = R.admit(
            req("web", "worker"), self.full(), self.host(), NOW, fresh=True, reserve=1
        )
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertNotIn("reserve", verdict.reason)

    def test_a_fresh_start_below_the_reserved_share_is_admitted(self):
        roomy = charged(
            total=(3000, 6144, 300),
            by_project={"web": (2000, 4096, 200), "other": (1000, 2048, 100)},
        )
        verdict = R.admit(req("web", "worker"), roomy, self.host(), NOW, fresh=True, reserve=1)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_fresh_start_fits_an_empty_small_share(self):
        tiny = limits(
            host=(3000, 8000, 4096),
            projects={"web": {"weight": 1}, "other": {"weight": 1}},
        )
        # Web's share is 1500 cpu_m: one worker fits, two do not, so the
        # holdback must not wedge the first fresh start.
        first = R.admit(req("web", "worker"), charged(), tiny, NOW, fresh=True, reserve=1)
        self.assertEqual((first.allowed, first.code), (True, "ok"))
        running = charged(total=(1000, 2048, 100), by_project={"web": (1000, 2048, 100)})
        second = R.admit(req("web", "worker"), running, tiny, NOW, fresh=True, reserve=1)
        self.assertEqual((second.allowed, second.code), (False, "project-share"))

    def test_zero_reserve_reads_as_before(self):
        refused = R.admit(
            req("web", "reviewer"), self.full(), self.host(), NOW, fresh=False, reserve=0
        )
        self.assertEqual((refused.allowed, refused.code), (False, "project-share"))
        self.assertNotIn("reserve", refused.reason)
        admitted = R.admit(
            req("web", "worker"), self.freed(), self.host(), NOW, fresh=True, reserve=0
        )
        self.assertEqual((admitted.allowed, admitted.code), (True, "ok"))

    def test_a_ceiling_still_caps_a_waiter(self):
        capped = limits(
            host=(8000, 64000, 4096),
            projects={"web": {"weight": 1, "cpu_ceiling_m": 4000}, "other": {"weight": 1}},
        )
        verdict = R.admit(req("web", "reviewer"), self.full(), capped, NOW, fresh=False, reserve=1)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-ceiling"))

    def test_the_share_refusal_names_the_holders(self):
        holders = {
            "web": [
                ("my-repo", 13, "worker"),
                ("my-repo", 12, "worker"),
                ("my-repo", 14, "reviewer"),
                ("", 0, "worker"),
            ]
        }
        overrun = charged(
            total=(5500, 11264, 550),
            by_project={"web": (4500, 9216, 450), "other": (1000, 2048, 100)},
        )
        verdict = R.admit(
            req("web", "reviewer"),
            overrun,
            self.host(),
            NOW,
            fresh=False,
            reserve=1,
            holders=holders,
        )
        # Overrun past the reserve: one reviewer too many.
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("my-repo#12 (worker)", verdict.reason)
        self.assertIn("my-repo#13 (worker)", verdict.reason)
        self.assertIn("my-repo#14 (reviewer)", verdict.reason)
        self.assertIn("no ticket (worker)", verdict.reason)
        self.assertLess(
            verdict.reason.index("my-repo#12 (worker)"),
            verdict.reason.index("my-repo#13 (worker)"),
        )
        self.assertNotIn("korapy-agent", verdict.reason)

    def test_mapping_holders_name_the_same_holders(self):
        holders = {
            "web": [
                {"repo": "my-repo", "number": 13, "role": "worker"},
                {"repo": "my-repo", "number": 12, "role": "worker"},
                {"repo": "my-repo", "number": 14, "role": "reviewer"},
                {"repo": "", "number": 0, "role": "worker"},
            ]
        }
        overrun = charged(
            total=(5500, 11264, 550),
            by_project={"web": (4500, 9216, 450), "other": (1000, 2048, 100)},
        )
        verdict = R.admit(
            req("web", "reviewer"),
            overrun,
            self.host(),
            NOW,
            fresh=False,
            reserve=1,
            holders=holders,
        )
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("my-repo#12 (worker)", verdict.reason)
        self.assertIn("my-repo#13 (worker)", verdict.reason)
        self.assertIn("my-repo#14 (reviewer)", verdict.reason)
        self.assertIn("no ticket (worker)", verdict.reason)

    def test_no_holders_names_no_holders(self):
        verdict = R.admit(
            req("web", "reviewer"), self.full(), self.host(), NOW, fresh=False, reserve=0
        )
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertNotIn("holders", verdict.reason)

    def test_a_bad_holders_shape_is_a_configuration_error(self):
        for bad in ("web", {"web": "my-repo#12"}, {"web": [("my-repo", "12", "worker")]}):
            with self.subTest(holders=bad):
                with self.assertRaises(R.LimitsError) as caught:
                    R.admit(
                        req("web", "reviewer"),
                        self.full(),
                        self.host(),
                        NOW,
                        fresh=False,
                        reserve=1,
                        holders=bad,
                    )
                self.assertIn("holder", str(caught.exception).lower())


class FloorBypassDimensions(unittest.TestCase):
    def host(self):
        return limits(
            host=(8000, 4000, 4096),
            projects={
                "a": {"weight": 1, "cpu_floor_m": 1000, "memory_floor_mb": 1000},
                "b": {"weight": 1},
            },
            roles={"small": {"cpu_m": 100, "memory_mb": 100, "pids": 10}},
        )

    def test_below_floor_in_every_full_dimension_starts(self):
        load = charged(
            total=(8000, 3500, 0),
            by_project={"a": (500, 500, 0), "b": (7500, 3000, 0)},
        )
        verdict = R.admit(req("a", "small"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_above_floor_in_a_full_dimension_waits(self):
        load = charged(
            total=(8000, 4000, 0),
            by_project={"a": (2000, 1500, 0), "b": (6000, 2500, 0)},
        )
        verdict = R.admit(req("a", "small"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))

    def test_below_floor_in_the_only_full_dimension_starts(self):
        load = charged(
            total=(8000, 3500, 0),
            by_project={"a": (500, 1500, 0), "b": (7500, 2000, 0)},
        )
        verdict = R.admit(req("a", "small"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_exactly_at_floor_in_a_full_pool_waits(self):
        load = charged(
            total=(8000, 3500, 0),
            by_project={"a": (1000, 500, 0), "b": (7000, 3000, 0)},
        )
        verdict = R.admit(req("a", "small"), load, self.host(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "host-full"))


class ForeignClaims(unittest.TestCase):
    def host(self, foreign):
        projects = {"web": {"weight": 1}, "other": {"weight": 1}}
        return limits(projects=projects, foreign=foreign)

    def test_a_live_claim_subtracts_from_the_pool(self):
        host = self.host([claim(cpu_m=6000, memory_mb=11000)])
        verdict = R.admit(req(), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertIn("1000", verdict.reason)

    def test_one_unit_past_the_claim_remainder_is_refused(self):
        host = self.host([claim(cpu_m=6002, memory_mb=11000)])
        verdict = R.admit(req(), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("999", verdict.reason)

    def test_an_expired_claim_frees_the_pool(self):
        host = self.host([claim(cpu_m=8000, memory_mb=16000, at=NOW - 601.0)])
        verdict = R.admit(req(), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_claim_exactly_at_the_staleness_bound_still_counts(self):
        host = self.host([claim(cpu_m=8000, memory_mb=16000, at=NOW - 600.0)])
        verdict = R.admit(req(), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "role-cost"))

    def test_a_cost_exactly_at_the_shrunk_pool_is_allowed(self):
        host = limits(
            projects={"web": {"weight": 1}},
            foreign=[claim(cpu_m=7000, memory_mb=11000)],
        )
        verdict = R.admit(req(), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_cost_one_unit_past_the_shrunk_pool_is_role_cost(self):
        host = limits(
            projects={"web": {"weight": 1}},
            foreign=[claim(cpu_m=7001, memory_mb=11000)],
        )
        verdict = R.admit(req(), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "role-cost"))

    def test_a_claim_past_the_pool_refuses_as_role_cost(self):
        host = self.host([claim(cpu_m=7500, memory_mb=15000)])
        verdict = R.admit(req(), charged(), host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "role-cost"))
        self.assertIn("7500", verdict.reason)

    def test_missing_claimed_at_reads_as_the_shared_default(self):
        self.assertEqual(R.ForeignClaim(name="desktop").claimed_at, R.DEFAULT_CLAIMED_AT)
        parsed = R._claim({"name": "desktop"}, "foreign claim 9")
        self.assertEqual(parsed.claimed_at, R.DEFAULT_CLAIMED_AT)


class PlainData(unittest.TestCase):
    def test_plain_mappings_admit_like_constructors(self):
        verdict = R.admit(
            {"project": "web", "role": "worker"},
            {"total": triple(1000, 2048, 100), "by_project": {"web": triple(1000, 2048, 100)}},
            {
                "host": triple(8000, 16000, 4096),
                "projects": {"web": {"weight": 1}},
                "roles": {"worker": dict(WORKER)},
                "foreign": [],
                "gone_s": 600.0,
            },
            NOW,
        )
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_constructors_admit_like_plain_mappings(self):
        host = R.Limits(
            host=R.Usage(8000, 16000, 4096),
            projects={"web": R.Share(weight=1)},
            roles={"worker": R.Usage(**WORKER)},
            foreign=[R.ForeignClaim(name="desktop", cpu_m=100, claimed_at=NOW)],
            gone_s=600.0,
        )
        load = R.Charged(total=R.Usage(), by_project={})
        verdict = R.admit(R.Request(project="web", role="worker"), load, host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))


class ValidateLimits(unittest.TestCase):
    def check(self, make, *fragments):
        with self.assertRaises(R.LimitsError) as caught:
            R.validate_limits(make())
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))

    def test_valid_limits_pass(self):
        R.validate_limits(limits())
        R.validate_limits(limits(host=None))
        R.validate_limits(
            limits(
                host=(1000, 2000, 100),
                projects={"a": {"weight": 0, "cpu_floor_m": 500}},
            )
        )

    def test_a_zero_weight_with_a_floor_is_allowed(self):
        R.validate_limits(limits(projects={"a": {"weight": 0, "cpu_floor_m": 500}}))

    def test_bad_numbers_name_themselves(self):
        self.check(lambda: limits(host=(-1, 16000, 4096)), "-1", "cpu_m")
        self.check(lambda: limits(projects={"a": {"cpu_floor_m": -1}}), "-1", "cpu_floor_m")
        self.check(lambda: limits(projects={"a": {"cpu_ceiling_m": -1}}), "-1", "cpu_ceiling_m")
        self.check(lambda: limits(projects={"a": {"weight": -1}}), "-1", "weight")
        self.check(lambda: limits(roles={"worker": {"cpu_m": -1}}), "-1", "cpu_m")
        self.check(lambda: limits(foreign=[claim(cpu_m=-1)]), "-1", "cpu_m")
        self.check(lambda: limits(gone_s=-1.0), "-1", "gone_s")

    def test_a_floor_above_its_ceiling_names_both(self):
        self.check(
            lambda: limits(projects={"a": {"cpu_floor_m": 2000, "cpu_ceiling_m": 1000}}),
            "2000",
            "1000",
        )

    def test_floors_summing_above_the_host_name_the_sum(self):
        self.check(
            lambda: limits(projects={"a": {"cpu_floor_m": 5000}, "b": {"cpu_floor_m": 4000}}),
            "9000",
            "8000",
        )

    def test_a_malformed_claim_names_itself(self):
        self.check(lambda: limits(foreign=[{"name": "", "claimed_at": NOW}]), "name")
        self.check(lambda: limits(foreign=[{"name": "x", "claimed_at": "soon"}]), "claimed_at")

    def test_the_error_is_a_configuration_error(self):
        self.assertEqual(R.LimitsError.exit_code, 4)


class NonMappingTables(unittest.TestCase):
    MISSING = object()

    def table(self, projects=MISSING, roles=MISSING, foreign=MISSING):
        if projects is self.MISSING:
            projects = {"web": {"weight": 1}}
        if roles is self.MISSING:
            roles = {"worker": dict(WORKER)}
        if foreign is self.MISSING:
            foreign = []
        return {
            "host": triple(8000, 16000, 4096),
            "projects": projects,
            "roles": roles,
            "foreign": foreign,
            "gone_s": 600.0,
        }

    def test_non_mapping_projects_are_a_limits_error(self):
        for bad in ([], ["web"], "web", 5, None):
            with self.subTest(projects=bad):
                with self.assertRaises(R.LimitsError):
                    R.validate_limits(self.table(projects=bad))
                with self.assertRaises(R.LimitsError):
                    R.admit(req(), charged(), self.table(projects=bad), NOW)
                with self.assertRaises(R.LimitsError):
                    R.share_cap(self.table(projects=bad), "web", NOW)
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_non_mapping_roles_are_a_limits_error(self):
        for bad in ([], ["worker"], "worker", 5, None):
            with self.subTest(roles=bad):
                with self.assertRaises(R.LimitsError):
                    R.validate_limits(self.table(roles=bad))
                with self.assertRaises(R.LimitsError):
                    R.admit(req(), charged(), self.table(roles=bad), NOW)
                with self.assertRaises(R.LimitsError):
                    R.share_cap(self.table(roles=bad), "web", NOW)
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_direct_limits_with_list_tables_refuse_at_construction(self):
        host = triple(8000, 16000, 4096)
        good_projects: Any = {"web": {"weight": 1}}
        good_roles: Any = {"worker": dict(WORKER)}
        bad_projects: tuple[Any, ...] = ([], ["web"])
        bad_roles: tuple[Any, ...] = ([], ["worker"])
        for bad in bad_projects:
            with self.subTest(projects=bad):
                with self.assertRaises(R.LimitsError):
                    R.Limits(host=host, projects=bad, roles=dict(good_roles))
        for bad in bad_roles:
            with self.subTest(roles=bad):
                with self.assertRaises(R.LimitsError):
                    R.Limits(host=host, projects=dict(good_projects), roles=bad)
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_non_mapping_foreign_is_a_limits_error(self):
        bad_values: tuple[Any, ...] = (5, "x", [1], {"name": "desk"})
        for bad in bad_values:
            with self.subTest(foreign=bad):
                with self.assertRaises(R.LimitsError):
                    R.validate_limits(self.table(foreign=bad))
                with self.assertRaises(R.LimitsError):
                    R.admit(req(), charged(), self.table(foreign=bad), NOW)
                with self.assertRaises(R.LimitsError):
                    R.share_cap(self.table(foreign=bad), "web", NOW)
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_direct_limits_with_bad_foreign_refuses_at_construction(self):
        host = triple(8000, 16000, 4096)
        bad_values: tuple[Any, ...] = (5, "x", [1], {"name": "desk"})
        for bad in bad_values:
            with self.subTest(foreign=bad):
                with self.assertRaises(R.LimitsError):
                    R.Limits(
                        host=host,
                        projects={"web": {"weight": 1}},
                        roles={"worker": dict(WORKER)},
                        foreign=bad,
                    )
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_none_foreign_reads_as_empty(self):
        none: Any = None
        made = R.Limits(
            host=triple(8000, 16000, 4096),
            projects={"web": {"weight": 1}},
            roles={"worker": dict(WORKER)},
            foreign=none,
        )
        self.assertEqual(made.foreign, [])
        R.validate_limits(made)
        R.validate_limits(self.table(foreign=None))

    def test_tuple_and_claim_entries_are_accepted(self):
        entry = {"name": "desk", "cpu_m": 100, "claimed_at": NOW}
        tupled: Any = (dict(entry),)
        made = R.Limits(
            host=triple(8000, 16000, 4096),
            projects={"web": {"weight": 1}},
            roles={"worker": dict(WORKER)},
            foreign=tupled,
        )
        self.assertEqual(made.foreign, [entry])
        R.validate_limits(made)
        R.validate_limits(
            self.table(foreign=[R.ForeignClaim(name="desk", cpu_m=100, claimed_at=NOW)])
        )


class Join(unittest.TestCase):
    def base(self, host=(8000, 16000, 4096)):
        return R.Limits(
            host=R.Usage(*host) if host is not None else None,
            roles={"worker": R.Usage(**WORKER)},
            gone_s=600.0,
        )

    def test_shares_and_claims_join_into_one_limits(self):
        joined = R.join(
            self.base(),
            {"web": {"weight": 1, "cpu_floor_m": 500}},
            [{"name": "desk", "cpu_m": 100, "claimed_at": NOW}],
            where="config.toml",
        )
        self.assertEqual(joined.host, R.Usage(8000, 16000, 4096))
        self.assertEqual(joined.projects["web"].cpu_floor_m, 500)
        self.assertEqual(len(joined.foreign), 1)
        R.validate_limits(joined)

    def test_a_missing_share_reads_as_floor_zero(self):
        joined = R.join(self.base(), {"web": None}, [], where="config.toml")
        self.assertEqual(joined.projects["web"], R.Share())

    def test_floors_at_the_host_pass(self):
        R.join(self.base(), {"a": {"cpu_floor_m": 8000}}, [], where="config.toml")

    def test_floors_above_the_host_name_the_file_and_key(self):
        with self.assertRaisesRegex(R.settings.SettingsError, r"config\.toml.*cpu_m") as caught:
            R.join(
                self.base(),
                {"a": {"cpu_floor_m": 5000}, "b": {"cpu_floor_m": 4000}},
                [],
                where="config.toml",
            )
        message = str(caught.exception)
        self.assertIn("9000", message)
        self.assertIn("8000", message)

    def test_no_host_budget_skips_the_floor_sum(self):
        joined = R.join(self.base(host=None), {"a": {"cpu_floor_m": 5000}}, [], where="c")
        self.assertIsNone(joined.host)

    def test_a_floor_above_its_ceiling_is_still_a_limits_error(self):
        with self.assertRaises(R.LimitsError):
            R.join(
                self.base(),
                {"a": {"cpu_floor_m": 2000, "cpu_ceiling_m": 1000}},
                [],
                where="config.toml",
            )

    def test_non_list_foreign_is_a_limits_error(self):
        bad_values: tuple[Any, ...] = (5, "x", [1])
        for bad in bad_values:
            with self.subTest(foreign=bad):
                with self.assertRaises(R.LimitsError):
                    R.join(self.base(), {"web": {"weight": 1}}, bad, where="config.toml")
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_an_admit_on_joined_limits_enforces_the_share(self):
        joined = R.join(
            self.base(host=(2000, 16000, 4096)),
            {"web": {"weight": 1}},
            [],
            where="config.toml",
        )
        load = charged(total=(1500, 0, 0), by_project={"web": (1500, 0, 0)})
        verdict = R.admit(req("web", "worker"), load, joined, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))


class ShareCap(unittest.TestCase):
    def test_no_host_budget_reads_as_no_share(self):
        self.assertIsNone(R.share_cap(limits(host=None), "web", NOW))

    def test_an_empty_host_splits_nothing_yet(self):
        cap = R.share_cap(limits(), "web", NOW)
        assert cap is not None
        self.assertEqual((cap.cpu_m, cap.memory_mb, cap.pids), (8000, 16000, 4096))

    def test_the_remainder_splits_by_weight(self):
        host = limits(projects={"a": {"weight": 3}, "b": {"weight": 1}})
        cap = R.share_cap(host, "a", NOW)
        assert cap is not None
        self.assertEqual(cap.cpu_m, 6000)

    def test_a_floor_is_kept_and_a_ceiling_caps(self):
        host = limits(projects={"a": {"weight": 1, "cpu_floor_m": 500, "cpu_ceiling_m": 1000}})
        cap = R.share_cap(host, "a", NOW)
        assert cap is not None
        self.assertEqual(cap.cpu_m, 1000)

    def test_a_live_foreign_claim_shrinks_the_share(self):
        host = limits(
            projects={"a": {"weight": 1}},
            foreign=[claim(cpu_m=6000, memory_mb=11000)],
        )
        cap = R.share_cap(host, "a", NOW)
        assert cap is not None
        self.assertEqual(cap.cpu_m, 2000)

    def test_an_unknown_project_gets_the_default_weight(self):
        host = limits(host=(1000, 16000, 4096), projects={"a": {"weight": 1}})
        cap = R.share_cap(host, "newcomer", NOW)
        assert cap is not None
        self.assertEqual(cap.cpu_m, 500)

    def test_a_negative_gone_s_is_a_configuration_error(self):
        bad = limits()
        with self.assertRaises(R.LimitsError):
            R.share_cap(R.Limits(host=bad.host, gone_s=-1.0), "web", NOW)


def zeroed(**overrides):
    """The resolver output for a project that reserves nothing: no weight, no floor."""
    share = {
        "weight": 0,
        "cpu_floor_m": 0,
        "memory_floor_mb": 0,
        "pids_floor": 0,
        "cpu_ceiling_m": None,
        "memory_ceiling_mb": None,
        "pids_ceiling": None,
    }
    share.update(overrides)
    return share


class ZeroShareSplit(unittest.TestCase):
    """The split with one zeroed project: the other keeps the whole budget.

    A ceiling-0 project takes no weighted share and no floor: the
    derivation divides the host budget among the projects that can
    start agents, and the zeroed project's own cap is zero.
    """

    def table(self, projects):
        return limits(host=(3000, 8000, 512), projects=projects)

    def test_a_two_project_split_gives_the_other_the_whole_budget(self):
        host = self.table({"web": {"weight": 1}, "shadow": zeroed()})
        cap = R.share_cap(host, "web", NOW)
        assert cap is not None
        self.assertEqual((cap.cpu_m, cap.memory_mb, cap.pids), (3000, 8000, 512))

    def test_the_zeroed_project_caps_at_zero(self):
        host = self.table({"web": {"weight": 1}, "shadow": zeroed()})
        cap = R.share_cap(host, "shadow", NOW)
        assert cap is not None
        self.assertEqual((cap.cpu_m, cap.memory_mb, cap.pids), (0, 0, 0))

    def test_a_floored_split_still_gives_the_other_the_whole_budget(self):
        host = self.table(
            {
                "web": {"weight": 1, "cpu_floor_m": 500, "memory_floor_mb": 1024},
                "shadow": zeroed(),
            }
        )
        joined = R.join(
            host, {name: host.projects[name] for name in host.projects}, (), where="here"
        )
        cap = R.share_cap(joined, "web", NOW)
        assert cap is not None
        self.assertEqual((cap.cpu_m, cap.memory_mb, cap.pids), (3000, 8000, 512))

    def test_the_other_project_may_fill_the_whole_budget(self):
        host = self.table({"web": {"weight": 1}, "shadow": zeroed()})
        verdict = R.admit(
            req("web"), charged((2000, 5000, 100), {"web": (2000, 5000, 100)}), host, NOW
        )
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_launch_under_a_zero_share_is_refused(self):
        host = self.table({"web": {"weight": 1}, "shadow": zeroed()})
        verdict = R.admit(req("shadow"), charged(), host, NOW)
        self.assertFalse(verdict.allowed)


class Codes(unittest.TestCase):
    def test_codes_are_stable_strings(self):
        self.assertEqual(
            (R.OK, R.HOST_FULL, R.PROJECT_SHARE, R.PROJECT_CEILING, R.ROLE_COST),
            ("ok", "host-full", "project-share", "project-ceiling", "role-cost"),
        )
        self.assertEqual(R.PRESSURE, "pressure")


def hot(load_per_cpu=8.0, mem_available_pct=50.0):
    return {"load_per_cpu": load_per_cpu, "mem_available_pct": mem_available_pct}


class Saturated(unittest.TestCase):
    def test_a_saturated_host_refuses_while_shares_are_free(self):
        verdict = R.admit(req(), charged(), limits(), NOW, pressure=hot())
        self.assertEqual((verdict.allowed, verdict.code), (False, "pressure"))
        self.assertIn("load", verdict.reason)

    def test_low_memory_refuses_and_names_memory(self):
        verdict = R.admit(req(), charged(), limits(), NOW, pressure=hot(0.2, 3.0))
        self.assertEqual((verdict.allowed, verdict.code), (False, "pressure"))
        self.assertIn("MemAvailable", verdict.reason)

    def test_an_unknown_reading_never_blocks(self):
        verdict = R.admit(
            req(),
            charged(),
            limits(),
            NOW,
            pressure={"load_per_cpu": None, "mem_available_pct": None},
        )
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_no_reading_is_an_unknown_reading(self):
        verdict = R.admit(req(), charged(), limits(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_saturation_waits_even_below_the_floor(self):
        poor = limits(projects={"web": {"weight": 1, "cpu_floor_m": 7000}})
        verdict = R.admit(req(), charged((8000, 16000, 4096)), poor, NOW, pressure=hot())
        self.assertEqual((verdict.allowed, verdict.code), (False, "pressure"))

    def test_no_host_budget_passes_a_saturated_host(self):
        verdict = R.admit(req(), charged(), limits(host=None), NOW, pressure=hot())
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_lax_thresholds_admit_a_hot_host(self):
        lax = limits()
        lax = R.Limits(
            host=lax.host,
            projects=lax.projects,
            roles=lax.roles,
            foreign=lax.foreign,
            gone_s=lax.gone_s,
            pressure={"max_load_per_cpu": 16.0, "min_mem_available_pct": 1.0},
        )
        verdict = R.admit(req(), charged(), lax, NOW, pressure=hot())
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_garbage_reading_is_a_configuration_error(self):
        with self.assertRaises(R.LimitsError) as caught:
            R.admit(req(), charged(), limits(), NOW, pressure={"load_per_cpu": "hot"})
        self.assertIn("pressure", str(caught.exception))


class PressureCaps(unittest.TestCase):
    def test_defaults_are_conservative(self):
        caps = R.caps()
        self.assertEqual((caps.max_load_per_cpu, caps.min_mem_available_pct), (2.0, 10.0))

    def test_limits_without_caps_read_as_defaults(self):
        verdict = R.admit(req(), charged(), limits(), NOW, pressure=hot(1.0, 50.0))
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_a_zero_max_is_a_configuration_error(self):
        with self.assertRaises(R.LimitsError):
            R.validate_limits(limits(pressure={"max_load_per_cpu": 0}))

    def test_a_negative_min_is_a_configuration_error(self):
        with self.assertRaises(R.LimitsError):
            R.validate_limits(limits(pressure={"min_mem_available_pct": -1.0}))

    def test_a_min_above_a_hundred_is_a_configuration_error(self):
        with self.assertRaises(R.LimitsError):
            R.validate_limits(limits(pressure={"min_mem_available_pct": 101.0}))

    def test_a_non_number_is_a_configuration_error(self):
        with self.assertRaises(R.LimitsError):
            R.validate_limits(limits(pressure={"max_load_per_cpu": "lots"}))


LOADAVG = "0.80 0.60 0.45 2/500 12345\n"
MEMINFO = "MemTotal:        8000000 kB\nMemFree:         1000000 kB\nMemAvailable:    4400000 kB\n"


class PressureParse(unittest.TestCase):
    def test_load_per_cpu_and_mem_pct(self):
        reading = R.parse_pressure(LOADAVG, MEMINFO, 2)
        self.assertEqual(reading.load_per_cpu, 0.4)
        self.assertEqual(reading.mem_available_pct, 55.0)
        self.assertFalse(reading.saturated)

    def test_saturation_over_load_or_under_mem(self):
        over = R.parse_pressure("5.00 0.10 0.10 1/100 1\n", MEMINFO, 2)
        self.assertTrue(over.saturated)
        under = R.parse_pressure(LOADAVG, MEMINFO.replace("4400000", "400000"), 2)
        self.assertTrue(under.saturated)

    def test_thresholds_are_explicit(self):
        reading = R.parse_pressure(
            LOADAVG, MEMINFO, 2, max_load_per_cpu=0.1, min_mem_available_pct=99.0
        )
        self.assertTrue(reading.saturated)

    def test_missing_files_read_unknown_never_saturated(self):
        for missing in (
            (None, MEMINFO, 2),
            (LOADAVG, None, 2),
            ("garbage\n", MEMINFO, 2),
            (LOADAVG, "MemTotal: nope\n", 2),
            (LOADAVG, MEMINFO, None),
            (LOADAVG, MEMINFO, 0),
        ):
            with self.subTest(missing=missing):
                reading = R.parse_pressure(*missing)
                self.assertFalse(reading.saturated)
                if missing[0] is None or missing[0] == "garbage\n":
                    self.assertIsNone(reading.load_per_cpu)
                if missing[1] is None or "nope" in (missing[1] or ""):
                    self.assertIsNone(reading.mem_available_pct)
                if not missing[2]:
                    self.assertIsNone(reading.load_per_cpu)

    def test_stall_files_are_informational_only(self):
        reading = R.parse_pressure(
            LOADAVG,
            MEMINFO,
            2,
            cpu_stall="some avg10=1.50 avg60=0.20 avg300=0.05 total=123\n",
            memory_stall=None,
        )
        self.assertEqual(reading.cpu_some_avg10, 1.5)
        self.assertIsNone(reading.memory_some_avg10)
        self.assertFalse(reading.saturated)

    def test_host_facts_ride_the_same_reading(self):
        reading = R.parse_pressure(LOADAVG, MEMINFO, 2)
        self.assertEqual(reading.ncpu, 2)
        self.assertEqual(reading.load_1min, 0.8)
        self.assertEqual(reading.mem_total_mb, round(8000000 / 1024, 1))
        self.assertEqual(reading.mem_available_mb, round(4400000 / 1024, 1))

    def test_host_facts_read_unknown_without_a_source(self):
        reading = R.parse_pressure("garbage\n", "MemTotal: nope\n", None)
        self.assertIsNone(reading.ncpu)
        self.assertIsNone(reading.load_1min)
        self.assertIsNone(reading.mem_total_mb)
        self.assertIsNone(reading.mem_available_mb)
        self.assertFalse(reading.saturated)

    def test_meminfo_without_available_leaves_absolutes_unknown(self):
        reading = R.parse_pressure(LOADAVG, "MemTotal: 8000000 kB\n", 2)
        self.assertIsNone(reading.mem_available_pct)
        self.assertIsNone(reading.mem_total_mb)
        self.assertIsNone(reading.mem_available_mb)

    def test_negative_available_reads_unknown_everywhere(self):
        meminfo = "MemTotal: 8000000 kB\nMemAvailable: -4 kB\n"
        reading = R.parse_pressure(LOADAVG, meminfo, 2)
        self.assertIsNone(reading.mem_available_pct)
        self.assertIsNone(reading.mem_total_mb)
        self.assertIsNone(reading.mem_available_mb)

    def test_non_positive_total_reads_unknown_everywhere(self):
        for meminfo in (
            "MemTotal: -8000000 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 0 kB\nMemAvailable: 4400000 kB\n",
        ):
            with self.subTest(meminfo=meminfo):
                reading = R.parse_pressure(LOADAVG, meminfo, 2)
                self.assertIsNone(reading.mem_available_pct)
                self.assertIsNone(reading.mem_total_mb)
                self.assertIsNone(reading.mem_available_mb)

    def test_dict_carries_the_host_facts(self):
        found = R.pressure_dict(R.parse_pressure(LOADAVG, MEMINFO, 2))
        self.assertEqual(
            {key: found[key] for key in ("ncpu", "load_1min")},
            {"ncpu": 2, "load_1min": 0.8},
        )
        self.assertEqual(found["mem_total_mb"], round(8000000 / 1024, 1))
        self.assertEqual(found["mem_available_mb"], round(4400000 / 1024, 1))

    def test_dict_rejects_a_non_integer_ncpu(self):
        with self.assertRaises(R.LimitsError):
            R.pressure_dict({"saturated": False, "ncpu": 2.5})

    def test_nonfinite_loadavg_reads_unknown_everywhere(self):
        for loadavg in (
            "nan 0.60 0.45 2/500 12345\n",
            "inf 0.60 0.45 2/500 12345\n",
            "-inf 0.60 0.45 2/500 12345\n",
            "1e999 0.60 0.45 2/500 12345\n",
        ):
            with self.subTest(loadavg=loadavg):
                reading = R.parse_pressure(loadavg, MEMINFO, 2)
                self.assertIsNone(reading.load_per_cpu)
                self.assertIsNone(reading.load_1min)
                self.assertFalse(reading.saturated)
                self.assertEqual(reading.mem_available_pct, 55.0)
                self.assertEqual(R.load_per_cpu(loadavg, 2), None)

    def test_nonfinite_stall_reads_unknown(self):
        for token in ("nan", "inf", "-inf", "1e999", "", "x"):
            stall = f"some avg10={token} avg60=1.00 total=1\nfull avg10=3.00 total=1\n"
            with self.subTest(token=token):
                reading = R.parse_pressure(LOADAVG, MEMINFO, 2, cpu_stall=stall, memory_stall=stall)
                self.assertIsNone(reading.cpu_some_avg10)
                self.assertIsNone(reading.memory_some_avg10)
                self.assertIsNone(R.pressure_dict(reading)["cpu_some_avg10"])
        for stall in ("", None):
            with self.subTest(stall=stall):
                self.assertIsNone(R._some_avg10(stall))
        self.assertEqual(R._some_avg10("some avg10=2.50 avg60=1.00\nfull avg10=1.00\n"), 2.5)

    def test_per_cpu_matches_the_load_per_cpu_resolver(self):
        loadavgs = [
            LOADAVG,
            "8.016 0.10 0.10 1/100 1\n",
            "garbage\n",
            "",
            None,
            "nan 0.60 0.45 2/500 12345\n",
            "inf 0.60 0.45 2/500 12345\n",
            "-inf 0.60 0.45 2/500 12345\n",
            "1e999 0.60 0.45 2/500 12345\n",
        ]
        for ncpu in (4, 2, 1, 0, None, True):
            for loadavg in loadavgs:
                with self.subTest(loadavg=loadavg, ncpu=ncpu):
                    reading = R.parse_pressure(loadavg, MEMINFO, ncpu)
                    self.assertEqual(reading.load_per_cpu, R.load_per_cpu(loadavg, ncpu))

    def test_parse_pressure_derives_per_cpu_from_its_parsed_locals(self):
        with mock.patch.object(R, "load_per_cpu", side_effect=AssertionError("reparsed")):
            reading = R.parse_pressure("8.016 0.10 0.10 1/100 1\n", MEMINFO, 4)
        self.assertEqual(reading.load_per_cpu, 2.0)

    def test_meminfo_pct_reads_through_the_pressure_percent_resolver(self):
        with mock.patch.object(P, "_parse_meminfo", return_value=42.5) as percent:
            self.assertEqual(R._meminfo_pct(MEMINFO), 42.5)
            percent.assert_called_once_with(MEMINFO)


class ReadPressure(unittest.TestCase):
    def test_reads_through_the_injected_reader(self):
        files = {
            R.LOADAVG_PATH: LOADAVG,
            R.MEMINFO_PATH: MEMINFO,
            R.PRESSURE_CPU_PATH: "some avg10=0.10 avg60=0.05 avg300=0.01 total=9\n",
            R.PRESSURE_MEMORY_PATH: "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
        }
        reading, notes = R.read_pressure(read=files.__getitem__, cpu_count=2)
        self.assertEqual(reading.load_per_cpu, 0.4)
        self.assertEqual(reading.mem_available_pct, 55.0)
        self.assertEqual(reading.cpu_some_avg10, 0.1)
        self.assertEqual(notes, [])

    def test_unreadable_files_read_unknown_with_notes(self):
        def read(path):
            raise OSError(f"cannot read {path}")

        reading, notes = R.read_pressure(read=read, cpu_count=2)
        self.assertIsNone(reading.load_per_cpu)
        self.assertIsNone(reading.mem_available_pct)
        self.assertFalse(reading.saturated)
        self.assertEqual(len(notes), 2)
        self.assertTrue(all("cannot read" in note for note in notes))

    def test_absent_stall_files_are_quiet(self):
        files = {R.LOADAVG_PATH: LOADAVG, R.MEMINFO_PATH: MEMINFO}

        def read(path):
            if path in files:
                return files[path]
            raise FileNotFoundError(path)

        reading, notes = R.read_pressure(read=read, cpu_count=2)
        self.assertIsNone(reading.cpu_some_avg10)
        self.assertEqual(notes, [])

    def test_the_default_reader_closes_the_files(self):
        # The suite guard fails this test when a file stays open.
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (("loadavg", LOADAVG), ("meminfo", MEMINFO), ("cpu", "")):
                Path(tmp, name).write_text(text, encoding="utf-8")
            with (
                mock.patch.object(R, "LOADAVG_PATH", os.path.join(tmp, "loadavg")),
                mock.patch.object(R, "MEMINFO_PATH", os.path.join(tmp, "meminfo")),
                mock.patch.object(R, "PRESSURE_CPU_PATH", os.path.join(tmp, "cpu")),
                mock.patch.object(R, "PRESSURE_MEMORY_PATH", os.path.join(tmp, "absent")),
            ):
                reading, notes = R.read_pressure(cpu_count=2)
        self.assertEqual((reading.load_per_cpu, reading.mem_available_pct), (0.4, 55.0))
        self.assertEqual(notes, [])


class SliceUseParse(unittest.TestCase):
    def test_parses_the_three_leaf_files(self):
        measured = R.parse_slice_use("12582912\n", "8\n", "usage_usec 5000\n")
        self.assertEqual(
            (measured.memory_mb, measured.pids, measured.cpu_usage_usec), (12.0, 8, 5000)
        )

    def test_missing_or_garbage_reads_unknown(self):
        measured = R.parse_slice_use(None, "garbage\n", "no counter here\n")
        self.assertIsNone(measured.memory_mb)
        self.assertIsNone(measured.pids)
        self.assertIsNone(measured.cpu_usage_usec)

    def test_cpu_stat_finds_usage_among_other_lines(self):
        measured = R.parse_slice_use(None, None, "user_usec 1\nusage_usec 42\nsystem_usec 2\n")
        self.assertEqual(measured.cpu_usage_usec, 42)


class ReadSliceUse(unittest.TestCase):
    def test_reads_the_leaf_dir_through_the_reader(self):
        files = {
            "/slice/memory.current": "2097152\n",
            "/slice/pids.current": "3\n",
            "/slice/cpu.stat": "usage_usec 7000\n",
        }
        measured, notes = R.read_slice_use("/slice", read=files.__getitem__)
        self.assertEqual(
            (measured.memory_mb, measured.pids, measured.cpu_usage_usec), (2.0, 3, 7000)
        )
        self.assertEqual(notes, [])

    def test_missing_leaf_dir_reads_unknown_with_notes(self):
        def read(path):
            raise OSError(f"cannot read {path}")

        measured, notes = R.read_slice_use("/slice", read=read)
        self.assertIsNone(measured.memory_mb)
        self.assertIsNone(measured.pids)
        self.assertIsNone(measured.cpu_usage_usec)
        self.assertEqual(len(notes), 3)
        self.assertTrue(all("cannot read" in note for note in notes))

    def test_the_default_reader_closes_the_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, R.PIDS_CURRENT).write_text("3\n", encoding="utf-8")
            measured, notes = R.read_slice_use(tmp)
        self.assertEqual(measured.pids, 3)
        self.assertEqual(len(notes), 2)


class CapacityReport(unittest.TestCase):
    def test_report_shape_matches_the_golden_file(self):
        import json
        import os

        report = R.capacity_report(
            host_budget=triple(8000, 16000, 4096),
            charged=charged(
                (2500, 5120, 120), {"proj-a": (2000, 4096, 100), "proj-b": (500, 1024, 20)}
            ),
            pressure=R.Pressure(load_per_cpu=0.4, mem_available_pct=55.0, saturated=False),
        )
        golden = os.path.join(os.path.dirname(__file__), "golden", "capacity-report.json")
        with open(golden, encoding="utf-8") as handle:
            self.assertEqual(report, json.load(handle))

    def test_report_carries_its_schema_version(self):
        report = R.capacity_report(host_budget=None, charged=charged(), pressure=R.Pressure())
        self.assertEqual(report["schema_version"], R.REPORT_SCHEMA_VERSION)
        self.assertIsNone(report["host_budget"])
        self.assertEqual(
            report["pressure"],
            {
                "load_per_cpu": None,
                "mem_available_pct": None,
                "saturated": False,
                "cpu_some_avg10": None,
                "memory_some_avg10": None,
                "ncpu": None,
                "load_1min": None,
                "mem_total_mb": None,
                "mem_available_mb": None,
            },
        )

    def test_by_project_is_sorted(self):
        report = R.capacity_report(
            host_budget=None,
            charged=charged((0, 0, 0), {"b": (1, 1, 1), "a": (2, 2, 2)}),
            pressure={"load_per_cpu": None, "mem_available_pct": None, "saturated": False},
        )
        self.assertEqual(list(report["by_project"]), ["a", "b"])


class ChargeLiveUnits(unittest.TestCase):
    """The shared charged-usage sum the gate and the snapshot both read.

    Live means listed by the manager: a registry entry whose unit is
    gone holds no share, so a crash frees the pool at once. A unit
    counts for the project its ticket names, else the project whose
    listing owns it, never an empty name.
    """

    ROLES = {
        "worker": {"cpu_m": 1000, "memory_mb": 2048, "pids": 100},
        "reviewer": {"cpu_m": 500, "memory_mb": 1024, "pids": 50},
    }

    def test_a_crashed_agent_holds_no_share(self):
        rows = [
            (
                {
                    "id": "pa-lib-5",
                    "role": "worker",
                    "ticket": {"project": "proj-a", "repo": "lib", "number": 5},
                },
                "live",
            )
        ]
        charged, per_unit = R.charge_live_units(rows, {"proj-a": []}, {"proj-a"}, self.ROLES)
        self.assertEqual(charged.total, R.Usage())
        self.assertEqual(charged.by_project, {})
        self.assertEqual(per_unit, {})

    def test_a_live_agent_without_a_ticket_pays_its_prefix_owner(self):
        rows = [({"id": "pb-web-3", "role": "reviewer", "ticket": None}, "live")]
        charged, per_unit = R.charge_live_units(
            rows, {"proj-b": ["pb-web-3"]}, {"proj-a", "proj-b"}, self.ROLES
        )
        self.assertEqual(charged.total, R.Usage(500, 1024, 50))
        self.assertEqual(charged.by_project, {"proj-b": R.Usage(500, 1024, 50)})
        self.assertNotIn("", charged.by_project)
        self.assertEqual(per_unit, {"pb-web-3": ("proj-b", R.Usage(500, 1024, 50))})

    def test_a_ticket_naming_no_registered_project_pays_the_listing_owner(self):
        rows = [
            (
                {
                    "id": "pb-web-3",
                    "role": "worker",
                    "ticket": {"project": "ghost", "repo": "web", "number": 3},
                },
                "live",
            )
        ]
        charged, _per_unit = R.charge_live_units(
            rows, {"proj-b": ["pb-web-3"]}, {"proj-b"}, self.ROLES
        )
        self.assertEqual(charged.by_project, {"proj-b": R.Usage(1000, 2048, 100)})

    def test_a_ticket_naming_a_project_pays_that_project(self):
        rows = [
            (
                {
                    "id": "pb-web-3",
                    "role": "worker",
                    "ticket": {"project": "proj-a", "repo": "web", "number": 3},
                },
                "live",
            )
        ]
        charged, _per_unit = R.charge_live_units(
            rows, {"proj-b": ["pb-web-3"]}, {"proj-a", "proj-b"}, self.ROLES
        )
        self.assertEqual(charged.by_project, {"proj-a": R.Usage(1000, 2048, 100)})

    def test_an_unpriced_role_charges_zero_but_still_attributes(self):
        rows = [({"id": "pa-lib-5", "role": "bogus", "ticket": None}, "live")]
        charged, _per_unit = R.charge_live_units(
            rows, {"proj-a": ["pa-lib-5"]}, {"proj-a"}, self.ROLES
        )
        self.assertEqual(charged.total, R.Usage())
        self.assertEqual(charged.by_project, {"proj-a": R.Usage()})

    def test_a_missing_role_is_priced_as_the_default_role(self):
        rows = [({"id": "pa-lib-5", "ticket": None}, "live")]
        charged, _per_unit = R.charge_live_units(
            rows, {"proj-a": ["pa-lib-5"]}, {"proj-a"}, self.ROLES
        )
        self.assertEqual(charged.total, R.Usage(1000, 2048, 100))

    def test_a_tuple_listing_charges_like_a_list(self):
        rows = [({"id": "pa-lib-5", "role": "worker", "ticket": None}, "live")]
        charged, _per_unit = R.charge_live_units(
            rows, {"proj-a": ("pa-lib-5",)}, {"proj-a"}, self.ROLES
        )
        self.assertEqual(charged.total, R.Usage(1000, 2048, 100))

    def test_a_non_sequence_listing_is_a_limits_error(self):
        rows = [({"id": "pa-lib-5", "role": "worker", "ticket": None}, "live")]
        for bad in (None, 5, "pa-lib-5", ["pa-lib-5", 7], ("pa-lib-5", None)):
            with self.subTest(listing=bad):
                with self.assertRaises(R.LimitsError):
                    R.charge_live_units(rows, {"proj-a": bad}, {"proj-a"}, self.ROLES)
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_non_mapping_roles_are_a_limits_error(self):
        rows = [({"id": "pa-lib-5", "role": "worker", "ticket": None}, "live")]
        for bad in (None, [], "worker", [("worker", dict(WORKER))]):
            with self.subTest(roles=bad):
                with self.assertRaises(R.LimitsError):
                    R.charge_live_units(rows, {"proj-a": ["pa-lib-5"]}, {"proj-a"}, bad)
        self.assertEqual(R.LimitsError.exit_code, 4)


class HolderDisplayRole(unittest.TestCase):
    """The display-safe role string, distinct from the drive reviewer lookup."""

    ROLES = {
        "worker": {"cpu_m": 1000, "memory_mb": 2048, "pids": 100},
        "reviewer": {"cpu_m": 500, "memory_mb": 1024, "pids": 50},
    }

    def test_a_string_role_reads_as_is(self):
        self.assertEqual(R.holder_display_role({"role": "worker"}), "worker")
        self.assertEqual(R.holder_display_role({"role": "bogus"}), "bogus")

    def test_a_missing_or_falsy_role_reads_as_the_default_role(self):
        self.assertEqual(R.holder_display_role({}), prompts.DEFAULT_ROLE)
        self.assertEqual(R.holder_display_role({"role": ""}), prompts.DEFAULT_ROLE)
        self.assertEqual(R.holder_display_role({"role": None}), prompts.DEFAULT_ROLE)

    def test_a_truthy_non_string_role_reads_as_an_unknown_role(self):
        role = R.holder_display_role({"role": 5})
        self.assertIsInstance(role, str)
        self.assertTrue(role)
        self.assertIn("unknown role", role)
        with self.assertRaises(R.LimitsError):
            R.role_charge(dict(self.ROLES), role)

    def test_resources_exposes_no_bare_holder_role(self):
        self.assertFalse(hasattr(R, "holder_role"))


class LiveUnitsByOwner(unittest.TestCase):
    """The one listing the gate and the snapshot intersect the registry with."""

    PREFIX_A = "pa-"
    PREFIX_B = "pb-"

    def list_fn(self, table):
        def fake(prefix):
            return table.get(prefix, [])

        return fake

    def test_lists_live_well_formed_units_per_owner(self):
        table = {
            self.PREFIX_A: [
                ("pa-lib-5", "active", "running"),
                ("pa-db-7", "failed", "failed"),
                ("pa-noise", "active", "running"),
            ],
            self.PREFIX_B: [("pb-web-3", "activating", "start")],
        }
        self.assertEqual(
            R.live_units_by_owner(
                [("proj-a", self.PREFIX_A), ("proj-b", self.PREFIX_B)],
                "proj-a",
                self.PREFIX_A,
                self.list_fn(table),
            ),
            {"proj-a": ["pa-lib-5"], "proj-b": ["pb-web-3"]},
        )

    def test_every_registered_project_gets_a_key(self):
        self.assertEqual(
            R.live_units_by_owner(
                [("proj-a", self.PREFIX_A), ("proj-b", self.PREFIX_B)],
                "proj-a",
                self.PREFIX_A,
                self.list_fn({}),
            ),
            {"proj-a": [], "proj-b": []},
        )

    def test_an_unregistered_fallback_is_keyed_by_project_name(self):
        table = {self.PREFIX_B: [("pb-web-3", "active", "running")]}
        self.assertEqual(
            R.live_units_by_owner(
                [("proj-a", self.PREFIX_A)],
                "other",
                self.PREFIX_B,
                self.list_fn(table),
            ),
            {"proj-a": [], "other": ["pb-web-3"]},
        )

    def test_an_already_listed_prefix_is_never_read_twice(self):
        calls = []

        def fake(prefix):
            calls.append(prefix)
            return [(self.PREFIX_A + "lib-5", "active", "running")]

        self.assertEqual(
            R.live_units_by_owner(
                [("proj-a", self.PREFIX_A), ("proj-b", self.PREFIX_B)],
                "pa-",
                self.PREFIX_A,
                fake,
            ),
            {"proj-a": ["pa-lib-5"], "proj-b": []},
        )
        self.assertEqual(sorted(calls), [self.PREFIX_A, self.PREFIX_B])


class RequestDefaults(unittest.TestCase):
    def test_a_role_less_request_is_priced_as_the_default_role(self):
        with mock.patch.object(prompts, "DEFAULT_ROLE", "reviewer"):
            verdict = R.admit({"project": "web"}, charged(), limits(), NOW)
        self.assertEqual(verdict.cost, R.Usage(500, 1024, 50))

    def test_a_role_less_request_mapping_names_the_default_role(self):
        self.assertEqual(
            R._request({"project": "web"}),
            R.Request(project="web", role=prompts.DEFAULT_ROLE),
        )

    def test_an_explicit_empty_role_is_not_coerced_to_the_default(self):
        self.assertEqual(
            R._request({"project": "web", "role": ""}),
            R.Request(project="web", role=""),
        )

    def test_an_explicit_empty_role_is_a_configuration_error(self):
        with self.assertRaises(R.LimitsError) as caught:
            R.admit({"project": "web", "role": ""}, charged(), limits(), NOW)
        self.assertIn("unknown role", str(caught.exception))
        self.assertEqual(R.LimitsError.exit_code, 4)


class CapacityReportShape(unittest.TestCase):
    def test_a_non_mapping_by_project_is_a_limits_error(self):
        bad_inputs: tuple[Any, ...] = (["proj-a"], "proj-a", 5, 0, "", [], False, None)
        for bad in bad_inputs:
            with self.subTest(by_project=bad):
                with self.assertRaises(R.LimitsError):
                    R.capacity_report(
                        host_budget=None,
                        charged={
                            "total": triple(),
                            "by_project": bad,
                        },
                        pressure=R.Pressure(),
                    )
                with self.assertRaises(R.LimitsError):
                    R.capacity_report(
                        host_budget=None,
                        charged=R.Charged(total=R.Usage(), by_project=bad),
                        pressure=R.Pressure(),
                    )
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_a_missing_by_project_reads_empty(self):
        report = R.capacity_report(
            host_budget=None, charged={"total": triple()}, pressure=R.Pressure()
        )
        self.assertEqual(report["by_project"], {})
        self.assertEqual(report["charged"], triple())

    def test_a_non_boolean_saturated_is_a_limits_error(self):
        bad_inputs: tuple[Any, ...] = ("false", "true", 0, 1, None)
        for bad in bad_inputs:
            with self.subTest(saturated=bad):
                with self.assertRaises(R.LimitsError):
                    R.capacity_report(
                        host_budget=None,
                        charged=charged(),
                        pressure={"load_per_cpu": None, "saturated": bad},
                    )
                with self.assertRaises(R.LimitsError):
                    R.capacity_report(
                        host_budget=None,
                        charged=charged(),
                        pressure=R.Pressure(saturated=bad),
                    )

    def test_real_booleans_and_a_missing_flag_stay_valid(self):
        for good in (True, False):
            with self.subTest(saturated=good):
                report = R.capacity_report(
                    host_budget=None,
                    charged=charged(),
                    pressure={"saturated": good},
                )
                self.assertIs(report["pressure"]["saturated"], good)
        report = R.capacity_report(
            host_budget=None, charged=charged(), pressure={"load_per_cpu": None}
        )
        self.assertIs(report["pressure"]["saturated"], False)


class BorrowIdleShare(unittest.TestCase):
    """A project's share is a guarantee, not a ceiling.

    Projects with no startable candidate in the pass lend their unused
    share to a project that has one, up to the borrower's ceiling and
    the host budget. A project with a startable candidate never lends,
    so floors stay protected. The idle set is plain data in, like
    every other admit input.
    """

    def two_projects(self, **over):
        projects = {"web": {"weight": 1}, "other": {"weight": 1}}
        projects.update(over)
        return limits(host=(8000, 16000, 4096), projects=projects)

    def test_an_idle_neighbors_unused_share_is_borrowable(self):
        host = self.two_projects()
        load = charged(total=(4000, 0, 0), by_project={"web": (4000, 0, 0)})
        refused = R.admit(req("web", "worker"), load, host, NOW)
        self.assertEqual((refused.allowed, refused.code), (False, "project-share"))
        verdict = R.admit(req("web", "worker"), load, host, NOW, idle={"other"})
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertIn("borrowed", verdict.reason)

    def test_two_busy_projects_hold_their_shares(self):
        host = self.two_projects()
        load = charged(total=(6000, 0, 0), by_project={"web": (4000, 0, 0), "other": (2000, 0, 0)})
        verdict = R.admit(req("web", "worker"), load, host, NOW, idle=set())
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("4000", verdict.reason)
        self.assertNotIn("borrowed", verdict.reason)

    def test_a_floor_under_pressure_is_never_borrowed_from(self):
        host = limits(
            host=(8000, 16000, 4096),
            projects={
                "web": {"weight": 1, "cpu_floor_m": 1000},
                "other": {"weight": 1, "cpu_floor_m": 3000},
            },
        )
        # Shares split the remainder after the floors: web 3000, other 5000.
        load = charged(total=(5000, 0, 0), by_project={"web": (3000, 0, 0), "other": (2000, 0, 0)})
        # Other sits below its floor with a startable candidate, so it is
        # not idle: web stays refused even though the host has room.
        verdict = R.admit(req("web", "worker"), load, host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("3000", verdict.reason)

    def test_borrowing_stops_at_the_borrowers_ceiling(self):
        host = self.two_projects(web={"weight": 1, "cpu_ceiling_m": 3500})
        load = charged(total=(3000, 0, 0), by_project={"web": (3000, 0, 0)})
        verdict = R.admit(req("web", "worker"), load, host, NOW, idle={"other"})
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-ceiling"))

    def test_borrowing_stops_at_the_host_budget(self):
        host = self.two_projects()
        live = claim("desktop", cpu_m=7500, memory_mb=0, pids=0, at=NOW)
        host = R.Limits(
            host=host.host,
            projects=dict(host.projects),
            roles=dict(host.roles),
            foreign=[live],
            gone_s=host.gone_s,
        )
        load = charged(total=(0, 0, 0))
        verdict = R.admit(req("web", "worker"), load, host, NOW, idle={"other"})
        self.assertEqual((verdict.allowed, verdict.code), (False, "role-cost"))

    def test_a_refusal_names_only_the_refusing_dimensions_lending(self):
        host = self.two_projects()
        load = charged(total=(3000, 15000, 0), by_project={"web": (3000, 15000, 0)})
        verdict = R.admit(req("web", "worker"), load, host, NOW, idle={"other"})
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("borrowed 8000 memory_mb from idle other", verdict.reason)
        self.assertNotIn("cpu_m", verdict.reason.split("borrowed", 1)[1])

    def test_an_unknown_idle_name_lends_nothing(self):
        host = self.two_projects()
        load = charged(total=(4000, 0, 0), by_project={"web": (4000, 0, 0)})
        verdict = R.admit(req("web", "worker"), load, host, NOW, idle={"ghost"})
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertNotIn("borrowed", verdict.reason)

    def test_borrowing_only_counts_when_the_share_alone_falls_short(self):
        host = self.two_projects()
        verdict = R.admit(req("web", "worker"), charged(), host, NOW, idle={"other"})
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertNotIn("borrowed", verdict.reason)

    def test_share_cap_grows_with_idle_borrowing(self):
        host = self.two_projects()
        plain = R.share_cap(host, "web", NOW)
        self.assertEqual(plain.cpu_m, 4000)
        # share_cap prices the same formula admit enforces: the idle
        # neighbor's unused share joins the cap, so the slice limits a
        # launch sets match the numbers the verdict was decided from.
        borrowed = R.share_cap(host, "web", NOW, idle={"other"})
        self.assertEqual(borrowed.cpu_m, 8000)
        spent = R.share_cap(host, "web", NOW, used={"other": triple(4000, 0, 0)}, idle={"other"})
        self.assertEqual(spent.cpu_m, 4000)

    def test_share_cap_borrowing_stops_at_the_ceiling(self):
        host = self.two_projects(web={"weight": 1, "cpu_ceiling_m": 3500})
        borrowed = R.share_cap(host, "web", NOW, idle={"other"})
        self.assertEqual(borrowed.cpu_m, 3500)


class DefaultRolePrices(unittest.TestCase):
    """Every role the loop can launch has a built-in default price.

    A role with no `[resources.role.<name>]` table runs at its default
    instead of refusing, and the verdict says which default applied, so
    the operator prices the role from the measured report instead of
    from a refusal. Truly unknown roles stay a configuration error.
    """

    def worker_only(self, host=(8000, 16000, 4096)):
        return limits(host=host, roles={"worker": dict(WORKER)})

    def test_an_unpriced_launchable_role_runs_at_its_default(self):
        verdict = R.admit(req("web", "triage"), charged(), self.worker_only(), NOW)
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))
        self.assertIn("triage", verdict.reason)
        self.assertIn("default", verdict.reason)

    def test_a_default_charge_counts_against_the_share(self):
        host = self.worker_only(host=(2000, 16000, 4096))
        load = charged(total=(1800, 0, 0), by_project={"web": (1800, 0, 0)})
        verdict = R.admit(req("web", "triage"), load, host, NOW)
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-share"))
        self.assertIn("default", verdict.reason)

    def test_a_truly_unknown_role_stays_a_configuration_error(self):
        with self.assertRaises(R.LimitsError) as caught:
            R.admit(req("web", "auditor"), charged(), self.worker_only(), NOW)
        self.assertIn("auditor", str(caught.exception))
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_role_charge_names_the_default(self):
        cost, defaulted = R.role_charge({"worker": dict(WORKER)}, "triage")
        self.assertTrue(defaulted)
        self.assertEqual(cost, R.DEFAULT_ROLE_CHARGES["triage"])
        cost, defaulted = R.role_charge({"worker": dict(WORKER)}, "worker")
        self.assertFalse(defaulted)
        self.assertEqual(cost, R.Usage(1000, 2048, 100))

    def test_role_charge_refuses_an_unknown_role(self):
        with self.assertRaises(R.LimitsError):
            R.role_charge({"worker": dict(WORKER)}, "auditor")

    def test_every_launchable_role_has_a_default_price(self):
        """The default table and the loop's roles are one fact."""
        self.assertEqual(set(R.DEFAULT_ROLE_CHARGES), set(prompts.ROLES))

    def test_an_unpriced_launchable_role_charges_its_default(self):
        rows = [({"id": "pa-lib-5", "role": "triage", "ticket": None}, "live")]
        charged_units, _per_unit = R.charge_live_units(
            rows, {"proj-a": ["pa-lib-5"]}, {"proj-a"}, {"worker": dict(WORKER)}
        )
        self.assertEqual(charged_units.total, R.DEFAULT_ROLE_CHARGES["triage"])


class DefaultPriceDocs(unittest.TestCase):
    """The prose default prices match `DEFAULT_ROLE_CHARGES`.

    The doctor warning renders from the table, but the two reference
    docs hand-copy the numbers: a retune must update the prose too,
    and this fails naming the stale file and role.
    """

    DOCS = ("docs/configuration.md", "docs/09-host-resource-governance.md")

    def test_docs_name_each_roles_default_price(self):
        root = Path(__file__).resolve().parent.parent
        for doc in self.DOCS:
            text = (root / doc).read_text(encoding="utf-8")
            segments = [part for chunk in text.split(".") for part in chunk.split(";")]
            for role in sorted(R.DEFAULT_ROLE_CHARGES):
                charge = R.DEFAULT_ROLE_CHARGES[role]
                numbers = (
                    f"{charge.cpu_m} cpu_m",
                    f"{charge.memory_mb} MB",
                    f"{charge.pids} pids",
                )
                hits = [
                    part
                    for part in segments
                    if role in part and all(number in part for number in numbers)
                ]
                self.assertTrue(
                    hits, f"{doc} names no default price for role {role!r}: {numbers!r}"
                )


if __name__ == "__main__":
    unittest.main()
