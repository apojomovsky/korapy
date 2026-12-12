"""The TUI built-for contract (docs/20, T1).

The Rust TUI names the API and schema pair it was built against in
one constants file (`tui/src/constants.rs`). This test pins those
constants to the server's own versions (`serve.API_VERSION` and
`snapshot.SCHEMA_VERSION`), so a schema bump without a TUI rebuild
fails here first.
"""

import os
import re
import shlex
import unittest
from pathlib import Path

from korapy import serve, snapshot, tracker

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "20-tui-dashboard.md"
COMMANDS = ROOT / "docs" / "commands.md"
CONSTANTS = ROOT / "tui" / "src" / "constants.rs"
WORDS = ROOT / "tui" / "src" / "words.rs"
DOCKERFILE = ROOT / "tui" / "Dockerfile"
MAKEFILE = ROOT / "Makefile"
TUI_README = ROOT / "tui" / "README.md"
CARGO_TOML = ROOT / "tui" / "Cargo.toml"
TUI = ROOT / "tui"


def read_built_pair(text):
    """The built-for pair from the Rust constants file."""
    api = re.search(r"BUILT_API_VERSION\s*:\s*u\w+\s*=\s*(\d+)", text)
    schema = re.search(r"BUILT_SCHEMA_VERSION\s*:\s*u\w+\s*=\s*(\d+)", text)
    assert api is not None, "BUILT_API_VERSION missing in constants.rs"
    assert schema is not None, "BUILT_SCHEMA_VERSION missing in constants.rs"
    return int(api.group(1)), int(schema.group(1))


def read_crate_version(text):
    """The crate version from tui/Cargo.toml."""
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert match is not None, "version missing in Cargo.toml"
    return match.group(1)


class TuiReleaseExport(unittest.TestCase):
    """The T6 export path, named once per file, agreeing everywhere."""

    def test_the_image_export_and_its_proof_agree(self):
        """The `cp` destination is the path the `--version` proof runs."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        match = re.search(r"cp\s+target/release/korapy-tui\s+(\S*korapy-tui)", text)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group(1), "/repo/korapy-tui")
        self.assertIn(match.group(1) + " --version", text)

    def test_the_version_proof_pins_the_built_pair(self):
        """The image proof greps the literal pair from constants.rs."""
        built_api, built_schema = read_built_pair(CONSTANTS.read_text(encoding="utf-8"))
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertIn(f"(api {built_api} schema {built_schema})", text)

    def test_make_tui_builds_through_the_build_module(self):
        """`make tui` delegates to korapy.tuibuild, which owns the extract."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^tui:.*\n((?:\t.*\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        recipe = match.group(1)
        self.assertIn("python -m korapy.tuibuild", recipe)
        self.assertIn("$(LANE_TESTS)", recipe)
        self.assertNotIn("docker", recipe)

    def test_the_readme_installs_the_host_target(self):
        """The documented install copies the file `make tui` leaves."""
        text = TUI_README.read_text(encoding="utf-8")
        self.assertIn("tui/target/korapy-tui", text)

    def test_the_readme_shows_the_current_built_pair(self):
        """The documented `--version` line names the current crate and pair."""
        built_api, built_schema = read_built_pair(CONSTANTS.read_text(encoding="utf-8"))
        crate_version = read_crate_version(CARGO_TOML.read_text(encoding="utf-8"))
        text = TUI_README.read_text(encoding="utf-8")
        self.assertIn(f"korapy-tui {crate_version} (api {built_api} schema {built_schema})", text)

    def test_a_staled_readme_line_disagrees_with_the_pair(self):
        """The ticket's failing scenario: a bump leaves the README behind."""
        built_api, built_schema = read_built_pair(CONSTANTS.read_text(encoding="utf-8"))
        crate_version = read_crate_version(CARGO_TOML.read_text(encoding="utf-8"))
        current = f"korapy-tui {crate_version} (api {built_api} schema {built_schema})"
        stale_pair = f"korapy-tui {crate_version} (api {built_api} schema {built_schema - 1})"
        text = TUI_README.read_text(encoding="utf-8")
        self.assertIn(current, text)
        self.assertNotIn(stale_pair, text)


class TuiLane(unittest.TestCase):
    """Only a run with the lane switch set queues, never a person's build."""

    def test_make_tui_queues_for_agents_only(self):
        """`make tui` takes the lane only through the switch-gated wrap."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^tui:.*\n((?:\t.*\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertIn("$(LANE_TESTS)", match.group(1))

    def test_make_tui_check_runs_under_the_test_lane_offline(self):
        """`make tui-check` queues on the lane and stays offline."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^tui-check:.*\n((?:\t.*\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        recipe = match.group(1)
        self.assertIn("$(LANE_TESTS)", recipe)
        self.assertIn("--offline", recipe)
        self.assertIn("--locked", recipe)


#: The doc's built-for schema claims, each holding literals that must
#: name the live `snapshot.SCHEMA_VERSION`, with how many sites state
#: each claim today. The T0 ticket narrative (`bumps the schema to 11`,
#: `schema 10 reads`) is history of the 10 to 11 bump and stays
#: literal, so no pattern here reaches it.
SCHEMA_CLAIMS = (
    (r"`snapshot\.SCHEMA_VERSION` is (\d+) in the tree", 1),
    (r"fixture carries\s+`schema_version`\s+(\d+)", 1),
    (r"built for API 1, schema (\d+)", 2),
    (r"\(schema version (\d+) in the tree\)", 1),
    (r"\(API 1, schema (\d+)", 1),
)


def read_tui_startup_defaults(text):
    """The loopback default and poll interval from the constants file."""
    addr = re.search(r'DEFAULT_ADDR\s*:\s*&\s*str\s*=\s*"([^"]+)"', text)
    poll = re.search(r"POLL_S_DEFAULT\s*:\s*u\w+\s*=\s*(\d+)", text)
    assert addr is not None, "DEFAULT_ADDR missing in constants.rs"
    assert poll is not None, "POLL_S_DEFAULT missing in constants.rs"
    return addr.group(1), poll.group(1)


def terminal_section(text):
    """The Terminal dashboard section of `docs/commands.md`, as text."""
    assert "## Terminal dashboard" in text, "## Terminal dashboard missing in docs/commands.md"
    assert "## Release" in text, "## Release missing in docs/commands.md"
    return text[text.index("## Terminal dashboard") : text.index("## Release")]


def states_startup_defaults(section, addr, poll):
    """Whether each startup flag's first clause states its live default.

    Each default must sit in the clause of the first mention of the
    flag it belongs to (up to the next `` `-- `` flag), with its
    closing paren, so a stray parenthetical elsewhere in the
    section -- or a later duplicate of the flag -- cannot stand in
    for a staled normative default. A flag with no following flag
    fails closed instead of spanning to the section end, where a
    stray parenthetical could satisfy a staled clause.
    """
    for flag, value in (("`--addr HOST:PORT`", addr), ("`--poll-s SECS`", poll)):
        needle = f"(default `{value}`)"
        at = section.find(flag)
        if at < 0:
            return False
        end = section.find("`--", at + len(flag))
        if end < 0:
            return False
        if needle not in section[at:end]:
            return False
    return True


class TuiCommandsDefaults(unittest.TestCase):
    """`docs/commands.md` states the live TUI startup defaults.

    The Terminal dashboard section hand-copies the loopback default
    and the poll interval owned by `tui/src/constants.rs` (the
    constants test only self-pins `POLL_S_DEFAULT == 5`). Each
    default below is read from the constants file, so the next
    default change fails here until the reference is re-synced.
    """

    def test_the_reference_states_the_live_addr_and_poll_defaults(self):
        addr, poll = read_tui_startup_defaults(CONSTANTS.read_text(encoding="utf-8"))
        section = terminal_section(COMMANDS.read_text(encoding="utf-8"))
        self.assertTrue(states_startup_defaults(section, addr, poll))

    def test_a_staled_default_disagrees_with_the_reference(self):
        """The ticket's failing scenario: a default change stales the doc."""
        addr, poll = read_tui_startup_defaults(CONSTANTS.read_text(encoding="utf-8"))
        section = terminal_section(COMMANDS.read_text(encoding="utf-8"))
        stale = section.replace(f"(default `{addr}`)", "(default `127.0.0.1:9999`)")
        stale = stale.replace(f"(default `{poll}`)", "(default `60`)")
        self.assertFalse(states_startup_defaults(stale, addr, poll))

    def test_a_stray_backticked_default_does_not_satisfy_the_pin(self):
        """An unrelated backticked default cannot stand in for a flag clause."""
        addr, poll = read_tui_startup_defaults(CONSTANTS.read_text(encoding="utf-8"))
        section = terminal_section(COMMANDS.read_text(encoding="utf-8"))
        staled = section.replace(f"(default `{addr}`)", "(default `127.0.0.1:9999`)")
        staled = staled.replace(f"(default `{poll}`)", "(default `60`)")
        stray = (
            staled + f"\n`--stray` doodad (default `{addr}`); `--other` gizmo (default `{poll}`)\n"
        )
        self.assertFalse(states_startup_defaults(stray, addr, poll))

    def test_a_dropped_closing_paren_does_not_satisfy_the_pin(self):
        """A malformed parenthetical without its `)` cannot satisfy a clause."""
        addr, poll = read_tui_startup_defaults(CONSTANTS.read_text(encoding="utf-8"))
        section = terminal_section(COMMANDS.read_text(encoding="utf-8"))
        for value in (addr, poll):
            with self.subTest(value=value):
                broken = section.replace(f"(default `{value}`)", f"(default `{value}`", 1)
                self.assertFalse(states_startup_defaults(broken, addr, poll))

    def test_a_duplicate_flag_does_not_resurrect_a_staled_default(self):
        """A later repeat of a flag cannot stand in for the normative clause."""
        addr, poll = read_tui_startup_defaults(CONSTANTS.read_text(encoding="utf-8"))
        section = terminal_section(COMMANDS.read_text(encoding="utf-8"))
        cases = (
            ("`--addr HOST:PORT`", addr, "127.0.0.1:9999"),
            ("`--poll-s SECS`", poll, "60"),
        )
        for flag, value, wrong in cases:
            with self.subTest(flag=flag):
                staled = section.replace(f"(default `{value}`)", f"(default `{wrong}`)")
                duplicated = staled + f"\n{flag} example (default `{value}`)\n"
                self.assertFalse(states_startup_defaults(duplicated, addr, poll))

    def test_a_trailing_startup_flag_without_a_later_flag_fails_closed(self):
        """A last flag with no following flag fails, never spans to the end."""
        addr, poll = read_tui_startup_defaults(CONSTANTS.read_text(encoding="utf-8"))
        section = (
            "Startup flags: `--addr HOST:PORT` names the loopback server "
            f"(default `{addr}`), `--poll-s SECS` sets the poll interval "
            f"(default `{poll}`).\n"
        )
        self.assertFalse(states_startup_defaults(section, addr, poll))
        staled = section.replace(f"(default `{poll}`)", "(default `60`)")
        stray = staled + f"The old interval default was (default `{poll}`).\n"
        self.assertFalse(states_startup_defaults(stray, addr, poll))

    def test_a_renamed_heading_fails_with_a_named_contract(self):
        """A renamed section heading names the contract, not ValueError."""
        text = COMMANDS.read_text(encoding="utf-8")
        for heading in ("## Terminal dashboard", "## Release"):
            with self.subTest(heading=heading):
                renamed = text.replace(heading, "## Renamed", 1)
                with self.assertRaises(AssertionError):
                    terminal_section(renamed)


def stated_schema_versions(text):
    """Every `(claim, version)` pair the doc's built-for claims state.

    Each claim must state its versions exactly as often as today: a
    reword that drops a number, or deletes one of a duplicated claim's
    sites, fails here instead of silently leaving the contract.
    Reading the file touches nothing outside the tree.
    """
    found = []
    for pattern, expected in SCHEMA_CLAIMS:
        matches = re.findall(pattern, text)
        if len(matches) != expected:
            raise AssertionError(
                f"doc states the built-for schema {len(matches)} times, not {expected} ({pattern})"
            )
        found.extend((pattern, int(match)) for match in matches)
    return found


class TuiDocSchema(unittest.TestCase):
    """`docs/20` states the built-for schema in prose; pin it to the server.

    Five hardcoded literals re-staled silently twice (4 to 5 to 6,
    #886); each claim below names the live `snapshot.SCHEMA_VERSION`,
    so the next bump fails here until the doc is re-synced.
    """

    def test_the_doc_states_the_live_schema(self):
        for pattern, version in stated_schema_versions(DOC.read_text(encoding="utf-8")):
            with self.subTest(claim=pattern):
                self.assertEqual(version, snapshot.SCHEMA_VERSION)

    def test_a_staled_doc_disagrees_with_the_server(self):
        """The ticket's failing scenario: the next bump re-stales the doc."""
        live = snapshot.SCHEMA_VERSION
        stale = DOC.read_text(encoding="utf-8").replace(str(live), str(live - 1))
        versions = {version for _, version in stated_schema_versions(stale)}
        self.assertNotEqual(versions, {live})

    def test_a_reworded_claim_does_not_leave_silently(self):
        """Dropping a built-for number fails instead of unpinning the doc."""
        text = DOC.read_text(encoding="utf-8")
        without = re.sub(
            r"\(schema version \d+ in the tree\)", "(schema version in the tree)", text
        )
        with self.assertRaises(AssertionError):
            stated_schema_versions(without)


#: Repo files the image deliberately does not carry, each with the
#: reason its Rust test only runs on the host. Empty today: every
#: repo file the Rust tests read ships in the image. The map exists
#: so the next host-only read lands here with a reason instead of
#: silently passing the host suite and failing `make tui`.
HOST_ONLY_READS: dict[str, str] = {}

#: `.join("...")` arguments that are formatting, not paths. Any
#: other argument must map below, so a new path read fails here
#: until the Dockerfile carries it or it lands in `HOST_ONLY_READS`.
#: `", "` joins display words (the header counts), `"  "` joins the
#: bottom-border labels, `" | "` joins the header count clauses;
#: none reads a path.
KNOWN_FORMAT_JOINS = {" ", "  ", "   ", ". ", "; ", "\\n", ", ", " | ", "/"}

JOIN_ARG = re.compile(r'\.join\("([^"]+)"\)')
REPO_PATH_LITERAL = re.compile(r'"((?:src|docs)/[^"\s]+)"')
MAKE_RECIPE = re.compile(r"^(tui(?:-check)?):.*\n((?:\t.*\n)+)", re.MULTILINE)


def repo_reads_in_text(text):
    """Repo-relative paths one Rust source reads from outside `tui/src`.

    Maps each `.join("...")` argument: `src/` and `docs/` literals
    are repo-relative, `README.md` is the crate README read through
    `CARGO_MANIFEST_DIR`, and the `tests`/`snapshots`/`screens`
    chain marks the committed render fixtures. Anything else that is
    not plain formatting fails closed, so a new read cannot slip
    past the coverage test below.

    Blind spot, named so the next reader does not have to find it:
    a path passed straight to `read_to_string` without `.join`
    and outside `src/` or `docs/` is not picked up here.
    """
    reads = set()
    for arg in JOIN_ARG.findall(text):
        if arg.startswith("src/") or arg.startswith("docs/"):
            reads.add(arg)
        elif arg == "README.md":
            reads.add("tui/README.md")
        elif arg in ("tests", "snapshots", "screens") or arg.startswith("tests/"):
            reads.add("tui/tests")
        elif arg in KNOWN_FORMAT_JOINS:
            continue
        else:
            raise AssertionError(f"unmapped .join({arg!r}): carry it or allowlist it")
    for literal in REPO_PATH_LITERAL.findall(text):
        reads.add(literal)
    return reads


def rust_repo_reads(tui_dir=TUI):
    """Every repo-relative path the Rust suite reads at test time."""
    reads = set()
    for base in (tui_dir / "src", tui_dir / "tests"):
        for path in sorted(base.rglob("*.rs")):
            reads |= repo_reads_in_text(path.read_text(encoding="utf-8"))
    return reads


def dockerfile_carried(text):
    """Repo-relative paths the image carries for the container tests.

    A `COPY --from=` destination under `/repo/` names its repo path
    directly; a plain in-context `COPY` names a member of `tui/`.
    """
    carried = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("COPY "):
            continue
        parts = shlex.split(stripped[len("COPY ") :])
        args = [part for part in parts if not part.startswith("--")]
        *sources, dest = args
        if any(part.startswith("--from=") for part in parts):
            if dest.startswith("/repo/"):
                carried.add(dest[len("/repo/") :])
        else:
            carried.update(f"tui/{source}" for source in sources)
    return carried


def uncovered_reads(reads, carried):
    """Reads neither carried by the image nor excused as host-only."""
    missing = set()
    for read in reads:
        if read in HOST_ONLY_READS:
            continue
        if any(read == path or read.startswith(path + "/") for path in carried):
            continue
        missing.add(read)
    return missing


def make_recipe(name):
    """The recipe lines of one Makefile target."""
    text = MAKEFILE.read_text(encoding="utf-8")
    for target, recipe in MAKE_RECIPE.findall(text):
        if target == name:
            return recipe
    raise AssertionError(f"Makefile has no {name} target")


class TuiImageReads(unittest.TestCase):
    """Every repo file a Rust test reads ships in the image.

    The host suite passes with the whole tree checked out, so a new
    repo read fails here until the Dockerfile carries it or it lands
    in `HOST_ONLY_READS` with a reason.
    """

    def test_every_repo_file_a_rust_test_reads_ships_in_the_image(self):
        reads = rust_repo_reads()
        carried = dockerfile_carried(DOCKERFILE.read_text(encoding="utf-8"))
        self.assertEqual(uncovered_reads(reads, carried), set())

    def test_host_only_reads_each_carry_a_reason_and_stay_read(self):
        for path, reason in HOST_ONLY_READS.items():
            with self.subTest(path=path):
                self.assertTrue(reason.strip(), "a host-only read needs its reason")
        self.assertLessEqual(set(HOST_ONLY_READS), rust_repo_reads())

    def test_a_dropped_copy_fails_instead_of_passing_on_the_host(self):
        """The ticket's failing scenario: `home.js` leaves the image."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        without = "\n".join(line for line in text.splitlines() if "home.js" not in line)
        reads = rust_repo_reads()
        self.assertIn("src/korapy/web/next/home.js", reads)
        self.assertEqual(
            uncovered_reads(reads, dockerfile_carried(without)),
            {"src/korapy/web/next/home.js"},
        )

    def test_an_unmapped_join_arg_fails_closed(self):
        """A new path-shaped `.join` cannot slip past the coverage."""
        with self.assertRaises(AssertionError):
            repo_reads_in_text('root.join("data/peek.json")')


class TuiImageGate(unittest.TestCase):
    """The real build gates TUI work: `tui-check` runs the image stage."""

    def test_make_tui_check_runs_the_image_test_stage(self):
        """`tui-check` builds the image target that runs `cargo test`."""
        recipe = make_recipe("tui-check")
        self.assertIn("docker buildx build", recipe)
        self.assertIn("--target build", recipe)
        self.assertIn("$(TUI_BUILD_CONTEXTS)", recipe)

    def test_make_tui_check_keeps_one_context_list(self):
        """The image stage takes the shared named build contexts."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^TUI_BUILD_CONTEXTS\s*=\s*(.+)$", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        contexts = match.group(1)
        self.assertIn("fixture=docs/assets", contexts)
        self.assertIn("words=src/korapy/web/next", contexts)
        self.assertIn("$(TUI_BUILD_CONTEXTS)", make_recipe("tui-check"))

    def test_make_tui_check_skips_gracefully_without_docker(self):
        """Hosts without Docker still gate on the host Rust suite."""
        self.assertIn("command -v docker", make_recipe("tui-check"))


MAKE_PRUNE_VAR = re.compile(r"\$\((TUI_PRUNE_PRE|TUI_PRUNE_POST)\)")


def expand_prune_vars(recipe):
    """The shared prune step, expanded where each recipe references it."""
    text = MAKEFILE.read_text(encoding="utf-8")

    def repl(match):
        var = re.search(r"^%s\s*=\s*(.+)$" % match.group(1), text, re.MULTILINE)
        assert var is not None, f"Makefile has no {match.group(1)}"
        return var.group(1)

    return MAKE_PRUNE_VAR.sub(repl, recipe)


def prune_pre_text():
    """The shared pre-build capture step, as written in the Makefile."""
    text = MAKEFILE.read_text(encoding="utf-8")
    match = re.search(r"^TUI_PRUNE_PRE\s*=\s*(.+)$", text, re.MULTILINE)
    assert match is not None, "Makefile has no TUI_PRUNE_PRE"
    return match.group(1)


def prune_post_text():
    """The shared post-build prune step, as written in the Makefile."""
    text = MAKEFILE.read_text(encoding="utf-8")
    match = re.search(r"^TUI_PRUNE_POST\s*=\s*(.+)$", text, re.MULTILINE)
    assert match is not None, "Makefile has no TUI_PRUNE_POST"
    return match.group(1)


#: A short `-f` (or combined form like `-af`) passed to a docker
#: removal, matched only inside a removal's own arguments so the
#: legitimate `-f tui/Dockerfile` on the build line never trips it.
SHORT_FORCE_FLAG = re.compile(r"(?:^|\s)-[A-Za-z]*f(?=\s|$|=)")


def reject_destructive_docker(text):
    """Reject force flags, `rmi` and `prune` in one prune text.

    `text` is a TUI_PRUNE_PRE value, the TUI_PRUNE_POST value, or
    a fully expanded recipe. The `--force` blanket is safe because
    no recipe today passes it anywhere; the short `-f` check runs
    on every docker invocation's own arguments, exempting only the
    `-f <Dockerfile>` flag the image build takes. Each rejection
    names its own reason so a mutant cannot pass by accident.
    """
    if "--force" in text:
        raise AssertionError("the removal must never be forced (--force)")
    if re.search(r"docker\s+(image\s+)?rmi\b", text):
        raise AssertionError("the removal must use docker image rm, never rmi")
    if re.search(r"docker\s+([a-z][a-z-]*\s+)?prune\b", text):
        raise AssertionError("the prune step must never prune; only the prior ID is removed")
    for chunk in re.split(r"[;\n]+|\|\||&&", text):
        match = re.search(r"docker\s+[a-z].*", chunk)
        if match is None:
            continue
        cmd = match.group(0)
        if re.match(r"docker\s+buildx?\s+build\b", cmd):
            cmd = re.sub(r"(?:^|\s)-f\s+\S+", "", cmd, count=1)
        if SHORT_FORCE_FLAG.search(cmd):
            raise AssertionError("docker must never be forced (-f)")


def validate_tui_prune(expanded, post, pre):
    """The prune contract; raises AssertionError on the first violation.

    Guard checks read `post` (the TUI_PRUNE_POST text) and capture
    checks read `pre` (the TUI_PRUNE_PRE text) so a matching string
    elsewhere in the recipe cannot stand in for them; ordering
    checks read `expanded` (the recipe with the prune variables
    expanded). Destructive-command checks run first, on all three
    texts, so a forced/`rmi`/`prune` variant is rejected for its own
    reason instead of passing or failing by accident.
    """
    reject_destructive_docker(pre)
    reject_destructive_docker(post)
    reject_destructive_docker(expanded)
    if not re.search(r"prev=\$\$\(docker image inspect\s+korapy-tui:local\b", pre):
        raise AssertionError("the pre-build capture must inspect korapy-tui:local for its ID")
    if len(re.findall(r"\bprev=", expanded)) != 1:
        raise AssertionError("the recipe must capture the prior ID once, before the build")
    if len(re.findall(r"docker\s+image\s+rm\b", post)) != 1:
        raise AssertionError("the prune step must remove exactly one image")
    rm = re.search(r"docker\s+image\s+rm\b([^\n]*)", post)
    assert rm is not None
    if len(re.findall(r"docker\s+image\s+rm\b", expanded)) != 1:
        raise AssertionError("the recipe must hold exactly one image removal")
    tail = rm.group(1)
    if "korapy-tui:local" in rm.group(0):
        raise AssertionError("the removal must name the ID, never the tag")
    if re.search(r"docker\s+rm\b[^\n]*\$\$prev", post):
        raise AssertionError("the removal must use docker image rm, never a bare docker rm")
    if re.search(r"(?<!\|)\|(?!\|)", tail):
        raise AssertionError("the removal must not pipe the captured ID anywhere")
    if "xargs" in tail:
        raise AssertionError("the removal must not hand the captured ID to xargs")
    main = tail.split("||")[0]
    args = re.sub(r"\d*>\S+", "", main).split()
    if args != ['"$$prev"']:
        raise AssertionError(
            'the removal must name exactly "$$prev", the ID captured before the build'
        )
    if "|| echo" not in rm.group(0):
        raise AssertionError("a refused removal must print a note, never fail the build")
    guards = ('$$code" = "0"', '[ -n "$$prev" ]', '[ -n "$$new" ]')
    guards += ('$$prev" != "$$new"',)
    for guard in guards:
        if guard not in post:
            raise AssertionError(f"the prune step is missing {guard}")
        if post.find(guard) > rm.start():
            raise AssertionError(f"{guard} must precede the removal")
    if "korapy-tui:local" not in expanded:
        raise AssertionError("the recipe must tag korapy-tui:local")
    if "code=$$?" not in expanded:
        raise AssertionError("the recipe must capture the build exit code")
    inspect_at = expanded.find("docker image inspect")
    build_at = expanded.find("docker buildx build")
    rm_at = expanded.find("docker image rm")
    if inspect_at == -1 or build_at == -1 or rm_at == -1:
        raise AssertionError("the recipe must capture before the build, remove after it")
    if not inspect_at < build_at < rm_at:
        raise AssertionError("capture before the build, removal after it")
    if not expanded.find("code=$$?") < rm_at:
        raise AssertionError("the exit-code capture must precede the removal")


class TuiImagePrune(unittest.TestCase):
    """Only the latest TUI image is kept: each build removes the prior ID.

    The `tui` Docker fallback keeps the same step inside korapy.tuibuild,
    pinned by its behavioral tests; the recipe contract below pins the
    `tui-check` image stage that still lives in the Makefile.
    """

    def test_make_tui_check_image_stage_removes_the_prior_image_id(self):
        validate_tui_prune(
            expand_prune_vars(make_recipe("tui-check")),
            prune_post_text(),
            prune_pre_text(),
        )

    def test_each_weakened_prune_step_fails_the_contract(self):
        """Each mutant of the real prune text is rejected for its own reason."""
        pre = prune_pre_text()
        post = prune_post_text()
        expanded = expand_prune_vars(make_recipe("tui-check"))
        post_mutants = {
            "dropped exit-code guard": (
                post.replace('[ "$$code" = "0" ] && ', ""),
                r'missing.*\$\$code" = "0"',
            ),
            "dropped changed-ID guard": (
                post.replace(' && [ "$$prev" != "$$new" ]', ""),
                r"missing.*!=",
            ),
            "forced removal": (
                post.replace("docker image rm", "docker image rm --force"),
                r"never be forced",
            ),
            "short-flag forced removal": (
                post.replace("docker image rm", "docker image rm -f"),
                r"never be forced",
            ),
            "rmi removal": (
                post.replace("docker image rm", "docker rmi"),
                r"never rmi",
            ),
            "forced rmi removal": (
                post.replace("docker image rm", "docker rmi -f"),
                r"never rmi",
            ),
            "prune in the post step": (
                post + "; docker image prune",
                r"never prune",
            ),
            "wildcard removal": (
                post.replace(
                    'docker image rm "$$prev"',
                    'docker image rm "$$(docker images -q)"',
                ),
                r"exactly.*\$\$prev",
            ),
            "backtick removal": (
                post.replace(
                    'docker image rm "$$prev"',
                    'docker image rm "`docker images -q`"',
                ),
                r"exactly.*\$\$prev",
            ),
            "two-ID removal": (
                post.replace(
                    'docker image rm "$$prev"',
                    'docker image rm "$$prev" "$$new"',
                ),
                r"exactly.*\$\$prev",
            ),
            "unquoted glob removal": (
                post.replace(
                    'docker image rm "$$prev"',
                    "docker image rm $$prev*",
                ),
                r"exactly.*\$\$prev",
            ),
            "second removal": (
                post.replace(
                    'docker image rm "$$prev"',
                    'docker image rm "$$prev"; docker image rm "$$prev"',
                ),
                r"exactly one",
            ),
        }
        for name, (mutant, reason) in post_mutants.items():
            with self.subTest(mutant=name):
                self.assertNotEqual(mutant, post)
                with self.assertRaisesRegex(AssertionError, reason):
                    validate_tui_prune(expanded, mutant, pre)
        foreign = pre.replace("korapy-tui:local", "other-project:local")
        with self.subTest(mutant="foreign capture source"):
            self.assertNotEqual(foreign, pre)
            with self.assertRaisesRegex(AssertionError, r"must inspect korapy-tui:local"):
                validate_tui_prune(expanded, post, foreign)
        reassigned = expanded.replace(
            "docker buildx build", "prev=$$(docker images -q); docker buildx build", 1
        )
        with self.subTest(mutant="reassigned prev before the build"):
            self.assertNotEqual(reassigned, expanded)
            with self.assertRaisesRegex(AssertionError, r"capture the prior ID once"):
                validate_tui_prune(reassigned, post, pre)
        rm_match = re.search(r"docker image rm\b[^;]*", expanded)
        self.assertIsNotNone(rm_match)
        assert rm_match is not None
        chunk = rm_match.group(0)
        moved = expanded.replace(chunk, "", 1).replace(
            "docker buildx build", chunk + "; docker buildx build", 1
        )
        with self.subTest(mutant="removal before the build"):
            with self.assertRaisesRegex(AssertionError, r"removal after it"):
                validate_tui_prune(moved, post, pre)
        pruned = expanded + "\n\tdocker image prune -af"
        with self.subTest(mutant="prune in the recipe"):
            with self.assertRaisesRegex(AssertionError, r"never prune"):
                validate_tui_prune(pruned, post, pre)

    def test_the_doc_states_only_the_latest_image_is_kept(self):
        self.assertIn(
            "only the latest TUI image is kept",
            DOC.read_text(encoding="utf-8"),
        )


class TuiBuiltFor(unittest.TestCase):
    def test_the_rust_constants_match_the_server(self):
        """The TUI builds for this API and schema, exactly."""
        text = CONSTANTS.read_text(encoding="utf-8")
        built_api, built_schema = read_built_pair(text)
        self.assertEqual(built_api, serve.API_VERSION)
        self.assertEqual(built_schema, snapshot.SCHEMA_VERSION)

    def test_the_fixture_schema_matches_the_server(self):
        """The committed fixture stays on the server's schema."""
        import json

        fixture = ROOT / "docs" / "assets" / "dashboard-fixture.json"
        doc = json.loads(fixture.read_text(encoding="utf-8"))
        self.assertEqual(doc["schema_version"], snapshot.SCHEMA_VERSION)

    def test_the_tui_decision_label_matches_the_tracker(self):
        """One fact, one place: the decision label lives in `tracker`.

        The TUI detail view only carries a copy
        (`NEEDS_DECISION_LABEL` in `tui/src/words.rs`); a rename on
        the server fails here instead of showing a dead label.
        """
        text = WORDS.read_text(encoding="utf-8")
        match = re.search(r'NEEDS_DECISION_LABEL\s*:\s*&str\s*=\s*"([^"]+)"', text)
        self.assertIsNotNone(match, "NEEDS_DECISION_LABEL missing in words.rs")
        assert match is not None
        self.assertEqual(match.group(1), tracker.NEEDS_DECISION)

    def test_the_tui_risky_labels_match_the_answer_verb(self):
        """One fact, one place: the risky labels live in `answer`.

        The popup confirm screen only carries a copy (`RISKY_LABELS`
        in `tui/src/popup.rs`); a rename on the server fails here
        instead of sending where the verb would refuse.
        """
        from korapy import answer

        text = (ROOT / "tui" / "src" / "popup.rs").read_text(encoding="utf-8")
        match = re.search(r"RISKY_LABELS:\s*\[&str;\s*\d+\]\s*=\s*\[([^\]]+)\]", text)
        self.assertIsNotNone(match, "RISKY_LABELS missing in popup.rs")
        assert match is not None
        names = re.findall(r'"([^"]+)"', match.group(1))
        self.assertEqual(sorted(names), sorted(answer.RISKY_LABELS))


class TuiSavedCopy(unittest.TestCase):
    """One fact, one place: the saved-copy location lives in `paths`.

    The Rust copy (`tui/src/saved.rs`) mirrors the resolver
    (`KORAPY_CACHE`, `XDG_CACHE_HOME`, the `korapy` suffix) and the
    file shape; a rename on either side fails here instead of
    splitting the copies across two directories.
    """

    def _rust_const(self, name):
        text = (ROOT / "tui" / "src" / "saved.rs").read_text(encoding="utf-8")
        match = re.search(rf'pub const {name}\s*:\s*[^=]+=\s*"([^"]+)"', text)
        self.assertIsNotNone(match, f"{name} missing in saved.rs")
        assert match is not None
        return match.group(1)

    def test_the_rust_copy_lives_under_the_python_cache_dir(self):
        from korapy import paths

        text = (ROOT / "tui" / "src" / "saved.rs").read_text(encoding="utf-8")
        for var in ("KORAPY_CACHE", "XDG_CACHE_HOME"):
            self.assertIn(f'"{var}"', text, f"saved.rs no longer resolves {var}")
        self.assertIn('korapy"', text, "saved.rs no longer carries the korapy suffix")
        self.assertEqual(self._rust_const("SUBDIR"), paths.TUI_SAVED_COPY_DIRNAME)
        self.assertEqual(self._rust_const("PREFIX"), paths.TUI_SAVED_COPY_PREFIX)
        self.assertEqual(self._rust_const("NO_SAVED_COPY_ENV"), "KORAPY_TUI_NO_SAVED_COPY")

    def test_the_rust_and_python_file_names_agree(self):
        from korapy import paths

        env = {"KORAPY_CACHE": "/o/cache"}
        for addr in ("127.0.0.1:8420", "[::1]:8420", "localhost:8420"):
            expected = paths.tui_saved_copy_path(addr, env)
            self.assertTrue(
                expected.startswith(paths.tui_saved_copy_dir(env) + "/"),
                f"{addr} escapes the saved-copy dir: {expected}",
            )
            self.assertTrue(expected.endswith(".json"))
        text = (ROOT / "tui" / "src" / "saved.rs").read_text(encoding="utf-8")
        self.assertIn("5 * 1024 * 1024", text, "the 5 MB cap moved")
        self.assertIn("7 * 24 * 3600", text, "the 7-day ignore moved")
        self.assertIn("WRITE_THROTTLE_S: u64 = 10", text, "the 10 s throttle moved")

    def test_both_resolvers_build_byte_identical_paths(self):
        from korapy import paths

        cases = (
            (
                {"KORAPY_CACHE": "/o/cache"},
                "127.0.0.1:8420",
                "/o/cache/tui/snapshot-127.0.0.1_8420.json",
            ),
            (
                {"XDG_CACHE_HOME": "/x/cache"},
                "[::1]:8420",
                "/x/cache/korapy/tui/snapshot-___1__8420.json",
            ),
            (
                {},
                "localhost:8420",
                "/h/me/.cache/korapy/tui/snapshot-localhost_8420.json",
            ),
            (
                {"KORAPY_CACHE": "/a/b/../c"},
                "127.0.0.1:8420",
                "/a/c/tui/snapshot-127.0.0.1_8420.json",
            ),
            (
                {"XDG_CACHE_HOME": "~/c"},
                "localhost:8420",
                "/h/me/.cache/korapy/tui/snapshot-localhost_8420.json",
            ),
        )
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = "/h/me"
        try:
            for env, addr, expected in cases:
                self.assertEqual(
                    paths.tui_saved_copy_path(addr, dict(env)),
                    expected,
                    f"python moved for {addr} under {env}",
                )
        finally:
            if old_home is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old_home
        text = (ROOT / "tui" / "src" / "saved.rs").read_text(encoding="utf-8")
        for expected in (case[2] for case in cases):
            self.assertIn(expected, text, f"rust no longer builds {expected}; see saved.rs")

    def test_a_relative_override_is_an_error_not_a_fallback(self):
        from korapy import paths

        with self.assertRaises(paths.PathError):
            paths.tui_saved_copy_path("127.0.0.1:8420", {"KORAPY_CACHE": "relative/dir"})
        text = (ROOT / "tui" / "src" / "saved.rs").read_text(encoding="utf-8")
        self.assertIn("override_refused", text, "rust must refuse the override, not fall through")

    def test_home_unset_is_a_pinned_difference(self):
        """With HOME unset the two sides deliberately disagree, fail-safe.

        Python expands the `~/.cache` default through the passwd
        fallback, so it still resolves a dir; the Rust copy resolves
        to no base and skips the copy entirely. Either direction is
        safe (never a relative surprise), and this test pins the
        difference so a future edit cannot silently reunite them.
        """
        from korapy import paths

        old_home = os.environ.pop("HOME", None)
        try:
            resolved = paths.tui_saved_copy_path("127.0.0.1:8420", {})
            self.assertTrue(
                os.path.isabs(resolved),
                f"python must still resolve without HOME: {resolved}",
            )
            self.assertTrue(resolved.endswith(".json"))
        finally:
            if old_home is not None:
                os.environ["HOME"] = old_home
        text = (ROOT / "tui" / "src" / "saved.rs").read_text(encoding="utf-8")
        self.assertIn(
            "No HOME means no base",
            text,
            "rust must pin skipping the copy without HOME",
        )


class TuiDrafts(unittest.TestCase):
    """One fact, one place: the drafts location lives in `paths`.

    The Rust copy (`tui/src/drafts.rs`) mirrors the resolver
    (`KORAPY_STATE`, `XDG_STATE_HOME`, the `korapy` suffix) and the
    file shape; a rename on either side fails here instead of
    splitting the drafts across two directories.
    """

    def _rust_const(self, name):
        text = (ROOT / "tui" / "src" / "drafts.rs").read_text(encoding="utf-8")
        match = re.search(rf'pub const {name}\s*:\s*[^=]+=\s*"([^"]+)"', text)
        self.assertIsNotNone(match, f"{name} missing in drafts.rs")
        assert match is not None
        return match.group(1)

    def test_the_rust_copy_lives_under_the_python_state_dir(self):
        from korapy import paths

        text = (ROOT / "tui" / "src" / "drafts.rs").read_text(encoding="utf-8")
        for var in ("KORAPY_STATE", "XDG_STATE_HOME"):
            self.assertIn(f'"{var}"', text, f"drafts.rs no longer resolves {var}")
        self.assertIn('korapy"', text, "drafts.rs no longer carries the korapy suffix")
        self.assertEqual(self._rust_const("DRAFTS_DIRNAME"), "tui-drafts")

    def test_both_resolvers_build_byte_identical_paths(self):
        from korapy import paths

        stem = "repo-a_38.answer.md"
        cases = (
            ({"KORAPY_STATE": "/o/state"}, f"/o/state/tui-drafts/{stem}"),
            ({"KORAPY_STATE": "~/state"}, f"/h/me/state/tui-drafts/{stem}"),
            ({"XDG_STATE_HOME": "/x/state"}, f"/x/state/korapy/tui-drafts/{stem}"),
            ({}, f"/h/me/.local/state/korapy/tui-drafts/{stem}"),
            ({"KORAPY_STATE": "/a/b/../c"}, f"/a/c/tui-drafts/{stem}"),
            (
                {"XDG_STATE_HOME": "~/s"},
                f"/h/me/.local/state/korapy/tui-drafts/{stem}",
            ),
        )
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = "/h/me"
        try:
            for env, expected in cases:
                self.assertEqual(
                    os.path.join(paths.state_dir(dict(env)), "tui-drafts", stem),
                    expected,
                    f"python moved for repo-a#38 under {env}",
                )
        finally:
            if old_home is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old_home
        text = (ROOT / "tui" / "src" / "drafts.rs").read_text(encoding="utf-8")
        for expected in (case[1] for case in cases):
            self.assertIn(expected, text, f"rust no longer builds {expected}; see drafts.rs")
        # The discuss box keys its own file beside the answer one, so
        # a kept question never restores as an answer (and back).
        self.assertIn(
            "/o/state/tui-drafts/repo-a_38.discuss.md",
            text,
            "rust no longer keys the discuss draft; see drafts.rs",
        )

    def test_a_relative_override_is_an_error_not_a_fallback(self):
        from korapy import paths

        with self.assertRaises(paths.PathError):
            paths.state_dir({"KORAPY_STATE": "relative/dir"})
        text = (ROOT / "tui" / "src" / "drafts.rs").read_text(encoding="utf-8")
        self.assertIn("override_refused", text, "rust must refuse the override, not fall through")

    def test_home_unset_is_a_pinned_difference(self):
        """With HOME unset the two sides deliberately disagree, fail-safe.

        Python expands the `~/.local/state` default through the passwd
        fallback, so it still resolves a dir; the Rust copy resolves
        to no base and skips the draft entirely. Either direction is
        safe (never a relative surprise), and this test pins the
        difference so a future edit cannot silently reunite them.
        """
        from korapy import paths

        old_home = os.environ.pop("HOME", None)
        try:
            resolved = os.path.join(paths.state_dir({}), "tui-drafts", "repo-a_38.md")
            self.assertTrue(
                os.path.isabs(resolved),
                f"python must still resolve without HOME: {resolved}",
            )
            self.assertTrue(resolved.endswith(".md"))
        finally:
            if old_home is not None:
                os.environ["HOME"] = old_home
        text = (ROOT / "tui" / "src" / "drafts.rs").read_text(encoding="utf-8")
        self.assertIn(
            "No HOME means no base",
            text,
            "rust must pin skipping the draft without HOME",
        )


#: The golden timeline's clock: fixed floats keep the builder
#: output byte-stable, so the committed file pins drift.
GOLDEN_NOW = 1700002500.0
GOLDEN = ROOT / "tui" / "tests" / "golden" / "timeline.json"


def golden_bundle():
    """The golden timeline's bundle: in review with two fix rounds.

    Mirrors the builder's own in-review shape (a finished worker,
    an open pull, pending checks), so the golden file carries
    every wire shape the Rust parser must read: done and now and
    promoted next states, per-round sub rows with a count, and an
    approximate pending time.
    """
    base = 1700000000.0
    return {
        "ticket": {
            "repo": "app",
            "tracker_repo": "acme/app",
            "number": 7,
            "title": "Fix the thing",
            "state": "open",
            "created_at": base,
            "updated_at": None,
            "close_reason": None,
        },
        "claim_at": base + 100.0,
        "claim_agent": "worker-1",
        "journal": [
            {
                "event": "start",
                "at": base + 100.0,
                "ticket": "acme/app#7",
                "kind": "start",
                "reason": "started",
            },
            {
                "event": "release",
                "at": base + 500.0,
                "ticket": "acme/app#7",
                "agent": "worker-1",
            },
        ],
        "agents": [
            {
                "agent": "worker-1",
                "role": "worker",
                "started_at": base + 100.0,
                "ended_at": base + 500.0,
                "outcome": "ok",
            },
        ],
        "records": [
            {
                "verdict": "block",
                "at": base + 900.0,
                "reviewer": "reviewer-a",
                "author": "worker-1",
                "findings": [{"severity": "normal"}, {"severity": "normal"}],
            },
            {
                "verdict": "block",
                "at": base + 1200.0,
                "reviewer": "reviewer-b",
                "author": "worker-1",
                "findings": [{"severity": "high"}],
            },
        ],
        "pull": {"number": 12, "state": "open", "opened_at": base + 600.0},
        "checks": {"state": "pending", "pending": 2},
        "resume_max": 3,
        "resume_backoff_s": 600.0,
        "fix_threshold": "normal",
        "ui_required": False,
    }


class TuiTimelineKeyContract(unittest.TestCase):
    """The timeline step id wire word, named once on each side.

    The server builder emits ``key`` (`timeline._step`); the Rust
    model renames its `step` field to ``key`` with a `step` alias
    for old saved copies. A rename on either side without the
    other empties the Log ladder, so this pins both spellings and
    parses a real builder document through the Rust shape. The
    committed golden file (`tui/tests/golden/timeline.json`) is
    that builder output frozen: the Rust suite reads the same
    file through its parser, so the two can never drift apart.
    To re-bless after an intended builder change, rebuild the
    file from `golden_bundle` with the same dump settings below.
    """

    def test_the_builder_emits_key_and_the_model_reads_key(self):
        from korapy import timeline

        self.assertEqual(timeline._step("filed", "done")["key"], "filed")
        self.assertNotIn("step", timeline._step("filed", "done"))
        model = (ROOT / "tui" / "src" / "model.rs").read_text(encoding="utf-8")
        self.assertIn('rename = "key"', model)
        self.assertIn('alias = "step"', model)
        bundle = {
            "ticket": {
                "repo": "repo-a",
                "number": 42,
                "title": "Review the dashboard patch",
                "state": "open",
                "created_at": 1_794_086_336.0,
                "updated_at": 1_794_091_336.0,
                "close_reason": "",
            },
            "claim_at": 1_794_091_336.0,
            "journal": [],
            "agents": [],
            "records": [],
            "pull": None,
            "checks": None,
            "fix_threshold": "normal",
            "ui_required": False,
        }
        doc = timeline.build_timeline(bundle, 1_794_091_436.0)
        self.assertTrue(doc["steps"], "a builder document names steps")
        for row in doc["steps"]:
            with self.subTest(row=row):
                self.assertIn("key", row)
                self.assertNotIn("step", row)
        import json

        raw = json.loads(json.dumps(doc))
        keys = [row["key"] for row in raw["steps"]]
        self.assertEqual(keys, list(timeline.STEPS))

    def test_the_golden_timeline_matches_the_server_builder(self):
        """The committed golden file is the builder's own output.

        The Rust suite reads this same file through its parser, so
        a builder shape change without a re-bless fails here first.
        """
        import json

        from korapy import timeline

        doc = timeline.build_timeline(golden_bundle(), GOLDEN_NOW)
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(json.dumps(doc)), golden)
        for row in golden["steps"]:
            with self.subTest(row=row):
                self.assertIn("key", row)
                self.assertNotIn("step", row)


if __name__ == "__main__":
    unittest.main()
