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

    def test_missing_stamp_reads_unknown_never_a_guess(self):
        target = self.path(omp_line("hello"))
        got = peek.read_peek_file(target)
        self.assertEqual(got["lines"][0]["at"], "unknown")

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

    def test_byte_cap_reads_only_the_tail_and_marks_truncation(self):
        target = self.path(*[omp_line(f"line {n} " + "y" * 200) for n in range(10)])
        got = peek.read_peek_file(target, max_bytes=400)
        self.assertTrue(got["truncated"])
        self.assertLessEqual(len(got["lines"]), 3)
        self.assertTrue(got["lines"][-1]["text"].startswith("line 9 "))
        self.assertLessEqual(len(got["lines"][-1]["text"]), peek.LINE_WIDTH)

    def test_stale_size_still_returns_the_tail_marked_truncated(self):
        from unittest import mock

        target = self.path(*[omp_line(f"line {n} " + "y" * 200) for n in range(10)])
        with mock.patch("os.path.getsize", return_value=10):
            got = peek.read_peek_file(target, max_bytes=400)
        self.assertTrue(got["truncated"])
        self.assertTrue(got["lines"][-1]["text"].startswith("line 9 "))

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
            muse_line("run.output.delta", {"text": "Working"}),
            muse_line("run.output.delta", {"text": " on"}),
            muse_line("run.output.delta", {"text": " it."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(len(got["lines"]), 1)
        self.assertEqual(got["lines"][0]["text"], "Working on it.")
        self.assertEqual(got["lines"][0]["kind"], "says")
        self.assertEqual(got["lines"][0]["at"], peek.MISSING_STAMP)

    def test_a_rendered_line_between_fragments_starts_a_new_span(self):
        target = self.path(
            muse_line("run.output.delta", {"text": "Working"}),
            muse_line("run.output.delta", {"text": " on it."}),
            muse_line(
                "tool.result",
                {"correlation_facts": {"outcome": "success", "tool_name": "read"}},
            ),
            muse_line("run.output.delta", {"text": "Done"}),
            muse_line("run.output.delta", {"text": " here."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [row["text"] for row in got["lines"]],
            ["Working on it.", "-> read | success", "Done here."],
        )

    def test_skipped_records_do_not_split_a_span(self):
        target = self.path(
            muse_line("run.output.delta", {"text": "Working"}),
            muse_line("task.lifecycle.status", {"event": {"message": "noise"}}),
            muse_line("run.output.delta", {"text": " on it."}),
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
            muse_line("run.output.delta", {"text": "Working"}),
            tail_text=muse_line("run.output.delta", {"text": " on it."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual([row["text"] for row in got["lines"]], ["Working"])

    def test_a_trailing_span_flushes_at_the_end(self):
        target = self.path(
            muse_line("run.lifecycle.started", {"prompt": "Do the thing."}),
            muse_line("run.output.delta", {"text": "Working"}),
            muse_line("run.output.delta", {"text": " on it."}),
        )
        got = peek.read_peek_file(target)
        self.assertEqual(
            [row["text"] for row in got["lines"]],
            ["Do the thing.", "Working on it."],
        )

    def test_a_joined_span_counts_as_one_line_and_is_capped(self):
        target = self.path(
            *[muse_line("run.output.delta", {"text": f"word{n} "}) for n in range(10)],
            muse_line("run.output.delta", {"text": "y" * 500}),
        )
        got = peek.read_peek_file(target, max_lines=3)
        self.assertEqual(len(got["lines"]), 1)
        self.assertFalse(got["truncated"])
        self.assertLessEqual(len(got["lines"][0]["text"]), peek.LINE_WIDTH)
        self.assertTrue(got["lines"][0]["text"].startswith("word0 word1"))


class PeekKinds(unittest.TestCase):
    """Every peek line carries its kind (ticket 1771).

    `says` for the agent's words, the tool's own name for a call,
    `result` (or `error`) for a result, and `unknown` only for a
    genuinely unparseable line, with the reason as its text. The
    missing-stamp and unknown-kind words are pinned here: the TUI
    matches them through the serve contract (see `tui/src/peek.rs`).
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
            "result": tail.RESULT,
            "error": tail.ERROR,
            "unknown": tail.UNKNOWN,
        }

    def test_kind_words_are_pinned(self):
        self.assertEqual(
            self.kinds(),
            {"says": "says", "result": "result", "error": "error", "unknown": "unknown"},
        )
        self.assertEqual(peek.MISSING_STAMP, "unknown")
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
                    [("error", "-> bash | " + outcome.strip()), ("error", "boom")],
                )

    def test_a_result_carries_its_output_lines_behind_the_summary(self):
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
            [("result", "-> read | success"), ("result", "one"), ("result", "two")],
        )

    def test_consecutive_results_keep_one_summary_per_record(self):
        """Two back-to-back results keep both summaries (ticket 1771).

        The serve side renders one `-> tool | outcome` summary line
        per `tool.result` record with the output behind it; the pane
        folds on that boundary, so the second summary must survive as
        its own line instead of merging into the first record.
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
            [
                ("result", "-> bash | success"),
                ("result", "line 0 ok"),
                ("result", "-> edit | success"),
                ("result", "applied"),
            ],
        )

    def test_a_captured_stream_coalesces_with_kinds(self):
        """Token-sized deltas, a tool call, a long result, a final message."""
        words = "The cache layout is ready for review now".split()
        deltas = [words[0]] + [" " + word for word in words[1:]]
        target = self.path(
            *[muse_line("run.output.delta", {"text": piece}) for piece in deltas],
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
            *[muse_line("run.output.delta", {"text": piece}) for piece in ["Ship", " it."]],
        )
        got = peek.read_peek_file(target)
        self.assertEqual(got["state"], "ready")
        rows = got["lines"]
        self.assertEqual(rows[0]["kind"], "says")
        self.assertEqual(rows[0]["text"], "The cache layout is ready for review now")
        self.assertEqual(rows[1]["kind"], "bash")
        self.assertIn("make check", rows[1]["text"])
        self.assertLessEqual(len(rows[1]["text"]), peek.LINE_WIDTH)
        self.assertEqual(rows[2]["kind"], "result")
        self.assertEqual(rows[2]["text"], "-> bash | success")
        self.assertEqual(
            [row["kind"] for row in rows[3:28]], ["result"] * 25, "the long result stays lines"
        )
        self.assertEqual(rows[3]["text"], "line 0 ok")
        self.assertEqual(rows[-1]["kind"], "says")
        self.assertEqual(rows[-1]["text"], "Ship it.")


class PeekRecordBoundary(unittest.TestCase):
    """Every peek row names its record's head (ticket 1788).

    The serve side renders one `-> tool | outcome` summary row per
    `tool.result` record with the output behind it; each row carries
    whether it opens its record, so the pane folds on the contract
    instead of re-inferring the boundary from the `-> ` text prefix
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
                ("result", True),
                ("result", False),
                ("result", True),
                ("result", False),
            ],
        )
        self.assertEqual(
            [row["text"] for row in got["lines"]][2:],
            ["-> bash | success", "line 0 ok", "-> edit | success", "applied"],
        )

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
            [(row["text"], row["head"]) for row in got["lines"]],
            [("-> bash | success", True), ("-> next", False), ("done", False)],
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
        fixture = os.path.join(os.path.dirname(__file__), "fixtures", "resumed-root-out.log")
        shutil.copy(fixture, os.path.join(ticket, "out.log"))
        os.utime(os.path.join(ticket, "out.log"), (self.NEW, self.NEW))
        self.assertFalse(os.path.exists(os.path.join(ticket, "runtime")))
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [
                ("says", "Continue the migration."),
                ("says", "Picking up where the previous run stopped."),
                ("result", "-> subagent_spawn | success"),
                ("result", "accepted, count 1"),
                ("says", "First verdict back, waiting on the second."),
                ("result", "-> subagent_wait | success"),
                ("result", "ready, count 1"),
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
        fixture = os.path.join(os.path.dirname(__file__), "fixtures", "subagent-result.jsonl")
        shutil.copy(fixture, os.path.join(ticket, "out.log"))
        with open(os.path.join(ticket, "runtime"), "w", encoding="utf-8") as handle:
            handle.write("muse\n")
        got = peek.peek_for_ticket("app", 7, root=self.root)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(
            [(row["kind"], row["text"]) for row in got["lines"]],
            [
                ("says", "Route the subagent verdicts."),
                ("says", "Checking the roster first."),
                ("result", "-> subagent_spawn | success"),
                ("result", "accepted, count 2"),
                ("says", "First verdict back, waiting on the second."),
                ("result", "-> subagent_wait | success"),
                ("result", "ready, count 2"),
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
            self.assertIn(("result", f"-> {tool_name} | success"), kinds)
        for row in got["lines"]:
            self.assertNotIn("{", row["text"])
            self.assertNotIn("}", row["text"])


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
        self.assertEqual(fake.calls, [("app", 7, peek.MAX_LINES, None)])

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
        self.assertLessEqual(len(doc["peek"]["lines"][0]["text"]), peek.LINE_WIDTH)
        self.assertLessEqual(len(doc["peek"]["lines"][0]["at"]), peek.STAMP_WIDTH)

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
