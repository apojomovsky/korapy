"""The release script (`scripts/release.py`): every gate fires in a test.

Pure checks run directly; `collect`, dry runs and real runs go through
fake git and filesystem seams, so no test reads the real tree or touches
the network. `LocalState` alone runs git, in a scratch clone. The one stamp test builds its proof with
the real (pure) `checkstamp` helper.
"""

import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from korapy import checkstamp
from tests.test_gitrun import graft
from tests.test_reviewrecord import git_in

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release.py"
_spec = importlib.util.spec_from_file_location("release_script", SCRIPT)
assert _spec and _spec.loader
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

GENERATOR = Path(__file__).resolve().parent.parent / "scripts" / "changelog.py"
_gspec = importlib.util.spec_from_file_location("changelog_script", GENERATOR)
assert _gspec and _gspec.loader
changelog = importlib.util.module_from_spec(_gspec)
_gspec.loader.exec_module(changelog)

PLACEHOLDER = changelog.HIGHLIGHTS_PLACEHOLDER

CHANGELOG = f"""# Changelog

## [Unreleased]

### Highlights

{PLACEHOLDER}

## [0.2.0] - 2026-11-30

### Highlights

The 0.2.0 baseline repeats the loop with less waiting: a faster pass
and a quieter dashboard.

### Added

- the release tooling

## [0.1.0] - 2026-11-01

### Highlights

The first baseline.
"""

TREE = "abc123tree"
NOW = 1_700_000_000.0


def fresh_stamp(tree=TREE, now=NOW):
    return checkstamp.format_stamp(tree, checkstamp.MATRIX_PYTHONS, now)


def good_facts(**over):
    fields = {
        "branch": "master",
        "clean": True,
        "head": "abc123",
        "tree": TREE,
        "behind": 0,
        "ahead": 0,
        "tags": ("v0.1.0",),
        "changelog": CHANGELOG,
        "stamp_text": fresh_stamp(),
        "now": NOW,
    }
    fields.update(over)
    return release.ReleaseFacts(**fields)


class FakeGit:
    """Scripted git: {(args): (returncode, stdout)}, recording every call."""

    def __init__(self, script):
        self.script = {tuple(args): out for args, out in script.items()}
        self.calls = []

    def __call__(self, args, cwd):
        args = tuple(args)
        self.calls.append((args, cwd))
        return self.script.get(args, (0, ""))


class FakeRun:
    """Scripted subprocess runs: {(args): (returncode, stdout)}, recorded."""

    def __init__(self, script=None):
        self.script = {tuple(args): out for args, out in (script or {}).items()}
        self.calls = []

    def __call__(self, args, cwd):
        args = tuple(args)
        self.calls.append((args, cwd))
        return self.script.get(args, (0, ""))


class FakeFiles:
    """A dict filesystem: missing reads raise OSError, writes record."""

    def __init__(self, files):
        self.files = dict(files)
        self.writes = {}

    def read(self, path):
        if path not in self.files:
            raise OSError(f"no such file: {path}")
        return self.files[path]

    def write(self, path, text):
        self.writes[path] = text
        self.files[path] = text


def seams_for(git=None, files=None, stamp=None, now=NOW, run=None):
    git = FakeGit(git or {})
    stored = FakeFiles(files or {})
    runner = FakeRun(run or {})
    seams = release.Seams(
        git=git,
        run=runner,
        read=stored.read,
        write=stored.write,
        now=lambda: now,
        stamp=(lambda tree: stamp) if stamp is not None else lambda tree: "",
    )
    return seams, git, stored, runner


def run_main(argv, seams, cwd="/repo"):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = release.main(argv, cwd=cwd, seams=seams)
    return code, out.getvalue(), err.getvalue()


class ParseRequested(unittest.TestCase):
    def test_a_plain_version_parses(self):
        self.assertEqual(release.parse_requested("0.2.0"), (0, 2, 0))

    def test_surrounding_whitespace_is_fine(self):
        self.assertEqual(release.parse_requested("  0.2.0\n"), (0, 2, 0))

    def test_anything_else_is_a_usage_error(self):
        for bad in ("", "1.2", "v1.2.3", "x.y.z", "1..3"):
            with self.subTest(bad=bad):
                with self.assertRaises(release.UsageError):
                    release.parse_requested(bad)

    def test_a_quoted_injection_is_a_usage_error(self):
        for bad in ('0.2.0"\nfoo', '0.2.0"\n[project]\nversion = "9.9.9', "0.2.0\nfoo"):
            with self.subTest(bad=bad):
                with self.assertRaises(release.UsageError):
                    release.parse_requested(bad)

    def test_the_tag_name(self):
        self.assertEqual(release.tag_name((0, 2, 0)), "v0.2.0")

    def test_the_last_tag_is_the_maximum(self):
        self.assertEqual(
            release.last_tag_version(("v0.1.0", "v0.2.0", "not-a-tag", "v0.10.0")),
            (0, 10, 0),
        )

    def test_no_tags_is_none(self):
        self.assertIsNone(release.last_tag_version(()))

    def test_non_string_tags_are_skipped(self):
        self.assertEqual(
            release.last_tag_version((None, 123, "v0.2.0", "nope")),
            (0, 2, 0),
        )


class ChangelogSection(unittest.TestCase):
    def test_the_section_body_is_found(self):
        section = release.find_section(CHANGELOG, (0, 2, 0))
        self.assertIsNotNone(section)
        assert section is not None
        self.assertIn("### Highlights", section)
        self.assertNotIn("## [0.1.0]", section)

    def test_unreleased_never_counts(self):
        self.assertIsNone(release.find_section(CHANGELOG, (9, 9, 9)))

    def test_a_missing_section_is_none(self):
        self.assertIsNone(release.find_section("nothing here\n", (0, 2, 0)))

    def test_curated_highlights_pass(self):
        section = release.find_section(CHANGELOG, (0, 2, 0))
        assert section is not None
        self.assertTrue(release.highlights_ok(section))

    def test_the_placeholder_matches_the_generator(self):
        self.assertTrue(PLACEHOLDER)
        self.assertIsNotNone(release.HIGHLIGHTS_PLACEHOLDER_RE.search(PLACEHOLDER))

    def test_the_placeholder_refuses(self):
        section = release.find_section(CHANGELOG, (0, 1, 0)) or ""
        unreleased = f"# Changelog\n\n## [Unreleased]\n\n### Highlights\n\n{PLACEHOLDER}\n"
        self.assertFalse(release.highlights_ok(unreleased))
        self.assertFalse(release.highlights_ok(""))
        self.assertFalse(release.highlights_ok("### Fixed\n\n- something\n"))

    def test_notes_drop_the_title_line(self):
        notes = release.extract_notes(CHANGELOG, (0, 2, 0))
        self.assertIsNotNone(notes)
        assert notes is not None
        self.assertTrue(notes.startswith("### Highlights"))
        self.assertNotIn("## [0.2.0]", notes)

    def test_notes_without_a_section_is_none(self):
        self.assertIsNone(release.extract_notes(CHANGELOG, (9, 9, 9)))


class BumpPyproject(unittest.TestCase):
    def test_the_version_line_moves(self):
        text = '[project]\nname = "korapy"\nversion = "0.1.0"\n'
        self.assertEqual(
            release.bump_pyproject(text, (0, 2, 0)),
            '[project]\nname = "korapy"\nversion = "0.2.0"\n',
        )

    def test_a_missing_version_line_is_none(self):
        self.assertIsNone(release.bump_pyproject('[project]\nname = "korapy"\n', (0, 2, 0)))

    def test_a_version_pin_outside_project_is_untouched(self):
        text = '[tool.other]\nversion = "9.9.9"\n[project]\nversion = "0.1.0"\n'
        self.assertEqual(
            release.bump_pyproject(text, (0, 2, 0)),
            '[tool.other]\nversion = "9.9.9"\n[project]\nversion = "0.2.0"\n',
        )

    def test_no_project_section_is_none(self):
        self.assertIsNone(release.bump_pyproject('version = "0.1.0"\n', (0, 2, 0)))


class Decide(unittest.TestCase):
    def test_a_releasable_tree_has_no_problems(self):
        self.assertEqual(release.decide(good_facts(), (0, 2, 0)), [])

    def test_a_first_release_needs_no_earlier_tag(self):
        self.assertEqual(release.decide(good_facts(tags=()), (0, 1, 0)), [])

    def test_a_release_note_in_unreleased_does_not_count(self):
        self.assertTrue(
            any(
                "no [0.2.0] section" in problem
                for problem in release.decide(good_facts(changelog="# Changelog\n"), (0, 2, 0))
            )
        )

    def test_a_wrong_branch_is_refused(self):
        (problem,) = release.decide(good_facts(branch="feat/908-thing"), (0, 2, 0))
        self.assertIn("master", problem)

    def test_a_dirty_tree_is_refused(self):
        (problem,) = release.decide(good_facts(clean=False), (0, 2, 0))
        self.assertIn("uncommitted", problem)

    def test_an_unresolvable_remote_is_refused(self):
        (problem,) = release.decide(good_facts(behind=None), (0, 2, 0))
        self.assertIn("origin", problem)

    def test_a_tree_behind_the_remote_is_refused(self):
        (problem,) = release.decide(good_facts(behind=2), (0, 2, 0))
        self.assertIn("behind", problem)

    def test_a_tree_ahead_of_the_remote_is_refused(self):
        (problem,) = release.decide(good_facts(ahead=1), (0, 2, 0))
        self.assertIn("ahead", problem)

    def test_an_unknown_push_state_is_refused(self):
        (problem,) = release.decide(good_facts(ahead=None), (0, 2, 0))
        self.assertIn("unknown", problem)

    def test_unlistable_tags_are_refused(self):
        (problem,) = release.decide(good_facts(tags=None), (0, 2, 0))
        self.assertIn("tag", problem)

    def test_a_taken_tag_is_refused(self):
        (problem,) = release.decide(good_facts(tags=("v0.1.0", "v0.2.0")), (0, 2, 0))
        self.assertIn("v0.2.0", problem)

    def test_a_version_below_the_last_tag_is_refused(self):
        for requested in ((0, 1, 0), (0, 2, 0)):
            with self.subTest(requested=requested):
                facts = good_facts(tags=("v0.3.0",))
                (problem,) = release.decide(facts, requested)
                self.assertIn("not greater", problem)

    def test_a_missing_changelog_is_refused(self):
        (problem,) = release.decide(good_facts(changelog=None), (0, 2, 0))
        self.assertIn("CHANGELOG.md", problem)

    def test_a_missing_section_is_refused(self):
        (problem,) = release.decide(good_facts(changelog="# Changelog\n"), (0, 2, 0))
        self.assertIn("[0.2.0]", problem)

    def test_uncurated_highlights_are_refused(self):
        flat = CHANGELOG.replace(
            "The 0.2.0 baseline repeats the loop with less waiting: a faster pass\nand a quieter dashboard.",
            PLACEHOLDER,
        )
        (problem,) = release.decide(good_facts(changelog=flat), (0, 2, 0))
        self.assertIn("Highlights", problem)

    def test_each_spent_stamp_is_refused(self):
        cases = {
            "missing": "",
            "corrupt": "not a stamp",
            "different-tree": fresh_stamp(tree="other"),
            "different-pythons": checkstamp.format_stamp(TREE, ("3.11",), NOW),
            "stale": checkstamp.format_stamp(
                TREE, checkstamp.MATRIX_PYTHONS, NOW - checkstamp.STAMP_MAX_AGE_S - 1
            ),
        }
        for name, stamp in cases.items():
            with self.subTest(stamp=name):
                (problem,) = release.decide(good_facts(stamp_text=stamp), (0, 2, 0))
                self.assertIn("make check", problem)

    def test_the_plan_lists_commit_tag_and_push(self):
        problems, actions = release.plan(good_facts(), (0, 2, 0))
        self.assertEqual(problems, [])
        self.assertEqual(len(actions), 5)
        write, lock, commit, tag, push = actions
        assert isinstance(write, release.WriteVersion)
        assert isinstance(lock, release.UvLock)
        assert isinstance(commit, release.GitCommit)
        assert isinstance(tag, release.GitTag)
        assert isinstance(push, release.PrintPush)
        self.assertEqual(commit.message, "chore(release): v0.2.0")
        self.assertEqual(tag.name, "v0.2.0")
        self.assertEqual(push.command, "git push origin master v0.2.0")

    def test_a_failed_status_refuses_with_its_own_line(self):
        (problem,) = release.decide(good_facts(status_ok=False, clean=False), (0, 2, 0))
        self.assertIn("git status failed", problem)

    def test_a_failed_branch_refuses_with_its_own_line(self):
        facts = good_facts(branch="", branch_ok=False)
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("git rev-parse failed", problem)
        self.assertNotIn("on branch", problem)

    def test_a_failed_fetch_refuses_with_its_own_line(self):
        facts = good_facts(fetch_ok=False, behind=None, ahead=None)
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("git fetch origin failed", problem)


class RefusalCode(unittest.TestCase):
    def test_an_unreachable_remote_is_exit_3(self):
        for facts in (
            good_facts(fetch_ok=False, behind=None, ahead=None),
            good_facts(behind=None),
            good_facts(ahead=None),
        ):
            with self.subTest(facts=facts):
                problems = release.decide(facts, (0, 2, 0))
                self.assertTrue(problems)
                self.assertEqual(release.refusal_code(facts, problems), 3)

    def test_a_local_gate_stays_exit_1_without_a_fetch(self):
        for facts in (
            good_facts(branch="feat/908-thing", fetch_ok=False, behind=None, ahead=None),
            good_facts(branch="", branch_ok=False, fetch_ok=False),
            good_facts(status_ok=False, clean=False, fetch_ok=False),
            good_facts(clean=False, fetch_ok=False),
        ):
            with self.subTest(facts=facts):
                problems = release.decide(facts, (0, 2, 0))
                self.assertTrue(problems)
                self.assertEqual(release.refusal_code(facts, problems), 1)

    def test_other_gates_stay_exit_1(self):
        for facts in (
            good_facts(behind=2),
            good_facts(ahead=1),
            good_facts(tags=None),
            good_facts(changelog=None),
        ):
            with self.subTest(facts=facts):
                problems = release.decide(facts, (0, 2, 0))
                self.assertTrue(problems)
                self.assertEqual(release.refusal_code(facts, problems), 1)

    def test_no_problems_is_exit_1(self):
        self.assertEqual(release.refusal_code(good_facts(), []), 1)


class LocalState(unittest.TestCase):
    """The counts are against the remote branch, whatever the clone holds."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-release-")
        self.addCleanup(tmp.cleanup)
        origin = os.path.join(tmp.name, "origin.git")
        self.clone = os.path.join(tmp.name, "clone")
        git_in(tmp.name, "init", "-q", "--bare", "-b", "master", origin)
        git_in(tmp.name, "init", "-q", "-b", "master", self.clone)
        git_in(self.clone, "remote", "add", "origin", origin)
        self.base = self.commit("one")
        git_in(self.clone, "push", "-q", "origin", "master")

    def commit(self, message):
        git_in(self.clone, "commit", "-q", "--allow-empty", "-m", message)
        return git_in(self.clone, "rev-parse", "HEAD")

    def counts(self):
        seams = release.Seams(read=lambda path: CHANGELOG, now=lambda: NOW, stamp=lambda tree: "")
        facts = release.collect(self.clone, seams)
        return facts.behind, facts.ahead

    def test_a_tag_named_like_the_base_hides_no_commit(self):
        ahead = self.commit("two")
        git_in(self.clone, "tag", "origin/master", ahead)
        self.assertEqual(self.counts(), (0, 1))
        git_in(self.clone, "push", "-q", "origin", "master")
        git_in(self.clone, "reset", "-q", "--hard", self.base)
        git_in(self.clone, "tag", "-f", "origin/master", self.base)
        self.assertEqual(self.counts(), (1, 0))

    def test_the_base_is_the_branch_the_release_fetches_and_pushes(self):
        self.assertEqual(release.BASE_NAME, f"{release.REMOTE}/{release.DEFAULT_BRANCH}")

    def test_a_graft_hides_no_commit(self):
        graft(self.clone, self.base, self.commit("two"))
        self.assertEqual(self.counts(), (0, 1))


class GitSeam(unittest.TestCase):
    def test_a_slow_fetch_or_commit_is_not_stopped(self):
        done = subprocess.CompletedProcess(["git"], 0, b"ok\n", b"")
        with mock.patch.object(subprocess, "run", return_value=done) as run:
            self.assertEqual(release.default_git(("fetch", "origin"), "/work"), (0, "ok\n"))
        self.assertIsNone(run.call_args.kwargs["timeout"])


class Collect(unittest.TestCase):
    def test_facts_come_from_the_seams(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("fetch", "origin"): (0, ""),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            }
        )
        seen = []
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: seen.append(tree) or fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        # The ship reads the releasing tree's own proof file, so a
        # foreign tree's proof never gates this release.
        self.assertEqual(seen, [TREE])
        self.assertEqual(facts.branch, "master")
        self.assertTrue(facts.clean)
        self.assertTrue(facts.status_ok)
        self.assertTrue(facts.fetch_ok)
        self.assertIn(("fetch", "origin"), [call for call, _ in git.calls])
        self.assertEqual(facts.tags, ("v0.1.0",))
        self.assertEqual(facts.changelog, CHANGELOG)
        self.assertEqual(release.decide(facts, (0, 2, 0)), [])

    def test_a_failed_fetch_leaves_the_counts_unknown(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("fetch", "origin"): (1, "fatal: unable to connect\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            }
        )
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        self.assertFalse(facts.fetch_ok)
        self.assertIsNone(facts.behind)
        self.assertIsNone(facts.ahead)
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("git fetch origin failed", problem)

    def test_a_failed_status_is_not_reported_as_dirt(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (1, "fatal: index lock exists\n"),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("fetch", "origin"): (0, ""),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            }
        )
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        self.assertFalse(facts.status_ok)
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("git status failed", problem)

    def test_a_wrong_branch_never_fetches(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "feat/908-thing\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            }
        )
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        self.assertNotIn(("fetch", "origin"), [call for call, _ in git.calls])
        self.assertFalse(facts.fetch_ok)
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("master", problem)

    def test_a_dirty_tree_never_fetches(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, " M pyproject.toml\n"),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            }
        )
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        self.assertNotIn(("fetch", "origin"), [call for call, _ in git.calls])
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("uncommitted", problem)

    def test_a_failed_branch_never_fetches(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (1, "fatal: HEAD is corrupt\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            }
        )
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        self.assertFalse(facts.branch_ok)
        self.assertNotIn(("fetch", "origin"), [call for call, _ in git.calls])
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("git rev-parse failed", problem)

    def test_a_failed_status_never_fetches(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (1, "fatal: index lock exists\n"),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            }
        )
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        self.assertNotIn(("fetch", "origin"), [call for call, _ in git.calls])
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("git status failed", problem)

    def test_a_failed_tag_list_reads_as_unknown(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (1, "fatal: not a git repository\n"),
            }
        )
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        self.assertIsNone(facts.tags)
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("tag", problem)

    def test_a_failed_ahead_count_reads_as_unknown(self):
        git = FakeGit(
            {
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (
                    1,
                    "fatal: no such ref\n",
                ),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            }
        )
        seams = release.Seams(
            git=git,
            read=lambda path: CHANGELOG,
            write=lambda path, text: None,
            now=lambda: NOW,
            stamp=lambda tree: fresh_stamp(),
        )
        facts = release.collect("/repo", seams)
        self.assertIsNone(facts.ahead)
        (problem,) = release.decide(facts, (0, 2, 0))
        self.assertIn("unknown", problem)


class DryRun(unittest.TestCase):
    def test_a_dry_run_changes_nothing(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0", "--dry-run"], seams)
        self.assertEqual(code, 0, err)
        self.assertIn("would re-lock: uv lock refreshes uv.lock", out)
        self.assertIn("would commit: chore(release): v0.2.0", out)
        self.assertIn("would tag: v0.2.0", out)
        self.assertIn("push with: git push origin master v0.2.0", out)
        self.assertEqual(stored.writes, {})
        self.assertEqual(runner.calls, [])
        mutating = [call for call in git.calls if call[0][:1] in (("commit",), ("tag",))]
        mutating = [call for call in mutating if call[0] != ("tag", "--list", "v*")]
        self.assertEqual(mutating, [])

    def test_a_failed_fetch_refuses_before_any_change(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("fetch", "origin"): (1, "fatal: unable to connect\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={"/repo/CHANGELOG.md": CHANGELOG},
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0", "--dry-run"], seams)
        self.assertEqual(code, 3)
        self.assertIn("git fetch origin failed", err)
        self.assertEqual(stored.writes, {})
        self.assertEqual(runner.calls, [])

    def test_an_unreadable_behind_count_refuses_with_exit_3(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("fetch", "origin"): (0, ""),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (
                    1,
                    "fatal: no such ref\n",
                ),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={"/repo/CHANGELOG.md": CHANGELOG},
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0", "--dry-run"], seams)
        self.assertEqual(code, 3)
        self.assertIn("does not resolve", err)
        self.assertEqual(stored.writes, {})

    def test_an_unreadable_ahead_count_refuses_with_exit_3(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("fetch", "origin"): (0, ""),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (
                    1,
                    "fatal: no such ref\n",
                ),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={"/repo/CHANGELOG.md": CHANGELOG},
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0", "--dry-run"], seams)
        self.assertEqual(code, 3)
        self.assertIn("unknown", err)
        self.assertEqual(stored.writes, {})

    def test_a_wrong_branch_refuses_before_any_fetch(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "feat/908-thing\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={"/repo/CHANGELOG.md": CHANGELOG},
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0", "--dry-run"], seams)
        self.assertEqual(code, 1)
        self.assertIn("master", err)
        self.assertNotIn(("fetch", "origin"), [call for call, _ in git.calls])
        self.assertEqual(stored.writes, {})

    def test_a_failed_status_refuses_before_any_change(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (1, "fatal: index lock exists\n"),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("fetch", "origin"): (0, ""),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={"/repo/CHANGELOG.md": CHANGELOG},
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0", "--dry-run"], seams)
        self.assertEqual(code, 1)
        self.assertIn("git status failed", err)
        self.assertNotIn("uncommitted changes", err)
        self.assertEqual(stored.writes, {})

    def test_a_refusal_reports_and_changes_nothing(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, " M pyproject.toml\n"),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={"/repo/CHANGELOG.md": CHANGELOG},
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0", "--dry-run"], seams)
        self.assertEqual(code, 1)
        self.assertIn("uncommitted", err)
        self.assertEqual(stored.writes, {})

    def test_a_missing_version_is_a_usage_error(self):
        seams, _, _, _ = seams_for()
        code, _, err = run_main([], seams)
        self.assertEqual(code, 4)
        self.assertIn("VERSION", err)

    def test_a_bad_version_is_a_usage_error(self):
        seams, _, _, _ = seams_for()
        code, _, err = run_main(["nope"], seams)
        self.assertEqual(code, 4)
        self.assertIn("X.Y.Z", err)


class RealRun(unittest.TestCase):
    def test_a_run_bumps_relocks_commits_tags_and_prints_the_push(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("add", "pyproject.toml", "uv.lock"): (0, ""),
                ("commit", "-m", "chore(release): v0.2.0"): (0, ""),
                ("tag", "-a", "v0.2.0", "-m", "v0.2.0"): (0, ""),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
                "/repo/uv.lock": 'version = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )
        lock_calls = []

        def fake_lock(args, cwd):
            lock_calls.append(tuple(args))
            if tuple(args) == ("uv", "lock"):
                stored.files["/repo/uv.lock"] = stored.files["/repo/uv.lock"].replace(
                    "0.1.0", "0.2.0"
                )
                return 0, ""
            raise AssertionError(f"unexpected run: {args!r}")

        seams.run = fake_lock
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 0, err)
        self.assertIn('version = "0.2.0"', stored.files["/repo/pyproject.toml"])
        self.assertIn("0.2.0", stored.files["/repo/uv.lock"])
        self.assertIn(("uv", "lock"), lock_calls)
        self.assertIn("release: re-locked: uv lock refreshed uv.lock", out)
        self.assertIn(("add", "pyproject.toml", "uv.lock"), [call for call, _ in git.calls])
        self.assertIn("release: push with: git push origin master v0.2.0", out)
        self.assertIn(("commit", "-m", "chore(release): v0.2.0"), [c for c, _ in git.calls])

    def test_a_failed_lock_refuses_with_exit_1(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
            run={("uv", "lock"): (1, "error: the lockfile is out of date\n")},
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: uv lock failed", err)
        self.assertNotIn("release: push with:", out)
        committed = [call for call, _ in git.calls if call[:1] == ("commit",)]
        self.assertEqual(committed, [])

    def test_a_failed_add_refuses_with_exit_1(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("add", "pyproject.toml", "uv.lock"): (1, "fatal: pathspec failed\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: git add pyproject.toml uv.lock failed", err)
        self.assertNotIn("release: push with:", out)

    def test_a_failed_commit_refuses_with_exit_1(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("add", "pyproject.toml", "uv.lock"): (0, ""),
                ("commit", "-m", "chore(release): v0.2.0"): (1, "fatal: hook declined\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: git commit failed", err)
        self.assertNotIn("release: push with:", out)

    def test_a_failed_tag_loses_the_race_with_exit_2(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("add", "pyproject.toml", "uv.lock"): (0, ""),
                ("commit", "-m", "chore(release): v0.2.0"): (0, ""),
                ("tag", "-a", "v0.2.0", "-m", "v0.2.0"): (
                    128,
                    "fatal: tag 'v0.2.0' already exists\n",
                ),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 2)
        self.assertIn("release: git tag v0.2.0 failed", err)
        self.assertIn(("commit", "-m", "chore(release): v0.2.0"), [c for c, _ in git.calls])
        self.assertNotIn("release: push with:", out)

    def test_a_failed_lock_restores_the_half_applied_tree(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
            run={("uv", "lock"): (1, "error: the lockfile is out of date\n")},
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: uv lock failed", err)
        calls = [call for call, _ in git.calls]
        self.assertIn(("reset", "HEAD", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertIn(("checkout", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertIn("git checkout -- pyproject.toml uv.lock", err)
        self.assertNotIn("release: push with:", out)

    def test_a_failed_add_restores_the_half_applied_tree(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("add", "pyproject.toml", "uv.lock"): (1, "fatal: pathspec failed\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: git add pyproject.toml uv.lock failed", err)
        calls = [call for call, _ in git.calls]
        self.assertIn(("reset", "HEAD", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertIn(("checkout", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertIn("git checkout -- pyproject.toml uv.lock", err)
        self.assertNotIn("release: push with:", out)

    def test_a_failed_restore_warns_instead_of_claiming(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("checkout", "--", "pyproject.toml", "uv.lock"): (
                    1,
                    "fatal: could not restore\n",
                ),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
            run={("uv", "lock"): (1, "error: the lockfile is out of date\n")},
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: uv lock failed", err)
        self.assertIn("may still be dirty", err)
        self.assertNotIn("to restore the half-applied tree", err)
        self.assertNotIn("release: push with:", out)

    def test_a_failed_commit_restores_the_staged_tree(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("add", "pyproject.toml", "uv.lock"): (0, ""),
                ("commit", "-m", "chore(release): v0.2.0"): (1, "fatal: hook declined\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: git commit failed", err)
        calls = [call for call, _ in git.calls]
        self.assertIn(("reset", "HEAD", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertIn(("checkout", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertIn("git checkout -- pyproject.toml uv.lock", err)
        self.assertNotIn("release: push with:", out)

    def test_a_failed_write_restores_the_half_applied_tree(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )

        def failing_write(path, text):
            raise OSError("disk full")

        seams.write = failing_write
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: cannot write pyproject.toml", err)
        calls = [call for call, _ in git.calls]
        self.assertIn(("reset", "HEAD", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertIn(("checkout", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertIn("git checkout -- pyproject.toml uv.lock", err)
        self.assertNotIn("release: push with:", out)

    def test_a_failed_reset_warns_instead_of_claiming(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("reset", "HEAD", "--", "pyproject.toml", "uv.lock"): (
                    1,
                    "fatal: index lock exists\n",
                ),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
            run={("uv", "lock"): (1, "error: the lockfile is out of date\n")},
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: uv lock failed", err)
        self.assertIn("may still be dirty", err)
        self.assertIn("fatal: index lock exists", err)
        self.assertNotIn("to restore the half-applied tree", err)
        self.assertNotIn("release: push with:", out)

    def test_a_doubly_failed_restore_joins_both_details(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("reset", "HEAD", "--", "pyproject.toml", "uv.lock"): (
                    1,
                    "fatal: index lock exists\n",
                ),
                ("checkout", "--", "pyproject.toml", "uv.lock"): (
                    1,
                    "fatal: could not restore\n",
                ),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
            run={("uv", "lock"): (1, "error: the lockfile is out of date\n")},
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: uv lock failed", err)
        self.assertIn("may still be dirty", err)
        self.assertIn("fatal: index lock exists", err)
        self.assertIn("fatal: could not restore", err)
        self.assertNotIn("to restore the half-applied tree", err)
        self.assertNotIn("release: push with:", out)

    def test_an_empty_restore_detail_falls_back_to_exit_code(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("reset", "HEAD", "--", "pyproject.toml", "uv.lock"): (1, ""),
                ("checkout", "--", "pyproject.toml", "uv.lock"): (2, ""),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
            run={("uv", "lock"): (1, "error: the lockfile is out of date\n")},
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: uv lock failed", err)
        self.assertIn("may still be dirty", err)
        self.assertIn("restore failed: exit 1; exit 2", err)
        self.assertNotIn("to restore the half-applied tree", err)
        self.assertNotIn("release: push with:", out)

    def test_a_failed_tag_prints_the_reset_unwind(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
                ("add", "pyproject.toml", "uv.lock"): (0, ""),
                ("commit", "-m", "chore(release): v0.2.0"): (0, ""),
                ("tag", "-a", "v0.2.0", "-m", "v0.2.0"): (
                    128,
                    "fatal: tag 'v0.2.0' already exists\n",
                ),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nversion = "0.1.0"\n',
            },
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 2)
        self.assertIn("release: git tag v0.2.0 failed", err)
        self.assertIn("git reset HEAD~1", err)
        self.assertNotIn("--hard", err)
        calls = [call for call, _ in git.calls]
        self.assertNotIn(("checkout", "--", "pyproject.toml", "uv.lock"), calls)
        self.assertNotIn("release: push with:", out)

    def test_a_vanished_version_line_refuses_with_exit_1(self):
        seams, git, stored, runner = seams_for(
            git={
                ("rev-parse", "--abbrev-ref", "HEAD"): (0, "master\n"),
                ("status", "--porcelain"): (0, ""),
                ("rev-parse", "HEAD"): (0, "abc123\n"),
                ("rev-parse", "HEAD^{tree}"): (0, TREE + "\n"),
                ("rev-list", "--count", "HEAD..refs/remotes/origin/master"): (0, "0\n"),
                ("rev-list", "--count", "refs/remotes/origin/master..HEAD"): (0, "0\n"),
                ("tag", "--list", "v*"): (0, "v0.1.0\n"),
            },
            files={
                "/repo/CHANGELOG.md": CHANGELOG,
                "/repo/pyproject.toml": '[project]\nname = "korapy"\n',
            },
            stamp=fresh_stamp(),
        )
        code, out, err = run_main(["0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("release: no [project] version line", err)
        mutating = [call for call in git.calls if call[0][:1] in (("commit",), ("tag",))]
        mutating = [call for call in mutating if call[0] != ("tag", "--list", "v*")]
        self.assertEqual(mutating, [])

    def test_a_plan_without_a_push_command_refuses(self):
        seams, _, _, _ = seams_for()
        lines = []
        code = release.apply([], (0, 2, 0), "/repo", seams, lines.append)
        self.assertEqual(code, 1)


class Notes(unittest.TestCase):
    def test_notes_print_the_section(self):
        seams, _, _, _ = seams_for(files={"/repo/CHANGELOG.md": CHANGELOG})
        code, out, err = run_main(["--notes", "0.2.0"], seams)
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("### Highlights"))
        self.assertNotIn("## [0.2.0]", out)

    def test_notes_without_a_section_refuse(self):
        seams, _, _, _ = seams_for(files={"/repo/CHANGELOG.md": CHANGELOG})
        code, _, err = run_main(["--notes", "9.9.9"], seams)
        self.assertEqual(code, 1)
        self.assertIn("[9.9.9]", err)

    def test_notes_without_a_changelog_refuse(self):
        seams, _, _, _ = seams_for(files={})
        code, _, err = run_main(["--notes", "0.2.0"], seams)
        self.assertEqual(code, 1)
        self.assertIn("CHANGELOG.md", err)

    def test_notes_with_a_bad_version_are_a_usage_error(self):
        seams, _, _, _ = seams_for()
        code, _, err = run_main(["--notes", "nope"], seams)
        self.assertEqual(code, 4)

    def test_notes_with_a_version_are_a_usage_error(self):
        seams, git, stored, runner = seams_for(files={"/repo/CHANGELOG.md": CHANGELOG})
        code, _, err = run_main(["--notes", "0.2.0", "0.3.0"], seams)
        self.assertEqual(code, 4)
        self.assertIn("--notes", err)
        self.assertEqual(stored.writes, {})
        self.assertEqual([call for call, _ in git.calls], [])


if __name__ == "__main__":
    unittest.main()
