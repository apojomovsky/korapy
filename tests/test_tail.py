"""Activity lines for both runtime event formats, and `show` over a file.

Offline: every session file is a temp file written by the test.
"""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from korapy.runtimes import tail


def entry(role, *content):
    return json.dumps({"type": "message", "message": {"role": role, "content": list(content)}})


CALL = {
    "type": "toolCall",
    "name": "bash",
    "intent": "Running the suite",
    "arguments": {"command": "make test"},
}
SAID = {"type": "text", "text": "Tests pass.\nOpening the PR."}


class RenderOmp(unittest.TestCase):
    def test_a_tool_call_shows_its_intent_and_arguments(self):
        self.assertEqual(
            tail.render(entry("assistant", CALL)),
            ['-> Running the suite | {"command": "make test"}'],
        )

    def test_a_tool_call_without_intent_shows_its_name(self):
        bare = {"type": "toolCall", "name": "read", "arguments": {}}
        self.assertEqual(tail.render(entry("assistant", bare)), ["-> read | {}"])

    def test_assistant_text_is_one_line(self):
        self.assertEqual(tail.render(entry("assistant", SAID)), ["   Tests pass. Opening the PR."])

    def test_blank_text_is_left_out(self):
        self.assertEqual(tail.render(entry("assistant", {"type": "text", "text": "  "})), [])
        self.assertEqual(tail.render(entry("assistant", {"type": "text", "text": None})), [])

    def test_thinking_tool_results_and_the_prompt_are_left_out(self):
        self.assertEqual(tail.render(entry("assistant", {"type": "thinking", "thinking": "x"})), [])
        self.assertEqual(tail.render(entry("toolResult", {"type": "text", "text": "out"})), [])
        self.assertEqual(tail.render(entry("user", {"type": "text", "text": "prompt"})), [])

    def test_lines_that_are_not_messages_are_skipped(self):
        for line in (
            "",
            "not json",
            "[]",
            "null",
            json.dumps({"type": "custom", "data": {}}),
            json.dumps({"message": {"role": "assistant", "content": "plain"}}),
            json.dumps({"message": {"role": "assistant", "content": [None, 3]}}),
        ):
            self.assertEqual(tail.render(line), [], line)

    def test_a_500_char_message_survives_whole(self):
        long = {"type": "text", "text": "y" * 500}
        self.assertEqual(tail.render(entry("assistant", long)), ["   " + "y" * 500])

    def test_a_message_past_the_says_width_cuts_on_a_word_boundary(self):
        full = "word " * 500
        (row,) = tail.render(entry("assistant", {"type": "text", "text": full}))
        text = row[3:]
        self.assertTrue(text.endswith(tail.SAYS_MARK), text[-10:])
        self.assertLessEqual(len(text), tail.SAYS_WIDTH + 1)
        self.assertTrue(full.startswith(text[: -len(tail.SAYS_MARK)]))
        self.assertEqual(full[len(text) - len(tail.SAYS_MARK)], " ")


class Show(unittest.TestCase):
    def path(self, *lines, tail_text=""):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        handle.write("".join(line + "\n" for line in lines) + tail_text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def said(self, text):
        return entry("assistant", {"type": "text", "text": text})

    def test_only_the_last_entries_are_shown(self):
        path = self.path(self.said("one"), self.said("two"), self.said("three"))
        out = io.StringIO()
        tail.show(path, last=2, out=out)
        self.assertEqual(out.getvalue(), "   two\n   three\n")

    def test_last_zero_shows_nothing_and_no_last_shows_all(self):
        path = self.path(self.said("one"), self.said("two"))
        out = io.StringIO()
        tail.show(path, last=0, out=out)
        self.assertEqual(out.getvalue(), "")
        tail.show(path, out=out)
        self.assertEqual(out.getvalue(), "   one\n   two\n")

    def test_the_offset_moves_past_complete_lines_only(self):
        path = self.path(self.said("one"), tail_text=self.said("half"))
        out = io.StringIO()
        offset = tail.show(path, out=out)
        self.assertEqual(out.getvalue(), "   one\n")
        self.assertEqual(offset, len(self.said("one").encode()) + 1)

    def test_a_later_call_from_the_offset_picks_up_new_lines_only(self):
        path = self.path(self.said("one"))
        out = io.StringIO()
        offset = tail.show(path, out=out)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(self.said("two") + "\n")
        tail.show(path, out=out, offset=offset)
        self.assertEqual(out.getvalue(), "   one\n   two\n")

    def test_both_formats_can_be_read_from_one_file(self):
        path = self.path(
            self.said("omp says"),
            mline("run.output.delta", {"text": "muse says"}),
        )
        out = io.StringIO()
        tail.show(path, out=out)
        self.assertEqual(out.getvalue(), "   omp says\n   muse says\n")


def mline(payload_type, payload=None, sequence=1):
    return json.dumps(
        {"payload_type": payload_type, "payload": payload or {}, "sequence": sequence}
    )


class RenderMuse(unittest.TestCase):
    def test_a_started_run_shows_the_prompt(self):
        line = mline("run.lifecycle.started", {"prompt": "Do the thing."})
        self.assertEqual(tail.render(line), ["   Do the thing."])

    def test_a_started_run_without_a_prompt_shows_nothing(self):
        for payload in ({}, {"prompt": "  "}, {"prompt": None}, {"prompt": 5}):
            with self.subTest(payload=payload):
                self.assertEqual(tail.render(mline("run.lifecycle.started", payload)), [])

    def test_output_deltas_show_text_as_one_line(self):
        line = mline("run.output.delta", {"text": "Working\non it."})
        self.assertEqual(tail.render(line), ["   Working on it."])

    def test_a_completed_run_shows_its_final_text(self):
        line = mline(
            "run.terminal.completed",
            {"terminal": "completed", "reason": "done", "text": "All green."},
        )
        self.assertEqual(tail.render(line), ["   All green."])

    def test_a_completed_run_without_text_shows_nothing(self):
        line = mline("run.terminal.completed", {"terminal": "completed", "reason": "done"})
        self.assertEqual(tail.render(line), [])

    def test_usage_task_reconciliation_and_link_records_show_nothing(self):
        quiet = [
            mline("run.usage", {"calls": 2, "allowance": None}),
            mline("task.lifecycle.proposed", {}),
            mline("task.lifecycle.scheduled", {}),
            mline("task.lifecycle.started", {}),
            mline("task.lifecycle.completed", {}),
            mline("task.lifecycle.failed", {}),
            mline("reconciliation.done", {}),
            mline("session.run.linked", {}),
            mline("task.stream.linked", {}),
        ]
        for line in quiet:
            with self.subTest(line=line):
                self.assertEqual(tail.render(line), [])

    def test_a_tool_result_shows_tool_and_outcome(self):
        line = mline(
            "tool.result",
            {
                "call_id": "call_example",
                "command_id": "example-uuid",
                "correlation_facts": {"outcome": "success", "tool_name": "read"},
                "kind": "tool_result",
                "run_stream": {"id": "example-uuid", "kind": "run"},
                "text": "Read text file `/work/example`.",
            },
        )
        self.assertEqual(tail.render(line), ["-> read | success"])

    def test_a_tool_result_collapses_its_text_and_edit_facts(self):
        line = mline(
            "tool.result",
            {
                "call_id": "call_example",
                "command_id": "example-uuid",
                "correlation_facts": {"outcome": "success", "tool_name": "edit"},
                "edit_facts": {
                    "added": 3,
                    "path": "/work/example",
                    "removed": 1,
                    "tool_name": "edit",
                },
                "kind": "tool_result",
                "run_stream": {"id": "example-uuid", "kind": "run"},
                "text": "edited changed lines: lines 1-3",
            },
        )
        self.assertEqual(tail.render(line), ["-> edit | success"])

    def test_a_tool_result_without_facts_shows_nothing(self):
        line = mline(
            "tool.result",
            {
                "call_id": "call_example",
                "command_id": "example-uuid",
                "kind": "tool_result",
                "run_stream": {"id": "example-uuid", "kind": "run"},
                "text": "still running",
            },
        )
        self.assertEqual(tail.render(line), [])
        self.assertEqual(tail.render(mline("tool.result", {})), [])
        self.assertEqual(tail.render(mline("tool.result", {"correlation_facts": {}})), [])
        self.assertEqual(tail.render(mline("tool.result", {"correlation_facts": "odd"})), [])

    def test_a_tool_result_without_names_uses_fallbacks(self):
        line = mline(
            "tool.result",
            {"correlation_facts": {"outcome": None, "tool_name": None}},
        )
        self.assertEqual(tail.render(line), ["-> tool | unknown"])
        line = mline("tool.result", {"correlation_facts": {"outcome": "success"}})
        self.assertEqual(tail.render(line), ["-> tool | success"])
        line = mline("tool.result", {"correlation_facts": {"tool_name": "bash"}})
        self.assertEqual(tail.render(line), ["-> bash | unknown"])

    def test_a_long_tool_result_is_cut(self):
        line = mline(
            "tool.result",
            {"correlation_facts": {"outcome": "success", "tool_name": "x" * 500}},
        )
        rendered = tail.render(line)
        self.assertEqual(len(rendered), 1)
        self.assertLessEqual(len(rendered[0]), tail.WIDTH)

    def test_prompt_duplicates_and_tool_output_chunks_show_nothing(self):
        lines = [
            mline("turn.input.user", {"prompt": "Do the thing."}),
            mline(
                "task.lifecycle.output",
                {"event": {"chunk": "Read text file `/work/example`."}},
            ),
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(tail.render(line), [])

    def test_newly_observed_roster_and_status_records_show_nothing(self):
        lines = [
            mline("run.model.configured", {"model_id": "example-model"}),
            mline("runtime.command.accepted", {}),
            mline("session.workspace_branch.observed", {}),
            mline("task.lifecycle.accepted", {}),
            mline("task.lifecycle.rejected", {"event": {"reason": "skip_if_running"}}),
            mline("task.lifecycle.side_effect_intent", {}),
            mline("task.lifecycle.status", {"event": {"message": "opening stream"}}),
            mline("task.lifecycle.tool_output_ref", {}),
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(tail.render(line), [])

    def test_a_listed_type_without_a_usable_key_is_skipped(self):
        with mock.patch.dict(tail._MUSE_TEXT, {"run.test.nokey": None}):
            self.assertEqual(tail.render(mline("run.test.nokey", {"text": "hi"})), [])

    def test_unknown_payload_types_and_bad_lines_show_nothing(self):
        lines = [
            mline("run.something.new", {"text": "hi"}),
            json.dumps({"payload_type": None, "payload": {}}),
            json.dumps({"payload": {"text": "hi"}}),
            json.dumps({"payload_type": "run.output.delta", "payload": {"text": 5}}),
            json.dumps({"payload_type": "run.output.delta", "payload": "odd"}),
            "not json",
            "",
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(tail.render(line), [])

    def test_a_500_char_muse_message_survives_whole(self):
        line = mline("run.output.delta", {"text": "y" * 500})
        self.assertEqual(tail.render(line), ["   " + "y" * 500])

    def test_a_long_muse_message_cuts_on_a_word_boundary(self):
        full = "word " * 500
        line = mline("run.output.delta", {"text": full})
        (row,) = tail.render(line)
        text = row[3:]
        self.assertTrue(text.endswith(tail.SAYS_MARK), text[-10:])
        self.assertLessEqual(len(text), tail.SAYS_WIDTH + 1)
        self.assertTrue(full.startswith(text[: -len(tail.SAYS_MARK)]))
        self.assertEqual(full[len(text) - len(tail.SAYS_MARK)], " ")


class ShowMuse(unittest.TestCase):
    def path(self, *lines, tail_text=""):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        handle.write("".join(line + "\n" for line in lines) + tail_text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_muse_lines_read_through_one_file_with_the_other_format(self):
        path = self.path(
            mline("run.lifecycle.started", {"prompt": "Do the thing."}),
            mline("run.output.delta", {"text": "Working on it."}),
            entry("assistant", {"type": "text", "text": "omp says"}),
            mline("run.terminal.completed", {"terminal": "completed", "text": "Done."}),
        )
        out = io.StringIO()
        tail.show(path, out=out)
        self.assertEqual(
            out.getvalue(),
            "   Do the thing.\n   Working on it.\n   omp says\n   Done.\n",
        )


class StreamFragments(unittest.TestCase):
    """Streamed text fragments: the peek fold's building blocks.

    `run.output.delta` records carry fragments of the visible reply,
    not complete lines; the peek joins consecutive ones into a single
    line instead of showing each fragment alone.
    """

    def test_delta_fragment_text_is_verbatim(self):
        line = mline("run.output.delta", {"text": " on"})
        self.assertEqual(tail.fragment_text(json.loads(line)), " on")

    def test_whitespace_only_fragments_count_they_join_words(self):
        line = mline("run.output.delta", {"text": " "})
        self.assertEqual(tail.fragment_text(json.loads(line)), " ")

    def test_empty_and_non_string_delta_text_is_no_fragment(self):
        for text in ("", 5, None, ["x"]):
            with self.subTest(text=text):
                line = mline("run.output.delta", {"text": text})
                self.assertIsNone(tail.fragment_text(json.loads(line)))

    def test_only_delta_records_are_fragments(self):
        for payload_type in ("run.lifecycle.started", "run.terminal.completed", "tool.result"):
            with self.subTest(payload_type=payload_type):
                line = mline(payload_type, {"text": "hi", "prompt": "hi"})
                self.assertIsNone(tail.fragment_text(json.loads(line)))

    def test_non_records_are_no_fragment(self):
        for entry in (None, [], "hi", {"payload_type": None}, {"payload": {"text": "hi"}}):
            with self.subTest(entry=entry):
                self.assertIsNone(tail.fragment_text(entry))

    def test_hostile_fragment_text_passes_through_for_the_tui_scrub(self):
        # A fragment carries its text verbatim through the one-line
        # shortening: the home-path and control scrub is the TUI
        # `render::clean` pass every external string takes (pinned in
        # `tui/src/peek.rs`), not a second Python scrubber.
        line = mline("run.output.delta", {"text": "see\tx"})
        kinds = tail.render_kinds(line)
        self.assertEqual(kinds, [(tail.SAYS, "see x")])

    def test_render_fragments_joins_into_one_line(self):
        self.assertEqual(
            tail.render_fragments(["Working", " on", " it."]),
            ["   Working on it."],
        )

    def test_render_fragments_collapses_whitespace_and_caps(self):
        self.assertEqual(tail.render_fragments(["a\n", " ", " b"]), ["   a b"])
        self.assertEqual(tail.render_fragments(["y" * 500]), ["   " + "y" * 500])

    def test_render_fragments_cuts_a_long_span_on_a_word_boundary(self):
        full = "word " * 500
        (row,) = tail.render_fragments([full[:1200], full[1200:]])
        text = row[3:]
        self.assertTrue(text.endswith(tail.SAYS_MARK), text[-10:])
        self.assertLessEqual(len(text), tail.SAYS_WIDTH + 1)
        collapsed = " ".join(full.split())
        self.assertTrue(collapsed.startswith(text[: -len(tail.SAYS_MARK)]))
        self.assertEqual(collapsed[len(text) - len(tail.SAYS_MARK)], " ")

    def test_says_line_is_idempotent_and_byte_bounded(self):
        full = "word " * 2000
        once = tail.says_line(full)
        self.assertEqual(tail.says_line(once), once)
        self.assertLessEqual(len(once.encode("utf-8")), 4 * (tail.SAYS_WIDTH + 1))

    def test_render_fragments_without_text_renders_nothing(self):
        self.assertEqual(tail.render_fragments([]), [])
        self.assertEqual(tail.render_fragments(["  ", "\n"]), [])


class RenderKinds(unittest.TestCase):
    """Structured peek rows: every line carries its kind (ticket 1771)."""

    def test_muse_text_reads_says(self):
        line = mline("run.terminal.completed", {"text": "hello"})
        self.assertEqual(tail.render_kinds(line), [(tail.SAYS, "hello")])

    def test_a_started_run_reads_prompt_never_says(self):
        line = mline("run.lifecycle.started", {"prompt": "Do the thing."})
        self.assertEqual(tail.render_kinds(line), [(tail.PROMPT, "Do the thing.")])
        for payload in ({}, {"prompt": "  "}, {"prompt": None}, {"prompt": 5}):
            with self.subTest(payload=payload):
                self.assertEqual(tail.render_kinds(mline("run.lifecycle.started", payload)), [])

    def test_tool_result_heads_the_tool_name_with_the_first_line(self):
        line = mline(
            "tool.result",
            {
                "correlation_facts": {"outcome": "success", "tool_name": "read"},
                "text": "one\n\ntwo\n",
            },
        )
        self.assertEqual(
            tail.render_kinds(line),
            [("read", "one"), ("read", "two")],
        )

    def test_tool_result_without_output_is_the_summary_alone(self):
        line = mline(
            "tool.result", {"correlation_facts": {"outcome": "success", "tool_name": "read"}}
        )
        self.assertEqual(tail.render_kinds(line), [("read", "-> read | success")])

    def test_tool_result_without_text_is_the_summary_alone(self):
        for payload in (
            {"correlation_facts": {"outcome": "success", "tool_name": "read"}},
            {
                "correlation_facts": {"outcome": "success", "tool_name": "read"},
                "text": "  \n ",
            },
            {
                "correlation_facts": {"outcome": "success", "tool_name": "read"},
                "text": None,
            },
        ):
            with self.subTest(payload=payload):
                self.assertEqual(
                    tail.render_kinds(mline("tool.result", payload)),
                    [("read", "-> read | success")],
                )

    def test_failing_outcomes_read_error(self):
        for outcome in ("error", "Failed", " FAILURE "):
            with self.subTest(outcome=outcome):
                line = mline(
                    "tool.result",
                    {"correlation_facts": {"outcome": outcome, "tool_name": "bash"}},
                )
                self.assertEqual(tail.render_kinds(line)[0][0], tail.ERROR)
        for outcome in ("success", "unknown", None, 5):
            with self.subTest(outcome=outcome):
                line = mline(
                    "tool.result",
                    {"correlation_facts": {"outcome": outcome, "tool_name": "bash"}},
                )
                kinds = tail.render_kinds(line)
                self.assertTrue(kinds)
                self.assertEqual(kinds[0][0], "bash")

    def test_a_failing_result_still_heads_its_target(self):
        line = mline(
            "tool.result",
            {
                "correlation_facts": {"outcome": "failure", "tool_name": "bash"},
                "text": "boom\n",
            },
        )
        self.assertEqual(tail.render_kinds(line), [(tail.ERROR, "boom")])


def wrapper(command=None, description=None, output="", **extra):
    """A real bash chunk wrapper: the `text` of a `tool.result` record.

    The stream carries the run's `command`, the readable
    `description` and the `output` inside one JSON object; the pane
    must head the command and fold the output, never the wrapper.
    """
    body = {"chunk_id": "chunk-1", "exit_code": 0, "terminal_status": "completed"}
    if command is not None:
        body["command"] = command
    if description is not None:
        body["description"] = description
    body["output"] = output
    body.update(extra)
    return json.dumps(body)


class RenderWrapperResult(unittest.TestCase):
    """Real bash results: the kind is the tool, the head its target.

    A real `tool.result` carries no tool-call record: the tool name
    comes from `correlation_facts`, the one-line target from the
    wrapper's `command` (else `description`), and the wrapper's
    `output` folds behind the head. The wrapper JSON itself never
    reaches the pane.
    """

    def kinds(self, text, tool_name="bash", outcome="success"):
        line = mline(
            "tool.result",
            {"correlation_facts": {"outcome": outcome, "tool_name": tool_name}, "text": text},
        )
        return tail.render_kinds(line)

    def test_the_head_is_the_command_and_the_kind_is_the_tool(self):
        rows = self.kinds(wrapper(command="make check", output="ok\n"))
        self.assertEqual(rows, [("bash", "make check"), ("bash", "ok")])

    def test_a_long_command_heads_one_capped_line(self):
        rows = self.kinds(wrapper(command="make check " + "x" * 500, output="ok\n"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], "bash")
        self.assertLessEqual(len(rows[0][1]), tail.WIDTH)
        self.assertTrue(rows[0][1].startswith("make check"))

    def test_without_a_command_the_description_heads(self):
        rows = self.kinds(wrapper(description="Run the checks", output="ok\n"))
        self.assertEqual(rows, [("bash", "Run the checks"), ("bash", "ok")])

    def test_without_a_target_the_output_heads(self):
        rows = self.kinds(wrapper(output="first\nsecond\n"))
        self.assertEqual(rows, [("bash", "first"), ("bash", "second")])

    def test_without_target_or_output_the_summary_stays(self):
        rows = self.kinds(wrapper())
        self.assertEqual(rows, [("bash", "-> bash | success")])

    def test_without_text_or_outcome_the_summary_names_no_output(self):
        line = mline("tool.result", {"correlation_facts": {"tool_name": "bash"}})
        self.assertEqual(tail.render_kinds(line), [("bash", "-> bash | no output")])

    def test_a_failing_wrapper_still_reads_error(self):
        rows = self.kinds(
            wrapper(command="git merge origin/master", output="CONFLICT\n"),
            outcome="failure",
        )
        self.assertEqual(rows, [(tail.ERROR, "git merge origin/master"), (tail.ERROR, "CONFLICT")])

    def test_a_nameless_tool_reads_tool(self):
        rows = self.kinds(wrapper(command="make check", output="ok\n"), tool_name=None)
        self.assertEqual(rows[0][0], "tool")

    def test_a_non_wrapper_object_is_plain_text(self):
        rows = self.kinds(json.dumps({"unrelated": 1}))
        self.assertEqual(rows, [("bash", '{"unrelated": 1}')])

    def test_a_real_task_output_chunk_still_shows_nothing(self):
        line = mline(
            "task.lifecycle.output",
            {
                "event": {
                    "chunk": wrapper(command="make check", output="ok\n"),
                    "final_result": True,
                    "kind": "output",
                }
            },
        )
        self.assertEqual(tail.render(line), [])
        self.assertEqual(tail.render_kinds(line), [])

    def test_a_result_without_facts_shows_as_a_result_row(self):
        line = mline("tool.result", {"text": "orphan output"})
        self.assertEqual(tail.render_kinds(line), [(tail.RESULT, "orphan output")])

    def test_a_fact_less_wrapper_heads_its_command_as_a_result(self):
        line = mline("tool.result", {"text": wrapper(command="make check", output="ok\n")})
        rows = tail.render_kinds(line)
        self.assertEqual(rows, [(tail.RESULT, "make check"), (tail.RESULT, "ok")])

    def test_a_fact_less_record_without_a_target_shows_nothing(self):
        for payload in ({}, {"text": "  \n "}, {"text": None}):
            with self.subTest(payload=payload):
                self.assertEqual(tail.render_kinds(mline("tool.result", payload)), [])

    def test_a_multi_line_json_blob_is_no_target(self):
        text = json.dumps({"task_id": "task-1", "verdict": ["big"]}, indent=2)
        self.assertGreater(len(text.splitlines()), 1)
        rows = self.kinds(text)
        self.assertEqual(rows, [("bash", "-> bash | success")])

    def test_a_single_line_json_summary_still_heads(self):
        text = json.dumps({"items": 7, "ok": True, "revision": 2})
        self.assertEqual(text.splitlines(), [text])
        rows = self.kinds(text)
        self.assertEqual(rows, [("bash", text)])

    def test_omp_call_reads_the_tool_name_with_args_as_target(self):
        row = {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "toolCall",
                        "name": "bash",
                        "intent": "Running the suite",
                        "arguments": {"command": "make test"},
                    }
                ],
            },
        }
        kinds = tail.render_kinds(json.dumps(row))
        self.assertEqual(len(kinds), 1)
        self.assertEqual(kinds[0][0], "bash")
        self.assertIn("make test", kinds[0][1])
        self.assertNotIn("Running the suite", kinds[0][1])

    def test_omp_nameless_call_reads_tool(self):
        row = {
            "type": "message",
            "message": {"role": "assistant", "content": [{"type": "toolCall"}]},
        }
        kinds = tail.render_kinds(json.dumps(row))
        self.assertEqual([kind for kind, _ in kinds], ["tool"])

    def test_unparseable_lines_read_unknown_with_the_reason(self):
        self.assertEqual(tail.render_kinds("not json"), [(tail.UNKNOWN, "not JSON")])
        self.assertEqual(tail.render_kinds("   \n"), [])
        self.assertEqual(tail.render_kinds(json.dumps([1])), [(tail.UNKNOWN, "not a record")])
        self.assertEqual(
            tail.render_kinds(json.dumps({"type": "custom"})),
            [(tail.UNKNOWN, "unknown record shape")],
        )

    def test_valid_but_uninteresting_lines_skip(self):
        lines = [
            mline("task.lifecycle.status", {"event": {"message": "noise"}}),
            mline("run.output.delta", {"payload": "odd"}),
            json.dumps({"type": "message", "message": {"role": "user", "content": []}}),
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(tail.render_kinds(line), [])


class SubagentResults(unittest.TestCase):
    """One-line subagent verdict blobs read a status, never raw JSON (ticket 1884).

    A subagent `tool.result` carries its verdict as one line of JSON.
    The row kind is the tool name and the head the `-> tool | outcome`
    summary, with a short readable status (`accepted`, a count) behind
    it, so no JSON brace ever reaches the pane.
    """

    def result(self, text, tool_name="subagent_spawn", outcome="success"):
        return mline(
            "tool.result",
            {
                "correlation_facts": {"outcome": outcome, "tool_name": tool_name},
                "text": text,
            },
        )

    def assertNoBraces(self, kinds):
        for _kind, text in kinds:
            self.assertNotIn("{", text)
            self.assertNotIn("}", text)

    def test_one_line_blob_reads_its_status_and_count(self):
        kinds = tail.render_kinds(self.result(json.dumps({"status": "accepted", "count": 2})))
        self.assertEqual(
            kinds,
            [
                ("subagent_spawn", "-> subagent_spawn | success"),
                ("subagent_spawn", "accepted, count 2"),
            ],
        )
        self.assertNoBraces(kinds)

    def test_a_status_alone_and_a_count_alone_both_read(self):
        kinds = tail.render_kinds(self.result(json.dumps({"status": "accepted"})))
        self.assertEqual(kinds[1], ("subagent_spawn", "accepted"))
        kinds = tail.render_kinds(self.result(json.dumps({"count": 3})))
        self.assertEqual(kinds[1], ("subagent_spawn", "count 3"))
        self.assertNoBraces(kinds)

    def test_a_blob_without_a_status_or_count_keeps_only_the_summary(self):
        kinds = tail.render_kinds(self.result(json.dumps({"note": "all good"})))
        self.assertEqual(kinds, [("subagent_spawn", "-> subagent_spawn | success")])
        self.assertNoBraces(kinds)

    def test_other_tools_keep_their_json_bodies_today(self):
        text = json.dumps({"note": "all good"})
        kinds = tail.render_kinds(self.result(text, tool_name="read"))
        self.assertEqual(kinds, [("read", text)])

    def test_other_tools_keep_json_lines_inside_plain_output(self):
        blob = json.dumps({"status": "accepted"})
        kinds = tail.render_kinds(self.result("done\n" + blob, tool_name="read"))
        self.assertEqual(kinds, [("read", "done"), ("read", blob)])

    def test_a_verdict_list_reads_joined(self):
        kinds = tail.render_kinds(self.result(json.dumps({"verdict": ["big", "small"]})))
        self.assertEqual(
            kinds,
            [
                ("subagent_spawn", "-> subagent_spawn | success"),
                ("subagent_spawn", "big, small"),
            ],
        )
        self.assertNoBraces(kinds)

    def test_a_multi_line_blob_without_a_status_keeps_only_the_summary(self):
        text = json.dumps({"task_id": "task-1", "detail": {"at": "elsewhere"}}, indent=2)
        self.assertGreater(len(text.splitlines()), 1)
        kinds = tail.render_kinds(self.result(text))
        self.assertEqual(kinds, [("subagent_spawn", "-> subagent_spawn | success")])
        self.assertNoBraces(kinds)

    def test_json_lines_inside_plain_output_summarize_per_line(self):
        kinds = tail.render_kinds(self.result("done\n" + json.dumps({"status": "accepted"})))
        self.assertEqual(
            kinds,
            [
                ("subagent_spawn", "-> subagent_spawn | success"),
                ("subagent_spawn", "done"),
                ("subagent_spawn", "accepted"),
            ],
        )
        self.assertNoBraces(kinds)

    def test_a_blob_sharing_one_wrapper_key_still_summarizes(self):
        kinds = tail.render_kinds(self.result(json.dumps({"status": "accepted", "output": "done"})))
        self.assertEqual(
            kinds,
            [
                ("subagent_spawn", "-> subagent_spawn | success"),
                ("subagent_spawn", "accepted"),
            ],
        )
        self.assertNoBraces(kinds)

    def test_a_full_wrapper_from_a_verdict_tool_reads_no_raw_json(self):
        text = json.dumps(
            {"command": "make check", "description": "Run the checks", "output": "ok"}
        )
        kinds = tail.render_kinds(self.result(text))
        self.assertEqual(kinds, [("subagent_spawn", "-> subagent_spawn | success")])
        self.assertNoBraces(kinds)

    def test_a_full_wrapper_from_another_tool_keeps_todays_lines(self):
        text = json.dumps(
            {"command": "make check", "description": "Run the checks", "output": "ok"}
        )
        kinds = tail.render_kinds(self.result(text, tool_name="bash"))
        self.assertEqual(kinds, [("bash", text)])

    def test_every_real_subagent_tool_summarizes_its_verdict(self):
        bodies = {
            "subagent_spawn": json.dumps({"status": "accepted", "count": 2}),
            "subagent_wait": json.dumps({"status": "ready", "count": 2}),
            "subagent_read_result": json.dumps({"status": "ready", "count": 1}),
            "subagent_status": json.dumps({"status": "rejected", "reason": "invalid_input"}),
            "subagent_send_message": json.dumps({"status": "sent", "count": 1}),
            "subagent_cancel": json.dumps({"status": "cancelled"}),
        }
        for tool_name, text in bodies.items():
            with self.subTest(tool=tool_name):
                kinds = tail.render_kinds(self.result(text, tool_name=tool_name))
                self.assertEqual(kinds[0], (tool_name, f"-> {tool_name} | success"))
                self.assertGreater(len(kinds), 1)
                self.assertNoBraces(kinds)

    def test_a_new_subagent_tool_name_summarizes_never_raw_json(self):
        text = json.dumps({"status": "accepted", "count": 2})
        kinds = tail.render_kinds(self.result(text, tool_name="subagent_watch"))
        self.assertEqual(
            kinds,
            [
                ("subagent_watch", "-> subagent_watch | success"),
                ("subagent_watch", "accepted, count 2"),
            ],
        )
        self.assertNoBraces(kinds)

    def test_a_failing_blob_still_reads_error(self):
        kinds = tail.render_kinds(
            self.result(json.dumps({"status": "accepted", "count": 2}), outcome="failed")
        )
        self.assertEqual(
            kinds,
            [
                (tail.ERROR, "-> subagent_spawn | failed"),
                (tail.ERROR, "accepted, count 2"),
            ],
        )
        self.assertNoBraces(kinds)

    def test_the_fixture_reads_a_status_never_raw_json(self):
        import os

        # A scrubbed captured slice of real one-line verdicts (ticket 1957).
        path = os.path.join(os.path.dirname(__file__), "fixtures", "subagent-result.jsonl")
        with open(path, encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
        kinds = [row for line in lines for row in tail.render_kinds(line)]
        self.assertEqual(
            kinds,
            [
                (tail.PROMPT, "Route the subagent verdicts."),
                (tail.SAYS, "Checking the roster first."),
                ("subagent_spawn", "-> subagent_spawn | success"),
                ("subagent_spawn", "accepted, count 2"),
                (tail.SAYS, "First verdict back, waiting on the second."),
                ("subagent_wait", "-> subagent_wait | success"),
                ("subagent_wait", "ready, count 2"),
                (tail.SAYS, "Routed both verdicts."),
                # The run's terminal echo joins every message of its run
                # (the real capture's shape); the tail shows each record,
                # so the echo reads beside the joined deltas.
                (
                    tail.SAYS,
                    "Checking the roster first."
                    "First verdict back, waiting on the second."
                    "Routed both verdicts.",
                ),
            ],
        )
        self.assertNoBraces(kinds)


class NonStringText(unittest.TestCase):
    """A text field that is not a string is no text: it renders as nothing, never a crash."""

    VALUES = (5, 0.5, True, ["x"], {"a": 1})

    def test_omp_shape(self):
        for value in self.VALUES:
            with self.subTest(value=value):
                line = entry("assistant", {"type": "text", "text": value})
                self.assertEqual(tail.render(line), [])

    def test_muse_shape(self):
        for value in self.VALUES:
            with self.subTest(value=value):
                line = mline("run.output.delta", {"text": value})
                self.assertEqual(tail.render(line), [])


if __name__ == "__main__":
    unittest.main()
