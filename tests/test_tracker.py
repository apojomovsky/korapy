"""The tracker interface and its GitHub adapter. Fakes only; no network."""

import calendar
import json
import unittest
from typing import Any

from korapy import hold, tracker
from korapy.github import gh as ghmod
from korapy.github import tracker as ghtracker

T0 = calendar.timegm((2026, 10, 28, 12, 0, 0, 0, 0, 0))
ISO0 = "2026-10-28T12:00:00Z"
ISO1 = "2026-10-28T13:00:00Z"
T1 = T0 + 3600.0


def item_payload(number, **over):
    """One issues-endpoint payload with sane defaults; override any field."""
    payload = {
        "number": number,
        "title": f"Title {number}",
        "body": f"Body {number}",
        "state": "open",
        "user": {"login": "alice"},
        "labels": [{"name": "ready"}, {"name": "priority:high"}],
        "assignees": [{"login": "bob"}],
        "html_url": f"https://example.com/acme/app/{number}",
        "updated_at": ISO0,
    }
    payload.update(over)
    return payload


def pull_payload(number, fork=False, **over):
    """One pulls-endpoint payload; only head.repo.fork matters here."""
    payload = {"number": number, "head": {"repo": {"fork": fork}}}
    payload.update(over)
    return payload


class FakeRun:
    """A `gh` seam double: path to JSON text or exception. Records calls."""

    def __init__(self):
        self.routes = {}
        self.calls = []

    def add(self, path, payload):
        self.routes[path] = json.dumps(payload)
        return self

    def fail(self, path, error=RuntimeError("gh failed")):
        self.routes[path] = error
        return self

    def __call__(self, args):
        self.calls.append(list(args))
        path = args[1]
        answer = self.routes.get(path, RuntimeError(f"no route for {path}"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def paths(self):
        return [args[1] for args in self.calls]


class FakeTracker:
    """An in-memory tracker double. Tests preload items and program failures."""

    def __init__(
        self,
        items=(),
        *,
        labels=(),
        refused=(),
        ensure_error=None,
        labels_error=None,
        canonical=None,
        canonical_error=None,
    ):
        self.by_key = {(item.repo, item.number): item for item in items}
        self.changes_error = None
        self.item_errors = {}
        self.items_break_after = None
        self.write_errors = {}
        self.comment_errors = {}
        self.comments_errors = {}
        self.comment_bodies = {}
        self.posted_comments = {}
        self.label_errors = {}
        self.remove_errors = {}
        self.repo_labels = {repo: set(names) for repo, names in labels}
        self.refused = set(refused)
        self.ensure_error = ensure_error
        self.labels_error = labels_error
        self.canonical = dict(canonical or {})
        self.canonical_error = canonical_error
        self.index = {}
        self.index_errors = {}
        self.index_truncated = set()
        self.calls = []

    def add(self, item):
        self.by_key[(item.repo, item.number)] = item
        return self

    def item(self, repo, number):
        self.calls.append(("item", repo, number))
        if (repo, number) in self.item_errors:
            raise tracker.TrackerError(self.item_errors[(repo, number)])
        try:
            return self.by_key[(repo, number)]
        except KeyError:
            raise tracker.TrackerError(f"unknown item {repo}#{number}") from None

    def changes(self, repo, cursor):
        self.calls.append(("changes", repo, cursor))
        if self.changes_error is not None:
            raise tracker.TrackerError(self.changes_error)
        since = tracker.parse_cursor(cursor) if cursor is not None else None
        found = [
            item
            for item in self.by_key.values()
            if item.repo == repo and (since is None or item.updated_at >= since)
        ]
        found.sort(key=lambda item: item.updated_at)
        if not found:
            return [], cursor
        return found, tracker.format_cursor(found[-1].updated_at)

    def items(self, repo):
        listed = sorted(
            (item for item in self.by_key.values() if item.repo == repo),
            key=lambda item: item.updated_at,
        )
        for index, item in enumerate(listed):
            if self.items_break_after is not None and index >= self.items_break_after:
                raise tracker.TrackerError(f"page error at index {index}")
            yield item

    def pulls_index(self, repo, max_calls, *, merged_since=None):
        """Programmed per-repo open- and merged-pulls index: {issue: [TrackerItem]}.

        The cutoff is accepted and ignored: the program states the
        index outright, so every test sees exactly what it filed.
        """
        self.calls.append(("pulls_index", repo, max_calls))
        if repo in self.index_errors:
            raise tracker.TrackerError(self.index_errors[repo])
        by_issue = {number: list(found) for number, found in self.index.get(repo, {}).items()}
        if repo in self.index_truncated:
            return tracker.PullsIndex(by_issue, 1, False)
        return tracker.PullsIndex(by_issue, 1, True)

    def write(self, repo, number, field, value):
        """Record one korapy-owned field write; programmed errors raise."""
        self.calls.append(("write", repo, number, field, value))
        if (repo, number) in self.write_errors:
            raise self.write_errors[(repo, number)]

    def comment(self, repo, number, body):
        """Record one decision comment; programmed errors raise."""
        self.calls.append(("comment", repo, number, body))
        if (repo, number) in self.comment_errors:
            raise self.comment_errors[(repo, number)]
        self.posted_comments.setdefault((repo, number), []).append(body)

    def comments(self, repo, number):
        """Comment bodies, oldest first, as a tuple; programmed errors raise.

        A ticket with programmed `comment_bodies` reads those (the
        research tests preload them); otherwise the bodies posted
        through `comment` read back (the decision tests post their
        decision line, then list to prove idempotency).
        """
        self.calls.append(("comments", repo, number))
        if (repo, number) in self.comments_errors:
            raise self.comments_errors[(repo, number)]
        if (repo, number) in self.comment_bodies:
            return tuple(self.comment_bodies[(repo, number)])
        return tuple(self.posted_comments.get((repo, number), ()))

    def add_label(self, repo, number, label):
        """Record one decision label; programmed errors raise."""
        self.calls.append(("add_label", repo, number, label))
        if (repo, number) in self.label_errors:
            raise self.label_errors[(repo, number)]

    def remove_label(self, repo, number, label, *, hold_label=None):
        """Record one loop-owned label removal; programmed errors raise.

        Removing a label the item does not carry is a no-op, the way
        the adapter reads a 404 answer. A stored item reads back without
        the removed label, the way a live re-read does after the
        adapter's delete.
        """
        self.calls.append(("remove_label", repo, number, label))
        if (repo, number) in self.remove_errors:
            raise self.remove_errors[(repo, number)]
        self.repo_labels.setdefault(repo, set()).discard(label)
        found = self.by_key.get((repo, number))
        if found is not None:
            kept = tuple(name for name in found.labels if name != label)
            self.by_key[(repo, number)] = found._replace(labels=kept)

    def close(self, repo, number):
        """Close one open item; closing a closed item succeeds."""
        self.calls.append(("close", repo, number))
        found = self.by_key.get((repo, number))
        if found is not None and getattr(found, "state", "open") != "closed":
            try:
                self.by_key[(repo, number)] = found._replace(state="closed")
            except (AttributeError, TypeError):
                pass

    def missing_labels(self, repo, *, hold_label=None):
        """Names of the bootstrap labels absent on ``repo``; a programmed error raises.

        The hold entry reads under the passed `board.hold_label`
        through the shared resolver, the way the adapter does.
        """
        self.calls.append(("missing_labels", repo, hold_label))
        if self.labels_error is not None:
            raise self.labels_error
        have = self.repo_labels.get(repo, set())
        return tuple(
            label.name for label in tracker.bootstrap_labels(hold_label) if label.name not in have
        )

    def canonical_repo(self, repo):
        """The tracker's canonical name for ``repo``; a programmed error raises."""
        self.calls.append(("canonical_repo", repo))
        if self.canonical_error is not None:
            raise self.canonical_error
        try:
            return self.canonical[repo]
        except KeyError:
            raise tracker.TrackerError(f"unknown repo {repo}") from None

    def ensure_labels(self, repo, *, hold_label=None):
        """Idempotent in-memory bootstrap: create, keep, or refuse.

        The hold entry is created under the passed `board.hold_label`
        through the shared resolver, the way the adapter does.
        """
        self.calls.append(("ensure_labels", repo, hold_label))
        if self.ensure_error is not None:
            raise self.ensure_error
        have = self.repo_labels.setdefault(repo, set())
        created, kept, refused = [], [], []
        for wanted in tracker.bootstrap_labels(hold_label):
            if wanted.name in have:
                kept.append(wanted.name)
            elif wanted.name in self.refused:
                refused.append(wanted.name)
            else:
                have.add(wanted.name)
                created.append(wanted.name)
        return tracker.LabelReport(tuple(created), tuple(kept), tuple(refused))


def reading(repo="acme/app", number=7, **over: Any):
    """One TrackerItem with sane defaults; override any field."""
    params: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "kind": "issue",
        "title": "Title",
        "body": "Body",
        "state": "open",
        "author": "alice",
        "labels": ("ready",),
        "priority": "high",
        "assignees": ("bob",),
        "url": "https://example.com/acme/app/7",
        "updated_at": float(T0),
        "from_fork": False,
    }
    params.update(over)
    return tracker.TrackerItem(**params)


class ItemTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeRun()
        self.adapter = ghtracker.GithubTracker(self.gh)

    def test_issue_payload_parses(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7))
        found = self.adapter.item("acme/app", 7)
        self.assertEqual(found.repo, "acme/app")
        self.assertEqual(found.number, 7)
        self.assertEqual(found.kind, "issue")
        self.assertEqual(found.title, "Title 7")
        self.assertEqual(found.body, "Body 7")
        self.assertEqual(found.state, "open")
        self.assertEqual(found.author, "alice")
        self.assertEqual(found.labels, ("ready", "priority:high"))
        self.assertEqual(found.priority, "high")
        self.assertEqual(found.assignees, ("bob",))
        self.assertEqual(found.url, "https://example.com/acme/app/7")
        self.assertEqual(found.updated_at, float(T0))
        self.assertFalse(found.from_fork)
        self.assertEqual(self.gh.paths(), ["repos/acme/app/issues/7"])

    def test_created_at_parses(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7, created_at=ISO0))
        found = self.adapter.item("acme/app", 7)
        self.assertEqual(found.created_at, tracker.parse_cursor(ISO0))

    def test_missing_created_at_reads_unknown(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7))
        found = self.adapter.item("acme/app", 7)
        self.assertEqual(found.created_at, 0.0)

    def test_malformed_created_at_raises(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7, created_at="yesterday"))
        with self.assertRaises(tracker.TrackerError):
            self.adapter.item("acme/app", 7)

    def test_pr_in_issues_feed_is_kind_pr(self):
        payload = item_payload(9)
        payload["pull_request"] = {"url": "https://example.com/pulls/9"}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.add("repos/acme/app/pulls/9", pull_payload(9, fork=False))
        found = self.adapter.item("acme/app", 9)
        self.assertEqual(found.kind, "pr")
        self.assertFalse(found.from_fork)

    def test_fork_pr_reads_from_fork(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.add("repos/acme/app/pulls/9", pull_payload(9, fork=True))
        self.assertTrue(self.adapter.item("acme/app", 9).from_fork)

    def test_unreadable_pull_payload_raises(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.fail("repos/acme/app/pulls/9")
        with self.assertRaises(tracker.TrackerError):
            self.adapter.item("acme/app", 9)

    def test_failed_fork_lookup_is_not_cached(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.fail("repos/acme/app/pulls/9")
        with self.assertRaises(tracker.TrackerError):
            self.adapter.item("acme/app", 9)
        self.gh.add("repos/acme/app/pulls/9", pull_payload(9, fork=False))
        found = self.adapter.item("acme/app", 9)
        self.assertFalse(found.from_fork)

    def test_pull_payload_without_a_fork_flag_raises(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.add("repos/acme/app/pulls/9", {"number": 9})
        with self.assertRaises(tracker.TrackerError):
            self.adapter.item("acme/app", 9)

    def test_deleted_fork_repo_reads_external(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.add("repos/acme/app/pulls/9", {"head": {"repo": None}})
        found = self.adapter.item("acme/app", 9)
        self.assertTrue(found.from_fork)

    def test_a_closed_pull_request_in_the_feed_reads_closed(self):
        payload = item_payload(9, state="closed")
        payload["pull_request"] = {"url": "https://example.com/pulls/9"}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.add("repos/acme/app/pulls/9", pull_payload(9, fork=False))
        found = self.adapter.item("acme/app", 9)
        self.assertEqual((found.kind, found.state), ("pr", "closed"))

    def test_pull_payload_is_cached_per_tracker(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.add("repos/acme/app/pulls/9", pull_payload(9, fork=False))
        self.adapter.item("acme/app", 9)
        self.adapter.item("acme/app", 9)
        pulls = [p for p in self.gh.paths() if p == "repos/acme/app/pulls/9"]
        self.assertEqual(len(pulls), 1)

    def test_seeded_fork_flag_costs_no_pulls_read(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.adapter.seed_forks({("acme/app", 9): True})
        found = self.adapter.item("acme/app", 9)
        self.assertTrue(found.from_fork)
        self.assertEqual(self.gh.paths(), ["repos/acme/app/issues/9"])

    def test_seeded_non_fork_flag_costs_no_pulls_read(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.adapter.seed_forks({("acme/app", 9): False})
        found = self.adapter.item("acme/app", 9)
        self.assertFalse(found.from_fork)
        self.assertEqual(self.gh.paths(), ["repos/acme/app/issues/9"])

    def test_seed_never_overrides_a_live_read(self):
        payload = item_payload(9)
        payload["pull_request"] = {}
        self.gh.add("repos/acme/app/issues/9", payload)
        self.gh.add("repos/acme/app/pulls/9", pull_payload(9, fork=True))
        self.adapter.item("acme/app", 9)
        self.adapter.seed_forks({("acme/app", 9): False})
        found = self.adapter.item("acme/app", 9)
        self.assertTrue(found.from_fork)
        pulls = [p for p in self.gh.paths() if p == "repos/acme/app/pulls/9"]
        self.assertEqual(len(pulls), 1)

    def test_gh_failure_is_a_tracker_error(self):
        self.gh.fail("repos/acme/app/issues/7")
        with self.assertRaises(tracker.TrackerError) as ctx:
            self.adapter.item("acme/app", 7)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_missing_item_is_a_tracker_error(self):
        self.gh.fail("repos/acme/app/issues/404", RuntimeError("HTTP 404"))
        with self.assertRaises(tracker.TrackerError):
            self.adapter.item("acme/app", 404)


class DependsOnExtraTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeRun()
        self.adapter = ghtracker.GithubTracker(self.gh)

    def test_issue_body_depends_on_lines_become_blocked_by_refs(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7, body="Work.\nDepends on #3 and #4"))
        found = self.adapter.item("acme/app", 7)
        self.assertEqual((found.extra or {})["blocked_by"], ["acme/app#3", "acme/app#4"])

    def test_two_depends_on_lines_combine(self):
        self.gh.add(
            "repos/acme/app/issues/7", item_payload(7, body="Depends on #8\nText.\nDepends on #5")
        )
        found = self.adapter.item("acme/app", 7)
        self.assertEqual((found.extra or {})["blocked_by"], ["acme/app#8", "acme/app#5"])

    def test_body_without_a_depends_on_line_clears_blocked_by(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7, body="Just work. See #9."))
        found = self.adapter.item("acme/app", 7)
        self.assertEqual((found.extra or {})["blocked_by"], [])

    def test_qualified_body_refs_ride_through_for_the_gate(self):
        self.gh.add(
            "repos/acme/app/issues/7", item_payload(7, body="Work.\nDepends on other/repo#5")
        )
        found = self.adapter.item("acme/app", 7)
        self.assertEqual((found.extra or {})["blocked_by"], ["other/repo#5"])

    def test_body_comes_from_the_issue_read_without_a_new_call(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7, body="Work.\nDepends on #3"))
        found = self.adapter.item("acme/app", 7)
        self.assertEqual((found.extra or {})["blocked_by"], ["acme/app#3"])
        self.assertEqual(self.gh.paths(), ["repos/acme/app/issues/7"])

    def test_listing_bodies_ride_the_feed_without_a_new_call(self):
        path = "repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=100"
        self.gh.add(path, [item_payload(7, body="Work.\nDepends on #3")])
        found = list(self.adapter.items("acme/app"))
        self.assertEqual(found[0].extra["blocked_by"], ["acme/app#3"])
        self.assertEqual(self.gh.paths(), [path])

    def test_board_mode_and_issue_mode_share_one_reader(self):
        from tests.test_board_reader import (
            BoardFakeRun,
            full_schema_fields,
            item_node,
            items_payload,
            reader_for,
            rest_issue,
            schema_payload,
        )

        body = "Work.\nDepends on #3 and #4\ndepends on #3"
        run = BoardFakeRun()
        rest_issue(run, 7, body=body)
        run.script("BoardSchemaByNumber", [schema_payload(*full_schema_fields())])
        run.script("BoardItems", [items_payload([item_node(7, values=[])])])
        reader = reader_for(run)
        board_found, _ = reader.poll(reader.schema(), max_pages=10)
        self.gh.add("repos/example/demo/issues/7", item_payload(7, body=body))
        issue_found = self.adapter.item("example/demo", 7)
        self.assertEqual(len(board_found), 1)
        self.assertEqual(
            board_found[0].extra["blocked_by"],
            (issue_found.extra or {})["blocked_by"],
        )
        self.assertEqual(
            (issue_found.extra or {})["blocked_by"],
            ["example/demo#3", "example/demo#4"],
        )


class MalformedTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeRun()
        self.adapter = ghtracker.GithubTracker(self.gh)

    def check_bad(self, payload):
        self.gh.add("repos/acme/app/issues/7", payload)
        with self.assertRaises(tracker.TrackerError):
            self.adapter.item("acme/app", 7)

    def test_bad_json_is_an_error(self):
        self.gh.routes["repos/acme/app/issues/7"] = "not json{"
        with self.assertRaises(tracker.TrackerError):
            self.adapter.item("acme/app", 7)

    def test_non_dict_payload_is_an_error(self):
        self.check_bad([item_payload(7)])

    def test_bad_number_is_an_error(self):
        payload = item_payload(7)
        payload["number"] = "seven"
        self.check_bad(payload)

    def test_bad_state_is_an_error(self):
        self.check_bad(item_payload(7, state="draft"))

    def test_missing_updated_at_is_an_error(self):
        payload = item_payload(7)
        del payload["updated_at"]
        self.check_bad(payload)

    def test_bad_updated_at_is_an_error(self):
        self.check_bad(item_payload(7, updated_at="yesterday"))

    def test_bad_user_is_an_error(self):
        self.check_bad(item_payload(7, user={"login": 42}))

    def test_deleted_user_reads_empty_author(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7, user=None))
        self.assertEqual(self.adapter.item("acme/app", 7).author, "")

    def test_bad_labels_are_an_error(self):
        self.check_bad(item_payload(7, labels="ready"))
        self.check_bad(item_payload(7, labels=[{"title": "ready"}]))
        self.check_bad(item_payload(7, labels=[{"name": 42}]))

    def test_null_body_reads_empty(self):
        self.gh.add("repos/acme/app/issues/7", item_payload(7, body=None))
        self.assertEqual(self.adapter.item("acme/app", 7).body, "")

    def test_bad_assignees_are_an_error(self):
        self.check_bad(item_payload(7, assignees=[{"login": 42}]))


class PriorityTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeRun()
        self.adapter = ghtracker.GithubTracker(self.gh)

    def read_priority(self, labels):
        self.gh.add("repos/acme/app/issues/7", item_payload(7, labels=labels))
        return self.adapter.item("acme/app", 7).priority

    def test_highest_priority_label_wins(self):
        self.assertEqual(
            self.read_priority([{"name": "priority:low"}, {"name": "priority:high"}]),
            "high",
        )

    def test_urgent_outranks_high(self):
        self.assertEqual(
            self.read_priority([{"name": "priority:high"}, {"name": "priority:urgent"}]),
            "urgent",
        )

    def test_unknown_suffix_is_ignored(self):
        self.assertEqual(self.read_priority([{"name": "priority:someday"}]), "")

    def test_no_priority_label_reads_empty(self):
        self.assertEqual(self.read_priority([{"name": "ready"}]), "")


class PriorityClassTest(unittest.TestCase):
    """One resolver for a ticket's priority class: prefixed rank wins,
    else the bare low label, else empty. Fakes only; no network."""

    def test_prefixed_label_wins(self):
        self.assertEqual(tracker.priority_class(["priority:low"], "low"), "low")
        self.assertEqual(tracker.priority_class(["priority:normal"], "normal"), "normal")

    def test_bare_low_label_reads_low(self):
        self.assertEqual(tracker.priority_class(["hold", "bug", "low"], ""), "low")

    def test_prefixed_label_beats_bare_low(self):
        self.assertEqual(tracker.priority_class(["priority:high", "low"], "high"), "high")
        self.assertEqual(tracker.priority_class(["priority:normal", "low"], "normal"), "normal")

    def test_no_class_labels_read_empty(self):
        self.assertEqual(tracker.priority_class(["hold", "bug"], ""), "")
        self.assertEqual(tracker.priority_class([], ""), "")
        self.assertEqual(tracker.priority_class(None, ""), "")

    def test_board_rank_wins_over_labels(self):
        self.assertEqual(tracker.priority_class(["hold", "low"], "", {"priority": "high"}), "high")

    def test_odd_labels_and_ranks_read_empty(self):
        self.assertEqual(tracker.priority_class(["hold", 7, None], ""), "")
        self.assertEqual(tracker.priority_class(["hold"], None), "")


class SharedVocabularyTest(unittest.TestCase):
    """The adapter ranks and flags by the neutral protocol's words, not its own copies."""

    def test_the_adapter_derives_priority_from_the_shared_order(self):
        for higher, lower in zip(tracker.PRIORITIES, tracker.PRIORITIES[1:]):
            with self.subTest(higher=higher, lower=lower):
                self.assertEqual(
                    ghtracker.priority_of([f"priority:{lower}", f"priority:{higher}"]),
                    higher,
                )

    def test_the_decision_label_is_the_shared_one(self):
        self.assertIs(ghtracker.NEEDS_DECISION, tracker.NEEDS_DECISION)


class LabelApi:
    """A `gh` double for the labels endpoints: paged lists, recorded posts.

    The list endpoint pages like the adapter requests it
    (`?per_page=N&page=M`); an unpaged list call is rejected so a test
    that misses pagination fails instead of passing on one short page.
    `conflict` names labels whose create answers 422 already-exists
    (the concurrent-setup shape) and then reads back, like a label the
    other setup just created; `fail_single` names labels whose
    single-label read fails, for the fail-closed re-read path.
    """

    PATH = "repos/acme/app/labels"

    def __init__(
        self,
        have=(),
        refuse=(),
        fail_list=None,
        fail_names=(),
        fail_single=(),
        conflict=(),
        list_payload: object = None,
    ):
        self.have = dict(have)
        self.refuse = set(refuse)
        self.fail_list = fail_list
        self.fail_names = set(fail_names)
        self.fail_single = set(fail_single)
        self.conflict = set(conflict)
        self.list_payload = list_payload
        self.calls = []
        self.posted = []

    def _page(self, query):
        params = dict(pair.split("=", 1) for pair in query.split("&") if "=" in pair)
        per_page = int(params.get("per_page", "100"))
        page = int(params.get("page", "1"))
        names = list(self.have)
        start = (page - 1) * per_page
        return [
            {"name": name, "color": color, "description": desc}
            for name, (color, desc) in [(n, self.have[n]) for n in names[start : start + per_page]]
        ]

    def __call__(self, args):
        self.calls.append(list(args))
        if list(args[:2]) == ["api", self.PATH]:
            raise AssertionError(f"unpaged labels list {args!r}: request per_page and pages")
        if len(args) == 2 and args[0] == "api" and args[1].startswith(self.PATH + "?"):
            if self.fail_list is not None:
                raise self.fail_list
            if self.list_payload is not None:
                return json.dumps(self.list_payload)
            _, _, query = args[1].partition("?")
            return json.dumps(self._page(query))
        if (
            len(args) == 2
            and args[0] == "api"
            and args[1].startswith(self.PATH + "/")
            and "?" not in args[1]
        ):
            name = args[1][len(self.PATH) + 1 :]
            if name in self.fail_single:
                raise RuntimeError("gh: Not Found (HTTP 404)")
            try:
                color, desc = self.have[name]
            except KeyError:
                raise RuntimeError("gh: Not Found (HTTP 404)") from None
            return json.dumps({"name": name, "color": color, "description": desc})
        if list(args[:4]) == ["api", "--method", "POST", self.PATH]:
            fields = {}
            for flag, value in zip(args[4::2], args[5::2]):
                self.assert_flag(flag)
                key, _, val = value.partition("=")
                fields[key] = val
            name = fields.get("name")
            if name in self.fail_names:
                raise RuntimeError("gh: connection reset")
            if name in self.refuse:
                raise RuntimeError("gh: Resource not accessible by token (HTTP 403)")
            if name in self.conflict:
                self.have[name] = (fields.get("color"), fields.get("description"))
                raise RuntimeError(
                    'gh: Validation Failed: {"resource": "Label",'
                    ' "code": "already_exists"} (HTTP 422)'
                )
            self.posted.append(fields)
            self.have[name] = (fields.get("color"), fields.get("description"))
            return json.dumps({"name": name})
        raise AssertionError(f"unexpected gh call {args!r}")

    @staticmethod
    def assert_flag(flag):
        assert flag == "-f", f"unexpected flag {flag!r}"


class BootstrapLabelsTest(unittest.TestCase):
    """The bootstrap set is exactly the labels the rest of korapy reads."""

    def test_names_follow_the_rank_order(self):
        self.assertEqual(
            [label.name for label in tracker.BOOTSTRAP_LABELS],
            [
                "ready",
                "needs-triage",
                "needs-decision",
                "hold",
                "research",
                "researched",
                "priority:urgent",
                "priority:high",
                "priority:normal",
                "priority:low",
                "priority:backlog",
            ],
        )

    def test_names_agree_with_the_readers(self):
        names = [label.name for label in tracker.BOOTSTRAP_LABELS]
        self.assertIn(hold.HOLD_LABEL, names)
        self.assertIn(tracker.NEEDS_DECISION, names)
        for priority in tracker.PRIORITIES:
            self.assertIn(f"{tracker.PRIORITY_PREFIX}{priority}", names)
        self.assertEqual(len(names), len(set(names)))

    def test_hold_label_is_the_single_shared_fact(self):
        self.assertEqual(tracker.HOLD_LABEL, "hold")
        self.assertIs(hold.HOLD_LABEL, tracker.HOLD_LABEL)
        held = [label for label in tracker.BOOTSTRAP_LABELS if label.name == tracker.HOLD_LABEL]
        self.assertEqual(len(held), 1)

    def test_the_adapter_colors_cover_the_set(self):
        self.assertEqual(
            set(ghtracker._BOOTSTRAP_COLORS), {label.name for label in tracker.BOOTSTRAP_LABELS}
        )

    def test_no_hold_label_reads_as_the_fixed_set(self):
        self.assertIs(tracker.bootstrap_labels(), tracker.BOOTSTRAP_LABELS)
        self.assertIs(tracker.bootstrap_labels(None), tracker.BOOTSTRAP_LABELS)
        self.assertIs(tracker.bootstrap_labels(""), tracker.BOOTSTRAP_LABELS)
        self.assertIs(tracker.bootstrap_labels(tracker.HOLD_LABEL), tracker.BOOTSTRAP_LABELS)

    def test_a_hold_label_colliding_with_a_bootstrap_label_is_an_error(self):
        for name in ("ready", "needs-triage", "research", "priority:high"):
            with self.assertRaises(ValueError, msg=name):
                tracker.bootstrap_labels(name)

    def test_a_custom_hold_label_substitutes_only_the_hold_entry(self):
        labels = tracker.bootstrap_labels("paused")
        self.assertEqual(len(labels), len(tracker.BOOTSTRAP_LABELS))
        self.assertNotIn("hold", [label.name for label in labels])
        paused = next(label for label in labels if label.name == "paused")
        fixed = next(label for label in tracker.BOOTSTRAP_LABELS if label.name == "hold")
        self.assertEqual(paused.description, fixed.description)
        self.assertEqual(
            [label for label in labels if label.name != "paused"],
            [label for label in tracker.BOOTSTRAP_LABELS if label.name != "hold"],
        )


class RenderEnsureTest(unittest.TestCase):
    def test_created_kept_and_refused_render_on_their_own_lines(self):
        report = tracker.LabelReport(
            created=("ready",), kept=("hold", "needs-triage"), refused=("priority:high",)
        )
        self.assertEqual(
            tracker.render_ensure("acme/app", report),
            "created label ready on acme/app\n"
            "kept 2 labels on acme/app\n"
            "refused label priority:high on acme/app: ask an owner to create it,"
            " or move the board to the ops side\n",
        )

    def test_an_empty_report_renders_nothing(self):
        report = tracker.LabelReport(created=(), kept=(), refused=())
        self.assertEqual(tracker.render_ensure("acme/app", report), "")


class FakeEnsureTest(unittest.TestCase):
    def test_a_fresh_repo_creates_everything(self):
        fake = FakeTracker()
        report = fake.ensure_labels("acme/app")
        self.assertEqual(report.created, tuple(label.name for label in tracker.BOOTSTRAP_LABELS))
        self.assertEqual(report.kept, ())
        self.assertEqual(report.refused, ())
        self.assertEqual(fake.calls, [("ensure_labels", "acme/app", None)])

    def test_a_second_run_keeps_everything(self):
        fake = FakeTracker()
        first = fake.ensure_labels("acme/app")
        second = fake.ensure_labels("acme/app")
        self.assertEqual(second.created, ())
        self.assertEqual(second.kept, first.created)
        self.assertEqual(second.refused, ())

    def test_refused_labels_are_reported_and_the_rest_is_created(self):
        fake = FakeTracker(refused={"hold"})
        report = fake.ensure_labels("acme/app")
        self.assertEqual(report.refused, ("hold",))
        self.assertNotIn("hold", report.created)
        self.assertIn("ready", report.created)

    def test_a_programmed_failure_raises(self):
        fake = FakeTracker(ensure_error=tracker.TrackerError("down"))
        with self.assertRaises(tracker.TrackerError):
            fake.ensure_labels("acme/app")

    def test_a_custom_hold_label_replaces_the_hold_entry(self):
        fake = FakeTracker()
        report = fake.ensure_labels("acme/app", hold_label="paused")
        self.assertIn("paused", report.created)
        self.assertNotIn("hold", report.created)
        self.assertIn("hold", fake.missing_labels("acme/app"))
        self.assertEqual(fake.missing_labels("acme/app", hold_label="paused"), ())
        self.assertIn(("ensure_labels", "acme/app", "paused"), fake.calls)
        self.assertIn(("missing_labels", "acme/app", "paused"), fake.calls)


class EnsureLabelsTest(unittest.TestCase):
    def setUp(self):
        self.api = LabelApi()
        self.adapter = ghtracker.GithubTracker(self.api)

    def names(self):
        return [label.name for label in tracker.BOOTSTRAP_LABELS]

    def test_an_empty_repo_creates_everything(self):
        report = self.adapter.ensure_labels("acme/app")
        self.assertEqual(report.created, tuple(self.names()))
        self.assertEqual(report.kept, ())
        self.assertEqual(report.refused, ())
        self.assertEqual([posted["name"] for posted in self.api.posted], self.names())

    def test_the_create_names_name_color_and_description(self):
        self.adapter.ensure_labels("acme/app")
        posted = self.api.posted[0]
        self.assertEqual(posted["name"], "ready")
        self.assertEqual(posted["color"], ghtracker._BOOTSTRAP_COLORS["ready"])
        self.assertEqual(
            posted["description"],
            next(label.description for label in tracker.BOOTSTRAP_LABELS if label.name == "ready"),
        )

    def test_existing_labels_are_kept_byte_identical(self):
        self.api = LabelApi(have={"ready": ("ff0000", "a human-edited description")})
        adapter = ghtracker.GithubTracker(self.api)
        report = adapter.ensure_labels("acme/app")
        self.assertIn("ready", report.kept)
        self.assertEqual(
            [posted["name"] for posted in self.api.posted],
            [name for name in self.names() if name != "ready"],
        )

    def test_a_rerun_posts_nothing(self):
        self.adapter.ensure_labels("acme/app")
        self.api.posted.clear()
        report = self.adapter.ensure_labels("acme/app")
        self.assertEqual(report.created, ())
        self.assertEqual(report.kept, tuple(self.names()))
        self.assertEqual(self.api.posted, [])

    def test_a_refused_label_is_reported_and_the_pass_continues(self):
        self.api = LabelApi(refuse={"hold"})
        report = ghtracker.GithubTracker(self.api).ensure_labels("acme/app")
        self.assertEqual(report.refused, ("hold",))
        self.assertNotIn("hold", report.created)
        self.assertIn("ready", report.created)

    def test_a_failing_create_is_a_tracker_error(self):
        self.api = LabelApi(fail_names={"ready"})
        with self.assertRaises(tracker.TrackerError):
            ghtracker.GithubTracker(self.api).ensure_labels("acme/app")

    def test_a_rate_limited_create_stays_rate_limited(self):
        self.api = LabelApi()
        original = self.api

        def limited(args):
            if list(args[:4]) == ["api", "--method", "POST", LabelApi.PATH]:
                raise RuntimeError("gh: API rate limit exceeded (HTTP 403)")
            return original(args)

        with self.assertRaises(tracker.TrackerRateLimited):
            ghtracker.GithubTracker(limited).ensure_labels("acme/app")

    def test_a_failing_list_is_a_tracker_error(self):
        self.api = LabelApi(fail_list=RuntimeError("gh failed"))
        with self.assertRaises(tracker.TrackerError):
            ghtracker.GithubTracker(self.api).ensure_labels("acme/app")

    def test_a_malformed_list_is_a_tracker_error(self):
        for payload in ({"name": "ready"}, [{"title": "ready"}]):
            with self.subTest(payload=payload):
                api = LabelApi(list_payload=payload)
                with self.assertRaises(tracker.TrackerError):
                    ghtracker.GithubTracker(api).ensure_labels("acme/app")

    def test_a_wanted_label_on_a_later_page_is_kept_not_created(self):
        old_per_page = ghtracker.PER_PAGE
        ghtracker.PER_PAGE = 2
        self.addCleanup(setattr, ghtracker, "PER_PAGE", old_per_page)
        extra = {f"extra-{index:02d}": ("cccccc", "unrelated") for index in range(36)}
        have = dict(extra)
        for name in self.names():
            have[name] = ("0e8a16", "board label")
        api = LabelApi(have=have)
        report = ghtracker.GithubTracker(api).ensure_labels("acme/app")
        self.assertEqual(report.created, ())
        self.assertEqual(set(report.kept), set(self.names()))
        self.assertEqual(api.posted, [])
        self.assertTrue(
            any(call == ["api", f"{LabelApi.PATH}?per_page=2&page=2"] for call in api.calls),
            f"no second page requested in {api.calls!r}",
        )

    def test_a_422_on_create_is_kept_after_a_reread(self):
        api = LabelApi(conflict={"ready"})
        report = ghtracker.GithubTracker(api).ensure_labels("acme/app")
        self.assertIn("ready", report.kept)
        self.assertNotIn("ready", report.created)
        self.assertEqual(report.refused, ())
        self.assertEqual(
            [posted["name"] for posted in api.posted],
            [name for name in self.names() if name != "ready"],
        )
        self.assertIn(["api", f"{LabelApi.PATH}/ready"], api.calls)

    def test_a_422_followed_by_a_missing_label_fails_closed(self):
        api = LabelApi(conflict={"ready"}, fail_single={"ready"})
        with self.assertRaises(tracker.TrackerError):
            ghtracker.GithubTracker(api).ensure_labels("acme/app")

    def test_a_custom_hold_label_creates_the_custom_name_with_the_hold_color(self):
        report = ghtracker.GithubTracker(LabelApi()).ensure_labels("acme/app", hold_label="paused")
        self.assertIn("paused", report.created)
        self.assertNotIn("hold", report.created)

    def test_a_custom_hold_label_posts_the_hold_color_and_description(self):
        api = LabelApi()
        ghtracker.GithubTracker(api).ensure_labels("acme/app", hold_label="paused")
        posted = next(entry for entry in api.posted if entry["name"] == "paused")
        self.assertEqual(posted["color"], ghtracker._BOOTSTRAP_COLORS["hold"])
        fixed = next(label for label in tracker.BOOTSTRAP_LABELS if label.name == "hold")
        self.assertEqual(posted["description"], fixed.description)
        self.assertEqual(
            {entry["name"] for entry in api.posted},
            {label.name for label in tracker.bootstrap_labels("paused")},
        )

    def test_a_custom_hold_label_is_kept_when_present(self):
        api = LabelApi(
            have={"paused": ("5319e7", "held for the maintainer; resume refuses while present")}
        )
        report = ghtracker.GithubTracker(api).ensure_labels("acme/app", hold_label="paused")
        self.assertIn("paused", report.kept)
        self.assertNotIn("hold", report.kept)
        self.assertEqual(
            [entry["name"] for entry in api.posted],
            [name for name in self.names() if name != "hold"],
        )

    def test_missing_labels_names_the_custom_hold(self):
        adapter = ghtracker.GithubTracker(LabelApi())
        self.assertIn("paused", adapter.missing_labels("acme/app", hold_label="paused"))
        self.assertNotIn("hold", adapter.missing_labels("acme/app", hold_label="paused"))

    def test_missing_labels_without_a_hold_label_names_the_default_hold(self):
        adapter = ghtracker.GithubTracker(LabelApi())
        self.assertIn("hold", adapter.missing_labels("acme/app"))
        self.assertEqual(
            adapter.missing_labels("acme/app"), adapter.missing_labels("acme/app", hold_label=None)
        )


class PaginationTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeRun()
        self.adapter = ghtracker.GithubTracker(self.gh)
        self.old_per_page = ghtracker.PER_PAGE
        ghtracker.PER_PAGE = 2
        self.addCleanup(setattr, ghtracker, "PER_PAGE", self.old_per_page)

    def pages(self, repo="acme/app", *lists, since=None):
        base = f"repos/{repo}/issues?state=all&sort=updated&direction=asc&per_page=2"
        if since is not None:
            base += f"&since={since}"
        for index, entries in enumerate(lists, 1):
            path = base if index == 1 else f"{base}&page={index}"
            self.gh.add(path, entries)

    def test_changes_walks_pages_until_short(self):
        self.pages(
            "acme/app",
            [item_payload(1), item_payload(2)],
            [item_payload(3, updated_at=ISO1)],
        )
        found, cursor = self.adapter.changes("acme/app", None)
        self.assertEqual([item.number for item in found], [1, 2, 3])
        self.assertEqual(cursor, ISO1)

    def test_changes_sends_since(self):
        self.pages("acme/app", [], since=ISO0)
        found, cursor = self.adapter.changes("acme/app", ISO0)
        self.assertEqual(found, [])
        self.assertEqual(cursor, ISO0)

    def test_changes_keeps_newest_cursor(self):
        self.pages("acme/app", [item_payload(1, updated_at=ISO1)])
        _, cursor = self.adapter.changes("acme/app", None)
        self.assertEqual(cursor, ISO1)

    def test_page_error_is_an_error_not_partial(self):
        self.pages("acme/app", [item_payload(1), item_payload(2)])
        self.gh.fail("repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2&page=2")
        with self.assertRaises(tracker.TrackerError):
            self.adapter.changes("acme/app", None)

    def test_second_page_pacer_refusal_fails_closed_not_partial(self):
        # A fake pacer that refuses the second page (the loop-share
        # refusal): the feed raises instead of delivering page 1 as a
        # partial feed, so the sync keeps its cursor and the page-2
        # items arrive next pass instead of sitting below it (#809).
        refusal = (
            "loop share exhausted (1 points would dip into the "
            "30-point reserve kept for agent calls; shortfall 1 "
            "points, refill needs 1s); retry next pass"
        )
        self.pages("acme/app", [item_payload(1), item_payload(2)])
        self.gh.fail(
            "repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2&page=2",
            ghmod.GhError("unavailable", refusal),
        )
        with self.assertRaises(tracker.TrackerError) as caught:
            self.adapter.changes("acme/app", None)
        self.assertIn("loop share exhausted", str(caught.exception))
        with self.assertRaises(tracker.TrackerError):
            list(self.adapter.items("acme/app"))

    def test_items_walks_every_page(self):
        self.pages(
            "acme/app",
            [item_payload(1), item_payload(2)],
            [item_payload(3)],
        )
        self.assertEqual([item.number for item in self.adapter.items("acme/app")], [1, 2, 3])

    def test_items_single_page_costs_no_second_walk(self):
        self.pages("acme/app", [item_payload(1)])
        self.assertEqual([item.number for item in self.adapter.items("acme/app")], [1])
        self.assertEqual(
            self.gh.paths(),
            ["repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2"],
        )

    def test_items_multipage_walk_unions_a_second_walk(self):
        self.pages(
            "acme/app",
            [item_payload(1), item_payload(2)],
            [item_payload(3, updated_at=ISO1)],
        )
        self.assertEqual([item.number for item in self.adapter.items("acme/app")], [1, 2, 3])
        base = "repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2"
        self.assertEqual(self.gh.paths(), [base, f"{base}&page=2", base, f"{base}&page=2"])

    def test_items_multipage_walk_heals_an_item_skipped_by_a_mid_walk_shift(self):
        # Like the feed: an item updated mid-listing jumps to the tail
        # and shifts the later offsets by one, so the first walk misses
        # one item the resync would then wrongly mark absent. The
        # re-walk runs on the settled order and delivers it.
        t_new = "2026-10-28T14:00:00Z"
        first = [
            [item_payload(1), item_payload(2)],
            [item_payload(4, updated_at=ISO1), item_payload(1, updated_at=t_new)],
            [],
        ]
        second = [
            [item_payload(2), item_payload(3)],
            [item_payload(4, updated_at=ISO1), item_payload(1, updated_at=t_new)],
            [],
        ]
        script = first + second
        calls = []

        def run(args):
            calls.append(list(args))
            return json.dumps(script.pop(0))

        self.assertEqual(
            [item.number for item in ghtracker.GithubTracker(run).items("acme/app")],
            [2, 3, 4, 1],
        )
        base = "repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2"
        self.assertEqual(
            [call[1] for call in calls],
            [base, f"{base}&page=2", f"{base}&page=3"] * 2,
        )

    def test_feed_marks_pull_request_entries_as_pr(self):
        pr = item_payload(9)
        pr["pull_request"] = {"url": "https://example.com/pulls/9"}
        self.pages("acme/app", [item_payload(1), pr], [])
        self.gh.add("repos/acme/app/pulls/9", pull_payload(9, fork=False))
        found, _ = self.adapter.changes("acme/app", None)
        self.assertEqual([(item.number, item.kind) for item in found], [(1, "issue"), (9, "pr")])

    def test_single_page_walk_costs_no_second_walk(self):
        self.pages("acme/app", [item_payload(1)])
        found, cursor = self.adapter.changes("acme/app", None)
        self.assertEqual([item.number for item in found], [1])
        self.assertEqual(cursor, ISO0)
        self.assertEqual(
            self.gh.paths(),
            ["repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2"],
        )

    def test_changes_exact_multiple_costs_no_second_walk(self):
        # A listing whose total is an exact multiple of the page size
        # ends in a terminal empty page: only the pages that returned
        # entries count, so no second walk runs for nothing.
        self.pages("acme/app", [item_payload(1), item_payload(2)], [])
        found, _ = self.adapter.changes("acme/app", None)
        self.assertEqual([item.number for item in found], [1, 2])
        base = "repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2"
        self.assertEqual(self.gh.paths(), [base, f"{base}&page=2"])

    def test_items_exact_multiple_costs_no_second_walk(self):
        # Like the feed: an exact-multiple resync listing ends in a
        # terminal empty page, which must not trigger a second walk.
        self.pages("acme/app", [item_payload(1), item_payload(2)], [])
        self.assertEqual([item.number for item in self.adapter.items("acme/app")], [1, 2])
        base = "repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2"
        self.assertEqual(self.gh.paths(), [base, f"{base}&page=2"])

    def test_multipage_walk_without_shift_unions_and_keeps_newest_cursor(self):
        self.pages(
            "acme/app",
            [item_payload(1), item_payload(2)],
            [item_payload(3, updated_at=ISO1)],
        )
        found, cursor = self.adapter.changes("acme/app", None)
        self.assertEqual([item.number for item in found], [1, 2, 3])
        self.assertEqual(cursor, ISO1)
        base = "repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2"
        self.assertEqual(self.gh.paths(), [base, f"{base}&page=2", base, f"{base}&page=2"])

    def test_multipage_walk_heals_an_item_skipped_by_a_mid_walk_shift(self):
        # Offset paging shifts under a concurrent update: item 1 jumps
        # to the tail mid-walk, so the first walk's page 2 misses item 3
        # and the cursor would advance past it for good. The re-walk
        # runs on the settled order and delivers it.
        t_new = "2026-10-28T14:00:00Z"
        first = [
            [item_payload(1), item_payload(2)],
            [item_payload(4, updated_at=ISO1), item_payload(1, updated_at=t_new)],
            [],
        ]
        second = [
            [item_payload(2), item_payload(3)],
            [item_payload(4, updated_at=ISO1), item_payload(1, updated_at=t_new)],
            [],
        ]
        script = first + second
        calls = []

        def run(args):
            calls.append(list(args))
            return json.dumps(script.pop(0))

        found, cursor = ghtracker.GithubTracker(run).changes("acme/app", None)
        self.assertEqual([item.number for item in found], [2, 3, 4, 1])
        self.assertEqual(cursor, t_new)
        base = "repos/acme/app/issues?state=all&sort=updated&direction=asc&per_page=2"
        self.assertEqual(
            [call[1] for call in calls],
            [base, f"{base}&page=2", f"{base}&page=3"] * 2,
        )

    def test_rewalk_failure_fails_closed_not_partial(self):
        script = [
            [item_payload(1), item_payload(2)],
            [item_payload(3, updated_at=ISO1)],
            RuntimeError("gh failed"),
        ]

        def run(args):
            answer = script.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return json.dumps(answer)

        with self.assertRaises(tracker.TrackerError):
            ghtracker.GithubTracker(run).changes("acme/app", None)

    def test_items_rewalk_failure_fails_closed_not_partial(self):
        # Like changes(): the resync listing materializes before the
        # first yield, so a failing second walk raises before anything
        # is delivered and resync_repo marks nothing absent. A lazy
        # refactor yielding page 1 first would hand out item 1 here
        # instead of raising.
        script = [
            [item_payload(1), item_payload(2)],
            [item_payload(3, updated_at=ISO1)],
            RuntimeError("gh failed"),
        ]

        def run(args):
            answer = script.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return json.dumps(answer)

        gen = ghtracker.GithubTracker(run).items("acme/app")
        with self.assertRaises(tracker.TrackerError):
            next(gen)


class PacerPriorityTest(unittest.TestCase):
    """Full listings draw the agent class; incremental reads stay loop.

    A resync (and the first sync, which lists everything) takes what
    it needs: the listing waits for refill instead of failing at the
    loop reserve. Incremental reads keep failing fast at the reserve
    so a spent share stops the step early.
    """

    def setUp(self):
        self.priorities = []
        self.script = []

    def fake_run(self, args, priority=None):
        self.priorities.append(priority)
        answer = self.script.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer)

    def adapter(self):
        return ghtracker.GithubTracker(self.fake_run)

    def test_first_sync_lists_on_the_agent_class(self):
        self.script = [[item_payload(1)]]
        found, _ = self.adapter().changes("acme/app", None)
        self.assertEqual([item.number for item in found], [1])
        self.assertEqual(self.priorities, ["agent"])

    def test_incremental_read_keeps_the_runner_default(self):
        self.script = [[item_payload(1, updated_at=ISO1)]]
        found, _ = self.adapter().changes("acme/app", ISO0)
        self.assertEqual([item.number for item in found], [1])
        # No explicit class: the runner's own default paces the read
        # (loop for the pass, agent for the `korapy github` verbs).
        self.assertEqual(self.priorities, [None])

    def test_resync_lists_on_the_agent_class(self):
        old_per_page = ghtracker.PER_PAGE
        ghtracker.PER_PAGE = 2
        try:
            self.script = [
                [item_payload(1), item_payload(2)],
                [item_payload(3, updated_at=ISO1)],
                [item_payload(1), item_payload(2)],
                [item_payload(3, updated_at=ISO1)],
            ]
            found = list(self.adapter().items("acme/app"))
        finally:
            ghtracker.PER_PAGE = old_per_page
        self.assertEqual([item.number for item in found], [1, 2, 3])
        self.assertEqual(self.priorities, ["agent"] * 4)

    def test_run_without_a_priority_keyword_keeps_working(self):
        calls = []

        def plain(args):
            calls.append(list(args))
            return json.dumps([item_payload(1)])

        found, _ = ghtracker.GithubTracker(plain).changes("acme/app", None)
        self.assertEqual([item.number for item in found], [1])
        self.assertEqual(len(calls), 1)

    def test_budget_wrapper_counts_once_when_terminal_lacks_priority(self):
        from korapy import trackers

        calls = []

        def terminal(args):
            calls.append(list(args))
            return json.dumps([item_payload(1)])

        budget = trackers.RestBudget(10)
        wrapped = budget.wrap(terminal)
        found, _ = ghtracker.GithubTracker(wrapped).changes("acme/app", None)
        self.assertEqual([item.number for item in found], [1])
        self.assertEqual(len(calls), 1)
        self.assertEqual(budget.spent, 1)

    def test_budget_wrapper_passes_graphql_through_when_terminal_lacks_priority(self):
        from korapy import trackers

        calls = []

        def terminal(args):
            calls.append(list(args))
            return "ok"

        budget = trackers.RestBudget(10)
        wrapped = budget.wrap(terminal)
        out = wrapped(["api", "graphql", "-f", "query={x}"], priority="agent")
        self.assertEqual(out, "ok")
        self.assertEqual(calls, [["api", "graphql", "-f", "query={x}"]])
        self.assertEqual(budget.spent, 0)


class DecisionRecordTest(unittest.TestCase):
    """The fake Tracker records both decision-seam calls."""

    def test_comment_and_label_are_recorded(self):
        fake = FakeTracker()
        fake.comment("acme/app", 7, "Which shape should this take?")
        fake.add_label("acme/app", 7, "needs-decision")
        self.assertIn(
            ("comment", "acme/app", 7, "Which shape should this take?"),
            fake.calls,
        )
        self.assertIn(("add_label", "acme/app", 7, "needs-decision"), fake.calls)

    def test_scripted_comment_error_raises(self):
        fake = FakeTracker()
        fake.comment_errors[("acme/app", 7)] = tracker.TrackerError("down")
        with self.assertRaises(tracker.TrackerError):
            fake.comment("acme/app", 7, "body")

    def test_comments_lists_posted_bodies_oldest_first(self):
        fake = FakeTracker()
        fake.comment("acme/app", 7, "first")
        fake.comment("acme/app", 7, "second")
        self.assertEqual(fake.comments("acme/app", 7), ("first", "second"))
        self.assertIn(("comments", "acme/app", 7), fake.calls)

    def test_scripted_comments_error_raises(self):
        fake = FakeTracker()
        fake.comments_errors[("acme/app", 7)] = tracker.TrackerError("down")
        with self.assertRaises(tracker.TrackerError):
            fake.comments("acme/app", 7)

    def test_scripted_label_error_raises(self):
        fake = FakeTracker()
        fake.label_errors[("acme/app", 7)] = tracker.TrackerError("down")
        with self.assertRaises(tracker.TrackerError):
            fake.add_label("acme/app", 7, "needs-decision")

    def test_remove_label_drops_the_label_from_later_item_reads(self):
        fake = FakeTracker([reading(labels=("ready", "needs-decision"))])
        fake.remove_label("acme/app", 7, "needs-decision")
        self.assertEqual(fake.calls[-1], ("remove_label", "acme/app", 7, "needs-decision"))
        self.assertEqual(fake.item("acme/app", 7).labels, ("ready",))

    def test_remove_label_of_an_absent_label_is_a_no_op(self):
        fake = FakeTracker([reading(labels=("ready",))])
        fake.remove_label("acme/app", 7, "needs-decision")
        self.assertEqual(fake.item("acme/app", 7).labels, ("ready",))

    def test_scripted_remove_error_raises_without_dropping_the_label(self):
        fake = FakeTracker([reading(labels=("ready", "needs-decision"))])
        fake.remove_errors[("acme/app", 7)] = tracker.TrackerError("down")
        with self.assertRaises(tracker.TrackerError):
            fake.remove_label("acme/app", 7, "needs-decision")
        self.assertEqual(fake.item("acme/app", 7).labels, ("ready", "needs-decision"))


class DecisionAdapterTest(unittest.TestCase):
    """The GitHub adapter posts one comment and one label through `gh`."""

    def setUp(self):
        self.calls = []
        self.error = None

        def run(args):
            self.calls.append(list(args))
            if self.error is not None:
                raise self.error
            return ""

        self.adapter = ghtracker.GithubTracker(run)

    def test_comment_posts_one_comment(self):
        self.adapter.comment("acme/app", 7, "Which shape should this take?")
        self.assertEqual(len(self.calls), 1)
        posted = self.calls[0]
        self.assertIn("POST", posted)
        self.assertIn("repos/acme/app/issues/7/comments", posted)
        self.assertIn("body=Which shape should this take?", posted)

    def comments_adapter(self, run):
        return ghtracker.GithubTracker(run)

    def test_comments_lists_bodies(self):
        run = FakeRun().add(
            "repos/acme/app/issues/7/comments?per_page=100&page=1",
            [{"body": "first"}, {"body": "second"}],
        )
        self.assertEqual(self.comments_adapter(run).comments("acme/app", 7), ("first", "second"))

    def test_comments_pages_until_a_short_page(self):
        run = FakeRun()
        run.add(
            "repos/acme/app/issues/7/comments?per_page=100&page=1",
            [{"body": f"n{i}"} for i in range(100)],
        )
        run.add(
            "repos/acme/app/issues/7/comments?per_page=100&page=2",
            [{"body": "last"}],
        )
        found = self.comments_adapter(run).comments("acme/app", 7)
        self.assertEqual(len(found), 101)
        self.assertEqual(found[-1], "last")

    def test_comments_malformed_body_is_an_error(self):
        run = FakeRun().add(
            "repos/acme/app/issues/7/comments?per_page=100&page=1",
            [{"nobody": "here"}],
        )
        with self.assertRaises(tracker.TrackerError):
            self.comments_adapter(run).comments("acme/app", 7)

    def test_comments_failure_is_a_tracker_error(self):
        run = FakeRun().fail("repos/acme/app/issues/7/comments?per_page=100&page=1")
        with self.assertRaises(tracker.TrackerError):
            self.comments_adapter(run).comments("acme/app", 7)

    def test_add_label_posts_needs_decision(self):
        self.adapter.add_label("acme/app", 7, "needs-decision")
        self.assertEqual(len(self.calls), 1)
        posted = self.calls[0]
        self.assertIn("POST", posted)
        self.assertIn("repos/acme/app/issues/7/labels", posted)
        self.assertIn("labels[]=needs-decision", posted)

    def test_add_label_refuses_any_other_name(self):
        with self.assertRaises(ValueError):
            self.adapter.add_label("acme/app", 7, "ready")
        self.assertEqual(self.calls, [])

    def test_comment_failure_is_a_tracker_error(self):
        self.error = RuntimeError("connection refused")
        with self.assertRaises(tracker.TrackerError) as ctx:
            self.adapter.comment("acme/app", 7, "body")
        self.assertNotIsInstance(ctx.exception, tracker.TrackerRateLimited)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_label_rate_limit_maps_to_tracker_rate_limited(self):
        self.error = ghmod.GhError("unavailable", "API rate limit exceeded, retry after 62s")
        with self.assertRaises(tracker.TrackerRateLimited) as ctx:
            self.adapter.add_label("acme/app", 7, "needs-decision")
        self.assertEqual(ctx.exception.retry_after, 62.0)

    def test_loop_share_exhausted_maps_to_plain_tracker_error(self):
        message = (
            "loop share exhausted (1 points would dip into the "
            "30-point reserve kept for agent calls); retry next pass"
        )
        self.assertFalse(ghmod.is_rate_limited(message))
        self.error = ghmod.GhError("unavailable", message)
        with self.assertRaises(tracker.TrackerError) as ctx:
            self.adapter.add_label("acme/app", 7, "needs-decision")
        self.assertNotIsInstance(ctx.exception, tracker.TrackerRateLimited)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_loop_share_exhausted_comment_maps_to_plain_tracker_error(self):
        message = (
            "loop share exhausted (1 points would dip into the "
            "30-point reserve kept for agent calls); retry next pass"
        )
        self.assertFalse(ghmod.is_rate_limited(message))
        self.error = ghmod.GhError("unavailable", message)
        with self.assertRaises(tracker.TrackerError) as ctx:
            self.adapter.comment("acme/app", 7, "body")
        self.assertNotIsInstance(ctx.exception, tracker.TrackerRateLimited)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_comment_rate_limit_maps_to_tracker_rate_limited(self):
        self.error = ghmod.GhError("unavailable", "API rate limit exceeded, retry after 62s")
        with self.assertRaises(tracker.TrackerRateLimited) as ctx:
            self.adapter.comment("acme/app", 7, "body")
        self.assertEqual(ctx.exception.retry_after, 62.0)

    def test_label_failure_is_a_tracker_error(self):
        self.error = RuntimeError("connection refused")
        with self.assertRaises(tracker.TrackerError) as ctx:
            self.adapter.add_label("acme/app", 7, "needs-decision")
        self.assertNotIsInstance(ctx.exception, tracker.TrackerRateLimited)
        self.assertEqual(ctx.exception.exit_code, 3)


def pr_payload(number, body, fork=False, **over):
    """One pulls-endpoint payload; override any field."""
    payload = item_payload(number, body=body, **over)
    payload.pop("pull_request", None)
    payload["head"] = {"ref": f"topic-{number}", "repo": {"fork": fork}}
    return payload


class PullsIndexTest(unittest.TestCase):
    """One open- plus recent-closed-pulls listing per repo, by ticket.

    Fakes only. The open pull requests always list fully; the closed
    pull requests list newest first only when `merged_since` is given,
    stopping at the first page older than the cutoff, so a long pull
    history costs a bounded number of calls.
    """

    OPEN = "repos/acme/app/pulls?state=open&sort=updated&direction=asc&per_page=100"
    CLOSED = "repos/acme/app/pulls?state=closed&sort=updated&direction=desc&per_page=100"

    def setUp(self):
        self.gh = FakeRun()
        self.adapter = ghtracker.GithubTracker(self.gh)

    def listing(self, pulls, state="open", page=1):
        base = self.OPEN if state == "open" else self.CLOSED
        self.gh.add(base if page == 1 else base + f"&page={page}", pulls)

    def test_the_listing_carries_author_and_fork_without_a_call(self):
        no_flag = pr_payload(12, "Closes #7")
        no_flag["head"] = {"ref": "topic-12", "repo": {}}
        deleted = pr_payload(11, "Closes #7")
        deleted["head"] = {"ref": "topic-11", "repo": None}
        self.listing(
            [
                pr_payload(9, "Closes #7"),
                pr_payload(10, "Closes #7", fork=True, user={"login": "stranger"}),
                deleted,
                no_flag,
            ]
        )
        found = self.adapter.pulls_index("acme/app", 5)
        self.assertEqual(
            [(item.number, item.author, item.from_fork) for item in found.by_issue[7]],
            [
                (9, "alice", False),
                (10, "stranger", True),
                (11, "alice", True),
                # No readable flag: read as a fork, failing closed.
                (12, "alice", True),
            ],
        )
        self.assertEqual(found.calls, 1)
        self.assertEqual(len(self.gh.calls), 1)

    def numbers(self, found, number):
        return sorted(item.number for item in found.by_issue.get(number, ()))

    def test_an_open_pr_closing_the_ticket_is_indexed(self):
        self.listing([pr_payload(9, "Fixes things.\n\nCloses #7")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertEqual(
            [(item.number, item.kind, item.state) for item in found.by_issue[7]],
            [(9, "pr", "open")],
        )
        self.assertEqual(found.calls, 1)
        self.assertTrue(found.complete)

    def test_unrelated_and_other_ticket_prs_are_not_indexed(self):
        self.listing(
            [
                pr_payload(9, "No ticket here"),
                pr_payload(10, "Closes #8"),
            ]
        )
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertNotIn(7, found.by_issue)
        self.assertEqual(self.numbers(found, 8), [10])

    def test_a_refs_pr_links_too(self):
        self.listing([pr_payload(9, "Partial win.\n\nRefs #7")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertEqual(self.numbers(found, 7), [9])

    def test_a_close_keyword_in_the_title_links(self):
        self.listing([pr_payload(9, "unrelated body", title="Fixes #7 on retry")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertEqual(self.numbers(found, 7), [9])

    def test_a_bare_title_mention_links_nothing(self):
        self.listing([pr_payload(9, "unrelated body", title="Follow-up for #7")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertNotIn(7, found.by_issue)

    def test_a_close_keyword_in_a_fence_links_nothing(self):
        self.listing([pr_payload(9, "```\nCloses #7\n```")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertNotIn(7, found.by_issue)

    def test_a_cross_repo_close_does_not_link_this_repo(self):
        self.listing([pr_payload(9, "Closes other/repo#7")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertNotIn(7, found.by_issue)

    def test_a_qualified_close_of_this_repo_links(self):
        self.listing([pr_payload(9, "Closes acme/app#7")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertEqual(self.numbers(found, 7), [9])

    def test_a_closed_payload_in_the_open_listing_is_skipped(self):
        self.listing(
            [
                pr_payload(9, "Closes #7"),
                pr_payload(10, "Closes #7", state="closed"),
            ]
        )
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertEqual(self.numbers(found, 7), [9])

    def test_the_index_costs_no_per_pr_call(self):
        self.listing([pr_payload(9, "Closes #7"), pr_payload(10, "Closes #8")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertEqual(self.numbers(found, 7), [9])
        self.assertEqual(self.numbers(found, 8), [10])
        self.assertEqual(self.gh.paths(), [self.OPEN])

    def test_a_listing_failure_is_a_tracker_error(self):
        self.gh.fail(self.OPEN)
        with self.assertRaises(tracker.TrackerError) as ctx:
            self.adapter.pulls_index("acme/app", 10)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_open_pages_combine(self):
        first = [pr_payload(n, f"Closes #{700 + n}") for n in range(100, 200)]
        self.gh.routes[self.OPEN] = json.dumps(first)
        self.gh.routes[self.OPEN + "&page=2"] = json.dumps([pr_payload(9, "Closes #7")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertEqual(self.numbers(found, 7), [9])
        self.assertEqual(self.numbers(found, 806), [106])
        self.assertEqual(found.calls, 2)
        self.assertTrue(found.complete)

    def test_an_exhausted_budget_stops_with_an_incomplete_index(self):
        first = [pr_payload(n, f"Closes #{700 + n}") for n in range(100, 200)]
        self.gh.routes[self.OPEN] = json.dumps(first)
        self.gh.routes[self.OPEN + "&page=2"] = json.dumps([pr_payload(9, "Closes #7")])
        found = self.adapter.pulls_index("acme/app", 1)
        self.assertEqual(found.calls, 1)
        self.assertFalse(found.complete)
        self.assertEqual(self.gh.paths(), [self.OPEN])

    def test_no_live_claim_lists_no_closed_pull(self):
        self.listing([pr_payload(9, "Closes #7")])
        found = self.adapter.pulls_index("acme/app", 10)
        self.assertTrue(found.complete)
        self.assertEqual(self.gh.paths(), [self.OPEN])

    def test_a_merged_pr_is_indexed_as_merged(self):
        self.listing([], state="open")
        self.listing(
            [pr_payload(9, "Closes #7", state="closed", merged_at=ISO1)],
            state="closed",
        )
        found = self.adapter.pulls_index("acme/app", 10, merged_since=float(T0))
        self.assertEqual(
            [(item.number, item.kind, item.state) for item in found.by_issue[7]],
            [(9, "pr", "merged")],
        )
        self.assertEqual(self.gh.paths(), [self.OPEN, self.CLOSED])

    def test_the_merge_time_rides_the_indexed_pull(self):
        self.listing([], state="open")
        self.listing(
            [pr_payload(9, "Closes #7", state="closed", merged_at=ISO1)],
            state="closed",
        )
        found = self.adapter.pulls_index("acme/app", 10, merged_since=float(T0))
        (item,) = found.by_issue[7]
        self.assertEqual(item.merged_at, float(T1))
        self.assertEqual(item.updated_at, float(T0))

    def test_an_unmerged_pull_carries_no_merge_time(self):
        self.listing([pr_payload(9, "Closes #7")])
        found = self.adapter.pulls_index("acme/app", 10)
        (item,) = found.by_issue[7]
        self.assertEqual(item.merged_at, 0.0)

    def test_a_bad_merge_time_is_a_tracker_error(self):
        self.listing([], state="open")
        self.listing(
            [pr_payload(9, "Closes #7", state="closed", merged_at="soon")],
            state="closed",
        )
        with self.assertRaises(tracker.TrackerError):
            self.adapter.pulls_index("acme/app", 10, merged_since=float(T0))

    def test_a_merged_flag_pr_is_indexed_as_merged(self):
        self.listing([], state="open")
        self.listing(
            [pr_payload(9, "Closes #7", state="closed", merged=True)],
            state="closed",
        )
        found = self.adapter.pulls_index("acme/app", 10, merged_since=float(T0))
        self.assertEqual(
            [(item.number, item.kind, item.state) for item in found.by_issue[7]],
            [(9, "pr", "merged")],
        )

    def test_a_closed_unmerged_pr_is_not_indexed(self):
        self.listing([], state="open")
        self.listing([pr_payload(9, "Closes #7", state="closed")], state="closed")
        found = self.adapter.pulls_index("acme/app", 10, merged_since=float(T0))
        self.assertNotIn(7, found.by_issue)
        self.assertTrue(found.complete)

    def test_a_closed_pull_older_than_the_cutoff_is_not_indexed(self):
        self.listing([], state="open")
        self.listing(
            [pr_payload(9, "Closes #7", state="closed", merged_at=ISO0)],
            state="closed",
        )
        found = self.adapter.pulls_index("acme/app", 10, merged_since=float(T1))
        self.assertNotIn(7, found.by_issue)
        self.assertTrue(found.complete)

    def test_a_full_but_old_closed_page_stops_paging(self):
        self.listing([], state="open")
        history = [
            pr_payload(n, f"Closes #{700 + n}", state="closed", merged_at=ISO0)
            for n in range(100, 200)
        ]
        self.listing(history, state="closed")
        found = self.adapter.pulls_index("acme/app", 10, merged_since=float(T1))
        self.assertEqual(found.by_issue, {})
        self.assertEqual(found.calls, 2)
        self.assertTrue(found.complete)
        self.assertEqual(self.gh.paths(), [self.OPEN, self.CLOSED])

    def test_closed_pages_stay_oldest_first(self):
        self.listing([], state="open")
        self.listing(
            [
                pr_payload(11, "Closes #7", state="closed", updated_at=ISO1, merged_at=ISO1),
                pr_payload(10, "Closes #7", state="closed", merged_at=ISO0),
            ],
            state="closed",
        )
        found = self.adapter.pulls_index("acme/app", 10, merged_since=float(T0))
        self.assertEqual(
            [item.number for item in found.by_issue[7]],
            [10, 11],
        )

    def test_a_recent_closed_page_continues(self):
        self.listing([], state="open")
        recent = [
            pr_payload(n, "Closes #7", state="closed", updated_at=ISO1, merged_at=ISO1)
            for n in range(200, 100, -1)
        ]
        self.listing(recent, state="closed")
        self.listing(
            [pr_payload(9, "Closes #7", state="closed", merged_at=ISO0)],
            state="closed",
            page=2,
        )
        found = self.adapter.pulls_index("acme/app", 10, merged_since=float(T0))
        self.assertEqual(
            [item.number for item in found.by_issue[7]],
            [9] + list(range(101, 201)),
        )
        self.assertEqual(found.calls, 3)
        self.assertTrue(found.complete)
        self.assertEqual(self.gh.paths(), [self.OPEN, self.CLOSED, self.CLOSED + "&page=2"])


if __name__ == "__main__":
    unittest.main()
