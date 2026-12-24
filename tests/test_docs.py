"""The reference docs: `docs/commands.md` and `docs/configuration.md`.

`commands.md` holds the full command reference (every verb, flag and exit
code); `configuration.md` holds one place per setting, with its table
generated from the settings registry. Reading the files and building the
parsers touches nothing outside the tree: no subprocess, no network, no
state dir.
"""

import argparse
import re
import tempfile
import unittest
from pathlib import Path

from korapy import cli, reponame, settings, shipgate, snapshot, takeoff, verbs
from tests.test_tui_contract import read_tui_startup_defaults, terminal_section
from tests.test_verbs import leaf_verbs

TUI_CONSTANTS = Path(__file__).resolve().parent.parent / "tui" / "src" / "constants.rs"
TUI_CLIENT = Path(__file__).resolve().parent.parent / "tui" / "src" / "client.rs"
TUI_MAIN = Path(__file__).resolve().parent.parent / "tui" / "src" / "main.rs"
TUI_README = Path(__file__).resolve().parent.parent / "tui" / "README.md"
COMMANDS = Path(__file__).resolve().parent.parent / "docs" / "commands.md"
CONFIGURATION = Path(__file__).resolve().parent.parent / "docs" / "configuration.md"
DOCS_DIR = Path(__file__).resolve().parent.parent / "docs"
DOCS_INDEX = DOCS_DIR / "README.md"
DISPATCH_LOOP = Path(__file__).resolve().parent.parent / "docs" / "04-dispatch-loop.md"
FOCUS = Path(__file__).resolve().parent.parent / "docs" / "32-focus-and-critical-path.md"
GUIDE = Path(__file__).resolve().parent.parent / "docs" / "guide.md"
RELEASES = Path(__file__).resolve().parent.parent / "docs" / "30-releases.md"
README = Path(__file__).resolve().parent.parent / "README.md"

SPAN_RE = re.compile(r"`([^`]*)`")
COMMAND_RE = re.compile(r"\bkorapy ([a-z][a-z0-9-]*)")
LONG_FLAG_RE = re.compile(r"--[a-z][a-z0-9-]*")
SHORT_FLAG_RE = re.compile(r"(?<![\w-])-([a-zA-Z])(?![\w-])")
EXIT_OR_CONT_RE = re.compile(r"[Ee]xits?\s+(\d+)|[,;]\s*(\d+)\b")
KORAPY_REF_RE = re.compile(r"`korapy ([a-z][a-z0-9-]*)")
TABLE_START = "<!-- settings-table:start -->"
TABLE_END = "<!-- settings-table:end -->"
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
IMG_RE = re.compile(r'<img\s[^>]*src="([^"]+)"')


def subcommands():
    """Every top-level verb, from the same parser `main` runs."""
    parser = cli.build_parser()
    subs = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    return set(subs.choices)


def table_tokens(text):
    """Every `korapy <name>` token in a table's Command cell."""
    found = set()
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = re.split(r"(?<!\\)\|", line)
        if len(cells) < 3 or "korapy " not in cells[1]:
            continue
        for span in SPAN_RE.findall(cells[1]):
            found.update(COMMAND_RE.findall(span))
    return found


def table_row(text, verb):
    """The description cell of one verb's command-table row."""
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = re.split(r"(?<!\\)\|", line)
        if len(cells) < 3:
            continue
        tokens = set()
        for span in SPAN_RE.findall(cells[1]):
            tokens.update(COMMAND_RE.findall(span))
        if tokens == {verb}:
            return cells[2]
    raise AssertionError(f"no command-table row for {verb!r}")


def command_rows(text):
    """Every command-table row as (command cell, description cell, top verbs).

    `tokens` is the set of top-level verbs the row's Command cell names
    (every row names exactly one today); the description cell may name
    more verbs in `korapy ...` spans when one row explains another.
    """
    rows = []
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = re.split(r"(?<!\\)\|", line)
        if len(cells) < 3 or "korapy " not in cells[1]:
            continue
        tokens = set()
        for span in SPAN_RE.findall(cells[1]):
            tokens.update(COMMAND_RE.findall(span))
        if tokens:
            rows.append((cells[1], cells[2], frozenset(tokens)))
    return rows


def flag_groups(parser):
    """One spelling set per option the parser takes, sans `-h`/`--help`.

    A short and a long spelling of one option (`-m`/`--message`) are one
    group: naming either spelling documents the option.
    """
    groups = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            continue
        spellings = frozenset(
            option for option in action.option_strings if option not in ("-h", "--help")
        )
        if spellings:
            groups.append(spellings)
    return groups


def named_in(spelling, text):
    """Whether a flag spelling occurs in the row text as its own token."""
    return re.search(r"(?<![\w-])" + re.escape(spelling) + r"(?![\w-])", text) is not None


def description_flag_text(description):
    """The prose a flags pin reads: bare text plus flag-mention spans.

    The reference writes flags as `` `--flag` `` spans, so a span that
    reads as a flag mention keeps its inner text. A `` `korapy ...` ``
    span names another verb's flags and a command-line or sentence span
    (`` `git branch -d` ``) names none, so neither contributes.
    """

    def repl(match):
        inner = match.group(1)
        if inner == "korapy" or inner.startswith("korapy "):
            return ""
        if inner.startswith("--") or SHORT_FLAG_RE.match(inner):
            return inner
        return ""

    return SPAN_RE.sub(repl, description)


def sentence_parts(description):
    """One prose sentence per entry, never splitting inside a span.

    Sentences end at a `.`, `?` or `!` outside backticks: a dotted key
    like `` `merge.method` `` carries no sentence boundary, so the
    `merge` row's `, 2 ... , 3` claim stays in one sentence, while a
    code smuggled behind `?` or `!` starts a new sentence. The
    exit-code pin links each stated code to the verbs its own sentence
    names.
    """
    parts = []
    current = []
    in_span = False
    for char in description:
        if char == "`":
            in_span = not in_span
            current.append(char)
        elif char in (".", "?", "!") and not in_span:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def exit_code_violations(description, own, codes):
    """Every stated exit code its own sentence does not own.

    A sentence admits the row's own codes plus the codes of the verbs
    its `` `korapy <verb>` `` spans name; anything else is returned.
    """
    bad = []
    for fragment in sentence_parts(description):
        refs = {ref for ref in KORAPY_REF_RE.findall(fragment) if ref in codes}
        allowed = set(own)
        for ref in refs:
            allowed |= codes[ref]
        for code in exit_codes_mentioned(fragment):
            if code not in allowed:
                bad.append(code)
    return bad


def exit_codes_mentioned(text):
    """Every exit code an `exit N, M ...` claim states, in order.

    The reference states several codes in one breath (`exit 0 listed,
    4 on a usage error`; `exit 75 when full, 2 when live, 4 on usage`),
    so a comma- or semicolon-joined number after an explicit `exit`
    claim in the same sentence counts too. Spans go first per
    fragment: a dotted key like `merge.method` must not end the
    sentence mid-claim (the `merge` row's `, 2 ... , 3` lives past
    one). Sentences come from `sentence_parts`, the one splitter, so
    a comma number past `?` or `!` needs its own `exit` claim.
    Numbers before any claim (the profile row's `layer 6, 4, 5`) stay
    out, as do counts and versions elsewhere in the prose.
    """
    found = []
    for fragment in sentence_parts(text):
        fragment = SPAN_RE.sub("", fragment)
        seen_exit = False
        for match in EXIT_OR_CONT_RE.finditer(fragment):
            if match.group(1) is not None:
                seen_exit = True
                found.append(int(match.group(1)))
            elif seen_exit:
                found.append(int(match.group(2)))
    return found


def focus_flat():
    """The focus design doc as one line: newlines collapse to one space."""
    return " ".join(FOCUS.read_text(encoding="utf-8").split())


def set_vs_clear_sentence(flat):
    """The T1 set-vs-clear sentence, sliced out to pin it whole."""
    start = flat.index("set-vs-clear on the same slot")
    end = flat.index("clear-all against", start)
    return flat[start:end]


def clear_all_sentence(flat):
    """The T1 clear-all sentence, sliced out to pin it whole."""
    start = flat.index("clear-all against a concurrent set")
    end = flat.index("a half-written file never reads", start)
    return flat[start:end]


def set_vs_clear_states_start(sentence):
    """Whether the set-vs-clear sentence states the start state it needs."""
    return "from a slot holding a record" in sentence and "both lines in the logbook" in sentence


def clear_all_pins_the_raced_slot(sentence):
    """Whether the clear-all sentence names the raced slot per outcome."""
    return (
        "against a concurrent set on secondary" in sentence
        and "between the two per-slot clears converging cleared on secondary" in sentence
        and "set after both clears converging set on secondary" in sentence
        and "while primary stays cleared" in sentence
    )


def tui_plain_prints():
    """Every `--plain` positional print, from the TUI README's Usage line.

    The Flags block's `[agents | log <ref> | ...]` bracket lists every
    positional `--plain` accepts (bare `--plain` prints Home, which is
    no positional): the canonical list the `--plain` bullets and the
    reference mirror.
    """
    text = TUI_README.read_text(encoding="utf-8")
    matches = re.findall(r"Usage: korapy-tui .*?\[(agents[^]]*\|[^]]*)\]", text)
    assert len(matches) == 1, "want exactly one Usage print list in tui/README.md"
    prints = tuple(f"`{part.strip()}`" for part in matches[0].split("|"))
    assert prints, "no prints in the README Usage list"
    return prints


def tui_readme_plain_bullet():
    """The `--plain` bullet text in `tui/README.md`'s Flags block.

    The bullet names the same print list the Usage bracket owns;
    slicing it out pins the bullet to the Usage list below.
    """
    text = TUI_README.read_text(encoding="utf-8")
    assert text.count("  --plain           print") == 1, (
        "want exactly one --plain bullet in tui/README.md"
    )
    start = text.index("  --plain           print")
    end = text.index("  agents            open", start)
    bullet = text[start:end]
    assert "`agents`" in bullet, "no prints in the README --plain bullet"
    return bullet


def tui_help_plain_bullet():
    """The `--plain` bullet text in `--help` (`tui/src/main.rs`).

    `help_text` owns the `--help` text the README mirrors; resolving
    its bullet the same way keeps a `--help` bullet edit that skips
    the README from leaving the reference green.
    """
    text = TUI_MAIN.read_text(encoding="utf-8")
    assert text.count("  --plain           print") == 1, (
        "want exactly one --plain bullet in tui/src/main.rs"
    )
    start = text.index("  --plain           print")
    end = text.index("  agents            open", start)
    bullet = text[start:end]
    assert "`agents`" in bullet, "no prints in the --help --plain bullet"
    return bullet


def plain_bullet_names_the_prints(bullet, prints):
    """Whether a `--plain` bullet names every Usage-resolved print."""
    return all(print in bullet for print in prints)


def bullet_prints(bullet):
    """Every backticked token a `--plain` bullet names, shape-agnostically.

    The `--plain` bullets carry no other backticked tokens, so the
    whole bullet's span set is the print set; resolving it without a
    token-shape filter keeps a bullet-only print outside `[a-z]`
    (`diff2`, `my-print`) from leaving the exact pin green the way
    the old `[a-z]` enumerator did.
    """
    return {f"`{span.strip()}`" for span in SPAN_RE.findall(bullet) if span.strip()}


def tui_help_plain_prints():
    """Every `--plain` positional print, from `--help`'s Usage line.

    `help_text` in `tui/src/main.rs` owns the `--help` text the README
    mirrors; resolving its print list the same way keeps a `--help`
    rename that skips the README from leaving the reference green.
    """
    text = TUI_MAIN.read_text(encoding="utf-8")
    matches = re.findall(r"Usage: korapy-tui .*?\[(agents[^]]*\|[^]]*)\]", text)
    assert len(matches) == 1, "want exactly one Usage print list in tui/src/main.rs"
    prints = tuple(f"`{part.strip()}`" for part in matches[0].split("|"))
    assert prints, "no prints in the --help Usage list"
    return prints


def startup_plain_names_the_prints(paragraph):
    """Whether the Startup-flags paragraph names every `--plain` print.

    The `--plain` sentence leads with the `(Home, ...)` print list
    (bare `--plain` prints Home), mirroring the `--plain` wording in
    `tui/README.md` and `--help`, and names every positional print
    `tui_plain_prints` resolves from the README's Usage: a reader
    scanning only the flags reference learns every print that exists.
    """
    return "(Home," in paragraph and all(print in paragraph for print in tui_plain_prints())


def startup_print_list(paragraph):
    """The `(Home, ...)` print list of the Startup-flags paragraph.

    That parenthetical is the paragraph's print list (bare `--plain`
    prints Home, which is no positional): it carries no other
    backticked tokens, so its span set is the set the exact pin
    compares to the Usage prints. Only the list is read, not the
    whole paragraph, so a print added outside the list stays
    invisible to the pin; the list is the paragraph's canonical
    print-naming site.
    """
    match = re.search(r"\(Home,[^)]*\)", paragraph)
    assert match is not None, "no (Home, ...) print list in the Startup paragraph"
    return match.group(0)


def startup_prints(paragraph):
    """Every backticked print the Startup-flags print list names.

    Shape-agnostic like `bullet_prints`: the list carries only
    prints, so its whole span set is the set to pin exactly to the
    Usage prints, keeping a list-only extra print from staying green
    the way the one-direction `startup_plain_names_the_prints` did.
    List-scoped (see `startup_print_list`): the one-direction pin
    reads the whole paragraph, so a print missing from the prose
    still stales.
    """
    return {
        f"`{span.strip()}`"
        for span in SPAN_RE.findall(startup_print_list(paragraph))
        if span.strip()
    }


def plain_sentence_print_list(section):
    """The `(the Agents table ...)` print list of the flags-area sentence.

    That parenthetical is the flags-area `--plain` sentence's print
    list: it carries no other backticked tokens, so its span set is
    the set the exact pin compares to the Usage prints. It is
    resolved inside the flags-area block (up to `Startup flags:`) so
    the Startup list never answers for it. Only the list is read, not
    the whole sentence, so a print added outside the list stays
    invisible to the pin; the list is the sentence's canonical
    print-naming site.
    """
    start = section.index("`--plain` (or a non-tty stdout)")
    sentence = section[start : section.index("Startup flags:", start)]
    match = re.search(r"\(the Agents table[^)]*\)", sentence)
    assert match is not None, "no (the Agents table ...) print list in the plain sentence"
    return match.group(0)


def plain_sentence_prints(section):
    """Every backticked print the flags-area sentence list names.

    Shape-agnostic like `bullet_prints`: the list carries only
    prints, so its whole span set is the set to pin exactly to the
    Usage prints, keeping a list-only extra print from staying green
    the way the one-direction `plain_sentence_names_the_prints` did.
    List-scoped (see `plain_sentence_print_list`): the one-direction
    pin reads the whole sentence, so a print missing from the prose
    still stales.
    """
    return {
        f"`{span.strip()}`"
        for span in SPAN_RE.findall(plain_sentence_print_list(section))
        if span.strip()
    }


def flags_sentence(section):
    """The `The flags are ...` sentence of the Terminal dashboard section.

    That sentence is the reference's flag list: it must name exactly
    the flags `tui/README.md`'s Flags block (and `--help`) names, no
    fewer and no staled extra.
    """
    start = section.index("The flags are ")
    end = section.index("--help`;", start) + len("--help`")
    return section[start:end]


def plain_sentence_names_the_prints(section):
    """Whether the flags-area `--plain` sentence names every print.

    Beside the Startup paragraph, the `--plain` sentence above it
    carries its own print list: both lists must name every print
    `tui_plain_prints` resolves, so neither leaves a print to
    `--help` alone.
    """
    start = section.index("`--plain` (or a non-tty stdout)")
    sentence = section[start : section.index("Startup flags:", start)]
    return all(print in sentence for print in tui_plain_prints())


def render_settings_table():
    """The settings table `docs/configuration.md` embeds, from the registry.

    One row per registered setting, sorted by key: the registry owns the
    names, defaults and meanings, so the doc never hand-copies them.
    """
    settings._load_providers()
    lines = ["| Setting | Default | Meaning |", "| --- | --- | --- |"]
    for key in sorted(settings.REGISTRY):
        setting = settings.REGISTRY[key]
        lines.append(f"| `{key}` | `{setting.default!r}` | {setting.help} |")
    return "\n".join(lines) + "\n"


def embedded_settings_table(text):
    """The generated table between the markers in `configuration.md`."""
    start = text.index(TABLE_START) + len(TABLE_START)
    end = text.index(TABLE_END)
    return text[start:end].strip("\n") + "\n"


def sections_named(text):
    """The snapshot sections a prose list names, after its colon.

    The list runs to the first semicolon (a table description continues
    past it) or to the end of the text (a help string does not).
    """
    listed = text.split(":", 1)[1].split(";", 1)[0]
    words = listed.replace(",", " ").split()
    named = set()
    for word in words:
        if word in ("and", "the", "section"):
            continue
        named.add("disk" if word == "disks" else word)
    return named


def document_sections():
    """The snapshot document's section keys, without its envelope keys."""
    doc = snapshot.build(
        now=0.0,
        host="host-1",
        registry_view=[],
        quota_view={},
        settings={
            "admission.total_cap": 1,
            "admission.repo_cap": 1,
            "registry.count_toward_cap": True,
        },
        usage_fn=lambda path: (0, 0, 0),
        drive_view={},
        resources_view={},
    )
    return set(doc) - {"schema_version", "fleet_header"}


def verb_help(name):
    """The `help=` text of one top-level verb, from the parser `main` runs."""
    parser = cli.build_parser()
    subs = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    for choice in subs._choices_actions:
        if choice.dest == name:
            return choice.help
    raise AssertionError(f"no verb {name!r}")


def heading_anchors(text):
    """Every `#anchor` a file's ATX headings define, GitHub's way."""
    anchors = set()
    for line in text.splitlines():
        match = re.match(r"#{1,6}\s+(.*)", line)
        if not match:
            continue
        heading = re.sub(r"<[^>]+>", "", match.group(1)).strip()
        anchor = heading.lower()
        anchor = re.sub(r"[^\w\s-]", "", anchor)
        anchors.add(anchor.replace(" ", "-"))
    return anchors


def local_targets(path):
    """Every relative link and image target a doc file names."""
    text = path.read_text(encoding="utf-8")
    targets = LINK_RE.findall(text) + IMG_RE.findall(text)
    return [
        target for target in targets if "://" not in target and not target.startswith("mailto:")
    ]


class CommandsTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = COMMANDS.read_text(encoding="utf-8")

    def test_every_subcommand_has_a_row(self):
        missing = sorted(subcommands() - table_tokens(self.text))
        self.assertEqual(missing, [])

    def test_every_token_is_a_subcommand(self):
        phantoms = sorted(table_tokens(self.text) - subcommands())
        self.assertEqual(phantoms, [])

    def test_a_mention_in_a_description_is_not_a_row(self):
        section = (
            "| Command | What it does |\n"
            "| --- | --- |\n"
            "| `korapy deps` | check the host programs, and the `korapy quota` ledger |\n"
        )
        self.assertEqual(table_tokens(section), {"deps"})

    def test_a_prose_line_after_the_table_is_not_a_row(self):
        section = (
            "| Command | What it does |\n"
            "| --- | --- |\n"
            "| `korapy deps` | check the host programs |\n"
            "\n"
            "Compare a | b with `korapy nosuchverb` | x for details.\n"
        )
        self.assertEqual(table_tokens(section), {"deps"})

    def test_the_reference_uses_no_em_dashes(self):
        self.assertNotIn("\u2014", self.text)

    def test_command_cell_flags_are_manifest_flags(self):
        """Every flag a row signature lists belongs to that verb's manifest row.

        The Command cell is the signature a reader copies; a flag there
        that the manifest (and so the parser) does not know is a wrong
        flag the parser/manifest agreement cannot catch.
        """
        unions = {}
        for entry in verbs.VERBS:
            unions.setdefault(entry["name"].split()[0], set()).update(entry["flags"])
        for command, _, tokens in command_rows(self.text):
            with self.subTest(row=command.strip()[:60]):
                allowed = set().union(*(unions[token] for token in tokens))
                flags = LONG_FLAG_RE.findall(command)
                flags.extend("-" + match for match in SHORT_FLAG_RE.findall(command))
                for flag in flags:
                    self.assertIn(flag, allowed, f"{flag} in {command.strip()[:60]}")

    def test_description_flags_are_manifest_flags(self):
        """Every flag a row's prose claims belongs to that verb's manifest row.

        Flags are written as `` `--flag` `` spans; `korapy ...` spans
        name another verb's flags and command-line spans name none, so
        `description_flag_text` leaves both out. A claimed flag the
        manifest does not list is a wrong flag with the suite green.
        """
        unions = {}
        for entry in verbs.VERBS:
            unions.setdefault(entry["name"].split()[0], set()).update(entry["flags"])
        for command, description, tokens in command_rows(self.text):
            with self.subTest(row=command.strip()[:60]):
                allowed = set().union(*(unions[token] for token in tokens))
                text = description_flag_text(description)
                flags = LONG_FLAG_RE.findall(text)
                flags.extend("-" + match for match in SHORT_FLAG_RE.findall(text))
                for flag in flags:
                    self.assertIn(flag, allowed, f"{flag} in {command.strip()[:60]}")

    def test_description_exit_codes_are_manifest_codes(self):
        """Every `exit N[, M ...]` a row states is a code its sentence owns.

        A sentence admits the row's own codes plus the codes of the
        verbs its `` `korapy <verb>` `` spans name (the `disk` sentence
        states the `launch` 75, the `pause` sentence the `drive` 1); a
        code from a verb another sentence names stays out, so adding a
        wrong code to any row's prose (75 to `tail`, which lists only 0
        and 4, or 5 after the `verbs` row's `exit 0 listed, 4 ...`)
        fails.
        """
        codes = {}
        for entry in verbs.VERBS:
            codes.setdefault(entry["name"].split()[0], set()).update(entry["exit_codes"])
        for command, description, tokens in command_rows(self.text):
            with self.subTest(row=command.strip()[:60]):
                own = set().union(*(codes[token] for token in tokens))
                bad = exit_code_violations(description, own, codes)
                self.assertEqual(bad, [], f"exit {bad} in {command.strip()[:60]}")

    def test_exit_code_needs_its_verb_in_the_same_sentence(self):
        """A code from a verb another sentence names is a violation."""
        codes = {
            "pause": {0, 4},
            "drive": {0, 1, 2, 3, 4},
            "doctor": {0, 1, 3, 4},
            "board": {0, 1, 2, 3, 4},
            "repo": {0, 1, 2, 3, 4},
            "sync": {0, 1, 2, 3, 4},
        }
        pause = (
            "hold dispatch (the `korapy drive` pass still syncs and exits 1). exit 2 when frozen"
        )
        self.assertEqual(exit_code_violations(pause, codes["pause"], codes), [2])
        doctor = (
            "read-only report naming `korapy board` and `korapy sync` spans. "
            "exit 2 when the board lock is held"
        )
        self.assertEqual(exit_code_violations(doctor, codes["doctor"], codes), [2])

    def test_exit_code_shares_a_sentence_with_its_verb(self):
        """A code beside its owning span in one sentence passes."""
        codes = {"pause": {0, 4}, "drive": {0, 1, 2, 3, 4}}
        prose = "hold dispatch (the `korapy drive` pass still syncs and exits 1)"
        self.assertEqual(exit_code_violations(prose, codes["pause"], codes), [])

    def test_exit_code_behind_a_question_mark_is_a_violation(self):
        """A code smuggled behind `?` shares no sentence with its verb."""
        codes = {"pause": {0, 4}, "drive": {0, 1, 2, 3, 4}}
        prose = "names `korapy drive`? exit 2 when frozen"
        self.assertEqual(exit_code_violations(prose, codes["pause"], codes), [2])

    def test_exit_code_behind_an_exclamation_mark_is_a_violation(self):
        """A code smuggled behind `!` shares no sentence with its verb."""
        codes = {"pause": {0, 4}, "drive": {0, 1, 2, 3, 4}}
        prose = "names `korapy drive`! exit 2 when frozen"
        self.assertEqual(exit_code_violations(prose, codes["pause"], codes), [2])

    def test_sentences_survive_dotted_spans(self):
        """A dotted key spans no sentence boundary."""
        self.assertEqual(len(sentence_parts("exit 1 (see `merge.method`), 2 when Y")), 1)

    def test_sentences_split_on_question_and_exclamation_marks(self):
        """`?` and `!` outside spans end a sentence like `.` does."""
        self.assertEqual(len(sentence_parts("names `korapy drive`? exit 2 when frozen")), 2)
        self.assertEqual(len(sentence_parts("names `korapy drive`! exit 2 when frozen")), 2)
        self.assertEqual(len(sentence_parts("exit 1 (see `a?b`), 2 when Y")), 1)
        self.assertEqual(len(sentence_parts("exit 1 (see `a!b`), 2 when Y")), 1)

    def test_exit_parsing_respects_question_and_exclamation_boundaries(self):
        """A comma number past `?`/`!` needs its own `exit` claim."""
        self.assertEqual(
            exit_codes_mentioned("exit 75 when full, 2 when live? layer 6, 4, 5"),
            [75, 2],
        )
        self.assertEqual(
            exit_codes_mentioned("exit 75 when full, 2 when live! layer 6, 4, 5"),
            [75, 2],
        )

    def test_a_wrong_backticked_flag_is_seen(self):
        """A `` `--bogus` `` mention must reach the manifest check."""
        text = description_flag_text("writes nothing; `--bogus` flushes the cache")
        self.assertIn("--bogus", LONG_FLAG_RE.findall(text))

    def test_command_spans_are_not_flag_claims(self):
        """`korapy ...` and command-line spans contribute no flags."""
        text = description_flag_text(
            "names `korapy sync --push` and runs `git branch -d`; `--apply` stays"
        )
        flags = LONG_FLAG_RE.findall(text)
        flags.extend("-" + match for match in SHORT_FLAG_RE.findall(text))
        self.assertEqual(flags, ["--apply"])

    def test_lane_row_states_its_usage_exit(self):
        row = table_row(self.text, "lane")
        self.assertEqual([75, 4], exit_codes_mentioned(row))

    def test_merge_row_states_its_lock_and_forge_exits(self):
        row = table_row(self.text, "merge")
        self.assertEqual([4, 1, 1, 2, 3], exit_codes_mentioned(row))

    def test_exit_parsing_survives_dotted_spans(self):
        self.assertEqual(
            [75, 4],
            exit_codes_mentioned("exit 75 past `lanes.wait_s`, 4 on usage"),
        )
        self.assertEqual(
            [1, 2, 3],
            exit_codes_mentioned("exit 1 names X (see `merge.method`), 2 when Y, 3 when Z"),
        )

    def test_single_leaf_rows_name_every_flag(self):
        """A row over one runnable verb names each of its options once.

        A signature that lists flags makes a precise claim; dropping one
        (`--apply` from the `gc` row) must fail. Only single-leaf verbs
        are held to it: a summary row over several subverbs (`agent`,
        `coord`) cannot enumerate them all, and the header already sends
        readers to `korapy <verb> --help` for the rest. Either spelling
        of one option (`-m`/`--message`) documents it. The manifest and
        the parser agree separately (`tests/test_verbs.py`), so parser
        option groups stand in for the manifest rows here.
        """
        leaves = leaf_verbs(cli.build_parser())
        tops = {}
        for name in leaves:
            tops.setdefault(name.split()[0], []).append(name)
        single = {top: names[0] for top, names in tops.items() if len(names) == 1}
        by_top = {}
        for command, description, tokens in command_rows(self.text):
            if len(tokens) == 1:
                by_top.setdefault(next(iter(tokens)), []).append((command, description))
        for top in sorted(single):
            with self.subTest(verb=top):
                self.assertIn(top, by_top, f"no command-table row for {top!r}")
                text = "\n".join(
                    command + "\n" + description for command, description in by_top[top]
                )
                missing = [
                    sorted(group)
                    for group in flag_groups(leaves[single[top]])
                    if not any(named_in(spelling, text) for spelling in group)
                ]
                self.assertEqual(missing, [], f"{top} row names no spelling of {missing}")


class HeavyRow(unittest.TestCase):
    """The `heavy run` row names the lane's bypass and role flags."""

    def heavy_run_row(self):
        text = COMMANDS.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("|") and "heavy run" in line:
                return re.split(r"(?<!\\)\|", line)[2]
        raise AssertionError("no heavy run row in docs/commands.md")

    def test_heavy_run_row_names_bypass_and_role(self):
        row = self.heavy_run_row()
        for token in ("--bypass", "--role", "journal", "hand"):
            self.assertIn(token, row)


class DriveRowDefaults(unittest.TestCase):
    """The `korapy drive` row states the registry defaults it names.

    The row names `drive.fix_round_threshold` and `quota.refresh_after_s`
    with their defaults in parentheses. The settings table in
    `docs/configuration.md` is generated from the registry, but this row
    is hand-written, so the expected parentheticals render from
    `settings.REGISTRY` and the row must carry them.
    """

    def test_drive_row_states_registry_defaults(self):
        settings._load_providers()
        text = COMMANDS.read_text(encoding="utf-8")
        row = table_row(text, "drive")
        fix_default = settings.REGISTRY["drive.fix_round_threshold"].default
        refresh_default = settings.REGISTRY["quota.refresh_after_s"].default
        self.assertIn(f"(default `{fix_default}`)", row)
        self.assertIn(f"(default {refresh_default} seconds)", row)


class BackupRetention(unittest.TestCase):
    """`reponame.BACKUP_KEEP` owns the retention count; no doc repeats it.

    A count beside newest, latest, last or most recent, in either order,
    is a retention claim when the word backup stands close by.
    """

    COUNT = (
        r"[*_`]*\b(?:\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen"
        r"|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\b[*_`]*"
    )
    AGE = r"[*_`]*\b(?:newest|latest|last|most\s+recent)\b[*_`]*"
    PAIR_RE = re.compile(rf"{AGE}\s+{COUNT}|{COUNT}\s+{AGE}", re.IGNORECASE)
    NEAR = 100
    KEPT = "only the newest backups are kept"

    def claims(self, text):
        """Every count-and-age pair with a backup mention within `NEAR` characters."""
        return [
            pair.group()
            for pair in self.PAIR_RE.finditer(text)
            if "backup" in text[max(0, pair.start() - self.NEAR) : pair.end() + self.NEAR].lower()
        ]

    def test_no_doc_hardcodes_the_retention_count(self):
        for path in [*sorted(DOCS_DIR.rglob("*.md")), README, TUI_README]:
            with self.subTest(doc=str(path.relative_to(README.parent))):
                self.assertEqual(self.claims(path.read_text(encoding="utf-8")), [])

    def test_a_hardcoded_count_is_seen_in_every_wording(self):
        text = COMMANDS.read_text(encoding="utf-8")
        self.assertEqual(text.count(self.KEPT), 1)
        for wording in (
            "the newest five are kept",
            "the newest\n  five are kept",
            f"the newest {reponame.BACKUP_KEEP} are kept",
            "the five newest backups are kept",
            "only the last five backups are kept",
            "keeps the newest five backups",
            "the newest **five** are kept",
            "the newest twelve are kept",
        ):
            with self.subTest(wording=wording):
                self.assertEqual(len(self.claims(text.replace(self.KEPT, wording))), 1)

    def test_the_rename_row_still_names_the_backup(self):
        text = COMMANDS.read_text(encoding="utf-8")
        row = next(line for line in text.splitlines() if line.startswith("| `korapy repo rename "))
        self.assertIn(f"leaving a backup beside the store ({self.KEPT})", row)


class DriveBudgetRow(unittest.TestCase):
    """The `korapy drive` row names the fully-skipped-budget exit 1.

    A pass that syncs nothing past a spent REST budget exits 1 like
    the pulls cap, not 0 like a healthy pass; the row must name that
    stall beside the other exit codes, mirroring the
    `run_pass` docstring.
    """

    def test_drive_row_names_the_fully_skipped_budget_exit(self):
        text = COMMANDS.read_text(encoding="utf-8")
        row = table_row(text, "drive")
        self.assertIn("rest budget spent", row)


class DispatchLoopDefaults(unittest.TestCase):
    """`docs/04-dispatch-loop.md` states no registry default by value.

    The defaults live in one place, the generated table in
    `docs/configuration.md`. The dispatch-loop doc names its settings
    and points there, so a registry change cannot leave the two
    disagreeing the way a hand-copied value would.
    """

    POINTER = "(default in [`configuration.md`](configuration.md))"

    def test_every_default_parenthetical_is_the_pointer(self):
        text = DISPATCH_LOOP.read_text(encoding="utf-8")
        strays = []
        for match in re.finditer(r"\(default", text):
            tail = text[match.start() : match.start() + len(self.POINTER)]
            if tail != self.POINTER:
                line = text.count("\n", 0, match.start()) + 1
                strays.append(f"line {line}: {text[match.start() :].splitlines()[0]}")
        self.assertEqual(strays, [])

    def test_each_named_setting_still_points_at_the_table(self):
        flat = DISPATCH_LOOP.read_text(encoding="utf-8").replace("\n", " ")
        for key in (
            "admission.reserve_for_resumes",
            "drive.agent_host",
            "drive.fix_round_threshold",
            "drive.max_starts_per_day",
            "drive.period",
            "drive.pulls_max_calls",
            "eligibility.milestone_first",
        ):
            with self.subTest(setting=key):
                self.assertIn(f"`{key}`", flat)
                bare = []
                for match in re.finditer(re.escape(f"`{key}`"), flat):
                    window = flat[match.end() : match.end() + 120]
                    if self.POINTER not in window:
                        start = max(0, match.start() - 40)
                        bare.append(flat[start : match.end() + 60].strip())
                self.assertEqual(bare, [], f"{key} has mentions without the default pointer")


class DayCapCountsFreshStarts(unittest.TestCase):
    """The guide and the dispatch loop state the fresh-starts-only day cap.

    Only fresh `start`/`research` launches count toward
    `drive.max_starts_per_day`; resume, fix, review and restart
    launches are exempt and `0` disables the cap. The dispatch-loop
    bullet once counted restarts in, contradicting the pass, the
    configuration table and the command row.
    """

    FRESH_GUIDE = "only `start` and `research` launches count"
    FRESH_LOOP = "incremented only by fresh `start`/`research` launches"
    EXEMPT_LOOP = "resume, fix, review and restart launches are exempt"
    EXEMPT_GUIDE = "never a resume, fix, review or restart"

    @staticmethod
    def flat(path):
        """The doc as one line: newlines and indent collapse to one space."""
        return " ".join(path.read_text(encoding="utf-8").split())

    def test_guide_restarts_paragraph_counts_only_fresh_starts(self):
        flat = self.flat(GUIDE)
        self.assertIn(self.FRESH_GUIDE, flat)
        self.assertIn(self.EXEMPT_GUIDE, flat)
        self.assertIn("`0` disables", flat)
        self.assertNotIn("subject to `drive.max_starts_per_day`", flat)

    def test_dispatch_loop_safety_bullet_counts_only_fresh_starts(self):
        flat = self.flat(DISPATCH_LOOP)
        self.assertIn(self.FRESH_LOOP, flat)
        self.assertIn(self.EXEMPT_LOOP, flat)
        self.assertIn("`0` disables the cap", flat)
        self.assertNotIn("restarts included", flat)

    def test_dispatch_loop_criteria_counts_only_fresh_starts(self):
        flat = self.flat(DISPATCH_LOOP)
        self.assertIn("cap counts only fresh `start`/`research` launches", flat)

    def test_dispatch_loop_transient_restart_refusals_exclude_the_day_cap(self):
        flat = self.flat(DISPATCH_LOOP)
        start = flat.find("Transient refusals never hold")
        end = flat.find("Only a permanent reason holds")
        self.assertNotEqual(start, -1)
        self.assertNotEqual(end, -1)
        self.assertNotIn("daily start cap", flat[start:end])


class FocusT1ClearPins(unittest.TestCase):
    """The focus doc T1 clear cases pin their start state and raced slot.

    Ticket 1752 (review lows from #1565): the T1 set-vs-clear case
    states its start state ("from a slot holding a record") so both
    orders yield two logbook lines without contradicting the
    no-op-clear rule, and the clear-all case names the raced slot
    (`secondary`) with one outcome per interleaving while primary
    stays cleared, agreeing with the section 1 primary-then-secondary
    clear order. Each wording is load-bearing: drop the start state
    and the "both lines" claim contradicts the no-op rule; drop the
    raced slot and the clear-wins path goes unexercised.
    """

    def test_set_vs_clear_states_its_start_state(self):
        sentence = set_vs_clear_sentence(focus_flat())
        self.assertTrue(set_vs_clear_states_start(sentence))
        self.assertIn("set then clear reads null", sentence)
        self.assertIn("clear then set reads the set", sentence)

    def test_no_op_clear_rule_still_present(self):
        flat = focus_flat()
        self.assertIn("clearing an already-empty slot writes no line", flat)

    def test_set_vs_clear_without_start_state_stales(self):
        """The ticket's failing scenario: the start state drops out."""
        sentence = set_vs_clear_sentence(focus_flat())
        stale = sentence.replace("from a slot holding a record", "")
        self.assertFalse(set_vs_clear_states_start(stale))

    def test_clear_all_pins_the_raced_slot_per_outcome(self):
        sentence = clear_all_sentence(focus_flat())
        self.assertTrue(clear_all_pins_the_raced_slot(sentence))

    def test_between_clears_agrees_with_the_clear_order(self):
        flat = focus_flat()
        self.assertIn("`clear --slot all` clears primary then secondary", flat)
        sentence = clear_all_sentence(flat)
        self.assertIn("converging cleared on secondary", sentence)

    def test_clear_all_without_raced_slot_stales(self):
        """The ticket's failing scenario: the raced slot drops out."""
        sentence = clear_all_sentence(focus_flat())
        stale = sentence.replace("on secondary", "")
        self.assertFalse(clear_all_pins_the_raced_slot(stale))

    def test_clear_all_without_between_outcome_stales(self):
        """The ticket's failing scenario: one interleaving outcome drops."""
        sentence = clear_all_sentence(focus_flat())
        stale = sentence.replace("converging cleared on secondary", "")
        self.assertFalse(clear_all_pins_the_raced_slot(stale))


class MergedListingBound(unittest.TestCase):
    """The dispatch loop qualifies the newer-than-claim listing claim.

    The closed-pull listing never reaches past the hard maximum
    behind the pass, so a merge newer than a live claim lists except
    when it is older than that maximum; the doc once claimed it
    always lists.
    """

    def test_newer_than_claim_lists_names_the_hard_maximum_exception(self):
        flat = " ".join(DISPATCH_LOOP.read_text(encoding="utf-8").split())
        self.assertIn("a merge newer than a live claim lists", flat)
        self.assertIn("except merges older than the hard maximum", flat)
        self.assertNotIn("always lists", flat)


class SnapshotSections(unittest.TestCase):
    def test_document_keys_match_the_error_sections(self):
        self.assertEqual(
            document_sections(), set(snapshot.ERROR_SECTIONS) | set(snapshot.PANEL_SECTIONS)
        )

    def test_help_and_reference_list_the_document_sections(self):
        sections = document_sections()
        text = COMMANDS.read_text(encoding="utf-8")
        self.assertEqual(sections_named(verb_help("snapshot")), sections)
        self.assertEqual(sections_named(table_row(text, "snapshot")), sections)


class TakeoffStatuses(unittest.TestCase):
    """The takeoff paragraph names every status the gate reports."""

    def test_takeoff_status_list_names_every_status(self):
        text = COMMANDS.read_text(encoding="utf-8")
        start = text.index("Each check reports")
        sentence = text[start:].split(";", 1)[0]
        display = {
            takeoff.OK: "`ok`",
            takeoff.FAIL: "`FAIL`",
            takeoff.SKIPPED: "`skipped`",
            takeoff.PLANNED: "`planned`",
        }
        self.assertEqual(set(display), set(takeoff.STATUSES))
        for status in takeoff.STATUSES:
            self.assertIn(display[status], sentence, f"takeoff status list omits {status}")


class SettingsTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = CONFIGURATION.read_text(encoding="utf-8")

    def test_the_table_matches_the_registry(self):
        self.assertEqual(embedded_settings_table(self.text), render_settings_table())

    def test_every_registry_key_appears_exactly_once(self):
        settings._load_providers()
        table = embedded_settings_table(self.text)
        for key in sorted(settings.REGISTRY):
            with self.subTest(key=key):
                self.assertEqual(table.count(f"`{key}`"), 1, f"{key} is missing or repeated")

    def test_the_reference_uses_no_em_dashes(self):
        self.assertNotIn("\u2014", self.text)


def status_paragraph(path):
    """The `Status:` paragraph of a numbered design doc, as one line.

    The paragraph starts at the first line beginning with `Status:`
    within the doc header and runs to the first blank line, joined
    with single spaces. Numbered design docs (`docs/NN-name.md`) each
    carry one; the vocabulary is `built`, `partly built` and `design`
    (see `docs/README.md`), so a reader can trust whether the subject
    ships without reading the whole doc.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines[:15]) if line.startswith("Status:"))
    paragraph = []
    for line in lines[start:]:
        if not line.strip():
            break
        paragraph.append(line.strip())
    return " ".join(paragraph)


def numbered_design_entries(docs_dir=DOCS_DIR):
    """Every entry named like a numbered design doc, file or not."""
    return sorted(docs_dir.glob("[0-9][0-9]-*.md"))


def numbered_design_docs(docs_dir=DOCS_DIR):
    """Every numbered design doc the status vocabulary covers."""
    return [path for path in numbered_design_entries(docs_dir) if path.is_file()]


class NumberedDesignDocs(unittest.TestCase):
    """Only files count as design docs, and `docs/` holds no impostor."""

    def test_a_directory_named_like_a_doc_is_not_a_doc(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            doc = docs_dir / "01-real.md"
            doc.write_text("# 01: real\n", encoding="utf-8")
            stray = docs_dir / "02-stray.md"
            stray.mkdir()
            self.assertEqual(numbered_design_entries(docs_dir), [doc, stray])
            self.assertEqual(numbered_design_docs(docs_dir), [doc])

    def test_every_numbered_entry_in_docs_is_a_file(self):
        strays = [path.name for path in numbered_design_entries() if not path.is_file()]
        self.assertEqual(strays, [], "docs/NN-*.md entries that are not files")


class DesignDocStatuses(unittest.TestCase):
    """Numbered design docs use the small status vocabulary, honestly.

    `built` means the subject ships, `partly built` names what ships
    and what remains, `design` means no product code ships with the
    doc. A free-form denial (`No code ships with this doc`) once
    contradicted the tree while code shipped; the vocabulary plus
    these checks keep that from recurring.
    """

    BUILT_EVIDENCE = ("#", "ticket", "section", "`")

    def test_every_numbered_doc_has_a_status_paragraph(self):
        docs = numbered_design_docs()
        self.assertTrue(docs, "no numbered docs in docs/")
        missing = []
        for path in docs:
            try:
                status_paragraph(path)
            except StopIteration:
                missing.append(path.name)
        self.assertEqual(missing, [])

    def test_status_uses_the_vocabulary(self):
        bad = []
        for path in numbered_design_docs():
            paragraph = status_paragraph(path)
            if not paragraph.startswith(
                ("Status: built", "Status: partly built", "Status: design")
            ):
                bad.append(f"{path.name}: {paragraph[:80]}")
        self.assertEqual(bad, [])

    def test_design_means_no_product_code(self):
        bad = []
        for path in numbered_design_docs():
            paragraph = status_paragraph(path)
            if paragraph.startswith("Status: design") and (
                "no product code ships with this doc" not in paragraph.lower()
            ):
                bad.append(path.name)
        self.assertEqual(bad, [])

    def test_built_names_its_evidence(self):
        bad = []
        for path in numbered_design_docs():
            paragraph = status_paragraph(path)
            if paragraph.startswith(("Status: built", "Status: partly built")):
                lowered = paragraph.lower()
                if not any(token in lowered for token in self.BUILT_EVIDENCE):
                    bad.append(path.name)
        self.assertEqual(bad, [])

    def test_built_denies_no_code(self):
        denials = ("no code ships", "not built", "no product code ships", "nothing built")
        bad = []
        for path in numbered_design_docs():
            paragraph = status_paragraph(path)
            if paragraph.startswith(("Status: built", "Status: partly built")):
                lowered = paragraph.lower()
                found = [denial for denial in denials if denial in lowered]
                if found:
                    bad.append(f"{path.name}: {found}")
        self.assertEqual(bad, [])

    def test_partly_built_points_at_the_rest(self):
        bad = []
        for path in numbered_design_docs():
            paragraph = status_paragraph(path)
            if paragraph.startswith("Status: partly built"):
                lowered = paragraph.lower()
                if "remain" not in lowered and "track the rest" not in lowered:
                    bad.append(path.name)
        self.assertEqual(bad, [])


class DocsIndex(unittest.TestCase):
    """Every numbered design doc has a row in the docs index table.

    The index (`docs/README.md`) is the map over the design docs; a new
    `NN-name.md` without a row is invisible to readers browsing the map.
    Reading the directory and the file touches nothing outside the tree:
    no subprocess, no network, no state dir.
    """

    def test_every_numbered_doc_has_an_index_row(self):
        numbered = sorted(path.name for path in numbered_design_docs())
        self.assertTrue(numbered, "no numbered docs in docs/")
        text = DOCS_INDEX.read_text(encoding="utf-8")
        missing = [name for name in numbered if f"]({name})" not in text]
        self.assertEqual(missing, [])

    def test_every_indexed_doc_target_resolves(self):
        text = DOCS_INDEX.read_text(encoding="utf-8")
        missing = []
        for target in LINK_RE.findall(text):
            if "://" in target or not target.endswith(".md"):
                continue
            if not (DOCS_DIR / target).is_file():
                missing.append(target)
        self.assertEqual(missing, [])

    def test_numbered_doc_prefixes_are_unique(self):
        prefixes = [path.name[:2] for path in numbered_design_docs()]
        duplicated = sorted({prefix for prefix in prefixes if prefixes.count(prefix) > 1})
        self.assertEqual(duplicated, [])

    def test_the_releases_doc_uses_no_em_dashes(self):
        self.assertNotIn("\u2014", RELEASES.read_text(encoding="utf-8"))


class DocLinks(unittest.TestCase):
    """Every relative link and image in the front door and the reference
    docs resolves to a file in the repository, and every `#anchor` to a
    heading in the same file."""

    FILES = (README, COMMANDS, CONFIGURATION)

    def test_every_relative_target_resolves(self):
        for path in self.FILES:
            anchors = heading_anchors(path.read_text(encoding="utf-8"))
            for target in local_targets(path):
                with self.subTest(file=path.name, target=target):
                    if target.startswith("#"):
                        self.assertIn(target[1:], anchors, f"{path.name}: no heading for {target}")
                        continue
                    file_part, hash_mark, anchor = target.partition("#")
                    resolved = (path.parent / file_part).resolve()
                    root = Path(__file__).resolve().parent.parent
                    self.assertTrue(
                        resolved.is_file(),
                        f"{path.name}: {target} resolves outside the repository",
                    )
                    self.assertTrue(
                        resolved == root or root in resolved.parents,
                        f"{path.name}: {target} resolves outside the repository",
                    )
                    if hash_mark:
                        other = heading_anchors(resolved.read_text(encoding="utf-8"))
                        self.assertIn(anchor, other, f"{path.name}: no heading for {target}")


def tui_readme_flags():
    """Every `--flag` the TUI README's Flags block defines.

    Only definition lines count (a line starting with the flag):
    the block's prose may quote other programs' exact argv (such
    as `korapy snapshot --json`), which names no korapy-tui flag.
    The Rust `help_flag_lists_every_flag` test pins that block to
    `--help`, so this set is the flag list both references agree on.
    """
    text = TUI_README.read_text(encoding="utf-8")
    match = re.search(r"## Flags.*?```text\n(.*?)```", text, re.DOTALL)
    assert match is not None, "no Flags block in tui/README.md"
    flags = set(re.findall(r"(?m)^[ ]+(--[a-z][a-z0-9-]*)", match.group(1)))
    assert flags, "no flags in the README Flags block"
    return flags


def tui_defaults():
    """The TUI defaults from the Rust sources: addr, poll, timeouts.

    Addr and poll parse through `tests.test_tui_contract`'s reader,
    the one owner of the constants parse; only the client timeouts
    parse here.
    """
    constants = TUI_CONSTANTS.read_text(encoding="utf-8")
    client = TUI_CLIENT.read_text(encoding="utf-8")
    addr, poll = read_tui_startup_defaults(constants)
    connect = re.search(r"CONNECT_TIMEOUT_S\s*:\s*u\w+\s*=\s*(\d+)", client)
    read = re.search(r"READ_TIMEOUT_S\s*:\s*u\w+\s*=\s*(\d+)", client)
    assert connect and read, "a TUI default moved in Rust"
    return addr, poll, connect.group(1), read.group(1)


class TuiReference(unittest.TestCase):
    """The Terminal dashboard section names the TUI flags and exit codes.

    `korapy-tui` ships outside the `korapy` verb table, so an operator
    reading only the reference learns its flags and exit codes here.
    """

    def section(self):
        """The Terminal dashboard section of `docs/commands.md`, as text."""
        return terminal_section(COMMANDS.read_text(encoding="utf-8"))

    def test_terminal_section_names_the_tui_flags(self):
        section = self.section()
        for flag in sorted(tui_readme_flags()):
            with self.subTest(flag=flag):
                self.assertIn(flag, section)

    def test_flags_sentence_names_exactly_the_readme_flags(self):
        # Ticket 1854 (a review low from #1651): the pin read only
        # from the README to the reference, so a staled extra flag
        # in the sentence stayed green. The `The flags are ...`
        # sentence must name exactly the README set: every flag,
        # and nothing else.
        section = self.section()
        self.assertEqual(set(LONG_FLAG_RE.findall(flags_sentence(section))), tui_readme_flags())

    def test_a_stale_extra_flag_disagrees_with_the_reference(self):
        """The ticket's failing scenario: a renamed flag lingers."""
        sentence = flags_sentence(self.section())
        self.assertNotEqual(set(LONG_FLAG_RE.findall(sentence + " `--stream`")), tui_readme_flags())

    def test_a_dropped_flag_disagrees_with_the_reference(self):
        """The ticket's failing scenario: a flag falls out of the list."""
        sentence = flags_sentence(self.section())
        self.assertIn("`--ascii`,", sentence)
        dropped = sentence.replace("`--ascii`,", "")
        self.assertNotEqual(set(LONG_FLAG_RE.findall(dropped)), tui_readme_flags())

    def test_flags_area_plain_sentence_names_every_print(self):
        # Ticket 1854 (a review low from #1651): beside the Startup
        # paragraph, the flags-area `--plain` sentence carries its
        # own print list, which never named `choices <ref>`.
        self.assertTrue(plain_sentence_names_the_prints(self.section()))

    def test_flags_area_plain_sentence_without_the_print_list_stales(self):
        """The ticket's failing scenario: the bare print sentence."""
        stale = re.sub(r"\(the Agents table[^)]*\)", "", self.section())
        self.assertNotIn("(the Agents table", stale)
        self.assertFalse(plain_sentence_names_the_prints(stale))

    def test_terminal_section_names_the_current_tui_defaults(self):
        section = self.section()
        addr, poll, connect, read = tui_defaults()
        pairs = (
            f"--addr HOST:PORT` (default `{addr}`",
            f"--poll-s SECS` (default `{poll}`)",
            f"--connect-timeout-s SECS` (default {connect})",
            f"--read-timeout-s SECS` (default {read})",
        )
        for pair in pairs:
            with self.subTest(pair=pair):
                self.assertIn(pair, section)

    def test_terminal_section_names_the_tui_exit_codes(self):
        section = self.section()
        self.assertEqual(sorted(set(exit_codes_mentioned(section))), [0, 3, 4])

    def startup_paragraph(self):
        """The Startup-flags paragraph of the Terminal dashboard section."""
        section = self.section()
        start = section.index("Startup flags:")
        return section[start : section.index("Startup exits", start)]

    def test_startup_paragraph_names_every_plain_print(self):
        # Ticket 1682 (a review low from #1541): the `--plain`
        # sentence named Home only, so a reader scanning the flags
        # reference never learned the Agents print exists. The
        # sentence must list every print, mirroring `tui/README.md`.
        self.assertTrue(startup_plain_names_the_prints(self.startup_paragraph()))

    def test_startup_paragraph_names_every_readme_print(self):
        # Ticket 1864 (a review low from #1682): the helper above
        # hardcoded its print list, so renaming a positional in
        # `tui/src/main.rs` `--help` and `tui/README.md` while leaving
        # the Startup sentence stale stayed green. Every print the
        # README's Usage names must read in the Startup paragraph,
        # one subTest per print.
        paragraph = self.startup_paragraph()
        for print in tui_plain_prints():
            with self.subTest(print=print):
                self.assertIn(print, paragraph)

    def test_startup_paragraph_missing_one_readme_print_stales(self):
        """The ticket's failing scenario: one renamed print drops out."""
        paragraph = self.startup_paragraph()
        for print in tui_plain_prints():
            with self.subTest(print=print):
                self.assertFalse(startup_plain_names_the_prints(paragraph.replace(print, "")))

    def test_plain_prints_match_the_help_usage(self):
        # The README Usage mirrors the `--help` Usage owned by
        # `help_text` in `tui/src/main.rs`: the two positional lists
        # can never disagree, so `--help` cannot gain a print the
        # README (and so the reference) never learns.
        self.assertEqual(set(tui_plain_prints()), set(tui_help_plain_prints()))

    def test_readme_plain_bullet_names_every_usage_print(self):
        # Ticket 2011 (a review low from #1864): the `--plain`
        # bullets named the same print list as the Usage brackets
        # with no test pinning them together. Every Usage-resolved
        # print must read in the README `--plain` bullet, one
        # subTest per print.
        bullet = tui_readme_plain_bullet()
        for print in tui_plain_prints():
            with self.subTest(print=print):
                self.assertIn(print, bullet)

    def test_help_plain_bullet_names_every_usage_print(self):
        # Ticket 2011 (a review low from #1864): the `--help`
        # `--plain` bullet mirrors the README bullet, so it needs
        # the same pin to its own Usage line. Every `--help`
        # Usage-resolved print must read in the `--help` bullet,
        # one subTest per print.
        bullet = tui_help_plain_bullet()
        for print in tui_help_plain_prints():
            with self.subTest(print=print):
                self.assertIn(print, bullet)

    def test_readme_plain_bullet_missing_one_print_stales(self):
        """The ticket's failing scenario: one bullet print drops out."""
        bullet = tui_readme_plain_bullet()
        for print in tui_plain_prints():
            with self.subTest(print=print):
                self.assertFalse(
                    plain_bullet_names_the_prints(bullet.replace(print, ""), tui_plain_prints())
                )

    def test_help_plain_bullet_missing_one_print_stales(self):
        """The ticket's failing scenario: one `--help` print drops out."""
        bullet = tui_help_plain_bullet()
        for print in tui_help_plain_prints():
            with self.subTest(print=print):
                self.assertFalse(
                    plain_bullet_names_the_prints(
                        bullet.replace(print, ""), tui_help_plain_prints()
                    )
                )

    def test_readme_plain_bullet_names_exactly_the_usage_prints(self):
        # Ticket 2076 (a review low from #2011): the pin read only
        # from the Usage list to the bullet, so a bullet print the
        # Usage bracket lacks stayed green. The README bullet must
        # name exactly the Usage set: every print, and nothing else.
        self.assertEqual(bullet_prints(tui_readme_plain_bullet()), set(tui_plain_prints()))

    def test_help_plain_bullet_names_exactly_the_usage_prints(self):
        # Ticket 2076 (a review low from #2011): the `--help`
        # bullet mirrors the README bullet, so it needs the same
        # exact pin to its own Usage line.
        self.assertEqual(bullet_prints(tui_help_plain_bullet()), set(tui_help_plain_prints()))

    def test_readme_plain_bullet_with_an_extra_print_disagrees(self):
        """The ticket's failing scenario: a bullet print Usage lacks."""
        bullet = tui_readme_plain_bullet()
        self.assertNotEqual(bullet_prints(bullet + " `peek <id>`"), set(tui_plain_prints()))

    def test_help_plain_bullet_with_an_extra_print_disagrees(self):
        """The ticket's failing scenario: a `--help` print Usage lacks."""
        bullet = tui_help_plain_bullet()
        self.assertNotEqual(bullet_prints(bullet + " `peek <id>`"), set(tui_help_plain_prints()))

    def test_bullet_prints_sees_a_non_lowercase_extra_token(self):
        # Ticket 2110 (a review low from #2076): the bullet-side
        # enumerator accepted only `[a-z]`, so a bullet-only print
        # outside that shape stayed invisible to the exact pin.
        self.assertEqual(bullet_prints("x `diff2` y"), {"`diff2`"})
        self.assertEqual(bullet_prints("x `my-print` y"), {"`my-print`"})

    def test_readme_plain_bullet_with_a_non_lowercase_extra_print_disagrees(self):
        """The ticket's failing scenario: a bullet print outside `[a-z]`."""
        bullet = tui_readme_plain_bullet()
        self.assertNotEqual(bullet_prints(bullet + " `diff2`"), set(tui_plain_prints()))

    def test_help_plain_bullet_with_a_non_lowercase_extra_print_disagrees(self):
        """The ticket's failing scenario: a `--help` print outside `[a-z]`."""
        bullet = tui_help_plain_bullet()
        self.assertNotEqual(bullet_prints(bullet + " `diff2`"), set(tui_help_plain_prints()))

    def test_startup_print_list_names_exactly_the_usage_prints(self):
        # Ticket 2110 (a review low from #2076): the Startup pin read
        # only from Usage to the paragraph, so a paragraph print the
        # Usage bracket lacks stayed green. The `(Home, ...)` list must
        # name exactly the Usage set: every print, and nothing else.
        self.assertEqual(startup_prints(self.startup_paragraph()), set(tui_plain_prints()))

    def test_startup_paragraph_with_an_extra_print_disagrees(self):
        """The ticket's failing scenario: a Startup print Usage lacks."""
        paragraph = self.startup_paragraph()
        extra = paragraph.replace("`choices <ref>`)", "`choices <ref>` `peek <id>`)")
        self.assertIn("`peek <id>`", extra)
        self.assertNotEqual(startup_prints(extra), set(tui_plain_prints()))

    def test_startup_paragraph_with_a_non_lowercase_extra_print_disagrees(self):
        """The ticket's failing scenario: a Startup print outside `[a-z]`."""
        paragraph = self.startup_paragraph()
        extra = paragraph.replace("`choices <ref>`)", "`choices <ref>` `diff2`)")
        self.assertIn("`diff2`", extra)
        self.assertNotEqual(startup_prints(extra), set(tui_plain_prints()))

    def test_plain_sentence_print_list_names_exactly_the_usage_prints(self):
        # Ticket 2110 (a review low from #2076): the flags-area pin
        # read only from Usage to the sentence, so a sentence print
        # the Usage bracket lacks stayed green. Its print list must
        # name exactly the Usage set: every print, and nothing else.
        self.assertEqual(plain_sentence_prints(self.section()), set(tui_plain_prints()))

    def test_plain_sentence_with_an_extra_print_disagrees(self):
        """The ticket's failing scenario: a sentence print Usage lacks."""
        section = self.section()
        extra = section.replace("`choices <ref>`)", "`choices <ref>` `peek <id>`)")
        self.assertIn("`peek <id>`", extra)
        self.assertNotEqual(plain_sentence_prints(extra), set(tui_plain_prints()))

    def test_plain_sentence_with_a_non_lowercase_extra_print_disagrees(self):
        """The ticket's failing scenario: a sentence print outside `[a-z]`."""
        section = self.section()
        extra = section.replace("`choices <ref>`)", "`choices <ref>` `diff2`)")
        self.assertIn("`diff2`", extra)
        self.assertNotEqual(plain_sentence_prints(extra), set(tui_plain_prints()))

    def test_startup_paragraph_without_the_print_list_stales(self):
        """The ticket's failing scenario: the bare Home-only sentence."""
        stale = re.sub(r"\(Home,[^)]*\)", "", self.startup_paragraph())
        self.assertNotIn("(Home,", stale)
        self.assertFalse(startup_plain_names_the_prints(stale))


if __name__ == "__main__":
    unittest.main()
