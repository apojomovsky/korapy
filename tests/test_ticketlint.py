"""The ticket lint (`korapy ticket lint`) and its `doctor` row, over fakes.

Every rule traces to an incident in `docs/ticketing.md` (R1 a refused
quota body, R2 a PR number written as a bare issue ref, R3 a sentence
taken for a dependency, R4 a ticket with no acceptance, R5 a ticket
the loop silently ignored, R6 the old term for the maintainer). The
fake tracker holds an issue (1), a pull request (2) and a missing
number (3); the doctor row reads a fake open-ticket list from a temp
board store. No network, no real state.
"""

import argparse
import inspect
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from korapy import doctor, ticketlint
from korapy import tracker as iface
from tests.test_doctor import env

TICKETING = Path(__file__).resolve().parent.parent / "docs" / "ticketing.md"

REPO = "example/demo"

#: Fixture private values, concatenated so the tree carries no literal
#: email, IP or home path outside the lint's own character classes
#: (the pre-commit scan refuses those literals everywhere).
PRIVATE_EMAIL = "jdoe@" + "contractor-mail.net"
PRIVATE_IP = "10.20.30." + "40"
PRIVATE_HOME = "/" + "home/someone" + "/src"
PRIVATE_IPV6 = "fd12:3456:789a:" + ":1"
FULL_IPV6 = "fd12:3456:789a:0000:0000:0000:0000:" + "0001"
MAPPED_LOOPBACK_IPV6 = "::ffff:127.0.0." + "1"
DOC_IPV6 = "2001:db8:" + ":1"

CLEAN_BODY = (
    "Add a retry to the sync pass so a refused read no longer drops the row.\n"
    "\n"
    "## Acceptance\n"
    "\n"
    "- [ ] a refused read retries once, then queues the row\n"
)


def issue_item(number, body=CLEAN_BODY, labels=("bug",), priority="high", milestone="v3"):
    """A tracker issue for the fake tracker, with lint-visible metadata."""
    return iface.TrackerItem(
        repo=REPO,
        number=number,
        kind="issue",
        title="a ticket",
        body=body,
        state="open",
        author="example",
        labels=tuple(labels),
        priority=priority,
        assignees=(),
        url=f"https://example.com/{REPO}/issues/{number}",
        updated_at=1.0,
        from_fork=False,
        extra={"milestone": milestone},
    )


def pr_item(number):
    """A tracker pull request for the fake tracker."""
    return iface.TrackerItem(
        repo=REPO,
        number=number,
        kind="pr",
        title="a pull request",
        body="Closes #1, see also #3.\n",
        state="open",
        author="example",
        labels=(),
        priority="",
        assignees=(),
        url=f"https://example.com/{REPO}/pull/{number}",
        updated_at=1.0,
        from_fork=False,
        extra={},
    )


class FakeTracker:
    """An issue (1), a pull request (2) and a missing number (3).

    The missing number raises `TrackerNotFound`: the map is the whole
    known world, so an absent key is proven missing, never unreachable.
    """

    def item(self, repo, number):
        if repo == REPO and number == 1:
            return issue_item(1)
        if repo == REPO and number == 2:
            return pr_item(2)
        raise iface.TrackerNotFound(f"missing {repo}#{number}")


def findings_for(body, **kwargs):
    """Lint findings by rule for one body, through the fake tracker."""
    kwargs.setdefault("tracker", FakeTracker())
    kwargs.setdefault("repo", REPO)
    return {finding.rule: finding for finding in ticketlint.lint(body, **kwargs)}


def r1_section():
    """The R1 section of `docs/ticketing.md`, as one line."""
    text = TICKETING.read_text(encoding="utf-8")
    return " ".join(text.split("\n## R1 ")[1].split("\n## ")[0].split())


class RuleIds(unittest.TestCase):
    def test_rules_are_r1_through_r6_in_order(self):
        self.assertEqual(ticketlint.RULES, ("R1", "R2", "R3", "R4", "R5", "R6"))

    def test_every_rule_has_a_docs_entry_and_the_reverse(self):
        headings = []
        for line in TICKETING.read_text(encoding="utf-8").splitlines():
            if line.startswith("## R"):
                headings.append(line.split()[1])
        self.assertEqual(sorted(headings), sorted(ticketlint.RULES))


class R1Privacy(unittest.TestCase):
    BODY = (
        f"Contact {PRIVATE_EMAIL} about quota at 87% on db.internal ({PRIVATE_IP}).\n"
        f"Home is {PRIVATE_HOME}. cc @someone-else.\n"
        "\n"
        "## Acceptance\n"
        "\n"
        "- [ ] the sync pass retries once\n"
    )

    def test_private_data_fires_r1_naming_each_kind(self):
        found = findings_for(self.BODY)
        self.assertIn("R1", found)
        detail = found["R1"].detail
        for kind in (
            "email address",
            "home path",
            "IP address",
            "host name",
            "account handle",
            "quota",
        ):
            with self.subTest(kind=kind):
                self.assertIn(kind, detail)

    def test_generic_standins_and_the_owner_pass_clean(self):
        body = (
            "Reach suite@korapy.invalid or user@example.com; "
            "config lives under ~/.config/korapy/. cc @example.\n"
            "\n"
            "## Acceptance\n"
            "\n"
            "- [ ] the sync pass retries once\n"
        )
        found = findings_for(body)
        self.assertNotIn("R1", found)

    def test_r1_refuses_while_other_rules_only_warn(self):
        self.assertTrue(ticketlint.refuses([ticketlint.Finding("R1", "d", "f")]))
        self.assertFalse(ticketlint.refuses([ticketlint.Finding("R2", "d", "f")]))

    def test_a_bare_tilde_is_prose_not_a_path(self):
        body = "Migrate A ~ B after the sync pass lands.\n\n## Acceptance\n"
        self.assertNotIn("R1", findings_for(body))

    def test_a_tilde_path_still_fires(self):
        # Concatenated so the tree carries no home-path literal
        # (the pre-commit scan refuses those literals everywhere).
        body = "Notes live under ~" + "/src/notes.\n\n## Acceptance\n"
        found = findings_for(body)
        self.assertIn("R1", found)
        self.assertIn("home path", found["R1"].detail)


class R1IPv6(unittest.TestCase):
    def test_a_global_ipv6_address_fires_r1(self):
        found = findings_for(f"The host {PRIVATE_IPV6} answered.\n")
        self.assertIn("R1", found)
        self.assertIn("IP address", found["R1"].detail)

    def test_a_full_form_ipv6_address_fires_r1(self):
        found = findings_for(f"The host {FULL_IPV6} answered.\n")
        self.assertIn("R1", found)
        self.assertIn("IP address", found["R1"].detail)

    def test_loopback_unspecified_documentation_and_mapped_loopback_pass_clean(self):
        body = (
            "Loopback ::1, unspecified ::, docs "
            + DOC_IPV6
            + ", mapped "
            + MAPPED_LOOPBACK_IPV6
            + ".\n"
            "\n"
            "## Acceptance\n"
            "\n"
            "- [ ] the sync pass retries once\n"
        )
        self.assertNotIn("R1", findings_for(body))

    def test_a_bare_mapped_loopback_passes_clean(self):
        body = (
            "Saw addr ::ffff:127.0.0.1 end\n\n## Acceptance\n\n- [ ] the sync pass retries once\n"
        )
        self.assertNotIn("R1", findings_for(body))

    def test_a_clock_time_is_not_an_address(self):
        body = (
            "Meet at 12:34 to review the sync pass.\n"
            "\n"
            "## Acceptance\n"
            "\n"
            "- [ ] the sync pass retries once\n"
        )
        self.assertNotIn("R1", findings_for(body))


class R1HandlesInCode(unittest.TestCase):
    FENCED_DECORATORS = (
        "The failing route:\n"
        "```python\n"
        '@app.route("/sync")\n'
        "def sync():\n"
        "    pass\n"
        "```\n"
        "Use `@pytest.mark.skip` to skip it.\n"
        "\n"
        "## Acceptance\n"
        "\n"
        "- [ ] the sync pass retries once\n"
    )

    def test_decorators_in_code_spans_pass_clean(self):
        self.assertNotIn("R1", findings_for(self.FENCED_DECORATORS))

    def test_a_handle_in_prose_still_fires_with_its_true_line(self):
        # Concatenated so the tree carries no email-looking literal
        # (the pre-commit scan refuses those literals everywhere).
        body = "Notes:\n```\n@" + "app.task\n```\nAsk @someone-else to review.\n"
        found = findings_for(body)
        self.assertIn("R1", found)
        self.assertIn("account handle (line 5)", found["R1"].detail)


class R1QuotaWindow(unittest.TestCase):
    def test_an_adjacent_quota_percentage_fires(self):
        body = "The quota sits at 87% after the backfill.\n\n## Acceptance\n"
        found = findings_for(body)
        self.assertIn("R1", found)
        self.assertIn("quota", found["R1"].detail)

    def test_a_reversed_adjacent_percentage_fires(self):
        body = "The backfill hit 87% of quota today.\n\n## Acceptance\n"
        found = findings_for(body)
        self.assertIn("R1", found)
        self.assertIn("quota", found["R1"].detail)

    def test_an_unrelated_percentage_reads_as_prose(self):
        body = "Usage notes for v2 at 50% coverage.\n\n## Acceptance\n"
        self.assertNotIn("R1", findings_for(body))

    def test_a_distant_percentage_reads_as_prose(self):
        body = (
            "Quota is documented in the launch plan and the value settled at 87% today.\n"
            "\n"
            "## Acceptance\n"
        )
        self.assertNotIn("R1", findings_for(body))

    def test_a_distant_reversed_percentage_reads_as_prose(self):
        body = (
            "The backfill peaked at 87% after the long quota review cycle ended today.\n"
            "\n"
            "## Acceptance\n"
        )
        self.assertNotIn("R1", findings_for(body))

    def test_multiple_percentages_fire_once(self):
        body = "Quota at 87% and usage at 50% today.\n\n## Acceptance\n"
        found = findings_for(body)
        self.assertIn("R1", found)
        self.assertEqual(found["R1"].detail.count("quota percentage"), 1)
        mixed = (
            "The backfill peaked at 87% after the long quota review cycle ended today,"
            " yet usage sits at 50% now.\n"
            "\n"
            "## Acceptance\n"
        )
        self.assertIn("R1", findings_for(mixed))

    def test_the_documented_window_is_the_one_the_check_uses(self):
        windows = re.findall(r"at most (\d+) characters", r1_section())
        self.assertEqual(len(windows), 1)
        gap = int(windows[0])
        for size, fires in ((gap, True), (gap + 1, False)):
            filler = " " + "x" * (size - 2) + " "
            for body in (f"quota{filler}87%", f"87%{filler}quota"):
                with self.subTest(body=body):
                    hit = ticketlint.check_r1(body)
                    self.assertEqual(hit is not None, fires)

    def test_a_quota_percentage_in_code_still_fires(self):
        for body in ("```\nquota at 87%\n```\n", "The log said `quota at 87%` twice.\n"):
            with self.subTest(body=body):
                self.assertIsNotNone(ticketlint.check_r1(body))
        self.assertRegex(r1_section(), r"(?i)quota[^.]*fires inside fenced code")

    def test_every_kind_but_handles_fires_in_code(self):
        private = {
            "email address": PRIVATE_EMAIL,
            "home path": PRIVATE_HOME,
            "IPv4 address": PRIVATE_IP,
            "IPv6 address": PRIVATE_IPV6,
            "host name": "db.internal",
            "quota percentage": "quota at 87%",
        }
        for kind, value in private.items():
            for body in (f"```\n{value}\n```\n", f"The log said `{value}` twice.\n"):
                with self.subTest(kind=kind, body=body):
                    found = findings_for(body)
                    self.assertIn("R1", found)
                    self.assertIn(re.sub(r"IPv\d", "IP", kind), found["R1"].detail)
        for body in ("```\n@someone-else\n```\n", "The log said `@someone-else` twice.\n"):
            with self.subTest(kind="account handle", body=body):
                self.assertIsNone(ticketlint.check_r1(body))


class R2BareRefs(unittest.TestCase):
    def test_a_pr_number_must_be_rewritten_and_a_missing_number_flagged(self):
        found = findings_for("Fix the regression from #2, see also #1 and #3.\n")
        self.assertIn("R2", found)
        self.assertIn("PR 2", found["R2"].detail)
        self.assertIn("#3", found["R2"].detail)

    def test_an_issue_ref_passes_clean(self):
        self.assertNotIn("R2", findings_for("See #1 for context.\n"))

    def test_qualified_refs_are_not_bare(self):
        self.assertNotIn("R2", findings_for("See example/demo#3 for context.\n"))

    def test_without_a_lookup_r2_is_skipped(self):
        found = findings_for("See #2 and #3.\n", tracker=None)
        self.assertNotIn("R2", found)

    def test_refs_inside_code_spans_never_flag(self):
        body = "Quoting the convention:\n```\nfix #2, see #3\n```\nand `#2` inline.\n"
        self.assertNotIn("R2", findings_for(body))


class R3DependencyWording(unittest.TestCase):
    def test_wording_is_listed_and_non_depends_wording_creates_nothing(self):
        found = findings_for("Blocked by #1; merge after #1 lands.\n")
        self.assertIn("R3", found)
        self.assertIn("Blocked by", found["R3"].detail)
        self.assertIn("after", found["R3"].detail)
        self.assertIn("creates none", found["R3"].detail)

    def test_a_depends_on_line_declares_a_dependency(self):
        found = findings_for("Depends on: example/demo#1\n")
        self.assertIn("R3", found)
        self.assertIn("declares a dependency", found["R3"].detail)

    def test_every_ref_after_a_wording_is_listed(self):
        found = findings_for("Blocked by #1 and #2.\n")
        self.assertIn("R3", found)
        self.assertIn("Blocked by #1", found["R3"].detail)
        self.assertIn("Blocked by #2", found["R3"].detail)

    def test_plain_prose_passes_clean(self):
        self.assertNotIn("R3", findings_for("The sync pass retries once.\n"))


class R3QualifiedRefs(unittest.TestCase):
    def test_a_longer_declared_number_does_not_cover_its_suffix(self):
        found = findings_for("Depends on: example/demo#12\n\nMerges after #2 lands.\n")
        self.assertIn("R3", found)
        self.assertIn("'Depends on #12' declares a dependency", found["R3"].detail)
        self.assertIn("'after #2' reads like a dependency but creates none", found["R3"].detail)

    def test_a_bare_wording_does_not_match_a_qualified_declaration(self):
        found = findings_for("Depends on: other/repo#2\n\n release is blocked by #2.\n")
        self.assertIn("R3", found)
        self.assertIn("'Depends on #2' declares a dependency", found["R3"].detail)
        self.assertIn(
            "'blocked by #2' reads like a dependency but creates none",
            found["R3"].detail,
        )

    def test_a_bare_declaration_covers_its_own_wording_while_prose_creates_none(self):
        found = findings_for("Depends on: #2\n\nMerges after #2 lands.\n")
        self.assertIn("R3", found)
        self.assertIn("'Depends on #2' declares a dependency", found["R3"].detail)
        self.assertIn("'after #2' reads like a dependency but creates none", found["R3"].detail)

    def test_a_slashed_wording_does_not_match_a_qualified_declaration(self):
        found = findings_for("Depends on: x#2\n\nFixes depends on /#2.\n")
        self.assertIn("R3", found)
        self.assertIn("'Depends on #2' declares a dependency", found["R3"].detail)
        self.assertIn(
            "'depends on #2' reads like a dependency but creates none", found["R3"].detail
        )

    def test_an_over_qualified_ref_on_a_depends_on_line_declares(self):
        found = findings_for("Depends on: a/b/c#5\n")
        self.assertIn("R3", found)
        self.assertIn("'Depends on #5' declares a dependency", found["R3"].detail)
        self.assertFalse(ticketlint.r3_has_undeclared("Depends on: a/b/c#5\n"))


class R3Structured(unittest.TestCase):
    def test_a_proper_declaration_has_nothing_undeclared(self):
        self.assertFalse(ticketlint.r3_has_undeclared("Depends on: example/demo#1\n"))

    def test_a_prose_wording_is_undeclared(self):
        self.assertTrue(ticketlint.r3_has_undeclared("Blocked by #1.\n"))

    def test_plain_prose_has_nothing_undeclared(self):
        self.assertFalse(ticketlint.r3_has_undeclared("The sync pass retries once.\n"))

    def test_a_declaration_beside_prose_is_still_undeclared(self):
        body = "Depends on: example/demo#1\n\nMerges after #2 lands.\n"
        self.assertTrue(ticketlint.r3_has_undeclared(body))


class R4Acceptance(unittest.TestCase):
    def test_a_missing_acceptance_section_fires(self):
        found = findings_for("Add a retry to the sync pass.\n")
        self.assertIn("R4", found)
        self.assertIn("acceptance", found["R4"].detail.lower())

    def test_unfinished_work_markers_fire(self):
        found = findings_for(CLEAN_BODY + "TODO: wire the flag through.\n")
        self.assertIn("R4", found)
        self.assertIn("TODO", found["R4"].detail)

    def test_acceptance_without_markers_passes_clean(self):
        self.assertNotIn("R4", findings_for(CLEAN_BODY))

    def test_a_marker_inside_a_fence_is_not_unfinished_work(self):
        body = "```\n# TODO: wire the flag through\n```\n\n" + CLEAN_BODY
        self.assertNotIn("R4", findings_for(body))

    def test_a_marker_inside_inline_code_is_not_unfinished_work(self):
        body = "Run with `--flag` (not `TODO: wire it`) today.\n\n" + CLEAN_BODY
        self.assertNotIn("R4", findings_for(body))

    def test_a_marker_in_prose_still_fires_with_its_true_line(self):
        found = findings_for(CLEAN_BODY + "TODO: wire the flag through.\n")
        self.assertIn("R4", found)
        self.assertIn("TODO (line 6)", found["R4"].detail)

    def test_acceptance_inside_a_fence_does_not_count(self):
        body = "```\nacceptance\n```\nplain body\n"
        found = findings_for(body)
        self.assertIn("R4", found)
        self.assertIn("acceptance", found["R4"].detail.lower())

    def test_acceptance_inside_inline_code_does_not_count(self):
        body = "See `acceptance` in the snippet.\n\nplain body\n"
        found = findings_for(body)
        self.assertIn("R4", found)
        self.assertIn("acceptance", found["R4"].detail.lower())


class ProseReadsThroughProse(unittest.TestCase):
    def test_body_prose_comes_from_the_neutral_reader(self):
        source = inspect.getsource(ticketlint)
        self.assertIn("prose.body_text_outside_code", source)
        self.assertIn("prose.split_outside_fences", source)
        self.assertNotIn("gh.split_outside_fences", source)
        self.assertNotIn("gh.body_text_outside_code", source)


class R5Pickup(unittest.TestCase):
    def test_a_bare_draft_names_each_missing_piece(self):
        found = ticketlint.lint(CLEAN_BODY, repo=REPO, labels=(), priority="", milestone=None)
        detail = next(finding.detail for finding in found if finding.rule == "R5")
        for missing in ("type", "priority", "milestone"):
            with self.subTest(missing=missing):
                self.assertIn(missing, detail)

    def test_one_missing_piece_names_only_it(self):
        found = ticketlint.lint(
            CLEAN_BODY,
            repo=REPO,
            labels=("enhancement",),
            priority="normal",
            milestone=None,
        )
        details = [finding.detail for finding in found if finding.rule == "R5"]
        self.assertEqual(len(details), 1)
        self.assertIn("milestone", details[0])
        self.assertNotIn("type", details[0])

    def test_a_fully_labeled_ticket_passes_clean(self):
        found = ticketlint.lint(
            CLEAN_BODY, repo=REPO, labels=("bug",), priority="high", milestone="v3"
        )
        self.assertEqual([finding.rule for finding in found if finding.rule == "R5"], [])

    def test_a_blank_milestone_title_counts_as_no_milestone(self):
        from korapy import ordering

        self.assertIsNone(ordering.milestone_title({"milestone": " "}))
        self.assertIsNone(ordering.milestone_title({"milestone": ""}))
        self.assertIsNone(ordering.milestone_title({}))
        self.assertIsNone(ordering.milestone_title(None))
        self.assertEqual(ordering.milestone_title({"milestone": "v3"}), "v3")

    def test_a_blank_milestone_on_an_issue_reads_as_missing(self):
        class BlankMilestoneTracker(FakeTracker):
            def item(self, repo, number):
                return issue_item(number, milestone=" ")

        code, out = run_lint(lint_args("1", repo=REPO), BlankMilestoneTracker())
        self.assertEqual(code, 1)
        self.assertIn("R5", out)
        self.assertIn("milestone", out)


class R6Terms(unittest.TestCase):
    def test_the_human_fires_r6_naming_the_line(self):
        found = findings_for("Waiting on the human to decide.\n\n## Acceptance\n")
        self.assertIn("R6", found)
        self.assertIn("line 1", found["R6"].detail)
        self.assertIn("maintainer", found["R6"].detail)

    def test_a_human_fires_r6(self):
        found = findings_for("Held for a human to route.\n\n## Acceptance\n")
        self.assertIn("R6", found)

    def test_human_readable_is_clean(self):
        found = findings_for("The human-readable plan retries once.\n\n## Acceptance\n")
        self.assertNotIn("R6", found)

    def test_human_view_and_factor_are_clean(self):
        found = findings_for("The human view and the human factor stay.\n\n## Acceptance\n")
        self.assertNotIn("R6", found)

    def test_the_term_inside_code_is_clean(self):
        found = findings_for("Wrap `the human` in code.\n\n## Acceptance\n")
        self.assertNotIn("R6", found)


class CleanTicket(unittest.TestCase):
    def test_a_clean_ticket_has_no_findings(self):
        self.assertEqual(
            ticketlint.lint(
                CLEAN_BODY,
                repo=REPO,
                labels=("bug",),
                priority="high",
                milestone="v3",
                tracker=FakeTracker(),
            ),
            [],
        )


def lint_args(target, repo=None, json_mode=False):
    """A `ticket lint` namespace, as the parser builds it."""
    return argparse.Namespace(target=target, repo=repo, json=json_mode)


def run_lint(args, tracker):
    out = io.StringIO()
    with redirect_stdout(out):
        code = ticketlint.cmd_lint(args, tracker=tracker)
    return code, out.getvalue()


class RaisingTracker:
    """A tracker whose transport fails on every lookup, not a missing item."""

    def item(self, repo, number):
        raise RuntimeError("transport down")


class UnreachableTracker:
    """A tracker whose reads fail the way the production tracker fails.

    Every failed read (a refused connection, a bad answer, a rate
    limit) surfaces as `TrackerError`, the shape the real adapter
    maps any failed read to: only a proven miss is `TrackerNotFound`.
    """

    def item(self, repo, number):
        raise iface.TrackerError("tracker unreachable: boom")


def run_lint_full(args, tracker):
    """A `ticket lint` run capturing the code, stdout and stderr."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ticketlint.cmd_lint(args, tracker=tracker)
    return code, out.getvalue(), err.getvalue()


class LintVerb(unittest.TestCase):
    def test_a_clean_file_exits_zero_silently(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(CLEAN_BODY)
            path = handle.name
        try:
            code, out = run_lint(lint_args(path), FakeTracker())
        finally:
            os.unlink(path)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_a_dirty_file_exits_one_naming_the_rule(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(f"Contact {PRIVATE_EMAIL}.\n\n## Acceptance\n")
            path = handle.name
        try:
            code, out = run_lint(lint_args(path, repo=REPO), FakeTracker())
        finally:
            os.unlink(path)
        self.assertEqual(code, 1)
        self.assertIn("R1", out)

    def test_a_missing_file_is_a_usage_error(self):
        code, _ = run_lint(lint_args("/nonexistent/draft.md"), FakeTracker())
        self.assertEqual(code, 4)

    def test_a_number_needs_a_repo(self):
        code, _ = run_lint(lint_args("7"), FakeTracker())
        self.assertEqual(code, 4)

    def test_a_number_lints_the_issue(self):
        code, out = run_lint(lint_args("2", repo=REPO), FakeTracker())
        self.assertEqual(code, 1)
        self.assertIn("R2", out)

    def test_a_missing_issue_is_a_usage_error(self):
        code, _ = run_lint(lint_args("3", repo=REPO), FakeTracker())
        self.assertEqual(code, 4)

    def test_a_failing_transport_reads_unreachable_never_a_traceback(self):
        code, out, err = run_lint_full(lint_args("1", repo=REPO), RaisingTracker())
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("example/demo#1", err)
        self.assertNotIn("Traceback", err)

    def test_a_failing_transport_stays_clean_in_json_mode(self):
        code, out, err = run_lint_full(lint_args("1", repo=REPO, json_mode=True), RaisingTracker())
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)

    def test_a_failing_bare_ref_lookup_in_a_file_reads_unreachable(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete=False, encoding="utf-8"
        ) as handle:
            handle.write("See #1 for context.\n")
            path = handle.name
        try:
            code, out, err = run_lint_full(lint_args(path, repo=REPO), RaisingTracker())
        finally:
            os.unlink(path)
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)

    def test_a_tracker_error_on_a_bare_ref_is_unreachable_not_missing(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete=False, encoding="utf-8"
        ) as handle:
            handle.write("See #1 for context.\n")
            path = handle.name
        try:
            code, out, err = run_lint_full(lint_args(path, repo=REPO), UnreachableTracker())
        finally:
            os.unlink(path)
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)

    def test_a_tracker_error_on_a_number_is_unreachable_not_usage(self):
        code, out, err = run_lint_full(lint_args("1", repo=REPO), UnreachableTracker())
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("example/demo#1", err)
        self.assertNotIn("Traceback", err)

    def test_a_tracker_error_on_a_number_stays_clean_in_json_mode(self):
        code, out, err = run_lint_full(
            lint_args("1", repo=REPO, json_mode=True), UnreachableTracker()
        )
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)

    def test_a_proven_missing_number_is_still_a_usage_error(self):
        code, out, err = run_lint_full(lint_args("3", repo=REPO), FakeTracker())
        self.assertEqual(code, 4)
        self.assertIn("cannot read", err)

    def test_a_file_without_a_repo_never_touches_the_tracker(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(CLEAN_BODY)
            path = handle.name
        try:
            code, out, _ = run_lint_full(lint_args(path), RaisingTracker())
        finally:
            os.unlink(path)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_json_mode_prints_the_schema_and_findings(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(f"Contact {PRIVATE_EMAIL}.\n\n## Acceptance\n")
            path = handle.name
        try:
            code, out = run_lint(lint_args(path, repo=REPO, json_mode=True), FakeTracker())
        finally:
            os.unlink(path)
        self.assertEqual(code, 1)
        document = json.loads(out)
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(document["findings"][0]["rule"], "R1")


class FilingGate(unittest.TestCase):
    """Nothing in the tool files issues, so no verb runs the R1 gate.

    The filing rule in `docs/ticketing.md` is a must-do step for every
    filer until issue creation ships in the tool. These pins fail the
    moment a filing path appears, so the docs claim cannot rot
    silently: when it lands, wire `refuses()` into that seam and point
    the docs at the verb.
    """

    def test_the_tracker_seam_files_no_issues(self):
        creating = [
            name
            for name in dir(iface.Tracker)
            if not name.startswith("_") and "create" in name.lower()
        ]
        self.assertEqual(creating, [])

    def test_no_call_site_posts_a_new_issue(self):
        root = Path(__file__).resolve().parent.parent / "src" / "korapy"
        patterns = (
            'repos/{repo}/issues"',
            "repos/{repo}/issues'",
            "create_issue",
            "issue_create",
        )
        hits = []
        for path in sorted(root.rglob("*.py")):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if any(pattern in line for pattern in patterns):
                    hits.append(f"{path}:{lineno}: {line.strip()}")
        self.assertEqual(hits, [])


def open_temp_store(directory):
    from korapy import board as store

    return store.open_store(os.path.join(directory, "board.sqlite"))


def store_with(directory, *specs):
    """A temp store holding open issues: (number, body, labels, priority, milestone)."""
    from korapy import board as store

    handle = open_temp_store(directory)
    try:
        for number, body, labels, priority, milestone in specs:
            handle.upsert_item(
                store.Item(
                    repo="app",
                    number=number,
                    title="a ticket",
                    body=body,
                    author="op",
                    state="open",
                    labels=list(labels),
                    priority=priority,
                    tracker_updated_at=1.0,
                    extra={"milestone": milestone},
                ),
                operators=["op"],
                now=1.0,
            )
    finally:
        handle.close()


class DoctorRow(unittest.TestCase):
    def test_no_reading_means_no_row(self):
        checks = doctor.run_checks(env())
        self.assertNotIn("ticket-lint", [check.name for check in checks])

    def test_open_tickets_failing_r2_r3_or_r5_warn(self):
        with tempfile.TemporaryDirectory(prefix="korapy-ticket-lint-") as directory:
            store_with(
                directory,
                (7, "Blocked by #1.\n", ("bug",), "high", "v3"),
                (8, CLEAN_BODY, ("bug",), "high", "v3"),
            )
            fields = {"board_open_store": lambda: open_temp_store(directory)}
            checks = doctor.run_checks(env(**fields))
        row = next(check for check in checks if check.name == "ticket-lint")
        self.assertEqual(row.status, "warn")
        self.assertIn("1 open ticket", row.detail)
        self.assertIn("app#7", row.detail)
        self.assertNotIn("app#8", row.detail)
        self.assertIn("korapy ticket lint --repo", row.fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_proper_depends_on_line_reads_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-ticket-lint-") as directory:
            store_with(
                directory,
                (7, "Depends on: app#9\n\n" + CLEAN_BODY, ("bug",), "high", "v3"),
            )
            fields = {"board_open_store": lambda: open_temp_store(directory)}
            checks = doctor.run_checks(env(**fields))
        row = next(check for check in checks if check.name == "ticket-lint")
        self.assertEqual(row.status, "ok")

    def test_r1_findings_stay_out_of_the_doctor_row(self):
        with tempfile.TemporaryDirectory(prefix="korapy-ticket-lint-") as directory:
            store_with(
                directory,
                (7, CLEAN_BODY + f"Contact {PRIVATE_EMAIL}.\n", ("bug",), "high", "v3"),
            )
            fields = {"board_open_store": lambda: open_temp_store(directory)}
            checks = doctor.run_checks(env(**fields))
        row = next(check for check in checks if check.name == "ticket-lint")
        self.assertEqual(row.status, "ok")

    def test_a_blank_milestone_title_flags_the_row(self):
        with tempfile.TemporaryDirectory(prefix="korapy-ticket-lint-") as directory:
            store_with(directory, (9, CLEAN_BODY, ("bug",), "high", " "))
            fields = {"board_open_store": lambda: open_temp_store(directory)}
            checks = doctor.run_checks(env(**fields))
        row = next(check for check in checks if check.name == "ticket-lint")
        self.assertEqual(row.status, "warn")
        self.assertIn("app#9", row.detail)

    def test_a_clean_store_reads_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-ticket-lint-") as directory:
            store_with(directory, (8, CLEAN_BODY, ("bug",), "high", "v3"))
            fields = {"board_open_store": lambda: open_temp_store(directory)}
            checks = doctor.run_checks(env(**fields))
        row = next(check for check in checks if check.name == "ticket-lint")
        self.assertEqual(row.status, "ok")
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_an_unreadable_store_warns_never_fails(self):
        def broken():
            raise OSError("no store")

        fields = {"board_open_store": broken}
        checks = doctor.run_checks(env(**fields))
        row = next(check for check in checks if check.name == "ticket-lint")
        self.assertEqual(row.status, "warn")


if __name__ == "__main__":
    unittest.main()
