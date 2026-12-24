"""The paced gh shim: costs, redaction, shapes, the role allow list, the log and passthrough.

No test runs a real `gh`. The in-process tests fake the pacer at
`gh._pacer`; the end-to-end shim tests put stub `gh` executables on a
hermetic PATH and run the wrapper or the shim module in a child interpreter.
"""

import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import korapy
from korapy import cli
from korapy.github import gh, gh_shim, ghshim

#: Directory holding the `korapy` package, for the child interpreter.
SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(korapy.__file__)))


def _kill_quietly(pid):
    """Kill a stray process a test started, if it is still there."""
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _gone(pid, within=10.0):
    """Whether `pid` ends within `within` seconds. A zombie counts as ended."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


def _alive(pid):
    """Whether `pid` is running: not missing, and not a zombie."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            state = handle.read().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except FileNotFoundError:
        return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class FakePacer:
    """Stands in for the machine-wide GraphQL pacer at the gh seam."""

    def __init__(self, error=None):
        self.error = error
        self.acquired = []
        self.resources = []
        self.priorities = []
        self.charged = []
        self.charged_resources = []
        self.cooldowns = []

    def acquire(self, *, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
        if self.error is not None:
            raise self.error
        self.acquired.append(cost)
        self.resources.append(resource)
        self.priorities.append(priority)

    def charge(self, *, cost, resource="graphql", priority=None):
        self.charged.append(cost)
        self.charged_resources.append(resource)

    def cooldown(self, seconds):
        self.cooldowns.append(seconds)


class CostTest(unittest.TestCase):
    def test_reads_cost_one(self):
        self.assertEqual(ghshim.cost_for(["issue", "list"]), 1.0)
        self.assertEqual(ghshim.cost_for(["pr", "view"]), 1.0)
        self.assertEqual(ghshim.cost_for(["search", "repos"]), 1.0)

    def test_writes_cost_five(self):
        self.assertEqual(ghshim.cost_for(["pr", "create"]), 5.0)
        self.assertEqual(ghshim.cost_for(["issue", "close"]), 5.0)

    def test_write_verbs_cost_five(self):
        for verb in (
            "item-add",
            "item-edit",
            "item-delete",
            "item-archive",
            "ready",
            "update-branch",
        ):
            with self.subTest(verb=verb):
                self.assertEqual(ghshim.cost_for(["pr", verb, "12"]), 5.0)

    def test_adjacent_mutative_verbs_cost_five(self):
        for argv in (
            ["variable", "set", "NAME"],
            ["variable", "delete", "NAME"],
            ["release", "delete"],
            ["release", "delete-asset", "v1", "--yes"],
            ["run", "cancel", "12"],
            ["run", "delete", "12"],
            ["run", "rerun", "12"],
            ["workflow", "enable", "ci"],
            ["workflow", "disable", "ci"],
            ["workflow", "run", "ci"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(ghshim.cost_for(argv), 5.0)

    def test_repo_settings_verbs_cost_five(self):
        for argv in (
            ["repo", "archive", "o/r"],
            ["repo", "rename", "o/r", "new"],
            ["repo", "unarchive", "o/r"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(ghshim.cost_for(argv), 5.0)

    def test_leading_globals_do_not_hide_a_write(self):
        for argv in (
            ["--repo", "o/r", "release", "delete-asset", "v1"],
            ["-R", "o/r", "pr", "merge", "12"],
            ["--repo=o/r", "pr", "merge", "12"],
            ["-Ro/r", "pr", "merge", "12"],
            ["--hostname", "example.com", "pr", "merge", "12"],
            ["--repo", "o/r", "-R", "p/q", "pr", "merge", "12"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(ghshim.cost_for(argv), 5.0)

    def test_leading_globals_keep_reads_and_locals(self):
        self.assertEqual(ghshim.cost_for(["--repo", "o/r", "pr", "view", "12"]), 1.0)
        self.assertIsNone(ghshim.cost_for(["--repo", "o/r", "auth", "status"]))
        self.assertEqual(
            ghshim.cost_for(
                ["--repo", "o/r", "api", "graphql", "-f", "query={ viewer { login } }"]
            ),
            gh.GRAPHQL_CALL_COST,
        )

    def test_inline_graphql_costs_match_the_library_split(self):
        self.assertEqual(
            ghshim.cost_for(["api", "graphql", "-f", "query={ viewer { login } }"]),
            gh.GRAPHQL_CALL_COST,
        )
        self.assertEqual(
            ghshim.cost_for(["api", "graphql", "-f", "query=mutation { x }"]),
            gh.GRAPHQL_MUTATION_COST,
        )

    def test_graphql_from_file_or_stdin_costs_the_mutation_rate(self):
        # The query text is unknown, so the higher cost applies.
        self.assertEqual(
            ghshim.cost_for(["api", "graphql", "-F", "query=@q.graphql"]), gh.GRAPHQL_MUTATION_COST
        )
        self.assertEqual(
            ghshim.cost_for(["api", "graphql", "--input", "-"]), gh.GRAPHQL_MUTATION_COST
        )
        self.assertEqual(ghshim.cost_for(["api", "graphql"]), gh.GRAPHQL_MUTATION_COST)

    def test_body_flags_make_a_rest_call_a_write(self):
        for argv in (
            ["api", "repos/x", "-f", "a=b"],
            ["api", "repos/x", "-F", "n=1"],
            ["api", "repos/x", "--field", "a=b"],
            ["api", "repos/x", "--raw-field", "a=b"],
            ["api", "repos/x", "--input", "-"],
            ["api", "repos/x", "-fa=b"],
            ["api", "repos/x", "--field=a=b"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(ghshim.cost_for(argv), 5.0)

    def test_explicit_get_with_fields_is_a_read(self):
        self.assertEqual(ghshim.cost_for(["api", "repos/x", "-X", "GET", "-f", "a=b"]), 1.0)
        self.assertEqual(ghshim.cost_for(["api", "repos/x", "--method=get", "-f", "a=b"]), 1.0)

    def test_method_forms_decide(self):
        self.assertEqual(ghshim.cost_for(["api", "repos/x", "--method=POST"]), 5.0)
        self.assertEqual(ghshim.cost_for(["api", "repos/x", "-XPOST"]), 5.0)
        self.assertEqual(ghshim.cost_for(["api", "repos/x", "-X", "put"]), 5.0)
        self.assertEqual(ghshim.cost_for(["api", "repos/x", "-XGET"]), 1.0)
        self.assertEqual(ghshim.cost_for(["api", "repos/x", "--method", "GET"]), 1.0)

    def test_plain_api_read_costs_one(self):
        self.assertEqual(ghshim.cost_for(["api", "repos/x"]), 1.0)

    def test_flags_before_the_subcommand_do_not_change_the_cost(self):
        # The cost follows the dispatched command, not the raw positions:
        # a flagged write still costs a write, a flagged read a read.
        self.assertEqual(ghshim.cost_for(["pr", "--repo", "o/r", "merge", "12"]), 5.0)
        self.assertEqual(ghshim.cost_for(["--repo", "o/r", "pr", "merge", "12"]), 5.0)
        self.assertEqual(ghshim.cost_for(["pr", "--repo", "o/r", "view", "12"]), 1.0)
        self.assertIsNone(ghshim.cost_for(["auth", "--hostname", "x", "status"]))
        self.assertEqual(ghshim.cost_for(["--repo", "o/r", "api", "repos/x", "-X", "DELETE"]), 5.0)
        self.assertEqual(ghshim.cost_for(["-Ro/r", "api", "repos/x"]), 1.0)
        self.assertEqual(ghshim.cost_for(["-Ro/r", "api", "repos/x", "-X", "DELETE"]), 5.0)

    def test_api_words_strip_exactly_the_leading_globals(self):
        # One resolver for the leading globals, in any mix of spellings.
        api = ["api", "repos/x", "-X", "DELETE"]
        for leading in (
            [],
            ["--repo", "o/r"],
            ["-Ro/r"],
            ["--hostname=example.com", "-R", "o/r"],
            ["-R", "o/r", "-Hexample.com"],
        ):
            with self.subTest(leading=leading):
                words = [*leading, *api]
                self.assertEqual(ghshim._api_words(words, ghshim._command_words(words)), api)
        for words in (["pr", "view", "1"], ["--unknown", "x", "api", "repos/x"], ["-R"], []):
            with self.subTest(words=words):
                self.assertIsNone(ghshim._api_words(words, ghshim._command_words(words)))

    def test_local_commands_are_not_paced(self):
        self.assertIsNone(ghshim.cost_for([]))
        self.assertIsNone(ghshim.cost_for(["--version"]))
        self.assertIsNone(ghshim.cost_for(["auth", "status"]))
        self.assertIsNone(ghshim.cost_for(["config", "get"]))
        # API-backed subcommands of the same entry points are still paced.
        self.assertEqual(ghshim.cost_for(["auth", "login"]), 1.0)
        self.assertEqual(ghshim.cost_for(["extension", "install"]), 5.0)


class ResourceForTest(unittest.TestCase):
    def test_graphql_argv_spends_graphql(self):
        self.assertEqual(
            ghshim.resource_for(["api", "graphql", "-f", "query={ viewer { login } }"]), "graphql"
        )
        self.assertEqual(ghshim.resource_for(["api", "graphql"]), "graphql")

    def test_graphql_behind_a_global_still_spends_graphql(self):
        self.assertEqual(ghshim.resource_for(["--repo", "o/r", "api", "graphql"]), "graphql")

    def test_rest_and_other_argv_spends_core(self):
        for argv in (
            ["api", "repos/acme/lib"],
            ["api", "repos/acme/lib", "-X", "PUT", "-f", "a=b"],
            ["pr", "view", "12"],
            ["issue", "list"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(ghshim.resource_for(argv), "core")


class RedactionTest(unittest.TestCase):
    def test_only_two_words_survive(self):
        self.assertEqual(
            ghshim.short_argv(["pr", "create", "--body", "secret-body", "--token", "hunter2"]),
            ["pr", "create"],
        )

    def test_token_in_a_url_path_is_not_logged(self):
        self.assertEqual(ghshim.short_argv(["api", "repos/o/r?access_token=X"]), ["api", "<arg>"])

    def test_token_in_a_query_string_is_not_logged(self):
        self.assertEqual(ghshim.short_argv(["api", "/user?access_token=SECRET"]), ["api", "<arg>"])

    def test_credentials_in_a_clone_url_are_not_logged(self):
        self.assertEqual(
            ghshim.short_argv(["repo", "https://user:TOKEN@example.com/o/r"]),
            ["repo", "<arg>"],
        )

    def test_first_word_is_verbatim_and_plain_second_word_kept(self):
        self.assertEqual(ghshim.short_argv(["pr", "list", "--state", "open"]), ["pr", "list"])

    def test_leading_globals_are_stripped_before_logging(self):
        for argv, want in (
            (["--repo", "o/r", "pr", "merge", "12"], ["pr", "merge"]),
            (["-R", "o/r", "pr", "merge", "12"], ["pr", "merge"]),
            (["--repo=o/r", "pr", "merge", "12"], ["pr", "merge"]),
            (["-Ro/r", "pr", "merge", "12"], ["pr", "merge"]),
            (["--hostname", "example.com", "pr", "view", "12"], ["pr", "view"]),
            (["--repo", "o/r", "auth", "status"], ["auth", "status"]),
            (["--repo", "o/r", "api", "graphql"], ["api", "graphql"]),
            (["--repo", "o/r", "-R", "p/q", "pr", "merge", "12"], ["pr", "merge"]),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(ghshim.short_argv(argv), want)
        self.assertEqual(ghshim.short_argv(["--repo", "o/r"]), [])

    def test_appended_line_carries_no_tokens_or_bodies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gh-calls.jsonl")
            ghshim.append_call(
                path,
                caller="a@h",
                argv=["issue", "create", "--body", "s3cret", "--title", "t"],
                exit_code=0,
                duration_s=0.1,
                throttled=False,
            )
            ghshim.append_call(
                path,
                caller="a@h",
                argv=["api", "/user?access_token=TOKEN123"],
                exit_code=0,
                duration_s=0.1,
                throttled=False,
            )
            with open(path, encoding="utf-8") as handle:
                first, second = [json.loads(line) for line in handle]
            self.assertEqual(first["argv"], ["issue", "create"])
            self.assertNotIn("s3cret", json.dumps(first))
            self.assertEqual(first["caller"], "a@h")
            self.assertEqual(first["exit"], 0)
            self.assertFalse(first["throttled"])
            self.assertEqual(second["argv"], ["api", "<arg>"])
            self.assertNotIn("TOKEN123", json.dumps(second))


class RotationTest(unittest.TestCase):
    def test_log_moves_to_dot_one_past_the_limit(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ghshim, "ROTATE_BYTES", 10):
            path = os.path.join(tmp, "gh-calls.jsonl")
            ghshim.append_call(
                path, caller="a", argv=["pr", "list"], exit_code=0, duration_s=0.1, throttled=False
            )
            ghshim.append_call(
                path, caller="b", argv=["pr", "view"], exit_code=0, duration_s=0.1, throttled=False
            )
            with open(path + ".1", encoding="utf-8") as handle:
                self.assertEqual(json.loads(handle.readline())["caller"], "a")
            with open(path, encoding="utf-8") as handle:
                lines = handle.readlines()
            self.assertEqual([json.loads(line)["caller"] for line in lines], ["b"])


class ShapeTest(unittest.TestCase):
    def _gql(self, query, *extra):
        return ["api", "graphql", "-f", "query=" + query, *extra]

    def test_board_page_is_user(self):
        self.assertEqual(
            ghshim.shape_for(
                self._gql(
                    "query($o:String!){ user(login:$o){ projectV2(number:1){"
                    " items(first:100){ nodes { id } } } } }"
                )
            ),
            "user",
        )

    def test_item_query_names_both_roots_sorted(self):
        self.assertEqual(
            ghshim.shape_for(
                self._gql(
                    "query($o:String!){ user(login:$o){ id }"
                    " repository(owner:$o,name:$r){ issue(number:1){ id } } }"
                )
            ),
            "repository+user",
        )

    def test_mutation_carries_its_field(self):
        self.assertEqual(
            ghshim.shape_for(
                self._gql(
                    "mutation($p:ID!){ addProjectV2ItemById(input:{projectId:$p}){ item { id } } }"
                )
            ),
            "mutation:addProjectV2ItemById",
        )

    def test_non_graphql_and_missing_query_are_none(self):
        self.assertIsNone(ghshim.shape_for(["pr", "list"]))
        self.assertIsNone(ghshim.shape_for(["api", "graphql"]))
        self.assertIsNone(ghshim.shape_for(["api", "graphql", "-f", "owner=x"]))

    def test_strings_and_comments_do_not_pollute_roots(self):
        self.assertEqual(
            ghshim.shape_for(
                self._gql('query { user(login:"weird { brace") { id } } # trailing { comment')
            ),
            "user",
        )

    def test_raw_field_and_attached_forms(self):
        argv = ["api", "graphql", "--raw-field", "query={ node(id:$i){ id } }"]
        self.assertEqual(ghshim.shape_for(argv), "node")
        argv = ["api", "graphql", "-fquery={ node(id:$i){ id } }"]
        self.assertEqual(ghshim.shape_for(argv), "node")

    def test_graphql_behind_a_leading_global_keeps_its_shape(self):
        for argv in (
            ["--repo", "o/r", "api", "graphql", "-f", "query={ viewer { login } }"],
            ["-Ro/r", "api", "graphql", "-f", "query={ viewer { login } }"],
            ["--repo=o/r", "api", "graphql", "-f", "query={ viewer { login } }"],
            ["--hostname", "example.com", "api", "graphql", "-f", "query={ viewer { login } }"],
            ["--repo", "o/r", "-R", "p/q", "api", "graphql", "-f", "query={ viewer { login } }"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(ghshim.shape_for(argv), "viewer")

    def test_appended_line_carries_shape_but_no_query_text(self):
        query = "query($o:String!){ user(login:$o){ projectV2(number:1) { id } } }"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gh-calls.jsonl")
            ghshim.append_call(
                path,
                caller="a@h",
                argv=self._gql(query, "-F", "owner=x"),
                exit_code=0,
                duration_s=0.1,
                throttled=False,
            )
            with open(path, encoding="utf-8") as handle:
                rec = json.loads(handle.read())
            self.assertEqual(rec["shape"], "user")
            self.assertNotIn("projectV2(number:1)", json.dumps(rec))

    def test_summarize_splits_shapes_and_marks_legacy_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gh-calls.jsonl")
            base = 1_700_000_000.0
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "ts": base + 1,
                            "caller": "a@h",
                            "argv": ["api", "graphql"],
                            "shape": "user",
                            "exit": 0,
                            "duration_s": 0.2,
                            "throttled": False,
                        }
                    )
                    + "\n"
                )
                handle.write(
                    json.dumps(
                        {
                            "ts": base + 2,
                            "caller": "a@h",
                            "argv": ["api", "graphql"],
                            "exit": 0,
                            "duration_s": 0.2,
                            "throttled": False,
                        }
                    )
                    + "\n"
                )
                handle.write(
                    json.dumps(
                        {
                            "ts": base + 3,
                            "caller": "a@h",
                            "argv": ["pr", "list"],
                            "exit": 0,
                            "duration_s": 0.2,
                            "throttled": False,
                        }
                    )
                    + "\n"
                )
            summary = ghshim.summarize(path)
            self.assertEqual(summary["by_shape"], {"user": 1, "unknown": 1})
            self.assertIn("shape user 1", ghshim.render(summary))

    def test_alias_never_leaks_into_shape(self):
        self.assertEqual(
            ghshim.shape_for(self._gql("query($o:String!){ me: user(login:$o){ id } }")),
            "user",
        )

    def test_named_fragment_spread_is_not_a_shape(self):
        # The spread name is caller-chosen; resolving the fragment body is
        # out of scope, so the token stays absent (unknown in the summary)
        # rather than wrong.
        self.assertIsNone(
            ghshim.shape_for(
                self._gql("query { ...Board } fragment Board on Query { user(login:$o){ id } }")
            )
        )

    def test_leading_comment_keeps_mutation_prefix(self):
        self.assertEqual(
            ghshim.shape_for(
                self._gql(
                    "# board write\nmutation($p:ID!){"
                    " addProjectV2ItemById(input:{projectId:$p})"
                    "{ item { id } } }"
                )
            ),
            "mutation:addProjectV2ItemById",
        )

    def test_summarize_defaults_to_the_live_log(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}),
        ):
            ghshim.append_call(
                caller="a@h",
                argv=self._gql("query{ user{ id } }"),
                exit_code=0,
                duration_s=0.1,
                throttled=False,
            )
            summary = ghshim.summarize()
            self.assertEqual(summary["calls"], 1)
            self.assertEqual(summary["by_shape"], {"user": 1})


class PayloadTest(unittest.TestCase):
    """Rate limits are read from parsed JSON error payloads, never free text."""

    def _cooldown_after(self, stdout, code):
        pacer = FakePacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            hit = ghshim.pace_after_payload(stdout, code)
        return hit, pacer.cooldowns

    def test_successful_answer_mentioning_a_rate_limit_sets_nothing(self):
        hit, cooldowns = self._cooldown_after('{"data": {"note": "rate limit policy"}}', 0)
        self.assertFalse(hit)
        self.assertEqual(cooldowns, [])

    def test_failed_call_with_a_json_rate_limit_message_cools_down(self):
        hit, cooldowns = self._cooldown_after('{"message": "API rate limit exceeded for user"}', 1)
        self.assertTrue(hit)
        self.assertEqual(cooldowns, [gh.GRAPHQL_COOLDOWN_S])

    def test_failed_call_with_a_rate_limited_error_item_cools_down(self):
        body = json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]})
        hit, _ = self._cooldown_after(body, 1)
        self.assertTrue(hit)

    def test_structured_rate_limit_on_exit_zero_still_cools_down(self):
        body = json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]})
        hit, cooldowns = self._cooldown_after(body, 0)
        self.assertTrue(hit)
        self.assertEqual(cooldowns, [gh.GRAPHQL_COOLDOWN_S])

    def test_plain_message_on_exit_zero_sets_nothing(self):
        hit, cooldowns = self._cooldown_after('{"message": "API rate limit exceeded"}', 0)
        self.assertFalse(hit)
        self.assertEqual(cooldowns, [])

    def test_non_json_or_unrelated_payload_sets_nothing(self):
        self.assertFalse(self._cooldown_after("rate limit exceeded", 1)[0])
        self.assertFalse(self._cooldown_after('{"message": "Not Found"}', 1)[0])
        self.assertFalse(self._cooldown_after('["rate limit"]', 1)[0])


class PacingCapTest(unittest.TestCase):
    """The pacer's cap path charges the call and reports it as capped."""

    def test_before_charges_the_cost_without_a_cap(self):
        pacer = FakePacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            _, capped = ghshim.pace_before(cost=3.0)
        self.assertFalse(capped)
        self.assertEqual(pacer.acquired, [3.0])
        self.assertEqual(pacer.charged, [])

    def test_before_rejects_positional_cost_and_resource(self):
        # The pacer seam spells cost and resource keyword-only, so a
        # positional pass fails fast instead of pacing the wrong bucket.
        with self.assertRaises(TypeError):
            ghshim.pace_before(3.0, "core")  # ty: ignore[missing-argument, too-many-positional-arguments]

    def test_before_caps_and_still_charges_the_cost(self):
        pacer = FakePacer(error=gh.GhError("unavailable", "x"))
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            waited, capped = ghshim.pace_before(cost=5.0)
        self.assertTrue(capped)
        self.assertEqual(pacer.charged, [5.0])
        self.assertGreaterEqual(waited, 0.0)

    def test_before_attributes_each_call_to_its_resource(self):
        # Shimmed REST traffic must spend the core sub-balance, never
        # GraphQL headroom (docs/19 section 5).
        for argv, want in (
            (["api", "repos/acme/lib"], "core"),
            (["pr", "view", "12"], "core"),
            (["api", "graphql", "-f", "query={ viewer { login } }"], "graphql"),
        ):
            with self.subTest(argv=argv):
                pacer = FakePacer()
                with mock.patch.object(gh, "_pacer", return_value=pacer):
                    _, capped = ghshim.pace_before(cost=3.0, resource=ghshim.resource_for(argv))
                self.assertFalse(capped)
                self.assertEqual(pacer.resources, [want])

    def test_cap_path_charges_the_same_resource(self):
        pacer = FakePacer(error=gh.GhError("unavailable", "x"))
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            _, capped = ghshim.pace_before(cost=5.0, resource="core")
        self.assertTrue(capped)
        self.assertEqual(pacer.charged_resources, ["core"])

    def test_agent_calls_acquire_the_reserved_share(self):
        # Agent traffic draws the agent class, so it spends the reserve
        # the loop-class loop reads stop at.
        pacer = FakePacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            _, capped = ghshim.pace_before(cost=3.0)
        self.assertFalse(capped)
        self.assertEqual(pacer.priorities, [gh.AGENT_PRIORITY])

    def test_capped_call_stays_capped_when_the_charge_cannot_be_written(self):
        # The state dir is a regular file, so acquire and charge both fail.
        # The call is still capped, not unthrottled.
        with tempfile.TemporaryDirectory() as tmp:
            block = os.path.join(tmp, "blocked")
            with open(block, "w", encoding="utf-8") as handle:
                handle.write("not a dir\n")
            pacer = gh.GraphqlPacer(os.path.join(block, "pacing.json"))
            with mock.patch.object(gh, "_pacer", return_value=pacer):
                _, capped = ghshim.pace_before(cost=5.0)
        self.assertTrue(capped)

    def test_after_cools_down_on_a_secondary_limit(self):
        pacer = FakePacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            self.assertTrue(
                ghshim.pace_after(
                    "HTTP 403: You have exceeded a secondary rate limit. Please wait a few minutes."
                )
            )
        self.assertEqual(pacer.cooldowns, [gh.GRAPHQL_COOLDOWN_S])

    def test_after_ignores_clean_stderr(self):
        pacer = FakePacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            self.assertFalse(ghshim.pace_after(""))
            self.assertFalse(ghshim.pace_after("Created the pull request"))
        self.assertEqual(pacer.cooldowns, [])


class CallerTest(unittest.TestCase):
    def test_agent_id_names_the_caller(self):
        self.assertEqual(ghshim.caller_name({"KORAPY_AGENT_ID": " agent-1 "}), "agent-1")

    def test_missing_agent_id_is_unknown(self):
        self.assertEqual(ghshim.caller_name({}), "unknown")


class ParseSinceTest(unittest.TestCase):
    def test_units(self):
        now = 1_000_000.0
        self.assertEqual(ghshim.parse_since("1h", now=now), now - 3600.0)
        self.assertEqual(ghshim.parse_since("30m", now=now), now - 1800.0)
        self.assertEqual(ghshim.parse_since("7d", now=now), now - 604800.0)
        self.assertEqual(ghshim.parse_since("45", now=now), now - 45.0)
        self.assertIsNone(ghshim.parse_since(None))
        self.assertIsNone(ghshim.parse_since(""))

    def test_rejects_garbage(self):
        for bad in ("yesterday", "1y", "--since", "h"):
            with self.assertRaises(ValueError, msg=bad):
                ghshim.parse_since(bad)


class SummarizeTest(unittest.TestCase):
    def _write(self, path, recs):
        with open(path, "a", encoding="utf-8") as handle:
            for rec in recs:
                handle.write(json.dumps(rec) + "\n")
            handle.write("not json\n")

    def test_per_caller_per_minute_and_throttled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gh-calls.jsonl")
            base = 1_700_000_000.0
            self._write(
                path,
                [
                    {
                        "ts": base + 1,
                        "caller": "a@h",
                        "argv": ["pr", "list"],
                        "exit": 0,
                        "duration_s": 0.2,
                        "throttled": False,
                    },
                    {
                        "ts": base + 2,
                        "caller": "a@h",
                        "argv": ["pr", "list"],
                        "exit": 0,
                        "duration_s": 0.2,
                        "throttled": True,
                    },
                    {
                        "ts": base + 61,
                        "caller": "b@h",
                        "argv": ["api", "graphql"],
                        "exit": 1,
                        "duration_s": 1.0,
                        "throttled": False,
                    },
                ],
            )
            summary = ghshim.summarize(path)
            # The corrupt tail line is skipped, not fatal.
            self.assertEqual(summary["calls"], 3)
            self.assertEqual(summary["throttled"], 1)
            self.assertEqual(summary["by_caller"], {"a@h": 2, "b@h": 1})
            self.assertEqual(sum(r["calls"] for r in summary["by_minute"]), 3)
            text = ghshim.render(summary)
            self.assertIn("3 calls, 1 throttled", text)
            self.assertIn("a@h 2", text)

    def test_since_filters_old_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gh-calls.jsonl")
            now = time.time()
            self._write(
                path,
                [
                    {
                        "ts": now - 7200,
                        "caller": "a@h",
                        "argv": ["x"],
                        "exit": 0,
                        "duration_s": 0.1,
                        "throttled": False,
                    },
                    {
                        "ts": now - 60,
                        "caller": "a@h",
                        "argv": ["x"],
                        "exit": 0,
                        "duration_s": 0.1,
                        "throttled": False,
                    },
                ],
            )
            summary = ghshim.summarize(path, since=ghshim.parse_since("1h", now=now))
            self.assertEqual(summary["calls"], 1)

    def test_missing_log_summarizes_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = ghshim.summarize(os.path.join(tmp, "missing.jsonl"))
            self.assertEqual(
                summary,
                {
                    "calls": 0,
                    "throttled": 0,
                    "since": None,
                    "by_minute": [],
                    "by_caller": {},
                    "by_shape": {},
                    "by_caller_shape": {},
                },
            )


class LogPathTest(unittest.TestCase):
    def test_log_lives_in_the_state_dir(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}),
        ):
            self.assertEqual(ghshim.log_path(), os.path.join(tmp, "gh-calls.jsonl"))
        self.assertEqual(
            ghshim.log_path(os.path.join("x", "y")), os.path.join("x", "y", "gh-calls.jsonl")
        )


class FindOnPathTest(unittest.TestCase):
    """The shim finds the real gh without finding itself or another wrapper."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.shimdir = os.path.join(self.root, "shim")
        self.bindir = os.path.join(self.root, "bin")
        os.makedirs(self.shimdir)
        os.makedirs(self.bindir)
        self._fake(self.shimdir)
        self._fake(self.bindir)

    def _fake(self, directory, body="#!/bin/sh\nexit 0\n"):
        path = os.path.join(directory, "gh")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def test_skips_the_shim_directory(self):
        found = ghshim.find_on_path(
            "gh", self.shimdir, path=f"{self.shimdir}{os.pathsep}{self.bindir}"
        )
        self.assertEqual(found, os.path.join(self.bindir, "gh"))

    def test_skips_a_symlink_to_the_shim_directory(self):
        alias = os.path.join(self.root, "alias")
        os.symlink(self.shimdir, alias)
        found = ghshim.find_on_path("gh", self.shimdir, path=f"{alias}{os.pathsep}{self.bindir}")
        self.assertEqual(found, os.path.join(self.bindir, "gh"))

    def test_skips_a_non_executable_candidate(self):
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        with open(os.path.join(plain, "gh"), "w", encoding="utf-8") as handle:
            handle.write("not run\n")
        found = ghshim.find_on_path(
            "gh", self.shimdir, path=f"{self.shimdir}{os.pathsep}{plain}{os.pathsep}{self.bindir}"
        )
        self.assertEqual(found, os.path.join(self.bindir, "gh"))

    def test_skips_another_korapy_wrapper_in_a_second_shim_dir(self):
        other = os.path.join(self.root, "other")
        ghshim.install_shim(other, state=self.root)
        found = ghshim.find_on_path("gh", self.shimdir, path=f"{other}{os.pathsep}{self.bindir}")
        self.assertEqual(found, os.path.join(self.bindir, "gh"))

    def test_none_when_only_the_shim_is_on_path(self):
        self.assertIsNone(ghshim.find_on_path("gh", self.shimdir, path=self.shimdir))


class RealGhPathTest(unittest.TestCase):
    """Korapy's own runner resolves the real gh past every wrapper. (872)"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.shimdir = os.path.join(self.root, "shim")
        self.bindir = os.path.join(self.root, "bin")
        os.makedirs(self.shimdir)
        os.makedirs(self.bindir)
        install = ghshim.install_shim(self.shimdir, state=self.root)
        self.assertTrue(install.startswith(self.shimdir))
        real = os.path.join(self.bindir, "gh")
        with open(real, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(real, os.stat(real).st_mode | stat.S_IXUSR)

    def _env(self, extra=""):
        path = (
            os.pathsep.join([self.shimdir, extra, self.bindir])
            if extra
            else (os.pathsep.join([self.shimdir, self.bindir]))
        )
        return {ghshim.SHIM_DIR_ENV: self.shimdir, "PATH": path}

    def test_resolves_the_real_gh_past_the_wrapper(self):
        self.assertEqual(ghshim.real_gh_path(self._env()), os.path.join(self.bindir, "gh"))

    def test_skips_a_second_wrapper_directory(self):
        other = os.path.join(self.root, "other")
        ghshim.install_shim(other, state=self.root)
        self.assertEqual(ghshim.real_gh_path(self._env(other)), os.path.join(self.bindir, "gh"))

    def test_none_when_only_wrappers_are_on_path(self):
        env = {ghshim.SHIM_DIR_ENV: self.shimdir, "PATH": self.shimdir}
        self.assertIsNone(ghshim.real_gh_path(env))


class ShimScriptTest(unittest.TestCase):
    """The installed wrapper runs the shim, which passes everything through, paced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shimdir = os.path.join(self.tmp.name, "shim")
        self.bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bindir)
        self.wrapper = ghshim.install_shim(self.shimdir, state=self.tmp.name)
        self.env = dict(
            os.environ,
            PATH=os.pathsep.join([self.shimdir, self.bindir]),
            PYTHONPATH=SRC_DIR,
            KORAPY_STATE=self.tmp.name,
            KORAPY_AGENT_ID="shim-test@h",
        )
        self.env.pop(ghshim.DEPTH_ENV, None)

    def _stub(self, body):
        path = os.path.join(self.bindir, "gh")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def _shim(self, *argv, env=None):
        return subprocess.run(
            [self.wrapper] + list(argv),
            capture_output=True,
            env=self.env if env is None else env,
            timeout=120,
        )

    def _log(self):
        with open(os.path.join(self.tmp.name, "gh-calls.jsonl"), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def _cooldown(self):
        # Read the tmp state dir the shim subprocess just wrote through an
        # explicit pacer on that path. The default factory stays out of
        # in-process tests: the board-fields guard tripwire forbids it,
        # so a forgotten fake fails the run instead of reaching the file.
        return gh.GraphqlPacer(
            os.path.join(self.tmp.name, "graphql-pacing.json")
        ).cooldown_remaining()

    def test_stdout_stderr_and_exit_pass_through(self):
        self._stub('#!/bin/sh\necho "out-$1-$2"\necho "err-$1" >&2\nexit 3\n')
        proc = self._shim("pr", "view", "12", "--body", "top-secret", "--token", "hunter2")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(proc.stdout, b"out-pr-view\n")
        self.assertEqual(proc.stderr, b"err-pr\n")
        (rec,) = self._log()
        self.assertEqual(rec["argv"], ["pr", "view"])
        self.assertEqual(rec["caller"], "shim-test@h")
        self.assertEqual(rec["exit"], 3)
        self.assertFalse(rec["throttled"])
        self.assertNotIn("top-secret", json.dumps(rec))
        self.assertNotIn("hunter2", json.dumps(rec))

    def test_secondary_limit_on_stderr_cools_down_the_shared_pacer(self):
        self._stub(
            "#!/bin/sh\necho 'HTTP 403: You have exceeded a "
            "secondary rate limit. Please wait a few minutes.' >&2\n"
            "exit 1\n"
        )
        proc = self._shim("pr", "list")
        self.assertEqual(proc.returncode, 1)
        (rec,) = self._log()
        self.assertTrue(rec["throttled"])
        self.assertGreater(self._cooldown(), 0.0)

    def test_successful_answer_mentioning_a_rate_limit_sets_no_cooldown(self):
        self._stub('#!/bin/sh\necho \'{"data": {"note": "rate limit policy"}}\'\nexit 0\n')
        proc = self._shim("api", "graphql", "-f", "query={ viewer { login } }")
        self.assertEqual(proc.returncode, 0)
        (rec,) = self._log()
        self.assertFalse(rec["throttled"])
        self.assertEqual(self._cooldown(), 0.0)

    def test_failing_rest_call_with_a_json_rate_limit_body_cools_down(self):
        self._stub('#!/bin/sh\necho \'{"message": "API rate limit exceeded for user"}\'\nexit 1\n')
        proc = self._shim("api", "repos/x")
        self.assertEqual(proc.returncode, 1)
        (rec,) = self._log()
        self.assertTrue(rec["throttled"])
        self.assertGreater(self._cooldown(), 0.0)

    def test_local_commands_skip_the_bucket_but_still_log(self):
        self._stub("#!/bin/sh\necho ok\nexit 0\n")
        proc = self._shim("auth", "status")
        self.assertEqual(proc.returncode, 0)
        (rec,) = self._log()
        self.assertEqual(rec["argv"], ["auth", "status"])
        # No bucket file: the pacer was never opened for a local command.
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "graphql-pacing.json")))
        self.assertEqual(self._cooldown(), 0.0)

    def test_signal_death_is_not_remapped_to_an_exit_code(self):
        self._stub("#!/bin/sh\nkill -TERM $$\n")
        proc = self._shim("pr", "list")
        self.assertEqual(proc.returncode, -15)

    def test_broken_pacing_still_runs_gh(self):
        # Real failure, not a mock: the state dir is a regular file, so
        # every bucket operation fails inside the child. The call must
        # still run, with output and exit code intact and no traceback.
        self._stub("#!/bin/sh\necho ok\necho oops >&2\nexit 7\n")
        block = os.path.join(self.tmp.name, "blocked")
        with open(block, "w", encoding="utf-8") as handle:
            handle.write("not a dir\n")
        env = dict(self.env, KORAPY_STATE=block)
        proc = self._shim("pr", "list", env=env)
        self.assertEqual(proc.returncode, 7)
        self.assertEqual(proc.stdout, b"ok\n")
        self.assertEqual(proc.stderr, b"oops\n")

    def test_shim_call_always_charges_and_cools_down(self):
        # Every call the shim sees is paced: no exported variable can
        # skip the bucket charge or the cooldown. The stale marker
        # export (which old runners set) is inert. (872)
        self._stub(
            "#!/bin/sh\necho 'HTTP 403: You have exceeded a "
            "secondary rate limit. Please wait a few minutes.' >&2\n"
            "exit 1\n"
        )
        env = dict(self.env, **{"KORAPY_GH_PACED": "1"})
        proc = self._shim("pr", "list", env=env)
        self.assertEqual(proc.returncode, 1)
        (rec,) = self._log()
        self.assertFalse(rec["paced"])
        self.assertTrue(rec["throttled"])
        self.assertGreater(self._cooldown(), 0.0)

    def test_missing_caller_is_logged_as_unknown(self):
        self._stub("#!/bin/sh\nexit 0\n")
        env = {key: value for key, value in self.env.items() if key != "KORAPY_AGENT_ID"}
        proc = self._shim("pr", "list", env=env)
        self.assertEqual(proc.returncode, 0)
        (rec,) = self._log()
        self.assertEqual(rec["caller"], "unknown")

    def test_no_real_gh_reads_as_127(self):
        empty = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty)
        env = dict(self.env, PATH=os.pathsep.join([self.shimdir, empty]))
        proc = self._shim("pr", "list", env=env)
        self.assertEqual(proc.returncode, 127)

    def test_two_shim_directories_do_not_loop(self):
        other = os.path.join(self.tmp.name, "other")
        other_wrapper = ghshim.install_shim(other, state=self.tmp.name)
        self._stub("#!/bin/sh\necho reached-real-gh\nexit 0\n")
        env = dict(self.env, PATH=os.pathsep.join([self.shimdir, other, self.bindir]))
        proc = subprocess.run(
            [self.wrapper, "pr", "list"], capture_output=True, env=env, timeout=120
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"reached-real-gh\n")
        self.assertTrue(other_wrapper.startswith(other))

    def test_a_shim_at_max_depth_refuses_to_run(self):
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        env = dict(self.env, **{ghshim.DEPTH_ENV: str(ghshim.MAX_DEPTH)})
        proc = self._shim("pr", "list", env=env)
        self.assertEqual(proc.returncode, 4)
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"refusing", proc.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "gh-calls.jsonl")))

    def test_a_non_numeric_depth_is_a_usage_error(self):
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        env = dict(self.env, **{ghshim.DEPTH_ENV: "deep"})
        proc = self._shim("pr", "list", env=env)
        self.assertEqual(proc.returncode, 4)
        self.assertNotIn(b"ran", proc.stdout)

    def test_nested_runs_below_max_depth_pass_through_paced_and_logged(self):
        self._stub('#!/bin/sh\necho "depth=$KORAPY_GH_SHIM_DEPTH"\nexit 0\n')
        for depth in range(ghshim.MAX_DEPTH):
            with self.subTest(depth=depth):
                env = dict(self.env, **{ghshim.DEPTH_ENV: str(depth)})
                proc = self._shim("pr", "list", env=env)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, f"depth={depth + 1}\n".encode())
        # Every nested call was logged like a top-level one.
        self.assertEqual(len(self._log()), ghshim.MAX_DEPTH)

    def test_real_gh_runs_one_level_deeper(self):
        self._stub('#!/bin/sh\necho "depth=$KORAPY_GH_SHIM_DEPTH"\nexit 0\n')
        proc = self._shim("pr", "list")
        self.assertEqual(proc.stdout, b"depth=1\n")

    def test_output_streams_before_the_child_exits(self):
        # A line printed before a pause reaches the caller while gh still runs.
        sleep_bin = shutil.which("sleep")
        self.assertIsNotNone(sleep_bin)
        self._stub(f"#!/bin/sh\necho first\n{sleep_bin} 3\necho second\n")
        proc = subprocess.Popen([self.wrapper, "pr", "list"], stdout=subprocess.PIPE, env=self.env)
        stdout = proc.stdout
        assert stdout is not None
        self.addCleanup(stdout.close)
        self.addCleanup(proc.kill)
        self.assertEqual(stdout.readline(), b"first\n")
        self.assertIsNone(proc.poll(), "the shim exited before the child printed its second line")
        self.assertEqual(stdout.read(), b"second\n")
        self.assertEqual(proc.wait(timeout=60), 0)

    def test_wrapper_exports_the_install_time_state_dir(self):
        self._stub("#!/bin/sh\nexit 0\n")
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        env = dict(self.env, KORAPY_STATE=elsewhere)
        proc = self._shim("pr", "list", env=env)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(self._log()), 1)
        self.assertFalse(os.path.exists(elsewhere))

    def test_install_writes_an_executable_wrapper_with_marker_and_state(self):
        self.assertEqual(self.wrapper, os.path.join(self.shimdir, "gh"))
        self.assertTrue(os.access(self.wrapper, os.X_OK))
        with open(self.wrapper, encoding="utf-8") as handle:
            body = handle.read()
        self.assertTrue(body.startswith("#!/bin/sh\n"))
        self.assertIn(ghshim.WRAPPER_MARKER, body)
        self.assertIn("-m korapy.github.gh_shim", body)
        self.assertIn(os.path.realpath(self.tmp.name), body)

    def test_a_grandchild_holding_stdout_does_not_hang_the_shim(self):
        # The leader exits at once, but a backgrounded sleep inherits stdout
        # and keeps the pipe open. The shim must return without waiting for it,
        # and the sleep must be gone afterwards.
        sleep_bin = shutil.which("sleep")
        self.assertIsNotNone(sleep_bin)
        pidfile = os.path.join(self.tmp.name, "grandchild.pid")
        self._stub(f"#!/bin/sh\n{sleep_bin} 60 &\necho $! > {pidfile}\necho started\nexit 0\n")
        started = time.monotonic()
        proc = self._shim("pr", "list")
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"started\n")
        with open(pidfile, encoding="utf-8") as handle:
            grandchild = int(handle.read().strip())
        self.addCleanup(_kill_quietly, grandchild)
        self.assertTrue(_gone(grandchild), "the backgrounded sleep survived the shim")

    def test_concurrent_calls_log_every_line_and_keep_the_pacer_valid(self):
        self._stub("#!/bin/sh\necho ok\nexit 0\n")
        count = 8
        procs = [
            subprocess.Popen(
                [self.wrapper, "pr", "list"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env,
            )
            for _ in range(count)
        ]
        for proc in procs:
            out, _ = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(out, b"ok\n")
        self.assertEqual(len(self._log()), count)
        with open(os.path.join(self.tmp.name, "graphql-pacing.json"), encoding="utf-8") as handle:
            json.load(handle)


class PumpTest(unittest.TestCase):
    """Output is forwarded whole, and only a bounded tail is kept for the checks."""

    def test_forwards_everything_and_keeps_only_the_last_tail(self):
        data = b"a" * 1000 + b"END"
        read_fd, write_fd = os.pipe()
        with mock.patch.object(ghshim, "TAIL_BYTES", 100), mock.patch.object(gh_shim, "_CHUNK", 64):
            sink = io.BytesIO()
            tail = bytearray()

            def feed():
                with os.fdopen(write_fd, "wb") as writer:
                    writer.write(data)

            writer = threading.Thread(target=feed)
            writer.start()
            with os.fdopen(read_fd, "rb") as reader:
                gh_shim._pump(reader, sink, tail)
            writer.join()
        self.assertEqual(sink.getvalue(), data)
        self.assertEqual(len(tail), 100)
        self.assertTrue(bytes(tail).endswith(b"END"))


class TimeoutTest(unittest.TestCase):
    """A gh that runs past the timeout is stopped and the shim exits 124."""

    def test_a_stuck_gh_is_stopped_and_the_shim_exits_124(self):
        with tempfile.TemporaryDirectory() as tmp:
            shimdir = os.path.join(tmp, "shim")
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            sleep_bin = shutil.which("sleep")
            self.assertIsNotNone(sleep_bin)
            stub = os.path.join(bindir, "gh")
            with open(stub, "w", encoding="utf-8") as handle:
                handle.write(f"#!/bin/sh\nexec {sleep_bin} 60\n")
            os.chmod(stub, os.stat(stub).st_mode | stat.S_IXUSR)
            wrapper = ghshim.install_shim(shimdir, state=tmp)
            env = {
                "PATH": os.pathsep.join([shimdir, bindir]),
                "KORAPY_STATE": tmp,
                "KORAPY_GH_SHIM_DIR": shimdir,
                "KORAPY_AGENT_ID": "timeout-test",
            }
            self.assertTrue(os.path.isfile(wrapper))
            err = io.TextIOWrapper(io.BytesIO())
            out = io.TextIOWrapper(io.BytesIO())
            # An explicit pacer on the tmp path the default factory would
            # resolve (KORAPY_STATE is tmp here): the board-fields guard
            # tripwire forbids the default factory in-process, and the
            # cleared env would leave a reach unattributed.
            pacer = gh.GraphqlPacer(os.path.join(tmp, "graphql-pacing.json"))
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(gh, "_pacer", return_value=pacer),
                mock.patch.object(ghshim, "TIMEOUT_S", 0.5),
                mock.patch.object(gh, "_KILL_AFTER_S", 2.0),
                mock.patch("sys.stderr", err),
                mock.patch("sys.stdout", out),
            ):
                code = gh_shim.main(["pr", "list"])
            self.assertEqual(code, ghshim.TIMED_OUT_EXIT)
            err.flush()
            self.assertIn(b"timed out", err.buffer.getvalue())
            with open(os.path.join(tmp, "gh-calls.jsonl"), encoding="utf-8") as handle:
                (rec,) = [json.loads(line) for line in handle]
            self.assertEqual(rec["exit"], ghshim.TIMED_OUT_EXIT)


class GhCallsCommandTest(unittest.TestCase):
    def _state(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"KORAPY_STATE": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        return tmp.name

    def test_text_summary(self):
        self._state()
        ghshim.append_call(
            caller="a@h", argv=["pr", "list"], exit_code=0, duration_s=0.2, throttled=False
        )
        ghshim.append_call(
            caller="b@h", argv=["pr", "create"], exit_code=1, duration_s=0.4, throttled=True
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["gh-calls"])
        self.assertEqual(code, 0)
        self.assertIn("2 calls, 1 throttled", out.getvalue())
        self.assertIn("a@h 1", out.getvalue())

    def test_json_summary(self):
        self._state()
        ghshim.append_call(
            caller="a@h", argv=["pr", "list"], exit_code=0, duration_s=0.2, throttled=False
        )
        ghshim.append_call(
            caller="b@h", argv=["pr", "create"], exit_code=1, duration_s=0.4, throttled=True
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["gh-calls", "--json"])
        record = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(record["calls"], 2)
        self.assertEqual(record["by_caller"], {"a@h": 1, "b@h": 1})

    def test_by_shape_lists_shapes_without_minute_rows(self):
        self._state()
        board = "query($o:String!){ user(login:$o){ projectV2(number:1){ items(first:100){ nodes { id } } } } }"
        item = "query($i:ID!){ node(id:$i){ id } }"
        ghshim.append_call(
            caller="a@h",
            argv=["api", "graphql", "-f", f"query={board}"],
            exit_code=0,
            duration_s=0.2,
            throttled=False,
        )
        ghshim.append_call(
            caller="a@h",
            argv=["api", "graphql", "-f", f"query={board}"],
            exit_code=0,
            duration_s=0.2,
            throttled=False,
        )
        ghshim.append_call(
            caller="b@h",
            argv=["api", "graphql", "-f", f"query={item}"],
            exit_code=0,
            duration_s=0.2,
            throttled=False,
        )
        ghshim.append_call(
            caller="b@h", argv=["pr", "view", "12"], exit_code=0, duration_s=0.2, throttled=False
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["gh-calls", "--by-shape"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("4 calls, 0 throttled", text)
        self.assertIn("shape user 2", text)
        self.assertIn("shape node 1", text)
        # Per-minute rows stay in the default view, not here.
        self.assertNotIn("a@h 2", text)
        self.assertNotIn("b@h 2", text)

    def test_by_shape_reports_drive_calls_separately_from_agent_calls(self):
        self._state()
        board = "query($o:String!){ user(login:$o){ projectV2(number:1){ items(first:100){ nodes { id } } } } }"
        ghshim.append_call(
            caller="drive",
            argv=["api", "graphql", "-f", f"query={board}"],
            exit_code=0,
            duration_s=0.2,
            throttled=False,
        )
        ghshim.append_call(
            caller="drive",
            argv=["pr", "list"],
            exit_code=0,
            duration_s=0.1,
            throttled=False,
            shape="pr list",
        )
        ghshim.append_call(
            caller="a@h",
            argv=["api", "graphql", "-f", f"query={board}"],
            exit_code=0,
            duration_s=0.2,
            throttled=False,
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["gh-calls", "--by-shape"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("3 calls, 0 throttled", text)
        self.assertIn("shape user 2", text)
        self.assertIn("caller drive shape user 1", text)
        self.assertIn("caller drive shape pr list 1", text)
        self.assertIn("caller a@h shape user 1", text)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["gh-calls", "--json"])
        self.assertEqual(code, 0)
        record = json.loads(out.getvalue())
        self.assertEqual(
            record["by_caller_shape"],
            {"a@h": {"user": 1}, "drive": {"pr list": 1, "user": 1}},
        )

    def test_since_filters_the_summary(self):
        self._state()
        ghshim.append_call(
            caller="a@h", argv=["pr", "list"], exit_code=0, duration_s=0.2, throttled=False
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["gh-calls", "--since", "1h"])
        self.assertEqual(code, 0)
        self.assertIn("1 calls, 0 throttled", out.getvalue())

    def test_bad_since_is_a_usage_error(self):
        self._state()
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            code = cli.main(["gh-calls", "--since", "yesterday"])
        self.assertEqual(code, 4)
        self.assertIn("bad --since", err.getvalue())


class RoleOfTest(unittest.TestCase):
    """The shim reads the agent role from the session's role file.

    Fail-closed: no session pointer (with or without an agent id)
    reads as the worker role, so unsetting variables never escapes
    the list. A session without a readable known role reads as the
    worker role too, so every caller lands under the allow list.
    """

    def _env(self, root, role="worker", write=True):
        session = os.path.join(root, "lib-5", "worker-0")
        os.makedirs(session, exist_ok=True)
        if write:
            with open(os.path.join(session, "role"), "w", encoding="utf-8") as handle:
                handle.write(role + "\n")
        return {"KORAPY_SESSION": session}

    def test_no_session_pointer_is_the_worker_role(self):
        # The 872 bypass: unsetting both variables used to read as no
        # role and skip the list. Every unset shape now reads as worker.
        self.assertEqual(ghshim.role_of({}), "worker")
        self.assertEqual(ghshim.role_of({"KORAPY_SESSION": "  "}), "worker")
        self.assertEqual(ghshim.role_of({"KORAPY_AGENT_ID": "  "}), "worker")
        self.assertEqual(ghshim.role_of({"KORAPY_AGENT_ID": "worker-0@h"}), "worker")
        self.assertEqual(
            ghshim.role_of({"KORAPY_AGENT_ID": "worker-0@h", "KORAPY_SESSION": "  "}),
            "worker",
        )

    def test_session_without_a_role_file_is_the_worker_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ghshim.role_of(self._env(tmp, write=False)), "worker")

    def test_recorded_role_is_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            for role in ("worker", "reviewer", "triage", "research", "coordinator"):
                with self.subTest(role=role):
                    self.assertEqual(ghshim.role_of(self._env(tmp, role)), role)

    def test_blank_or_unknown_or_unreadable_role_is_the_worker_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ghshim.role_of(self._env(tmp, "")), "worker")
            self.assertEqual(ghshim.role_of(self._env(tmp, "auditor")), "worker")
            session = os.path.join(tmp, "unreadable", "worker-0")
            os.makedirs(session)
            os.makedirs(os.path.join(session, "role"))
            env = {"KORAPY_SESSION": session}
            self.assertEqual(ghshim.role_of(env), "worker")

    def test_role_file_constant_matches_the_launch_writer(self):
        from korapy import launch, reviewcli

        self.assertEqual(ghshim.ROLE_FILE, launch.ROLE_FILE)
        self.assertEqual(ghshim.SESSION_ENV, launch.SESSION_VAR)
        self.assertEqual(reviewcli.SESSION_ENV, launch.SESSION_VAR)
        self.assertEqual(reviewcli.AGENT_ID_ENV, launch.AGENT_ID_VAR)


class AllowListTest(unittest.TestCase):
    """The role allow list: one test per refused verb and role.

    Anything the tables do not name is refused: the ticket's scenario
    verbs (`pr merge` skipping `korapy merge`, `issue close` on other
    tickets, `api -X DELETE`), every other mutating shape, unknown
    groups (a bare alias name reads as one), and subcommands a future
    gh release adds without a list entry. Permitted shapes are the
    reads every role needs, comments for every role, and plain reviews
    for the reviewer role only.
    """

    ROLES = ("worker", "reviewer", "triage", "research", "coordinator")

    DENIED = [
        # The ticket's scenario.
        ["pr", "merge"],
        ["pr", "merge", "--repo", "o/r", "12"],
        ["issue", "close", "12"],
        ["api", "repos/o/r/issues/12", "-X", "DELETE"],
        # Flags before the subcommand must not hide it: `gh` finds the
        # subcommand past persistent and subcommand flags alike.
        ["pr", "--repo", "o/r", "merge", "12"],
        ["pr", "-R", "o/r", "merge", "12"],
        ["pr", "--repo=o/r", "merge", "12"],
        ["pr", "--body", "text", "merge", "12"],
        ["--repo", "o/r", "pr", "merge", "12"],
        ["issue", "--repo", "o/r", "close", "12"],
        ["issue", "-R", "o/r", "delete", "12"],
        ["repo", "--repo", "o/r", "delete", "o/r"],
        ["pr", "create", "--title", "t"],
        ["pr", "edit", "12", "--title", "t"],
        ["pr", "close", "12"],
        ["pr", "reopen", "12"],
        ["pr", "lock", "12"],
        ["pr", "ready", "12"],
        ["pr", "revert", "12"],
        ["pr", "update-branch", "12"],
        ["pr", "checkout", "12"],
        ["pr", "--repo", "o/r", "checkout", "12"],
        ["issue", "create", "--title", "t"],
        ["issue", "create", "--title", "t", "--label", "bug"],
        ["issue", "edit", "12", "--add-label", "bug"],
        ["issue", "close", "12"],
        ["issue", "reopen", "12"],
        ["issue", "delete", "12"],
        ["issue", "transfer", "12", "o/r"],
        ["issue", "lock", "12"],
        ["issue", "unlock", "12"],
        ["issue", "pin", "12"],
        ["issue", "unpin", "12"],
        ["issue", "develop", "12"],
        ["issue", "--repo", "o/r", "close", "12"],
        ["repo", "delete", "o/r"],
        ["repo", "archive", "o/r"],
        ["repo", "rename", "o/r", "new"],
        ["repo", "transfer", "o/r", "new-owner"],
        ["repo", "edit", "o/r", "--enable-issues=false"],
        ["repo", "create", "newrepo"],
        ["repo", "unarchive", "o/r"],
        ["repo", "sync"],
        ["repo", "--repo", "o/r", "sync"],
        ["repo", "fork", "o/r"],
        ["repo", "clone", "o/r"],
        ["repo", "deploy-key", "add", "key.pub"],
        ["repo", "deploy-key", "delete", "1"],
        ["repo", "deploy-key", "list"],
        ["repo", "autolink", "create", "--key-prefix", "X"],
        ["repo", "autolink", "delete", "1"],
        ["repo", "autolink", "list"],
        ["release", "create", "v2"],
        ["release", "upload", "v1", "asset.zip"],
        ["release", "delete", "v1"],
        ["release", "download", "v1"],
        ["label", "create", "bug"],
        ["label", "edit", "bug"],
        ["label", "delete", "hold"],
        ["label", "list"],
        ["label", "clone", "--source", "o/r"],
        ["secret", "set", "TOKEN"],
        ["secret", "delete", "TOKEN"],
        ["secret", "list"],
        ["variable", "set", "NAME", "--body", "v"],
        ["variable", "delete", "NAME"],
        ["variable", "list"],
        ["variable", "get", "NAME"],
        ["cache", "list"],
        ["cache", "delete", "1"],
        ["run", "cancel", "123"],
        ["run", "delete", "123"],
        ["run", "rerun", "123"],
        ["run", "download", "123"],
        ["workflow", "run", "ci.yml"],
        ["workflow", "disable", "ci.yml"],
        ["workflow", "enable", "ci.yml"],
        ["workflow", "view", "ci.yml"],
        ["workflow", "list"],
        ["ruleset", "create"],
        ["ruleset", "update", "1"],
        ["ruleset", "delete", "1"],
        ["ruleset", "view", "1"],
        ["ruleset", "list"],
        ["extension", "install", "owner/gh-x"],
        ["extension", "remove", "gh-x"],
        ["extension", "upgrade", "--all"],
        ["extension", "create", "--name", "gh-x"],
        ["extension"],
        ["ssh-key", "add", "key.pub"],
        ["ssh-key", "delete", "key-id"],
        ["ssh-key", "list"],
        ["gpg-key", "add", "key.asc"],
        ["gpg-key", "delete", "key-id"],
        ["gpg-key", "list"],
        ["auth", "login"],
        ["auth", "logout"],
        ["auth", "refresh", "-s", "project"],
        ["auth", "setup-git"],
        ["auth", "switch", "--hostname", "example.com"],
        ["auth", "token"],
        ["auth", "status", "--show-token"],
        ["auth", "status", "--show-token=true"],
        ["auth", "status", "-t"],
        ["auth", "status", "-t=true"],
        ["auth", "status", "-at"],
        ["auth", "status", "-ta"],
        # The token flag before the subcommand: normalization drops the
        # flag and its neighbour together, so the shape must still refuse.
        ["auth", "--show-token", "status"],
        ["auth", "-t", "status"],
        ["auth", "git-credential", "store"],
        ["auth", "git-credential"],
        ["alias", "set", "mg", "pr merge"],
        ["alias", "delete", "mg"],
        ["alias", "import", "mg"],
        ["alias", "list"],
        ["config", "set", "editor", "vim"],
        ["config", "clear"],
        ["config", "get", "editor"],
        ["config", "list"],
        ["codespace", "list"],
        ["codespace", "view", "c1"],
        ["codespace", "delete", "c1"],
        ["project", "create", "1"],
        ["project", "view", "1"],
        ["project", "link", "1"],
        ["project", "unlink", "1"],
        ["project", "item-add", "1"],
        ["project", "item-delete", "1"],
        ["gist", "create", "file.txt", "--public"],
        ["gist", "edit", "abc123", "file.txt"],
        ["gist", "delete", "abc123"],
        ["gist", "rename", "abc123", "new"],
        ["gist", "list"],
        ["gist", "view", "abc123"],
        ["gist", "clone", "abc123"],
        ["search", "code", "match"],
        ["search", "commits", "match"],
        # Review moderation is refused for every role, reviewers included:
        # approvals are recorded with `korapy review record`.
        ["pr", "review", "12", "--approve"],
        ["pr", "review", "12", "-a", "--body", "LGTM"],
        ["pr", "review", "12", "--approve=true"],
        ["pr", "review", "12", "-a=true", "--body", "x"],
        ["pr", "review", "12", "-abLGTM"],
        ["pr", "review", "12", "-ca", "--body", "x"],
        ["pr", "review", "12", "--request-changes", "--approve"],
        ["pr", "review", "12", "--dismiss", "--body", "x"],
        ["pr", "review", "12", "--request-changes", "--dismiss"],
        # Comment shapes allow posting only: editing or deleting a
        # posted comment is refused for every role.
        ["issue", "comment", "12", "--edit-last", "--body", "x"],
        ["issue", "comment", "12", "--delete-last", "--yes"],
        ["issue", "comment", "12", "--edit-last", "--create-if-none"],
        ["pr", "comment", "12", "--edit-last", "--body", "x"],
        ["pr", "comment", "12", "--delete-last", "--yes"],
        # Unknown groups, bare alias names, and subcommands no list
        # entry names: a future gh release adds shapes, and the default
        # refuses them until the list does.
        ["frobnicate"],
        ["frobnicate", "bar"],
        ["pr", "frobnicate", "12"],
        ["issue", "frobnicate", "12"],
        ["co", "12"],
        ["mg", "12"],
        # Direct api writes in every method spelling.
        ["api", "repos/o/r/pulls/12/merge", "-X", "PUT"],
        ["api", "repos/o/r", "--method", "PATCH", "-f", "x=1"],
        ["api", "repos/o/r", "-f", "x=1"],
        ["--repo", "o/r", "api", "repos/o/r/issues/12", "-X", "DELETE"],
        ["-Ro/r", "api", "repos/o/r/issues/12", "-X", "DELETE"],
        ["-H", "github.com", "api", "repos/o/r/issues/12", "-X", "DELETE"],
        ["-Ro/r", "--hostname", "github.com", "api", "repos/o/r/issues/12", "-X", "DELETE"],
        ["api", "graphql", "-f", "query=mutation { x }"],
        ["api", "graphql", "-F", "query=@q.graphql"],
    ]

    ALLOWED = [
        ["pr", "--repo", "o/r", "view", "12", "--json", "number"],
        ["repo", "view", "o/r", "--json", "name"],
        ["pr", "view", "12"],
        ["pr", "view", "12", "--help"],
        ["pr", "--repo", "o/r", "view", "12"],
        ["pr", "list"],
        ["pr", "status"],
        ["pr", "diff", "12"],
        ["pr", "checks", "12"],
        ["issue", "view", "12"],
        ["issue", "list"],
        ["issue", "status"],
        ["issue", "--repo", "o/r", "list"],
        ["issue", "comment", "12", "--body", "noted"],
        ["pr", "comment", "12", "--body", "lgtm"],
        ["pr", "--repo", "o/r", "comment", "12", "--body", "noted"],
        ["issue", "--repo", "o/r", "comment", "12", "--body", "noted"],
        ["run", "view", "123"],
        ["run", "list"],
        ["release", "view", "v1"],
        ["release", "list"],
        ["repo", "view", "o/r"],
        ["repo", "list"],
        ["search", "issues", "match"],
        ["search", "prs", "match"],
        ["search", "repos", "match"],
        ["extension", "list"],
        ["auth", "status"],
        ["auth", "status", "--hostname", "example.com"],
        ["auth", "status", "-h", "example.com"],
        # The unit's push path: git runs `!gh auth git-credential`
        # through the shim on HTTPS-fallback hosts, so `get` stays open
        # while `store` (above) is refused.
        ["auth", "git-credential", "get"],
        ["auth", "--hostname", "example.com", "git-credential", "get"],
        ["api", "repos/o/r/pulls/12"],
        ["-Ro/r", "api", "repos/o/r"],
        ["-Ro/r", "api", "repos/o/r/pulls/12", "-X", "GET"],
        ["-H", "github.com", "api", "repos/o/r"],
        ["-Hgithub.com", "api", "repos/o/r"],
        ["--hostname=github.com", "api", "repos/o/r"],
        ["api", "repos/o/r/pulls/12", "-X", "GET"],
        ["api", "repos/o/r/pulls/12", "--method", "HEAD"],
        ["api", "repos/o/r/pulls/12", "-X", "GET", "-f", "x=1"],
        ["api", "graphql", "-f", "query={ viewer { login } }"],
        # Bare `gh`, bare groups (help text, no API call), and help.
        [],
        ["--help"],
        ["issue"],
        ["pr"],
        ["status"],
        ["auth"],
        ["completion"],
    ]

    def test_every_refused_verb_is_refused_for_every_agent_role(self):
        for argv in self.DENIED:
            with self.subTest(argv=argv):
                for role in self.ROLES:
                    message = ghshim.refusal_for(argv, role)
                    self.assertIsNotNone(message, f"{argv} allowed for {role}")
                    self.assertIn("gh shim: refusing", message)
                    self.assertIn(f"for role {role}", message)
                    self.assertIn("korapy.github.ghshim", message)
                    self.assertTrue(
                        "korapy" in message or "operator" in message,
                        f"no pointer in {message!r}",
                    )

    def test_every_allowed_shape_passes_for_every_agent_role(self):
        for argv in self.ALLOWED:
            with self.subTest(argv=argv):
                for role in self.ROLES:
                    self.assertIsNone(ghshim.refusal_for(argv, role), f"{argv} refused for {role}")

    def test_pr_merge_names_korapy_merge(self):
        for role in self.ROLES:
            self.assertIn("korapy merge", ghshim.refusal_for(["pr", "merge"], role))

    def test_a_flagged_merge_still_names_korapy_merge(self):
        for role in self.ROLES:
            with self.subTest(role=role):
                self.assertIn(
                    "korapy merge",
                    ghshim.refusal_for(["pr", "--repo", "o/r", "merge", "12"], role),
                )

    def test_approving_reviews_name_the_review_record(self):
        for role in self.ROLES:
            self.assertIn(
                "korapy review record",
                ghshim.refusal_for(["pr", "review", "12", "--approve"], role),
            )

    def test_dismissing_reviews_names_the_operator(self):
        for role in self.ROLES:
            self.assertIn(
                "operator",
                ghshim.refusal_for(["pr", "review", "12", "--dismiss", "--body", "x"], role),
            )

    def test_bundle_walk_stops_at_value_taking_shorthands(self):
        # `-baX` is body `aX`, never approve; `-ht` is hostname `t`,
        # never show-token. The walk stops at the value letter the
        # way `gh` stops parsing the cluster, so neither over-denies.
        self.assertFalse(ghshim._bundle_hits("-baX", "a", ghshim._REVIEW_BOOL_LETTERS))
        self.assertFalse(ghshim._bundle_hits("-ht", "t", ghshim._AUTH_BOOL_LETTERS))
        self.assertTrue(ghshim._bundle_hits("-at", "t", ghshim._AUTH_BOOL_LETTERS))
        self.assertTrue(ghshim._bundle_hits("-ca", "a", ghshim._REVIEW_BOOL_LETTERS))
        self.assertFalse(ghshim._bundle_hits("--approve", "a", ghshim._REVIEW_BOOL_LETTERS))
        self.assertFalse(ghshim._bundle_hits("-t", "a", ghshim._AUTH_BOOL_LETTERS))
        self.assertFalse(ghshim._bundle_hits("-", "t", ghshim._AUTH_BOOL_LETTERS))

    def test_token_display_names_the_operator(self):
        for argv in (
            ["auth", "status", "--show-token"],
            ["auth", "status", "--show-token=true"],
            ["auth", "status", "-t"],
            ["auth", "status", "-t=true"],
            ["auth", "status", "-at"],
            ["auth", "status", "-ta"],
        ):
            with self.subTest(argv=argv):
                for role in self.ROLES:
                    self.assertIn("operator", ghshim.refusal_for(argv, role))

    def test_new_subcommands_are_refused_by_default(self):
        # Deny by default, proved on shapes no table names: a future gh
        # release adds subcommands, and they stay refused until listed.
        for argv in (
            ["pr", "frobnicate", "12"],
            ["repo", "frobnicate", "o/r"],
            ["frobnicate", "bar"],
        ):
            with self.subTest(argv=argv):
                for role in self.ROLES:
                    message = ghshim.refusal_for(argv, role)
                    self.assertIsNotNone(message, f"{argv} allowed for {role}")
                    self.assertIn("not in the agent allow list", message)

    def test_alias_invocation_is_refused(self):
        # Alias expansion happens inside the real `gh` after the shim, so
        # a bare alias name reads as an unknown group and is refused;
        # `alias set` (in DENIED) cannot install new ones either.
        for argv in (["co", "12"], ["mg", "12"]):
            with self.subTest(argv=argv):
                for role in self.ROLES:
                    self.assertIsNotNone(ghshim.refusal_for(argv, role))

    def test_no_role_reads_as_the_worker_role(self):
        # A None role lands under the same list as a worker: denied
        # shapes refuse, allowed shapes pass. (872)
        for argv in self.DENIED:
            with self.subTest(argv=argv):
                message = ghshim.refusal_for(argv, None)
                self.assertIsNotNone(message)
                self.assertIn("for role worker", message)
        for argv in self.ALLOWED:
            with self.subTest(argv=argv):
                self.assertIsNone(ghshim.refusal_for(argv, None))

    def test_direct_api_writes_are_never_allowlisted(self):
        for argv in (
            ["api", "repos/o/r/issues/12", "-X", "POST", "-f", "title=t"],
            ["api", "repos/o/r/issues/12", "-X", "DELETE"],
            ["api", "graphql", "-f", "query=mutation { x }"],
        ):
            with self.subTest(argv=argv):
                for role in self.ROLES:
                    self.assertIsNotNone(ghshim.refusal_for(argv, role))

    def test_merge_api_names_korapy_merge(self):
        message = ghshim.refusal_for(["api", "repos/o/r/pulls/12/merge", "-X", "PUT"], "worker")
        self.assertIn("korapy merge", message)

    def test_non_merge_api_write_names_the_operator(self):
        # The merge hint matches the endpoint path, not payload text: a
        # write whose body merely contains "merge" names the operator.
        for role in self.ROLES:
            message = ghshim.refusal_for(
                ["api", "repos/o/r/issues/1", "-X", "POST", "-f", "title=emergency fix"],
                role,
            )
            self.assertIsNotNone(message)
            self.assertNotIn("korapy merge", message)
            self.assertIn("operator", message)

    def test_unreadable_flags_before_api_are_refused(self):
        # A flag the shim skips alone (`--version` drops without its
        # neighbour) leaves `api` past a word the analysis cannot read,
        # so the shape refuses instead of guessing. (872)
        for argv in (
            ["--version", "api", "repos/o/r"],
            ["--help", "api", "repos/o/r"],
        ):
            with self.subTest(argv=argv):
                for role in self.ROLES:
                    message = ghshim.refusal_for(argv, role)
                    self.assertIsNotNone(message, f"{argv} allowed for {role}")
                    self.assertIn("cannot read", message)


class CommandWordsTest(unittest.TestCase):
    """Flag words never hide the dispatched command.

    The normalization mirrors how `gh` finds the subcommand: a
    `--flag value` pair drops together, `--flag=value` and attached
    shorts drop whole, and only known booleans drop alone. The first
    two command words are what `gh` dispatches.
    """

    def test_plain_argv_is_untouched(self):
        self.assertEqual(ghshim._command_words(["pr", "merge", "12"]), ["pr", "merge", "12"])
        self.assertEqual(ghshim._command_words([]), [])

    def test_long_flag_and_value_drop_together(self):
        self.assertEqual(
            ghshim._command_words(["pr", "--repo", "o/r", "merge", "12"]),
            ["pr", "merge", "12"],
        )

    def test_attached_flag_value_drops_whole(self):
        self.assertEqual(
            ghshim._command_words(["pr", "--repo=o/r", "merge", "12"]),
            ["pr", "merge", "12"],
        )

    def test_short_flag_and_value_drop_together(self):
        self.assertEqual(
            ghshim._command_words(["pr", "-R", "o/r", "merge", "12"]),
            ["pr", "merge", "12"],
        )

    def test_attached_short_drops_whole(self):
        self.assertEqual(ghshim._command_words(["api", "x", "-XPOST"]), ["api", "x"])
        self.assertEqual(
            ghshim._command_words(["pr", "-Ro/r", "merge", "12"]), ["pr", "merge", "12"]
        )

    def test_help_drops_alone(self):
        self.assertEqual(ghshim._command_words(["pr", "--help", "merge"]), ["pr", "merge"])
        self.assertEqual(ghshim._command_words(["pr", "-h", "merge"]), ["pr", "merge"])

    def test_version_drops_alone_like_help(self):
        self.assertEqual(ghshim._command_words(["--version", "pr", "merge"]), ["pr", "merge"])
        self.assertEqual(ghshim._command_words(["-V", "pr", "merge"]), ["pr", "merge"])
        self.assertEqual(ghshim._command_words(["--version"]), [])
        for role in ("worker", "triage", "research", "reviewer", "coordinator"):
            with self.subTest(role=role):
                self.assertIsNotNone(ghshim.refusal_for(["--version", "pr", "merge"], role))
                self.assertIsNone(ghshim.refusal_for(["--version"], role))

    def test_unknown_flag_consumes_its_neighbour_like_gh(self):
        self.assertEqual(ghshim._command_words(["pr", "--bogus", "merge"]), ["pr"])
        self.assertEqual(ghshim._command_words(["--version"]), [])

    def test_double_dash_keeps_the_rest_verbatim(self):
        self.assertEqual(
            ghshim._command_words(["pr", "--", "merge", "12"]), ["pr", "--", "merge", "12"]
        )


class ReviewerAllowTest(unittest.TestCase):
    """Reviewers may only read, comment and review; other roles comment only."""

    REVIEW_WRITES = [
        ["pr", "comment", "12", "--body", "lgtm"],
        ["issue", "comment", "12", "--body", "noted"],
        ["pr", "--repo", "o/r", "comment", "12", "--body", "noted"],
        ["pr", "review", "12", "--comment", "--body", "lgtm"],
        ["pr", "review", "12"],
        ["pr", "review", "12", "--request-changes", "--body", "fix"],
        ["pr", "--repo", "o/r", "review", "12", "--comment", "--body", "lgtm"],
        # A value shorthand stops the bundle walk: `-baX` is body
        # `aX`, never approve, so the plain review stays allowed.
        ["pr", "review", "12", "-baX"],
    ]

    def test_reviewer_writes_beyond_comment_and_review_are_refused(self):
        for argv in (
            ["pr", "create", "--title", "t"],
            ["issue", "create", "--title", "t"],
            ["issue", "edit", "12", "--add-label", "bug"],
            ["pr", "edit", "12", "--title", "t"],
            ["repo", "delete", "o/r"],
            # Local writes and local-filesystem writes are not comments.
            ["pr", "checkout", "12"],
            ["issue", "develop", "12"],
            ["label", "clone", "--source", "o/r"],
            ["repo", "clone", "o/r"],
            ["gist", "clone", "abc"],
            ["release", "download", "v1"],
            ["run", "download", "123"],
            ["auth", "login"],
            ["config", "set", "editor", "vim"],
            ["alias", "set", "mg", "pr merge"],
            ["api", "repos/o/r/issues/12", "-X", "DELETE"],
            # Flags before the subcommand must not smuggle a write past.
            ["pr", "--repo", "o/r", "edit", "12", "--title", "t"],
            ["pr", "--repo", "o/r", "checkout", "12"],
            ["pr", "review", "12", "--approve"],
            ["pr", "review", "12", "-a", "--body", "LGTM"],
            ["pr", "review", "12", "-a=true", "--body", "x"],
            ["pr", "review", "12", "-abLGTM"],
            ["pr", "review", "12", "-ca", "--body", "x"],
            ["pr", "review", "12", "--dismiss", "--body", "x"],
            ["issue", "comment", "12", "--edit-last", "--body", "x"],
            ["issue", "comment", "12", "--delete-last", "--yes"],
            ["auth", "status", "--show-token"],
            ["auth", "status", "-t=true"],
            ["auth", "status", "-at"],
        ):
            with self.subTest(argv=argv):
                message = ghshim.refusal_for(argv, "reviewer")
                self.assertIsNotNone(message, f"{argv} allowed for reviewer")
                self.assertIn("gh shim: refusing", message)
                self.assertIn("for role reviewer", message)
                self.assertIn("korapy.github.ghshim", message)

    def test_reviewer_reads_comments_and_reviews_pass(self):
        for argv in (
            ["pr", "view", "12"],
            ["pr", "list"],
            ["issue", "view", "12"],
            ["issue", "list"],
            ["run", "view", "123"],
            ["auth", "status"],
            # The reviewer's push path stays open on HTTPS-fallback
            # hosts; only `store` (refused above) is closed.
            ["auth", "git-credential", "get"],
            ["extension", "list"],
            ["api", "repos/o/r/pulls/12"],
            ["api", "graphql", "-f", "query={ viewer { login } }"],
            ["pr", "--repo", "o/r", "view", "12"],
            ["issue", "--repo", "o/r", "comment", "12", "--body", "noted"],
        ) + tuple(list(row) for row in self.REVIEW_WRITES):
            with self.subTest(argv=argv):
                self.assertIsNone(ghshim.refusal_for(argv, "reviewer"))

    def test_pr_review_is_reviewer_only(self):
        for argv in (
            ["pr", "review", "12", "--comment", "--body", "lgtm"],
            ["pr", "review", "12"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(ghshim.refusal_for(argv, "reviewer"))
                for role in ("worker", "triage", "research", "coordinator"):
                    message = ghshim.refusal_for(argv, role)
                    self.assertIsNotNone(message, f"{argv} allowed for {role}")

    def test_reviewer_only_refusal_points_at_comment_and_review(self):
        message = ghshim.refusal_for(["pr", "create", "--title", "t"], "reviewer")
        self.assertIn("comment", message)
        self.assertIn("review", message)


class RoleConstantsAgreeTest(unittest.TestCase):
    """Facts the shim repeats have one owner; the copies agree by test."""

    def test_role_names_match_prompts(self):
        from korapy import prompts, reviewrecord

        self.assertEqual(ghshim.REVIEWER_ROLE, "reviewer")
        self.assertEqual(ghshim.REVIEWER_ROLE, reviewrecord.REVIEWER_ROLE)
        self.assertIn(ghshim.REVIEWER_ROLE, prompts.ROLES)
        self.assertEqual(ghshim.DEFAULT_ROLE, prompts.DEFAULT_ROLE)
        self.assertIn(prompts.WORKER_ROLE, ghshim.AGENT_ROLES)
        self.assertEqual(set(ghshim.AGENT_ROLES), set(prompts.ROLES))

    def test_allow_table_keeps_the_flows_agents_need(self):
        # The table contents are the design; pin the shapes the prompts
        # and the push path need so a cleanup cannot drop them silently.
        # `issue`/`pr` create and edit stay unnamed, so loop-managed
        # labels cannot be set from outside the loop at all.
        self.assertIn(("issue", "comment"), ghshim._AGENT_WRITES)
        self.assertIn(("pr", "comment"), ghshim._AGENT_WRITES)
        self.assertIn(("pr", "review"), ghshim._REVIEWER_WRITES)
        self.assertNotIn(("pr", "review"), ghshim._AGENT_WRITES)
        self.assertNotIn(("issue", "create"), ghshim._AGENT_WRITES)
        self.assertNotIn(("pr", "create"), ghshim._AGENT_WRITES)
        self.assertIsNone(ghshim.refusal_for(["auth", "git-credential", "get"], "worker"))


class RefusalEndToEndTest(unittest.TestCase):
    """Refused agent calls exit 4 before the real gh runs; korapy's own pass."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shimdir = os.path.join(self.tmp.name, "shim")
        self.bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bindir)
        self.wrapper = ghshim.install_shim(self.shimdir, state=self.tmp.name)
        # The base env models a shell with no agent id and no session
        # pointer, which reads as the worker role. Agent cases add both
        # through `_agent_env`.
        self.env = dict(
            os.environ,
            PATH=os.pathsep.join([self.shimdir, self.bindir]),
            PYTHONPATH=SRC_DIR,
            KORAPY_STATE=self.tmp.name,
        )
        self.env.pop(ghshim.DEPTH_ENV, None)
        self.env.pop(ghshim.SESSION_ENV, None)
        self.env.pop("KORAPY_AGENT_ID", None)

    def _stub(self, body):
        path = os.path.join(self.bindir, "gh")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    def _shim(self, *argv, env=None):
        return subprocess.run(
            [self.wrapper] + list(argv),
            capture_output=True,
            env=self.env if env is None else env,
            timeout=120,
        )

    def _log(self):
        with open(os.path.join(self.tmp.name, "gh-calls.jsonl"), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def _agent_env(self, role="worker"):
        session = os.path.join(self.tmp.name, "sessions", "lib-5", f"{role}-0")
        os.makedirs(session, exist_ok=True)
        with open(os.path.join(session, "role"), "w", encoding="utf-8") as handle:
            handle.write(role + "\n")
        return dict(self.env, KORAPY_AGENT_ID="shim-test@h", KORAPY_SESSION=session)

    def test_worker_pr_merge_is_refused_before_gh_runs(self):
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("pr", "merge", "12", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"korapy merge", proc.stderr)
        (rec,) = self._log()
        self.assertEqual(rec["exit"], 4)
        self.assertEqual(rec["argv"], ["pr", "merge"])

    def test_worker_flagged_merge_is_refused_before_gh_runs(self):
        # A persistent flag before the subcommand dispatches the same
        # merge inside `gh`; the shim refuses it all the same.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("pr", "--repo", "o/r", "merge", "12", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"korapy merge", proc.stderr)

    def test_reviewer_pr_create_is_refused(self):
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("pr", "create", "--title", "t", env=self._agent_env("reviewer"))
        self.assertEqual(proc.returncode, 4)
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"comment", proc.stderr)

    def test_shell_without_a_session_is_refused(self):
        # Fail-closed (872): no session pointer and no agent id reads
        # as the worker role, so the merge refuses and gh never runs.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("pr", "merge", "12")
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"korapy merge", proc.stderr)
        (rec,) = self._log()
        self.assertEqual(rec["exit"], 4)
        self.assertEqual(rec["argv"], ["pr", "merge"])

    def test_flagged_merge_without_a_session_is_refused(self):
        # Flags and all, the call still refuses: unsetting variables
        # never escapes the list.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("pr", "--repo", "o/r", "merge", "12")
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"korapy merge", proc.stderr)

    def test_allowed_read_without_a_session_passes_through(self):
        # Fail-closed refuses writes; allowlisted reads still reach gh.
        self._stub("#!/bin/sh\necho ok\nexit 0\n")
        proc = self._shim("pr", "view", "12")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"ok\n")

    def test_coordinator_merge_is_refused_before_gh_runs(self):
        # The coordinator runs under the shared tables like a worker.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("pr", "merge", "12", env=self._agent_env("coordinator"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"for role coordinator", proc.stderr)
        self.assertIn(b"korapy merge", proc.stderr)

    def test_agent_id_without_a_session_is_refused(self):
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        env = dict(self.env, KORAPY_AGENT_ID="shim-test@h")
        proc = self._shim("pr", "merge", "12", env=env)
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"korapy merge", proc.stderr)

    def test_worker_auth_show_token_is_refused_before_gh_runs(self):
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("auth", "status", "--show-token", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"operator", proc.stderr)
        (rec,) = self._log()
        self.assertEqual(rec["exit"], 4)
        self.assertEqual(rec["argv"], ["auth", "status"])

    def test_worker_auth_show_token_short_is_refused_before_gh_runs(self):
        # The `-t` short form prints the same token; the refusal reads
        # the raw words, so the spelling does not matter.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("auth", "status", "-t", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"operator", proc.stderr)

    def test_worker_git_credential_get_passes_through(self):
        # The unit's push path: git's `!gh auth git-credential` helper
        # must reach the real gh, or HTTPS-fallback pushes fail.
        self._stub("#!/bin/sh\necho ok\nexit 0\n")
        proc = self._shim("auth", "git-credential", "get", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"ok\n")

    def test_forged_marker_does_not_exempt_refusal(self):
        # The 872 bypass: one export used to skip the whole list. The
        # marker is deleted, so whatever the environment carries, the
        # merge is refused and gh never runs.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        env = dict(self._agent_env("worker"), **{"KORAPY_GH_PACED": "1"})
        proc = self._shim("pr", "merge", "12", env=env)
        self.assertEqual(proc.returncode, 4)
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"korapy merge", proc.stderr)

    def test_allowed_comment_passes_through(self):
        self._stub("#!/bin/sh\necho ok\nexit 0\n")
        proc = self._shim(
            "issue", "comment", "12", "--body", "noted", env=self._agent_env("worker")
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"ok\n")

    def test_worker_extension_upgrade_is_refused_before_gh_runs(self):
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("extension", "upgrade", "--all", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"operator", proc.stderr)
        (rec,) = self._log()
        self.assertEqual(rec["exit"], 4)

    def test_worker_issue_create_is_refused_before_gh_runs(self):
        # `create` is unnamed, so loop-managed labels cannot be set from
        # outside the loop in any flag spelling.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim(
            "issue", "create", "--title", "t", "-l", "hold", env=self._agent_env("worker")
        )
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"not in the agent allow list", proc.stderr)

    def test_worker_pr_view_reaches_gh(self):
        # An allowlisted read passes through to the real gh.
        self._stub("#!/bin/sh\necho ok\nexit 0\n")
        proc = self._shim("pr", "view", "12", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"ok\n")

    def test_worker_bare_alias_is_refused_before_gh_runs(self):
        # A bare alias name reads as an unknown group, so the pre-existing
        # alias bypass (`gh mg 12` for `gh pr merge 12`) never runs.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("mg", "12", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"not in the agent allow list", proc.stderr)

    def test_worker_unknown_subcommand_is_refused_before_gh_runs(self):
        # Deny by default: a subcommand no table names stays refused.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("pr", "frobnicate", "12", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"not in the agent allow list", proc.stderr)

    def test_worker_codespace_list_is_refused_before_gh_runs(self):
        # The allow list names no codespace shape, reads included, so
        # even a read-only listing is refused: the over-deny is deliberate.
        self._stub("#!/bin/sh\necho ran\nexit 0\n")
        proc = self._shim("codespace", "list", env=self._agent_env("worker"))
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(proc.stdout, b"")
        self.assertNotIn(b"ran", proc.stdout)
        self.assertIn(b"operator", proc.stderr)


if __name__ == "__main__":
    unittest.main()
