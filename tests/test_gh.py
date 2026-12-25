import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from korapy.github import gh, ghshim


def _popen(returncode=0, stdout="", stderr=""):
    proc = mock.Mock()
    proc.communicate.return_value = (stdout, stderr)
    proc.returncode = returncode
    return proc


class RunTest(unittest.TestCase):
    def test_paced_run_execs_the_resolved_real_gh(self):
        # Korapy's own paced calls never enter the agent-unit shim: the
        # runner resolves the real gh past every wrapper and execs it
        # directly, so no exported variable can exempt a call. (872)
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            gh.run(["issue", "list"], paced=True)
        self.assertEqual(spawn.call_args[0][0], ["/real/gh", "issue", "list"])
        self.assertTrue(spawn.call_args[1].get("env") is None, "the call sets an environment")

    def test_paced_run_without_a_real_gh_is_unavailable(self):
        # Falling back to `gh` by name could re-enter the shim itself,
        # so a miss surfaces instead of running.
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch("korapy.github.ghshim.real_gh_path", return_value=None),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["issue", "list"], paced=True)
        self.assertEqual(caught.exception.kind, "unavailable")
        spawn.assert_not_called()

    def test_paced_run_with_a_broken_lookup_is_unavailable(self):
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch("korapy.github.ghshim.real_gh_path", side_effect=OSError("broken PATH")),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["issue", "list"], paced=True)
        self.assertEqual(caught.exception.kind, "unavailable")
        spawn.assert_not_called()

    def test_unpaced_run_uses_path_gh_with_no_env(self):
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch(
                "korapy.github.ghshim.real_gh_path",
                side_effect=AssertionError("unpaced runs resolve nothing"),
            ),
        ):
            gh.run(["issue", "list"])
        self.assertEqual(spawn.call_args[0][0], ["gh", "issue", "list"])
        self.assertTrue(spawn.call_args[1].get("env") is None, "the call sets an environment")

    def test_returns_stdout_on_success(self):
        with mock.patch("subprocess.Popen", return_value=_popen(stdout="hello")):
            self.assertEqual(gh.run(["api", "x"]), "hello")

    def test_failed_run_carries_stdout_on_the_error(self):
        body = '{"data":{"user":null},"errors":[]}'
        with mock.patch("subprocess.Popen", return_value=_popen(1, stdout=body, stderr="boom")):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["api", "graphql"])
        self.assertEqual(caught.exception.output, body)

    def test_missing_scope_is_classified(self):
        err = "error: your authentication token is missing required scopes [read:project]"
        with mock.patch("subprocess.Popen", return_value=_popen(1, stderr=err)):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["api", "x"])
        self.assertEqual(caught.exception.kind, "scope")

    def test_network_failure_is_classified(self):
        err = "dial tcp: lookup api.github.com: connection refused"
        with mock.patch("subprocess.Popen", return_value=_popen(1, stderr=err)):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["api", "x"])
        self.assertEqual(caught.exception.kind, "unavailable")

    def test_other_failure_is_classified(self):
        with mock.patch("subprocess.Popen", return_value=_popen(1, stderr="boom")):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["api", "x"])
        self.assertEqual(caught.exception.kind, "other")

    def test_rate_limit_is_classified_unavailable(self):
        err = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
        with mock.patch("subprocess.Popen", return_value=_popen(1, stderr=err)):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["api", "x"])
        self.assertEqual(caught.exception.kind, "unavailable")

    def test_secondary_rate_limit_is_classified_unavailable(self):
        err = "You have exceeded a secondary rate limit (abuse detection)."
        with mock.patch("subprocess.Popen", return_value=_popen(1, stderr=err)):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["api", "x"])
        self.assertEqual(caught.exception.kind, "unavailable")

    def test_stalled_gh_raises_unavailable(self):
        stalled = mock.Mock()
        stalled.pid = 123456789
        stalled.communicate.side_effect = subprocess.TimeoutExpired("gh", 30)
        with mock.patch("subprocess.Popen", return_value=stalled):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["api", "graphql"], timeout=0.05)
        self.assertEqual(caught.exception.kind, "unavailable")

    def test_default_timeout_bounds_stalls(self):
        stalled = mock.Mock()
        stalled.pid = 123456789
        stalled.communicate.side_effect = subprocess.TimeoutExpired("gh", 30)
        ticks = iter([100.0, 100.0 + gh.GH_TIMEOUT_S + 1.0])
        with (
            mock.patch("subprocess.Popen", return_value=stalled),
            mock.patch.object(gh.time, "monotonic", side_effect=lambda: next(ticks, 200.0)),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run(["api", "x"])
        self.assertEqual(caught.exception.kind, "unavailable")


class RunPastShimTest(unittest.TestCase):
    def test_auth_token_runs_the_resolved_real_gh(self):
        # `auth token` is refused for every shim role, so korapy's own
        # token fetch must run past the shim; the paced runner's `-i`
        # headers would corrupt this non-`api` answer. (872)
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="tok\n")) as spawn,
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
            mock.patch.object(
                gh, "run", side_effect=AssertionError("token fetch resolves nothing by name")
            ),
        ):
            self.assertEqual(gh.run_past_shim(["auth", "token"]), "tok\n")
        self.assertEqual(spawn.call_args[0][0], ["/real/gh", "auth", "token"])
        self.assertTrue(spawn.call_args[1].get("env") is None, "the call sets an environment")

    def test_without_a_real_gh_is_unavailable(self):
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch("korapy.github.ghshim.real_gh_path", return_value=None),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run_past_shim(["auth", "token"])
        self.assertEqual(caught.exception.kind, "unavailable")
        spawn.assert_not_called()

    def test_with_a_broken_lookup_is_unavailable(self):
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch("korapy.github.ghshim.real_gh_path", side_effect=OSError("broken PATH")),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run_past_shim(["auth", "token"])
        self.assertEqual(caught.exception.kind, "unavailable")
        spawn.assert_not_called()

    def test_failed_fetch_is_classified(self):
        with (
            mock.patch("subprocess.Popen", return_value=_popen(1, stderr="boom")),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run_past_shim(["auth", "token"])
        self.assertEqual(caught.exception.kind, "other")

    def _record_count(self):
        try:
            with open(ghshim.log_path(), encoding="utf-8") as handle:
                return sum(1 for line in handle.read().splitlines() if line.strip())
        except FileNotFoundError:
            return 0

    def _new_records(self, before):
        path = ghshim.log_path()
        self.assertTrue(os.path.exists(path), "expected the shared call log to exist")
        with open(path, encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
        return [json.loads(line) for line in lines[before:]]

    def test_auth_token_logs_one_unpaced_line(self):
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="tok\n")),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            self.assertEqual(gh.run_past_shim(["auth", "token"]), "tok\n")
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertEqual(rec["argv"], ["auth", "token"])
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        self.assertFalse(rec["paced"])

    def test_failed_fetch_logs_one_unpaced_line(self):
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", return_value=_popen(1, stderr="boom")),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            with self.assertRaises(gh.GhError):
                gh.run_past_shim(["auth", "token"])
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        self.assertFalse(rec["paced"])

    def test_rate_limited_fetch_marks_throttled(self):
        before = self._record_count()
        with (
            mock.patch(
                "subprocess.Popen",
                return_value=_popen(1, stderr="API rate limit exceeded for user ID 1."),
            ),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            with self.assertRaises(gh.GhError):
                gh.run_past_shim(["auth", "token"])
        (rec,) = self._new_records(before)
        self.assertNotEqual(rec["exit"], 0)
        self.assertTrue(rec["throttled"])
        self.assertFalse(rec["paced"])

    def test_without_a_real_gh_logs_one_unpaced_line(self):
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch("korapy.github.ghshim.real_gh_path", return_value=None),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run_past_shim(["auth", "token"])
        self.assertEqual(caught.exception.kind, "unavailable")
        spawn.assert_not_called()
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        self.assertFalse(rec["paced"])

    def test_broken_lookup_logs_one_unpaced_line(self):
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch("korapy.github.ghshim.real_gh_path", side_effect=OSError("broken PATH")),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run_past_shim(["auth", "token"])
        self.assertEqual(caught.exception.kind, "unavailable")
        spawn.assert_not_called()
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        self.assertFalse(rec["paced"])

    def test_resolution_crash_logs_one_unpaced_line(self):
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="x")) as spawn,
            mock.patch.object(gh, "_real_gh", side_effect=RuntimeError("boom")),
        ):
            with self.assertRaises(RuntimeError):
                gh.run_past_shim(["auth", "token"])
        spawn.assert_not_called()
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        self.assertFalse(rec["paced"])

    def test_stalled_fetch_logs_one_unpaced_line(self):
        stalled = mock.Mock()
        stalled.communicate.side_effect = subprocess.TimeoutExpired("gh", 30)
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", return_value=stalled),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            with self.assertRaises(gh.GhError) as caught:
                gh.run_past_shim(["auth", "token"], timeout=0.05)
        self.assertEqual(caught.exception.kind, "unavailable")
        (rec,) = self._new_records(before)
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        self.assertFalse(rec["paced"])

    def test_spawn_failure_logs_one_unpaced_line(self):
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", side_effect=OSError("boom")),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            with self.assertRaises(OSError):
                gh.run_past_shim(["auth", "token"])
        (rec,) = self._new_records(before)
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        self.assertFalse(rec["paced"])

    def test_leading_globals_shape_the_line(self):
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="ok")),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            self.assertEqual(gh.run_past_shim(["--repo", "acme/app", "auth", "status"]), "ok")
        (rec,) = self._new_records(before)
        self.assertEqual(rec["shape"], "auth status")
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["paced"])

    def test_custom_caller_tags_the_line(self):
        before = self._record_count()
        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout="tok\n")),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            self.assertEqual(gh.run_past_shim(["auth", "token"], caller="loop"), "tok\n")
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "loop")
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["paced"])


class RateLimitKindTest(unittest.TestCase):
    def test_rest_primary_is_rest(self):
        self.assertEqual(
            gh.rate_limit_kind("gh: API rate limit exceeded for user ID 1. (HTTP 403)"), "rest"
        )

    def test_graphql_keyword_is_graphql(self):
        self.assertEqual(gh.rate_limit_kind("GraphQL: API rate limit exceeded"), "graphql")

    def test_graphql_error_type_is_graphql(self):
        payload = json.dumps(
            {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}
        )
        self.assertEqual(gh.rate_limit_kind(payload), "graphql")

    def test_bare_rate_limited_type_is_graphql(self):
        self.assertEqual(gh.rate_limit_kind('{"type":"RATE_LIMITED"}'), "graphql")

    def test_secondary_is_secondary(self):
        self.assertEqual(
            gh.rate_limit_kind("You have exceeded a secondary rate limit."), "secondary"
        )
        self.assertEqual(gh.rate_limit_kind("abuse detection mechanism, retry later"), "secondary")

    def test_secondary_wins_over_graphql_wording(self):
        self.assertEqual(gh.rate_limit_kind("abuse detection: GraphQL rate limit"), "secondary")

    def test_markers_inside_repo_names_do_not_set_bucket(self):
        # Single-token bucket markers match standing alone only:
        # a repo name carrying one must not move the hold off REST.
        err = "gh: API rate limit exceeded for repository acme/graphql-tool (HTTP 403)"
        self.assertEqual(gh.rate_limit_kind(err), "rest")

    def test_other_text_is_none(self):
        self.assertIsNone(gh.rate_limit_kind("HTTP 502: Bad Gateway"))
        self.assertIsNone(gh.rate_limit_kind(""))
        self.assertIsNone(gh.rate_limit_kind(None))


class ClassifyTest(unittest.TestCase):
    """classify_error reads the diagnosis, never the repo name."""

    def test_scope_repo_404_is_other(self):
        err = "gh: Could not resolve to a repository with the name 'acme/scope-tool' (HTTP 404)"
        self.assertEqual(gh.classify_error(err), "other")

    def test_timeout_repo_404_is_other(self):
        err = "gh: repo owner/timeout-helper not found (HTTP 404)"
        self.assertEqual(gh.classify_error(err), "other")

    def test_issue_number_matching_a_status_code_is_other(self):
        self.assertEqual(gh.classify_error("gh: issue #502 not found"), "other")

    def test_status_code_in_repo_url_is_other(self):
        err = "gh: Not Found (https://api.github.com/repos/o/504-gateway) (HTTP 404)"
        self.assertEqual(gh.classify_error(err), "other")

    def test_scope_list_still_needs_scope(self):
        err = "The 'project' field requires one of the following scopes: ['read:project']"
        self.assertEqual(gh.classify_error(err), "scope")

    def test_insufficient_still_needs_scope(self):
        self.assertEqual(
            gh.classify_error("gh: insufficient scopes to execute this query"), "scope"
        )

    def test_go_timeout_diagnosis_is_unavailable(self):
        self.assertEqual(
            gh.classify_error(
                "Post https://api.github.com/graphql: "
                "Client.Timeout exceeded while awaiting headers"
            ),
            "unavailable",
        )

    def test_http_503_is_unavailable(self):
        self.assertEqual(
            gh.classify_error("gh: HTTP 503 Service Unavailable (https://api.github.com/graphql)"),
            "unavailable",
        )

    def test_marker_as_repo_owner_is_other(self):
        err = "gh: Could not resolve to a repository with the name 'scope/timeout-tool' (HTTP 404)"
        self.assertEqual(gh.classify_error(err), "other")


class GraphqlTest(unittest.TestCase):
    def setUp(self):
        # Each test gets its own pacer file; the real one is machine-shared
        # and a stray cooldown written here would stall the next caller.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pacer = gh.GraphqlPacer(
            os.path.join(tmp.name, "graphql-pacing.json"), sleep=lambda seconds: None
        )
        patcher = mock.patch.object(gh, "_pacer", return_value=pacer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_rate_limited_type_without_rate_words_is_unavailable(self):
        payload = json.dumps(
            {
                "data": None,
                "errors": [
                    {
                        "type": "RATE_LIMITED",
                        "message": "Something went wrong with acme-timeout-helper",
                    }
                ],
            }
        )
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)):
            with self.assertRaises(gh.GhError) as caught:
                gh.graphql("{x}")
        self.assertEqual(caught.exception.kind, "unavailable")

    def test_marker_repo_in_graphql_message_is_other(self):
        payload = json.dumps(
            {
                "data": None,
                "errors": [
                    {
                        "type": "NOT_FOUND",
                        "message": "Could not resolve to a repository 'o/scope-tool'",
                    }
                ],
            }
        )
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)):
            with self.assertRaises(gh.GhError) as caught:
                gh.graphql("{x}")
        self.assertEqual(caught.exception.kind, "other")

    def test_unwraps_the_data_key(self):
        payload = json.dumps({"data": {"user": {"login": "acme"}}})
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)):
            self.assertEqual(gh.graphql("{x}"), {"user": {"login": "acme"}})

    def test_graphql_errors_raise(self):
        payload = json.dumps({"data": None, "errors": [{"message": "bad field"}]})
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)):
            with self.assertRaises(gh.GhError):
                gh.graphql("{x}")

    def test_graphql_rate_limited_payload_is_unavailable(self):
        payload = json.dumps(
            {
                "data": None,
                "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}],
            }
        )
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)):
            with self.assertRaises(gh.GhError) as caught:
                gh.graphql("{x}")
        self.assertEqual(caught.exception.kind, "unavailable")

    def test_int_variables_use_capital_f(self):
        payload = json.dumps({"data": {}})
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)) as run:
            gh.graphql("query($n:Int!){x}", n=7, owner="acme")
        args = run.call_args[0][0]
        self.assertIn("-F", args)
        self.assertIn("n=7", args)
        self.assertIn("owner=acme", args)

    def test_bool_variables_use_json_lowercase(self):
        payload = json.dumps({"data": {}})
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)) as run:
            gh.graphql("query($enabled:Boolean!){x}", enabled=True)
        args = run.call_args[0][0]
        self.assertIn("-F", args)
        self.assertIn("enabled=true", args)

    def test_list_of_scalars_uses_bracket_syntax(self):
        payload = json.dumps({"data": {}})
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)) as run:
            gh.graphql("query($ids:[ID!]!){x}", ids=["a", "b"])
        args = run.call_args[0][0]
        self.assertIn("ids[]=a", args)
        self.assertIn("ids[]=b", args)

    def test_list_of_dicts_groups_bracketed_subkeys(self):
        payload = json.dumps({"data": {}})
        options = [
            {"name": "Urgent", "color": "GRAY"},
            {"name": "High", "color": "BLUE"},
        ]
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)) as run:
            gh.graphql("query($o:[X!]){x}", o=options)
        args = run.call_args[0][0]
        flags = [entry for entry in args if entry.startswith("o[][")]
        self.assertEqual(
            flags,
            ["o[][name]=Urgent", "o[][color]=GRAY", "o[][name]=High", "o[][color]=BLUE"],
        )

    def test_dict_value_uses_subkey_syntax(self):
        payload = json.dumps({"data": {}})
        with mock.patch("subprocess.Popen", return_value=_popen(stdout=payload)) as run:
            gh.graphql("query($f:X){x}", f={"name": "a"})
        args = run.call_args[0][0]
        self.assertIn("f[name]=a", args)


class NormalizePrBodyTest(unittest.TestCase):
    def test_literal_n_becomes_newline(self):
        self.assertEqual(gh.normalize_pr_body("a\\n\\n- b"), "a\n\n- b")

    def test_real_newlines_unchanged(self):
        body = "a\n\n- b\n- c"
        self.assertEqual(gh.normalize_pr_body(body), body)

    def test_crlf_escaped(self):
        self.assertEqual(gh.normalize_pr_body("a\\r\\nB"), "a\nB")

    def test_empty_and_no_escape(self):
        self.assertEqual(gh.normalize_pr_body(""), "")
        self.assertEqual(gh.normalize_pr_body("no escapes"), "no escapes")

    def test_contains_literal_escapes(self):
        self.assertTrue(gh.contains_literal_escapes("a\\n b"))
        self.assertTrue(gh.contains_literal_escapes("a\\r b"))
        self.assertFalse(gh.contains_literal_escapes("a\n b"))
        self.assertFalse(gh.contains_literal_escapes(""))

    def test_contains_literal_escapes_reads_through_the_neutral_home(self):
        self.assertFalse(gh.contains_literal_escapes("~~~\nliteral \\n stays in the fence\n~~~\n"))
        self.assertFalse(gh.contains_literal_escapes("Run ``a\\n b`` today.\n"))

    def test_a_multi_paragraph_body(self):
        literal = "Split per #9 option B.\\n\\n- a is now x\\n- b is y"
        expected = "Split per #9 option B.\n\n- a is now x\n- b is y"
        self.assertEqual(gh.normalize_pr_body(literal), expected)


class ReviewRecordTest(unittest.TestCase):
    def test_full_record_counts(self):
        body = (
            "Fix the ladder.\n\n## Review\n"
            "- Reviewer: reviewer@host\n"
            "- Question: does the parser agree with takeoff?\n"
            "- Findings:\n"
            "  - [high] fence handling missed - fixed in gh.py\n"
            "  - [low] typo - fixed\n"
        )
        self.assertTrue(gh.has_review_record(body))

    def test_no_findings_counts(self):
        self.assertTrue(gh.has_review_record("Fix.\n\n## Review\n\nNo findings\n"))

    def test_missing_section_is_none(self):
        body = "Fix.\n\n- bullet one\n"
        self.assertIsNone(gh.extract_review_section(body))
        self.assertFalse(gh.has_review_record(body))

    def test_empty_and_blank_sections_do_not_count(self):
        self.assertFalse(gh.has_review_record("Fix.\n\n## Review\n"))
        self.assertFalse(gh.has_review_record("Fix.\n\n## Review\n   \n"))
        self.assertEqual(gh.extract_review_section("Fix.\n\n## Review\n"), "")

    def test_section_ends_at_next_heading(self):
        body = "Fix.\n\n## Review\n\nNo findings\n\n## Notes\nlate addition\n"
        self.assertEqual((gh.extract_review_section(body) or "").strip(), "No findings")
        self.assertTrue(gh.has_review_record(body))

    def test_heading_levels_and_case(self):
        self.assertTrue(gh.has_review_record("Fix.\n\n### review\n\nNo findings\n"))
        self.assertTrue(gh.has_review_record("Fix.\n\n# REVIEW\n\nNo findings\n"))

    def test_heading_without_space_does_not_count(self):
        body = "Fix.\n\n##Review\n\nNo findings\n"
        self.assertIsNone(gh.extract_review_section(body))
        self.assertFalse(gh.has_review_record(body))

    def test_fenced_heading_is_ignored(self):
        body = "Fix.\n\n```\n## Review\n\nNo findings\n```\n"
        self.assertIsNone(gh.extract_review_section(body))
        self.assertFalse(gh.has_review_record(body))

    def test_tilde_fenced_heading_is_ignored(self):
        body = "Fix.\n\n~~~\n## Review\n\nNo findings\n~~~\n"
        self.assertIsNone(gh.extract_review_section(body))
        self.assertFalse(gh.has_review_record(body))

    def test_empty_body_has_no_record(self):
        self.assertIsNone(gh.extract_review_section(""))
        self.assertFalse(gh.has_review_record(""))


class BodyTextOutsideCodeTest(unittest.TestCase):
    def test_fenced_blocks_are_dropped(self):
        body = "Keep this.\n\n```\nDrop this.\n```\n\nAnd this.\n"
        text = gh.body_text_outside_code(body)
        self.assertIn("Keep this.", text)
        self.assertIn("And this.", text)
        self.assertNotIn("Drop this.", text)

    def test_inline_code_spans_are_stripped(self):
        text = gh.body_text_outside_code("Run `Closes #79` to link.\n")
        self.assertNotIn("Closes #79", text)
        self.assertIn("Run  to link.", text)

    def test_old_name_still_works_inside_gh(self):
        self.assertIs(gh._body_text_outside_code, gh.body_text_outside_code)


class ClosingRefsTest(unittest.TestCase):
    def test_numbers_from_closing_references(self):
        pr = {"closingIssuesReferences": [{"number": 119}, {"number": 120}]}
        self.assertEqual(gh.closing_issue_numbers(pr), [119, 120])

    def test_empty_missing_and_null_yield_no_numbers(self):
        self.assertEqual(gh.closing_issue_numbers({"closingIssuesReferences": []}), [])
        self.assertEqual(gh.closing_issue_numbers({}), [])
        self.assertEqual(gh.closing_issue_numbers({"closingIssuesReferences": None}), [])

    def test_skips_entries_without_an_integer_number(self):
        pr = {
            "closingIssuesReferences": [
                {"number": 119},
                {"nope": 1},
                "x",
                {"number": "abc"},
                {"number": True},
            ]
        }
        self.assertEqual(gh.closing_issue_numbers(pr), [119])

    def test_title_only_mention_is_not_a_closing_reference(self):
        # A (#N) title suffix or bare #N mention fills no field: only the
        # references list counts, so a body mention alone yields nothing.
        self.assertEqual(gh.closing_issue_numbers({"body": "feat thing (#119)"}), [])


class RefsTest(unittest.TestCase):
    def test_refs_keyword_numbers(self):
        self.assertEqual(gh.refs_issue_numbers("Refs #119"), [119])

    def test_list_after_one_keyword(self):
        self.assertEqual(gh.refs_issue_numbers("Refs #12, #13 and #14"), [12, 13, 14])

    def test_keyword_is_case_insensitive(self):
        self.assertEqual(gh.refs_issue_numbers("refs #7"), [7])

    def test_closes_keyword_is_not_a_refs_link(self):
        self.assertEqual(gh.refs_issue_numbers("Closes #1"), [])

    def test_fenced_refs_do_not_link(self):
        self.assertEqual(gh.refs_issue_numbers("```\nRefs #5\n```\n"), [])

    def test_tilde_fenced_refs_do_not_link(self):
        self.assertEqual(gh.refs_issue_numbers("~~~\nRefs #5\n~~~\n"), [])

    def test_backtick_line_does_not_close_tilde_fence(self):
        body = "~~~\n```\nRefs #5\n~~~\nRefs #6\n"
        self.assertEqual(gh.refs_issue_numbers(body), [6])

    def test_shorter_run_does_not_close_longer_tilde_fence(self):
        body = "~~~~\n~~~\nRefs #5\n~~~~\nRefs #6\n"
        self.assertEqual(gh.refs_issue_numbers(body), [6])

    def test_backtick_fence_not_closed_by_tildes(self):
        body = "```\nRefs #5\n~~~\nRefs #6\n```\nRefs #7\n"
        self.assertEqual(gh.refs_issue_numbers(body), [7])

    def test_longer_fence_closes_only_on_bare_run(self):
        body = "````\n```\nRefs #5\n```python\nRefs #7\n````\nRefs #6\n"
        self.assertEqual(gh.refs_issue_numbers(body), [6])

    def test_inline_code_refs_do_not_link(self):
        self.assertEqual(gh.refs_issue_numbers("Write `Refs #5` for a partial win."), [])

    def test_double_backtick_refs_do_not_link(self):
        self.assertEqual(gh.refs_issue_numbers("Write ``Refs #5`` for a partial win."), [])
        self.assertEqual(gh.refs_issue_numbers("``x`` then Refs #5"), [5])

    def test_linked_refs_are_closes_then_refs_deduplicated(self):
        pr = {"closes": [("acme/app", 1)], "refs": [("acme/app", 1), ("acme/app", 2)]}
        self.assertEqual(gh.linked_issue_refs(pr), [("acme/app", 1), ("acme/app", 2)])


class BodyClosesTest(unittest.TestCase):
    def test_close_keywords_count(self):
        for word in (
            "Close",
            "Closes",
            "Closed",
            "Fix",
            "Fixes",
            "Fixed",
            "Resolve",
            "Resolves",
            "Resolved",
        ):
            with self.subTest(word=word):
                self.assertEqual(gh.closes_issue_numbers_from_body(f"{word} #379"), [379])

    def test_keyword_is_case_insensitive(self):
        self.assertEqual(gh.closes_issue_numbers_from_body("closes #377"), [377])

    def test_list_after_one_keyword(self):
        self.assertEqual(gh.closes_issue_numbers_from_body("Closes #377, #379"), [377, 379])
        self.assertEqual(gh.closes_issue_numbers_from_body("Fixes #12, #13 and #14"), [12, 13, 14])

    def test_refs_keyword_is_not_a_close(self):
        self.assertEqual(gh.closes_issue_numbers_from_body("Refs #1"), [])

    def test_bare_mention_is_not_a_close(self):
        self.assertEqual(gh.closes_issue_numbers_from_body("see #379"), [])
        self.assertEqual(gh.closes_issue_numbers_from_body(""), [])

    def test_fenced_and_inline_closes_do_not_link(self):
        self.assertEqual(gh.closes_issue_numbers_from_body("```\nCloses #5\n```\n"), [])
        self.assertEqual(gh.closes_issue_numbers_from_body("Write `Closes #5` instead."), [])

    def test_branch_ticket_matrix(self):
        # docs/377-x with Closes #379 fails;
        # Closes #377 and Closes #377, #379 pass; empty set stays advisory.
        def ci_fails(branch, body):
            expected = gh.branch_issue_number(branch)
            linked = gh.body_linked_issue_numbers(body)
            return bool(linked) and expected is not None and expected not in linked

        self.assertTrue(ci_fails("docs/377-x", "Closes #379"))
        self.assertFalse(ci_fails("docs/377-x", "Closes #377"))
        self.assertFalse(ci_fails("docs/377-x", "Closes #377, #379"))
        self.assertFalse(ci_fails("docs/377-x", "no ticket here"))

    def test_body_linked_merges_closes_and_refs(self):
        self.assertEqual(gh.body_linked_issue_numbers("Closes #379\n\nRefs #377"), [379, 377])
        self.assertEqual(gh.body_linked_issue_numbers("Refs #377"), [377])


class CrossRepoRefsTest(unittest.TestCase):
    def test_refs_bare_resolves_to_default(self):
        self.assertEqual(gh.refs_issue_refs("Refs #119", "acme/app"), [("acme/app", 119)])

    def test_refs_bare_without_default_stays_unqualified(self):
        self.assertEqual(gh.refs_issue_refs("Refs #119"), [(None, 119)])

    def test_refs_qualified_and_mixed_list(self):
        self.assertEqual(
            gh.refs_issue_refs("Refs #12, acme/lib#13 and #14", "acme/app"),
            [("acme/app", 12), ("acme/lib", 13), ("acme/app", 14)],
        )

    def test_refs_keyword_case_insensitive(self):
        self.assertEqual(gh.refs_issue_refs("refs acme/lib#7", "acme/app"), [("acme/lib", 7)])

    def test_refs_same_repo_qualified_dedups_bare(self):
        self.assertEqual(gh.refs_issue_refs("Refs #5, acme/app#5", "acme/app"), [("acme/app", 5)])

    def test_refs_fenced_and_inline_qualified_do_not_link(self):
        self.assertEqual(gh.refs_issue_refs("```\nRefs acme/lib#5\n```\n"), [])
        self.assertEqual(gh.refs_issue_refs("Write `Refs acme/lib#5` down."), [])

    def test_bare_wrappers_ignore_qualified(self):
        self.assertEqual(gh.refs_issue_numbers("Refs acme/lib#13"), [])
        self.assertEqual(gh.refs_issue_numbers("Refs #12, acme/lib#13"), [12])
        self.assertEqual(gh.closes_issue_numbers_from_body("Closes acme/lib#5"), [])

    def test_closes_qualified_and_mixed_list(self):
        self.assertEqual(
            gh.closes_issue_refs_from_body("Fixes acme/lib#5, #6", "acme/app"),
            [("acme/lib", 5), ("acme/app", 6)],
        )

    def test_body_linked_refs_are_closes_then_refs(self):
        self.assertEqual(
            gh.body_linked_issue_refs("Closes acme/lib#5\n\nRefs #5", "acme/app"),
            [("acme/lib", 5), ("acme/app", 5)],
        )

    def test_closing_refs_keep_repository_shapes(self):
        pr = {
            "closingIssuesReferences": [
                {"number": 1, "repository": {"nameWithOwner": "acme/lib"}},
                {"number": "2", "repository": {"name": "app", "owner": {"login": "acme"}}},
                {"number": 3},
                {"number": "abc"},
                "junk",
            ]
        }
        self.assertEqual(
            gh.closing_issue_refs(pr, "acme/app"),
            [("acme/lib", 1), ("acme/app", 2), ("acme/app", 3)],
        )


class BranchIssueNumberTest(unittest.TestCase):
    def test_typed_branch_with_slug(self):
        self.assertEqual(gh.branch_issue_number("feat/119-closes-warning"), 119)
        self.assertEqual(gh.branch_issue_number("fix/42-prose-excluded-builder"), 42)
        self.assertEqual(gh.branch_issue_number("chore/630-review-budget"), 630)

    def test_bare_typed_branch(self):
        self.assertEqual(gh.branch_issue_number("feat/119"), 119)

    def test_non_conforming_branches_yield_none(self):
        self.assertIsNone(gh.branch_issue_number("master"))
        self.assertIsNone(gh.branch_issue_number("fix/tests-diskwatch-stop-flake-113"))
        self.assertIsNone(gh.branch_issue_number("feat/foo"))
        self.assertIsNone(gh.branch_issue_number(""))
        self.assertIsNone(gh.branch_issue_number(None))


class BranchTicketLinkedTest(unittest.TestCase):
    """The branch ticket is linked from its own repo, a sibling with the same
    number, or unqualified; never another repo or another number."""

    SIBLINGS = frozenset({"acme/app-ops", "acme/hal"})

    def test_unqualified_and_same_repo_satisfy(self):
        cases: list[list[tuple[str | None, int]]] = [[(None, 450)], [("acme/lib", 450)]]
        for pairs in cases:
            with self.subTest(pairs=pairs):
                self.assertTrue(gh.branch_ticket_linked(450, pairs, "acme/lib"))

    def test_a_sibling_with_the_same_number_satisfies(self):
        self.assertTrue(
            gh.branch_ticket_linked(450, [("acme/app-ops", 450)], "acme/lib", self.SIBLINGS)
        )

    def test_names_match_case_insensitively(self):
        self.assertTrue(
            gh.branch_ticket_linked(450, [("Acme/HAL", 450)], "acme/lib", self.SIBLINGS)
        )
        self.assertTrue(gh.branch_ticket_linked(450, [("acme/lib", 450)], "ACME/Lib"))

    def test_sibling_entries_match_case_insensitively(self):
        self.assertTrue(gh.branch_ticket_linked(450, [("acme/hal", 450)], "acme/lib", {"Acme/HAL"}))

    def test_only_exact_sibling_names_count(self):
        for repo in ("acme/app-ops-x", "acme/app", "acme/app-op"):
            with self.subTest(repo=repo):
                self.assertFalse(
                    gh.branch_ticket_linked(450, [(repo, 450)], "acme/lib", self.SIBLINGS)
                )

    def test_a_sibling_under_another_owner_counts(self):
        self.assertTrue(
            gh.branch_ticket_linked(450, [("client/app", 450)], "acme/app-ops", {"client/app"})
        )

    def test_an_empty_default_repo_rejects_qualified_pairs(self):
        self.assertFalse(gh.branch_ticket_linked(450, [("acme/hal", 450)], "", self.SIBLINGS))

    def test_with_no_siblings_only_the_own_repo_counts(self):
        self.assertFalse(gh.branch_ticket_linked(450, [("acme/hal", 450)], "acme/lib"))

    def test_different_number_never_satisfies(self):
        self.assertFalse(
            gh.branch_ticket_linked(450, [("acme/hal", 451)], "acme/lib", self.SIBLINGS)
        )

    def test_non_siblings_never_satisfy(self):
        for repo in ("someone/else", "acme/other-repo", "someone/hal"):
            with self.subTest(repo=repo):
                self.assertFalse(
                    gh.branch_ticket_linked(450, [(repo, 450)], "acme/lib", self.SIBLINGS)
                )

    def test_no_default_repo_rejects_qualified_pairs(self):
        self.assertFalse(gh.branch_ticket_linked(450, [("acme/hal", 450)], None, self.SIBLINGS))
        self.assertTrue(gh.branch_ticket_linked(450, [(None, 450)], None))

    def test_no_branch_ticket_is_false(self):
        self.assertFalse(gh.branch_ticket_linked(None, [(None, 450)], "acme/lib"))


class ReadmeNaNoteTest(unittest.TestCase):
    def test_canonical_note_counts(self):
        self.assertTrue(gh.has_readme_na_note("Fix.\n\nREADME: n/a\n"))

    def test_case_and_spacing_variants_count(self):
        self.assertTrue(gh.has_readme_na_note("readme: N/A"))
        self.assertTrue(gh.has_readme_na_note("Readme: na"))
        self.assertTrue(gh.has_readme_na_note("surface only, README:  n/a (internal)"))

    def test_missing_empty_and_bare_na_do_not_count(self):
        self.assertFalse(gh.has_readme_na_note("Fix.\n\nNo findings\n"))
        self.assertFalse(gh.has_readme_na_note(""))
        self.assertFalse(gh.has_readme_na_note("n/a"))
        self.assertFalse(gh.has_readme_na_note("README: updated for the new flag"))

    def test_fenced_note_is_ignored(self):
        body = "Fix.\n\n```\nREADME: n/a\n```\n"
        self.assertFalse(gh.has_readme_na_note(body))

    def test_tilde_fenced_note_is_ignored(self):
        body = "Fix.\n\n~~~\nREADME: n/a\n~~~\n"
        self.assertFalse(gh.has_readme_na_note(body))


class PacerChargeTest(unittest.TestCase):
    def test_charge_deducts_past_the_cap_and_later_callers_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = gh.GraphqlPacer(
                os.path.join(tmp, "pacing.json"), capacity=2.0, max_wait_s=0.0, now=lambda: 1000.0
            )
            pacer.charge(cost=5.0)
            # The debt is floored at -capacity: 2 - 5 becomes -2, not -3.
            with open(os.path.join(tmp, "pacing.json")) as handle:
                self.assertEqual(json.load(handle)["tokens"], -2.0)
            with self.assertRaises(gh.GhError):
                pacer.acquire(cost=1.0)

    def test_take_floors_the_shared_tally_at_minus_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = gh.GraphqlPacer(
                os.path.join(tmp, "pacing.json"), capacity=2.0, max_wait_s=0.0, now=lambda: 1000.0
            )
            # Debt on one resource (floored at -capacity by charge)
            # must not let a take on the other push the shared tally
            # below the floor.
            pacer.charge(cost=4.0)
            pacer.acquire(cost=2.0, resource="core", priority=gh.AGENT_PRIORITY)
            with open(os.path.join(tmp, "pacing.json")) as handle:
                state = json.load(handle)
            self.assertEqual(state["tokens"], -2.0)
            self.assertEqual(state["core_tokens"], 0.0)
            self.assertEqual(state["graphql_tokens"], -2.0)


class PacerKeywordOnlyTest(unittest.TestCase):
    """Cost and resource never bind positionally: one spelling only.

    `acquire(cost, resource, ...)` puts the resource second while the
    take it delegates to puts a different parameter second, so a
    positional second argument would silently change pacing behavior.
    Both spell cost and resource keyword-only; a positional pass
    fails fast instead of pacing the wrong bucket.
    """

    def make_pacer(self, tmp, **kwargs) -> gh.GraphqlPacer:
        return gh.GraphqlPacer(
            os.path.join(tmp, "pacing.json"), now=lambda: 1000.0, sleep=lambda s: None, **kwargs
        )

    def test_acquire_rejects_a_positional_cost_and_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp)
            with self.assertRaises(TypeError):
                pacer.acquire(1.0, "core")  # ty: ignore[too-many-positional-arguments]

    def test_charge_rejects_a_positional_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp)
            with self.assertRaises(TypeError):
                pacer.charge(5.0)  # ty: ignore[missing-argument, too-many-positional-arguments]

    def test_charge_rejects_a_positional_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp)
            with self.assertRaises(TypeError):
                pacer.charge(5.0, "core")  # ty: ignore[missing-argument, too-many-positional-arguments]


class NoteReportedTest(unittest.TestCase):
    def make_pacer(self, tmp, **kwargs):
        return gh.GraphqlPacer(
            os.path.join(tmp, "pacing.json"), now=lambda: 1000.0, sleep=lambda s: None, **kwargs
        )

    def read_state(self, tmp):
        with open(os.path.join(tmp, "pacing.json")) as handle:
            return json.load(handle)

    def test_a_lower_report_drops_only_its_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp)
            pacer.note_reported("core", 2500, 2000.0)
            state = self.read_state(tmp)
            # 2500 of 5000 reported points maps to half the bucket.
            self.assertEqual(state["core_tokens"], gh.GRAPHQL_CAPACITY / 2)
            self.assertEqual(state["graphql_tokens"], gh.GRAPHQL_CAPACITY)
            self.assertEqual(state["cooldown_until"], 0.0)

    def test_a_higher_report_never_raises_a_balance(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp)
            pacer.note_reported("graphql", 2500, 2000.0)
            pacer.note_reported("graphql", 5000, 2000.0)
            self.assertEqual(self.read_state(tmp)["graphql_tokens"], gh.GRAPHQL_CAPACITY / 2)

    def test_zero_remaining_pushes_the_cooldown_to_the_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp)
            pacer.note_reported("core", 0, 1600.0)
            state = self.read_state(tmp)
            self.assertEqual(state["core_tokens"], 0.0)
            self.assertEqual(state["cooldown_until"], 1600.0)
            self.assertEqual(pacer.cooldown_remaining(), 600.0)

    def test_an_old_state_file_without_the_new_keys_paces(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pacing.json")
            with open(path, "w") as handle:
                json.dump(
                    {"tokens": 120.0, "updated": 1000.0, "cooldown_until": 0.0, "backoff_s": 0.0},
                    handle,
                )
            pacer = self.make_pacer(tmp)
            # No corrupt-state backoff: the missing keys read as full.
            pacer.acquire(cost=1.0)
            state = self.read_state(tmp)
            self.assertEqual(state["core_tokens"], gh.GRAPHQL_CAPACITY)
            self.assertEqual(state["graphql_tokens"], gh.GRAPHQL_CAPACITY - 1.0)

    def test_acquire_waits_on_a_drained_resource_balance(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, max_wait_s=0.0)
            pacer.note_reported("core", 0, 1000.0)
            with self.assertRaises(gh.GhError):
                pacer.acquire(cost=1.0, resource="core")
            # The other resource still paces.
            pacer.acquire(cost=1.0, resource="graphql")

    def test_spending_one_resource_leaves_the_other(self):
        # Isolation, not reports: draining REST must not move the
        # GraphQL gate, and draining GraphQL must not move the REST one.
        # Capacities clear the loop reserve, so the loop class drains.
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=40.0, max_wait_s=0.0)
            pacer.acquire(cost=10.0, resource="core")
            with self.assertRaises(gh.GhError):
                pacer.acquire(cost=1.0, resource="core")
            pacer.acquire(cost=1.0, resource="core", priority=gh.AGENT_PRIORITY)
            pacer.acquire(cost=1.0, resource="graphql")
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=40.0, max_wait_s=0.0)
            pacer.acquire(cost=10.0, resource="graphql")
            with self.assertRaises(gh.GhError):
                pacer.acquire(cost=1.0, resource="graphql")
            pacer.acquire(cost=1.0, resource="graphql", priority=gh.AGENT_PRIORITY)
            pacer.acquire(cost=1.0, resource="core")


class HeaderCaptureTest(unittest.TestCase):
    class RecordingPacer:
        def __init__(self):
            self.acquired = []
            self.notes = []
            self.cooldowns = []

        def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
            self.acquired.append(cost)

        def cooldown(self, seconds):
            self.cooldowns.append(seconds)

        def note_reported(self, resource, remaining, reset_epoch):
            self.notes.append((resource, remaining, reset_epoch))

    HEADERS = (
        "HTTP/2 200\r\nx-ratelimit-limit: 5000\r\nx-ratelimit-remaining: 2500\r\n"
        "x-ratelimit-reset: 2000\r\nx-ratelimit-resource: core\r\n\r\n"
    )

    def test_the_subprocess_seam_adds_include_and_notes_the_headers(self):
        notes = []

        class Pacer:
            def note_reported(self, resource, remaining, reset_epoch):
                notes.append((resource, remaining, reset_epoch))

        with (
            mock.patch(
                "subprocess.Popen", return_value=_popen(stdout=self.HEADERS + '{"ok": true}')
            ) as spawn,
            mock.patch.object(gh, "_pacer", return_value=Pacer()),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            out = gh.run(["api", "repos/acme/lib"], paced=True)
        self.assertEqual(out, '{"ok": true}')
        self.assertEqual(spawn.call_args[0][0], ["/real/gh", "api", "-i", "repos/acme/lib"])
        self.assertEqual(notes, [("core", 2500, 2000.0)])
        # An unpaced call asks for no headers and notes nothing.
        with mock.patch("subprocess.Popen", return_value=_popen(stdout="plain")) as spawn:
            self.assertEqual(gh.run(["api", "repos/acme/lib"]), "plain")
        self.assertEqual(spawn.call_args[0][0], ["gh", "api", "repos/acme/lib"])

    def test_paced_run_notes_the_headers_of_an_injected_run(self):
        seen = []

        def run(args, **kwargs):
            seen.append(list(args))
            return self.HEADERS + '{"ok": true}'

        pacer = self.RecordingPacer()
        out = gh.paced_run(["api", "repos/acme/lib"], run=run, pacer=pacer)
        self.assertEqual(out, '{"ok": true}')
        self.assertEqual(seen, [["api", "repos/acme/lib"]])
        self.assertEqual(pacer.notes, [("core", 2500, 2000.0)])

    def test_paced_run_without_headers_returns_the_body_unchanged(self):
        pacer = self.RecordingPacer()
        out = gh.paced_run(["api", "x"], run=lambda args, **kw: "ok", pacer=pacer)
        self.assertEqual(out, "ok")
        self.assertEqual(pacer.notes, [])

    def test_graphql_strips_headers_and_notes_graphql(self):
        def run(args, **kwargs):
            self.assertEqual(args[:2], ["api", "graphql"])
            return self.HEADERS.replace("core", "graphql") + json.dumps({"data": {"x": 1}})

        pacer = self.RecordingPacer()
        self.assertEqual(gh.graphql("{x}", run=run, pacer=pacer), {"x": 1})
        self.assertEqual(pacer.notes, [("graphql", 2500, 2000.0)])

    def test_split_headers_tolerates_a_plain_body(self):
        body, headers = gh.split_rate_limit_headers("plain")
        self.assertEqual((body, headers), ("plain", {}))
        body, headers = gh.split_rate_limit_headers(self.HEADERS + "body")
        self.assertEqual(body, "body")
        self.assertEqual(headers["x-ratelimit-remaining"], "2500")

    def test_an_unknown_resource_falls_back_to_the_default(self):
        headers = (
            "HTTP/2 200\r\nx-ratelimit-limit: 5000\r\nx-ratelimit-remaining: 2500\r\n"
            "x-ratelimit-reset: 2000\r\nx-ratelimit-resource: search\r\n\r\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pacer = gh.GraphqlPacer(os.path.join(tmp, "pacing.json"), now=lambda: 1000.0)
            body = gh._note_rate_limit_headers(pacer, headers + '{"ok": true}', "core")
            self.assertEqual(body, '{"ok": true}')
            with open(os.path.join(tmp, "pacing.json")) as handle:
                state = json.load(handle)
            # A resource the bucket never heard of folds into the
            # default instead of raising out of a successful call.
            self.assertEqual(state["core_tokens"], gh.GRAPHQL_CAPACITY / 2)
            self.assertEqual(state["graphql_tokens"], gh.GRAPHQL_CAPACITY)

    def test_the_subprocess_seam_shares_the_same_unknown_resource_fallback(self):
        headers = (
            "HTTP/2 200\r\nx-ratelimit-limit: 5000\r\nx-ratelimit-remaining: 2500\r\n"
            "x-ratelimit-reset: 2000\r\nx-ratelimit-resource: search\r\n\r\n"
        )
        notes = []

        class Pacer:
            def note_reported(self, resource, remaining, reset_epoch):
                # Like the real pacer: an unknown resource refuses.
                if resource not in ("core", "rest", "graphql"):
                    raise ValueError(f"unknown rate limit resource {resource!r}")
                notes.append((resource, remaining, reset_epoch))

        with (
            mock.patch("subprocess.Popen", return_value=_popen(stdout=headers + '{"ok": true}')),
            mock.patch.object(gh, "_pacer", return_value=Pacer()),
            mock.patch("korapy.github.ghshim.real_gh_path", return_value="/real/gh"),
        ):
            self.assertEqual(gh.run(["api", "repos/acme/lib"], paced=True), '{"ok": true}')
        # One parser serves every paced caller, so the report lands on
        # the default instead of being dropped.
        self.assertEqual(notes, [("core", 2500, 2000.0)])

    def test_note_transport_headers_forwards_a_mapping(self):
        pacer = self.RecordingPacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            gh.note_transport_headers(
                {
                    "X-RateLimit-Remaining": "2500",
                    "X-RateLimit-Reset": "2000",
                    "X-RateLimit-Resource": "graphql",
                },
                "graphql",
            )
        self.assertEqual(pacer.notes, [("graphql", 2500, 2000.0)])

    def test_note_transport_headers_ignores_a_partial_mapping(self):
        pacer = self.RecordingPacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            gh.note_transport_headers({"X-RateLimit-Remaining": "2500"}, "core")
            gh.note_transport_headers({}, "core")
        self.assertEqual(pacer.notes, [])

    def test_note_transport_headers_never_breaks_a_call(self):
        class NoNote:
            pass

        with mock.patch.object(gh, "_pacer", return_value=NoNote()):
            gh.note_transport_headers(
                {"x-ratelimit-remaining": "1", "x-ratelimit-reset": "2"}, "core"
            )
        with mock.patch.object(gh, "_pacer", side_effect=OSError("no bucket")):
            gh.note_transport_headers(
                {"x-ratelimit-remaining": "1", "x-ratelimit-reset": "2"}, "core"
            )

    def test_note_transport_headers_threads_a_pacer(self):
        pacer = self.RecordingPacer()
        gh.note_transport_headers(
            {
                "X-RateLimit-Remaining": "2500",
                "X-RateLimit-Reset": "2000",
                "X-RateLimit-Resource": "graphql",
            },
            "graphql",
            pacer=pacer,
        )
        self.assertEqual(pacer.notes, [("graphql", 2500, 2000.0)])

    def test_note_transport_headers_never_breaks_a_threaded_pacer(self):
        class Exploding:
            def note_reported(self, resource, remaining, reset_epoch):
                raise RuntimeError("no bucket")

        gh.note_transport_headers(
            {"x-ratelimit-remaining": "1", "x-ratelimit-reset": "2"},
            "core",
            pacer=Exploding(),
        )


class DefaultBudgetTest(unittest.TestCase):
    def test_the_retry_bound_resolves_once_per_process(self):
        from korapy.github import retry

        self.addCleanup(gh.reset_default_budget_s)
        gh.reset_default_budget_s()
        with mock.patch.object(retry, "retry_max_wait_s", return_value=77) as resolve:
            self.assertEqual(gh._default_budget_s(), 77)
            self.assertEqual(gh._default_budget_s(), 77)
            self.assertEqual(resolve.call_count, 1)


class DependsOnTest(unittest.TestCase):
    def test_reads_only_depends_on_lines(self):
        body = "See #9 for context.\nDepends on #3 and #4\ndepends on: #3"
        self.assertEqual(gh.depends_on(body), ("#3", "#4"))

    def test_two_depends_on_lines_combine_in_first_seen_order(self):
        body = "Depends on #8\nSome text in between.\nDepends on #5 and #8"
        self.assertEqual(gh.depends_on(body), ("#8", "#5"))

    def test_match_is_case_insensitive(self):
        self.assertEqual(gh.depends_on("DEPENDS ON #5"), ("#5",))

    def test_bare_mentions_outside_depends_on_lines_are_ignored(self):
        self.assertEqual(gh.depends_on("See #9 for context.\nFixes #10"), ())

    def test_empty_and_missing_bodies_read_as_no_dependencies(self):
        self.assertEqual(gh.depends_on(""), ())
        self.assertEqual(gh.depends_on(None), ())

    def test_qualified_refs_on_the_line_are_emitted_as_written(self):
        self.assertEqual(gh.depends_on("Depends on example/demo#3"), ("example/demo#3",))

    def test_single_name_qualified_refs_are_emitted_as_written(self):
        self.assertEqual(
            gh.depends_on("Depends on some-other-repo#1487"), ("some-other-repo#1487",)
        )

    def test_bare_and_qualified_refs_combine_in_first_seen_order(self):
        body = "Depends on #3 and example/demo#5\nDepends on other/repo#7 and #3"
        self.assertEqual(gh.depends_on(body), ("#3", "example/demo#5", "other/repo#7"))

    def test_over_qualified_refs_are_emitted_as_written(self):
        self.assertEqual(gh.depends_on("Depends on a/b/c#5"), ("a/b/c#5",))

    def test_over_qualified_refs_block_as_another_repository(self):
        self.assertEqual(
            gh.depends_blocked_by("acme/app", "Depends on a/b/c#5"),
            ["a/b/c#5"],
        )

    def test_qualified_tail_does_not_double_count_as_a_bare_ref(self):
        self.assertEqual(
            gh.depends_blocked_by("acme/app", "Depends on example/demo#3"),
            ["example/demo#3"],
        )

    def test_depends_blocked_by_qualifies_with_the_tracker_repo(self):
        self.assertEqual(
            gh.depends_blocked_by("acme/app", "Depends on #3 and #4"),
            ["acme/app#3", "acme/app#4"],
        )
        self.assertEqual(gh.depends_blocked_by("acme/app", "no deps here"), [])

    def test_depends_blocked_by_passes_qualified_refs_through(self):
        self.assertEqual(
            gh.depends_blocked_by("acme/app", "Depends on #3 and other/repo#5"),
            ["acme/app#3", "other/repo#5"],
        )


class DriveCallLogTest(unittest.TestCase):
    """The drive's own calls land in the shared call log: one redacted line.

    No subprocess runs: the run seam is injected, and the log lands in
    the suite's hermetic state dir. Every line carries the drive caller
    tag and a shape, and never argument or body text.
    """

    def _new_records(self, before):
        with open(ghshim.log_path(), encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
        return [json.loads(line) for line in lines[before:]]

    def _record_count(self):
        try:
            with open(ghshim.log_path(), encoding="utf-8") as handle:
                return sum(1 for line in handle.read().splitlines() if line.strip())
        except FileNotFoundError:
            return 0

    def test_paced_call_appends_one_redacted_line(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()
        out = gh.paced_run(
            ["api", "repos/acme/lib", "--jq", ".default_branch"],
            run=lambda args, **kw: '{"default_branch": "main"}',
            pacer=pacer,
        )
        self.assertEqual(out, '{"default_branch": "main"}')
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertEqual(rec["shape"], "api <arg>")
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        self.assertNotIn("repos/acme/lib", json.dumps(rec))

    def test_graphql_call_appends_one_line_with_shape(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()

        def run(args, **kwargs):
            self.assertEqual(args[:2], ["api", "graphql"])
            return json.dumps({"data": {"user": {"login": "acme"}}})

        out = gh.graphql(
            "query($login:String!){ user(login:$login){ login } }",
            run=run,
            pacer=pacer,
            login="s3cr3t-login",
        )
        self.assertEqual(out, {"user": {"login": "acme"}})
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertEqual(rec["shape"], "user")
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        line = json.dumps(rec)
        self.assertNotIn("s3cr3t-login", line)
        self.assertNotIn("user(login", line)

    def test_rate_limited_paced_call_marks_throttled(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()

        def run(args, **kwargs):
            raise gh.GhError("unavailable", "API rate limit exceeded for user ID 1.")

        with self.assertRaises(gh.GhError):
            gh.paced_run(["api", "x"], run=run, pacer=pacer)
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertTrue(rec["throttled"])
        self.assertNotEqual(rec["exit"], 0)

    def test_graphql_gh_error_logs_one_unthrottled_line(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()

        def run(args, **kwargs):
            raise gh.GhError("other", "boom")

        with self.assertRaises(gh.GhError):
            gh.graphql("query { viewer { login } }", run=run, pacer=pacer)
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertEqual(rec["shape"], "viewer")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])

    def test_graphql_generic_error_logs_one_unthrottled_line(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()

        def run(args, **kwargs):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            gh.graphql("query { viewer { login } }", run=run, pacer=pacer)
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])

    def test_graphql_errors_payload_rate_limit_logs_throttled(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()
        payload = json.dumps(
            {
                "data": None,
                "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}],
            }
        )

        def run(args, **kwargs):
            return payload

        with self.assertRaises(gh.GhError) as caught:
            gh.graphql("query { viewer { login } }", run=run, pacer=pacer)
        self.assertEqual(caught.exception.kind, "unavailable")
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertTrue(rec["throttled"])

    def test_graphql_errors_payload_logs_unthrottled(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()
        payload = json.dumps({"data": None, "errors": [{"message": "bad field"}]})

        def run(args, **kwargs):
            return payload

        with self.assertRaises(gh.GhError) as caught:
            gh.graphql("query { viewer { login } }", run=run, pacer=pacer)
        self.assertEqual(caught.exception.kind, "other")
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])

    def test_graphql_missing_data_logs_failure(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()

        def run(args, **kwargs):
            return "{}"

        with self.assertRaises(gh.GhError):
            gh.graphql("query { viewer { login } }", run=run, pacer=pacer)
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])

    def test_paced_run_generic_error_logs_one_unthrottled_line(self):
        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()

        def run(args, **kwargs):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            gh.paced_run(["api", "x"], run=run, pacer=pacer)
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "drive")
        self.assertNotEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])

    def test_two_callers_share_one_log(self):
        from korapy import drivehub, trackers

        before = self._record_count()
        pacer = HeaderCaptureTest.RecordingPacer()
        out = drivehub.in_pass_gh_run(
            ["api", "repos/acme/app/merges"],
            run=lambda args, **kwargs: "{}",
            pacer=pacer,
        )
        self.assertEqual(out, "{}")
        labels = trackers._paced_over(lambda args, **kwargs: "{}")
        with mock.patch.object(gh, "_pacer", return_value=HeaderCaptureTest.RecordingPacer()):
            with mock.patch.object(gh, "_default_budget_s", return_value=1800):
                self.assertEqual(labels(["api", "repos/acme/app"]), "{}")
        first, second = self._new_records(before)
        self.assertEqual(first["caller"], "drive-merge")
        self.assertEqual(second["caller"], "drive")
        self.assertEqual((first["exit"], second["exit"]), (0, 0))


class PacerPriorityTest(unittest.TestCase):
    """Two classes in the bucket: the loop stops at the reserve, agents spend it.

    The reserve keeps a share of each resource sub-balance for agent and
    forge-action calls. A loop-class acquire that would dip into it fails
    fast (no nap), so the step stops early; an agent-class acquire spends
    the same points without waiting.
    """

    def make_pacer(self, tmp, **kwargs):
        kwargs.setdefault("now", lambda: 1000.0)
        kwargs.setdefault("sleep", lambda s: None)
        return gh.GraphqlPacer(os.path.join(tmp, "pacing.json"), **kwargs)

    def test_loop_acquire_fails_fast_at_the_reserve_without_sleeping(self):
        sleeps = []
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=40.0, max_wait_s=0.0, sleep=sleeps.append)
            pacer.acquire(cost=10.0, resource="core")
            with self.assertRaises(gh.GhError) as caught:
                pacer.acquire(cost=1.0, resource="core")
            self.assertEqual(caught.exception.kind, "unavailable")
            self.assertIn("loop share exhausted", str(caught.exception))
            self.assertEqual(sleeps, [])

    def test_agent_acquire_spends_the_same_points_without_waiting(self):
        sleeps = []
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=40.0, max_wait_s=0.0, sleep=sleeps.append)
            pacer.acquire(cost=10.0, resource="core")
            pacer.acquire(cost=5.0, resource="core", priority=gh.AGENT_PRIORITY)
            self.assertEqual(sleeps, [])
            with open(os.path.join(tmp, "pacing.json")) as handle:
                self.assertEqual(json.load(handle)["core_tokens"], 25.0)

    def test_loop_acquire_resumes_once_refill_covers_the_reserve(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [1000.0]
            pacer = self.make_pacer(tmp, capacity=40.0, max_wait_s=0.0, now=lambda: now[0])
            pacer.acquire(cost=10.0, resource="core")
            with self.assertRaises(gh.GhError):
                pacer.acquire(cost=1.0, resource="core")
            now[0] += 120.0
            pacer.acquire(cost=1.0, resource="core")

    def test_the_reserve_guards_each_resource_on_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=40.0, max_wait_s=0.0)
            pacer.acquire(cost=10.0, resource="core")
            with self.assertRaises(gh.GhError):
                pacer.acquire(cost=1.0, resource="core")
            pacer.acquire(cost=1.0, resource="graphql")

    def test_paced_calls_default_to_the_loop_class(self):
        seen = []

        class PriorityPacer(HeaderCaptureTest.RecordingPacer):
            def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
                seen.append(priority)
                self.acquired.append(cost)

        pacer = PriorityPacer()
        gh.paced_run(["api", "x"], run=lambda args, **kw: "ok", pacer=pacer)
        self.assertEqual(seen, [gh.LOOP_PRIORITY])

    def test_graphql_priority_reaches_the_bucket(self):
        seen = []

        class PriorityPacer(HeaderCaptureTest.RecordingPacer):
            def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
                seen.append((resource, priority))
                self.acquired.append(cost)

        def run(args, **kwargs):
            return json.dumps({"data": {}})

        pacer = PriorityPacer()
        gh.graphql("query { viewer { login } }", run=run, pacer=pacer)
        self.assertEqual(seen, [("graphql", gh.LOOP_PRIORITY)])
        gh.graphql(
            "query { viewer { login } }",
            run=run,
            pacer=pacer,
            priority=gh.AGENT_PRIORITY,
        )
        self.assertEqual(seen, [("graphql", gh.LOOP_PRIORITY), ("graphql", gh.AGENT_PRIORITY)])
