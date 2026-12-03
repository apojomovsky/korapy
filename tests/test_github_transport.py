"""The stdlib HTTPS transport: keep-alive, conditional reads, no subprocess.

No test touches the network (except the loopback class, which serves
from 127.0.0.1 only) or the `gh` binary: the connection is an injected
fake, the token is an injected string, and etags live in a memory map.
"""

import http.server
import json
import threading
import unittest
from unittest import mock

from korapy import settings
from korapy.github import gh
from korapy.github import transport


class FakeResponse:
    """One scripted HTTP response: status, headers, body."""

    def __init__(self, status, body="", headers=None):
        self.status = status
        self.body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}

    def getheader(self, name, default=None):
        return self.headers.get(str(name).lower(), default)

    def getheaders(self):
        return list(self.headers.items())

    def read(self):
        return self.body


class FakeConnection:
    """An injected connection object recording requests, serving scripted answers.

    Responses queue per (method, path); anything unscripted answers 200
    with an empty JSON object. `closed` counts `close()` calls.
    """

    def __init__(self):
        self.requests = []
        self.scripted = {}
        self.closed = 0
        self.timeout = None
        self.sock = object()

    def queue(self, method, path, response):
        self.scripted.setdefault((method, path), []).append(response)

    def request(self, method, path, body=None, headers=None):
        self.requests.append(
            {"method": method, "path": path, "body": body, "headers": dict(headers or {})}
        )

    def getresponse(self):
        request = self.requests[-1]
        queued = self.scripted.get((request["method"], request["path"]), [])
        if queued:
            return queued.pop(0)
        return FakeResponse(200, "{}")

    def close(self):
        self.closed += 1


def make_transport(conn, **kwargs):
    kwargs.setdefault("token", "token-for-tests")
    kwargs.setdefault("etags", transport.MemoryEtags())
    kwargs.setdefault("connection_factory", lambda host: conn)
    return transport.HttpTransport(**kwargs)


class TranslationTest(unittest.TestCase):
    def test_get_returns_the_body(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, '{"number": 7}'))
        runner = make_transport(conn)
        self.assertEqual(runner(["api", "repos/o/r/issues/7"]), '{"number": 7}')
        request = conn.requests[0]
        self.assertEqual(request["headers"]["Authorization"], "Bearer token-for-tests")
        self.assertNotIn("token-for-tests", str(conn.requests[0]["path"]))
        self.assertEqual(runner.spent, 1)
        self.assertEqual(runner.revalidated, 0)

    def test_same_host_reuses_one_connection(self):
        conn = FakeConnection()
        factory_calls = []
        runner = make_transport(
            conn,
            connection_factory=lambda host: factory_calls.append(host) or conn,
        )
        runner(["api", "repos/o/r"])
        runner(["api", "repos/o/r/pulls/1"])
        self.assertEqual(factory_calls, [transport.API_HOST])
        self.assertEqual(conn.closed, 0)
        self.assertEqual(len(conn.requests), 2)

    def test_post_builds_a_json_body(self):
        conn = FakeConnection()
        runner = make_transport(conn)
        runner(["api", "--method", "POST", "repos/o/r/issues/1/comments", "-f", "body=hi"])
        request = conn.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(json.loads(request["body"]), {"body": "hi"})
        self.assertEqual(request["headers"]["Content-Type"], "application/json")

    def test_post_list_flag_builds_a_list(self):
        conn = FakeConnection()
        runner = make_transport(conn)
        runner(["api", "--method", "POST", "repos/o/r/issues/1/labels", "-f", "labels[]=bug"])
        request = conn.requests[0]
        self.assertEqual(json.loads(request["body"]), {"labels": ["bug"]})

    def test_put_and_delete_shapes(self):
        conn = FakeConnection()
        runner = make_transport(conn)
        runner(
            [
                "api",
                "-X",
                "PUT",
                "repos/o/r/pulls/3/merge",
                "-f",
                "merge_method=squash",
                "-f",
                "sha=abc",
            ]
        )
        runner(["api", "--method", "DELETE", "repos/o/r/issues/1/labels/needs-decision"])
        self.assertEqual(conn.requests[0]["method"], "PUT")
        self.assertEqual(
            json.loads(conn.requests[0]["body"]), {"merge_method": "squash", "sha": "abc"}
        )
        self.assertEqual(conn.requests[1]["method"], "DELETE")
        self.assertIsNone(conn.requests[1]["body"])

    def test_graphql_rebuilds_query_and_variables(self):
        conn = FakeConnection()
        runner = make_transport(conn)
        runner(
            [
                "api",
                "graphql",
                "-f",
                "query={ viewer { login } }",
                "-F",
                "number=7",
                "-f",
                "name=o",
            ]
        )
        request = conn.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/graphql")
        payload = json.loads(request["body"])
        self.assertEqual(payload["query"], "{ viewer { login } }")
        self.assertEqual(payload["variables"], {"number": 7, "name": "o"})

    def test_jq_extracts_a_string_field(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r", FakeResponse(200, '{"default_branch": "main"}'))
        runner = make_transport(conn)
        self.assertEqual(runner(["api", "repos/o/r", "--jq", ".default_branch"]), "main")

    def test_unsupported_argv_fails_closed(self):
        runner = make_transport(FakeConnection())
        with self.assertRaises(gh.GhError) as caught:
            runner(["repo", "create", "o/r", "--private"])
        self.assertEqual(caught.exception.kind, "other")
        with self.assertRaises(gh.GhError):
            runner(["api", "--method", "FETCH", "repos/o/r"])
        with self.assertRaises(gh.GhError):
            runner(["api", "--method", "POST", "repos/o/r", "--input", "body.json"])

    def test_unknown_path_is_quoted(self):
        conn = FakeConnection()
        runner = make_transport(conn)
        runner(["api", "repos/o/r/issues/1/labels/needs decision"])
        self.assertIn("needs%20decision", conn.requests[0]["path"])

    def test_paced_flag_is_accepted_and_ignored(self):
        conn = FakeConnection()
        runner = make_transport(conn)
        with mock.patch.object(gh, "note_transport_headers"):
            self.assertEqual(runner(["api", "repos/o/r"], paced=True), "{}")


class AssignTest(unittest.TestCase):
    """`_assign` mirrors `gh._variable_flags`: flags parse back to variables."""

    def test_three_level_brackets_nest(self):
        target = {}
        transport._assign(target, "a[b][c]", "v")
        self.assertEqual(target, {"a": {"b": {"c": "v"}}})

    def test_four_level_brackets_nest(self):
        target = {}
        transport._assign(target, "a[b][c][d]", "v")
        self.assertEqual(target, {"a": {"b": {"c": {"d": "v"}}}})

    def test_bracket_list_of_objects_fills_one_dict(self):
        target = {}
        transport._assign(target, "items[][x]", "1")
        transport._assign(target, "items[][y]", "2")
        self.assertEqual(target, {"items": [{"x": "1", "y": "2"}]})

    def test_bracket_list_of_objects_starts_a_new_dict(self):
        target = {}
        transport._assign(target, "items[][x]", "1")
        transport._assign(target, "items[][x]", "2")
        self.assertEqual(target, {"items": [{"x": "1"}, {"x": "2"}]})

    def test_nested_list_shape(self):
        target = {}
        transport._assign(target, "a[b][]", "1")
        transport._assign(target, "a[b][]", "2")
        self.assertEqual(target, {"a": {"b": ["1", "2"]}})

    def test_graphql_flags_round_trip(self):
        variables = {
            "owner": "o",
            "nested": {"b": {"c": "v"}},
            "labels": ["x", "y"],
            "items": [{"x": "1", "y": "2"}],
        }
        args = gh.graphql_args("{ viewer { login } }", variables)
        method, path, body, jq = transport._parse_args(args)
        self.assertEqual(method, "POST")
        self.assertEqual(path, "graphql")
        self.assertIsNone(jq)
        rebuilt = json.loads(body)
        rebuilt.pop("query")
        self.assertEqual(rebuilt["owner"], "o")
        self.assertEqual(rebuilt["nested"], {"b": {"c": "v"}})
        self.assertEqual(rebuilt["labels"], ["x", "y"])
        self.assertEqual(rebuilt["items"], [{"x": "1", "y": "2"}])


class ConditionalTest(unittest.TestCase):
    def test_second_read_revalidates_and_serves_the_body(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues?state=all", FakeResponse(200, "[1]", {"ETag": '"a1"'}))
        conn.queue("GET", "/repos/o/r/issues?state=all", FakeResponse(304))
        etags = transport.MemoryEtags()
        runner = make_transport(conn, etags=etags)
        self.assertEqual(runner(["api", "repos/o/r/issues?state=all"]), "[1]")
        self.assertEqual(runner(["api", "repos/o/r/issues?state=all"]), "[1]")
        self.assertEqual(conn.requests[1]["headers"].get("If-None-Match"), '"a1"')
        self.assertEqual(runner.spent, 1)
        self.assertEqual(runner.revalidated, 1)
        self.assertEqual(etags.get_etag("o/r", "repos/o/r/issues?state=all")[0], '"a1"')

    def test_changed_body_updates_the_cache(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, '{"t": 1}', {"ETag": '"a"'}))
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, '{"t": 2}', {"ETag": '"b"'}))
        runner = make_transport(conn)
        self.assertEqual(runner(["api", "repos/o/r/issues/7"]), '{"t": 1}')
        # The replanned second read carries the old etag; the server answers fresh.
        self.assertEqual(runner(["api", "repos/o/r/issues/7"]), '{"t": 2}')
        self.assertEqual(conn.requests[1]["headers"].get("If-None-Match"), '"a"')
        self.assertEqual(runner.spent, 2)
        self.assertEqual(runner.revalidated, 0)

    def test_pages_revalidate_independently(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/pulls?a=1", FakeResponse(200, "[1]", {"ETag": '"p1"'}))
        conn.queue("GET", "/repos/o/r/pulls?a=2", FakeResponse(200, "[2]", {"ETag": '"p2"'}))
        conn.queue("GET", "/repos/o/r/pulls?a=1", FakeResponse(304))
        conn.queue("GET", "/repos/o/r/pulls?a=2", FakeResponse(304))
        runner = make_transport(conn)
        runner(["api", "repos/o/r/pulls?a=1"])
        runner(["api", "repos/o/r/pulls?a=2"])
        self.assertEqual(runner(["api", "repos/o/r/pulls?a=1"]), "[1]")
        self.assertEqual(runner(["api", "repos/o/r/pulls?a=2"]), "[2]")
        self.assertEqual(runner.revalidated, 2)
        self.assertEqual(runner.spent, 2)

    def test_oversize_body_skips_the_conditional_header(self):
        conn = FakeConnection()
        big = "x" * (transport.MAX_CACHED_BODY + 1)
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, big, {"ETag": '"a"'}))
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, big, {"ETag": '"a"'}))
        etags = transport.MemoryEtags()
        runner = make_transport(conn, etags=etags)
        runner(["api", "repos/o/r/issues/7"])
        self.assertEqual(runner(["api", "repos/o/r/issues/7"]), big)
        # The oversize body is never stored, so the repeat read is a
        # plain GET: no conditional header, no 304, one call.
        self.assertIsNone(etags.get_etag("o/r", "repos/o/r/issues/7")[1])
        self.assertNotIn("If-None-Match", conn.requests[1]["headers"])
        self.assertEqual(runner.spent, 2)
        self.assertEqual(runner.revalidated, 0)

    def test_rate_limit_is_never_conditional(self):
        conn = FakeConnection()
        payload = '{"resources": {}}'
        conn.queue("GET", "/rate_limit", FakeResponse(200, payload, {"ETag": '"r"'}))
        conn.queue("GET", "/rate_limit", FakeResponse(200, payload, {"ETag": '"r"'}))
        runner = make_transport(conn)
        runner(["api", "rate_limit"])
        runner(["api", "rate_limit"])
        self.assertNotIn("If-None-Match", conn.requests[1]["headers"])
        self.assertEqual(runner.revalidated, 0)

    def test_resync_never_serves_a_since_filtered_body(self):
        conn = FakeConnection()
        since_url = (
            "repos/o/r/issues?state=all&sort=updated&direction=asc"
            "&per_page=100&since=2024-01-01T00:00:00Z"
        )
        full_url = "repos/o/r/issues?state=all&sort=updated&direction=asc&per_page=100"
        conn.queue("GET", "/" + since_url, FakeResponse(200, '["a"]', {"ETag": '"e"'}))
        conn.queue("GET", "/" + full_url, FakeResponse(200, '["a","b"]', {"ETag": '"e2"'}))
        runner = make_transport(conn)
        self.assertEqual(runner(["api", since_url]), '["a"]')
        # Same normalized key, different exact URL: a plain GET serves
        # the full listing, so a resync marks nothing absent.
        self.assertEqual(runner(["api", full_url]), '["a","b"]')
        self.assertEqual(len(conn.requests), 2)
        self.assertNotIn("If-None-Match", conn.requests[1]["headers"])
        self.assertEqual(runner.spent, 2)
        self.assertEqual(runner.revalidated, 0)

    def test_cursor_advance_sends_no_condition(self):
        conn = FakeConnection()
        since_url = (
            "repos/o/r/issues?state=all&sort=updated&direction=asc"
            "&per_page=100&since=2024-01-01T00:00:00Z"
        )
        full_url = "repos/o/r/issues?state=all&sort=updated&direction=asc&per_page=100"
        conn.queue("GET", "/" + since_url, FakeResponse(200, '["a"]', {"ETag": '"e"'}))
        conn.queue("GET", "/" + full_url, FakeResponse(200, '["a","b"]', {"ETag": '"e2"'}))
        runner = make_transport(conn)
        self.assertEqual(runner(["api", since_url]), '["a"]')
        # Same normalized key but a different exact URL (the cursor
        # moved): a conditional read would 304 and refetch for two
        # calls where a plain GET costs one, so send none.
        self.assertEqual(runner(["api", full_url]), '["a","b"]')
        self.assertEqual(len(conn.requests), 2)
        self.assertNotIn("If-None-Match", conn.requests[1]["headers"])
        self.assertEqual(runner.spent, 2)
        self.assertEqual(runner.revalidated, 0)

    def test_unsolicited_304_refetches_once(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(304))
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, '{"t": 1}', {"ETag": '"a"'}))
        runner = make_transport(conn)
        # No condition was sent, so the 304 is unsolicited: refetch
        # once without a condition instead of serving blind.
        self.assertEqual(runner(["api", "repos/o/r/issues/7"]), '{"t": 1}')
        self.assertEqual(len(conn.requests), 2)
        self.assertNotIn("If-None-Match", conn.requests[0]["headers"])
        self.assertNotIn("If-None-Match", conn.requests[1]["headers"])
        self.assertEqual(runner.spent, 1)
        self.assertEqual(runner.revalidated, 1)

    def test_graphql_post_revalidates_when_the_server_tags_it(self):
        conn = FakeConnection()
        conn.queue(
            "POST",
            "/graphql",
            FakeResponse(200, '{"data": {"a": 1}}', {"ETag": '"g"'}),
        )
        conn.queue("POST", "/graphql", FakeResponse(304))
        runner = make_transport(conn)
        argv = ["api", "graphql", "-f", "query={ a }", "-F", "number=7"]
        self.assertEqual(runner(argv), '{"data": {"a": 1}}')
        self.assertEqual(runner(argv), '{"data": {"a": 1}}')
        self.assertEqual(conn.requests[1]["headers"].get("If-None-Match"), '"g"')
        self.assertEqual(runner.spent, 1)
        self.assertEqual(runner.revalidated, 1)

    def test_non_repos_get_is_never_conditional(self):
        conn = FakeConnection()
        conn.queue("GET", "/user", FakeResponse(200, '{"login": "me"}', {"ETag": '"u"'}))
        conn.queue("GET", "/user", FakeResponse(200, '{"login": "me"}', {"ETag": '"u"'}))
        runner = make_transport(conn)
        runner(["api", "user"])
        runner(["api", "user"])
        self.assertNotIn("If-None-Match", conn.requests[1]["headers"])


class RateLimitNotingTest(unittest.TestCase):
    """Paced answers feed the shared bucket; unpaced ones stay silent."""

    HEADERS = {
        "ETag": '"a"',
        "X-RateLimit-Remaining": "4999",
        "X-RateLimit-Reset": "1700",
        "X-RateLimit-Resource": "core",
    }

    def test_paced_read_notes_the_response_headers(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, "[]", self.HEADERS))
        runner = make_transport(conn)
        with mock.patch.object(gh, "note_transport_headers") as note:
            self.assertEqual(runner(["api", "repos/o/r/issues/7"], paced=True), "[]")
        headers, resource = note.call_args[0]
        self.assertEqual(resource, "core")
        self.assertEqual(headers["x-ratelimit-remaining"], "4999")

    def test_unpaced_read_notes_nothing(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, "[]", self.HEADERS))
        runner = make_transport(conn)
        with mock.patch.object(gh, "note_transport_headers") as note:
            runner(["api", "repos/o/r/issues/7"])
        note.assert_not_called()

    def test_graphql_notes_the_graphql_resource(self):
        conn = FakeConnection()
        conn.queue("POST", "/graphql", FakeResponse(200, '{"data": {}}', self.HEADERS))
        runner = make_transport(conn)
        with mock.patch.object(gh, "note_transport_headers") as note:
            runner(["api", "graphql", "-f", "query={ a }"], paced=True)
        self.assertEqual(note.call_args[0][1], "graphql")

    def test_rate_limited_failure_still_notes(self):
        conn = FakeConnection()
        conn.queue(
            "GET",
            "/repos/o/r/issues",
            FakeResponse(
                403,
                '{"message": "You have exceeded a secondary rate limit"}',
                {**self.HEADERS, "Retry-After": "62"},
            ),
        )
        runner = make_transport(conn)
        with mock.patch.object(gh, "note_transport_headers") as note:
            with self.assertRaises(gh.GhError):
                runner(["api", "repos/o/r/issues"], paced=True)
        self.assertEqual(note.call_args[0][1], "core")


class ThreadedPacerTest(unittest.TestCase):
    """A threaded pacer learns from paced answers; the shared bucket rests.

    The transport returns bare bodies, so `paced_run`/`graphql` cannot
    parse headers out of them the way they do for the `gh` subprocess
    (`-i` text). The transport therefore notes the response headers on
    the pacer it was built with; None keeps the shared bucket.
    """

    HEADERS = {
        "ETag": '"a"',
        "X-RateLimit-Remaining": "4999",
        "X-RateLimit-Reset": "1700",
        "X-RateLimit-Resource": "core",
    }

    class FakePacer:
        """The bucket the test threads in: records reports, never waits."""

        def __init__(self):
            self.notes = []

        def acquire(self, *args, **kwargs):
            return None

        def charge(self, *args, **kwargs):
            return None

        def cooldown(self, *args, **kwargs):
            return None

        def note_reported(self, resource, remaining, reset_epoch):
            self.notes.append((resource, remaining, reset_epoch))

    def test_paced_success_notes_on_the_threaded_pacer(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, "[]", self.HEADERS))
        pacer = self.FakePacer()
        shared = self.FakePacer()
        runner = make_transport(conn, pacer=pacer)
        with mock.patch.object(gh, "_pacer", return_value=shared):
            self.assertEqual(runner(["api", "repos/o/r/issues/7"], paced=True), "[]")
        self.assertEqual(pacer.notes, [("core", 4999.0, 1700.0)])
        self.assertEqual(shared.notes, [])

    def test_paced_graphql_notes_the_graphql_resource(self):
        conn = FakeConnection()
        headers = dict(self.HEADERS, **{"X-RateLimit-Resource": "graphql"})
        conn.queue("POST", "/graphql", FakeResponse(200, '{"data": {}}', headers))
        pacer = self.FakePacer()
        shared = self.FakePacer()
        runner = make_transport(conn, pacer=pacer)
        with mock.patch.object(gh, "_pacer", return_value=shared):
            runner(["api", "graphql", "-f", "query={ a }"], paced=True)
        self.assertEqual(pacer.notes, [("graphql", 4999.0, 1700.0)])
        self.assertEqual(shared.notes, [])

    def test_paced_failure_notes_on_the_threaded_pacer(self):
        conn = FakeConnection()
        conn.queue(
            "GET",
            "/repos/o/r/issues",
            FakeResponse(
                403,
                '{"message": "You have exceeded a secondary rate limit"}',
                {**self.HEADERS, "Retry-After": "62"},
            ),
        )
        pacer = self.FakePacer()
        shared = self.FakePacer()
        runner = make_transport(conn, pacer=pacer)
        with mock.patch.object(gh, "_pacer", return_value=shared):
            with self.assertRaises(gh.GhError):
                runner(["api", "repos/o/r/issues"], paced=True)
        self.assertEqual(pacer.notes, [("core", 4999.0, 1700.0)])
        self.assertEqual(shared.notes, [])

    def test_paced_resync_notes_both_answers_on_the_threaded_pacer(self):
        since_url = (
            "repos/o/r/issues?state=all&sort=updated&direction=asc"
            "&per_page=100&since=2024-01-01T00:00:00Z"
        )
        full_url = "repos/o/r/issues?state=all&sort=updated&direction=asc&per_page=100"
        first_headers = dict(self.HEADERS, **{"ETag": '"e"'})
        stale_headers = dict(self.HEADERS, **{"X-RateLimit-Remaining": "4995"})
        fresh_headers = dict(
            self.HEADERS,
            **{"ETag": '"e2"', "X-RateLimit-Remaining": "4990", "X-RateLimit-Reset": "1800"},
        )
        conn = FakeConnection()
        conn.queue("GET", "/" + since_url, FakeResponse(200, '["a"]', first_headers))
        conn.queue("GET", "/" + full_url, FakeResponse(304, "", stale_headers))
        conn.queue("GET", "/" + full_url, FakeResponse(200, '["a","b"]', fresh_headers))
        pacer = self.FakePacer()
        shared = self.FakePacer()
        runner = make_transport(conn, pacer=pacer)
        with mock.patch.object(gh, "_pacer", return_value=shared):
            self.assertEqual(runner(["api", since_url], paced=True), '["a"]')
            # Same normalized key, different exact URL: the 304 refetches,
            # and both the stale answer and the fresh one note the pacer.
            self.assertEqual(runner(["api", full_url], paced=True), '["a","b"]')
        self.assertEqual(
            pacer.notes,
            [
                ("core", 4999.0, 1700.0),
                ("core", 4995.0, 1700.0),
                ("core", 4990.0, 1800.0),
            ],
        )
        self.assertEqual(shared.notes, [])

    def test_unpaced_read_notes_nothing_anywhere(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, "[]", self.HEADERS))
        pacer = self.FakePacer()
        shared = self.FakePacer()
        runner = make_transport(conn, pacer=pacer)
        with mock.patch.object(gh, "_pacer", return_value=shared):
            runner(["api", "repos/o/r/issues/7"])
        self.assertEqual(pacer.notes, [])
        self.assertEqual(shared.notes, [])

    def test_pacer_without_a_note_method_is_tolerated(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, "[]", self.HEADERS))
        runner = make_transport(conn, pacer=object())
        self.assertEqual(runner(["api", "repos/o/r/issues/7"], paced=True), "[]")

    def test_exploding_pacer_never_breaks_a_call(self):
        class Exploding:
            def note_reported(self, resource, remaining, reset_epoch):
                raise RuntimeError("no bucket")

        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, "[]", self.HEADERS))
        runner = make_transport(conn, pacer=Exploding())
        self.assertEqual(runner(["api", "repos/o/r/issues/7"], paced=True), "[]")

    def test_unknown_resource_falls_back_to_the_default(self):
        class StrictPacer:
            """A fake with the real pacer's unknown-resource refusal."""

            def __init__(self):
                self.notes = []

            def note_reported(self, resource, remaining, reset_epoch):
                if resource not in ("core", "rest", "graphql"):
                    raise ValueError(f"unknown rate limit resource {resource!r}")
                self.notes.append((resource, remaining, reset_epoch))

        conn = FakeConnection()
        headers = dict(self.HEADERS, **{"X-RateLimit-Resource": "search"})
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, "[]", headers))
        pacer = StrictPacer()
        runner = make_transport(conn, pacer=pacer)
        runner(["api", "repos/o/r/issues/7"], paced=True)
        self.assertEqual(pacer.notes, [("core", 4999.0, 1700.0)])

    def test_paced_run_feeds_the_threaded_pacer_end_to_end(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, "[]", self.HEADERS))
        pacer = self.FakePacer()
        runner = make_transport(conn, pacer=pacer)
        out = gh.paced_run(["api", "repos/o/r/issues/7"], run=runner, pacer=pacer)
        self.assertEqual(out, "[]")
        self.assertEqual(pacer.notes, [("core", 4999.0, 1700.0)])


class ErrorTest(unittest.TestCase):
    def test_expired_token_is_unavailable_with_a_clear_message(self):
        conn = FakeConnection()
        conn.queue(
            "GET", "/repos/o/r/issues/7", FakeResponse(401, '{"message": "Bad credentials"}')
        )
        runner = make_transport(conn)
        with self.assertRaises(gh.GhError) as caught:
            runner(["api", "repos/o/r/issues/7"])
        err = caught.exception
        self.assertEqual(err.kind, "unavailable")
        self.assertIn("(HTTP 401)", str(err))
        self.assertIn("token", str(err).lower())
        self.assertNotIn("token-for-tests", str(err))

    def test_shapes_carry_gh_markers(self):
        cases = [
            ("GET", "/repos/o/r", FakeResponse(404, "not found"), "(HTTP 404)"),
            ("POST", "/repos/o/r/labels", FakeResponse(422, "already exists"), "(HTTP 422)"),
            ("PUT", "/repos/o/r/pulls/1/merge", FakeResponse(405, "cannot merge"), "(HTTP 405)"),
        ]
        for method, path, response, marker in cases:
            with self.subTest(marker=marker):
                conn = FakeConnection()
                conn.queue(method, path, response)
                runner = make_transport(conn)
                with self.assertRaises(gh.GhError) as caught:
                    runner(
                        [
                            "api",
                            *([] if method == "GET" else ["--method", method]),
                            path.lstrip("/"),
                        ]
                    )
                self.assertIn(marker, str(caught.exception))
                # The response body rides on `output`, like `gh.run` carries stdout.
                self.assertIn(response.body.decode("utf-8"), caught.exception.output)

    def test_rate_limit_text_passes_through_with_retry_after(self):
        conn = FakeConnection()
        conn.queue(
            "GET",
            "/repos/o/r/issues",
            FakeResponse(
                403,
                '{"message": "You have exceeded a secondary rate limit"}',
                {"Retry-After": "62"},
            ),
        )
        runner = make_transport(conn)
        with self.assertRaises(gh.GhError) as caught:
            runner(["api", "repos/o/r/issues"])
        text = str(caught.exception)
        self.assertTrue(gh.is_rate_limited(text))
        self.assertEqual(gh.retry_after_s(text), 62.0)

    def test_broken_connection_reconnects_once(self):
        class Flaky(FakeConnection):
            def __init__(self):
                super().__init__()
                self.attempts = 0

            def request(self, method, path, body=None, headers=None):
                self.attempts += 1
                if self.attempts == 1:
                    raise ConnectionResetError("dropped")
                super().request(method, path, body=body, headers=headers)

        flaky = Flaky()
        factories = []

        def factory(host):
            factories.append(host)
            return flaky

        runner = make_transport(flaky, connection_factory=factory)
        self.assertEqual(runner(["api", "repos/o/r"]), "{}")
        self.assertEqual(flaky.attempts, 2)


class TokenTest(unittest.TestCase):
    def test_token_is_lazy_and_cached(self):
        calls = []

        def source():
            calls.append(1)
            return "  secret-token\n"

        conn = FakeConnection()
        runner = make_transport(conn, token=None, token_source=source)
        runner(["api", "repos/o/r"])
        runner(["api", "repos/o/r"])
        self.assertEqual(calls, [1])
        self.assertEqual(conn.requests[0]["headers"]["Authorization"], "Bearer secret-token")

    def test_token_never_reaches_argv_or_errors(self):
        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r", FakeResponse(404, "nope"))
        runner = make_transport(conn, token="super-secret-value")
        with self.assertRaises(gh.GhError) as caught:
            runner(["api", "repos/o/r"])
        for request in conn.requests:
            self.assertNotIn("super-secret-value", str(request["path"]))
            self.assertNotIn("super-secret-value", str(request.get("body")))
        self.assertNotIn("super-secret-value", str(caught.exception))
        self.assertNotIn("super-secret-value", caught.exception.output)

    def test_default_source_runs_gh_auth_token_once(self):
        # The default source runs past the shim: `auth token` is refused
        # for every shim role, so resolving `gh` by name would fail
        # wherever the shim sits on PATH with a session. (872)
        with (
            mock.patch.object(gh, "run_past_shim", return_value="tok\n") as fake,
            mock.patch.object(
                gh, "run", side_effect=AssertionError("token fetch runs past the shim")
            ),
        ):
            source = transport.gh_auth_token_source()
            self.assertEqual(source(), "tok")
            self.assertEqual(source(), "tok")
            self.assertEqual(fake.call_args_list, [mock.call(["auth", "token"])])

    def test_unusable_login_fails_closed(self):
        with mock.patch.object(
            gh, "run_past_shim", side_effect=gh.GhError("other", "no such command")
        ):
            with self.assertRaises(gh.GhError):
                transport.gh_auth_token_source()()


class CloseTest(unittest.TestCase):
    def test_close_drops_connections(self):
        conn = FakeConnection()
        runner = make_transport(conn)
        runner(["api", "repos/o/r"])
        runner.close()
        self.assertEqual(conn.closed, 1)
        runner(["api", "repos/o/r"])
        self.assertEqual(len(list(conn.requests)), 2)


class SettingsTest(unittest.TestCase):
    def test_default_is_http(self):
        resolved = settings.resolve(env={}, project={})
        self.assertEqual(transport.transport_name(resolved), "http")

    def test_invalid_value_is_rejected(self):
        with self.assertRaises(ValueError):
            transport._check_transport("carrier-pigeon")

    def test_invalid_setting_fails_fast_instead_of_silently_defaulting(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve(project={"github": {"transport": "carrier-pigeon"}}, env={})

    def test_providers_lists_the_transport_module(self):
        self.assertIn("korapy.github.transport", settings.PROVIDERS)


class LoopbackTest(unittest.TestCase):
    """The real `http.client` path against a loopback server (allowed)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        class Handler(http.server.BaseHTTPRequestHandler):
            bodies = {
                "/repos/o/r/issues?state=all": b"[]",
                "/repos/o/r/issues?state=all&page=2": b"[]",
            }
            etag = '"loopback-1"'

            def _send(self, status, body, extra=None):
                data = body if isinstance(body, bytes) else body.encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            def do_GET(self):
                if self.headers.get("If-None-Match") == self.etag:
                    self._send(304, b"")
                    return
                body = self.bodies.get(self.path, b"{}")
                self._send(200, body, {"ETag": self.etag})

            def log_message(self, format, *args):  # noqa: A002 - stdlib override keeps the name
                pass

        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()
        super().tearDownClass()

    def test_keep_alive_and_conditional_over_a_real_socket(self):
        import http.client

        runner = transport.HttpTransport(
            token="loopback-token",
            etags=transport.MemoryEtags(),
            connection_factory=lambda host: http.client.HTTPConnection(
                "127.0.0.1", self.port, timeout=10
            ),
        )
        try:
            first = runner(["api", "repos/o/r/issues?state=all"])
            sock = runner._conns[transport.API_HOST].sock
            second = runner(["api", "repos/o/r/issues?state=all"])
            self.assertEqual((first, second), ("[]", "[]"))
            self.assertIs(runner._conns[transport.API_HOST].sock, sock)
            self.assertEqual(runner.spent, 1)
            self.assertEqual(runner.revalidated, 1)
        finally:
            runner.close()


if __name__ == "__main__":
    unittest.main()
