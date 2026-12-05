"""The two-alias owner lookup: user-owned boards resolve.

Every owner query asks one login as both ``user`` and ``organization``.
For a user-owned board the provider answers the project under ``user``,
null under ``organization``, and one ``NOT_FOUND`` error on the
``organization`` path (mirrored for an organization-owned board), while
still printing the body. The lookup reads that body through the raw
``run`` seam and tolerates exactly the losing half's noise.

Canned full response bodies (``data`` plus ``errors``) at the injected
``run`` seam, plus a ``FakePacer`` for the shared bucket: the fakes
return the body verbatim, the way the runner prints it, so the tolerant
read is what is under test. Importing ``tests.test_board_fields``
installs the suite-wide tripwire that fails the run if any test reaches
the default pacer file or a real subprocess.
"""

import json
import unittest
from unittest import mock

from korapy import tracker as iface
from korapy.github import board as boardreader
from korapy.github import gh
from korapy.github import ghshim
from korapy.github import retry as github_retry
from tests.test_board_doctor import titles_payload
from tests.test_board_fields import FakePacer
from tests.test_board_provision import (
    ProvisionFakeRun,
    bootstrap_provisioner_for,
    by_id,
    by_number,
    owner_body,
    project_node,
    provisioner_for,
    standard_field_nodes,
)
from tests.test_board_reader import (
    BoardFakeRun,
    config,
    full_schema_fields,
    schema_payload,
)

LOGIN = "example"


def not_found(path, login=LOGIN):
    """One expected losing-half error entry, naming the half it missed."""
    half = path[-1]
    kind = "User" if half == "user" else "Organization"
    return {
        "type": "NOT_FOUND",
        "path": list(path),
        "message": f"Could not resolve to an {kind} with the login of '{login}'.",
    }


def noisy_schema_body(login=LOGIN):
    """A user-owned schema answer: project under ``user``, noise on ``organization``."""
    return {"data": schema_payload(*full_schema_fields()), "errors": [not_found(["organization"])]}


def org_noisy_schema_body(login=LOGIN):
    """An organization-owned schema answer: project under ``organization``."""
    payload = schema_payload(*full_schema_fields())
    return {
        "data": {"user": None, "organization": payload["user"]},
        "errors": [not_found(["user"])],
    }


def noisy_titles_body(boards):
    """A user-owned title list: connection under ``user``, noise on ``organization``."""
    data = titles_payload(*boards)
    data["organization"] = None
    return {"data": data, "errors": [not_found(["organization"])]}


def noisy_by_number_body(project):
    """A user-owned addressed-project answer for the provisioner."""
    return {"data": by_number(project), "errors": [not_found(["organization"])]}


def reader_for(run, pacer=None, **over):
    return boardreader.BoardReader(
        config(**over), run, pacer=pacer if pacer is not None else FakePacer()
    )


class UserOwnedSchemaTest(unittest.TestCase):
    def test_user_owned_board_resolves_schema(self):
        run = BoardFakeRun().script("BoardSchemaByNumber", [noisy_schema_body()])
        found = reader_for(run).schema()
        self.assertEqual(found.project_id, "PVT_1")
        self.assertEqual(found.fields["priority"].id, "F_prio")

    def test_org_owned_board_resolves_schema(self):
        run = BoardFakeRun().script("BoardSchemaByNumber", [org_noisy_schema_body()])
        found = reader_for(run).schema()
        self.assertEqual(found.project_id, "PVT_1")
        self.assertEqual(found.fields["priority"].id, "F_prio")

    def test_production_style_raise_with_a_body_still_resolves(self):
        try:
            with open(ghshim.log_path(), encoding="utf-8") as handle:
                before = sum(1 for line in handle.read().splitlines() if line.strip())
        except FileNotFoundError:
            before = 0
        body = noisy_schema_body()
        run = BoardFakeRun().script(
            "BoardSchemaByNumber",
            [gh.GhError("other", "Could not resolve to an Organization", output=json.dumps(body))],
        )
        found = reader_for(run).schema()
        self.assertEqual(found.project_id, "PVT_1")
        with open(ghshim.log_path(), encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
        (rec,) = [json.loads(line) for line in lines[before:]]
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])


class TwoAliasFailureTest(unittest.TestCase):
    def test_both_halves_null_is_a_tracker_error(self):
        body = {
            "data": {"user": None, "organization": None},
            "errors": [not_found(["user"]), not_found(["organization"])],
        }
        run = BoardFakeRun().script("BoardSchemaByNumber", [body])
        with self.assertRaisesRegex(iface.TrackerError, "missing or ambiguous"):
            reader_for(run).schema()

    def test_both_halves_set_is_a_tracker_error(self):
        payload = schema_payload(*full_schema_fields())
        payload["organization"] = payload["user"]
        run = BoardFakeRun().script("BoardSchemaByNumber", [payload])
        with self.assertRaisesRegex(iface.TrackerError, "missing or ambiguous"):
            reader_for(run).schema()

    def test_not_found_on_an_unrelated_path_fails(self):
        body = {
            "data": schema_payload(*full_schema_fields()),
            "errors": [not_found(["user", "projectV2"])],
        }
        run = BoardFakeRun().script("BoardSchemaByNumber", [body])
        with self.assertRaisesRegex(iface.TrackerError, "board unreachable"):
            reader_for(run).schema()

    def test_rate_limit_entry_maps_without_a_guessed_cooldown(self):
        pacer = FakePacer()
        body = {
            "data": schema_payload(*full_schema_fields()),
            "errors": [
                {
                    "type": "RATE_LIMITED",
                    "message": "API rate limit exceeded for installation ID 1.",
                }
            ],
        }
        run = BoardFakeRun().script("BoardSchemaByNumber", [body])
        with self.assertRaises(iface.TrackerRateLimited):
            reader_for(run, pacer=pacer).schema()
        # No rate_limit route on the fake: the reset cannot be read, so the
        # read gives up instead of cooling the bucket down on a guess.
        self.assertEqual(pacer.cooldowns, [])

    def test_rate_limited_owner_query_retries_after_the_reset(self):
        pacer = FakePacer()
        run = BoardFakeRun().script(
            "BoardSchemaByNumber",
            [
                gh.GhError("unavailable", "GraphQL: API rate limit exceeded"),
                noisy_schema_body(),
            ],
        )
        run.add_rest(
            "rate_limit",
            {"resources": {"core": {"reset": 0}, "graphql": {"reset": 1000}}},
        )
        found = reader_for(run, pacer=pacer).schema()
        # The reset already passed, so the retry ran at once and resolved.
        self.assertEqual(found.project_id, "PVT_1")
        self.assertEqual(pacer.cooldowns, [])

    def test_rate_limited_body_on_a_failed_run_retries(self):
        pacer = FakePacer()
        body = {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "slow down"}]}
        run = BoardFakeRun().script(
            "BoardSchemaByNumber",
            [
                gh.GhError("other", "generic failure", output=json.dumps(body)),
                noisy_schema_body(),
            ],
        )
        run.add_rest(
            "rate_limit",
            {"resources": {"core": {"reset": 0}, "graphql": {"reset": 1000}}},
        )
        found = reader_for(run, pacer=pacer).schema()
        # The failure's body carries the rate limit while its message
        # names nothing, so the read waits out the reported reset and
        # resolves on the retry, with no guessed cooldown.
        self.assertEqual(found.project_id, "PVT_1")
        self.assertEqual(pacer.cooldowns, [])

    def test_two_alias_read_waits_out_a_future_reset(self):
        class Clock:
            def __init__(self):
                self.t = 1000.0
                self.sleeps = []

            def now(self):
                return self.t

            def sleep(self, seconds):
                self.sleeps.append(seconds)
                self.t += seconds

        clock = Clock()
        run = BoardFakeRun().script(
            "BoardSchemaByNumber",
            [
                gh.GhError("unavailable", "GraphQL: API rate limit exceeded"),
                noisy_schema_body(),
            ],
        )
        run.add_rest(
            "rate_limit",
            {"resources": {"core": {"reset": 0}, "graphql": {"reset": 1300}}},
        )
        pacer = FakePacer()
        data = boardreader._two_alias_data(
            "query BoardSchemaByNumber($owner: String!) { user { id } }",
            {"owner": "example"},
            run,
            pacer,
            budget_s=1800.0,
            now=clock.now,
            sleep=clock.sleep,
        )
        # The GraphQL reset is 300s out, so the read waits it out in naps
        # and resolves on the retry, with no guessed cooldown.
        self.assertEqual(data["user"]["projectV2"]["id"], "PVT_1")
        self.assertEqual(sum(clock.sleeps), 305.0)
        self.assertTrue(all(0.0 < nap <= gh._PACING_NAP_S for nap in clock.sleeps))
        self.assertEqual(pacer.cooldowns, [])


class ProvisionOwnerLookupTest(unittest.TestCase):
    def test_addressed_user_owned_board_resolves(self):
        run = ProvisionFakeRun().script("OwnerResolve", [owner_body("user")])
        run.script(
            "BoardByNumber",
            [noisy_by_number_body(project_node(fields=standard_field_nodes()))],
        )
        run.script("BoardById", by_id(project_node(fields=standard_field_nodes())))
        provisioner, spec = provisioner_for(run)
        report = provisioner.ensure_board(spec)
        self.assertEqual(report.created, ())
        self.assertEqual(report.refused, ())
        self.assertEqual(run.mutations(), [])

    def test_title_search_user_owned_board_resolves(self):
        run = ProvisionFakeRun().script("OwnerResolve", [owner_body("user")])
        run.script("BoardTitles", [noisy_titles_body([("PVT_a", 2, "demo board")])])
        run.script(
            "BoardById",
            by_id(
                project_node(pid="PVT_a", number=2, fields=standard_field_nodes()),
                project_node(pid="PVT_a", number=2, fields=standard_field_nodes()),
            ),
        )
        provisioner, spec = bootstrap_provisioner_for(run)
        report = provisioner.ensure_board(spec)
        self.assertEqual(report.created, ())
        self.assertEqual(report.refused, ())


class TwoAliasCallLogTest(unittest.TestCase):
    """Owner-resolution reads land in the shared call log: one redacted line.

    The two-alias reads go through the raw ``run`` seam (``gh.graphql``
    refuses a body carrying ``errors`` beside partial ``data``), so the
    helper logs each attempt itself: one final line carrying the board
    caller tag and the query shape, never query text or variables. A
    read that waits out a rate limit logs the reset probe's
    ``paced_run`` line first, the way ``graphql_with_reset_wait`` does.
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

    def test_schema_read_logs_one_redacted_line(self):
        before = self._record_count()
        run = BoardFakeRun().script("BoardSchemaByNumber", [noisy_schema_body()])
        found = reader_for(run).schema()
        self.assertEqual(found.project_id, "PVT_1")
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        line = json.dumps(rec)
        self.assertNotIn(LOGIN, line)
        self.assertNotIn("projectV2", line)

    def test_owner_resolve_logs_one_redacted_line(self):
        before = self._record_count()
        run = ProvisionFakeRun().script("OwnerResolve", [owner_body("user")])
        provisioner, _spec = provisioner_for(run)
        self.assertEqual(provisioner._resolve_owner(LOGIN), ("user", "U_1"))
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["throttled"])
        line = json.dumps(rec)
        self.assertNotIn(LOGIN, line)
        self.assertNotIn("ProvisionOwnerResolve", line)

    def test_failed_read_logs_one_failing_line(self):
        before = self._record_count()
        run = BoardFakeRun().script(
            "BoardSchemaByNumber",
            [gh.GhError("other", "boom")],
        )
        with self.assertRaisesRegex(iface.TrackerError, "board unreachable"):
            reader_for(run).schema()
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 1)
        self.assertFalse(rec["throttled"])

    def test_rate_limited_body_logs_one_throttled_failing_line(self):
        before = self._record_count()
        body = {
            "data": schema_payload(*full_schema_fields()),
            "errors": [
                {
                    "type": "RATE_LIMITED",
                    "message": "API rate limit exceeded for installation ID 1.",
                }
            ],
        }
        run = BoardFakeRun().script("BoardSchemaByNumber", [body])
        with self.assertRaises(iface.TrackerRateLimited):
            reader_for(run).schema()
        probe, rec = self._new_records(before)
        self.assertEqual(probe["caller"], "board")
        self.assertEqual(probe["shape"], "api rate_limit")
        self.assertEqual(probe["exit"], 1)
        self.assertFalse(probe["throttled"])
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 1)
        self.assertTrue(rec["throttled"])
        line = json.dumps(rec)
        self.assertNotIn(LOGIN, line)
        self.assertNotIn("projectV2", line)

    def test_rate_limited_error_logs_one_throttled_failing_line(self):
        before = self._record_count()
        run = BoardFakeRun().script(
            "BoardSchemaByNumber",
            [gh.GhError("unavailable", "GraphQL: API rate limit exceeded")],
        )
        with self.assertRaises(iface.TrackerRateLimited):
            reader_for(run).schema()
        probe, rec = self._new_records(before)
        self.assertEqual(probe["caller"], "board")
        self.assertEqual(probe["shape"], "api rate_limit")
        self.assertEqual(probe["exit"], 1)
        self.assertFalse(probe["throttled"])
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 1)
        self.assertTrue(rec["throttled"])
        line = json.dumps(rec)
        self.assertNotIn(LOGIN, line)
        self.assertNotIn("projectV2", line)

    def test_throttled_retry_logs_probe_then_success(self):
        before = self._record_count()
        run = BoardFakeRun().script(
            "BoardSchemaByNumber",
            [
                gh.GhError("unavailable", "GraphQL: API rate limit exceeded"),
                noisy_schema_body(),
            ],
        )
        run.add_rest(
            "rate_limit",
            {"resources": {"core": {"reset": 0}, "graphql": {"reset": 1000}}},
        )
        found = reader_for(run).schema()
        self.assertEqual(found.project_id, "PVT_1")
        probe, final = self._new_records(before)
        self.assertEqual(probe["caller"], "board")
        self.assertEqual(final["caller"], "board")
        self.assertEqual(final["shape"], "organization+user")
        self.assertEqual(final["exit"], 0)
        self.assertFalse(final["throttled"])
        self.assertEqual(probe["exit"], 0)
        self.assertFalse(probe["throttled"])
        self.assertEqual(probe["shape"], "api rate_limit")
        for rec in (probe, final):
            line = json.dumps(rec)
            self.assertNotIn(LOGIN, line)
            self.assertNotIn("projectV2", line)

    def test_non_dict_body_logs_one_failing_line(self):
        before = self._record_count()
        query = (
            "query BoardSchemaByNumber($owner: String!) { "
            "user(login: $owner) { id } "
            "organization(login: $owner) { id } }"
        )

        def run(args, **kwargs):
            return "[1, 2]"

        with self.assertRaisesRegex(iface.TrackerError, "unusable board answer"):
            boardreader._two_alias_data(query, {"owner": LOGIN}, run, FakePacer())
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 1)
        self.assertFalse(rec["throttled"])

    def test_non_dict_data_logs_one_failing_line(self):
        before = self._record_count()
        query = (
            "query BoardSchemaByNumber($owner: String!) { "
            "user(login: $owner) { id } "
            "organization(login: $owner) { id } }"
        )

        def run(args, **kwargs):
            return '{"data": [1]}'

        with self.assertRaisesRegex(iface.TrackerError, "unusable board answer"):
            boardreader._two_alias_data(query, {"owner": LOGIN}, run, FakePacer())
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 1)
        self.assertFalse(rec["throttled"])

    def test_malformed_stdout_logs_one_failing_line(self):
        before = self._record_count()
        query = (
            "query BoardSchemaByNumber($owner: String!) { "
            "user(login: $owner) { id } "
            "organization(login: $owner) { id } }"
        )

        def run(args, **kwargs):
            return "not json"

        with self.assertRaisesRegex(iface.TrackerError, "unusable board answer"):
            boardreader._two_alias_data(query, {"owner": LOGIN}, run, FakePacer())
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 1)
        self.assertFalse(rec["throttled"])

    def test_non_dict_wait_result_logs_one_failing_line(self):
        before = self._record_count()
        query = (
            "query BoardSchemaByNumber($owner: String!) { "
            "user(login: $owner) { id } "
            "organization(login: $owner) { id } }"
        )

        def run(args, **kwargs):
            raise AssertionError("the wait result is stubbed, so run must not be called")

        with mock.patch.object(github_retry, "run_with_reset_wait", return_value=["x"]):
            with self.assertRaisesRegex(iface.TrackerError, "unusable board answer"):
                boardreader._two_alias_data(query, {"owner": LOGIN}, run, FakePacer())
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "board")
        self.assertEqual(rec["shape"], "organization+user")
        self.assertEqual(rec["exit"], 1)
        self.assertFalse(rec["throttled"])


class DoctorResolvesUserOwnedBoardTest(unittest.TestCase):
    def test_snapshot_resolves_a_user_owned_board(self):
        run = BoardFakeRun().script("BoardSchemaByNumber", [noisy_schema_body()])
        run.script("ProvisionBoardTitles", [noisy_titles_body([("PVT_1", 3, "Board")])])
        snap = reader_for(run).snapshot()
        self.assertEqual(snap.title, "Board")
        self.assertEqual(snap.owner_boards, (iface.OwnerBoard(number=3, title="Board"),))


class TwoAliasCallerTagTest(unittest.TestCase):
    """The threaded caller tag reaches every two-alias read line.

    ``_two_alias_data`` takes the ``caller`` tag every board read
    threads (default ``"board"``): the logged
    line and the reset read share it, so per-caller attribution stays
    whole on the schema, title and provision two-alias reads.
    """

    def _record_count(self):
        try:
            with open(ghshim.log_path(), encoding="utf-8") as handle:
                return sum(1 for line in handle.read().splitlines() if line.strip())
        except FileNotFoundError:
            return 0

    def _new_records(self, before):
        with open(ghshim.log_path(), encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
        return [json.loads(line) for line in lines[before:]]

    def test_two_alias_data_logs_the_threaded_caller(self):
        before = self._record_count()
        run = BoardFakeRun().script("BoardSchemaByNumber", [noisy_schema_body()])
        data = boardreader._two_alias_data(
            "query BoardSchemaByNumber($owner: String!) { user { id } }",
            {"owner": LOGIN},
            run,
            FakePacer(),
            caller="merge",
        )
        self.assertEqual(data["user"]["projectV2"]["id"], "PVT_1")
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "merge")

    def test_two_alias_reset_read_shares_the_caller_tag(self):
        paced_seen = {}

        def fake_paced(args, **kwargs):
            paced_seen.update(kwargs)
            return json.dumps({"resources": {"core": {"reset": 0}, "graphql": {"reset": 1}}})

        run = BoardFakeRun().script(
            "BoardSchemaByNumber",
            [
                gh.GhError("unavailable", "GraphQL: API rate limit exceeded"),
                noisy_schema_body(),
            ],
        )
        with mock.patch.object(gh, "paced_run", side_effect=fake_paced):
            data = boardreader._two_alias_data(
                "query BoardSchemaByNumber($owner: String!) { user { id } }",
                {"owner": LOGIN},
                run,
                FakePacer(),
                budget_s=1800.0,
                caller="merge",
            )
        self.assertEqual(data["user"]["projectV2"]["id"], "PVT_1")
        self.assertEqual(paced_seen.get("caller"), "merge")

    def test_graphql_body_threads_the_caller_tag(self):
        before = self._record_count()
        run = BoardFakeRun().script("BoardSchemaByNumber", [noisy_schema_body()])
        reader_for(run)._graphql_body(
            "query BoardSchemaByNumber($owner: String!) { user { id } }",
            caller="merge",
            owner=LOGIN,
        )
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "merge")
        variables = run.graphql_variables("BoardSchemaByNumber")
        self.assertTrue(variables)
        self.assertTrue(all("caller" not in entry for entry in variables))

    def test_provision_read_owner_threads_the_caller_tag(self):
        before = self._record_count()
        run = ProvisionFakeRun().script("OwnerResolve", [owner_body("user")])
        provisioner, _spec = provisioner_for(run)
        data = provisioner._read_owner(
            "query ProvisionOwnerResolve($login: String!) { user { id } }",
            caller="merge",
            login=LOGIN,
        )
        self.assertEqual(data["user"]["id"], "U_1")
        (rec,) = self._new_records(before)
        self.assertEqual(rec["caller"], "merge")
