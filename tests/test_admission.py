"""Admission: one pure decision over the host total, floors and ceilings."""

import unittest

from korapy import admission, settings

A = admission


def req(project="a", repo="r", ticket=1, kind="start", dispatch_now=False):
    return A.Request(
        project=project, repo=repo, ticket=ticket, kind=kind, dispatch_now=dispatch_now
    )


def state(live=(), pending=(), forced=()):
    return A.State(live=list(live), pending=list(pending), forced=list(forced))


def limits(total=4, projects=None, repo_cap=0, reserve=0):
    return A.Limits(total=total, projects=dict(projects or {}), repo_cap=repo_cap, reserve=reserve)


class MessageNames(unittest.TestCase):
    def test_limit_errors_name_the_registered_setting(self):
        for bad in (limits(total=-1), limits(total=2, projects={"a": {"floor": 3}})):
            with self.assertRaises(A.LimitsError) as caught:
                A.validate_limits(bad)
            self.assertIn("admission.total_cap", str(caught.exception))


class VerdictTable(unittest.TestCase):
    def check(self, request, st, lim, allowed, code, counts=None):
        with self.subTest(request=request, state=st, limits=lim):
            verdict = A.admit(request, st, lim)
            self.assertEqual(verdict.allowed, allowed)
            self.assertEqual(verdict.code, code)
            if counts is not None:
                self.assertEqual(
                    (verdict.total, verdict.effective, verdict.project, verdict.repo), counts
                )
            self.assertTrue(verdict.reason)

    def test_table(self):
        full = state(live=[("a", "r", 1), ("a", "r", 2)], pending=[])
        cases = [
            # (name, request, state, limits, allowed, code, counts)
            (
                "an empty host allows a start",
                req(),
                state(),
                limits(),
                True,
                "ok",
                (0, 4, 0, 0),
            ),
            (
                "a ticket in both live and pending counts once",
                req("b", "s", 9),
                state(live=[("a", "r", 1), ("a", "r", 2)], pending=[("a", "r", 1)]),
                limits(total=2),
                False,
                "total-full",
                (2, 2, 0, 0),
            ),
            (
                "a ticket in review with no agent takes no slot",
                req("b", "s", 9),
                state(live=[("a", "r", 1)]),
                limits(total=2),
                True,
                "ok",
                (1, 2, 0, 0),
            ),
            (
                "a full fleet refuses a resume like a start: urgency is not an input",
                req("b", "s", 9, kind="resume"),
                state(live=[("a", "r", 1)]),
                limits(total=1),
                False,
                "total-full",
                (1, 1, 0, 0),
            ),
            (
                "a project at its ceiling is refused",
                req("a", "r", 9),
                state(live=[("a", "r", 1)]),
                limits(total=4, projects={"a": {"floor": 0, "ceiling": 1}}),
                False,
                "project-ceiling",
                (1, 4, 1, 1),
            ),
            (
                "a repo at its cap is refused",
                req("b", "r", 9),
                state(live=[("a", "r", 1)]),
                limits(total=4, repo_cap=1),
                False,
                "repo-cap",
                (1, 4, 0, 1),
            ),
            (
                "a pending resume holds a slot",
                req("b", "s", 9),
                state(pending=[("a", "r", 1)]),
                limits(total=1),
                False,
                "total-full",
                (1, 1, 0, 0),
            ),
            (
                "a floor admits a second project when the first fills the host",
                req("b", "s", 9),
                full,
                limits(total=2, projects={"a": {"floor": 0}, "b": {"floor": 1}}),
                True,
                "ok",
                (2, 2, 0, 0),
            ),
            (
                "a project without a floor waits when the host is full",
                req("c", "t", 9),
                full,
                limits(total=2, projects={"a": {"floor": 0}, "b": {"floor": 1}}),
                False,
                "total-full",
                (2, 2, 0, 0),
            ),
            (
                "a project already at its floor waits when the host is full",
                req("b", "s", 9),
                state(live=[("a", "r", 1), ("b", "s", 7)]),
                limits(total=2, projects={"a": {"floor": 0}, "b": {"floor": 1}}),
                False,
                "total-full",
                (2, 2, 1, 1),
            ),
            (
                "dispatch_now skips a full total",
                req("b", "s", 9, dispatch_now=True),
                full,
                limits(total=2),
                True,
                "ok",
                (2, 2, 0, 0),
            ),
            (
                "a forced occupant raises the effective total for normal requests",
                req("b", "s", 9),
                state(live=[("a", "r", 1)], forced=[("a", "r", 1)]),
                limits(total=1),
                True,
                "ok",
                (1, 2, 0, 0),
            ),
            (
                "a forced ticket outside live and pending raises nothing",
                req("b", "s", 9),
                state(live=[("a", "r", 1)], forced=[("a", "r", 2)]),
                limits(total=1),
                False,
                "total-full",
                (1, 1, 0, 0),
            ),
            (
                "a ceiling holds even for dispatch_now",
                req("a", "r", 9, dispatch_now=True),
                state(live=[("a", "r", 1)]),
                limits(total=1, projects={"a": {"floor": 0, "ceiling": 1}}),
                False,
                "project-ceiling",
                (1, 1, 1, 1),
            ),
            (
                "a repo cap holds even for dispatch_now",
                req("b", "r", 9, dispatch_now=True),
                state(live=[("a", "r", 1)]),
                limits(total=1, repo_cap=1),
                False,
                "repo-cap",
                (1, 1, 0, 1),
            ),
            (
                "an unknown project defaults to floor zero and no ceiling",
                req("b", "s", 9),
                state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)]),
                limits(total=4, projects={"a": {"floor": 0, "ceiling": 3}}),
                True,
                "ok",
                (3, 4, 0, 0),
            ),
            (
                "an unknown project waits when the host is full",
                req("b", "s", 9),
                full,
                limits(total=2, projects={"a": {"floor": 0, "ceiling": 2}}),
                False,
                "total-full",
                (2, 2, 0, 0),
            ),
        ]
        for name, request, st, lim, allowed, code, counts in cases:
            with self.subTest(name):
                self.check(request, st, lim, allowed, code, counts)

    def test_every_verdict_names_its_numbers(self):
        verdict = A.admit(
            req("a", "r", 9),
            state(live=[("a", "r", 1)]),
            limits(total=4, projects={"a": {"floor": 0, "ceiling": 1}}),
        )
        self.assertIn("1", verdict.reason)
        self.assertIn("ceiling", verdict.reason)

        verdict = A.admit(req("b", "s", 9), state(live=[("a", "r", 1)]), limits(total=1))
        self.assertIn("1", verdict.reason)
        self.assertIn("full", verdict.reason.lower())

    def test_ceiling_checked_before_repo_cap(self):
        verdict = A.admit(
            req("a", "r", 9),
            state(live=[("a", "r", 1)]),
            limits(total=4, projects={"a": {"floor": 0, "ceiling": 1}}, repo_cap=1),
        )
        self.assertEqual((verdict.allowed, verdict.code), (False, "project-ceiling"))


class ReserveTable(unittest.TestCase):
    """`admission.reserve_for_resumes` slots never go to fresh starts.

    The reserve is a host-level holdback for in-flight work: a fresh
    `start` or `research` is refused once the used count reaches the
    effective total minus the reserve, while a `resume`, `fix` or
    `review` at the same point is still admitted. With the reserve at
    `0` the gate reads exactly as before.
    """

    def check(self, request, st, lim, allowed, code):
        with self.subTest(request=request, state=st, limits=lim):
            verdict = A.admit(request, st, lim)
            self.assertEqual(verdict.allowed, allowed)
            self.assertEqual(verdict.code, code)
            self.assertTrue(verdict.reason)

    def test_a_fresh_start_is_refused_one_slot_below_the_cap(self):
        full_but_one = state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)])
        self.check(req(), full_but_one, limits(total=4, reserve=1), False, "reserve")

    def test_a_resume_is_admitted_where_a_fresh_start_is_refused(self):
        full_but_one = state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)])
        for kind in ("resume", "fix", "review"):
            with self.subTest(kind=kind):
                self.check(
                    req("b", "s", 9, kind=kind),
                    full_but_one,
                    limits(total=4, reserve=1),
                    True,
                    "ok",
                )

    def test_a_reserve_refusal_names_the_reserve(self):
        verdict = A.admit(
            req(),
            state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)]),
            limits(total=4, reserve=1),
        )
        self.assertIn("reserve", verdict.reason)
        self.assertIn("admission.reserve_for_resumes", verdict.reason)

    def test_a_floor_does_not_spend_the_reserve(self):
        crowded = state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)])
        self.check(
            req("b", "s", 9),
            crowded,
            limits(total=4, projects={"a": {"floor": 0}, "b": {"floor": 1}}, reserve=1),
            False,
            "reserve",
        )

    def test_a_floor_still_admits_past_a_truly_full_total(self):
        full = state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3), ("a", "r", 4)])
        verdict = A.admit(
            req("b", "s", 9),
            full,
            limits(total=4, projects={"a": {"floor": 0}, "b": {"floor": 1}}, reserve=1),
        )
        self.assertEqual((verdict.allowed, verdict.code), (True, "ok"))

    def test_research_counts_as_fresh_for_the_reserve(self):
        full_but_one = state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)])
        self.check(
            req("b", "s", 9, kind="research"),
            full_but_one,
            limits(total=4, reserve=1),
            False,
            "reserve",
        )

    def test_dispatch_now_skips_the_reserve_like_the_total(self):
        full_but_one = state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)])
        self.check(
            req(dispatch_now=True),
            full_but_one,
            limits(total=4, reserve=1),
            True,
            "ok",
        )

    def test_zero_reserve_reads_as_before(self):
        full_but_one = state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)])
        self.check(req(), full_but_one, limits(total=4, reserve=0), True, "ok")
        refused = A.admit(req(), state(live=[("a", "r", 1)]), limits(total=1, reserve=0))
        self.assertEqual((refused.allowed, refused.code), (False, "total-full"))

    def test_a_bad_reserve_is_a_configuration_error(self):
        for bad in (-1, True, 2.5, "1"):
            with self.subTest(reserve=bad):
                with self.assertRaises(A.LimitsError) as caught:
                    A.validate_limits(limits(total=4, reserve=bad))
                self.assertIn("admission.reserve_for_resumes", str(caught.exception))
        self.assertEqual(A.LimitsError.exit_code, 4)

    def test_the_reserve_default_is_one_held_slot(self):
        self.assertEqual(A.DEFAULT_RESERVE_FOR_RESUMES, 1)
        self.assertEqual(settings.REGISTRY["admission.reserve_for_resumes"].default, 1)

    def test_the_limits_default_holds_the_registered_reserve(self):
        self.assertEqual(A.Limits().reserve, A.DEFAULT_RESERVE_FOR_RESUMES)
        self.assertEqual(
            A.Limits().reserve, settings.REGISTRY["admission.reserve_for_resumes"].default
        )
        A.validate_limits(A.Limits())

    def test_a_default_limits_refuses_a_fresh_start_one_slot_below_the_cap(self):
        full_but_one = state(live=[("a", "r", 1), ("a", "r", 2), ("a", "r", 3)])
        self.check(req(), full_but_one, A.Limits(), False, "reserve")

    def test_every_drive_kind_is_a_known_kind(self):
        self.assertEqual(set(A.KINDS), {"start", "research", "resume", "fix", "review"})
        self.assertEqual(set(A.KINDS), set(A.FRESH_KINDS) | set(A.WAITING_KINDS))
        self.assertEqual(len(A.KINDS), 5)

    def test_a_host_file_may_set_the_reserve(self):
        resolved = settings.resolve(host={"admission": {"reserve_for_resumes": 2}}, env={})
        self.assertEqual(resolved["admission.reserve_for_resumes"], 2)


class ValidateLimits(unittest.TestCase):
    def test_valid_limits_pass(self):
        for lim in (
            limits(),
            limits(total=0, projects={}),
            limits(total=2, projects={"a": {"floor": 0}, "b": {"floor": 2}}),
            limits(total=1, projects={"a": {"floor": 0, "ceiling": 0}}),
            limits(total=3, projects={"a": {"ceiling": 2}}, repo_cap=1),
        ):
            with self.subTest(lim=lim):
                A.validate_limits(lim)

    def test_bad_limits_raise_a_configuration_error(self):
        bad = [
            limits(total=-1),
            limits(repo_cap=-1),
            limits(total=1, projects={"a": {"floor": -1}}),
            limits(total=1, projects={"a": {"floor": 0, "ceiling": -1}}),
            limits(total=2, projects={"a": {"floor": 3}}),
            limits(total=2, projects={"a": {"floor": 2}, "b": {"floor": 1}}),
            limits(total=2, projects={"a": {"floor": 2, "ceiling": 1}}),
        ]
        for lim in bad:
            with self.subTest(lim=lim):
                with self.assertRaises(A.LimitsError) as ctx:
                    A.validate_limits(lim)
                self.assertTrue(str(ctx.exception))
        self.assertEqual(A.LimitsError.exit_code, 4)

    def test_a_reserve_above_the_total_is_a_configuration_error(self):
        for total, reserve in ((4, 10), (4, 5), (0, 1)):
            with self.subTest(total=total, reserve=reserve):
                with self.assertRaises(A.LimitsError) as ctx:
                    A.validate_limits(limits(total=total, reserve=reserve))
                self.assertIn("admission.reserve_for_resumes", str(ctx.exception))
                self.assertIn("admission.total_cap", str(ctx.exception))
        self.assertEqual(A.LimitsError.exit_code, 4)

    def test_a_reserve_at_the_total_still_validates(self):
        # Drain mode: every slot held back, so fresh starts wait with
        # the reserve verdict (even on an empty host) while resumes,
        # fixes and reviews still pass. See `validate_limits`.
        A.validate_limits(limits(total=4, reserve=4))
        fresh = A.admit(req(kind="start"), state(), limits(total=4, reserve=4))
        self.assertEqual((fresh.allowed, fresh.code), (False, "reserve"))
        waiting = A.admit(req(kind="resume"), state(), limits(total=4, reserve=4))
        self.assertEqual((waiting.allowed, waiting.code), (True, "ok"))


class Settings(unittest.TestCase):
    def test_admission_registers_its_settings(self):
        self.assertEqual(settings.REGISTRY["admission.total_cap"].default, 4)
        self.assertEqual(settings.REGISTRY["admission.repo_cap"].default, 0)
        self.assertEqual(settings.REGISTRY["admission.max_load_factor"].default, 1.2)
        self.assertEqual(settings.REGISTRY["admission.max_unknown_passes"].default, 3)
        self.assertIn("korapy.admission", settings.PROVIDERS)

    def test_the_factor_default_matches_the_admission_default(self):
        # Two spellings of one number: the resolver default and the
        # registered default must agree, or a gate without settings
        # would judge by a different line than a gate with them.
        self.assertEqual(
            settings.REGISTRY["admission.max_load_factor"].default,
            A.DEFAULT_MAX_LOAD_FACTOR,
        )

    def test_the_blind_limit_default_matches_the_admission_default(self):
        # The same one-number rule for the blind-pass limit: a gate
        # without settings must fail closed on the same pass as one
        # with them.
        self.assertEqual(
            settings.REGISTRY["admission.max_unknown_passes"].default,
            A.DEFAULT_MAX_UNKNOWN_PASSES,
        )

    def test_a_host_file_may_set_admission_keys(self):
        resolved = settings.resolve(host={"admission": {"total_cap": 6, "repo_cap": 2}}, env={})
        self.assertEqual(resolved["admission.total_cap"], 6)
        self.assertEqual(resolved["admission.repo_cap"], 2)


class LoadGate(unittest.TestCase):
    """No fresh agent starts while the host load sits above the factor.

    Pure over plain readings: the one-minute load per cpu, the factor,
    the consecutive-blind count, and a described request. Unknown load
    never blocks below the blind-pass limit, so a transient hiccup
    degrades to no backoff; past the limit fresh starts refuse until
    the sensor recovers, so a dead reader cannot wedge the fleet open
    forever. An unusable factor or limit is a configuration error,
    never a silent pass.
    """

    def test_a_quiet_host_starts(self):
        self.assertIsNone(A.load_refusal(0.4, 1.2, described="start a r#1"))

    def test_load_at_the_factor_starts(self):
        self.assertIsNone(A.load_refusal(1.2, 1.2, described="start a r#1"))

    def test_load_above_the_factor_refuses_with_numbers(self):
        reason = A.load_refusal(2.5, 1.2, described="start a r#1")
        self.assertIn("start a r#1", reason)
        self.assertIn("2.5", reason)
        self.assertIn("1.2", reason)

    def test_unknown_load_never_blocks(self):
        self.assertIsNone(A.load_refusal(None, 1.2, described="start a r#1"))

    def test_a_short_blind_run_never_blocks(self):
        self.assertIsNone(A.load_refusal(None, 1.2, described="start a r#1", unknown_passes=2))

    def test_a_blind_run_past_the_limit_refuses(self):
        reason = A.load_refusal(
            None, 1.2, described="start a r#1", unknown_passes=3, max_unknown_passes=3
        )
        self.assertIn("start a r#1", reason)
        self.assertIn("unreadable for 3 consecutive passes", reason)

    def test_a_readable_load_clears_the_blind_run(self):
        self.assertIsNone(
            A.load_refusal(
                0.4, 1.2, described="start a r#1", unknown_passes=30, max_unknown_passes=3
            )
        )

    def test_an_unusable_streak_reads_as_no_run(self):
        for bad in (True, "3", -1, None):
            with self.subTest(streak=bad):
                self.assertIsNone(
                    A.load_refusal(
                        None,
                        1.2,
                        described="start a r#1",
                        unknown_passes=bad,
                        max_unknown_passes=3,
                    )
                )

    def test_a_zero_or_negative_factor_is_a_configuration_error(self):
        for bad in (0, 0.0, -1.5, float("nan"), float("inf")):
            with self.subTest(factor=bad):
                with self.assertRaises(A.LimitsError) as caught:
                    A.load_refusal(0.1, bad, described="start a r#1")
                self.assertIn("admission.max_load_factor", str(caught.exception))
        self.assertEqual(A.LimitsError.exit_code, 4)

    def test_an_unset_limit_reads_the_default(self):
        self.assertIsNone(A.load_refusal(None, 1.2, described="start a r#1", unknown_passes=2))
        reason = A.load_refusal(None, 1.2, described="start a r#1", unknown_passes=3)
        self.assertIn("past max 3", reason)

    def test_an_unusable_limit_is_a_configuration_error(self):
        for bad in (0, -2, True, 2.5, "3"):
            with self.subTest(limit=bad):
                with self.assertRaises(A.LimitsError) as caught:
                    A.load_refusal(None, 1.2, described="start a r#1", max_unknown_passes=bad)
                self.assertIn("admission.max_unknown_passes", str(caught.exception))
        self.assertEqual(A.check_unknown_passes(3), 3)


class FreshKindsSingleSource(unittest.TestCase):
    """Every fresh-start check resolves through `admission.FRESH_KINDS`."""

    def test_drive_has_no_duplicate_fresh_kind_literal(self):
        from pathlib import Path

        text = (Path(__file__).resolve().parent.parent / "src" / "korapy" / "drive.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn('("start", "research")', text)
        self.assertGreaterEqual(text.count("admission.FRESH_KINDS"), 4)

    def test_fresh_kinds_are_starts_and_research(self):
        self.assertEqual(tuple(A.FRESH_KINDS), ("start", "research"))


if __name__ == "__main__":
    unittest.main()
