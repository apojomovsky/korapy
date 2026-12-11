"""Ticket 845: the needs-you list and the verdict across projects.

Pure-builder tests for `needsyou.build_section` (one per kind, each
asserting the exact `why` and `do` sentences), the section wiring in
`snapshot.build`, the gather across every registered project with no
project set, and the contract over
`docs/assets/dashboard-fixture.json`. Offline: every source is canned,
the contract serves the fixture on loopback. No `gh`, no live host.
"""

import copy
import json
import unittest
from pathlib import Path

from korapy import needsyou, snapshot
from korapy import dashboard as dashboard_mod
from tests.test_serve import DRIVE, ServeCase, healthy_doc
from tests.test_snapshot import T0, config, doc_limits, doc_pressure, entry, quota_view, usage, view

HOST = "host-1"
DAY = 86_400.0


def agent_row(
    agent_id="a1",
    repo="repo-a",
    number=1,
    state="live",
    derived="working",
    role="worker",
    project="proj-a",
    title="Do the thing",
    note="doing it",
    started_at=T0 - 100,
    last_seen=T0 - 10,
):
    """One snapshot agent row as `snapshot._agent_row` builds it."""
    return {
        "id": agent_id,
        "project": project,
        "repo": repo,
        "number": number,
        "runtime": "omp",
        "role": role,
        "profile": "default",
        "model": "m1",
        "title": title,
        "state": state,
        "derived": derived,
        "idle_s": 10,
        "doing": note,
        "started_at": started_at,
        "last_seen": last_seen,
        "note": note,
    }


def ticket_row(
    repo="repo-a",
    number=1,
    title="Do the thing",
    project="proj-a",
    stage="queued",
    since=None,
    pull=None,
    wait=None,
):
    """One tickets section row as `tickets.decide` builds it."""
    return {
        "repo": repo,
        "number": number,
        "title": title,
        "project": project,
        "stage": stage,
        "round": 1,
        "blocked_by": [],
        "pull": pull,
        "since": since,
        "wait": wait,
        "board_status": None,
        "board_matches": True,
    }


def option(number=1, text="Do it this way", recommended=False):
    """One parsed option as `needsyou.parse_options` returns it."""
    return {"number": number, "text": text, "recommended": recommended}


def decision(
    repo="repo-a",
    number=1,
    title="Do the thing",
    project="proj-a",
    source="label",
    options=(),
    options_problems=(),
    labels=(),
):
    """One gathered decision as `needsyou.gather` returns it."""
    return {
        "repo": repo,
        "number": number,
        "title": title,
        "project": project,
        "source": source,
        "options": list(options),
        "options_problems": list(options_problems),
        "labels": list(labels),
    }


def base_inputs(**overrides):
    """Empty builder inputs: no evidence, so no items and a zero verdict."""
    params = {
        "now": T0,
        "agents": [],
        "tickets": [],
        "drive_view": dict(DRIVE),
        "doctor_view": None,
        "holds": {
            "loop": {"paused": False, "frozen": False, "reason": None, "since": None},
            "tickets": [],
            "area_locks": [],
        },
        "collected": {"decisions": [], "claims": set(), "failed_checks": {}, "urls": {}},
    }
    params.update(overrides)
    return params


def build(**overrides):
    """The section for `base_inputs` with overrides."""
    return needsyou.build_section(**base_inputs(**overrides))


def item_of(section, kind):
    """The single item of `kind` in the section, asserting exactly one."""
    found = [item for item in section["items"] if item["kind"] == kind]
    assert len(found) == 1, section["items"]
    return found[0]


class OptionsBlockStopsAtABlankLine(unittest.TestCase):
    def test_stops_at_the_first_blank_line(self):
        options, problems = needsyou.parse_options(
            "Options:\n1. first\n2. second\n\n1. not an option, a later list\n"
        )
        self.assertEqual([option["number"] for option in options], [1, 2])
        self.assertEqual(problems, [])


class ParseOptions(unittest.TestCase):
    """`needsyou.parse_options`: the one Options-block parser.

    Each decision item carries its result as `options`: a list of
    `{number, text, recommended}`; the second element names the data
    problems the block carried.
    """

    def test_a_normal_block_lists_each_option(self):
        options, problems = needsyou.parse_options(
            "Pick one.\n\nOptions:\n1. cache on disk\n2. cache in memory (recommended)\n3. no cache\n"
        )
        self.assertEqual(
            options,
            [
                {"number": 1, "text": "cache on disk", "recommended": False},
                {"number": 2, "text": "cache in memory", "recommended": True},
                {"number": 3, "text": "no cache", "recommended": False},
            ],
        )
        self.assertEqual(problems, [])

    def test_no_block_reads_an_empty_list(self):
        self.assertEqual(needsyou.parse_options("Just do it."), ([], []))
        self.assertEqual(needsyou.parse_options(""), ([], []))
        self.assertEqual(needsyou.parse_options(None), ([], []))
        self.assertEqual(needsyou.parse_options("Options:\n"), ([], []))

    def test_a_block_of_prose_reports_each_line(self):
        options, problems = needsyou.parse_options("Options:\nnotes, not options\n")
        self.assertEqual(options, [])
        self.assertEqual(problems, ["line 1 is not a numbered option; ignored"])

    def test_a_malformed_line_is_skipped_and_reported(self):
        options, problems = needsyou.parse_options("Options:\n1. \n2. real choice\n")
        self.assertEqual(
            options,
            [{"number": 2, "text": "real choice", "recommended": False}],
        )
        self.assertEqual(problems, ["line 1 is not a numbered option; ignored"])

    def test_a_block_survives_prose_before_the_blank_line(self):
        options, problems = needsyou.parse_options("Options:\n1. disk\nplease answer\n2. memory\n")
        self.assertEqual(
            [option["text"] for option in options],
            ["disk", "memory"],
        )
        self.assertEqual(problems, ["line 2 is not a numbered option; ignored"])

    def test_an_empty_option_is_rejected_and_reported(self):
        options, problems = needsyou.parse_options("Options:\n1. (recommended)\n")
        self.assertEqual(options, [])
        self.assertEqual(problems, ["option 1 has no text; ignored"])

    def test_more_than_six_lines_keeps_the_first_six(self):
        body = "Options:\n" + "".join(f"{number}. choice {number}\n" for number in range(1, 9))
        options, problems = needsyou.parse_options(body)
        self.assertEqual([option["number"] for option in options], [1, 2, 3, 4, 5, 6])
        self.assertEqual(len(problems), 1)

    def test_a_second_recommended_marker_loses_and_is_reported(self):
        options, problems = needsyou.parse_options(
            "Options:\n1. disk (recommended)\n2. memory (recommended)\n3. tape\n"
        )
        self.assertEqual([option["recommended"] for option in options], [True, False, False])
        self.assertEqual(len(problems), 1)

    def test_a_repeated_number_keeps_the_first_and_is_reported(self):
        options, problems = needsyou.parse_options("Options:\n1. disk\n1. memory\n")
        self.assertEqual([option["text"] for option in options], ["disk"])
        self.assertEqual(problems, ["option 1 repeats an earlier number; ignored"])

    def test_crlf_line_endings_parse(self):
        options, problems = needsyou.parse_options(
            "Pick one.\r\n\r\nOptions:\r\n1. disk\r\n2. memory (recommended)\r\n"
        )
        self.assertEqual(
            options,
            [
                {"number": 1, "text": "disk", "recommended": False},
                {"number": 2, "text": "memory", "recommended": True},
            ],
        )
        self.assertEqual(problems, [])

    def test_a_block_in_a_comment_counts_when_the_body_has_none(self):
        options, problems = needsyou.parse_options(
            "No block here.", "A maintainer asks:\n\nOptions:\n1. disk\n2. memory\n"
        )
        self.assertEqual(
            options,
            [
                {"number": 1, "text": "disk", "recommended": False},
                {"number": 2, "text": "memory", "recommended": False},
            ],
        )
        self.assertEqual(problems, [])

    def test_the_body_wins_over_a_later_comment(self):
        options, _ = needsyou.parse_options(
            "Options:\n1. body choice\n", "Options:\n1. comment choice\n"
        )
        self.assertEqual([option["text"] for option in options], ["body choice"])

    def test_hostile_text_is_stripped_from_option_text(self):
        options, problems = needsyou.parse_options(
            "Options:\n1. \x00disk\x07 \u202e(right to left)\n2. memory\x1b\n"
        )
        self.assertEqual([option["text"] for option in options], ["disk (right to left)", "memory"])
        self.assertEqual(problems, [])

    def test_paren_markers_and_case_variants_parse(self):
        options, _ = needsyou.parse_options("OPTIONS:\n1) disk (Recommended)\n2) memory\n")
        self.assertEqual(
            options,
            [
                {"number": 1, "text": "disk", "recommended": True},
                {"number": 2, "text": "memory", "recommended": False},
            ],
        )

    def test_a_stale_body_header_does_not_shadow_a_valid_comment_block(self):
        options, problems = needsyou.parse_options(
            "Options:\nnotes, not options\n",
            "A maintainer asks:\n\nOptions:\n1. disk\n2. memory\n",
        )
        self.assertEqual(
            [option["text"] for option in options],
            ["disk", "memory"],
        )
        self.assertEqual(problems, ["line 1 is not a numbered option; ignored"])

    def test_an_empty_body_block_does_not_shadow_a_valid_comment_block(self):
        options, problems = needsyou.parse_options(
            "Options:\n1. (recommended)\n",
            "Options:\n1. disk\n",
        )
        self.assertEqual([option["text"] for option in options], ["disk"])
        self.assertEqual(problems, ["option 1 has no text; ignored"])


class CleanTextContract(unittest.TestCase):
    """`needsyou.clean_text` strips what the web `cleanText` drops.

    The server pre-strips, so both displays agree today; this test
    pins the two literals against each other so the next edit cannot
    silently split server text from displayed text.
    """

    @staticmethod
    def _points(class_src):
        """The codepoints one `[...]` character class matches. Pure."""
        import re

        tokens: list[tuple[str, int]] = []
        pos = 0
        while pos < len(class_src):
            char = class_src[pos]
            if char == "\\":
                match = re.match(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(.).)", class_src[pos:])
                assert match is not None, class_src[pos:]
                if match.group(1) is not None:
                    tokens.append(("cp", int(match.group(1), 16)))
                elif match.group(2) is not None:
                    tokens.append(("cp", int(match.group(2), 16)))
                else:
                    tokens.append(("cp", ord(match.group(3))))
                pos += match.end()
            elif char == "-":
                tokens.append(("dash", 0))
                pos += 1
            else:
                tokens.append(("cp", ord(char)))
                pos += 1
        out = set()
        pos = 0
        while pos < len(tokens):
            if (
                tokens[pos][0] == "cp"
                and pos + 2 < len(tokens)
                and tokens[pos + 1][0] == "dash"
                and tokens[pos + 2][0] == "cp"
            ):
                out.update(range(tokens[pos][1], tokens[pos + 2][1] + 1))
                pos += 3
            elif tokens[pos][0] == "cp":
                out.add(tokens[pos][1])
                pos += 1
            else:
                raise AssertionError(f"stray dash in cleaner class: {class_src!r}")
        return out

    def test_the_server_and_web_cleaners_cover_the_same_ranges(self):
        import re

        fmt = (
            Path(__file__).resolve().parent.parent / "src" / "korapy" / "web" / "fmt.js"
        ).read_text(encoding="utf-8")
        match = re.search(r"function cleanText\(value\) \{.*?/\[(.*?)\]/g", fmt, re.S)
        self.assertIsNotNone(match, "web cleanText character class")
        assert match is not None
        pattern = needsyou._CLEAN_RE.pattern
        self.assertTrue(pattern.startswith("[") and pattern.endswith("]"))
        self.assertEqual(self._points(match.group(1)), self._points(pattern[1:-1]))

    def test_hostile_controls_strip_on_both_sides(self):
        for point in (0x00, 0x07, 0x1B, 0x7F, 0x80, 0x9F, 0x202E, 0x200F):
            self.assertEqual(needsyou.clean_text(f"a{chr(point)}b"), "ab", hex(point))
        fmt = (
            Path(__file__).resolve().parent.parent / "src" / "korapy" / "web" / "fmt.js"
        ).read_text(encoding="utf-8")
        for snippet in (
            "\\u0000-\\u0008",
            "\\u000B",
            "\\u000C",
            "\\u000E-\\u001F",
            "\\u007F",
            "\\u0080-\\u009F",
            "\\u202A-\\u202E",
            "\\u2066-\\u2069",
            "\\u200E",
            "\\u200F",
        ):
            self.assertIn(snippet, fmt, snippet)


class LimitCodes(unittest.TestCase):
    def test_limit_codes_name_caps_quotas_and_admission(self):
        from korapy import admission

        self.assertEqual(
            needsyou.LIMIT_CODES,
            {
                "cap",
                "quota",
                admission.PROJECT_CEILING,
                admission.REPO_CAP,
                admission.TOTAL_FULL,
                admission.RESERVE,
            },
        )

    def test_limit_codes_agree_with_the_drive_skip_codes(self):
        from korapy import admission, drivestate
        from korapy import drive

        self.assertEqual(
            needsyou.LIMIT_CODES,
            {
                drivestate.DAY_CAP_CODE,
                drivestate.QUOTA_CODE,
                admission.PROJECT_CEILING,
                admission.REPO_CAP,
                admission.TOTAL_FULL,
                admission.RESERVE,
            },
        )
        self.assertEqual(drive.DAY_CAP_CODE, drivestate.DAY_CAP_CODE)
        self.assertEqual(drive.QUOTA_CODE, drivestate.QUOTA_CODE)

    def test_every_limit_code_names_its_limit(self):
        for code in needsyou.LIMIT_CODES:
            self.assertIsInstance(needsyou.LIMIT_WORDS[code], str)
            self.assertTrue(needsyou.LIMIT_WORDS[code])


class DecisionItems(unittest.TestCase):
    def test_label_decision_names_the_label(self):
        section = build(
            collected={
                "decisions": [decision()],
                "claims": set(),
                "failed_checks": {},
                "urls": {("repo-a", 1): "https://example.com/repo-a/1"},
            }
        )
        got = item_of(section, "decision")
        self.assertEqual(
            got,
            {
                "kind": "decision",
                "project": "proj-a",
                "ref": "repo-a#1",
                "title": "Do the thing",
                "why": "The needs-decision label asks for a decision; the loop will not start it.",
                "do": "Answer on the ticket.",
                "since": None,
                "link": "#/t/repo-a/1",
                "url": "https://example.com/repo-a/1",
                "options": [],
                "options_problems": [],
                "labels": [],
            },
        )

    def test_decision_labels_ride_the_item(self):
        section = build(
            collected={
                "decisions": [decision(labels=["needs-decision", "security"])],
                "claims": set(),
                "failed_checks": {},
                "urls": {},
            }
        )
        got = item_of(section, "decision")
        self.assertEqual(got["labels"], ["needs-decision", "security"])

    def test_options_decision_counts_options(self):
        options = [
            option(1, "disk"),
            option(2, "memory", recommended=True),
            option(3, "tape"),
        ]
        section = build(
            collected={
                "decisions": [decision(source="options", options=options)],
                "claims": set(),
                "failed_checks": {},
            }
        )
        got = item_of(section, "decision")
        self.assertEqual(
            got["why"], "An Options block asks for a decision: 3 options, one recommended."
        )
        self.assertEqual(got["do"], "Answer on the ticket.")
        self.assertEqual(got["options"], options)
        self.assertEqual(got["options_problems"], [])

    def test_options_decision_without_a_recommendation(self):
        options = [option(1, "disk"), option(2, "memory")]
        section = build(
            collected={
                "decisions": [decision(source="options", options=options)],
                "claims": set(),
                "failed_checks": {},
            }
        )
        got = item_of(section, "decision")
        self.assertEqual(got["why"], "An Options block asks for a decision: 2 options.")
        self.assertEqual(got["options"], options)

    def test_options_problems_ride_the_item(self):
        options = [option(1, "disk")]
        section = build(
            collected={
                "decisions": [
                    decision(
                        source="options",
                        options=options,
                        options_problems=[
                            "option 2 is also marked recommended; the first marker wins"
                        ],
                    )
                ],
                "claims": set(),
                "failed_checks": {},
            }
        )
        got = item_of(section, "decision")
        self.assertEqual(
            got["options_problems"],
            ["option 2 is also marked recommended; the first marker wins"],
        )
        self.assertEqual(got["options"], options)

    def test_options_source_without_options_stays_unlisted(self):
        section = build(
            collected={
                "decisions": [decision(source="options")],
                "claims": set(),
                "failed_checks": {},
            }
        )
        self.assertEqual(section["items"], [])

    def test_unknown_sources_stay_unlisted(self):
        section = build(
            collected={
                "decisions": [decision(source="rumor")],
                "claims": set(),
                "failed_checks": {},
            }
        )
        self.assertEqual(section["items"], [])


class AgentLostItems(unittest.TestCase):
    def test_stale_agent_is_lost(self):
        section = build(agents=[agent_row(state="stale", derived="stalled")])
        got = item_of(section, "agent-lost")
        self.assertEqual(
            got,
            {
                "kind": "agent-lost",
                "project": "proj-a",
                "ref": "repo-a#1",
                "title": "Do the thing",
                "why": "The process is gone and no exit was recorded.",
                "do": "Resume it, or release the claim.",
                "since": T0 - 10,
                "link": "#/a/a1",
                "url": "",
            },
        )

    def test_a_claimed_ticket_says_so(self):
        section = build(
            agents=[agent_row(state="stale", derived="stalled")],
            collected={"decisions": [], "claims": {("repo-a", 1)}, "failed_checks": {}},
        )
        self.assertEqual(
            item_of(section, "agent-lost")["why"],
            "The process is gone and no exit was recorded."
            " The ticket is still claimed, so nothing else will pick it up.",
        )

    def test_live_and_finished_agents_are_not_lost(self):
        section = build(
            agents=[
                agent_row(agent_id="l1", state="live"),
                agent_row(agent_id="f1", state="finished", derived="finished"),
            ]
        )
        self.assertEqual(section["items"], [])


class AgentFailedItems(unittest.TestCase):
    def test_a_failed_exit_names_the_error(self):
        section = build(agents=[agent_row(state="finished", derived="failed")])
        got = item_of(section, "agent-failed")
        self.assertEqual(got["why"], "The worker exited with an error.")
        self.assertEqual(got["do"], "Fix the cause and resume, or release the claim.")
        self.assertEqual(got["link"], "#/a/a1")

    def test_a_timeout_names_the_timeout(self):
        section = build(agents=[agent_row(state="finished", derived="timed-out")])
        self.assertEqual(
            item_of(section, "agent-failed")["why"], "The worker ran past its timeout."
        )

    def test_a_clean_exit_is_not_failed(self):
        section = build(agents=[agent_row(state="finished", derived="finished")])
        self.assertEqual(section["items"], [])


class StuckItems(unittest.TestCase):
    def test_in_review_past_two_hours_is_stuck(self):
        section = build(
            tickets=[ticket_row(stage="in review", since=T0 - 9 * 3600)],
        )
        got = item_of(section, "stuck")
        self.assertEqual(
            got,
            {
                "kind": "stuck",
                "project": "proj-a",
                "ref": "repo-a#1",
                "title": "Do the thing",
                "why": "In 'in review' for 9 h; tickets usually leave 'in review' in under 2 h.",
                "do": "Open the ticket's timeline for the cause.",
                "since": T0 - 9 * 3600,
                "link": "#/t/repo-a/1",
                "url": "",
            },
        )

    def test_below_the_threshold_is_not_stuck(self):
        section = build(tickets=[ticket_row(stage="in review", since=T0 - 3600)])
        self.assertEqual(section["items"], [])

    def test_merged_rows_never_stick(self):
        section = build(tickets=[ticket_row(stage="merged", since=T0 - 30 * DAY)])
        self.assertEqual(section["items"], [])

    def test_a_missing_since_never_sticks(self):
        section = build(tickets=[ticket_row(stage="in review", since=None)])
        self.assertEqual(section["items"], [])

    def test_a_future_since_never_sticks(self):
        section = build(tickets=[ticket_row(stage="in review", since=T0 + 3600)])
        self.assertEqual(section["items"], [])


class CiFailedItems(unittest.TestCase):
    def test_shipping_without_an_agent_is_ci_failed(self):
        section = build(
            tickets=[ticket_row(stage="shipping", pull=9, since=T0 - 60)],
            collected={"decisions": [], "claims": set(), "failed_checks": {("repo-a", 1): None}},
        )
        got = item_of(section, "ci-failed")
        self.assertEqual(
            got,
            {
                "kind": "ci-failed",
                "project": "proj-a",
                "ref": "repo-a#1",
                "title": "Do the thing",
                "why": "Its checks failed and no agent is on the ticket.",
                "do": "Fix the failing checks, then merge the pull request.",
                "since": T0 - 60,
                "link": "#/t/repo-a/1",
                "url": "",
            },
        )

    def test_an_agent_on_the_ticket_clears_it(self):
        section = build(
            tickets=[ticket_row(stage="shipping", pull=9, since=T0 - 60)],
            agents=[agent_row(state="live")],
            collected={"decisions": [], "claims": set(), "failed_checks": {("repo-a", 1): None}},
        )
        self.assertEqual(section["items"], [])

    def test_a_non_shipping_ticket_is_not_ci_failed(self):
        section = build(
            tickets=[ticket_row(stage="in review", pull=9, since=T0 - 60)],
            collected={"decisions": [], "claims": set(), "failed_checks": {("repo-a", 1): None}},
        )
        self.assertEqual(section["items"], [])


class LimitBlockedItems(unittest.TestCase):
    def test_a_day_cap_wait_is_limit_blocked(self):
        section = build(
            tickets=[ticket_row()],
            drive_view=dict(
                DRIVE,
                waits=[
                    {
                        "ticket": "repo-a#1",
                        "code": "cap",
                        "reason": "repo-a#1: day cap reached (4 of 50 today), not started",
                    }
                ],
            ),
        )
        got = item_of(section, "limit-blocked")
        self.assertEqual(
            got,
            {
                "kind": "limit-blocked",
                "project": "proj-a",
                "ref": "repo-a#1",
                "title": "Do the thing",
                "why": "A limit said no: day cap reached (4 of 50 today), not started"
                " (the daily start cap).",
                "do": "Free the limit or wait for the reset.",
                "since": None,
                "link": "#/limits",
                "url": "",
            },
        )

    def test_quota_and_slot_codes_count_as_limits(self):
        from korapy import admission

        for code in (
            "quota",
            admission.TOTAL_FULL,
            admission.RESERVE,
            admission.REPO_CAP,
            admission.PROJECT_CEILING,
        ):
            section = build(
                tickets=[ticket_row()],
                drive_view=dict(
                    DRIVE,
                    waits=[{"ticket": "repo-a#1", "code": code, "reason": "repo-a#1: refused"}],
                ),
            )
            self.assertEqual(item_of(section, "limit-blocked")["ref"], "repo-a#1", code)

    def test_row_and_hold_codes_are_not_limits(self):
        for code in ("row", "hold", "blocked", "area", "claim", "skip"):
            section = build(
                tickets=[ticket_row()],
                drive_view=dict(
                    DRIVE,
                    waits=[{"ticket": "repo-a#1", "code": code, "reason": "repo-a#1: refused"}],
                ),
            )
            self.assertEqual(section["items"], [], code)

    def test_a_wait_for_an_unknown_ticket_stays_unlisted(self):
        section = build(
            tickets=[],
            drive_view=dict(
                DRIVE, waits=[{"ticket": "repo-a#9", "code": "cap", "reason": "repo-a#9: refused"}]
            ),
        )
        self.assertEqual(section["items"], [])


class DoctorItems(unittest.TestCase):
    def test_a_failing_row_is_a_doctor_item(self):
        section = build(
            doctor_view=[
                {"name": "deps:example", "status": "fail", "detail": "gone", "fix": "install it"}
            ]
        )
        got = item_of(section, "doctor")
        self.assertEqual(
            got,
            {
                "kind": "doctor",
                "project": None,
                "ref": "deps:example",
                "title": "deps:example",
                "why": "gone",
                "do": "install it",
                "since": None,
                "link": "#/limits",
                "url": "",
            },
        )

    def test_warn_and_ok_rows_are_not_doctor_items(self):
        section = build(
            doctor_view=[
                {"name": "a", "status": "warn", "detail": "d", "fix": "f"},
                {"name": "b", "status": "ok", "detail": "d", "fix": "f"},
            ]
        )
        self.assertEqual(section["items"], [])

    def test_a_broken_doctor_reading_is_not_an_item(self):
        for view in (None, ValueError("unreadable")):
            self.assertEqual(build(doctor_view=view)["items"], [])


class ItemUrls(unittest.TestCase):
    """Every item naming a ticket carries the forge address for it.

    The tracker adapter is the only code knowing the forge's URL
    shapes; `gather` carries each address through as `urls`, and
    every item kind naming a ticket reads it from there, cleaned
    like every external string. An item naming no check (doctor) or
    a ticket with no address on file reads `""`, never a guess.
    """

    def test_every_ticket_kind_carries_its_address(self):
        section = build(
            agents=[agent_row(state="stale", derived="stalled")],
            tickets=[
                ticket_row(number=1, stage="in review", since=T0 - 9 * 3600),
                ticket_row(number=2, stage="shipping", pull=9, since=T0 - 60),
            ],
            drive_view=dict(
                DRIVE,
                waits=[{"ticket": "repo-a#1", "code": "cap", "reason": "repo-a#1: refused"}],
            ),
            collected={
                "decisions": [decision()],
                "claims": set(),
                "failed_checks": {("repo-a", 2): None},
                "urls": {
                    ("repo-a", 1): "https://example.com/repo-a/1",
                    ("repo-a", 2): "https://example.com/repo-a/2",
                },
            },
        )
        by_kind = {}
        for item in section["items"]:
            by_kind.setdefault(item["kind"], []).append(item)
        self.assertEqual(
            {item["ref"]: item["url"] for item in by_kind["decision"]},
            {"repo-a#1": "https://example.com/repo-a/1"},
        )
        self.assertEqual(
            {item["ref"]: item["url"] for item in by_kind["agent-lost"]},
            {"repo-a#1": "https://example.com/repo-a/1"},
        )
        self.assertEqual(
            {item["ref"]: item["url"] for item in by_kind["stuck"]},
            {"repo-a#1": "https://example.com/repo-a/1"},
        )
        self.assertEqual(
            {item["ref"]: item["url"] for item in by_kind["ci-failed"]},
            {"repo-a#2": "https://example.com/repo-a/2"},
        )
        self.assertEqual(
            {item["ref"]: item["url"] for item in by_kind["limit-blocked"]},
            {"repo-a#1": "https://example.com/repo-a/1"},
        )

    def test_a_hostile_address_is_cleaned(self):
        section = build(
            tickets=[ticket_row(stage="in review", since=T0 - 9 * 3600)],
            collected={
                "decisions": [],
                "claims": set(),
                "failed_checks": {},
                "urls": {("repo-a", 1): "https://example.com/\x00repo-a/1\u202e"},
            },
        )
        self.assertEqual(item_of(section, "stuck")["url"], "https://example.com/repo-a/1")

    def test_a_ticket_with_no_address_reads_empty(self):
        section = build(
            tickets=[ticket_row(stage="in review", since=T0 - 9 * 3600)],
            collected={"decisions": [], "claims": set(), "failed_checks": {}},
        )
        self.assertEqual(item_of(section, "stuck")["url"], "")


class EmptyList(unittest.TestCase):
    def test_no_evidence_reads_an_empty_list_and_a_clear_verdict(self):
        section = build()
        self.assertEqual(section["items"], [])
        self.assertEqual(
            section["verdict"],
            {
                "needs_you": 0,
                "running": 0,
                "waiting": 0,
                "held": 0,
                "sentence": "Nothing needs you (0 running, 0 waiting, 0 held).",
            },
        )


class VerdictCounts(unittest.TestCase):
    def test_the_sentence_counts_every_kind(self):
        section = build(
            agents=[agent_row(state="live"), agent_row(agent_id="s1", state="stale")],
            tickets=[ticket_row()],
            drive_view=dict(
                DRIVE,
                waits=[{"ticket": "repo-a#1", "code": "cap", "reason": "repo-a#1: refused"}],
            ),
            holds={
                "loop": {"paused": True, "frozen": False, "reason": "r", "since": T0 - 1},
                "tickets": [
                    {
                        "ref": "repo-a#2",
                        "project": "proj-a",
                        "by": None,
                        "since": None,
                        "reason": None,
                    }
                ],
                "area_locks": [],
            },
        )
        self.assertEqual(section["verdict"]["needs_you"], 2)
        self.assertEqual(section["verdict"]["running"], 1)
        self.assertEqual(section["verdict"]["waiting"], 1)
        self.assertEqual(section["verdict"]["held"], 2)
        self.assertEqual(
            section["verdict"]["sentence"], "2 things need you (1 running, 1 waiting, 2 held)."
        )

    def test_one_item_reads_singular(self):
        section = build(agents=[agent_row(state="stale", derived="stalled")])
        self.assertEqual(
            section["verdict"]["sentence"], "1 thing needs you (0 running, 0 waiting, 0 held)."
        )

    def test_an_unknown_loop_counts_no_hold(self):
        section = build(
            holds={
                "loop": dict(dashboard_mod.UNKNOWN_LOOP),
                "tickets": "unknown",
                "area_locks": "unknown",
            }
        )
        self.assertEqual(section["verdict"]["held"], 0)


class ShortToTrackerJoins(unittest.TestCase):
    """Ticket 970: joins resolve through the short-to-tracker maps.

    Agent rows key under the registry short spelling while claims,
    failed checks and ticket rows key under the tracker spelling. The
    joins resolve through `repomaps.project_tracker_key`, so a short
    repo still matches its tracker-spelled store row.
    """

    @staticmethod
    def maps():
        return {"proj-a": {"short-a": "owner/repo-a"}}

    def test_stale_agent_on_a_short_matches_a_tracker_claim(self):
        section = build(
            agents=[
                agent_row(
                    repo="short-a",
                    number=1,
                    state="stale",
                    derived="stalled",
                )
            ],
            collected={
                "decisions": [],
                "claims": {("owner/repo-a", 1)},
                "failed_checks": {},
            },
            repo_maps=self.maps(),
        )
        self.assertIn("still claimed", item_of(section, "agent-lost")["why"])

    def test_a_live_agent_on_a_short_clears_a_tracker_ci_failed(self):
        section = build(
            tickets=[
                ticket_row(
                    repo="owner/repo-a",
                    number=1,
                    stage="shipping",
                    pull=9,
                    since=T0 - 60,
                )
            ],
            agents=[agent_row(repo="short-a", number=1, state="live")],
            collected={
                "decisions": [],
                "claims": set(),
                "failed_checks": {("owner/repo-a", 1): None},
            },
            repo_maps=self.maps(),
        )
        self.assertEqual([item for item in section["items"] if item["kind"] == "ci-failed"], [])

    def test_a_projectless_agent_on_a_shared_short_never_guesses(self):
        maps = {
            "proj-a": {"short-a": "owner/repo-a"},
            "proj-b": {"short-a": "owner/other"},
        }
        section = build(
            agents=[
                agent_row(
                    repo="short-a",
                    number=1,
                    state="stale",
                    derived="stalled",
                    project=None,
                )
            ],
            collected={
                "decisions": [],
                "claims": {("owner/repo-a", 1)},
                "failed_checks": {},
            },
            repo_maps=maps,
        )
        self.assertNotIn("still claimed", item_of(section, "agent-lost")["why"])


class SectionErrors(unittest.TestCase):
    def test_broken_sections_skip_their_kinds_but_keep_the_rest(self):
        section = build(
            agents={"error": "registry unreadable"},
            tickets={"error": "store unreadable"},
            drive_view={"error": "journal unreadable"},
            doctor_view=ValueError("record unreadable"),
        )
        self.assertEqual(section["items"], [])
        self.assertEqual(section["verdict"]["needs_you"], 0)

    def test_a_broken_collection_errors_the_section(self):
        section = build(collected=ValueError("store unreadable"))
        self.assertEqual(section, {"error": "needs-you inputs unreadable: store unreadable"})

    def test_a_garbage_section_reads_an_error_body(self):
        section = build(tickets="tickets")
        self.assertEqual(set(section), {"error"})


class GatherWiring(unittest.TestCase):
    """`gather` reads every registered project with no project set.

    The live path `collect_kwargs` runs: board rows across two
    projects, the needs-decision label and the Options block behind
    decisions, open rows only, and no `KORAPY_PROJECT` anywhere.
    """

    def setUp(self):
        import os
        import tempfile
        from unittest import mock

        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-needsyou-"))
        env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
        env.update(
            KORAPY_STATE=os.path.join(self.tmp, "state"),
            KORAPY_SESSIONS=os.path.join(self.tmp, "sessions"),
            KORAPY_CONFIG=os.path.join(self.tmp, "config"),
            KORAPY_CACHE=os.path.join(self.tmp, "cache"),
        )
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))

    def write_host(self):
        import os

        from korapy import settings

        config = os.path.join(os.environ["KORAPY_CONFIG"], settings.HOST_CONFIG_NAME)
        os.makedirs(os.path.dirname(config), exist_ok=True)
        with open(config, "w", encoding="utf-8") as handle:
            handle.write("[admission]\ntotal_cap = 4\n")

    def write_project(self, name, short, tracker):
        import os

        from korapy import projects, settings

        root = os.path.join(self.tmp, "roots", name)
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, settings.PROJECT_FILE), "w", encoding="utf-8") as handle:
            handle.write(
                f'[[repo]]\nname = "{short}"\ntracker.repo = "{tracker}"\n'
                'tracker.operators = ["op"]\n'
            )
        directory = projects.projects_dir()
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{name}.toml"), "w", encoding="utf-8") as handle:
            handle.write(f'name = "{name}"\nunit_prefix = "{name}-"\nroot = "{root}"\nfloor = 0\n')

    def seed_store(self):
        from korapy import board

        with board.open_store() as store:
            store.upsert_item(
                board.Item(
                    repo="owner/repo-a",
                    number=1,
                    kind="issue",
                    title="Pick a cache",
                    body="Options:\n1. disk\n2. memory\n",
                    state="open",
                    author="op",
                    labels=[],
                    priority="",
                    assignees=[],
                    url="",
                    tracker_updated_at=T0,
                    fetched_at=T0,
                    confidence=board.CONFIRMED,
                    external=False,
                    extra={},
                    agent="",
                    status="",
                    from_fork=False,
                ),
                operators=["op"],
                now=T0,
            )
            store.upsert_item(
                board.Item(
                    repo="owner/repo-b",
                    number=7,
                    kind="issue",
                    title="Choose the queue",
                    body="",
                    state="open",
                    author="op",
                    labels=["needs-decision"],
                    priority="",
                    assignees=[],
                    url="",
                    tracker_updated_at=T0,
                    fetched_at=T0,
                    confidence=board.CONFIRMED,
                    external=False,
                    extra={},
                    agent="",
                    status="",
                    from_fork=False,
                ),
                operators=["op"],
                now=T0,
            )
            store.upsert_item(
                board.Item(
                    repo="owner/repo-a",
                    number=2,
                    kind="issue",
                    title="Closed choice",
                    body="",
                    state="closed",
                    author="op",
                    labels=["needs-decision"],
                    priority="",
                    assignees=[],
                    url="",
                    tracker_updated_at=T0,
                    fetched_at=T0,
                    confidence=board.CONFIRMED,
                    external=False,
                    extra={},
                    agent="",
                    status="",
                    from_fork=False,
                ),
                operators=["op"],
                now=T0,
            )

    def test_gather_reads_both_projects_with_no_project_set(self):
        import os

        from korapy import needsyou

        self.assertNotIn("KORAPY_PROJECT", os.environ)
        self.write_host()
        self.write_project("proj-a", "repo-a", "owner/repo-a")
        self.write_project("proj-b", "repo-b", "owner/repo-b")
        self.seed_store()
        found = needsyou.gather()
        self.assertEqual(
            {(row["project"], row["ref"]) for row in found["decisions"]},
            {("proj-a", "owner/repo-a#1"), ("proj-b", "owner/repo-b#7")},
        )
        self.assertEqual(found["failed_checks"], {})

    def test_gather_carries_the_ticket_labels_on_decisions(self):
        from korapy import needsyou

        self.write_host()
        self.write_project("proj-a", "repo-a", "owner/repo-a")
        self.write_project("proj-b", "repo-b", "owner/repo-b")
        self.seed_store()
        found = needsyou.gather()
        by_ref = {row["ref"]: row for row in found["decisions"]}
        self.assertEqual(by_ref["owner/repo-a#1"]["labels"], [])
        self.assertEqual(by_ref["owner/repo-b#7"]["labels"], ["needs-decision"])

    def test_gather_without_a_store_reads_no_decisions(self):
        from korapy import needsyou

        self.write_host()
        found = needsyou.gather()
        self.assertEqual(found["decisions"], [])

    def test_gather_closes_the_store_it_opens_itself(self):
        import sqlite3
        from unittest import mock

        from korapy import board, needsyou

        self.write_host()
        self.seed_store()
        seen = []
        real_open = board.open_store

        def capture(*args, **kwargs):
            store = real_open(*args, **kwargs)
            seen.append(store)
            return store

        with mock.patch.object(board, "open_store", side_effect=capture):
            found = needsyou.gather(project_by_repo={})
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(found["decisions"]), 2)
        with self.assertRaises(sqlite3.ProgrammingError):
            seen[0].poll_snapshot()

    def test_a_claim_error_fails_the_collection(self):
        from korapy import board, needsyou

        class BreakingStore:
            def items(self, state=None):
                return [
                    board.Item(
                        repo="owner/repo-a",
                        number=1,
                        kind="issue",
                        title="Pick a cache",
                        body="",
                        state="open",
                        author="op",
                        labels=["needs-decision"],
                        priority="",
                        assignees=[],
                        url="",
                        tracker_updated_at=T0,
                        fetched_at=T0,
                        confidence=board.CONFIRMED,
                        external=False,
                        extra={},
                        agent="",
                        status="",
                        from_fork=False,
                    )
                ]

            def claim_of(self, repo, number):
                raise board.StoreError("claims unreadable")

            def claims_all(self):
                raise board.StoreError("claims unreadable")

        with self.assertRaises(board.StoreError):
            needsyou.gather(store=BreakingStore())


class GatherComments(unittest.TestCase):
    """`gather` reads the Options block from the body, then comments."""

    def store(self, body=""):
        from korapy import board

        class FakeStore:
            def items(self, state=None):
                return [
                    board.Item(
                        repo="owner/repo-a",
                        number=1,
                        kind="issue",
                        title="Pick a cache",
                        body=body,
                        state="open",
                        author="op",
                        labels=[],
                        priority="",
                        assignees=[],
                        url="",
                        tracker_updated_at=T0,
                        fetched_at=T0,
                        confidence=board.CONFIRMED,
                        external=False,
                        extra={},
                        agent="",
                        status="",
                        from_fork=False,
                    )
                ]

            def claim_of(self, repo, number):
                return None

            def claims_all(self):
                return {}

        return FakeStore()

    def test_a_block_in_a_comment_counts_when_the_body_has_none(self):
        from korapy import needsyou

        found = needsyou.gather(
            store=self.store(),
            project_by_repo={"owner/repo-a": "proj-a"},
            comments_for=lambda repo, number: (
                "A maintainer asks:\n\nOptions:\n1. disk\n2. memory\n",
            ),
        )
        self.assertEqual(len(found["decisions"]), 1)
        row = found["decisions"][0]
        self.assertEqual(row["source"], "options")
        self.assertEqual(
            row["options"],
            [
                {"number": 1, "text": "disk", "recommended": False},
                {"number": 2, "text": "memory", "recommended": False},
            ],
        )
        self.assertEqual(row["options_problems"], [])

    def test_the_body_wins_over_a_comment(self):
        from korapy import needsyou

        found = needsyou.gather(
            store=self.store("Options:\n1. body choice\n"),
            project_by_repo={"owner/repo-a": "proj-a"},
            comments_for=lambda repo, number: ("Options:\n1. comment choice\n",),
        )
        self.assertEqual(
            [option["text"] for option in found["decisions"][0]["options"]],
            ["body choice"],
        )

    def test_no_comment_reader_reads_the_body_only(self):
        from korapy import needsyou

        found = needsyou.gather(
            store=self.store(),
            project_by_repo={"owner/repo-a": "proj-a"},
        )
        self.assertEqual(found["decisions"], [])

    def test_a_throwing_comment_reader_propagates(self):
        from korapy import needsyou

        def comments_for(repo, number):
            raise RuntimeError("tracker unreachable")

        with self.assertRaises(RuntimeError):
            needsyou.gather(
                store=self.store("Options:\n1. body choice\n"),
                project_by_repo={"owner/repo-a": "proj-a"},
                comments_for=comments_for,
            )

    def test_a_wrong_typed_comment_return_raises(self):
        from korapy import needsyou

        with self.assertRaises(TypeError):
            needsyou.gather(
                store=self.store("Options:\n1. body choice\n"),
                project_by_repo={"owner/repo-a": "proj-a"},
                comments_for=lambda repo, number: "Options:\n1. comment choice\n",
            )

    def test_a_stale_body_header_does_not_shadow_a_comment_block(self):
        from korapy import needsyou

        found = needsyou.gather(
            store=self.store("Options:\nnotes, not options\n"),
            project_by_repo={"owner/repo-a": "proj-a"},
            comments_for=lambda repo, number: ("Options:\n1. comment choice\n",),
        )
        self.assertEqual(len(found["decisions"]), 1)
        self.assertEqual(
            [option["text"] for option in found["decisions"][0]["options"]],
            ["comment choice"],
        )
        self.assertEqual(
            found["decisions"][0]["options_problems"],
            ["line 1 is not a numbered option; ignored"],
        )


class GatherUrls(unittest.TestCase):
    """`gather` carries each ticket's forge address through as `urls`."""

    def store(self, *items):
        from korapy import board

        class FakeStore:
            def items(self, state=None):
                return list(items)

            def claim_of(self, repo, number):
                return None

            def claims_all(self):
                return {}

        return FakeStore()

    def item(self, number, state="open", labels=(), body="", url=""):
        from korapy import board

        return board.Item(
            repo="owner/repo-a",
            number=number,
            kind="issue",
            title="Pick a cache",
            body=body,
            state=state,
            author="op",
            labels=list(labels),
            priority="",
            assignees=[],
            url=url,
            tracker_updated_at=T0,
            fetched_at=T0,
            confidence=board.CONFIRMED,
            external=False,
            extra={},
            agent="",
            status="",
            from_fork=False,
        )

    def test_open_and_closed_tickets_contribute_addresses(self):
        from korapy import needsyou

        found = needsyou.gather(
            store=self.store(
                self.item(
                    1,
                    labels=["needs-decision"],
                    url="https://example.com/owner/repo-a/1",
                ),
                self.item(2, state="closed", url="https://example.com/owner/repo-a/2"),
            ),
            project_by_repo={"owner/repo-a": "proj-a"},
        )
        self.assertEqual(
            found["urls"],
            {
                ("owner/repo-a", 1): "https://example.com/owner/repo-a/1",
                ("owner/repo-a", 2): "https://example.com/owner/repo-a/2",
            },
        )
        self.assertEqual([row["number"] for row in found["decisions"]], [1])

    def test_a_hostile_address_is_cleaned(self):
        from korapy import needsyou

        found = needsyou.gather(
            store=self.store(
                self.item(
                    1,
                    labels=["needs-decision"],
                    url="https://example.com/\x00owner/repo-a/1\u202e",
                )
            ),
            project_by_repo={"owner/repo-a": "proj-a"},
        )
        self.assertEqual(found["urls"], {("owner/repo-a", 1): "https://example.com/owner/repo-a/1"})

    def test_a_malformed_only_block_with_no_label_lists_nothing(self):
        from korapy import needsyou

        found = needsyou.gather(
            store=self.store(self.item(1, body="Options:\n1. (recommended)\n")),
            project_by_repo={"owner/repo-a": "proj-a"},
        )
        self.assertEqual(found["decisions"], [])


class NeedsYouBuild(unittest.TestCase):
    def test_build_carries_a_ready_section(self):
        rows = view((entry("a1"), "live"))
        resources = snapshot.resources_section(
            rows,
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            lambda *args: None,
            live_by_owner={"proj-a": ["a1"]},
            project_names={"proj-a"},
        )
        doc = snapshot.build(
            T0,
            HOST,
            rows,
            quota_view(),
            config(),
            usage,
            copy.deepcopy(DRIVE),
            resources_view=resources,
            tickets_view=[],
            needsyou_view={"decisions": [], "claims": set(), "failed_checks": {}},
        )
        self.assertEqual(doc["schema_version"], snapshot.SCHEMA_VERSION)
        self.assertEqual(doc["needs_you"]["items"], [])
        self.assertEqual(
            doc["needs_you"]["verdict"],
            {
                "needs_you": 0,
                "running": 1,
                "waiting": 0,
                "held": 0,
                "sentence": "Nothing needs you (1 running, 0 waiting, 0 held).",
            },
        )

    def test_build_without_a_collection_reads_no_decisions(self):
        rows = view((entry("a1"), "live"))
        resources = snapshot.resources_section(
            rows,
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            lambda *args: None,
            live_by_owner={"proj-a": ["a1"]},
            project_names={"proj-a"},
        )
        doc = snapshot.build(
            T0,
            HOST,
            rows,
            quota_view(),
            config(),
            usage,
            copy.deepcopy(DRIVE),
            resources_view=resources,
            tickets_view=[],
        )
        self.assertEqual(doc["needs_you"]["items"], [])

    def test_a_failed_quota_build_is_never_a_needs_you_item(self):
        doc = snapshot.build(
            T0,
            HOST,
            view((entry("a1"), "live")),
            ValueError("quota unreadable"),
            config(),
            usage,
            copy.deepcopy(DRIVE),
            resources_view=ValueError("limits unreadable"),
            tickets_view=[],
            needsyou_view={"decisions": [], "claims": set(), "failed_checks": {}},
        )
        self.assertEqual(doc["needs_you"]["items"], [])
        self.assertNotIn("quota", json.dumps(doc["needs_you"]))


class FixtureContract(ServeCase):
    """The committed fixture carries a needs-you section the API serves."""

    @staticmethod
    def fixture():
        root = Path(__file__).resolve().parent.parent
        with open(root / "docs" / "assets" / "dashboard-fixture.json", encoding="utf-8") as handle:
            return json.load(handle)

    def served(self, doc):
        from korapy import serve

        server, _ = self.start_server(serve.fixture_build(self.write_fixture(doc)))
        status, _, body = self.fetch(server, "GET", "/v1/snapshot")
        self.assertEqual(status, 200)
        return json.loads(body)

    @staticmethod
    def write_fixture(doc):
        import tempfile

        tmp = tempfile.NamedTemporaryFile(
            prefix="korapy-needsyou-fixture-", suffix=".json", delete=False, mode="w"
        )
        json.dump(doc, tmp)
        tmp.close()
        return tmp.name

    def test_fixture_schema_matches_the_snapshot_module(self):
        self.assertEqual(self.fixture()["schema_version"], snapshot.SCHEMA_VERSION)

    def test_fixture_needs_you_covers_every_kind(self):
        doc = self.fixture()
        kinds = {item["kind"] for item in doc["needs_you"]["items"]}
        self.assertEqual(kinds, set(needsyou.KINDS))

    def test_fixture_rows_keep_the_documented_types(self):
        items = self.fixture()["needs_you"]["items"]
        self.assertTrue(items)
        for item in items:
            self.assertEqual(
                set(item) - {"options", "options_problems", "labels"},
                {"kind", "project", "ref", "title", "why", "do", "since", "link", "url"},
                item.get("ref"),
            )
            if item["kind"] == "decision":
                self.assertIsInstance(item["labels"], list)
                self.assertTrue(all(isinstance(label, str) for label in item["labels"]))
                self.assertIsInstance(item["options"], list)
                self.assertTrue(item["options"])
                for option in item["options"]:
                    self.assertEqual(set(option), {"number", "text", "recommended"})
                    self.assertIsInstance(option["number"], int)
                    self.assertIsInstance(option["text"], str)
                    self.assertTrue(option["text"])
                    self.assertIsInstance(option["recommended"], bool)
                self.assertIsInstance(item["options_problems"], list)
            self.assertIn(item["kind"], needsyou.KINDS)
            self.assertTrue(item["project"] is None or isinstance(item["project"], str))
            self.assertIsInstance(item["ref"], str)
            self.assertTrue(item["ref"])
            if item["kind"] == "doctor":
                self.assertIsNone(item["project"])
            else:
                self.assertIn("#", item["ref"])
            self.assertIsInstance(item["title"], str)
            self.assertTrue(item["title"])
            self.assertIsInstance(item["why"], str)
            self.assertTrue(item["why"])
            self.assertIsInstance(item["do"], str)
            self.assertTrue(item["do"])
            self.assertTrue(item["since"] is None or isinstance(item["since"], (int, float)))
            self.assertNotIsInstance(item["since"], bool)
            self.assertIsInstance(item["link"], str)
            self.assertTrue(item["link"].startswith("#/"))
            self.assertIsInstance(item["url"], str)
            if item["kind"] == "doctor":
                self.assertEqual(item["url"], "")
            else:
                self.assertTrue(item["url"], item.get("ref"))
        verdict = self.fixture()["needs_you"]["verdict"]
        self.assertEqual(set(verdict), {"needs_you", "running", "waiting", "held", "sentence"})
        for key in ("needs_you", "running", "waiting", "held"):
            self.assertIsInstance(verdict[key], int)
        self.assertIsInstance(verdict["sentence"], str)
        self.assertTrue(verdict["sentence"])
        self.assertEqual(verdict["needs_you"], len(items))

    def test_served_snapshot_carries_the_fixture_needs_you(self):
        self.assertEqual(self.served(self.fixture())["needs_you"], self.fixture()["needs_you"])

    def test_healthy_doc_contract(self):
        needs_you = self.served(healthy_doc())["needs_you"]
        self.assertEqual(set(needs_you), {"items", "verdict"})


class FullServerWithoutAProject(ServeCase):
    """The real server builds needs-you with no project set, over two projects."""

    def test_collect_builds_needs_you_across_projects(self):
        import os
        import tempfile
        from unittest import mock

        from korapy import board, projects, settings, snapshot as snapshot_mod, units

        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-needsyou-live-"))
        env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
        env.update(
            KORAPY_STATE=os.path.join(tmp, "state"),
            KORAPY_SESSIONS=os.path.join(tmp, "sessions"),
            KORAPY_CONFIG=os.path.join(tmp, "config"),
            KORAPY_CACHE=os.path.join(tmp, "cache"),
        )
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(units, "list_units", return_value=[]),
        ):
            self.assertNotIn("KORAPY_PROJECT", os.environ)
            config_path = os.path.join(env["KORAPY_CONFIG"], settings.HOST_CONFIG_NAME)
            os.makedirs(os.path.dirname(config_path), exist_ok=True)
            with open(config_path, "w", encoding="utf-8") as handle:
                handle.write("[admission]\ntotal_cap = 4\n")
            for name, short, tracker in (
                ("proj-a", "repo-a", "owner/repo-a"),
                ("proj-b", "repo-b", "owner/repo-b"),
            ):
                root = os.path.join(tmp, "roots", name)
                os.makedirs(root, exist_ok=True)
                with open(
                    os.path.join(root, settings.PROJECT_FILE), "w", encoding="utf-8"
                ) as handle:
                    handle.write(
                        f'[[repo]]\nname = "{short}"\ntracker.repo = "{tracker}"\n'
                        'tracker.operators = ["op"]\n'
                    )
                directory = projects.projects_dir()
                os.makedirs(directory, exist_ok=True)
                with open(os.path.join(directory, f"{name}.toml"), "w", encoding="utf-8") as handle:
                    handle.write(
                        f'name = "{name}"\nunit_prefix = "{name}-"\nroot = "{root}"\nfloor = 0\n'
                    )
            with board.open_store() as store:
                store.upsert_item(
                    board.Item(
                        repo="owner/repo-a",
                        number=1,
                        kind="issue",
                        title="Pick a cache",
                        body="",
                        state="open",
                        author="op",
                        labels=["needs-decision"],
                        priority="",
                        assignees=[],
                        url="",
                        tracker_updated_at=T0,
                        fetched_at=T0,
                        confidence=board.CONFIRMED,
                        external=False,
                        extra={},
                        agent="",
                        status="",
                        from_fork=False,
                    ),
                    operators=["op"],
                    now=T0,
                )
            kwargs = snapshot_mod.collect_kwargs()
            doc = snapshot_mod.build(**kwargs)
        self.assertNotIn("error", doc["needs_you"])
        refs = {(item["project"], item["ref"]) for item in doc["needs_you"]["items"]}
        self.assertIn(("proj-a", "owner/repo-a#1"), refs)


if __name__ == "__main__":
    unittest.main()
