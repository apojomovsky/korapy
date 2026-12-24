"""The ruled-ledger Home layout reference (docs/20, #1401).

The doc stores the chosen redesign's mockups as the layout reference
the build tickets implement against (#1404) and the prose sections the
reviewer holds them to (1.1, 3, 5, plus the words table). This test
pins the load-bearing parts: every boxed mockup line is exactly its
stated width so a drifted rule fails here instead of shipping a
ragged reference, and the acceptance keywords of the ticket stay in
the doc in the order the ticket names them. Reading the file touches
nothing outside the tree.
"""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "20-tui-dashboard.md"
WORDS = ROOT / "src" / "korapy" / "web" / "next" / "words.js"
WORDS_RS = ROOT / "tui" / "src" / "words.rs"
AGENTS_VIEW_RS = ROOT / "tui" / "src" / "agents_view.rs"
FIXTURE = ROOT / "docs" / "assets" / "dashboard-fixture.json"

#: Boxed-ledger lines start with one of these; title, verdict, chip,
#: strip and hint lines are unboxed and only need to fit.
BORDER_OPENERS = ("┌", "│", "├", "└", "+", "|")

#: (start, end) heading markers bounding each down-state section.
#: The three down-line sites live in 1.1, 2.5 and 5; the pin
#: asserts the compact shape inside each bound (Low 2122).
DOWN_STATE_SECTION_BOUNDS = (
    ("### 1.1 Home:", "### 1.2"),
    ("### 2.5 Words:", "### 2.6"),
    ("## 5. Layouts", "## 6."),
)


def display_width(line):
    """Display columns: wide and fullwidth count 2, the rest 1.

    Box-drawing and the ledger glyphs are East Asian ambiguous and
    count 1 here, the same accounting the `--ascii` map exists to
    escape from (docs/20, section 5).
    """
    import unicodedata

    width = 0
    for char in line:
        if unicodedata.category(char) == "Cc":
            continue
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def fenced_blocks(text):
    """(fence info line, lines) for every fenced block in the doc."""
    blocks = []
    open_info = None
    open_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("```"):
            if open_info is None:
                open_info = line[3:].strip()
                open_lines = []
            else:
                blocks.append((open_info, open_lines))
                open_info = None
        elif open_info is not None:
            open_lines.append(line)
    return blocks


def ledger_blocks(text):
    """Fenced mockups holding boxed ledger tables.

    Only the ruled-ledger references count: a ledger mockup opens
    its tables with `┌` (or the ASCII heavy underline `+====`),
    which the older unboxed `+---` sketches never contain.
    """
    return [
        (info, lines)
        for info, lines in fenced_blocks(text)
        if any("┌" in line or "+====" in line for line in lines)
    ]


def pipeline_strip_lines(lines):
    """Unboxed ledger-block lines carrying pipeline counts.

    Low 1451: key on any `tickets.STAGES` word (plus the drive
    `starts today` count that shares the ruled strip, plus a bare
    `\\breview \\d` count so a reflow stranding a renamed count alone
    still selects it) instead of on `review` plus a rule character.
    A reflowed strip can wrap so the first ruled line reads
    `queued 2 ... working 2` with no `review` token, and a renamed
    count can read `working 1 review 2` with no rule character;
    both escaped the old `review` + pipe pin. Callers must pass
    only ledger-mockup lines (`ledger_blocks` output): the helper
    does not itself exclude a prose stage list, and the unboxed
    check only keeps boxed table rows (which may mention review)
    out. Low 1692 pins the `starts today` token to `starts_line`
    in `tui/src/words.rs` (see the 120-strip test).
    """
    from korapy import tickets

    tokens = tuple(tickets.STAGES) + ("starts today",)
    return [
        line
        for line in lines
        if not line.startswith(BORDER_OPENERS)
        and (any(token in line for token in tokens) or re.search(r"\breview \d", line) is not None)
    ]


class LedgerMockupWidths(unittest.TestCase):
    """The layout reference mockups fit their stated widths exactly."""

    def test_boxed_mockup_lines_fill_their_stated_width(self):
        """Every bordered line is exactly 80 or 120 columns wide."""
        blocks = ledger_blocks(DOC.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(blocks), 3)
        for info, lines in blocks:
            stated = 120 if max(map(display_width, lines)) > 80 else 80
            for line in lines:
                width = display_width(line)
                with self.subTest(width=stated, line=line[:24]):
                    self.assertLessEqual(width, stated)
                    if line.startswith(BORDER_OPENERS):
                        self.assertEqual(width, stated)

    def test_the_unicode_80_screen_is_a_full_height_reference(self):
        """The 80x24 unicode mockup draws the whole screen: 24 lines."""
        for _info, lines in ledger_blocks(DOC.read_text(encoding="utf-8")):
            widths = [display_width(line) for line in lines]
            if max(widths) == 80 and "┝" in "\n".join(lines) and len(lines) == 24:
                break
        else:
            self.fail("no full-height 80x24 unicode ledger mockup found")

    def test_a_120_wide_ledger_reference_exists(self):
        """The 120-column mockup keeps its wide columns: max width 120."""
        for _info, lines in ledger_blocks(DOC.read_text(encoding="utf-8")):
            widths = [display_width(line) for line in lines]
            if max(widths) == 120:
                break
        else:
            self.fail("no 120-wide ledger mockup found")

    def test_a_redrawn_mockup_does_not_silently_narrow(self):
        """The ticket's failing scenario: a trimmed rule edge."""
        text = DOC.read_text(encoding="utf-8")
        narrowed = text.replace("┷━━━━━━┥", "┷━━━━━┥", 1)
        broken = [
            line
            for _info, lines in ledger_blocks(narrowed)
            for line in lines
            if line.startswith(BORDER_OPENERS) and display_width(line) != 80
        ]
        self.assertTrue(broken)


class LedgerDocContent(unittest.TestCase):
    """Sections 1.1, 3 and 5 carry the chosen design (#1401)."""

    @classmethod
    def setUpClass(cls):
        raw = DOC.read_text(encoding="utf-8")
        cls.text = raw
        #: Line-wrapped prose: collapse whitespace so a phrase split
        #: over two lines still reads as one sentence.
        cls.flat = re.sub(r"\s+", " ", raw)

    def test_the_focus_selection_and_detail_rules_are_stated(self):
        for phrase in (
            "heavy underline",
            "reverse",
            "detail line",
            "from the left",
            "Pipeline strip",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.flat)

    def test_the_costs_are_stated_honestly(self):
        for phrase in ("six rows", "Peek", "80x24"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.flat)

    def test_the_words_table_names_the_ledger_words(self):
        for word in ("NEXT STEP", "why", "do", "Pipeline", "Next starts"):
            with self.subTest(word=word):
                self.assertIn(word, self.flat)

    def test_the_follow_up_tickets_are_named_in_order(self):
        chain = self.flat.index("follows in this order")
        refs = ["#1402", "#1403", "#1404", "#1405"]
        positions = [self.flat.index(ref, chain) for ref in refs]
        self.assertEqual(positions, sorted(positions))

    def test_the_server_owns_counts_and_options(self):
        self.assertIn("never counts what the server did not send", self.flat)

    def test_the_never_derive_rule_names_only_served_agent_fields(self):
        """Low 1196/1: the snapshot sends no `stale` or `confidence` key.

        Agent rows carry `state` (which may read `stale`); `confidence`
        lives only in the board store, out of version 1 scope. Naming
        either as a server-sent agent field sends the T1 implementer
        at a fixture that has neither key.
        """
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        keys = set()
        for row in fixture["agents"]:
            keys.update(row)
        self.assertIn("state", keys)
        self.assertNotIn("stale", keys)
        self.assertNotIn("confidence", keys)
        self.assertNotIn("`stale` and confidence facts", self.flat)
        self.assertIn("`state` (which may read `stale`", self.flat)

    def test_the_pipeline_strip_prints_the_stage_words(self):
        """Low 1196/2: counts print `in review`, never a renamed `review`.

        The stage word is `in review` (`STAGES` in `words.js`, docs/05
        tickets section), and the doc's own section 2.3 rule renames no
        field on the way to the screen. Only ledger strip lines count:
        prose may wrap the stage list across lines, boxed table rows
        may mention review, so the pin scopes to the Pipeline strip
        block (ledger mockups) and keys on any `tickets.STAGES` word
        instead of on `review` in a ruled line (Low 1451). A reflowed
        strip may wrap so one line carries no `in review` (Low 1696),
        so the asserts run over the joined strip, not per line.
        """
        self.assertIn('"in review"', WORDS.read_text(encoding="utf-8"))
        blocks = ledger_blocks(self.text)
        strip = pipeline_strip_lines(line for _info, lines in blocks for line in lines)
        self.assertTrue(strip)
        joined = "\n".join(strip)
        self.assertIn("in review", joined)
        self.assertIsNone(re.search(r"(?<!in )review \d", joined))

    def test_the_strip_selector_catches_a_renamed_review_without_queued(self):
        """Low 1448/1451/1691/1696: the pin keys on any STAGES word, never `queued`.

        A strip line reading `working 1 │ review 2 │ fixing 0`
        renames the `in review` stage with no `queued` token; a
        reflowed strip can also wrap so the first ruled line reads
        `queued 2 │ blocked 1 │ working 2` with no `review` token,
        a rename can read `working 1 review 2` with no rule
        character, and a reflow can strand a renamed count alone as
        `review 2` with no sibling STAGES word. The selector must
        still select each, and the stage-word rule must still reject
        the renamed ones; a `queued`-keyed selector let the first
        escape, and the old `review` + pipe pin let the others
        escape. Boxed table rows mentioning review never count, and
        a ruled line with neither a STAGES word nor a bare review
        count never counts either (Low 1691 pins both branches on
        synthetic lines, never on live doc content). Prose stage lists stay out through the
        `ledger_blocks` scoping the callers apply.
        """
        for evil in (
            "working 1 │ review 2 │ fixing 0",
            "queued 2 │ blocked 1 │ working 2",
            "working 1 review 2",
            "review 2",
        ):
            with self.subTest(evil=evil):
                self.assertEqual(pipeline_strip_lines([evil]), [evil])
        renamed = "working 1 │ review 2 │ fixing 0"
        self.assertNotIn("in review", renamed)
        self.assertIsNotNone(re.search(r"(?<!in )review \d", renamed))
        self.assertEqual(pipeline_strip_lines(["foo 1 │ bar 2"]), [])
        self.assertEqual(pipeline_strip_lines(["│ in review 1 │"]), [])
        self.assertEqual(pipeline_strip_lines(["preview 2 more rows"]), [])
        prose_text = (
            "the stages print in pipeline order: queued, blocked, working\n"
            "```\n"
            " queued 2 │ in review 1\n"
            "┌────────┐\n"
            "```\n"
        )
        prose_blocks = ledger_blocks(prose_text)
        self.assertEqual(len(prose_blocks), 1)
        self.assertEqual(
            pipeline_strip_lines(line for _info, lines in prose_blocks for line in lines),
            [" queued 2 │ in review 1"],
        )

    def test_the_strip_pin_docstring_spells_the_word_boundary(self):
        """Low 1880: the pin docstring carries no control characters."""
        doc = pipeline_strip_lines.__doc__ or ""
        self.assertNotIn("\x08", doc)
        self.assertIn(r"`\breview \d`", doc)

    def test_the_status_word_names_its_key(self):
        """Low 1431/1: the never-derive rule names the `status` key.

        The per-agent status word is the served `status` field (new in
        T0, the only agent state word the TUI prints). Naming it only as a
        "status word" sends the T1 implementer at the fixture, whose
        rows carry `state`, `derived` and `status` side by side.
        """
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        keys = set()
        for row in fixture["agents"]:
            keys.update(row)
        self.assertIn("status", keys)
        self.assertIn("the per-agent status word `status`", self.flat)

    def test_stale_s_is_optional_and_absent_from_the_fixture(self):
        """Low 1431/2: `fleet_header.stale_s` is stamped, not always sent.

        `snapshot.build` only stamps the key when the collector passes
        a bound; the committed fixture header carries no `stale_s`.
        The doc must say when it is there instead of listing it as an
        always-served field.
        """
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertNotIn("stale_s", fixture["fleet_header"])
        build = (ROOT / "src" / "korapy" / "snapshot.py").read_text(encoding="utf-8")
        self.assertIn("if stale_s is not None:", build)
        self.assertIn('header["stale_s"] = bound', build)
        self.assertIn("when the snapshot stamps it", self.flat)

    def test_state_and_derived_are_read_but_never_printed(self):
        """Low 1431/3: `state`/`derived` feed `status`, never the screen.

        A row may read `state: stale` with `derived: stalled`, and both
        words sit under the section 2.5 ban. The never-derive rule must
        say they are read but never printed, with `status` the only
        agent state word the TUI prints.
        """
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        states = {row["state"] for row in fixture["agents"]}
        derived = {row["derived"] for row in fixture["agents"]}
        self.assertIn("stale", states)
        self.assertIn("stalled", derived)
        self.assertIn("read but never printed", self.flat)
        self.assertIn("the only agent state word the TUI prints", self.flat)

    def test_the_pipeline_strip_names_its_two_sources(self):
        """Low 1431/4: stages come from `pipeline`, starts from `drive`.

        The seven `STAGES` words print from the pipeline-counts object
        (`pipeline.total`); `starts today` is the drive day-cap count
        (`drive.starts_today` over `drive.max_starts_per_day`), never a
        pipeline key. The strip bullet must name both sources instead of
        reading every item from the one pipeline-counts object.
        """
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(
            set(fixture["pipeline"]["total"]),
            {
                "queued",
                "blocked",
                "working",
                "in review",
                "fixing",
                "shipping",
                "merged",
            },
        )
        self.assertNotIn("starts today", fixture["pipeline"]["total"])
        self.assertIn("starts_today", fixture["drive"])
        for word in ("pipeline.total", "drive.starts_today"):
            with self.subTest(word=word):
                self.assertIn(word, self.flat)
        self.assertIn("tickets.STAGES", self.flat)

    def test_the_120_strip_shows_merged_and_starts_today(self):
        """Low 1431/5: the wide reference proves what fits at 120.

        Section 5 promises the 120 strip adds the `merged` and
        `starts today` items the 80 strip drops for width. The 120
        mockup must draw a ruled strip line carrying both, or the T4
        implementer ships the 80 six-stage strip at every width.
        Selection shares the `pipeline_strip_lines` pin (Low 1451).
        A reflowed strip may wrap so one line carries no `merged`
        (Low 1696), so the asserts run over the joined strip.
        Low 1692: the `starts today` selector token is pinned to its
        owner, the `starts_line` formatter in `tui/src/words.rs`, the
        way `in review` is pinned to `words.js` above. The pin matches
        the formatter's `of {max}` literal, which only `starts_line`
        carries, so a bare doc-comment mention cannot satisfy it. A
        reworded drive count plus a reflowed strip carrying only that
        count would otherwise let a rename escape the pin fail-open.
        """
        self.assertIn("of {max} starts today", WORDS_RS.read_text(encoding="utf-8"))
        blocks = ledger_blocks(DOC.read_text(encoding="utf-8"))
        wide = [lines for _info, lines in blocks if max(map(display_width, lines)) == 120]
        self.assertTrue(wide)
        strip = pipeline_strip_lines(line for lines in wide for line in lines)
        self.assertTrue(strip)
        joined = "\n".join(strip)
        self.assertIn("merged", joined)
        self.assertIn("starts today", joined)
        self.assertIn("in review", joined)

    def test_the_starts_count_reads_as_the_formatter_prints_it(self):
        """#1865: prose and mockup spell the count the way `starts_line` does.

        The wording comes from the `starts_line` format string in
        `tui/src/words.rs`, so a reword there fails here until the
        doc follows, and a slash form cannot come back.
        """
        source = WORDS_RS.read_text(encoding="utf-8")
        match = re.search(
            r'pub fn starts_line\([^)]*\) -> String \{\s*format!\("([^"]+)"\)', source
        )
        self.assertIsNotNone(match)
        assert match is not None
        wording = match.group(1)
        self.assertIn(f"`{wording.format(today='N', max='M')}`", self.flat)
        self.assertIn(wording.format(today="4", max="50"), self.text)
        self.assertNotRegex(self.flat, r"\w+/\w+ starts today")

    def test_the_agents_header_names_its_one_counting_exception(self):
        """#1913: the counts-nothing claim carries its backstop.

        `header_line` is the source: without a server tally it counts
        the rows the server marks running-long. The doc claim must
        speak of that one line and carry the exception, whatever the
        exact words; an absolute claim would send a client author
        past the fallback.
        """
        source = AGENTS_VIEW_RS.read_text(encoding="utf-8")
        start = source.index("pub fn header_line(")
        body = " ".join(source[start : source.index("\n}\n", start)].split())
        self.assertRegex(
            body,
            r"match summary_longs\(snapshot\) \{[^}]*None => build_lines\(snapshot\)"
            r"[^}]*is_running_long\(line\)[^}]*\.count\(\)",
        )
        start = self.text.index("### 1.3 The Agents screen")
        header = " ".join(self.text[start : self.text.index("- **Columns.**", start)].split())
        claim = r"[^.:;]*\bcounts? nothing\b[^.:;]*"
        claims = re.findall(claim, header)
        self.assertTrue(claims, "the header section makes no counts-nothing claim")
        self.assertEqual(len(re.findall(claim, self.flat)), len(claims))
        for sentence in claims:
            with self.subTest(claim=sentence):
                self.assertRegex(sentence, r"\bline\b")
                self.assertRegex(
                    sentence,
                    r"nothing\b.*\b(?:except|but|besides|apart from|other than)\b.*\brunning-long\b",
                )
        self.assertRegex(header, r"without the tally[^.:;]*\bcount[^.:;]*\brunning-long\b")

    def test_the_agent_view_footer_reads_the_same_in_bullet_and_sketches(self):
        """#2247: the footer bullet and both sketches draw one bar."""
        section = self.text[self.text.index("### 1.2 ") : self.text.index("### 1.3 ")]
        match = re.search(r"- \*\*Footer\.\*\*[^`]*`([^`]+)`", section)
        self.assertIsNotNone(match)
        assert match is not None
        footer = match.group(1)
        self.assertTrue(footer.startswith("q back  Esc home  "), footer)
        sketches = [
            lines for _info, lines in fenced_blocks(section) if lines[0].startswith("Agent ")
        ]
        self.assertEqual([display_width(lines[-1]) for lines in sketches], [80, 120])
        for lines in sketches:
            self.assertEqual(lines[-1].rstrip(), footer)

    def test_the_frame_test_states_use_no_banned_word(self):
        """#2247: the state list names no word the screen bans.

        The banned words come from `BANNED` in `tui/src/words.rs`,
        and the section 2.5 ban list must name the same ones.
        """
        source = WORDS_RS.read_text(encoding="utf-8")
        table = re.search(r"pub const BANNED: [^=]*= \[(.*?)\];", source, re.DOTALL)
        ban = re.search(r"Ban on screen: (.*?)\. ", self.flat)
        states = re.search(r"the five state sentences \(([^)]*)\)", self.flat)
        assert table is not None and ban is not None and states is not None
        banned = re.findall(r'"([^"]+)"', table.group(1))
        self.assertTrue(banned)
        self.assertEqual(re.findall(r"`([^`]+)`", ban.group(1)), banned)
        names = states.group(1).split(", ")
        self.assertEqual(len(names), 5)
        self.assertEqual([name for name in names if name in banned], [])

    def assert_down_state_shape(self, text):
        """The down-state pin the down-state tests share.

        The stale placeholder stays absent everywhere and the
        direct-read failure sentence stays present once per
        down-state section (1.1, 2.5, 5), so a reword fails here
        instead of sending a reader at a suffix the screen never
        prints. Low 2122: the pin is per section, never a global
        floor, so a regressed site plus a fourth legitimate
        mention elsewhere still fails here: the regressed section
        names no failure sentence even though the global count is
        back at three.
        """
        self.assertNotIn("showing data from N ago", text)
        for start, end in DOWN_STATE_SECTION_BOUNDS:
            self.assertIn(start, text)
            self.assertIn(end, text)
            begin = text.index(start)
            section = text[begin : text.index(end, begin)]
            self.assertIn(
                "Snapshot read failed (<detail>); showing data from 40s.",
                section,
                f"down line missing in {start}",
            )

    def test_the_down_state_names_the_compact_age(self):
        """Low 2058: the down title names the compact age, never `N ago`.

        The screen renders the direct-read failure with
        `compact_age(..)` (`40s`, `4m`, `never`), with no `ago`
        suffix; the doc drifted to `showing data from N ago` at
        its three down-state sites.
        """
        self.assert_down_state_shape(self.text)

    def test_the_down_state_pin_tolerates_a_fourth_mention(self):
        """Low 2103: a fourth legitimate down-line mention stays green.

        Replay that scenario in memory through the shared pin, so
        a future exact-count tightening fails here first.
        """
        text = (
            self.text
            + "\nSnapshot read failed (exit 3: nothing to report); showing data from 40s.\n"
        )
        self.assert_down_state_shape(text)

    def test_the_down_state_pin_catches_a_masked_regression(self):
        """Low 2122: a regression plus an addition still fails.

        Reword one down-state site to a non-compact shape (so the
        global count drops to two) while a fourth legitimate
        down-line mention is added elsewhere (so the count returns
        to three with no stale placeholder): the old global floor
        stays green, but the per-section pin fails on the
        regressed section.
        """
        start, end = DOWN_STATE_SECTION_BOUNDS[1]
        begin = self.text.index(start)
        stop = self.text.index(end, begin)
        reworded = self.text[begin:stop].replace(
            "showing data from 40s.", "showing data from 40 seconds.", 1
        )
        masked = (
            self.text[:begin]
            + reworded
            + self.text[stop:]
            + "\nSnapshot read failed (exit 3: nothing to report); showing data from 40s.\n"
        )
        self.assertNotIn("showing data from N ago", masked)
        self.assertGreaterEqual(masked.count("showing data from 40s."), 3)
        with self.assertRaises(AssertionError):
            self.assert_down_state_shape(masked)


if __name__ == "__main__":
    unittest.main()
