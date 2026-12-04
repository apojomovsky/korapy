"""The hold predicate every resume path checks. Fakes only."""

import unittest

from korapy import hold, settings


def reader(mapping, calls=None, kinds=None):
    """A read_labels fake serving label lists from a {(kind, repo, number): labels} map."""

    def read(kind, repo, number):
        if calls is not None:
            calls.append((kind, repo, number))
        if kinds is not None:
            kinds.append(kind)
        key = (kind, repo, number)
        if key not in mapping:
            raise AssertionError(f"unexpected read {key}")
        value = mapping[key]
        if isinstance(value, Exception):
            raise value
        return value() if callable(value) else value

    return read


def raising(err):
    def read(kind, repo, number):
        raise err

    return read


class LabelsHeldTest(unittest.TestCase):
    def test_no_hold(self):
        self.assertFalse(hold.labels_held([]))
        self.assertFalse(hold.labels_held(["ready"]))
        self.assertFalse(hold.labels_held(None))

    def test_held(self):
        self.assertTrue(hold.labels_held(["hold"]))
        self.assertTrue(hold.labels_held(["ready", "hold"]))

    def test_custom_hold_label(self):
        self.assertTrue(hold.labels_held(["paused"], hold_label="paused"))
        self.assertFalse(hold.labels_held(["hold"], hold_label="paused"))


class ReasonTest(unittest.TestCase):
    def test_free_ticket_resumes(self):
        read = reader({("issue", "app", 7): []})
        self.assertIsNone(hold.reason(read, ("app", 7)))

    def test_free_ticket_and_pr_resume(self):
        read = reader({("issue", "app", 7): [], ("pr", "app", 8): ["ready"]})
        self.assertIsNone(hold.reason(read, ("app", 7), [("app", 8)]))

    def test_held_ticket(self):
        read = reader({("issue", "app", 7): ["hold"]})
        reason = hold.reason(read, ("app", 7))
        self.assertIn("app#7", reason)
        self.assertIn("hold", reason)

    def test_held_linked_pr(self):
        read = reader({("issue", "app", 7): [], ("pr", "app", 8): ["hold"]})
        reason = hold.reason(read, ("app", 7), [("app", 8)])
        self.assertIn("app#7", reason)
        self.assertIn("app#8", reason)
        self.assertIn("hold", reason)

    def test_read_that_raises_is_a_hold(self):
        reason = hold.reason(raising(RuntimeError("flaky")), ("app", 7))
        self.assertIn("app#7", reason)
        self.assertIn("hold", reason)
        self.assertIn("unreadable", reason)

    def test_linked_read_that_raises_is_a_hold(self):
        read = reader({("issue", "app", 7): [], ("pr", "app", 8): RuntimeError("flaky")})
        reason = hold.reason(read, ("app", 7), [("app", 8)])
        self.assertIn("app#7", reason)
        self.assertIn("unreadable", reason)

    def test_junk_reads_are_holds(self):
        for junk in (None, "hold", {"labels": ["hold"]}, ["hold", 7], [None]):
            with self.subTest(junk=junk):
                read = reader({("issue", "app", 7): junk})
                reason = hold.reason(read, ("app", 7))
                self.assertIn("app#7", reason)
                self.assertIn("hold", reason)
                self.assertIn("unreadable", reason)

    def test_duplicates_in_linked_read_once(self):
        calls = []
        read = reader({("issue", "app", 7): [], ("pr", "app", 8): []}, calls=calls)
        self.assertIsNone(hold.reason(read, ("app", 7), [("app", 8), ("app", 8)]))
        self.assertEqual(calls, [("issue", "app", 7), ("pr", "app", 8)])

    def test_custom_hold_label_from_settings(self):
        resolved = settings.resolve(project={"board": {"hold_label": "paused"}}, env={})
        label = resolved["board.hold_label"]
        read = reader({("issue", "app", 7): ["paused"]})
        reason = hold.reason(read, ("app", 7), hold_label=label)
        self.assertIn("paused", reason)
        read = reader({("issue", "app", 7): ["hold"]})
        self.assertIsNone(hold.reason(read, ("app", 7), hold_label=label))

    def test_hold_label_default(self):
        self.assertEqual(settings.REGISTRY["board.hold_label"].default, "hold")
        self.assertIn("korapy.hold", settings.PROVIDERS)

    def test_unparseable_ticket_ref_is_a_hold(self):
        text = hold.reason(reader({}), None)
        self.assertIn("unparseable ticket ref", text)

    def test_unparseable_linked_ref_is_a_hold(self):
        mapping = {("issue", "app", 7): []}
        text = hold.reason(reader(mapping), ("app", 7), [None])
        self.assertIn("unparseable linked ref", text)
        self.assertIn("app#7", text)

    def test_ticket_in_linked_is_not_read_twice(self):
        calls = []
        mapping = {("issue", "app", 7): []}
        self.assertIsNone(hold.reason(reader(mapping, calls), ("app", 7), [("app", 7)]))
        self.assertEqual(calls, [("issue", "app", 7)])

    def test_bare_string_is_not_a_substring_match(self):
        self.assertFalse(hold.labels_held("holds"))
        self.assertFalse(hold.labels_held("withhold"))


NOW = 1_800_000_000.0
MAX_AGE_S = 14 * 86400


def item(repo, number, labels=(), priority="", updated_at=0.0):
    """One open store row as plain data, shaped like the attention inputs."""
    return {
        "repo": repo,
        "number": number,
        "labels": list(labels),
        "priority": priority,
        "tracker_updated_at": updated_at,
    }


class AttentionTest(unittest.TestCase):
    def test_held_high_priority_ticket_is_listed(self):
        got = hold.attention(
            [item("app", 7, ["hold", "priority:high"], "high", NOW - 100)],
            now=NOW,
            max_age_s=MAX_AGE_S,
        )
        self.assertEqual(got, [{"ref": "app#7", "reason": "priority high"}])

    def test_long_held_ticket_is_listed(self):
        got = hold.attention(
            [item("app", 8, ["hold"], "low", NOW - 21 * 86400)],
            now=NOW,
            max_age_s=MAX_AGE_S,
        )
        self.assertEqual(got, [{"ref": "app#8", "reason": "held 21 days"}])

    def test_quiet_when_nothing_qualifies(self):
        rows = [
            item("app", 7, ["hold"], "low", NOW - 100),
            item("app", 8, [], "high", NOW - 100),
            item("app", 9, ["hold"], "low", NOW - MAX_AGE_S),
        ]
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=MAX_AGE_S), [])

    def test_high_priority_wins_over_age_in_one_row(self):
        got = hold.attention(
            [item("app", 7, ["hold"], "high", NOW - 30 * 86400)],
            now=NOW,
            max_age_s=MAX_AGE_S,
        )
        self.assertEqual(got, [{"ref": "app#7", "reason": "priority high"}])

    def test_rows_sort_by_ref(self):
        rows = [
            item("app", 9, ["hold"], "low", NOW - 30 * 86400),
            item("app", 7, ["hold"], "high", NOW - 100),
        ]
        self.assertEqual(
            [found["ref"] for found in hold.attention(rows, now=NOW, max_age_s=MAX_AGE_S)],
            ["app#7", "app#9"],
        )

    def test_custom_hold_label(self):
        rows = [item("app", 7, ["paused"], "high", NOW - 100)]
        self.assertEqual(
            hold.attention(rows, hold_label="paused", now=NOW, max_age_s=MAX_AGE_S),
            [{"ref": "app#7", "reason": "priority high"}],
        )
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=MAX_AGE_S), [])

    def test_malformed_rows_are_skipped(self):
        rows = [
            {"repo": "app", "number": 7},
            {"repo": "", "number": 8, "labels": ["hold"]},
            {"repo": "app", "number": True, "labels": ["hold"]},
            "app#9",
        ]
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=MAX_AGE_S), [])

    def test_unreadable_timestamp_never_flags_age(self):
        rows = [item("app", 7, ["hold"], "low", "soon")]
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=MAX_AGE_S), [])

    def test_board_rank_only_high_priority_ticket_is_listed(self):
        row = item("app", 7, ["hold"], "", NOW - 100)
        row["extra"] = {"priority": "high"}
        self.assertEqual(
            hold.attention([row], now=NOW, max_age_s=MAX_AGE_S),
            [{"ref": "app#7", "reason": "priority high"}],
        )

    def test_urgent_ticket_is_listed(self):
        labeled = item("app", 7, ["hold", "priority:urgent"], "urgent", NOW - 100)
        ranked = item("app", 8, ["hold"], "", NOW - 100)
        ranked["extra"] = {"priority": "urgent"}
        self.assertEqual(
            hold.attention([labeled, ranked], now=NOW, max_age_s=MAX_AGE_S),
            [
                {"ref": "app#7", "reason": "priority urgent"},
                {"ref": "app#8", "reason": "priority urgent"},
            ],
        )

    def test_high_priority_flags_without_a_clock(self):
        rows = [
            item("app", 7, ["hold", "priority:high"], "high", NOW - 100),
            item("app", 8, ["hold"], "low", NOW - 21 * 86400),
        ]
        self.assertEqual(
            hold.attention(rows, now=None, max_age_s=MAX_AGE_S),
            [{"ref": "app#7", "reason": "priority high"}],
        )

    def test_unreadable_window_reads_the_default(self):
        rows = [item("app", 8, ["hold"], "low", NOW - 21 * 86400)]
        for window in ("junk", True, None):
            self.assertEqual(
                hold.attention(rows, now=NOW, max_age_s=window),
                [{"ref": "app#8", "reason": "held 21 days"}],
            )

    def test_negative_window_reads_the_default(self):
        for window in (-1, -0.5, 0, 0.0, float("nan"), float("inf"), float("-inf")):
            with self.subTest(window=window):
                self.assertEqual(hold.window_or_default(window), hold.DEFAULT_HOLD_MAX_AGE_S)
        rows = [item("app", 8, ["hold"], "low", NOW - 100)]
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=-1), [])
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=-0.5), [])
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=0), [])
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=0.0), [])
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=float("nan")), [])
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=float("inf")), [])
        self.assertEqual(hold.attention(rows, now=NOW, max_age_s=float("-inf")), [])
        old = [item("app", 8, ["hold"], "low", NOW - 21 * 86400)]
        self.assertEqual(
            hold.attention(old, now=NOW, max_age_s=float("nan")),
            [{"ref": "app#8", "reason": "held 21 days"}],
        )
        self.assertEqual(
            hold.attention(old, now=NOW, max_age_s=float("inf")),
            [{"ref": "app#8", "reason": "held 21 days"}],
        )

    def test_infinite_window_reads_the_default(self):
        self.assertEqual(hold.window_or_default(float("inf")), hold.DEFAULT_HOLD_MAX_AGE_S)
        self.assertEqual(hold.window_or_default(float("-inf")), hold.DEFAULT_HOLD_MAX_AGE_S)
        old = [item("app", 8, ["hold"], "low", NOW - 21 * 86400)]
        self.assertEqual(
            hold.attention(old, now=NOW, max_age_s=float("inf")),
            [{"ref": "app#8", "reason": "held 21 days"}],
        )

    def test_hold_max_age_setting_default_is_fourteen_days(self):
        self.assertEqual(settings.REGISTRY["board.hold_max_age_s"].default, 14 * 86400)


if __name__ == "__main__":
    unittest.main()
