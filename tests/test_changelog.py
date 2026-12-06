"""The changelog generator (`scripts/changelog.py`) on synthetic commits and scratch repos.

Pure-core tests build commit lists by hand; seam tests build temporary git
repositories with the fixture identity and read them back through the real
seam. No network, no real state dirs: remotes, when present, are local paths,
and issue links use relative targets or the generic example host.
"""

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from korapy import gitenv

from .test_hooks import clean_env

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "changelog.py"
_spec = importlib.util.spec_from_file_location("changelog", SCRIPT)
assert _spec and _spec.loader
changelog = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(changelog)

EXAMPLE = "https://example.com/demo/repo"


def commit(sha, subject, body=""):
    return changelog.Commit(sha=sha, subject=subject, body=body)


class ParseSubject(unittest.TestCase):
    def test_a_scoped_subject_yields_type_scope_summary_and_ticket(self):
        parsed = changelog.parse_subject("feat(api): hold projects through maps (#848)")
        self.assertEqual(parsed.kind, "conventional")
        self.assertEqual(parsed.type, "feat")
        self.assertEqual(parsed.scope, "api")
        self.assertFalse(parsed.breaking)
        self.assertEqual(parsed.summary, "hold projects through maps")
        self.assertEqual(parsed.tickets, (848,))

    def test_an_unscoped_subject_has_no_scope(self):
        parsed = changelog.parse_subject("feat: add the thing (#7)")
        self.assertEqual(parsed.scope, None)
        self.assertEqual(parsed.summary, "add the thing")

    def test_a_bang_marks_breaking(self):
        parsed = changelog.parse_subject("feat(api)!: drop the old flag (#7)")
        self.assertTrue(parsed.breaking)
        self.assertEqual(parsed.summary, "drop the old flag")

    def test_a_bang_without_scope_marks_breaking(self):
        parsed = changelog.parse_subject("feat!: drop the old flag (#7)")
        self.assertTrue(parsed.breaking)

    def test_two_ticket_refs_group_by_the_first_and_link_the_last(self):
        parsed = changelog.parse_subject("feat(merge): wait for checks (#543) (#599)")
        self.assertEqual(parsed.tickets, (543, 599))

    def test_a_subject_without_a_ticket_has_no_tickets(self):
        parsed = changelog.parse_subject("docs(guide): name the install step")
        self.assertEqual(parsed.tickets, ())

    def test_a_github_merge_names_its_pull_request(self):
        parsed = changelog.parse_subject("Merge pull request #717 from example/feat/687-thing")
        self.assertEqual(parsed.kind, "merge")
        self.assertEqual(parsed.tickets, (717, 687))

    def test_a_branch_merge_names_the_branch_ticket(self):
        parsed = changelog.parse_subject("Merge branch 'feat/352-take-the-label' into master")
        self.assertEqual(parsed.kind, "merge")
        self.assertEqual(parsed.tickets, (352,))

    def test_a_sync_merge_names_the_subject_ticket_first(self):
        parsed = changelog.parse_subject(
            "Merge remote-tracking branch 'origin/master' into feat/352-take-the-label (#395)"
        )
        self.assertEqual(parsed.kind, "merge")
        self.assertEqual(parsed.tickets, (395, 352))

    def test_a_revert_wrapper_is_never_an_entry(self):
        parsed = changelog.parse_subject('Revert "feat(api): hold projects (#11)"')
        self.assertEqual(parsed.kind, "revert")
        self.assertEqual(parsed.tickets, (11,))

    def test_a_revert_of_a_revert_names_the_inner_ticket(self):
        parsed = changelog.parse_subject('Revert "Revert "feat(api): hold projects (#11)""')
        self.assertEqual(parsed.kind, "revert")
        self.assertEqual(parsed.tickets, (11,))

    def test_a_plain_line_is_other(self):
        parsed = changelog.parse_subject("a quick note with no shape (#3)")
        self.assertEqual(parsed.kind, "other")
        self.assertEqual(parsed.tickets, (3,))

    def test_scopes_may_carry_dots_slashes_and_dashes(self):
        parsed = changelog.parse_subject("fix(tracker-repo): heal the cursor (#9)")
        self.assertEqual(parsed.scope, "tracker-repo")


class BreakingChanges(unittest.TestCase):
    def test_a_footer_marks_breaking(self):
        parsed = changelog.parse_subject("feat(api): drop the old flag (#7)")
        body = "Drop it.\n\nBREAKING CHANGE: the flag is gone."
        self.assertTrue(changelog.is_breaking(parsed, body))

    def test_a_dashed_footer_marks_breaking(self):
        parsed = changelog.parse_subject("fix(api): drop the old flag (#7)")
        self.assertTrue(changelog.is_breaking(parsed, "BREAKING-CHANGE: gone."))

    def test_a_plain_body_is_not_breaking(self):
        parsed = changelog.parse_subject("feat(api): add a flag (#7)")
        self.assertFalse(changelog.is_breaking(parsed, "Just a flag."))

    def test_breaking_entries_land_only_in_the_breaking_section(self):
        commits = [
            commit("a", "feat(api)!: drop the old flag (#7)"),
            commit("b", "feat(api): add a new flag (#8)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        titles = [section.title for section in release.sections]
        self.assertIn("Breaking Changes", titles)
        self.assertIn("Added", titles)
        breaking = next(s for s in release.sections if s.title == "Breaking Changes")
        added = next(s for s in release.sections if s.title == "Added")
        self.assertEqual([e.ticket for e in breaking.singles], [7])
        self.assertEqual([e.ticket for e in added.singles], [8])

    def test_the_breaking_section_comes_first(self):
        commits = [
            commit("a", "fix(api): mend a leak (#9)"),
            commit("b", "feat(api)!: drop the old flag (#7)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        self.assertEqual(release.sections[0].title, "Breaking Changes")

    def test_a_breaking_commit_wins_over_a_newer_descriptive_one(self):
        commits = [
            commit("b", "docs(api): document the drop (#7)"),
            commit("a", "feat(api)!: drop the old flag (#7)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        titles = [s.title for s in release.sections]
        self.assertIn("Breaking Changes", titles)
        self.assertNotIn("Documentation", titles)
        breaking = next(s for s in release.sections if s.title == "Breaking Changes")
        self.assertEqual([e.ticket for e in breaking.singles], [7])
        entries = [e for s in release.sections for e in s.singles]
        self.assertEqual(len(entries), 1)

    def test_a_breaking_footer_wins_over_a_newer_descriptive_one(self):
        commits = [
            commit("b", "docs(api): document the drop (#7)"),
            commit(
                "a",
                "feat(api): drop the old flag (#7)",
                body="Drop it.\n\nBREAKING CHANGE: the flag is gone.",
            ),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        breaking = next(s for s in release.sections if s.title == "Breaking Changes")
        self.assertEqual([e.ticket for e in breaking.singles], [7])


class Sections(unittest.TestCase):
    def test_each_type_lands_in_its_section(self):
        commits = [
            commit("a", "feat(api): add a thing (#1)"),
            commit("b", "fix(api): mend a leak (#2)"),
            commit("c", "refactor(sync): split the helper (#3)"),
            commit("d", "perf(drive): skip the extra pass (#4)"),
            commit("e", "docs(board): name the flag (#5)"),
            commit("f", "revert(serve): take back the flag (#6)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        by_title = {s.title: s for s in release.sections}
        self.assertEqual([e.ticket for e in by_title["Added"].singles], [1])
        self.assertEqual([e.ticket for e in by_title["Fixed"].singles], [2])
        self.assertEqual([e.ticket for e in by_title["Changed"].singles], [3, 4, 6])
        self.assertEqual([e.ticket for e in by_title["Documentation"].singles], [5])

    def test_a_fix_in_a_security_scope_lands_in_security(self):
        for scope in ("serve", "gh"):
            with self.subTest(scope=scope):
                commits = [commit("a", f"fix({scope}): bind loopback only (#7)")]
                release = changelog.build_release(commits, version="Unreleased")
                titles = [s.title for s in release.sections]
                self.assertIn("Security", titles)
                self.assertNotIn("Fixed", titles)

    def test_security_scopes_are_configurable(self):
        commits = [commit("a", "fix(custom): bind loopback only (#7)")]
        release = changelog.build_release(
            commits, version="Unreleased", security_scopes=("custom",)
        )
        self.assertIn("Security", [s.title for s in release.sections])

    def test_a_security_labelled_ticket_lands_in_security(self):
        commits = [commit("a", "fix(api): close the hole (#7)")]
        release = changelog.build_release(
            commits, version="Unreleased", security_tickets=frozenset({7})
        )
        self.assertIn("Security", [s.title for s in release.sections])
        self.assertNotIn("Fixed", [s.title for s in release.sections])

    def test_a_fix_naming_a_vulnerability_lands_in_security(self):
        commits = [commit("a", "fix(api): close a security hole (#7)")]
        release = changelog.build_release(commits, version="Unreleased")
        self.assertIn("Security", [s.title for s in release.sections])

    def test_a_feat_in_a_security_scope_stays_added(self):
        commits = [commit("a", "feat(serve): add the dashboard (#7)")]
        release = changelog.build_release(commits, version="Unreleased")
        self.assertIn("Added", [s.title for s in release.sections])
        self.assertNotIn("Security", [s.title for s in release.sections])

    def test_test_build_chore_and_ci_commits_collapse_to_one_line(self):
        commits = [
            commit("a", "test(api): cover the empty tree (#1)"),
            commit("b", "build(api): bump the lock (#2)"),
            commit("c", "chore(api): sweep the cache (#3)"),
            commit("d", "ci(api): retry the lane (#4)"),
            commit("e", "feat(api): add a thing (#5)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        self.assertEqual(release.other_count, 4)
        self.assertEqual(
            [s.title for s in release.sections],
            [s for s in [sec.title for sec in release.sections] if s != "Other"],
        )
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("- 4 test, build, chore and ci commits.", text)

    def test_a_single_collapsed_commit_uses_the_singular(self):
        commits = [commit("a", "test(api): cover the empty tree (#1)")]
        release = changelog.build_release(commits, version="Unreleased")
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("- 1 test, build, chore and ci commit.", text)

    def test_an_unshaped_subject_stays_visible_in_changed(self):
        commits = [commit("a", "a quick note with no shape (#3)")]
        release = changelog.build_release(commits, version="Unreleased")
        changed = next(s for s in release.sections if s.title == "Changed")
        self.assertEqual(len(changed.singles), 1)


class ScopeGrouping(unittest.TestCase):
    def test_three_entries_share_a_scope_group(self):
        commits = [
            commit("a", "feat(drive): run one pass (#1)"),
            commit("b", "fix(drive): hold the lock (#2)"),
            commit("c", "feat(board): adopt the missing card (#3)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        added = next(s for s in release.sections if s.title == "Added")
        self.assertEqual([g.scope for g in added.groups], [])
        text = changelog.render_release(release, relative_links=True)
        self.assertNotIn("#### drive", text)
        self.assertIn("- drive: run one pass ([#1](../../issues/1))", text)

    def test_three_sharing_entries_group_under_their_scope(self):
        commits = [
            commit("a", "feat(drive): run one pass (#1)"),
            commit("b", "feat(drive): claim the ticket (#2)"),
            commit("c", "feat(drive): mirror the outbox (#3)"),
            commit("d", "feat(board): adopt the missing card (#4)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        added = next(s for s in release.sections if s.title == "Added")
        self.assertEqual([e.ticket for e in added.singles], [4])
        self.assertEqual([g.scope for g in added.groups], ["drive"])
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("#### drive", text)
        self.assertIn("- run one pass ([#1](../../issues/1))", text)
        self.assertNotIn("drive: run one pass", text)

    def test_groups_sort_by_scope_and_entries_by_ticket(self):
        commits = [
            commit("a", "feat(zebra): third thing (#9)"),
            commit("b", "feat(apple): first thing (#3)"),
            commit("c", "feat(zebra): first thing (#1)"),
            commit("d", "feat(apple): second thing (#2)"),
            commit("e", "feat(zebra): second thing (#5)"),
            commit("f", "feat(apple): third thing (#4)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        added = next(s for s in release.sections if s.title == "Added")
        self.assertEqual([g.scope for g in added.groups], ["apple", "zebra"])
        text = changelog.render_release(release, relative_links=True)
        self.assertLess(text.index("#### apple"), text.index("#### zebra"))
        apple = text.split("#### apple")[1].split("#### zebra")[0]
        self.assertLess(apple.index("#2"), apple.index("#3"))

    def test_grouping_applies_per_section(self):
        commits = [
            commit("a", "feat(drive): one (#1)"),
            commit("b", "feat(drive): two (#2)"),
            commit("c", "fix(drive): three (#3)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        added = next(s for s in release.sections if s.title == "Added")
        fixed = next(s for s in release.sections if s.title == "Fixed")
        self.assertEqual(added.groups, ())
        self.assertEqual(len(added.singles), 2)
        self.assertEqual(len(fixed.singles), 1)


class NoiseFolding(unittest.TestCase):
    def test_a_ticket_with_several_commits_appears_once(self):
        commits = [
            commit("b", "fix(drive): review findings on the timer pass (#7)"),
            commit("a", "feat(drive): run the timer pass (#7)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        entries = [e for s in release.sections for e in s.singles]
        self.assertEqual([e.ticket for e in entries], [7])

    def test_the_main_commit_wins_over_the_review_follow_up(self):
        commits = [
            commit("b", "fix(drive): review findings on the timer pass (#7)"),
            commit("a", "feat(drive): run the timer pass (#7)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        added = next(s for s in release.sections if s.title == "Added")
        self.assertEqual(len(added.singles), 1)
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("run the timer pass", text)
        self.assertNotIn("review findings", text)

    def test_a_bare_review_findings_commit_is_noise(self):
        self.assertTrue(changelog.is_review_flavored("address round-1 review findings"))
        self.assertTrue(changelog.is_review_flavored("close round-2 review gaps"))
        self.assertFalse(changelog.is_review_flavored("close round-1 gaps in the opt-in"))

    def test_a_regen_summary_is_noise(self):
        self.assertTrue(changelog.is_regen_flavored("regenerate Unreleased after the master merge"))
        self.assertTrue(
            changelog.is_regen_flavored("regenerate Unreleased past the 0.1.0 baseline")
        )
        self.assertFalse(changelog.is_regen_flavored("regenerate the board goldens"))
        self.assertFalse(changelog.is_regen_flavored("revise the TUI design"))

    def test_a_regen_match_is_anchored_to_the_summary_start(self):
        self.assertFalse(
            changelog.is_regen_flavored("stop regenerate Unreleased loop dropping entries")
        )
        self.assertFalse(changelog.is_regen_flavored("do not regenerate Unreleased on merge"))
        self.assertFalse(
            changelog.is_regen_flavored("fix regenerate Unreleased archives for old releases")
        )

    def test_a_reader_facing_fix_about_regeneration_lists(self):
        parsed = changelog.parse_subject(
            "fix(changelog): stop regenerate Unreleased loop dropping entries (#7)"
        )
        self.assertEqual(changelog.section_for(parsed, ""), "fixed")
        commits = [
            commit(
                "a",
                "fix(changelog): stop regenerate Unreleased loop dropping entries (#7)",
            ),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        fixed = next(s for s in release.sections if s.title == "Fixed")
        self.assertEqual(len(fixed.singles), 1)
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("stop regenerate Unreleased loop", text)

    def test_only_docs_26_regens_fold(self):
        for subject, section in (
            ("docs(26): regenerate Unreleased after the master merge (#7)", None),
            ("docs(26): regenerate Unreleased past the 0.1.0 baseline (#7)", None),
            ("docs(changelog): regenerate Unreleased after the master merge (#7)", "documentation"),
            ("fix(changelog): regenerate Unreleased archives for old releases (#7)", "fixed"),
            ("feat(api): regenerate Unreleased archives for old releases (#7)", "added"),
        ):
            with self.subTest(subject=subject):
                parsed = changelog.parse_subject(subject)
                self.assertEqual(changelog.section_for(parsed, ""), section)

    def test_a_breaking_regen_still_folds(self):
        for subject, body in (
            ("docs(26)!: regenerate Unreleased after an outage (#7)", ""),
            (
                "docs(26): regenerate Unreleased after an outage (#7)",
                "Rewrite.\n\nBREAKING CHANGE: the format changed.",
            ),
        ):
            with self.subTest(subject=subject):
                parsed = changelog.parse_subject(subject)
                self.assertIsNone(changelog.section_for(parsed, body))
                release = changelog.build_release(
                    [commit("a", subject, body)], version="Unreleased"
                )
                self.assertEqual(release.sections, ())
                self.assertEqual(release.other_count, 0)

    def test_a_non_conventional_regen_subject_lists(self):
        parsed = changelog.parse_subject("regenerate Unreleased after the master merge (#7)")
        self.assertEqual(parsed.kind, "other")
        self.assertEqual(changelog.section_for(parsed, ""), "changed")
        release = changelog.build_release(
            [commit("a", "regenerate Unreleased after the master merge (#7)")],
            version="Unreleased",
        )
        changed = next(s for s in release.sections if s.title == "Changed")
        self.assertEqual(len(changed.singles), 1)

    def test_a_regen_commit_never_represents_its_ticket(self):
        commits = [
            commit("b", "docs(26): regenerate Unreleased after the master merge (#7)"),
            commit("a", "docs(26): name the changelog design (#7)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        documentation = next(s for s in release.sections if s.title == "Documentation")
        self.assertEqual(len(documentation.singles), 1)
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("name the changelog design", text)
        self.assertNotIn("regenerate Unreleased", text)

    def test_a_regen_only_ticket_lists_no_line(self):
        commits = [
            commit("b", "docs(26): regenerate Unreleased after the master merge (#7)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        self.assertEqual(release.sections, ())
        self.assertEqual(release.other_count, 0)

    def test_regen_commits_never_represent_even_in_plural(self):
        commits = [
            commit("c", "docs(26): regenerate Unreleased after the master merge (#7)"),
            commit("b", "docs(26): regenerate Unreleased past the 0.1.0 baseline (#7)"),
            commit("a", "docs(26): name the changelog design (#7)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        documentation = next(s for s in release.sections if s.title == "Documentation")
        self.assertEqual(len(documentation.singles), 1)
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("name the changelog design", text)
        self.assertNotIn("regenerate Unreleased", text)
        solo = changelog.build_release(commits[:2], version="Unreleased")
        self.assertEqual(solo.sections, ())
        self.assertEqual(solo.other_count, 0)

    def test_a_solo_review_flavored_commit_still_gets_an_entry(self):
        commits = [commit("a", "fix(drive): review findings on the pass (#7)")]
        release = changelog.build_release(commits, version="Unreleased")
        entries = [e for s in release.sections for e in s.singles]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].ticket, 7)

    def test_a_ticketed_merge_commit_lists_no_line(self):
        commits = [
            commit("m", "Merge pull request #717 from example/feat/687-thing"),
            commit("a", "feat(merge): wait for checks (#687)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        text = changelog.render_release(release, relative_links=True)
        self.assertNotIn("Merge pull request", text)
        self.assertIn("wait for checks", text)

    def test_a_merge_only_ticket_lists_no_line(self):
        commits = [
            commit(
                "m",
                "Merge remote-tracking branch 'origin/master' into feat/352-take-the-label (#395)",
            )
        ]
        release = changelog.build_release(commits, version="Unreleased")
        self.assertEqual(release.sections, ())
        self.assertEqual(release.other_count, 0)

    def test_a_revert_only_ticket_lists_no_line(self):
        commits = [commit("r", 'Revert "feat(api): hold projects (#11)"')]
        release = changelog.build_release(commits, version="Unreleased")
        self.assertEqual(release.sections, ())
        self.assertEqual(release.other_count, 0)

    def test_a_revert_wrapper_folds_into_its_ticket(self):
        commits = [
            commit("r", 'Revert "feat(api): hold projects (#11)"'),
            commit("a", "feat(api): hold projects (#11)"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        entries = [e for s in release.sections for e in s.singles]
        self.assertEqual(len(entries), 1)
        text = changelog.render_release(release, relative_links=True)
        self.assertNotIn("Revert", text)

    def test_unticketed_commits_each_get_an_entry(self):
        commits = [
            commit("a", "feat(api): add one thing"),
            commit("b", "feat(api): add another thing"),
        ]
        release = changelog.build_release(commits, version="Unreleased")
        entries = [e for s in release.sections for e in s.singles]
        self.assertEqual(len(entries), 2)


class Links(unittest.TestCase):
    def test_absolute_links_use_the_repo_url(self):
        commits = [commit("a", "feat(api): add a thing (#7)")]
        release = changelog.build_release(commits, version="Unreleased")
        text = changelog.render_release(release, repo_url=EXAMPLE)
        self.assertIn(f"([#7]({EXAMPLE}/issues/7))", text)

    def test_relative_links_carry_no_host(self):
        commits = [commit("a", "feat(api): add a thing (#7)")]
        release = changelog.build_release(commits, version="Unreleased")
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("([#7](../../issues/7))", text)
        self.assertNotIn("http", text)

    def test_without_a_url_the_number_stays_bare(self):
        commits = [commit("a", "feat(api): add a thing (#7)")]
        release = changelog.build_release(commits, version="Unreleased")
        text = changelog.render_release(release)
        self.assertIn("- api: add a thing (#7)", text)

    def test_a_double_ticket_links_the_last_number(self):
        commits = [commit("a", "feat(merge): wait for checks (#543) (#599)")]
        release = changelog.build_release(commits, version="Unreleased")
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("([#599](../../issues/599))", text)

    def test_an_unticketed_entry_carries_no_link(self):
        commits = [commit("a", "feat(api): add a thing")]
        release = changelog.build_release(commits, version="Unreleased")
        text = changelog.render_release(release, relative_links=True)
        self.assertIn("- api: add a thing\n", text)


class Determinism(unittest.TestCase):
    def test_the_same_input_renders_the_same_output(self):
        commits = [
            commit("b", "fix(drive): hold the lock (#2)"),
            commit("a", "feat(drive): run one pass (#1)"),
            commit("c", "test(drive): cover the pass (#3)"),
            commit("d", "docs(board): name the field (#4)"),
            commit("e", "feat(api)!: drop the flag (#5)"),
        ]
        first = changelog.render_release(
            changelog.build_release(commits, version="0.1.0", date="2026-11-30"),
            relative_links=True,
        )
        second = changelog.render_release(
            changelog.build_release(commits, version="0.1.0", date="2026-11-30"),
            relative_links=True,
        )
        self.assertEqual(first, second)

    def test_entries_sort_by_ticket_not_input_order(self):
        late = [
            commit("a", "feat(api): ninth thing (#9)"),
            commit("b", "feat(api): first thing (#1)"),
        ]
        early = list(reversed(late))
        late_text = changelog.render_release(
            changelog.build_release(late, version="Unreleased"), relative_links=True
        )
        self.assertLess(late_text.index("#1"), late_text.index("#9"))
        self.assertEqual(
            late_text,
            changelog.render_release(
                changelog.build_release(early, version="Unreleased"),
                relative_links=True,
            ),
        )

    def test_an_empty_history_renders_an_empty_body(self):
        release = changelog.build_release([], version="Unreleased")
        self.assertEqual(release.sections, ())
        self.assertEqual(release.other_count, 0)
        self.assertEqual(changelog.render_body(release, relative_links=True), "")

    def test_a_versioned_heading_carries_the_date(self):
        release = changelog.build_release([], version="0.1.0", date="2026-11-30")
        text = changelog.render_release(release, relative_links=True)
        self.assertTrue(text.startswith("## [0.1.0] - 2026-11-30"))

    def test_an_unreleased_heading_carries_no_date(self):
        release = changelog.build_release([], version="Unreleased")
        text = changelog.render_release(release, relative_links=True)
        self.assertTrue(text.startswith("## [Unreleased]"))


class UpdateFile(unittest.TestCase):
    def test_update_replaces_only_the_generated_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            path.write_text(
                "# Changelog\n"
                "\n"
                "## [Unreleased]\n"
                "\n"
                "### Highlights\n"
                "\n"
                "A hand-written paragraph.\n"
                "\n"
                "<!-- changelog:generated:start -->\n"
                "old list\n"
                "<!-- changelog:generated:end -->\n"
                "\n"
                "## [0.1.0] - 2026-01-01\n"
                "\n"
                "Baseline.\n",
                encoding="utf-8",
            )
            changed = changelog.update_file(path, "### Added\n\n- api: a thing (#7)\n")
            self.assertTrue(changed)
            text = path.read_text(encoding="utf-8")
            self.assertIn("A hand-written paragraph.", text)
            self.assertNotIn("old list", text)
            self.assertIn("- api: a thing (#7)", text)
            self.assertIn("## [0.1.0] - 2026-01-01\n\nBaseline.\n", text)

    def test_update_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            path.write_text(
                "# Changelog\n\n## [Unreleased]\n\n"
                "<!-- changelog:generated:start -->\n"
                "<!-- changelog:generated:end -->\n",
                encoding="utf-8",
            )
            self.assertTrue(changelog.update_file(path, "body\n"))
            self.assertFalse(changelog.update_file(path, "body\n"))

    def test_update_leaves_no_temp_files_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            changelog.update_file(path, "body\n")
            changelog.update_file(path, "body\n")
            changelog.update_file(path, "other\n")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["CHANGELOG.md"])

    def test_update_adds_markers_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            path.write_text(
                "# Changelog\n\n## [Unreleased]\n\n### Highlights\n\nKept.\n",
                encoding="utf-8",
            )
            changelog.update_file(path, "new list\n")
            text = path.read_text(encoding="utf-8")
            self.assertIn("Kept.", text)
            self.assertIn("new list", text)
            self.assertIn(changelog.GEN_START, text)

    def test_update_creates_the_unreleased_section_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            path.write_text("# Changelog\n\nIntro.\n", encoding="utf-8")
            changelog.update_file(path, "new list\n")
            text = path.read_text(encoding="utf-8")
            self.assertIn("## [Unreleased]", text)
            self.assertIn("new list", text)

    def test_update_creates_the_file_with_a_skeleton(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            changelog.update_file(path, "new list\n")
            text = path.read_text(encoding="utf-8")
            self.assertIn("# Changelog", text)
            self.assertIn("## [Unreleased]", text)
            self.assertIn("### Highlights", text)
            self.assertIn("new list", text)

    def test_the_baseline_comment_names_the_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            path.write_text(
                "# Changelog\n\n## [0.1.0] - 2026-01-01\n\n<!-- changelog:baseline: abc123 -->\n",
                encoding="utf-8",
            )
            self.assertEqual(changelog.baseline_sha(path), "abc123")
            self.assertIsNone(changelog.baseline_sha(Path(tmp) / "missing.md"))

    def test_the_baseline_comment_is_absent_without_a_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CHANGELOG.md"
            path.write_text("# Changelog\n", encoding="utf-8")
            self.assertIsNone(changelog.baseline_sha(path))


class ScratchRepo(unittest.TestCase):
    """A temporary git repository read through the real git seam.

    Helpers only, no tests of its own: local commits under the fixture
    identity, never a remote, never the network.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = clean_env()
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.run_git(self.root, "init", "-q", "-b", "master", str(self.repo))
        self.counter = 0

    def run_git(self, cwd, *args):
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def commit(self, subject, body="", name=None):
        self.counter += 1
        name = name or f"f{self.counter}"
        (self.repo / name).write_text(subject)
        self.run_git(self.repo, "add", name)
        args = ["commit", "-q", "-m", subject]
        if body:
            args += ["-m", body]
        self.run_git(self.repo, *args)

    def tag(self, name):
        self.run_git(self.repo, "tag", name)


class GitSeam(ScratchRepo):
    def test_read_commits_returns_subjects_oldest_or_newest(self):
        self.commit("feat(api): add one thing (#1)")
        self.commit("fix(api): mend a leak (#2)")
        commits = changelog.read_commits(str(self.repo))
        self.assertEqual(len(commits), 2)
        self.assertTrue(all(c.sha for c in commits))
        subjects = [c.subject for c in commits]
        self.assertEqual(
            subjects,
            ["fix(api): mend a leak (#2)", "feat(api): add one thing (#1)"],
        )

    def test_read_commits_reads_bodies(self):
        self.commit("feat(api)!: drop the flag (#3)", body="BREAKING CHANGE: gone.")
        (found,) = changelog.read_commits(str(self.repo))
        self.assertIn("BREAKING CHANGE", found.body)
        self.assertTrue(changelog.is_breaking(changelog.parse_subject(found.subject), found.body))

    def test_read_commits_honours_a_range(self):
        self.commit("feat(api): add one thing (#1)")
        self.tag("v0.1.0")
        self.commit("feat(api): add another thing (#2)")
        self.assertEqual(len(changelog.read_commits(str(self.repo))), 2)
        self.assertEqual(len(changelog.read_commits(str(self.repo), since="v0.1.0")), 1)
        ranged = changelog.read_commits(str(self.repo), since="v0.1.0", until="HEAD")
        self.assertEqual([c.subject for c in ranged], ["feat(api): add another thing (#2)"])

    def test_last_tag_names_the_newest_tag(self):
        self.assertIsNone(changelog.last_tag(str(self.repo)))
        self.commit("feat(api): add one thing (#1)")
        self.tag("v0.1.0")
        self.commit("feat(api): add another thing (#2)")
        self.tag("v0.2.0")
        self.assertEqual(changelog.last_tag(str(self.repo)), "v0.2.0")

    def test_remote_base_url_is_none_without_a_remote(self):
        self.assertIsNone(changelog.remote_base_url(str(self.repo)))

    def test_remote_base_url_parses_github_shapes(self):
        cases = (
            ("git@example.com:demo/repo.git", "https://example.com/demo/repo"),
            ("https://example.com/demo/repo.git", "https://example.com/demo/repo"),
            ("https://example.com/demo/repo", "https://example.com/demo/repo"),
            ("/srv/git/demo/repo.git", None),
        )
        for url, expected in cases:
            with self.subTest(url=url):
                parsed = changelog.parse_remote_url(url)
                self.assertEqual(parsed, expected)

    def test_a_merge_commit_flow_folds_noise(self):
        self.commit("feat(board): adopt the missing card (#10)", name="a")
        self.run_git(self.repo, "checkout", "-q", "-b", "feat/11-thing")
        self.commit("feat(board): show the card (#11)", name="b")
        self.commit("fix(board): review findings on the card (#11)", name="c")
        self.run_git(self.repo, "checkout", "-q", "master")
        proc = subprocess.run(
            [
                "git",
                "merge",
                "--no-ff",
                "--no-verify",
                "-m",
                "Merge branch 'feat/11-thing' into master",
                "feat/11-thing",
            ],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        commits = changelog.read_commits(str(self.repo))
        release = changelog.build_release(commits, version="Unreleased")
        text = changelog.render_release(release, relative_links=True)
        self.assertNotIn("Merge branch", text)
        self.assertNotIn("review findings", text)
        tickets = [e.ticket for s in release.sections for e in s.singles]
        self.assertIn(10, tickets)
        self.assertIn(11, tickets)
        self.assertEqual(tickets.count(11), 1)


def mock_format():
    """The exact `--format` the seam passes to `git log`."""
    sep, end = changelog.LOG_SEP, changelog.LOG_END
    return f"--format=%H{sep}%s{sep}%b{end}"


class FakeSeam(unittest.TestCase):
    """The git seam behind an injected fake: no subprocess at all."""

    LOG = (
        "aaa111\x1ffix(api): mend a leak (#2)\x1fsecond body\x1e"
        "bbb222\x1ffeat(api): add one thing (#1)\x1f\x1e"
    )

    def fake(self, expected, out=""):
        seen = []

        def run(args, cwd):
            seen.append((list(args), cwd))
            if args != expected:
                raise changelog.GitError(f"unexpected call: {args}")
            return out

        return run, seen

    def test_read_commits_parses_the_fake_log(self):
        run, seen = self.fake(["log", mock_format(), "HEAD"], out=self.LOG)
        commits = changelog.read_commits("/tmp/nowhere", run=run)
        self.assertEqual(
            [(c.sha, c.subject, c.body) for c in commits],
            [
                ("aaa111", "fix(api): mend a leak (#2)", "second body"),
                ("bbb222", "feat(api): add one thing (#1)", ""),
            ],
        )
        self.assertEqual(seen[0][1], "/tmp/nowhere")

    def test_read_commits_uses_the_range(self):
        run, seen = self.fake(["log", mock_format(), "v0.1.0..HEAD"], out="")
        self.assertEqual(changelog.read_commits("/tmp/x", since="v0.1.0", run=run), [])

    def test_last_tag_returns_none_when_git_fails(self):
        def run(args, cwd):
            raise changelog.GitError("no tags")

        self.assertIsNone(changelog.last_tag("/tmp/x", run=run))

    def test_remote_base_url_returns_none_when_git_fails(self):
        def run(args, cwd):
            raise changelog.GitError("no remote")

        self.assertIsNone(changelog.remote_base_url("/tmp/x", run=run))


class GitEnvAgreement(unittest.TestCase):
    """The script's git environment matches the one `gitenv` helper owns.

    The script runs standalone (`uv run --script`), so it repeats the
    resolver instead of importing it; the copies must agree.
    """

    def test_clean_git_env_agrees_with_gitenv(self):
        sample = {
            "PATH": "/usr/bin",
            "HOME": "/tmp/home",
            "GIT_DIR": "/tmp/outer",
            "GIT_WORK_TREE": "/tmp/outer",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/tmp/global",
        }
        self.assertEqual(changelog.clean_git_env(sample), gitenv.clean_env(sample))

    def test_clean_git_env_keeps_nosystem_but_drops_repo_state(self):
        cleaned = changelog.clean_git_env(
            {"GIT_CONFIG_NOSYSTEM": "1", "GIT_DIR": "/tmp/outer", "PATH": "/usr/bin"}
        )
        self.assertEqual(cleaned, {"GIT_CONFIG_NOSYSTEM": "1", "PATH": "/usr/bin"})


class DetailsAndFlags(unittest.TestCase):
    def test_details_wraps_the_body_in_a_collapsed_block(self):
        commits = [commit("a", "feat(api): add a thing (#7)")]
        release = changelog.build_release(commits, version="0.1.0", date="2026-11-30")
        text = changelog.render_release(release, relative_links=True, details="Full list (1 entry)")
        self.assertIn("<details>\n<summary>Full list (1 entry)</summary>", text)
        self.assertTrue(text.rstrip().endswith("</details>"))
        self.assertIn("## [0.1.0] - 2026-11-30", text)

    def test_ssh_remote_urls_parse_to_https(self):
        self.assertEqual(
            changelog.parse_remote_url("ssh://git@example.com/demo/repo.git"),
            "https://example.com/demo/repo",
        )


class UpdateCommand(ScratchRepo):
    def run_main(self, *args):
        return changelog.main([*args], cwd=str(self.repo))

    def test_update_regenerates_only_the_unreleased_section(self):
        self.commit("feat(api): add one thing (#1)")
        path = self.repo / "CHANGELOG.md"
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 0)
        first = path.read_text(encoding="utf-8")
        self.assertIn("No highlights recorded yet.", first)
        self.assertIn("add one thing", first)
        marker = first.index(changelog.GEN_START)
        self.commit("feat(api): add another thing (#2)")
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 0)
        second = path.read_text(encoding="utf-8")
        self.assertIn("add one thing", second)
        self.assertIn("add another thing", second)
        self.assertEqual(second.count(changelog.GEN_START), 1)
        self.assertEqual(second.index(changelog.GEN_START), marker)

    def test_update_keeps_a_hand_written_highlights_paragraph(self):
        self.commit("feat(api): add one thing (#1)")
        path = self.repo / "CHANGELOG.md"
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 0)
        text = path.read_text(encoding="utf-8")
        highlights = (
            "This release speeds up the dispatch loop and hardens the "
            "review gate for every ticket in the fleet."
        )
        path.write_text(text.replace("No highlights recorded yet.", highlights), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        self.commit("feat(api): add another thing (#2)")
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 0)
        after = path.read_text(encoding="utf-8")
        self.assertIn(highlights, after)
        self.assertIn("add another thing", after)
        self.assertNotIn("No highlights recorded yet.", after)
        self.assertIn("add one thing", before)

    def test_update_reads_only_since_the_last_tag(self):
        self.commit("feat(api): add one thing (#1)")
        self.tag("v0.1.0")
        self.commit("feat(api): add another thing (#2)")
        path = self.repo / "CHANGELOG.md"
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 0)
        text = path.read_text(encoding="utf-8")
        self.assertIn("add another thing", text)
        self.assertNotIn("add one thing", text)

    def test_update_falls_back_to_the_baseline_comment(self):
        self.commit("feat(api): add one thing (#1)")
        boundary = changelog.read_commits(str(self.repo))[0].sha
        self.commit("feat(api): add another thing (#2)")
        path = self.repo / "CHANGELOG.md"
        path.write_text(
            "# Changelog\n\n## [Unreleased]\n\n"
            "<!-- changelog:generated:start -->\n"
            "<!-- changelog:generated:end -->\n\n"
            "## [0.1.0] - 2026-01-01\n\n"
            f"<!-- changelog:baseline: {boundary} -->\n",
            encoding="utf-8",
        )
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 0)
        text = path.read_text(encoding="utf-8")
        self.assertIn("add another thing", text)
        self.assertNotIn("add one thing", text)

    def test_render_prints_the_release(self):
        self.commit("feat(api): add one thing (#1)")
        code = self.run_main(
            "render", "--version", "0.1.0", "--date", "2026-11-30", "--relative-links"
        )
        self.assertEqual(code, 0)

    def test_render_between_two_tags(self):
        self.commit("feat(api): add one thing (#1)")
        self.tag("v0.1.0")
        self.commit("feat(api): add another thing (#2)")
        self.tag("v0.2.0")
        commits = changelog.read_commits(str(self.repo), since="v0.1.0", until="v0.2.0")
        self.assertEqual([c.subject for c in commits], ["feat(api): add another thing (#2)"])

    def test_bad_arguments_are_a_usage_error(self):
        self.assertEqual(changelog.main(["no-such-verb"], cwd=str(self.repo)), 4)

    def test_update_honours_security_flags(self):
        self.commit("fix(custom): bind loopback only (#7)")
        path = self.repo / "CHANGELOG.md"
        self.assertEqual(
            self.run_main(
                "update",
                "--file",
                str(path),
                "--relative-links",
                "--security-scope",
                "custom",
            ),
            0,
        )
        text = path.read_text(encoding="utf-8")
        self.assertIn("### Security", text)
        self.assertNotIn("### Fixed", text)

    def test_update_reports_a_noop_as_nothing_to_do(self):
        self.commit("feat(api): add one thing (#1)")
        path = self.repo / "CHANGELOG.md"
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 0)
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 1)

    def test_a_regen_commit_keeps_update_converged(self):
        self.commit("feat(api): add one thing (#1)")
        path = self.repo / "CHANGELOG.md"
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 0)
        self.run_git(self.repo, "add", "CHANGELOG.md")
        self.run_git(
            self.repo,
            "commit",
            "-q",
            "-m",
            "docs(26): regenerate Unreleased after the master merge (#1)",
        )
        self.assertEqual(self.run_main("update", "--file", str(path), "--relative-links"), 1)
        text = path.read_text(encoding="utf-8")
        self.assertIn("add one thing", text)
        self.assertNotIn("regenerate Unreleased", text)

    def test_an_unknown_from_ref_is_a_usage_error(self):
        self.commit("feat(api): add one thing (#1)")
        code = self.run_main("render", "--from", "no-such-ref-anywhere")
        self.assertEqual(code, 4)

    def test_a_repo_git_cannot_reach_is_unreachable(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(changelog.main(["render"], cwd=tmp), 3)

    def test_render_links_use_the_repo_url_flag(self):
        self.commit("feat(api): add one thing (#1)")
        out = self.capture_main("render", "--repo-url", EXAMPLE, "--version", "0.1.0")
        self.assertIn(f"([#1]({EXAMPLE}/issues/1))", out)

    def capture_main(self, *args):
        import io
        from contextlib import redirect_stdout

        out = io.StringIO()
        with redirect_stdout(out):
            code = self.run_main(*args)
        self.assertEqual(code, 0)
        return out.getvalue()


if __name__ == "__main__":
    unittest.main()
