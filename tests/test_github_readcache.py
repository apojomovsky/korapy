"""The host-shared GitHub read cache with a time-to-live (docs/19, section 3).

Temp dir seam only: no test runs a real `gh`, touches the network, or
reaches the real state dirs. The clock is a counter the test advances,
and every adapter is a counting fake, so a hit must cost no call.
"""

import ast
import io
import json
import os
import tempfile
import unittest

from korapy import forge as forge_iface
from korapy import githubcli
from korapy import merge
from korapy import tracker as track_iface
from korapy.github import readcache

REPO = "acme/app"
OTHER_REPO = "acme/other"
NUMBER = 7
OTHER_NUMBER = 8
HEAD = "a" * 40
MERGE_SHA = "b" * 40
LOGIN = "alice"
OTHER_LOGIN = "bob"
TOKEN_HASH = "0" * 64
OTHER_TOKEN_HASH = "1" * 64
SECRET = "test-token-not-a-real-secret-value"


class Clock:
    """A fake clock the test advances by hand; `sleep` is unused here."""

    def __init__(self, start=1700000000.0):
        self.t = start

    def now(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def make_pr(state=forge_iface.OPEN, head=HEAD, sha=MERGE_SHA):
    """One open PR at the pinned head, or a merged one when asked."""
    return forge_iface.PullRequest(
        repo=REPO,
        number=NUMBER,
        state=state,
        base_ref="main",
        base_sha="c" * 40,
        head_ref="work",
        head_sha=head,
        author="alice",
        from_fork=False,
        labels=("ready",),
        checks_state="passing",
        merge_sha=sha if state == forge_iface.MERGED else None,
        body="",
    )


def make_item(labels=("ready", "priority:high")):
    """One tracker item carrying the given label names."""
    return track_iface.TrackerItem(
        repo=REPO,
        number=NUMBER,
        kind="issue",
        title="Title",
        body="Body",
        state="open",
        author="alice",
        labels=tuple(labels),
        priority="",
        assignees=(),
        url="https://example.com/acme/app/7",
        updated_at=1700000000.0,
        from_fork=False,
    )


class FakeForge:
    """A forge double with a programmed PR and a counting login."""

    def __init__(self, pr=None, login=LOGIN):
        self.pr = pr
        self.login = login
        self.calls = []

    def current_user(self):
        self.calls.append(("current_user",))
        return self.login

    def pull_request(self, repo, number):
        self.calls.append(("pull_request", repo, number))
        if self.pr is None:
            raise forge_iface.ForgeError("forge unreachable: gh: Not Found (HTTP 404)")
        return self.pr

    def merge(self, repo, number, *, head_sha, method):
        self.calls.append(("merge", repo, number, head_sha, method))
        if self.pr is not None and self.pr.head_sha != head_sha:
            raise forge_iface.ForgeRefused(f"PR {number} head moved")
        return MERGE_SHA


class FakeTracker:
    """A tracker double with programmed labels, comments, and login."""

    def __init__(self, labels=("ready", "priority:high"), login=LOGIN):
        self.labels = tuple(labels)
        self.login = login
        self.calls = []

    def current_user(self):
        self.calls.append(("current_user",))
        return self.login

    def item(self, repo, number):
        self.calls.append(("item", repo, number))
        return make_item(self.labels)

    def comments(self, repo, number):
        self.calls.append(("comments", repo, number))
        return ("hello",)

    def comment(self, repo, number, body):
        self.calls.append(("comment", repo, number, body))

    def add_label(self, repo, number, label):
        self.calls.append(("add_label", repo, number, label))

    def remove_label(self, repo, number, label):
        self.calls.append(("remove_label", repo, number, label))


class FakeLock:
    """A locker double that records the repo and always grants it."""

    def __init__(self):
        self.repos = []

    def __call__(self, repo):
        lock = self

        class Grant:
            def __enter__(self):
                lock.repos.append(repo)
                return None

            def __exit__(self, *args):
                return False

        return Grant()


class CacheBase(unittest.TestCase):
    """One temp cache root, one fake clock, one cache per test."""

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-readcache-"))
        self.clock = Clock()
        self.cache = readcache.ReadCache(self.tmp, now=self.clock.now, token_hash=TOKEN_HASH)

    def fresh_cache(self, token_hash=TOKEN_HASH):
        """A second cache instance over the same root (no shared memo)."""
        return readcache.ReadCache(self.tmp, now=self.clock.now, token_hash=token_hash)


def run_pr_state(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.pr_state(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def run_issue_labels(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.issue_labels(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def run_pr_merge(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.pr_merge(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def run_rate_limit(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.rate_limit(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


class Ttls(unittest.TestCase):
    def test_the_doc_names_each_ttl_beside_the_helper(self):
        self.assertEqual(readcache.PR_STATE_TTL_S, 60)
        self.assertEqual(readcache.ISSUE_LABELS_TTL_S, 300)
        self.assertEqual(readcache.RATE_LIMIT_TTL_S, 60)
        self.assertEqual(readcache.SELF_TTL_S, 300)


class KeyLayout(unittest.TestCase):
    ROOT = "/tmp/korapy-cache-test/github"

    def test_pr_state_key_carries_login_owner_repo_and_number(self):
        self.assertEqual(
            readcache.pr_path(self.ROOT, LOGIN, REPO, NUMBER),
            os.path.join(self.ROOT, LOGIN, "acme", "app", "pr-7.json"),
        )

    def test_labels_key_carries_login_owner_repo_and_number(self):
        self.assertEqual(
            readcache.labels_path(self.ROOT, LOGIN, REPO, NUMBER),
            os.path.join(self.ROOT, LOGIN, "acme", "app", "labels-7.json"),
        )

    def test_rate_limit_key_carries_the_login_and_no_repo(self):
        self.assertEqual(
            readcache.rate_limit_path(self.ROOT, LOGIN),
            os.path.join(self.ROOT, LOGIN, "rate_limit.json"),
        )

    def test_self_key_is_a_self_json_under_a_token_hash_dir(self):
        token_hash = "ab" * 32
        self.assertEqual(
            readcache.self_path(self.ROOT, token_hash),
            os.path.join(self.ROOT, f"self-{token_hash}", "self.json"),
        )

    def test_two_repos_never_share_a_file(self):
        self.assertNotEqual(
            readcache.pr_path(self.ROOT, LOGIN, REPO, NUMBER),
            readcache.pr_path(self.ROOT, LOGIN, OTHER_REPO, NUMBER),
        )
        self.assertNotEqual(
            readcache.labels_path(self.ROOT, LOGIN, REPO, NUMBER),
            readcache.labels_path(self.ROOT, LOGIN, OTHER_REPO, NUMBER),
        )

    def test_case_variants_of_one_repo_share_a_file(self):
        for key in (readcache.pr_path, readcache.labels_path):
            self.assertEqual(
                key(self.ROOT, LOGIN, "Acme/App", NUMBER), key(self.ROOT, LOGIN, REPO, NUMBER)
            )

    def test_two_logins_never_share_a_file(self):
        self.assertNotEqual(
            readcache.pr_path(self.ROOT, LOGIN, REPO, NUMBER),
            readcache.pr_path(self.ROOT, OTHER_LOGIN, REPO, NUMBER),
        )
        self.assertNotEqual(
            readcache.labels_path(self.ROOT, LOGIN, REPO, NUMBER),
            readcache.labels_path(self.ROOT, OTHER_LOGIN, REPO, NUMBER),
        )
        self.assertNotEqual(
            readcache.rate_limit_path(self.ROOT, LOGIN),
            readcache.rate_limit_path(self.ROOT, OTHER_LOGIN),
        )
        self.assertNotEqual(
            readcache.self_path(self.ROOT, TOKEN_HASH),
            readcache.self_path(self.ROOT, OTHER_TOKEN_HASH),
        )

    def test_two_token_hashes_never_share_a_self_file(self):
        self.assertNotEqual(
            readcache.self_path(self.ROOT, TOKEN_HASH),
            readcache.self_path(self.ROOT, OTHER_TOKEN_HASH),
        )

    def test_a_login_cannot_escape_the_root(self):
        path = readcache.pr_path(self.ROOT, "../../etc", REPO, NUMBER)
        self.assertTrue(path.startswith(self.ROOT + os.sep))
        self.assertNotIn("..", path.split(os.sep))

    def test_a_repo_spelling_without_owner_and_name_reads_live(self):
        self.assertIsNone(readcache.pr_path(self.ROOT, LOGIN, "nosuchrepo", NUMBER))
        self.assertIsNone(readcache.labels_path(self.ROOT, LOGIN, "a/b/c", NUMBER))

    def test_a_bad_number_or_empty_login_reads_live(self):
        self.assertIsNone(readcache.pr_path(self.ROOT, LOGIN, REPO, 0))
        self.assertIsNone(readcache.pr_path(self.ROOT, "", REPO, NUMBER))
        self.assertIsNone(readcache.rate_limit_path(self.ROOT, ""))
        self.assertIsNone(readcache.self_path(self.ROOT, ""))

    def test_no_token_material_enters_a_key(self):
        for path in (
            readcache.pr_path(self.ROOT, LOGIN, REPO, NUMBER),
            readcache.labels_path(self.ROOT, LOGIN, REPO, NUMBER),
            readcache.rate_limit_path(self.ROOT, LOGIN),
            readcache.self_path(self.ROOT, readcache.token_hash(SECRET)),
        ):
            self.assertNotIn(SECRET, path)


class EntryFormat(CacheBase):
    def test_a_pr_entry_is_fetched_at_ttl_and_payload(self):
        forge = FakeForge(make_pr())
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 0)
        with open(readcache.pr_path(self.tmp, LOGIN, REPO, NUMBER), encoding="utf-8") as handle:
            entry = json.load(handle)
        self.assertEqual(set(entry), {"fetched_at", "ttl_s", "payload"})
        self.assertEqual(entry["ttl_s"], readcache.PR_STATE_TTL_S)
        self.assertEqual(entry["payload"]["head_sha"], HEAD)

    def test_no_entry_is_a_miss(self):
        self.assertIsNone(self.cache.get_pr(LOGIN, REPO, NUMBER))
        self.assertIsNone(self.cache.get_labels(LOGIN, REPO, NUMBER))
        self.assertIsNone(self.cache.get_rate_limit(LOGIN))

    def test_a_corrupt_entry_reads_as_a_miss(self):
        path = readcache.labels_path(self.tmp, LOGIN, REPO, NUMBER)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertIsNone(self.cache.get_labels(LOGIN, REPO, NUMBER))

    def test_a_wrong_shaped_entry_reads_as_a_miss(self):
        path = readcache.pr_path(self.tmp, LOGIN, REPO, NUMBER)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for entry in ("[1, 2]", '{"fetched_at": 1}', '{"fetched_at": 1, "ttl_s": -5}'):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(entry)
            self.assertIsNone(self.cache.get_pr(LOGIN, REPO, NUMBER), msg=entry)

    def test_a_write_failure_never_fails_the_verb(self):
        full = os.path.join(self.tmp, "unwritable")
        with open(full, "w", encoding="utf-8") as handle:
            handle.write("a file, not a dir")
        cache = readcache.ReadCache(full, now=self.clock.now, token_hash=TOKEN_HASH)
        forge = FakeForge(make_pr())
        code, out, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=cache)
        self.assertEqual((code, out), (0, "open\n"))

    def test_no_token_material_enters_a_file(self):
        token_hash = readcache.token_hash(SECRET)
        cache = readcache.ReadCache(self.tmp, now=self.clock.now, token_hash=token_hash)
        cache.cached_login(lambda: LOGIN)
        cache.put_pr(LOGIN, REPO, NUMBER, {"number": NUMBER})
        cache.put_labels(LOGIN, REPO, NUMBER, ["ready"])
        cache.put_rate_limit(LOGIN, {"core": {"remaining": 1, "reset": 2.0}})
        for dirpath, _, names in os.walk(self.tmp):
            for name in names:
                with open(os.path.join(dirpath, name), encoding="utf-8") as handle:
                    self.assertNotIn(SECRET, handle.read())


class LoginMemo(CacheBase):
    def test_the_first_resolve_costs_one_call_and_memoizes_in_process(self):
        calls = []

        def current_user():
            calls.append(1)
            return LOGIN

        self.assertEqual(self.cache.cached_login(current_user), LOGIN)
        self.assertEqual(self.cache.cached_login(current_user), LOGIN)
        self.assertEqual(len(calls), 1)

    def test_a_second_process_costs_no_call_within_the_ttl(self):
        calls = []

        def current_user():
            calls.append(1)
            return LOGIN

        self.assertEqual(self.cache.cached_login(current_user), LOGIN)
        other = self.fresh_cache()
        self.assertEqual(other.cached_login(current_user), LOGIN)
        self.assertEqual(len(calls), 1)

    def test_expiry_re_reads_the_login(self):
        calls = []

        def current_user():
            calls.append(1)
            return LOGIN

        self.assertEqual(self.cache.cached_login(current_user), LOGIN)
        self.clock.advance(readcache.SELF_TTL_S + 1)
        other = self.fresh_cache()
        self.assertEqual(other.cached_login(current_user), LOGIN)
        self.assertEqual(len(calls), 2)

    def test_two_accounts_never_share_a_self_file(self):
        mine = self.fresh_cache(token_hash=TOKEN_HASH)
        theirs = self.fresh_cache(token_hash=OTHER_TOKEN_HASH)
        self.assertEqual(mine.cached_login(lambda: LOGIN), LOGIN)
        calls = []

        def current_user():
            calls.append(1)
            return OTHER_LOGIN

        self.assertEqual(theirs.cached_login(current_user), OTHER_LOGIN)
        self.assertEqual(len(calls), 1)

    def test_a_login_failure_reaches_the_caller(self):
        def current_user():
            raise forge_iface.ForgeError("forge unreachable: down")

        with self.assertRaises(forge_iface.ForgeError):
            self.cache.cached_login(current_user)


class PrStateCache(CacheBase):
    def test_a_hit_within_the_ttl_costs_no_call(self):
        forge = FakeForge(make_pr())
        code, out, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual((code, out), (0, "open\n"))
        other = self.fresh_cache()
        forge.calls.clear()
        code, out, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=other)
        self.assertEqual((code, out), (0, "open\n"))
        self.assertEqual(forge.calls, [])

    def test_json_output_matches_the_live_reading(self):
        forge = FakeForge(make_pr())
        _, live, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache, json_mode=True)
        other = self.fresh_cache()
        forge.calls.clear()
        code, cached, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=other, json_mode=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(cached), json.loads(live))
        self.assertEqual(forge.calls, [])

    def test_a_case_variant_hits_and_matches_the_live_reading(self):
        forge = FakeForge(make_pr())
        # The provider answers its own spelling, whatever the caller typed.
        _, live, _ = run_pr_state("Acme/App", NUMBER, forge=forge, cache=self.cache, json_mode=True)
        forge.calls.clear()
        for spelling in ("Acme/App", "ACME/app", REPO):
            code, out, _ = run_pr_state(
                spelling, NUMBER, forge=forge, cache=self.cache, json_mode=True
            )
            self.assertEqual(code, 0)
            self.assertEqual(out, live)
        self.assertEqual(forge.calls, [])

    def test_a_case_variant_invalidates_the_shared_entry(self):
        self.cache.put_pr(LOGIN, REPO, NUMBER, {"state": "open"})
        self.cache.put_labels(LOGIN, REPO, NUMBER, ["ready"])
        self.cache.invalidate_pr("Acme/App", NUMBER)
        self.cache.invalidate_labels("Acme/App", NUMBER)
        self.assertIsNone(self.cache.get_pr(LOGIN, REPO, NUMBER))
        self.assertIsNone(self.cache.get_labels(LOGIN, REPO, NUMBER))

    def test_expiry_re_reads(self):
        forge = FakeForge(make_pr())
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 0)
        self.clock.advance(readcache.PR_STATE_TTL_S + 1)
        other = self.fresh_cache()
        forge.calls.clear()
        code, out, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=other)
        self.assertEqual((code, out), (0, "open\n"))
        self.assertIn(("pull_request", REPO, NUMBER), forge.calls)

    def test_a_corrupt_entry_falls_back_to_the_live_read(self):
        path = readcache.pr_path(self.tmp, LOGIN, REPO, NUMBER)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        forge = FakeForge(make_pr())
        code, out, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual((code, out), (0, "open\n"))
        self.assertIn(("pull_request", REPO, NUMBER), forge.calls)

    def test_two_repos_never_share_an_entry(self):
        forge = FakeForge(make_pr())
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 0)
        forge.calls.clear()
        code, _, _ = run_pr_state(OTHER_REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 0)
        self.assertIn(("pull_request", OTHER_REPO, NUMBER), forge.calls)

    def test_two_logins_never_share_an_entry(self):
        forge = FakeForge(make_pr(), login=LOGIN)
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 0)
        forge.login = OTHER_LOGIN
        forge.calls.clear()
        other = self.fresh_cache(token_hash=OTHER_TOKEN_HASH)
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=other)
        self.assertEqual(code, 0)
        self.assertIn(("pull_request", REPO, NUMBER), forge.calls)

    def test_a_missing_pr_is_exit_1_and_caches_nothing(self):
        forge = FakeForge(None)
        code, _, err = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 1)
        self.assertIn("no such PR", err)
        self.assertIsNone(self.cache.get_pr(LOGIN, REPO, NUMBER))

    def test_a_cross_repo_payload_reads_as_a_miss(self):
        payload = githubcli._pr_to_payload(make_pr())
        payload["repo"] = OTHER_REPO
        self.cache.put_pr(LOGIN, REPO, NUMBER, payload)
        forge = FakeForge(make_pr())
        code, out, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual((code, out), (0, "open\n"))
        self.assertIn(("pull_request", REPO, NUMBER), forge.calls)

    def test_an_unusable_login_is_exit_3(self):
        for bad in ("", None):
            with self.subTest(login=bad):
                forge = FakeForge(make_pr(), login=bad)
                code, _, err = run_pr_state(REPO, NUMBER, forge=forge, cache=self.fresh_cache())
                self.assertEqual(code, 3)
                self.assertIn("forge unreachable", err)
                self.assertNotIn(("pull_request", REPO, NUMBER), forge.calls)

    def test_a_partially_shaped_entry_reads_as_a_miss(self):
        mutations = {
            "non-string base_sha": {"base_sha": 123},
            "non-string head_sha": {"head_sha": 123},
            "non-string checks_state": {"checks_state": 123},
            "missing checks_pending": {"checks_pending": None},
            "missing body": {"body": None},
            "missing opened_at": {"opened_at": None},
            "non-number opened_at": {"opened_at": "yesterday"},
        }
        for name, mutation in mutations.items():
            with self.subTest(entry=name):
                payload = githubcli._pr_to_payload(make_pr())
                for key, value in mutation.items():
                    if value is None:
                        del payload[key]
                    else:
                        payload[key] = value
                cache = self.fresh_cache()
                cache.put_pr(LOGIN, REPO, NUMBER, payload)
                forge = FakeForge(make_pr())
                code, out, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=cache)
                self.assertEqual((code, out), (0, "open\n"))
                self.assertIn(("pull_request", REPO, NUMBER), forge.calls)

    def test_opened_at_round_trips_through_the_cache(self):
        payload = githubcli._pr_to_payload(make_pr()._replace(opened_at=1700000000.0))
        self.assertEqual(payload["opened_at"], 1700000000.0)
        back = githubcli._pr_from_payload(REPO, NUMBER, payload)
        self.assertIsNotNone(back)
        assert back is not None
        self.assertEqual(back.opened_at, 1700000000.0)


class LabelsCache(CacheBase):
    def read(self, forge_tracker, cache):
        return run_issue_labels(
            REPO,
            NUMBER,
            tracker=forge_tracker,
            cache=cache,
            current_user=forge_tracker.current_user,
        )

    def test_a_hit_within_the_ttl_costs_no_call(self):
        tracker = FakeTracker()
        code, out, _ = self.read(tracker, self.cache)
        self.assertEqual((code, out), (0, "ready\npriority:high\n"))
        other = self.fresh_cache()
        tracker.calls.clear()
        code, out, _ = self.read(tracker, other)
        self.assertEqual((code, out), (0, "ready\npriority:high\n"))
        self.assertEqual(tracker.calls, [])

    def test_expiry_re_reads(self):
        tracker = FakeTracker()
        code, _, _ = self.read(tracker, self.cache)
        self.assertEqual(code, 0)
        self.clock.advance(readcache.ISSUE_LABELS_TTL_S + 1)
        other = self.fresh_cache()
        tracker.calls.clear()
        code, out, _ = self.read(tracker, other)
        self.assertEqual((code, out), (0, "ready\npriority:high\n"))
        self.assertIn(("item", REPO, NUMBER), tracker.calls)

    def test_two_repos_never_share_an_entry(self):
        tracker = FakeTracker()
        code, _, _ = self.read(tracker, self.cache)
        self.assertEqual(code, 0)
        tracker.calls.clear()
        code, out, _ = run_issue_labels(
            OTHER_REPO,
            NUMBER,
            tracker=tracker,
            cache=self.cache,
            current_user=tracker.current_user,
        )
        self.assertEqual(code, 0)
        self.assertIn(("item", OTHER_REPO, NUMBER), tracker.calls)

    def test_an_add_drops_exactly_its_key(self):
        tracker = FakeTracker()
        code, _, _ = self.read(tracker, self.cache)
        self.assertEqual(code, 0)
        other_path = readcache.labels_path(self.tmp, LOGIN, REPO, OTHER_NUMBER)
        os.makedirs(os.path.dirname(other_path), exist_ok=True)
        with open(other_path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"fetched_at": self.clock.now(), "ttl_s": 300, "payload": {"labels": ["ready"]}}
                )
            )
        pr_path = readcache.pr_path(self.tmp, LOGIN, REPO, NUMBER)
        os.makedirs(os.path.dirname(pr_path), exist_ok=True)
        with open(pr_path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"fetched_at": self.clock.now(), "ttl_s": 60, "payload": {"number": NUMBER}}
                )
            )
        code, out, _ = run_issue_labels(
            REPO,
            NUMBER,
            tracker=tracker,
            add="needs-decision",
            cache=self.cache,
            current_user=tracker.current_user,
        )
        self.assertEqual(code, 0)
        self.assertIn("added needs-decision", out)
        self.assertIsNone(self.cache.get_labels(LOGIN, REPO, NUMBER))
        self.assertIsNotNone(self.cache.get_labels(LOGIN, REPO, OTHER_NUMBER))
        self.assertIsNotNone(self.cache.get_pr(LOGIN, REPO, NUMBER))

    def test_a_remove_drops_exactly_its_key(self):
        tracker = FakeTracker()
        code, _, _ = self.read(tracker, self.cache)
        self.assertEqual(code, 0)
        code, out, _ = run_issue_labels(
            REPO,
            NUMBER,
            tracker=tracker,
            remove="needs-decision",
            cache=self.cache,
            current_user=tracker.current_user,
        )
        self.assertEqual(code, 0)
        self.assertIn("removed needs-decision", out)
        self.assertIsNone(self.cache.get_labels(LOGIN, REPO, NUMBER))

    def test_a_usage_error_invalidates_nothing(self):
        tracker = FakeTracker()
        code, _, _ = self.read(tracker, self.cache)
        self.assertEqual(code, 0)
        code, _, _ = run_issue_labels(
            REPO,
            NUMBER,
            tracker=tracker,
            add="needs-decision",
            remove="needs-decision",
            cache=self.cache,
            current_user=tracker.current_user,
        )
        self.assertEqual(code, 4)
        self.assertIsNotNone(self.cache.get_labels(LOGIN, REPO, NUMBER))

    def test_a_comment_post_invalidates_nothing(self):
        tracker = FakeTracker()
        code, _, _ = self.read(tracker, self.cache)
        self.assertEqual(code, 0)
        out, err = io.StringIO(), io.StringIO()
        code = githubcli.comment(
            REPO, NUMBER, body="the decision", tracker=tracker, out=out, err=err
        )
        self.assertEqual(code, 0)
        self.assertIsNotNone(self.cache.get_labels(LOGIN, REPO, NUMBER))

    def test_an_unusable_login_is_exit_3(self):
        for bad in ("", None):
            with self.subTest(login=bad):
                tracker = FakeTracker(login=bad)
                code, _, err = self.read(tracker, self.fresh_cache())
                self.assertEqual(code, 3)
                self.assertIn("forge unreachable", err)
                self.assertNotIn(("item", REPO, NUMBER), tracker.calls)


class PrMergeInvalidation(CacheBase):
    def test_a_merge_drops_exactly_its_pr_key(self):
        forge = FakeForge(make_pr())
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 0)
        other_path = readcache.pr_path(self.tmp, LOGIN, REPO, OTHER_NUMBER)
        os.makedirs(os.path.dirname(other_path), exist_ok=True)
        with open(other_path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "fetched_at": self.clock.now(),
                        "ttl_s": 60,
                        "payload": {"number": OTHER_NUMBER},
                    }
                )
            )
        labels_path = readcache.labels_path(self.tmp, LOGIN, REPO, NUMBER)
        with open(labels_path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"fetched_at": self.clock.now(), "ttl_s": 300, "payload": {"labels": ["ready"]}}
                )
            )
        code, out, _ = run_pr_merge(
            REPO,
            NUMBER,
            head=HEAD,
            method="squash",
            forge=forge,
            locker=FakeLock(),
            cache=self.cache,
        )
        self.assertEqual(code, 0)
        self.assertIn(MERGE_SHA, out)
        self.assertIsNone(self.cache.get_pr(LOGIN, REPO, NUMBER))
        self.assertIsNotNone(self.cache.get_pr(LOGIN, REPO, OTHER_NUMBER))
        self.assertIsNotNone(self.cache.get_labels(LOGIN, REPO, NUMBER))

    def test_a_merge_drops_other_login_tenants_too(self):
        """One merge clears the key under every login tenant: two
        accounts never share an entry, but one write clears both so
        no tenant reads stale."""
        forge = FakeForge(make_pr())
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 0)
        other_path = readcache.pr_path(self.tmp, OTHER_LOGIN, REPO, NUMBER)
        os.makedirs(os.path.dirname(other_path), exist_ok=True)
        with open(other_path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "fetched_at": self.clock.now(),
                        "ttl_s": 60,
                        "payload": {"number": NUMBER},
                    }
                )
            )
        code, _, _ = run_pr_merge(
            REPO,
            NUMBER,
            head=HEAD,
            method="squash",
            forge=forge,
            locker=FakeLock(),
            cache=self.cache,
        )
        self.assertEqual(code, 0)
        self.assertIsNone(self.cache.get_pr(LOGIN, REPO, NUMBER))
        self.assertIsNone(self.cache.get_pr(OTHER_LOGIN, REPO, NUMBER))

    def test_a_refused_merge_keeps_its_key(self):
        forge = FakeForge(make_pr())
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=self.cache)
        self.assertEqual(code, 0)
        code, _, _ = run_pr_merge(
            REPO,
            NUMBER,
            head="d" * 40,
            method="squash",
            forge=forge,
            locker=FakeLock(),
            cache=self.cache,
        )
        self.assertEqual(code, 1)
        self.assertIsNotNone(self.cache.get_pr(LOGIN, REPO, NUMBER))


class SymlinkContainment(CacheBase):
    """Invalidation never deletes through a symlinked directory."""

    def plant_outside(self, *names):
        """A live directory holding same-named files outside the cache root."""
        outside = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-outside-"))
        for name in names:
            path = os.path.join(outside, "acme", "app", name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{}")
        return outside

    def test_invalidation_never_follows_a_symlinked_owner_dir(self):
        outside = self.plant_outside("pr-7.json")
        link = os.path.join(self.tmp, LOGIN, "acme")
        os.makedirs(os.path.dirname(link), exist_ok=True)
        os.symlink(os.path.join(outside), link)
        self.cache.invalidate_pr(REPO, NUMBER)
        self.assertTrue(os.path.exists(os.path.join(outside, "acme", "app", "pr-7.json")))

    def test_invalidation_never_follows_a_symlinked_login_dir(self):
        outside = self.plant_outside("labels-7.json")
        link = os.path.join(self.tmp, LOGIN)
        os.symlink(os.path.join(outside), link)
        self.cache.invalidate_labels(REPO, NUMBER)
        self.assertTrue(os.path.exists(os.path.join(outside, "acme", "app", "labels-7.json")))

    def test_invalidation_survives_a_non_normal_root(self):
        """A root with a trailing dot still invalidates: the containment
        check normalizes before comparing, so it proves containment
        instead of tripping on the root's own spelling."""
        cache = readcache.ReadCache(
            self.tmp + os.sep + ".", now=self.clock.now, token_hash=TOKEN_HASH
        )
        forge = FakeForge(make_pr())
        code, _, _ = run_pr_state(REPO, NUMBER, forge=forge, cache=cache)
        self.assertEqual(code, 0)
        self.assertIsNotNone(cache.get_pr(LOGIN, REPO, NUMBER))
        cache.invalidate_pr(REPO, NUMBER)
        self.assertIsNone(cache.get_pr(LOGIN, REPO, NUMBER))


class RateLimitCache(CacheBase):
    def payload(self):
        return {
            "core": {"remaining": 4999, "reset": 1700000600.0},
            "graphql": {"remaining": 99, "reset": 1700000900.0},
        }

    def read(self, reader, cache, login_fn=None):
        kwargs = {"cache": cache}
        if login_fn is not None:
            kwargs["current_user"] = login_fn
        return run_rate_limit(reader=reader, **kwargs)

    def test_a_hit_within_the_ttl_costs_no_call(self):
        calls = []
        forge = FakeForge()

        def reader():
            calls.append(1)
            return self.payload()

        code, out, _ = self.read(reader, self.cache, forge.current_user)
        self.assertEqual(code, 0)
        self.assertIn("core: 4999 remaining", out)
        other = self.fresh_cache()
        code, out, _ = self.read(reader, other, forge.current_user)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1])

    def test_expiry_re_reads(self):
        calls = []
        forge = FakeForge()

        def reader():
            calls.append(1)
            return self.payload()

        code, _, _ = self.read(reader, self.cache, forge.current_user)
        self.assertEqual(code, 0)
        self.clock.advance(readcache.RATE_LIMIT_TTL_S + 1)
        other = self.fresh_cache()
        code, _, _ = self.read(reader, other, forge.current_user)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1, 1])

    def test_two_logins_never_share_an_entry(self):
        forge = FakeForge(login=LOGIN)

        def reader():
            return self.payload()

        code, _, _ = self.read(reader, self.cache, forge.current_user)
        self.assertEqual(code, 0)
        forge.login = OTHER_LOGIN
        other = self.fresh_cache(token_hash=OTHER_TOKEN_HASH)
        path = readcache.rate_limit_path(self.tmp, OTHER_LOGIN)
        self.assertFalse(os.path.exists(path))
        code, _, _ = self.read(reader, other, forge.current_user)
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(path))

    def test_a_login_failure_is_exit_3_naming_the_forge(self):
        def current_user():
            raise forge_iface.ForgeError("forge unreachable: down")

        def reader():
            return self.payload()

        code, _, err = self.read(reader, self.cache, current_user)
        self.assertEqual(code, 3)
        self.assertIn("forge unreachable", err)

    def test_an_unusable_login_is_exit_4(self):
        calls = []

        def reader():
            calls.append(1)
            return self.payload()

        for bad in ("", None):
            with self.subTest(login=bad):
                code, _, err = self.read(reader, self.fresh_cache(), lambda: bad)
                self.assertEqual(code, 4)
                self.assertIn("unusable login", err)
        self.assertEqual(calls, [])

    def test_a_misshaped_entry_reads_as_a_miss(self):
        """A hand-edited or bit-rotted rate-limit entry is a miss, never
        an unknown rendering: the caller then reads live."""
        path = readcache.rate_limit_path(self.tmp, LOGIN)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for payload in (
            {"core": "garbage"},
            {"core": {"remaining": "lots", "reset": "soon"}},
            {"core": {"remaining": True, "reset": 1700000600.0}},
            {"graphql": {"remaining": 99, "reset": True}},
            {},
            {"bogus": 1},
        ):
            with self.subTest(payload=payload):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps(
                            {
                                "fetched_at": self.clock.now(),
                                "ttl_s": readcache.RATE_LIMIT_TTL_S,
                                "payload": payload,
                            }
                        )
                    )
                self.assertIsNone(self.cache.get_rate_limit(LOGIN))

    def test_a_well_shaped_entry_still_hits(self):
        """A live-shaped entry, including provider unknowns read as None,
        stays a hit: validation rejects rot, never fresh readings."""
        for payload in (
            self.payload(),
            {
                "core": {"remaining": None, "reset": None},
                "graphql": {"remaining": 99, "reset": 1700000900.0},
            },
            {"graphql": {"remaining": 99, "reset": 1700000900.0}},
        ):
            with self.subTest(payload=payload):
                self.cache.put_rate_limit(LOGIN, payload)
                self.assertEqual(self.cache.get_rate_limit(LOGIN), payload)

    def test_a_bit_rotted_entry_costs_one_live_re_read(self):
        """The failing scenario: a bit-rotted rate_limit.json costs one
        live re-read, never an unknown rendering until TTL expiry."""
        path = readcache.rate_limit_path(self.tmp, LOGIN)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "fetched_at": self.clock.now(),
                        "ttl_s": readcache.RATE_LIMIT_TTL_S,
                        "payload": {"core": "garbage"},
                    }
                )
            )
        calls = []
        forge = FakeForge()

        def reader():
            calls.append(1)
            return self.payload()

        code, out, _ = self.read(reader, self.cache, forge.current_user)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1])
        self.assertIn("core: 4999 remaining", out)


class SetupInvalidation(CacheBase):
    def test_ensure_labels_drops_the_repos_label_entries_only(self):
        import contextlib

        from korapy import tracker as iface

        labels_path = readcache.labels_path(self.tmp, LOGIN, REPO, NUMBER)
        os.makedirs(os.path.dirname(labels_path), exist_ok=True)
        with open(labels_path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"fetched_at": self.clock.now(), "ttl_s": 300, "payload": {"labels": ["ready"]}}
                )
            )
        pr_path = readcache.pr_path(self.tmp, LOGIN, REPO, NUMBER)
        with open(pr_path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"fetched_at": self.clock.now(), "ttl_s": 60, "payload": {"number": NUMBER}}
                )
            )

        class Tracker:
            def ensure_labels(self, repo, *, hold_label=None):
                return iface.LabelReport((), ("ready",), ())

        out, err = io.StringIO(), io.StringIO()
        from korapy import githubcli as verbs

        made, failed, refused, usage = verbs._setup_labels(
            _Entry(REPO), Tracker(), out, err, plan=False, cache=self.cache
        )
        self.assertEqual((made, failed, refused, usage), (0, 0, 0, 0))
        self.assertIsNone(self.cache.get_labels(LOGIN, REPO, NUMBER))
        self.assertIsNotNone(self.cache.get_pr(LOGIN, REPO, NUMBER))

    def test_a_plan_invalidates_nothing(self):
        labels_path = readcache.labels_path(self.tmp, LOGIN, REPO, NUMBER)
        os.makedirs(os.path.dirname(labels_path), exist_ok=True)
        with open(labels_path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"fetched_at": self.clock.now(), "ttl_s": 300, "payload": {"labels": ["ready"]}}
                )
            )

        class Tracker:
            def missing_labels(self, repo, *, hold_label=None):
                return ("ready",)

        out, err = io.StringIO(), io.StringIO()
        from korapy import githubcli as verbs

        verbs._setup_labels(_Entry(REPO), Tracker(), out, err, plan=True, cache=self.cache)
        self.assertIsNotNone(self.cache.get_labels(LOGIN, REPO, NUMBER))


class _Entry:
    """The fields `_setup_labels` reads off a resolved setup entry."""

    def __init__(self, tracker_repo, hold_label=None):
        self.tracker_repo = tracker_repo
        self.hold_label = hold_label


class ReadcacheSeams(unittest.TestCase):
    """The cache helper knows no provider URL, shape, or `gh` seam.

    Token reads ride the transport's one token source (the same seam
    the stdlib transport uses); the file store itself only builds
    paths and reads JSON, so no second `gh` consumer can hide here.
    """

    @classmethod
    def source(cls):
        import korapy.github.readcache as module

        with open(module.__file__, encoding="utf-8") as handle:
            return handle.read()

    def test_no_import_reaches_the_gh_seam(self):
        tree = ast.parse(self.source())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if node.module:
                        imports.add(f"{node.module}.{alias.name}")
                    else:
                        imports.add(alias.name)
        bad = sorted(
            name for name in imports if name == "korapy.github.gh" or ".gh." in f".{name}."
        )
        self.assertEqual(bad, [])

    def test_no_string_builds_a_provider_url_or_shape(self):
        tree = ast.parse(self.source())
        strings = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        bad = sorted({text for text in strings if "repos/" in text or "github.com" in text})
        self.assertEqual(bad, [])


class TokenHashSource(unittest.TestCase):
    def test_a_token_source_hashes(self):
        self.assertEqual(
            readcache.production_token_hash(source=lambda: " test-secret "),
            readcache.token_hash("test-secret"),
        )

    def test_a_failing_or_empty_source_disables_the_memo_file(self):
        def fail():
            raise RuntimeError("down")

        self.assertEqual(readcache.production_token_hash(source=fail), "")
        self.assertEqual(readcache.production_token_hash(source=lambda: "  "), "")


class DecidingPathsStayLive(unittest.TestCase):
    """The merge gate and every deciding path keep reading live.

    The cache serves polling scripts and queue scans, never a merge
    precondition, a claim, or a takeoff row: a design that cached a
    decision read would trade a stale merge for a saved call.
    """

    def sources(self):
        import korapy.drive
        import korapy.merge
        import korapy.sync
        import korapy.takeoff

        return {
            "merge": korapy.merge.__file__,
            "drive": korapy.drive.__file__,
            "sync": korapy.sync.__file__,
            "takeoff": korapy.takeoff.__file__,
        }

    def test_no_deciding_path_consults_the_cache(self):
        for name, path in self.sources().items():
            with self.subTest(path=name):
                with open(path, encoding="utf-8") as handle:
                    text = handle.read()
                tree = ast.parse(text)
                imports = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imports.update(alias.name for alias in node.names)
                    elif isinstance(node, ast.ImportFrom):
                        for alias in node.names:
                            if node.module:
                                imports.add(f"{node.module}.{alias.name}")
                            else:
                                imports.add(alias.name)
                bad = sorted(name for name in imports if "readcache" in name.split("."))
                self.assertEqual(bad, [])
                self.assertNotIn("readcache", text)

    def test_the_retry_reset_read_stays_live(self):
        import korapy.github.retry as retry

        with open(retry.__file__, encoding="utf-8") as handle:
            text = handle.read()
        tree = ast.parse(text)
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if node.module:
                        imports.add(f"{node.module}.{alias.name}")
                    else:
                        imports.add(alias.name)
        bad = sorted(name for name in imports if "readcache" in name.split("."))
        self.assertEqual(bad, [])
        self.assertNotIn("readcache", text)


if __name__ == "__main__":
    unittest.main()
