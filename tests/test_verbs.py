"""The verb manifest: one source for every public verb.

`korapy.verbs` declares every runnable verb path once (its summary,
arguments, flags, read/write access, `--json` support, JSON schema
version and exit codes). The parser, the reference, the help text and
`korapy verbs --json` are checked against it here, so a verb added to
one and not the other fails. Reading the file and building the parsers
touches nothing outside the tree: no subprocess, no network, no state
dir.
"""

import argparse
import inspect
import io
import json
import re
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from korapy import cli, verbs

PUBLIC_CODES = {0, 1, 2, 3, 4, 75}

#: Every verb a coordinator needs as `--json`. The ticket pins
#: this list: `why`, `status`, `doctor`, `drive --plan`, `coord
#: brief`, `coord events`, `quota` and `agents`.
COORDINATOR_JSON = (
    "why",
    "coord status",
    "doctor",
    "drive",
    "coord brief",
    "coord events",
    "quota",
    "agent list",
)


def _subparsers(parser):
    """The name-to-parser map of a parser's subcommands, or {} when none."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices, action.required
    return {}, False


def _help_of(parent, name):
    """The `help=` text one subcommand was registered with."""
    for action in parent._actions:
        if isinstance(action, argparse._SubParsersAction):
            for choice in action._choices_actions:
                if choice.dest == name:
                    return choice.help
    raise AssertionError(f"no help for {name!r}")


def leaf_verbs(parser, prefix=(), inherited=None):
    """Every runnable verb path, independently of the manifest.

    A node is runnable when its effective `func` (its own default,
    else the one inherited from its group, since several groups set
    `func` once on the parent) exists and it either holds no
    subcommands or holds them optionally (`quota`, `drive`,
    `projects` all run with and without their subverb).
    """
    found = {}
    choices, required = _subparsers(parser)
    func = parser.get_default("func") or inherited
    if func is not None and (not choices or not required):
        found[" ".join(prefix)] = parser
    for name, sub in choices.items():
        found.update(leaf_verbs(sub, prefix + (name,), func))
    return found


def parser_help(name):
    """The `help=` chain for one verb path, from the parser `main` runs."""
    parser = cli.build_parser()
    helps = []
    node = parser
    for token in name.split():
        helps.append(_help_of(node, token))
        node = _subparsers(node)[0][token]
    return helps[-1]


def parser_flags(parser):
    """Every explicit option string the parser accepts, sans `-h/--help`."""
    found = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            continue
        for option in action.option_strings:
            if option not in ("-h", "--help"):
                found.add(option)
    return found


def parser_positionals(parser):
    """Every positional dest the parser takes, in order."""
    return [
        action.dest
        for action in parser._actions
        if not action.option_strings and not isinstance(action, argparse._SubParsersAction)
    ]


class ManifestAgreementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = cli.build_parser()
        cls.leaves = leaf_verbs(cls.parser)
        cls.manifest = {entry["name"]: entry for entry in verbs.VERBS}

    def test_every_parser_verb_is_in_the_manifest(self):
        missing = sorted(set(self.leaves) - set(self.manifest))
        self.assertEqual(missing, [])

    def test_every_manifest_verb_is_in_the_parser(self):
        phantoms = sorted(set(self.manifest) - set(self.leaves))
        self.assertEqual(phantoms, [])

    def test_the_summary_matches_the_parser_help(self):
        for name, entry in self.manifest.items():
            with self.subTest(verb=name):
                self.assertEqual(entry["summary"], parser_help(name))

    def test_the_flags_match_the_parser_options(self):
        for name, parser in self.leaves.items():
            with self.subTest(verb=name):
                self.assertEqual(sorted(self.manifest[name]["flags"]), sorted(parser_flags(parser)))

    def test_the_positionals_match_the_parser(self):
        for name, parser in self.leaves.items():
            with self.subTest(verb=name):
                self.assertEqual(list(self.manifest[name]["args"]), parser_positionals(parser))

    def test_json_support_matches_the_parser_flag(self):
        for name, parser in self.leaves.items():
            with self.subTest(verb=name):
                self.assertEqual(
                    self.manifest[name]["supports_json"],
                    "--json" in parser_flags(parser),
                    name,
                )

    def test_access_is_read_or_write(self):
        for name, entry in self.manifest.items():
            with self.subTest(verb=name):
                self.assertIn(entry["access"], ("read", "write"), name)

    def test_the_header_discloses_the_watermark_write_exception(self):
        """`snapshot` and `coord brief` stamp watermarks while reading.

        Both verbs stay labeled `read` while building the host
        snapshot stamps the registry's tree-CPU watermarks, so the
        header must name the exception: a generated adapter may
        auto-run `read` verbs only.
        """
        header = verbs.__doc__ or ""
        self.assertIn("watermark", header)
        for name in ("snapshot", "coord brief"):
            with self.subTest(verb=name):
                self.assertEqual(self.manifest[name]["access"], "read", name)
                self.assertIn(f"``{name}``", header)


class ExitCodeAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = {entry["name"]: entry for entry in verbs.VERBS}

    def test_every_listed_code_is_a_public_code(self):
        for name, entry in self.manifest.items():
            with self.subTest(verb=name):
                self.assertTrue(
                    set(entry["exit_codes"]) <= PUBLIC_CODES,
                    f"{name}: {entry['exit_codes']}",
                )
                self.assertTrue(entry["exit_codes"], name)

    def test_coord_verbs_return_only_their_listed_codes(self):
        """Every `return NAME` in the coord handler resolves inside the manifest.

        The handler branches on `verb` (and, for followups, on the
        subverb), so each branch's returns are checked against that
        verb's own manifest row, not the group's union. Lowercase
        `return code` re-raises a fenced code already checked above.
        """
        from korapy import coordcli

        known = {
            key: value
            for key, value in vars(coordcli).items()
            if isinstance(value, int) and key.isupper()
        }
        assert known, "no exit-code constants in coordcli"
        source = inspect.getsource(coordcli.cmd_coord)
        blocks = re.split(r'^    if verb == "(\w+)":', source, flags=re.M)
        assert len(blocks) > 1, "no per-verb branches in cmd_coord"
        bodies = {}
        for verb, body in zip(blocks[1::2], blocks[2::2]):
            if verb == "followup":
                subs = re.split(r'followup_verb == "(\w+)"', body)
                for sub, subbody in zip(subs[1::2], subs[2::2]):
                    bodies[f"coord followup {sub}"] = subbody
            else:
                bodies[f"coord {verb}"] = body
        preamble = blocks[0]
        for name, body in bodies.items():
            with self.subTest(verb=name):
                self.assertIn(name, self.manifest, f"{name} missing from manifest")
                allowed = set(self.manifest[name]["exit_codes"])
                for match in re.finditer(r"return\s+([A-Z_][A-Z0-9_]*|\d+)", body):
                    token = match.group(1)
                    code = int(token) if token[0].isdigit() else known[token]
                    self.assertIn(code, allowed, f"{name} returns {code} ({token})")
                head, sep, _ = body.partition("_fenced")
                if name in ("coord followup add", "coord followup done"):
                    # No fence call in their split text, but both run
                    # through the branch's shared fence above their
                    # split point; only `list` returns before it.
                    self.assertIn(
                        known["RACE"],
                        allowed,
                        f"{name} replays the fence verdict but lists no race code",
                    )
                elif name == "coord followup list":
                    self.assertTrue(sep, "the shared fence moved out of reach")
                    self.assertIn(
                        "return",
                        head,
                        "list must keep returning before the shared fence",
                    )
                elif sep and "return" not in head:
                    self.assertIn(
                        known["RACE"],
                        allowed,
                        f"{name} replays the fence verdict but lists no race code",
                    )
        with self.subTest(verb="coord preamble"):
            for match in re.finditer(r"return\s+([A-Z_][A-Z0-9_]*|\d+)", preamble):
                token = match.group(1)
                code = int(token) if token[0].isdigit() else known[token]
                for name in bodies:
                    self.assertIn(
                        code,
                        self.manifest[name]["exit_codes"],
                        f"preamble returns {code} ({token}) for {name}",
                    )

    def test_verbs_lists_its_own_codes(self):
        self.assertIn("verbs", self.manifest)
        self.assertEqual(sorted(self.manifest["verbs"]["exit_codes"]), [0, 4])

    def test_replays_inner_marks_the_open_code_sets(self):
        """Only `heavy run` and `lane run` return a code outside listed ones.

        Each row replays its inner command's exit code, so its code
        set is open: a generated adapter must not treat the listed
        codes as exhaustive there. Every other row is a closed set,
        checked by the module scan below.
        """
        for name, entry in self.manifest.items():
            with self.subTest(verb=name):
                self.assertIsInstance(entry["replays_inner"], bool, name)
        marked = sorted(name for name, entry in self.manifest.items() if entry["replays_inner"])
        self.assertEqual(marked, ["heavy run", "lane run"])


class ModuleExitCodeScanTest(unittest.TestCase):
    """Every code an implementation returns is in its verbs' manifest rows.

    Each module's source is scanned for `return` statements naming an
    int-valued UPPER constant (or a code literal, or a dotted
    `module.CONSTANT`): the codes found must sit inside the union of
    the manifest rows for that module's verbs. The manifest may list
    more (a verb that never returns 2 in practice still documents
    the group's contract), but never less than the code returns.
    Dynamic replays (`return code`, `return err.exit_code`,
    `return result.exit_code`) are invisible to this scan; the
    coord per-verb test and the runtime spot checks cover those
    paths instead. A row with `replays_inner` (`heavy run`, `lane
    run`) declares its code set open: the spot tests pin that the
    replayed code can sit outside the listed ones.

    Coverage is at group-union granularity: where one module serves
    several verbs with different contracts (quota, drive, hub), a verb
    returning a sibling verb's code would still pass here. That is the
    accepted approximation: per-verb precision for those paths rests
    on the coord per-verb test above and the runtime spot checks
    (`quota mark`/`unmark` return only OK and NOTHING).
    """

    #: Each group scans whole modules, or single handler functions
    #: where one module serves several verbs with different contracts
    #: (`cli` hosts seven verbs; `launchcli` four).
    GROUPS = {
        "agent": (("agentcli", None),),
        "answer": (("answercli", None),),
        "board": (("boardcli", None),),
        "budget": (("cli", "cmd_budget"),),
        "config": (("cli", "cmd_config"),),
        "coord": (("coordcli", None),),
        "decision": (("decisioncli", None),),
        "deps": (("cli", "cmd_deps"),),
        "disk": (("diskcli", None),),
        "doctor": (("doctor", None),),
        "drive": (("drivehub", None), ("drive", None)),
        "freeze": (("freezecli", None),),
        "gc": (("gccli", None),),
        "gh-calls": (("github.ghcli", None),),
        "github": (("githubcli", None),),
        "heavy": (("heavycli", None), ("heavy", None)),
        "hub": (("hubcli", None), ("hub", None)),
        "init": (("init", None),),
        "uninit": (("init", None),),
        "lane": (("lanecli", None),),
        "launch": (("launchcli", "cmd_launch"),),
        "resume": (("launchcli", "cmd_resume"),),
        "stop": (("launchcli", "cmd_stop"),),
        "tail": (("launchcli", "cmd_tail"),),
        "leakcheck": (("leakcli", None),),
        "merge": (("mergecli", None), ("merge", None)),
        "mirror": (("mirrorcli", None),),
        "new": (("new", None),),
        "paths": (("cli", "cmd_paths"),),
        "profile": (("profilecli", None),),
        "projects": (("cli", "cmd_projects"), ("cli", "cmd_projects_share")),
        "prompts": (("promptscli", None),),
        "prose": (("cli", "cmd_prose"),),
        "push": (("cli", "cmd_push"), ("push", "verified_push")),
        "quota": (("quotacli", None),),
        "repo": (("repocli", None),),
        "review": (("reviewcli", None),),
        "serve": (("serve", None),),
        "snapshot": (("snapshot", None),),
        "sync": (("syncli", None),),
        "takeoff": (("takeoffcli", None), ("takeoff", None)),
        "verbs": (("verbs", None),),
        "why": (("why", None),),
    }

    RETURN_RE = re.compile(r"return\s+((?:[A-Za-z_][\w]*\.)?[A-Z_][A-Z0-9_]*|\d+)")

    @classmethod
    def setUpClass(cls):
        import importlib

        cls.manifest = {entry["name"]: entry for entry in verbs.VERBS}
        cls.modules = {}
        for group, targets in cls.GROUPS.items():
            resolved = []
            for name, func in targets:
                module = importlib.import_module(f"korapy.{name}")
                resolved.append((module, func))
            cls.modules[group] = resolved

    def scanned_codes(self, group):
        """Every public code the group's handlers literally return."""
        import importlib

        found = set()
        for module, func in self.modules[group]:
            namespace = vars(module)
            if func is None:
                source = inspect.getsource(module)
            else:
                source = inspect.getsource(getattr(module, func))
            for match in self.RETURN_RE.finditer(source):
                token = match.group(1)
                if token[0].isdigit():
                    code = int(token)
                    if code in PUBLIC_CODES:
                        found.add(code)
                    continue
                if "." in token:
                    base, _, attr = token.partition(".")
                    try:
                        target = importlib.import_module(f"korapy.{base}")
                    except ImportError:
                        continue
                    value = getattr(target, attr, None)
                else:
                    value = namespace.get(token)
                if isinstance(value, int) and not isinstance(value, bool):
                    if value in PUBLIC_CODES:
                        found.add(value)
        return found

    def test_every_group_covers_its_groups(self):
        for group in sorted(self.modules):
            with self.subTest(group=group):
                names = [name for name in self.manifest if name.split(" ")[0] == group]
                self.assertTrue(names, f"no manifest verbs for {group}")
                allowed = set()
                for name in names:
                    allowed.update(self.manifest[name]["exit_codes"])
                missing = self.scanned_codes(group) - allowed
                self.assertEqual(missing, set(), f"{group} returns {missing}")


class JsonAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = {entry["name"]: entry for entry in verbs.VERBS}

    def test_every_json_verb_declares_a_schema_version(self):
        for name, entry in self.manifest.items():
            with self.subTest(verb=name):
                if entry["supports_json"]:
                    self.assertIsNotNone(
                        entry["json_schema"], f"{name} supports --json with no version"
                    )
                else:
                    self.assertIsNone(entry["json_schema"], name)

    def test_coord_brief_prints_schema_two(self):
        """`coord brief` prints schema 2: nullable fleet counts and human PRs."""
        self.assertEqual(self.manifest["coord brief"]["json_schema"], 2)

    def test_the_header_names_every_nontrivial_schema_version(self):
        """The header lists each verb whose shape version is not 1.

        The header summarizes the ``json_schema`` landscape, so a
        shape bump that moves a verb off 1 without updating the
        header leaves a reader mistyping that verb's shape.
        """
        header = verbs.__doc__ or ""
        for name, entry in self.manifest.items():
            version = entry["json_schema"]
            if entry["supports_json"] and version not in (None, 1):
                with self.subTest(verb=name):
                    self.assertIn(f"{name} {version}", header)

    def test_the_coordinator_reads_all_support_json(self):
        for name in COORDINATOR_JSON:
            with self.subTest(verb=name):
                self.assertIn(name, self.manifest)
                self.assertTrue(self.manifest[name]["supports_json"], name)
                self.assertIsNotNone(self.manifest[name]["json_schema"], name)

    def test_every_read_verb_supports_json_or_states_why(self):
        """Every read verb offers `--json` or names its reason in the manifest.

        `no_json_reason` is the machine-readable form of the ticket's
        "verbs that cannot say so": a coordinator or a generated adapter
        tells a read verb that never will have `--json` (a stated reason)
        from one that simply lacks it (neither the flag nor a reason).
        """
        for name, entry in self.manifest.items():
            with self.subTest(verb=name):
                reason = entry["no_json_reason"]
                if entry["supports_json"]:
                    self.assertIsNone(reason, name)
                elif entry["access"] == "read":
                    self.assertIsInstance(reason, str, name)
                    if isinstance(reason, str):
                        self.assertTrue(reason.strip(), name)
                elif reason is not None:
                    # A write verb without `--json` (`board sweep`,
                    # whose plan prints as text): the reason is
                    # optional, but never blank.
                    self.assertIsInstance(reason, str, name)
                    self.assertTrue(reason.strip(), name)

    def test_stamped_shapes_match_their_code_version(self):
        """Where the document stamps `schema_version`, the manifest agrees."""
        from korapy import coordevents, doctor, heavy, leakcli, merge, snapshot, takeoff

        stamped = {
            "snapshot": snapshot.SCHEMA_VERSION,
            "doctor": doctor.SCHEMA_VERSION,
            "takeoff": takeoff.SCHEMA_VERSION,
            "merge": merge.SCHEMA_VERSION,
            "coord events": coordevents.SCHEMA_VERSION,
            "heavy run": heavy.SCHEMA_VERSION,
            "heavy status": heavy.SCHEMA_VERSION,
            "leakcheck": leakcli.SCHEMA_VERSION,
        }
        for name, version in stamped.items():
            with self.subTest(verb=name):
                self.assertEqual(self.manifest[name]["json_schema"], version, name)

    def test_verbs_json_prints_one_pure_document(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = verbs.cmd_verbs(argparse.Namespace(json=True))
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["schema_version"], verbs.SCHEMA_VERSION)
        self.assertEqual(len(doc["verbs"]), len(verbs.VERBS))

    def test_drive_json_without_plan_stays_off_stdout(self):
        from korapy import drivehub

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = drivehub.cmd_drive(argparse.Namespace(json=True, plan=False))
        self.assertEqual(code, 4)
        self.assertIn(4, self.manifest["drive"]["exit_codes"])
        self.assertEqual(out.getvalue(), "")
        self.assertTrue(err.getvalue().strip(), "usage errors go to stderr")

    def test_why_json_usage_errors_stay_off_stdout(self):
        from korapy import why

        parser = cli.build_parser()
        args = parser.parse_args(["why", "", "0", "--json"])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with mock.patch.dict("os.environ", {}, clear=False):
                code = args.func(args)
        self.assertEqual(code, 4)
        self.assertIn(4, self.manifest["why"]["exit_codes"])
        self.assertEqual(out.getvalue(), "")
        self.assertTrue(err.getvalue().strip(), "usage errors go to stderr")


class CoordinatorPromptManifestTest(unittest.TestCase):
    COMMAND_RE = re.compile(r"`(korapy(?=\s)[^`]*)`")

    def verb_path(self, command):
        """The verb path of one prompt command: subcommands only.

        Flags (and the values they take) and UPPER placeholders are
        skipped; anything else must descend the subcommands, exactly
        like the skill conformance test.
        """
        parser = cli.build_parser()
        path = []
        tokens = command.replace("[", " ").replace("]", " ").split()
        index = 1
        while index < len(tokens):
            token = tokens[index]
            if token.startswith("--"):
                name = token.partition("=")[0]
                options = {}
                for action in parser._actions:
                    for option in action.option_strings:
                        options[option] = action
                if name not in options:
                    return None
                index += 1
                if "=" not in token and options[name].nargs != 0:
                    index += 1
                continue
            choices, _ = _subparsers(parser)
            if token in choices:
                parser = choices[token]
                path.append(token)
            elif token.isupper():
                pass
            else:
                positionals = set()
                for action in parser._actions:
                    if action.option_strings:
                        continue
                    if isinstance(action.choices, (list, tuple, set)):
                        positionals.update(str(choice) for choice in action.choices)
                if token not in positionals:
                    return None
            index += 1
        return " ".join(path) if path else None

    def test_the_prompt_states_the_role_rules(self):
        from korapy import prompts

        text = prompts._builtin_text("coordinator")
        for snippet in (
            "{overlay}",
            "{project_agents_md}",
            "20 minutes",
            "Read-only twins",
            "decide alone",
            "needs a maintainer",
            "needs-decision",
            "never poll",
            "Handoff",
            "korapy launch --role coordinator",
        ):
            with self.subTest(snippet=snippet):
                self.assertIn(snippet, text)

    def test_every_prompt_verb_exists_in_the_manifest(self):
        from korapy import prompts

        names = {entry["name"] for entry in verbs.VERBS}
        text = prompts._builtin_text("coordinator")
        commands = self.COMMAND_RE.findall(text)
        self.assertTrue(commands, "the coordinator prompt names no korapy commands")
        for command in commands:
            with self.subTest(command=command):
                path = self.verb_path(command)
                self.assertIsNotNone(path, f"{command}: not a verb path")
                assert path is not None
                self.assertIn(path, names, f"{command}: missing from the manifest")


if __name__ == "__main__":
    unittest.main()
