"""Ticket 669: the bounded, read-only agent peek.

One reader over the session files with a hard cap on bytes and
lines, timestamps in local time, tool calls and results shortened,
and missing or unreadable sessions reading not available. Offline:
every session file is a temp file written by the test.
"""

import json
import os
import tempfile
import unittest

from korapy import peek
from tests.test_serve import FakeBuilder, ServeCase, healthy_doc


def omp_line(text, **extra):
    row = {
        "type": "message",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }
    row.update(extra)
    return json.dumps(row)


def muse_line(payload_type, payload, **extra):
    row = {"payload_type": payload_type, "payload": payload, "sequence": 1}
    row.update(extra)
    return json.dumps(row)


def omp_call(**extra):
    row = {
        "type": "message",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "toolCall",
                    "name": "bash",
                    "intent": "Running the suite",
                    "arguments": {"command": "make test " + "x" * 500},
                }
            ],
        },
    }
    row.update(extra)
    return json.dumps(row)


class PeekFile(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(self._clean)

    def _clean(self):
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, *lines, tail_text=""):
        target = os.path.join(self.dir, "session.jsonl")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in lines) + tail_text)
        return target

    def test_ready_lines_carry_local_timestamps(self):
        target = self.path(omp_line("hello", timestamp=1_800_000_000.0))
        got = peek.read_peek_file(target)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(len(got["lines"]), 1)
        self.assertEqual(got["lines"][0]["text"], "hello")
        self.assertIn("T", got["lines"][0]["at"])
        self.assertRegex(got["lines"][0]["at"], r"[+-]\d{2}:\d{2}$")

    def test_missing_stamp_reads_missing_word_never_a_guess(self):
        target = self.path(omp_line("hello"))
        got = peek.read_peek_file(target)
        self.assertEqual(got["lines"][0]["at"], "--:--:--")

    def test_long_stamp_is_capped(self):
        target = self.path(omp_line("hello", timestamp="2026-11-07T19:42:16-03:00" + "x" * 200))
        got = peek.read_peek_file(target)
        self.assertLessEqual(len(got["lines"][0]["at"]), peek.STAMP_WIDTH)

    def test_iso_stamp_passes_through(self):
        target = self.path(omp_line("hello", timestamp="2026-11-07T19:42:16-03:00"))
        got = peek.read_peek_file(target)
        self.assertEqual(got["lines"][0]["at"], "2026-11-07T19:42:16-03:00")

    def test_tool_calls_are_shortened_to_one_capped_line(self):
        target = self.path(omp_call(timestamp=1_800_000_000.0))
        got = peek.read_peek_file(target)
        self.assertEqual(len(got["lines"]), 1)
        self.assertEqual(got["lines"][0]["kind"], "bash")
        self.assertLessEqual(len(got["lines"][0]["text"]), peek.LINE_WIDTH)
        self.assertIn("make test", got["lines"][0]["text"])

    def test_line_cap_keeps_the_newest_and_marks_truncation(self):
        target = self.path(*[omp_line(f"line {n}") for n in range(10)])
        got = peek.read_peek_file(target, max_lines=3)
        self.assertEqual([row["text"] for row in got["lines"]], ["line 7", "line 8", "line 9"])
        self.assertTrue(got["truncated"])

    def test_byte_window_reads_the_tail_and_marks_truncation(self):
        target = self.path(*[omp_line(f"line {n} " + "y" * 1200) for n in range(1000)])
        got = peek.read_peek_file(target)
        self.assertTrue(got["truncated"])
        self.assertEqual(len(got["lines"]), peek.MAX_ENTRIES)
        self.assertEqual(got["lines"][-1]["text"], "line 999 " + "y" * 1200)
        self.assertLessEqual(len(got["lines"][-1]["text"]), peek.SAYS_WIDTH + 1)

    def test_byte_window_with_an_explicit_last_still_reads_lines(self):
        target = self.path(*[omp_line(f"line {n} " + "y" * 1200) for n in range(1000)])
        got = peek.read_peek_file(target, max_lines=peek.MAX_LINES)
        self.assertTrue(got["truncated"])
        self.assertEqual(len(got["lines"]), peek.MAX_LINES)
        self.assertTrue(got["lines"][-1]["text"].startswith("line 999 "))

    def test_window_grows_toward_forty_entries(self):
        target = self.path(
            *[
                muse_line(
                    "tool.result",
                    {
                        "correlation_facts": {
                            "outcome": "success",
                            "tool_name": "bash",
                        },
                        "text": "out " + "y" * 10000,
                    },
                )
                for _ in range(10)
            ]
        )
        got = peek.read_peek_file(target)
        self.assertFalse(got["truncated"])
        heads = [row for row in got["lines"] if row["kind"] == "bash"]
        self.assertEqual(len(heads), 10)

    def test_window_never_passes_its_hard_byte_bound(self):
        target = self.path(
            *[
                muse_line(
                    "tool.result",
                    {
                        "correlation_facts": {
                            "outcome": "success",
                            "tool_name": "bash",
                        },
                        "text": "out " + "y" * 15000,
                    },
                )
                for _ in range(100)
            ]
        )
        with open(target, "rb") as handle:
            size = len(handle.read())
        self.assertGreater(size, peek.WINDOW_MAX_BYTES)
        got = peek.read_peek_file(target, max_bytes=peek.WINDOW_MAX_BYTES + 1)
        self.assertTrue(got["truncated"])
        self.assertLessEqual(len(got["lines"]), peek.MAX_LINES)
        self.assertTrue(
            any(row["kind"] == "bash" for row in got["lines"]),
            "the newest kept record keeps its head",
        )

    def test_growth_during_read_marks_truncated(self):
        from unittest import mock

        target = self.path(omp_line("hello"))
        late = (omp_line("late") + "\n").encode("utf-8")

        class GrowingHandle:
            """A session file gaining a line between read and re-measure."""

            def __init__(self, real):
                self._real = real

            def seek(self, *args):
                return self._real.seek(*args)

            def tell(self):
                return self._real.tell()

            def read(self, size=-1):
                data = self._real.read(size)
                pos = self._real.tell()
                self._real.seek(0, os.SEEK_END)
                self._real.write(late)
                self._real.flush()
                self._real.seek(pos)
                return data

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._real.close()
                return False

        real_open = open

        def fake_open(path, mode="rb"):
            return GrowingHandle(real_open(path, "r+b"))

        with mock.patch.object(peek, "open", fake_open):
            got = peek.read_peek_file(target, max_bytes=400)
        self.assertTrue(got["truncated"])
        self.assertEqual([row["text"] for row in got["lines"]], ["hello"])

    def test_partial_last_line_is_never_shown(self):
        target = self.path(omp_line("complete"), tail_text=omp_line("half"))
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["complete"])

    def test_missing_file_is_not_available(self):
        got = peek.read_peek_file(os.path.join(self.dir, "gone.jsonl"))
        self.assertEqual(got, {"state": "not-available", "lines": [], "truncated": False})

    def test_unreadable_entries_read_unknown_with_the_reason(self):
        target = self.path("not json", json.dumps({"type": "custom"}))
        got = peek.read_peek_file(target)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [("unknown", "not JSON"), ("unknown", "unknown record shape")],
        )
        for row in got["lines"]:
            self.assertEqual(row["at"], peek.MISSING_STAMP)

    def test_blank_lines_are_no_record_and_skip(self):
        target = self.path("", "   ", omp_line("hello"))
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["hello"])

    def test_caps_are_hard_bounds(self):
        self.assertGreater(peek.MAX_LINES, 0)
        self.assertGreater(peek.MAX_BYTES, 0)
        self.assertLessEqual(peek.MAX_BYTES, 1024 * 1024)


class PeekFragments(unittest.TestCase):
    """Streamed text fragments fold into one peek line (ticket 1771).

    Each `run.output.delta` record carries one fragment of the visible
    reply and no timestamp, so showing every fragment alone floods the
    bounded peek with one `unknown` line per fragment. The peek joins
    each maximal run of fragments into a single line instead.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(self._clean)

    def _clean(self):
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, *lines, tail_text=""):
        target = os.path.join(self.dir, "session.jsonl")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in lines) + tail_text)
        return target

    def test_consecutive_fragments_join_into_one_says_line(self):
        target = self.path(
            muse_line("run.output.delta", {"text": "Work"}),
            muse_line("run.output.delta", {"text": "ing"}),
            muse_line("run.output.delta", {"text": " o"}),
            muse_line("run.output.delta", {"text": "n i"}),
            muse_line("run.output.delta", {"text": "t."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(len(got["lines"]), 1)
        self.assertEqual(got["lines"][0]["text"], "Working on it.")
        self.assertEqual(got["lines"][0]["kind"], "says")
        self.assertEqual(got["lines"][0]["at"], peek.MISSING_STAMP)

    def test_a_rendered_line_between_fragments_starts_a_new_span(self):
        target = self.path(
            muse_line("run.output.delta", {"text": "Work"}),
            muse_line("run.output.delta", {"text": "ing on it."}),
            muse_line(
                "tool.result",
                {"correlation_facts": {"outcome": "success", "tool_name": "read"}},
            ),
            muse_line("run.output.delta", {"text": "Do"}),
            muse_line("run.output.delta", {"text": "ne here."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [row["text"] for row in got["lines"]],
            ["Working on it.", "-> read | success", "Done here."],
        )

    def test_skipped_records_do_not_split_a_span(self):
        target = self.path(
            muse_line("run.output.delta", {"text": "Work"}),
            muse_line("task.lifecycle.status", {"event": {"message": "noise"}}),
            muse_line("run.output.delta", {"text": "ing on it."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["Working on it."])

    def test_whitespace_only_span_shows_nothing(self):
        target = self.path(
            muse_line("run.output.delta", {"text": " "}),
            muse_line("run.output.delta", {"text": "\n"}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["lines"], [])

    def test_a_fragment_still_being_written_waits_for_its_newline(self):
        target = self.path(
            muse_line("run.output.delta", {"text": "Work"}),
            tail_text=muse_line("run.output.delta", {"text": "ing on it."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["Work"])

    def test_a_trailing_span_flushes_at_the_end(self):
        target = self.path(
            muse_line("run.lifecycle.started", {"prompt": "Do the thing."}),
            muse_line("run.output.delta", {"text": "Work"}),
            muse_line("run.output.delta", {"text": "ing on it."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [row["text"] for row in got["lines"]],
            ["Do the thing.", "Working on it."],
        )

    def test_a_joined_span_counts_as_one_line_and_is_capped(self):
        target = self.path(
            *[muse_line("run.output.delta", {"text": f"word{n} "}) for n in range(10)],
            muse_line("run.output.delta", {"text": "mid " * 500}),
        )
        got = peek.read_peek_file(target, max_lines=3)
        self.assertEqual(len(got["lines"]), 1)
        self.assertFalse(got["truncated"])
        text = got["lines"][0]["text"]
        self.assertTrue(text.startswith("word0 word1"))
        self.assertLessEqual(len(text), peek.SAYS_WIDTH + 1)
        self.assertTrue(text.endswith("…"), text[-10:])
        full = " ".join((" ".join(f"word{n}" for n in range(10)) + " " + "mid " * 500).split())
        prefix = text[:-1]
        self.assertTrue(full.startswith(prefix))
        self.assertEqual(full[len(prefix)], " ")


class PeekKinds(unittest.TestCase):
    """Every peek line carries its kind (ticket 1771).

    `says` for the agent's words, the tool's own name for a call,
    `result` (or `error`) for a result, and `unknown` only for a
    genuinely unparseable line, with the reason as its text. The
    missing-stamp and unknown-kind words are pinned here: the TUI
    matches them through the serve contract (see `tui/src/peek.rs`).
    A row with no time says `--:--:--`, never `unknown` (ticket 1790).
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(self._clean)

    def _clean(self):
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, *lines, tail_text=""):
        target = os.path.join(self.dir, "session.jsonl")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in lines) + tail_text)
        return target

    def kinds(self):
        from korapy.runtimes import tail

        return {
            "says": tail.SAYS,
            "prompt": tail.PROMPT,
            "result": tail.RESULT,
            "error": tail.ERROR,
            "unknown": tail.UNKNOWN,
        }

    def test_kind_words_are_pinned(self):
        self.assertEqual(
            self.kinds(),
            {
                "says": "says",
                "prompt": "prompt",
                "result": "result",
                "error": "error",
                "unknown": "unknown",
            },
        )
        self.assertEqual(peek.MISSING_STAMP, "--:--:--")
        self.assertEqual(peek.UNKNOWN_KIND, "unknown")
        self.assertEqual(peek.DEFAULT_KIND, "says")
        self.assertGreater(peek.KIND_WIDTH, len("unknown"))

    def test_a_stamped_fragment_span_carries_its_newest_stamp(self):
        target = self.path(
            muse_line(
                "run.output.delta", {"text": "Working"}, timestamp="2026-11-07T19:40:00-03:00"
            ),
            muse_line(
                "run.output.delta", {"text": " on it."}, timestamp="2026-11-07T19:40:01-03:00"
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(len(got["lines"]), 1)
        self.assertEqual(got["lines"][0]["kind"], "says")
        self.assertEqual(got["lines"][0]["at"], "2026-11-07T19:40:01-03:00")

    def test_an_empty_delta_is_no_fragment_at_peek_level(self):
        target = self.path(
            muse_line("run.output.delta", {"text": "Working"}),
            muse_line("run.output.delta", {"text": ""}),
            muse_line("run.output.delta", {"text": " on it."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["Working on it."])

    def test_a_failing_outcome_reads_error(self):
        for outcome in ("error", "Failed", " FAILURE "):
            with self.subTest(outcome=outcome):
                target = self.path(
                    muse_line(
                        "tool.result",
                        {
                            "correlation_facts": {"outcome": outcome, "tool_name": "bash"},
                            "text": "boom\n",
                        },
                    )
                )
                got = peek.read_peek_file(target)
                self.assertEqual(
                    [(row["kind"], row["text"]) for row in got["lines"]],
                    [("error", "boom")],
                )

    def test_a_result_carries_its_output_lines_behind_the_target(self):
        target = self.path(
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "read"},
                    "text": "one\n\ntwo\n",
                },
            )
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [("read", "one"), ("read", "two")],
        )

    def test_consecutive_results_keep_one_head_per_record(self):
        """Two back-to-back results keep both heads (ticket 1771).

        The serve side renders one head line per `tool.result`
        record with the output behind it; the pane folds on that
        boundary, so the second head must survive as its own line
        instead of merging into the first record.
        """
        target = self.path(
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": "line 0 ok\n",
                },
            ),
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "edit"},
                    "text": "applied\n",
                },
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [("bash", "line 0 ok"), ("edit", "applied")],
        )

    def test_a_captured_stream_coalesces_with_kinds(self):
        """Token-sized deltas, a tool call, a long result, a final message.

        The default document is entry-bounded: the long middle result
        is the newest multi-row entry, so it reads head, count and its
        bounded body, while every row still carries its kind and the
        wrapper never leaks.
        """
        pieces = ["The", " ca", "che", " lay", "out", " is", " rea", "dy", " for review now"]
        target = self.path(
            *[muse_line("run.output.delta", {"text": piece}) for piece in pieces],
            json.dumps(
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "toolCall",
                                "name": "bash",
                                "intent": "Running the checks",
                                "arguments": {"command": "make check " + "x" * 300},
                            }
                        ],
                    },
                }
            ),
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": "\n".join(f"line {n} ok" for n in range(25)),
                },
            ),
            *[muse_line("run.output.delta", {"text": piece}) for piece in ["Sh", "ip it."]],
        )
        got = peek.read_peek_file(target)
        self.assertEqual(got["state"], "ready")
        rows = got["lines"]
        self.assertEqual(rows[0]["kind"], "says")
        self.assertEqual(rows[0]["text"], "The cache layout is ready for review now")
        self.assertEqual(rows[1]["kind"], "bash")
        self.assertIn("make check", rows[1]["text"])
        self.assertLessEqual(len(rows[1]["text"]), peek.LINE_WIDTH)
        self.assertEqual((rows[2]["kind"], rows[2]["text"]), ("bash", "line 0 ok"))
        self.assertEqual((rows[3]["kind"], rows[3]["text"]), ("bash", "+14 lines"))
        self.assertEqual(
            [row["text"] for row in rows[4:14]], [f"line {n} ok" for n in range(15, 25)]
        )
        self.assertEqual(rows[-1]["kind"], "says")
        self.assertEqual(rows[-1]["text"], "Ship it.")

    def test_an_explicit_last_still_reads_the_whole_long_result(self):
        """An explicit line request keeps the line behavior: the long
        middle result reads head plus every body line."""
        pieces = ["The", " ca", "che", " lay", "out", " is", " rea", "dy", " for review now"]
        target = self.path(
            *[muse_line("run.output.delta", {"text": piece}) for piece in pieces],
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": "\n".join(f"line {n} ok" for n in range(25)),
                },
            ),
            *[muse_line("run.output.delta", {"text": piece}) for piece in ["Sh", "ip it."]],
        )
        got = peek.read_peek_file(target, max_lines=peek.MAX_LINES)
        rows = got["lines"]
        self.assertEqual((rows[1]["kind"], rows[1]["text"]), ("bash", "line 0 ok"))
        self.assertEqual(
            [row["kind"] for row in rows[2:26]], ["bash"] * 24, "the long result stays lines"
        )
        self.assertEqual(rows[2]["text"], "line 1 ok")


def real_run_line(payload_type, payload, run_id, sequence=1, recorded_at=1796508340691011):
    """One real muse record of one run: deltas, results and the echo
    share the payload's `run_stream` id, so the peek can tell which
    turn a terminal record closes even with tool results in between.
    """
    row = real_line(payload_type, dict(payload), sequence, recorded_at)
    record = json.loads(row)
    record["payload"]["run_stream"] = {"id": run_id, "kind": "run"}
    return json.dumps(record)


def real_line(payload_type, payload, sequence=1, recorded_at=1796508340691011, **extra):
    """One real muse `--json` stream record: the full observed envelope.

    Every record carries `recorded_at` (microseconds since the epoch),
    `sequence` and the schema around `payload_type`/`payload`; the
    synthetic `muse_line` helper above carries none of those. Extra
    keyword arguments land beside the envelope, like another stamp key.
    Ticket 1790.
    """
    row = {
        "schema_version": 1,
        "id": "01a2483d-d297-7fe1-b256-df24bc3bb257",
        "stream": {"kind": "session", "id": "11111111-2222-4333-8444-555555555555"},
        "sequence": sequence,
        "recorded_at": recorded_at,
        "record_type": "event",
        "durability": "durable",
        "causation_id": "01a2483d-d18a-7ca0-9b6d-8a13826157b4",
        "payload_type": payload_type,
        "payload_schema_version": 1,
        "payload": payload,
    }
    row.update(extra)
    return json.dumps(row)


class PeekRealEnvelope(unittest.TestCase):
    """The peek over real muse stream records (ticket 1790).

    Real records carry the full envelope: `recorded_at` in microseconds
    (never the bare `timestamp` the old doubles used), a terminal record
    echoing the streamed reply, and tool outputs long enough to cross
    the line cap. The peek reads times, shows the echo once, and keeps
    each kept record's summary row.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(self._clean)

    def _clean(self):
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, *lines, tail_text=""):
        target = os.path.join(self.dir, "session.jsonl")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in lines) + tail_text)
        return target

    def test_recorded_at_microseconds_read_as_local_time(self):
        from datetime import datetime

        target = self.path(
            real_line("run.output.delta", {"text": "Work"}),
            real_line("run.output.delta", {"text": "ing on"}),
            real_line("run.output.delta", {"text": " it."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(len(got["lines"]), 1)
        at = got["lines"][0]["at"]
        want_day = datetime.fromtimestamp(1796508340691011 / 1_000_000).astimezone()
        self.assertNotEqual(at, peek.MISSING_STAMP)
        self.assertTrue(at.startswith(want_day.date().isoformat()), at)
        self.assertIn("T", at)
        self.assertRegex(at, r"[+-]\d{2}:\d{2}$")

    def test_recorded_at_milliseconds_and_seconds_convert(self):
        from datetime import datetime

        want_day = datetime.fromtimestamp(1796508340691011 / 1_000_000).astimezone()
        for recorded_at in (1796508340691, 1796508340, 1796508340.0):
            with self.subTest(recorded_at=recorded_at):
                target = self.path(
                    real_line("run.output.delta", {"text": "hi"}, recorded_at=recorded_at)
                )
                got = peek.read_peek_file(target)
                self.assertTrue(
                    got["lines"][0]["at"].startswith(want_day.date().isoformat()),
                    (recorded_at, got["lines"][0]["at"]),
                )

    def test_an_explicit_timestamp_wins_over_recorded_at(self):
        target = self.path(
            real_line(
                "run.output.delta",
                {"text": "hi"},
                recorded_at=1796508340691011,
                timestamp=1800000000.0,
            )
        )
        got = peek.read_peek_file(target)
        from korapy import dashboard

        self.assertEqual(got["lines"][0]["at"], dashboard.now_iso(1800000000.0))

    def test_a_digit_string_recorded_at_converts(self):
        from datetime import datetime

        target = self.path(
            real_line("run.output.delta", {"text": "hi"}, recorded_at="1796508340691011")
        )
        got = peek.read_peek_file(target)
        want_day = datetime.fromtimestamp(1796508340691011 / 1_000_000).astimezone()
        self.assertTrue(got["lines"][0]["at"].startswith(want_day.date().isoformat()))

    def test_hostile_records_keep_their_entry_shape(self):
        """Hostile text in real record shapes (an escape in a delta, a
        home path and a token-shaped word in a wrapper command, control
        bytes in its output) keeps the entry shape: one line per row,
        the tool head with its folded output. The pieces join only
        here, never as one literal. Scrubbing is the TUI `clean` pass,
        not a second Python scrubber."""
        home = "/".join(["", "home", ""])
        user = "/".join([home, "peer", "proj"])
        token = "".join(["gh", "p_", "abcDEF1234567890"])
        target = self.path(
            real_line(
                "run.lifecycle.started",
                {"prompt": "Ship it \x1b[2J now."},
            ),
            real_line(
                "run.output.delta",
                {"text": "see " + user + "/plan.md "},
            ),
            real_line(
                "run.output.delta",
                {"text": "and rotate " + token},
            ),
            real_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": json.dumps(
                        {
                            "chunk_id": "chunk-9",
                            "command": "run \x1b[2J " + user + "/run.sh " + token,
                            "output": "ok\x00\nline 2\x07\n",
                        }
                    ),
                },
            ),
        )
        got = peek.read_peek_file(target)
        kinds = [(row["kind"], row["text"]) for row in got["lines"]]
        self.assertEqual(kinds[0][0], "prompt")
        self.assertEqual(kinds[1], ("says", "see " + user + "/plan.md and rotate " + token))
        # The newest entry keeps its bounded body behind the head, so
        # no count row names a cut that never happened.
        self.assertEqual(len(kinds), 2 + 1 + 2)
        self.assertEqual(kinds[2][0], "bash")
        self.assertIn(user + "/run.sh", kinds[2][1])
        self.assertIn(token, kinds[2][1])
        self.assertTrue(all(kind == "bash" for kind, _ in kinds[2:]))
        self.assertFalse(got["truncated"])
        for row in got["lines"]:
            self.assertNotIn("\n", row["text"])

    def test_a_terminal_echo_of_the_joined_span_shows_once(self):
        target = self.path(
            real_line("run.output.delta", {"text": "Work"}, recorded_at=1796508340691011),
            real_line("run.output.delta", {"text": "ing"}, recorded_at=1796508340691022),
            real_line("run.output.delta", {"text": " on it."}, recorded_at=1796508340691033),
            real_line(
                "run.terminal.completed",
                {"terminal": "completed", "reason": "done", "text": "Working on it."},
                recorded_at=1796508340691044,
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["Working on it."])
        self.assertEqual(got["lines"][0]["kind"], "says")
        self.assertFalse(got["truncated"])

    def test_a_terminal_with_new_text_still_shows(self):
        target = self.path(
            real_line("run.output.delta", {"text": "Work"}),
            real_line("run.output.delta", {"text": "ing"}),
            real_line(
                "run.terminal.completed",
                {"terminal": "completed", "reason": "done", "text": "All green."},
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["Working", "All green."])

    def test_a_terminal_alone_without_deltas_still_shows(self):
        target = self.path(
            real_line(
                "run.terminal.completed",
                {"terminal": "completed", "reason": "done", "text": "All green."},
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["All green."])

    def test_only_the_just_flushed_span_dedupes(self):
        target = self.path(
            real_line("run.output.delta", {"text": "Fi"}),
            real_line("run.output.delta", {"text": "rst"}),
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "read"},
                    "text": "one\n",
                },
            ),
            real_line("run.output.delta", {"text": "Sec"}),
            real_line("run.output.delta", {"text": "ond"}),
            real_line(
                "run.terminal.completed",
                {"terminal": "completed", "reason": "done", "text": "Second"},
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [("says", "First"), ("read", "one"), ("says", "Second")],
        )

    def test_the_line_cap_keeps_head_count_and_bounded_body(self):
        big = "\n".join(f"output line {n}" for n in range(100))
        target = self.path(
            real_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": big,
                },
            ),
            real_line("run.output.delta", {"text": "All done."}),
        )
        got = peek.read_peek_file(target, max_lines=50)
        self.assertTrue(got["truncated"])
        self.assertEqual(
            [row["text"] for row in got["lines"]],
            ["output line 0", "+89 lines"]
            + [f"output line {n}" for n in range(90, 100)]
            + ["All done."],
        )
        self.assertEqual(got["lines"][0]["kind"], "bash")
        self.assertEqual(got["lines"][1]["kind"], "bash")

    def test_a_single_huge_record_keeps_head_count_and_newest_tail(self):
        big = "\n".join(f"output line {n}" for n in range(100))
        target = self.path(
            real_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": big,
                },
            ),
        )
        got = peek.read_peek_file(target, max_lines=10)
        self.assertTrue(got["truncated"])
        self.assertEqual(
            [row["text"] for row in got["lines"]],
            ["output line 0", "+91 lines"] + [f"output line {n}" for n in range(92, 100)],
        )

    def test_a_300_line_result_still_shows_the_previous_messages(self):
        big = "\n".join(f"output line {n}" for n in range(300))
        target = self.path(
            real_line("run.lifecycle.started", {"prompt": "Fix the login bug."}),
            real_line("run.output.delta", {"text": "Look"}),
            real_line("run.output.delta", {"text": "ing at auth."}),
            real_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": big,
                },
            ),
        )
        got = peek.read_peek_file(target)
        self.assertFalse(got["truncated"])
        texts = [row["text"] for row in got["lines"]]
        self.assertIn("Fix the login bug.", texts)
        self.assertIn("Looking at auth.", texts)
        self.assertIn("output line 0", texts)
        head = texts.index("output line 0")
        self.assertEqual(texts[head + 1], "+289 lines")
        self.assertEqual(texts[head + 2 :], [f"output line {n}" for n in range(290, 300)])
        self.assertEqual(len(got["lines"]), 14)

    def test_sixty_results_keep_forty_entries(self):
        big = "\n".join(f"output line {n}" for n in range(30))
        target = self.path(
            *[
                real_line(
                    "tool.result",
                    {
                        "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                        "text": f"command {n}\n{big}",
                    },
                )
                for n in range(60)
            ]
        )
        got = peek.read_peek_file(target)
        self.assertTrue(got["truncated"])
        kinds = [(row["kind"], row["text"]) for row in got["lines"]]
        heads = [text for kind, text in kinds if text.startswith("command ")]
        self.assertEqual(len(heads), peek.MAX_ENTRIES)
        self.assertEqual(heads[0], "command 20")
        self.assertEqual(heads[-1], "command 59")
        counts = [text for kind, text in kinds if text.startswith("+")]
        self.assertEqual(len(counts), peek.MAX_ENTRIES)
        self.assertEqual(counts.count("+30 lines"), peek.MAX_ENTRIES - 1)
        self.assertIn("+20 lines", counts)

    def test_a_marker_less_head_never_ships_alone(self):
        """One row left fits a single-row record, never a bare head.

        With a single row remaining the newest multi-row record waits
        instead of keeping its head with no count row: the entry
        would read complete while hiding its cut.
        """
        big = "\n".join(f"output line {n}" for n in range(300))
        target = self.path(
            real_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": big,
                },
            ),
            *[
                real_line(
                    "run.terminal.completed",
                    {"terminal": "completed", "reason": "done", "text": f"line {n}"},
                )
                for n in range(49)
            ],
        )
        got = peek.read_peek_file(target, max_lines=50)
        self.assertTrue(got["truncated"])
        texts = [row["text"] for row in got["lines"]]
        self.assertNotIn("output line 0", texts)
        self.assertEqual(texts, [f"line {n}" for n in range(49)])
        self.assertEqual(len(got["lines"]), 49)

    def test_a_blank_explicit_stamp_falls_back_to_recorded_at(self):
        from datetime import datetime

        target = self.path(
            real_line(
                "run.output.delta",
                {"text": "hi"},
                recorded_at=1796508340691011,
                timestamp="",
            )
        )
        got = peek.read_peek_file(target)
        want_day = datetime.fromtimestamp(1796508340691011 / 1_000_000).astimezone()
        self.assertTrue(got["lines"][0]["at"].startswith(want_day.date().isoformat()))

    def test_two_delta_runs_each_dedupe_their_own_echo(self):
        target = self.path(
            real_line("run.output.delta", {"text": "Fi"}),
            real_line("run.output.delta", {"text": "rst"}),
            real_line(
                "run.terminal.completed",
                {"terminal": "completed", "reason": "done", "text": "First"},
            ),
            real_line("run.output.delta", {"text": "Sec"}),
            real_line("run.output.delta", {"text": "ond"}),
            real_line(
                "run.terminal.completed",
                {"terminal": "completed", "reason": "done", "text": "Second"},
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["First", "Second"])

    def test_a_terminal_after_tool_results_still_dedupes_by_run(self):
        """A finished turn shows its message once: the terminal echo
        drops whenever its run streamed any delta, even with tool
        results between the fragments and the echo."""
        run = "11111111-2222-4333-8444-555555555555"
        target = self.path(
            real_run_line("run.output.delta", {"text": "Work"}, run),
            real_run_line("run.output.delta", {"text": "ing"}, run),
            real_run_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "read"},
                    "text": "one\n",
                },
                run,
            ),
            real_run_line("run.output.delta", {"text": " on it."}, run),
            real_run_line(
                "run.terminal.completed",
                {"terminal": "completed", "reason": "done", "text": "Working on it."},
                run,
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [("says", "Working"), ("read", "one"), ("says", "on it.")],
        )

    def test_a_short_window_still_reaches_forty_entries(self):
        """The byte window grows toward forty rendered entries: sixty
        results of one kilobyte each read forty heads, never the
        thirty the first window holds."""
        target = self.path(
            *[
                real_line(
                    "tool.result",
                    {
                        "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                        "text": f"command {n}\n" + "y" * 1000,
                    },
                )
                for n in range(60)
            ]
        )
        with open(target, "rb") as handle:
            size = len(handle.read())
        self.assertGreater(size, peek.MAX_BYTES)
        got = peek.read_peek_file(target)
        heads = [row["text"] for row in got["lines"] if row["text"].startswith("command ")]
        self.assertEqual(len(heads), peek.MAX_ENTRIES)
        self.assertEqual(heads[0], "command 20")
        self.assertEqual(heads[-1], "command 59")

    def test_the_cap_still_keeps_the_newest_single_row_records(self):
        target = self.path(
            *[
                real_line(
                    "run.terminal.completed",
                    {"terminal": "completed", "reason": "done", "text": f"line {n}"},
                )
                for n in range(10)
            ]
        )
        got = peek.read_peek_file(target, max_lines=3)
        self.assertEqual([row["text"] for row in got["lines"]], ["line 7", "line 8", "line 9"])
        self.assertTrue(got["truncated"])


class PeekRealFixture(unittest.TestCase):
    """The peek over a committed real-stream fixture (ticket 1790).

    `tests/fixtures/real-muse-stream.jsonl` is a captured
    `muse exec --json` stream, scrubbed: two runs with the full
    envelope (microsecond `recorded_at`, `run_stream` linkage),
    token-sized deltas, a result without correlation facts, a
    duplicating task output chunk, status noise, a bash result in the
    chunk wrapper, a plain-text read result, a failing bash result, a
    terminal record joining every message of its run, usage records,
    and a second-run message past 200 characters proving a long
    message survives whole, never cut mid-word. Every text field
    reads a generic stand-in; the run structure, the timing and the
    joined terminal texts are the real capture. The stored TUI
    screens mirror this same stream.
    """

    FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "real-muse-stream.jsonl")

    def rows(self):
        got = peek.read_peek_file(self.FIXTURE)
        self.assertEqual(got["state"], "ready")
        self.assertFalse(got["truncated"])
        return got["lines"]

    def records(self):
        with open(self.FIXTURE, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_the_fixture_contract(self):
        records = self.records()
        self.assertGreater(len(records), 10)
        stamps = [entry["recorded_at"] for entry in records]
        self.assertTrue(all(isinstance(stamp, int) for stamp in stamps))
        self.assertTrue(all(stamp >= 10**15 for stamp in stamps))
        self.assertEqual(stamps, sorted(stamps))
        sequences = [entry["sequence"] for entry in records]
        self.assertEqual(sequences, sorted(sequences))
        deltas = [
            entry["payload"]["text"]
            for entry in records
            if entry["payload_type"] == "run.output.delta"
        ]
        self.assertTrue(deltas)
        self.assertLessEqual(max(len(piece) for piece in deltas), 40)
        wrappers = [
            entry["payload"]["text"]
            for entry in records
            if entry["payload_type"] == "tool.result"
            and isinstance(entry["payload"].get("text"), str)
            and "chunk_id" in entry["payload"]["text"]
        ]
        self.assertTrue(wrappers, "the fixture carries a chunk_id wrapper result")
        runs = {
            (entry.get("payload") or {}).get("run_stream", {}).get("id")
            for entry in records
            if isinstance(entry.get("payload"), dict)
        }
        runs.discard(None)
        self.assertGreaterEqual(len(runs), 2, "the fixture carries two linked runs")

    def test_tool_rows_head_the_command(self):
        rows = self.rows()
        heads = [(row["kind"], row["text"]) for row in rows if row["text"] == "make check"]
        self.assertEqual(heads, [("result", "make check"), ("bash", "make check")])
        self.assertFalse(any("chunk_id" in row["text"] for row in rows))
        self.assertIn(("bash", "+8 lines"), [(row["kind"], row["text"]) for row in rows])

    def test_run_headers_read_prompt_never_says(self):
        rows = self.rows()
        prompts = [
            (row["kind"], row["text"])
            for row in rows
            if row["text"] in ("Fix the login bug.", "Continue.")
        ]
        self.assertEqual(prompts, [("prompt", "Fix the login bug."), ("prompt", "Continue.")])

    def test_a_result_without_facts_shows_while_its_chunk_skips(self):
        """The real stream carries a background result with no
        correlation facts (and the task output chunk duplicating its
        text): the result reads under the `result` kind with its
        command head and folded output, while the duplicating chunk
        still skips, so no wrapper JSON ever renders."""
        records = self.records()
        orphan = [
            entry
            for entry in records
            if entry["payload_type"] == "tool.result"
            and not (entry["payload"].get("correlation_facts"))
        ]
        self.assertTrue(orphan, "the fixture carries a fact-less result")
        rows = self.rows()
        kinds = [(row["kind"], row["text"]) for row in rows]
        self.assertIn(("result", "make check"), kinds)
        self.assertIn(("result", "+8 lines"), kinds)
        self.assertFalse(any("chunk-2" in row["text"] for row in rows))

    def test_the_terminal_echo_shows_once(self):
        rows = self.rows()
        first = (
            "Suite rerun in progress for a concise failure list; "
            "will act on its verdict when it lands."
        )
        joined = [row for row in rows if row["text"] == first]
        self.assertEqual(len(joined), 1)
        self.assertEqual(joined[0]["kind"], "says")
        second = "Waiting on the suite result before diagnosing the post-merge failure."
        self.assertEqual(sum(1 for row in rows if row["text"] == second), 1)

    def test_the_joined_terminal_text_never_renders(self):
        """The terminal record joins every message of its run (the
        glued `lands.Waiting` proves it): the run-id rule drops the
        echo, so no message shows twice."""
        rows = self.rows()
        texts = [row["text"] for row in rows]
        self.assertFalse(any("lands.Waiting" in text for text in texts))
        self.assertFalse(any("the full log kept" in text and len(text) > 217 for text in texts))

    def test_a_message_over_200_chars_shows_whole_never_mid_word(self):
        """The second run speaks one message past 200 characters: the
        joined span survives whole, on word boundaries, with no cut
        marker anywhere in a says row."""
        records = self.records()
        terminals = [
            entry["payload"]["text"]
            for entry in records
            if entry["payload_type"] == "run.terminal.completed"
        ]
        long = terminals[-1]
        self.assertGreater(len(long), 200)
        rows = self.rows()
        matching = [row for row in rows if row["text"] == long]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["kind"], "says")
        says = [row["text"] for row in rows if row["kind"] == "says"]
        self.assertFalse(any("…" in text for text in says))

    def test_the_duplicating_chunk_skips(self):
        rows = self.rows()
        self.assertFalse(any("chunk-1" in row["text"] for row in rows))
        self.assertFalse(any("chunk-2" in row["text"] for row in rows))
        self.assertEqual(sum(1 for row in rows if row["text"] == "make check"), 2)

    def test_a_read_result_heads_its_first_line(self):
        rows = self.rows()
        kinds = [(row["kind"], row["text"]) for row in rows]
        self.assertIn(("read", "Read text file `notes.md`."), kinds)
        self.assertIn(("read", "+3 lines"), kinds)

    def test_a_failing_bash_reads_error(self):
        rows = self.rows()
        kinds = [(row["kind"], row["text"]) for row in rows]
        self.assertIn(("error", "git merge origin/master"), kinds)
        self.assertIn(("error", "Auto-merging notes.md"), kinds)

    def test_times_come_from_the_envelope(self):
        from datetime import datetime

        records = self.records()
        rows = self.rows()
        want_day = datetime.fromtimestamp(records[0]["recorded_at"] / 1_000_000).astimezone()
        self.assertTrue(rows[0]["at"].startswith(want_day.date().isoformat()), rows[0]["at"])
        for row in rows:
            self.assertNotEqual(row["at"], peek.MISSING_STAMP)

    def test_the_newest_message_closes_the_stream(self):
        records = self.records()
        long = [
            entry["payload"]["text"]
            for entry in records
            if entry["payload_type"] == "run.terminal.completed"
        ][-1]
        rows = self.rows()
        self.assertEqual((rows[-1]["kind"], rows[-1]["text"]), ("says", long))


class PeekRefreshPair(unittest.TestCase):
    """The two-document refresh fixture (ticket 1790).

    `tui/tests/fixtures/real-muse-peek-refresh.json` holds the serve
    reader's own answers over the captured real stream: `old` reads
    the records through the second `make check` result (its newest
    multi-row entry keeps its full body), `new` reads the whole
    stream (that entry collapses to head plus count and five entries
    arrive after it). The pair lives beside the crate's screens so
    the image build carries it; the TUI re-anchor tests hold the
    middle entry across it, so it pins the collapse here: if the
    serve shape ever changes, this fails before the pane tests do.
    """

    FIXTURE = os.path.join(
        os.path.dirname(__file__), "..", "tui", "tests", "fixtures", "real-muse-peek-refresh.json"
    )

    def pair(self):
        with open(self.FIXTURE, encoding="utf-8") as handle:
            pair = json.load(handle)
        self.assertEqual(pair["old"]["state"], "ready")
        self.assertEqual(pair["new"]["state"], "ready")
        return pair["old"]["lines"], pair["new"]["lines"]

    def test_the_old_newest_keeps_its_body(self):
        old, _ = self.pair()
        body = [row for row in old if row["text"].startswith("check line")]
        self.assertEqual(len(body), 8)
        self.assertTrue(all(row["kind"] == "bash" and not row["head"] for row in body))

    def test_the_new_document_collapses_and_arrives(self):
        old, new = self.pair()
        head = "make check"
        self.assertEqual(
            [
                (row["kind"], row["text"], row["head"])
                for row in new
                if row["kind"] == "bash" and row["text"] in (head, "+8 lines")
            ],
            [("bash", head, True), ("bash", "+8 lines", False)],
        )
        self.assertFalse(any(row["text"].startswith("check line") for row in new))
        self.assertEqual(
            [(row["kind"], row["text"]) for row in old[:5]],
            [(row["kind"], row["text"]) for row in new[:5]],
        )
        self.assertGreater(len(new), len(old))


class PeekRecordBoundary(unittest.TestCase):
    """Every peek row names its record's head (ticket 1788).

    The serve side renders one head row per `tool.result` record (the
    tool's one-line target) with the output behind it; each row
    carries whether it opens its record, so the pane folds on the
    contract instead of re-inferring the boundary from the text shape
    (an output line reading `-> next` opens no new record).
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(self._clean)

    def _clean(self):
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, *lines, tail_text=""):
        target = os.path.join(self.dir, "session.jsonl")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in lines) + tail_text)
        return target

    def test_each_record_opens_with_a_head_row(self):
        target = self.path(
            omp_line("hello"),
            omp_call(),
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": "line 0 ok\n",
                },
            ),
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "edit"},
                    "text": "applied\n",
                },
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [(row["kind"], row["head"]) for row in got["lines"]],
            [
                ("says", True),
                ("bash", True),
                ("bash", True),
                ("edit", True),
            ],
        )
        texts = [row["text"] for row in got["lines"]]
        self.assertEqual(texts[0], "hello")
        self.assertTrue(
            texts[1].startswith('{"command": "make test '),
            texts[1][:40],
        )
        self.assertEqual(texts[2:], ["line 0 ok", "applied"])

    def test_an_output_line_with_the_summary_marker_opens_no_new_record(self):
        target = self.path(
            muse_line(
                "tool.result",
                {
                    "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                    "text": "-> next\ndone\n",
                },
            ),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [(row["kind"], row["text"], row["head"]) for row in got["lines"]],
            [("bash", "-> next", True), ("bash", "done", False)],
        )

    def test_a_fragment_span_and_a_corrupt_line_open_their_own_record(self):
        target = self.path(
            muse_line("run.output.delta", {"text": "Working"}),
            muse_line("run.output.delta", {"text": " on it."}),
            "not json",
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [(row["kind"], row["text"], row["head"]) for row in got["lines"]],
            [("says", "Working on it.", True), ("unknown", "not JSON", True)],
        )

    def test_a_missing_head_mark_normalizes_to_open(self):
        # Ticket 2028: the serve side of the 1927 agreement. A row
        # without a `head` mark opens its own entry, so two
        # same-stamp records never fold into one through the compat
        # path; a later edit flipping the `None` default back to
        # `False` fails here before the TUI refolds them.
        row = peek.normalize_line({"at": "t", "kind": "result", "text": "-> bash | success"})
        self.assertTrue(row["head"], f"a missing mark opens, got {row!r}")


class DoctorRecord(unittest.TestCase):
    """The cached doctor run: one writer, one reader, no checks run."""

    def test_record_round_trips_and_missing_reads_none(self):
        import tempfile
        from unittest import mock

        from korapy import doctorrecord

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict("os.environ", {"KORAPY_STATE": tmp}):
                self.assertIsNone(doctorrecord.load_last_checks())
                doctorrecord.record_last_result(
                    [{"name": "deps:x", "status": "fail", "detail": "gone", "fix": "install x"}],
                    at=1_800_000_000.0,
                )
                got = doctorrecord.load_last_checks()
        self.assertEqual(
            got, [{"name": "deps:x", "status": "fail", "detail": "gone", "fix": "install x"}]
        )

    def test_corrupt_record_raises_for_the_caller_to_read_unknown(self):
        import tempfile
        from unittest import mock

        from korapy import doctorrecord

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "doctor-last.json")
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("not json")
            with mock.patch.dict("os.environ", {"KORAPY_STATE": tmp}):
                with self.assertRaises(ValueError):
                    doctorrecord.load_last_checks()

    def test_record_without_status_raises_instead_of_reading_healthy(self):
        import json
        import tempfile

        from korapy import doctorrecord

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "doctor-last.json")
            with open(target, "w", encoding="utf-8") as handle:
                json.dump(
                    {"schema_version": 1, "at": 1_800_000_000.0, "checks": [{"name": "deps:x"}]},
                    handle,
                )
            with self.assertRaises(ValueError):
                doctorrecord.load_last_checks(target)

    def test_record_with_non_string_status_raises(self):
        import json
        import tempfile

        from korapy import doctorrecord

        for bad in (5, None, ["fail"], True):
            with tempfile.TemporaryDirectory() as tmp:
                target = os.path.join(tmp, "doctor-last.json")
                with open(target, "w", encoding="utf-8") as handle:
                    json.dump(
                        {
                            "schema_version": 1,
                            "at": 1_800_000_000.0,
                            "checks": [{"name": "deps:x", "status": bad}],
                        },
                        handle,
                    )
                with self.assertRaises(ValueError, msg=f"status={bad!r}"):
                    doctorrecord.load_last_checks(target)

    def test_record_with_unknown_status_string_raises(self):
        import json
        import tempfile

        from korapy import doctorrecord

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "doctor-last.json")
            with open(target, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "schema_version": 1,
                        "at": 1_800_000_000.0,
                        "checks": [{"name": "deps:x", "status": "bogus"}],
                    },
                    handle,
                )
            with self.assertRaises(ValueError):
                doctorrecord.load_last_checks(target)

    def test_ok_and_warn_statuses_round_trip(self):
        import tempfile
        from unittest import mock

        from korapy import doctorrecord

        rows = [
            {"name": "a", "status": "ok", "detail": "fine", "fix": ""},
            {"name": "b", "status": "warn", "detail": "hot", "fix": "wait"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict("os.environ", {"KORAPY_STATE": tmp}):
                doctorrecord.record_last_result(rows, at=1_800_000_000.0)
                got = doctorrecord.load_last_checks()
        self.assertEqual(got, rows)

    def test_known_statuses_agree_with_the_doctor_vocabulary(self):
        from korapy import doctor, doctorrecord

        self.assertEqual(set(doctorrecord.CHECK_STATUSES), set(doctor._SYMBOLS))


class PeekTicket(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(self._clean)

    def _clean(self):
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)

    def leaf(self, repo="app", number=7, role="worker", gen=0):
        ticket = os.path.join(self.root, f"{repo}-{number}")
        leaf = os.path.join(ticket, f"{role}-{gen}")
        os.makedirs(leaf, exist_ok=True)
        with open(os.path.join(leaf, "prompt.md"), "w", encoding="utf-8") as handle:
            handle.write("prompt")
        return leaf

    def test_ticket_peek_reads_the_newest_worker_session(self):
        leaf = self.leaf()
        with open(os.path.join(leaf, "chat.jsonl"), "w", encoding="utf-8") as handle:
            handle.write(omp_line("working", timestamp=1_800_000_000.0) + "\n")
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["lines"][0]["text"], "working")

    def test_newest_generation_and_role_win(self):
        old = self.leaf(gen=0)
        with open(os.path.join(old, "chat.jsonl"), "w", encoding="utf-8") as handle:
            handle.write(omp_line("old run") + "\n")
        new = self.leaf(gen=2)
        with open(os.path.join(new, "chat.jsonl"), "w", encoding="utf-8") as handle:
            handle.write(omp_line("new run") + "\n")
        reviewer = self.leaf(role="reviewer", gen=1)
        with open(os.path.join(reviewer, "chat.jsonl"), "w", encoding="utf-8") as handle:
            handle.write(omp_line("review run") + "\n")
        self.assertEqual(
            peek.peek_for_ticket("app", 7, root=self.root)["lines"][0]["text"], "new run"
        )
        self.assertEqual(
            peek.peek_for_ticket("app", 7, "reviewer", root=self.root)["lines"][0]["text"],
            "review run",
        )

    def test_missing_ticket_is_not_available(self):
        got = peek.peek_for_ticket("app", 99, root=self.root)
        self.assertEqual(got["state"], "not-available")
        self.assertEqual(got["lines"], [])

    def test_session_without_an_activity_file_is_not_available(self):
        self.leaf()
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "not-available")

    def test_bad_ticket_names_are_not_available_never_an_error(self):
        for repo, number in (("../escape", 7), ("app", 0), ("app", -1)):
            got = peek.peek_for_ticket(repo, number, root=self.root)
            self.assertEqual(got["state"], "not-available", (repo, number))


class PeekLiveSession(unittest.TestCase):
    """The peek follows the resumed agent's live session (ticket 1884).

    A resumed run can write to a different directory than the newest
    role leaf (the ticket top level), so generation order alone points
    at a stopped run. The peek reads the most recently written
    activity file instead, whichever directory holds it.
    """

    OLD = 1_700_000_000.0
    NEW = 1_800_000_000.0

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(self._clean)

    def _clean(self):
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)

    def ticket(self, repo="app", number=7):
        return os.path.join(self.root, f"{repo}-{number}")

    def leaf(self, name, repo="app", number=7, runtime="muse"):
        session = os.path.join(self.ticket(repo, number), name)
        os.makedirs(session, exist_ok=True)
        with open(os.path.join(session, "prompt.md"), "w", encoding="utf-8") as handle:
            handle.write("prompt")
        with open(os.path.join(session, "runtime"), "w", encoding="utf-8") as handle:
            handle.write(runtime + "\n")
        return session

    def top(self, repo="app", number=7, runtime="muse", role=None):
        session = self.ticket(repo, number)
        os.makedirs(session, exist_ok=True)
        with open(os.path.join(session, "runtime"), "w", encoding="utf-8") as handle:
            handle.write(runtime + "\n")
        if role is not None:
            with open(os.path.join(session, "role"), "w", encoding="utf-8") as handle:
                handle.write(role + "\n")
        return session

    def write_log(self, session, text, mtime):
        target = os.path.join(session, "out.log")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.utime(target, (mtime, mtime))
        return target

    def test_a_resumed_top_level_log_wins_over_a_stale_leaf(self):
        old = self.leaf("worker-0")
        self.write_log(old, muse_line("run.output.delta", {"text": "old run"}) + "\n", self.OLD)
        top = self.top()
        self.write_log(top, muse_line("run.output.delta", {"text": "new run"}) + "\n", self.NEW)
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["new run"])

    def test_a_newer_leaf_still_wins_over_a_stale_top_level(self):
        top = self.top()
        self.write_log(top, muse_line("run.output.delta", {"text": "top run"}) + "\n", self.OLD)
        new = self.leaf("worker-0")
        self.write_log(new, muse_line("run.output.delta", {"text": "leaf run"}) + "\n", self.NEW)
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["leaf run"])

    def test_an_appended_resume_in_one_file_reads_both_runs(self):
        session = self.leaf("worker-0")
        self.write_log(
            session,
            "".join(
                line + "\n"
                for line in (
                    muse_line("run.lifecycle.started", {"prompt": "Do it."}),
                    muse_line("run.output.delta", {"text": "Working"}),
                    muse_line("run.terminal.completed", {"text": "Done."}),
                    muse_line("run.lifecycle.started", {"prompt": "Continue."}),
                    muse_line("run.output.delta", {"text": "Still going."}),
                )
            ),
            self.NEW,
        )
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(
            [row["text"] for row in got["lines"]],
            ["Do it.", "Working", "Done.", "Continue.", "Still going."],
        )

    def test_roles_stay_separate_when_following_live_activity(self):
        worker = self.leaf("worker-0")
        self.write_log(
            worker, muse_line("run.output.delta", {"text": "worker run"}) + "\n", self.NEW
        )
        reviewer = self.leaf("reviewer-0")
        self.write_log(
            reviewer, muse_line("run.output.delta", {"text": "reviewer run"}) + "\n", self.NEW
        )
        self.assertEqual(
            peek.peek_for_ticket("app", 7, root=self.root)["lines"][0]["text"], "worker run"
        )
        self.assertEqual(
            peek.peek_for_ticket("app", 7, "reviewer", root=self.root)["lines"][0]["text"],
            "reviewer run",
        )

    def test_a_mtime_tie_breaks_toward_the_highest_generation(self):
        old = self.leaf("worker-0")
        self.write_log(old, muse_line("run.output.delta", {"text": "old run"}) + "\n", self.NEW)
        new = self.leaf("worker-1")
        self.write_log(new, muse_line("run.output.delta", {"text": "new run"}) + "\n", self.NEW)
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual([row["text"] for row in got["lines"]], ["new run"])

    def test_a_mtime_tie_between_legacy_and_leaf_prefers_the_leaf(self):
        top = self.top()
        self.write_log(top, muse_line("run.output.delta", {"text": "top run"}) + "\n", self.NEW)
        leaf = self.leaf("worker-0")
        self.write_log(leaf, muse_line("run.output.delta", {"text": "leaf run"}) + "\n", self.NEW)
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual([row["text"] for row in got["lines"]], ["leaf run"])

    def test_a_legacy_role_record_still_filters(self):
        old = self.leaf("worker-0")
        self.write_log(old, muse_line("run.output.delta", {"text": "old run"}) + "\n", self.OLD)
        top = self.top(role="reviewer")
        self.write_log(top, muse_line("run.output.delta", {"text": "top run"}) + "\n", self.NEW)
        self.assertEqual(
            peek.peek_for_ticket("app", 7, root=self.root)["lines"][0]["text"], "old run"
        )
        self.assertEqual(
            peek.peek_for_ticket("app", 7, "reviewer", root=self.root)["lines"][0]["text"],
            "top run",
        )

    def test_a_session_with_an_unknown_runtime_still_reads_the_healthy_one(self):
        healthy = self.leaf("worker-0")
        self.write_log(
            healthy, muse_line("run.output.delta", {"text": "healthy run"}) + "\n", self.OLD
        )
        bogus = self.leaf("worker-1", runtime="bogus")
        self.write_log(bogus, muse_line("run.output.delta", {"text": "bogus run"}) + "\n", self.NEW)
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["healthy run"])

    def test_a_session_without_an_activity_file_still_reads_the_healthy_one(self):
        healthy = self.leaf("worker-0")
        self.write_log(
            healthy, muse_line("run.output.delta", {"text": "healthy run"}) + "\n", self.OLD
        )
        self.leaf("worker-1")
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["healthy run"])

    def test_a_resumed_root_without_a_runtime_record_reads_the_live_log(self):
        import shutil

        old = self.leaf("worker-0")
        self.write_log(old, muse_line("run.output.delta", {"text": "old run"}) + "\n", self.OLD)
        ticket = self.ticket()
        os.makedirs(ticket, exist_ok=True)
        # A scrubbed captured slice of a real resumed root (ticket 1957).
        fixture = os.path.join(os.path.dirname(__file__), "fixtures", "resumed-root-out.log")
        shutil.copy(fixture, os.path.join(ticket, "out.log"))
        os.utime(os.path.join(ticket, "out.log"), (self.NEW, self.NEW))
        self.assertFalse(os.path.exists(os.path.join(ticket, "runtime")))
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [
                ("prompt", "Continue the migration."),
                ("says", "Picking up where the previous run stopped."),
                ("subagent_spawn", "-> subagent_spawn | success"),
                ("subagent_spawn", "+1 line"),
                ("says", "First verdict back, waiting on the second."),
                ("subagent_wait", "-> subagent_wait | success"),
                ("subagent_wait", "ready, count 1"),
                ("says", "Resumed run finished."),
            ],
        )
        for row in got["lines"]:
            self.assertNotIn("{", row["text"])
            self.assertNotIn("}", row["text"])

    def test_a_newer_leaf_still_wins_when_the_root_has_no_runtime_record(self):
        top = self.ticket()
        os.makedirs(top, exist_ok=True)
        self.write_log(top, muse_line("run.output.delta", {"text": "top run"}) + "\n", self.OLD)
        new = self.leaf("worker-0")
        self.write_log(new, muse_line("run.output.delta", {"text": "leaf run"}) + "\n", self.NEW)
        self.assertFalse(os.path.exists(os.path.join(top, "runtime")))
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["leaf run"])

    def test_a_fresh_leaf_without_a_record_falls_back_to_the_recorded_leaf(self):
        old = self.leaf("worker-0")
        self.write_log(old, muse_line("run.output.delta", {"text": "old run"}) + "\n", self.OLD)
        fresh = self.leaf("worker-1")
        os.remove(os.path.join(fresh, "runtime"))
        ticket = self.ticket()
        self.write_log(ticket, muse_line("run.output.delta", {"text": "top run"}) + "\n", self.NEW)
        self.assertFalse(os.path.exists(os.path.join(ticket, "runtime")))
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["top run"])

    def test_a_bare_root_without_a_record_still_reads_the_healthy_leaf(self):
        healthy = self.leaf("worker-0")
        self.write_log(
            healthy, muse_line("run.output.delta", {"text": "healthy run"}) + "\n", self.NEW
        )
        ticket = self.ticket()
        with open(os.path.join(ticket, "prompt.md"), "w", encoding="utf-8") as handle:
            handle.write("prompt")
        self.assertFalse(os.path.exists(os.path.join(ticket, "runtime")))
        self.assertFalse(os.path.exists(os.path.join(ticket, "out.log")))
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["healthy run"])

    def test_a_removed_leaf_runtime_never_hides_the_live_root_log(self):
        stale = self.leaf("worker-0")
        self.write_log(stale, muse_line("run.output.delta", {"text": "stale run"}) + "\n", self.OLD)
        removed = self.leaf("worker-1", runtime="opencode")
        self.write_log(
            removed, muse_line("run.output.delta", {"text": "removed run"}) + "\n", self.OLD
        )
        ticket = self.ticket()
        os.makedirs(ticket, exist_ok=True)
        self.write_log(ticket, muse_line("run.output.delta", {"text": "live run"}) + "\n", self.NEW)
        self.assertFalse(os.path.exists(os.path.join(ticket, "runtime")))
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["live run"])

    def test_a_mixed_history_never_points_the_root_at_the_wrong_stream(self):
        stale = self.leaf("worker-0")
        self.write_log(stale, muse_line("run.output.delta", {"text": "stale run"}) + "\n", self.OLD)
        other = self.leaf("worker-1", runtime="omp")
        handle = os.path.join(other, "session-1.jsonl")
        with open(handle, "w", encoding="utf-8") as stream:
            stream.write(omp_line("other run") + "\n")
        os.utime(handle, (self.OLD, self.OLD))
        ticket = self.ticket()
        os.makedirs(ticket, exist_ok=True)
        self.write_log(ticket, muse_line("run.output.delta", {"text": "live run"}) + "\n", self.NEW)
        self.assertFalse(os.path.exists(os.path.join(ticket, "runtime")))
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["live run"])

    def test_a_mixed_root_reads_the_newest_stream_not_the_inherited_one(self):
        stale = self.leaf("worker-0")
        self.write_log(stale, muse_line("run.output.delta", {"text": "stale run"}) + "\n", self.OLD)
        other = self.leaf("worker-1", runtime="omp")
        handle = os.path.join(other, "session-1.jsonl")
        with open(handle, "w", encoding="utf-8") as stream:
            stream.write(omp_line("other run") + "\n")
        os.utime(handle, (self.OLD, self.OLD))
        ticket = self.ticket()
        os.makedirs(ticket, exist_ok=True)
        stale_handle = os.path.join(ticket, "session-1.jsonl")
        with open(stale_handle, "w", encoding="utf-8") as stream:
            stream.write(omp_line("stale root run") + "\n")
        os.utime(stale_handle, (self.OLD, self.OLD))
        self.write_log(ticket, muse_line("run.output.delta", {"text": "live run"}) + "\n", self.NEW)
        self.assertFalse(os.path.exists(os.path.join(ticket, "runtime")))
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["live run"])

    def test_a_damaged_legacy_role_record_still_reads_the_healthy_leaf(self):
        healthy = self.leaf("worker-0")
        self.write_log(
            healthy, muse_line("run.output.delta", {"text": "healthy run"}) + "\n", self.OLD
        )
        ticket = self.ticket()
        os.makedirs(ticket, exist_ok=True)
        with open(os.path.join(ticket, "role"), "w", encoding="utf-8") as handle:
            handle.write("bogus\n")
        self.write_log(ticket, muse_line("run.output.delta", {"text": "top run"}) + "\n", self.NEW)
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["healthy run"])

    def test_an_unreadable_activity_file_still_reads_the_healthy_one(self):
        from unittest import mock

        healthy = self.leaf("worker-0")
        self.write_log(
            healthy, muse_line("run.output.delta", {"text": "healthy run"}) + "\n", self.OLD
        )
        bad = self.leaf("worker-1")
        target = self.write_log(
            bad, muse_line("run.output.delta", {"text": "bad run"}) + "\n", self.NEW
        )
        real_getmtime = os.path.getmtime

        def _getmtime(path):
            if path == target:
                raise OSError("cannot read the activity file")
            return real_getmtime(path)

        with mock.patch("os.path.getmtime", side_effect=_getmtime):
            got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual([row["text"] for row in got["lines"]], ["healthy run"])

    def test_the_fixture_reads_a_status_never_raw_json(self):
        import shutil

        ticket = self.ticket()
        os.makedirs(ticket, exist_ok=True)
        # A scrubbed captured slice of real one-line verdicts (ticket 1957).
        fixture = os.path.join(os.path.dirname(__file__), "fixtures", "subagent-result.jsonl")
        shutil.copy(fixture, os.path.join(ticket, "out.log"))
        with open(os.path.join(ticket, "runtime"), "w", encoding="utf-8") as handle:
            handle.write("muse\n")
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [
                ("prompt", "Route the subagent verdicts."),
                ("says", "Checking the roster first."),
                ("subagent_spawn", "-> subagent_spawn | success"),
                ("subagent_spawn", "+1 line"),
                ("says", "First verdict back, waiting on the second."),
                ("subagent_wait", "-> subagent_wait | success"),
                ("subagent_wait", "ready, count 2"),
                ("says", "Routed both verdicts."),
            ],
        )
        for row in got["lines"]:
            self.assertNotIn("{", row["text"])
            self.assertNotIn("}", row["text"])

    def test_every_real_subagent_tool_reads_a_status_never_raw_json(self):
        bodies = [
            ("subagent_spawn", {"status": "accepted", "count": 2}),
            ("subagent_wait", {"status": "ready", "count": 2}),
            ("subagent_read_result", {"status": "ready", "count": 1}),
            ("subagent_status", {"status": "rejected", "reason": "invalid_input"}),
            ("subagent_send_message", {"status": "sent", "count": 1}),
        ]
        ticket = self.ticket()
        os.makedirs(ticket, exist_ok=True)
        with open(os.path.join(ticket, "out.log"), "w", encoding="utf-8") as handle:
            for tool_name, body in bodies:
                handle.write(
                    muse_line(
                        "tool.result",
                        {
                            "correlation_facts": {
                                "outcome": "success",
                                "tool_name": tool_name,
                            },
                            "text": json.dumps(body),
                        },
                    )
                    + "\n"
                )
        with open(os.path.join(ticket, "runtime"), "w", encoding="utf-8") as handle:
            handle.write("muse\n")
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        kinds = [(row["kind"], row["text"]) for row in got["lines"]]
        for tool_name, _body in bodies:
            self.assertIn((tool_name, f"-> {tool_name} | success"), kinds)
        for row in got["lines"]:
            self.assertNotIn("{", row["text"])
            self.assertNotIn("}", row["text"])


class LatestTranscriptAt(unittest.TestCase):
    """Ticket 2309: the transcript time shares the detail view's session pick."""

    OLD = 1_700_000_000.0
    NEW = 1_800_000_000.0

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(self._clean)

    def _clean(self):
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)

    def ticket(self, repo="app", number=7):
        return os.path.join(self.root, f"{repo}-{number}")

    def leaf(self, name, repo="app", number=7, runtime="muse"):
        session = os.path.join(self.ticket(repo, number), name)
        os.makedirs(session, exist_ok=True)
        with open(os.path.join(session, "prompt.md"), "w", encoding="utf-8") as handle:
            handle.write("prompt")
        with open(os.path.join(session, "runtime"), "w", encoding="utf-8") as handle:
            handle.write(runtime + "\n")
        return session

    def write_log(self, session, text, mtime):
        target = os.path.join(session, "out.log")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.utime(target, (mtime, mtime))
        return target

    def test_latest_transcript_at_reads_the_live_activity_mtime(self):
        old = self.leaf("worker-0")
        self.write_log(old, "old\n", self.OLD)
        new = self.leaf("worker-1")
        self.write_log(new, "new\n", self.NEW)
        self.assertEqual(peek.latest_transcript_at("app", 7, root=self.root), self.NEW)

    def test_latest_transcript_at_misses_without_activity(self):
        self.leaf("worker-0")
        self.assertIsNone(peek.latest_transcript_at("app", 7, root=self.root))
        self.assertIsNone(peek.latest_transcript_at("app", 99, root=self.root))


class PeekScrubbedFixtures(unittest.TestCase):
    """Both committed fixtures are scrubbed captured slices (ticket 1957).

    `resumed-root-out.log` and `subagent-result.jsonl` carry the full
    observed `muse exec --json` envelope (microsecond `recorded_at`,
    `sequence`, `run_stream` linkage, roster noise, a terminal echo
    joining every message of its run) with generic stand-in texts, the
    shape the round-2 UI review of #1884 required instead of the old
    hand-written synthetic records.
    """

    FIXTURES = ("resumed-root-out.log", "subagent-result.jsonl")

    def records(self, name):
        path = os.path.join(os.path.dirname(__file__), "fixtures", name)
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_every_record_carries_the_full_envelope(self):
        for name in self.FIXTURES:
            with self.subTest(fixture=name):
                records = self.records(name)
                self.assertGreater(len(records), 6)
                stamps = [entry["recorded_at"] for entry in records]
                self.assertTrue(all(isinstance(stamp, int) for stamp in stamps))
                self.assertTrue(all(stamp >= 10**15 for stamp in stamps))
                self.assertEqual(stamps, sorted(stamps))
                sequences = [entry["sequence"] for entry in records]
                self.assertEqual(sequences, sorted(sequences))
                for entry in records:
                    self.assertIn("run_stream", entry["payload"])
                    self.assertIn("id", entry["payload"]["run_stream"])

    def test_roster_noise_and_the_terminal_echo_read_nothing_twice(self):
        for name in self.FIXTURES:
            with self.subTest(fixture=name):
                records = self.records(name)
                types = [entry["payload_type"] for entry in records]
                self.assertIn("task.lifecycle.status", types)
                self.assertIn("run.usage", types)
                terminal = [
                    entry for entry in records if entry["payload_type"] == "run.terminal.completed"
                ]
                self.assertEqual(len(terminal), 1)
                deltas = "".join(
                    entry["payload"]["text"]
                    for entry in records
                    if entry["payload_type"] == "run.output.delta"
                )
                self.assertEqual(terminal[0]["payload"]["text"], deltas)


class FakePeek:
    """An injected peek reader: a canned document, recorded calls."""

    def __init__(self, doc=None, error=None):
        self.doc = doc or {
            "state": "ready",
            "lines": [{"at": "2026-11-07T19:42:16-03:00", "text": "working"}],
            "truncated": False,
        }
        self.error = error
        self.calls = []

    def __call__(self, repo, number, last, role):
        self.calls.append((repo, number, last, role))
        if self.error is not None:
            raise self.error
        return self.doc


class PeekView(ServeCase):
    """The `/v1/peek` route over an injected reader (loopback only)."""

    def start(self, fake, **kwargs):
        kwargs.setdefault("peek_fn", fake)
        return self.start_server(FakeBuilder(healthy_doc()), **kwargs)

    def get_json(self, server, target):
        status, _, body = self.fetch(server, "GET", target)
        return status, json.loads(body)

    def test_peek_returns_the_reader_document(self):
        fake = FakePeek()
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7")
        self.assertEqual(status, 200)
        self.assertEqual(doc["peek"]["state"], "ready")
        self.assertEqual(doc["peek"]["lines"][0]["text"], "working")
        self.assertEqual(fake.calls, [("app", 7, None, None)])

    def test_peek_without_a_last_reads_entries_not_lines(self):
        """With no `?last=` the seam asks for the entry-bounded
        document and passes a bounded one through whole, never cut
        to a line count."""
        fake = FakePeek(
            doc={
                "state": "ready",
                "lines": [
                    {"at": "2026-11-07T19:42:16-03:00", "kind": "bash", "text": f"line {n}"}
                    for n in range(peek.MAX_LINES + 10)
                ],
                "truncated": True,
            }
        )
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7")
        self.assertEqual(status, 200)
        self.assertEqual(fake.calls, [("app", 7, None, None)])
        self.assertEqual(len(doc["peek"]["lines"]), peek.MAX_LINES + 10)
        self.assertTrue(doc["peek"]["truncated"])

    def test_peek_default_caps_an_oversized_reader_at_the_seam(self):
        """With no `?last=` an oversized reader is capped (ticket 1970).

        Only the production reader's own entry cap used to bound the
        default document, so an injected `peek_fn` returning thousands
        of rows flowed through whole; the seam now keeps the newest
        rows within the peek row cap and marks the cut.
        """
        cap = peek.MAX_DEFAULT_ROWS
        oversized = cap + 25
        fake = FakePeek(
            doc={
                "state": "ready",
                "lines": [
                    {"at": "t", "kind": "says", "text": f"line {n}", "head": n % 2 == 0}
                    for n in range(oversized)
                ],
                "truncated": False,
            }
        )
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7")
        self.assertEqual(status, 200)
        self.assertEqual(fake.calls, [("app", 7, None, None)])
        rows = doc["peek"]["lines"]
        self.assertEqual(len(rows), cap)
        self.assertEqual(rows[0]["text"], f"line {oversized - cap}")
        self.assertEqual(rows[-1]["text"], f"line {oversized - 1}")
        self.assertTrue(doc["peek"]["truncated"])

    def test_peek_default_at_the_cap_passes_whole(self):
        """A default document at the seam cap still passes whole."""
        cap = peek.MAX_DEFAULT_ROWS
        fake = FakePeek(
            doc={
                "state": "ready",
                "lines": [{"at": "t", "kind": "says", "text": f"line {n}"} for n in range(cap)],
                "truncated": False,
            }
        )
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7")
        self.assertEqual(status, 200)
        self.assertEqual(len(doc["peek"]["lines"]), cap)
        self.assertFalse(doc["peek"]["truncated"])

    def test_production_default_document_fits_the_seam_cap(self):
        """The largest production default document fits the seam cap.

        Forty kept multi-row entries read head plus count, the newest
        alone with its bounded body, so the production reader never
        trips the seam cap the previous test pins.
        """
        self.assertEqual(peek.MAX_DEFAULT_ROWS, peek.MAX_ENTRIES * 2 + peek.MAX_ENTRY_BODY)
        import shutil

        tmp = tempfile.mkdtemp(prefix="korapy-peek-cap-")
        self.addCleanup(shutil.rmtree, tmp, True)
        big = "\n".join(f"output line {n}" for n in range(30))
        target = os.path.join(tmp, "session.jsonl")
        with open(target, "w", encoding="utf-8") as handle:
            for n in range(60):
                handle.write(
                    real_line(
                        "tool.result",
                        {
                            "correlation_facts": {"outcome": "success", "tool_name": "bash"},
                            "text": f"command {n}\n{big}",
                        },
                    )
                    + "\n"
                )
        got = peek.read_peek_file(target)
        self.assertTrue(got["truncated"])
        self.assertEqual(len(got["lines"]), peek.MAX_DEFAULT_ROWS)

    def test_peek_last_clamps_and_role_passes_through(self):
        fake = FakePeek()
        server, _ = self.start(fake)
        status, _ = self.get_json(server, "/v1/peek?repo=app&number=7&last=999&role=reviewer")
        self.assertEqual(status, 200)
        self.assertEqual(fake.calls, [("app", 7, peek.MAX_LINES, "reviewer")])
        fake.calls.clear()
        status, _ = self.get_json(server, "/v1/peek?repo=app&number=7&last=2")
        self.assertEqual(status, 200)
        self.assertEqual(fake.calls, [("app", 7, 2, None)])

    def test_peek_handler_enforces_the_bounds_on_any_reader(self):
        fake = FakePeek(
            doc={
                "state": "ready",
                "lines": [
                    {"at": "2026-11-07T19:42:16-03:00", "text": "first"},
                    {"at": "2026-11-07T19:42:16-03:00" + "x" * 200, "text": "y" * 500},
                    {"at": "2026-11-07T19:42:16-03:00", "text": "third"},
                ],
                "truncated": False,
            }
        )
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7&last=2")
        self.assertEqual(status, 200)
        self.assertEqual(len(doc["peek"]["lines"]), 2)
        self.assertTrue(doc["peek"]["truncated"])
        self.assertEqual(doc["peek"]["lines"][0]["text"], "y" * 500)
        self.assertLessEqual(len(doc["peek"]["lines"][0]["text"]), peek.SAYS_WIDTH + 1)
        self.assertLessEqual(len(doc["peek"]["lines"][0]["at"]), peek.STAMP_WIDTH)

    def test_peek_handler_caps_tool_rows_but_not_mid_word_messages(self):
        full = "word " * 600
        fake = FakePeek(
            doc={
                "state": "ready",
                "lines": [
                    {"at": "t", "kind": "bash", "text": "z" * 500},
                    {"at": "t", "kind": "says", "text": full},
                ],
                "truncated": False,
            }
        )
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7")
        self.assertEqual(status, 200)
        rows = doc["peek"]["lines"]
        self.assertLessEqual(len(rows[0]["text"]), peek.LINE_WIDTH)
        text = rows[1]["text"]
        self.assertLessEqual(len(text), peek.SAYS_WIDTH + 1)
        self.assertTrue(text.endswith("…"), text[-10:])
        prefix = text[:-1]
        self.assertTrue(full.startswith(prefix))
        self.assertEqual(full[len(prefix)], " ")

    def test_peek_passes_kinds_through_capped(self):
        fake = FakePeek(
            doc={
                "state": "ready",
                "lines": [
                    {"at": "t", "kind": "says", "text": "hi"},
                    {"at": "t", "kind": "bash", "text": "run it"},
                    {"at": "t", "kind": "result", "text": "-> bash | success"},
                    {"at": "t", "kind": "error", "text": "-> bash | failed"},
                    {"at": "t", "text": "no kind reads says"},
                    {"at": "t", "kind": "", "text": "blank kind reads says"},
                    {"at": "t", "kind": "x" * 100, "text": "long kind is capped"},
                ],
                "truncated": False,
            }
        )
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7")
        self.assertEqual(status, 200)
        kinds = [row["kind"] for row in doc["peek"]["lines"]]
        self.assertEqual(
            kinds, ["says", "bash", "result", "error", "says", "says", "x" * peek.KIND_WIDTH]
        )

    def test_peek_handler_names_the_reason_for_bare_rows(self):
        """A bare `unknown` says why in the detail line (ticket 1788).

        A non-dict row is no record at all; a dict row with no usable
        text keeps its kind but reads the reason as its text, the way
        `render_kinds` names corruption, instead of a bare `unknown`
        no diagnosis can be told apart from.
        """
        from korapy.runtimes import tail

        fake = FakePeek(
            doc={
                "state": "ready",
                "lines": [
                    "oops",
                    {"at": "t", "kind": "says", "text": ""},
                    {"at": "t", "kind": "", "text": "  "},
                    {"at": "t", "kind": "result", "text": "-> bash | success", "head": True},
                    {"at": "t", "kind": "result", "text": "line 0 ok", "head": False},
                ],
                "truncated": False,
            }
        )
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7")
        self.assertEqual(status, 200)
        rows = doc["peek"]["lines"]
        self.assertEqual(
            [(row["kind"], row["text"]) for row in rows[:3]],
            [
                ("unknown", tail.NOT_A_RECORD),
                ("says", tail.EMPTY_TEXT),
                ("says", tail.EMPTY_TEXT),
            ],
        )
        self.assertEqual(
            [(row["kind"], row["text"], row["head"]) for row in rows[3:]],
            [("result", "-> bash | success", True), ("result", "line 0 ok", False)],
        )
        self.assertEqual([row["head"] for row in rows[:3]], [True, True, True])

    def test_peek_not_available_is_a_200_document(self):
        fake = FakePeek(doc={"state": "not-available", "lines": [], "truncated": False})
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=99")
        self.assertEqual(status, 200)
        self.assertEqual(doc["peek"]["state"], "not-available")
        self.assertEqual(doc["peek"]["lines"], [])

    def test_peek_needs_repo_number_and_a_valid_last(self):
        fake = FakePeek()
        server, _ = self.start(fake)
        for target in (
            "/v1/peek?repo=app",
            "/v1/peek?number=7",
            "/v1/peek?repo=app&number=seven",
            "/v1/peek?repo=app&number=7&last=many",
            "/v1/peek?repo=app&number=7&last=0",
        ):
            with self.subTest(target=target):
                status, doc = self.get_json(server, target)
                self.assertEqual(status, 400, target)
                self.assertIn("error", doc)
        self.assertEqual(fake.calls, [])

    def test_fixture_peek_answers_the_committed_entry_offline(self):
        from korapy import serve

        reader = serve.fixture_peek("docs/assets/dashboard-fixture.json")
        got = reader("repo-a", 41, peek.MAX_LINES, None)
        self.assertEqual(got["state"], "ready")
        self.assertTrue(got["lines"])
        missing = reader("repo-a", 99, peek.MAX_LINES, None)
        self.assertEqual(missing["state"], "not-available")

    def test_fixture_peek_names_bare_rows_and_passes_record_heads(self):
        """The fixture fallback reads the shared words (ticket 1788).

        A non-dict fixture row is no record and says so through the
        same constants the live handler uses; a dict row with no
        usable text reads the reason as its text with its head
        defaulted, so the pane folds fixture records the way it
        folds live ones.
        """
        import shutil
        import tempfile

        from korapy import serve
        from korapy.runtimes import tail

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        fixture = {
            "peek": {
                "app#7": {
                    "state": "ready",
                    "lines": [
                        {"at": "t", "kind": "result", "text": "-> bash | success", "head": True},
                        {"at": "t", "kind": "result", "text": "line 0 ok", "head": False},
                        {"at": "t", "kind": "says", "text": ""},
                        "oops",
                    ],
                    "truncated": False,
                }
            }
        }
        target = os.path.join(tmp, "fixture.json")
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(fixture, handle)
        reader = serve.fixture_peek(target)
        got = reader("app", 7, peek.MAX_LINES, None)
        self.assertEqual(got["state"], "ready")
        rows = got["lines"]
        self.assertEqual(
            [(row["kind"], row["text"], row["head"]) for row in rows[:2]],
            [("result", "-> bash | success", True), ("result", "line 0 ok", False)],
        )
        self.assertEqual(
            (rows[2]["kind"], rows[2]["text"], rows[2]["head"]),
            ("says", tail.EMPTY_TEXT, True),
        )
        self.assertEqual(
            rows[3],
            {
                "at": peek.MISSING_STAMP,
                "kind": peek.UNKNOWN_KIND,
                "text": tail.NOT_A_RECORD,
                "head": True,
            },
        )

    def test_peek_failure_is_a_generic_500(self):
        fake = FakePeek(error=OSError("gone"))
        server, _ = self.start(fake)
        status, doc = self.get_json(server, "/v1/peek?repo=app&number=7")
        self.assertEqual(status, 500)
        self.assertEqual(doc, {"error": "peek unavailable"})


if __name__ == "__main__":
    unittest.main()
