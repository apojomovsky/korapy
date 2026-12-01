"""Paced accounting for agent `gh` calls: costs, the call log and its summary.

Agents that call `gh` directly bypass the shared GraphQL pacer in
`korapy.github.gh`, and their bursts trip GitHub's secondary limits for
every process on the host. The shim (`korapy.github.gh_shim`) is the `gh`
that agent units find first on PATH. For each call it takes points from
the shared bucket, starts the shared cooldown on a rate-limit answer, and
appends one redacted line to the call log. `korapy gh-calls` summarizes
that log.

The log keeps the first argv word and, when it looks like a plain word,
the second. Anything else in the second slot (a URL, a query string, a
clone address with credentials) is logged as `<arg>`, so tokens and
`--body` content never reach the disk. GraphQL calls also carry one shape
token: the root selection names only, never query text or variables.

Past ROTATE_BYTES the log moves to `<path>.1`, replacing the previous copy.
Writers do not lock the rotation, so under concurrent writers a rotation
can race and drop at most one generation of log lines. Nothing leaks into
the wrong file, and the pacer state is never touched by rotation.

`KORAPY_GH_PACED=1` (gh.PACED_MARKER) is an accounting hint, not an
authorization. Korapy's own paced runner sets it on its children, which
already paid the bucket, so the shim neither charges nor cools down for
them. An agent that sets it by hand only skips its own accounting; the
role deny list below ignores the marker either way. Forging it never
reaches a refused verb, but it does underpay the forger's bucket share
(the call is still logged, flagged paced, under the forger's caller
id). A separate uid with its own login is the real boundary for that
too and needs its own design.

The deny list exempts korapy's own verbs by parentage, which the caller
cannot choose: the shim's parent process id is assigned by the kernel,
so a direct `gh pr merge` from an agent shell (parent `sh`, `bash`,
...) is refused even with the marker set, while korapy's own runner
(parent a python running korapy) passes through. Only a direct child
of korapy is exempt; anything nested deeper (a gh extension, a git
credential helper) is checked on its own merits, the way the helper's
`get` passes and its `store` does not. Spoofing a korapy parent takes
a python program file whose own name holds korapy, not one export and
not a directory of that name; that deliberate-evasion residual, like
the marker, alias and role-file ones, waits on the separate uid.

Besides pacing, the shim enforces a per-role deny list. The agent's role
comes from the session's role file (`launch.ROLE_FILE`), found through the
session dir the launch exports (`launch.SESSION_VAR`). An operator shell
has neither a session pointer nor an agent id, so it behaves as today;
a process with an agent id but no readable session reads as the worker
role, so unsetting the pointer never escapes the list. The session dir
is same-uid writable, so a reviewer can still rewrite its own role file
and read as worker; only the separate uid (the real boundary above)
closes that. Every refusal names the korapy verb to use, or the
operator when no verb performs it.

Alias expansion happens inside the real `gh` after the shim approves the
call, so a bare alias name reads as an unknown first word and passes,
and a pre-existing alias can run a denied verb under that name. Units
share the home directory, so an alias written earlier (by any role, or
by the operator) persists for later calls. The shim refuses `alias`
writes that would install new ones, but it cannot see through names it
never resolves; the separate home directory is part of the uid boundary
above.

Flags never hide the dispatched command: the deny list matches the
command words (`gh pr --repo o/r merge` reads as `pr merge`), skipping
`--flag value`, `--flag=value` and short flags the way `gh` itself
skips them when it finds the subcommand. Anything `gh` would reject as
an unknown flag stays a pass here and fails closed inside `gh`. Help
for a refused verb is refused too and points at the korapy verb; help
for anything allowed still prints.

The stderr scan runs on every exit code, so a stderr warning that mentions a
rate limit can still start a cooldown. That false positive is accepted.
"""

import json
import os
import re
import shlex
import sys
import time

from korapy import paths
from korapy.github import gh
from korapy.reviewcli import AGENT_ID_ENV

LOG_NAME = "gh-calls.jsonl"
ROTATE_BYTES = 5 * 1024 * 1024

SHIM_NAME = "gh"
SHIM_DIR_NAME = "dispatch"
#: Names the directory the shim executable sits in. The shim skips that
#: directory when it searches PATH for the real `gh`, so it never runs itself.
SHIM_DIR_ENV = "KORAPY_GH_SHIM_DIR"
#: Nesting depth the shim stamps into its child's environment. A gh that calls
#: gh again (an alias or extension) runs one level deeper; a shim that starts
#: at MAX_DEPTH or deeper refuses, so runaway nesting stops.
DEPTH_ENV = "KORAPY_GH_SHIM_DEPTH"
MAX_DEPTH = 3
#: The state dir the wrapper exports, so every agent shares one bucket and log.
STATE_ENV = "KORAPY_STATE"
#: A line the wrapper always contains. PATH candidates carrying it are wrappers
#: of this shim and are skipped, so two shim directories cannot loop.
WRAPPER_MARKER = "# korapy-gh-shim"
#: Seconds the real gh may run before the shim stops it. Agents run long
#: commands such as `pr checks --watch` and `gh run watch`, so this is generous.
TIMEOUT_S = 3600.0
#: Exit code when the shim stops a timed-out gh (the timeout(1) convention).
TIMED_OUT_EXIT = 124
#: Bytes of stdout and stderr kept (the last ones) for the rate-limit check.
TAIL_BYTES = 64 * 1024

#: Environment entry naming the agent's session dir, exported by the launch.
#: `launch.SESSION_VAR` is the writer; this module only reads. The copies
#: agree by test. An operator shell has none and no agent id; a process
#: with an agent id but no session reads as the worker role.
SESSION_ENV = "KORAPY_SESSION"
#: The session file holding the launch's prompt role. `launch.ROLE_FILE`
#: is the writer; this module only reads. The copies agree by test.
ROLE_FILE = "role"
#: Every prompt role the shim knows (`prompts.ROLES` by test).
AGENT_ROLES = ("worker", "reviewer", "triage", "research")
#: The role limited to commenting and reviewing (`prompts.ROLES` by test).
REVIEWER_ROLE = "reviewer"
#: The role a session without a readable known role runs as
#: (`prompts.DEFAULT_ROLE` by test).
DEFAULT_ROLE = "worker"
#: Exit code of a refused call: a usage error, like the depth refusal.
REFUSED_EXIT = 4

#: Labels the loop manages and agents never change: the hold labels
#: (`policies.HOLD_LABELS`: hold, needs-decision, needs-hardware,
#: needs-triage) and the eligibility label (`board.ready`, empty by
#: default so every issue is eligible unless a project sets one).
#: The copies agree by test.
PROTECTED_LABELS = frozenset({"hold", "needs-decision", "needs-hardware", "needs-triage", "ready"})
_PROTECTED_FOLDED = frozenset(name.casefold() for name in PROTECTED_LABELS)

#: `repo` subcommands agents never run: destructive repository changes,
#: plus creating one, reversing an archive, syncing a checkout with its
#: remote, and any deploy-key or autolink write (their reads stay open).
_REPO_DENIED = frozenset(
    {"delete", "archive", "rename", "transfer", "edit", "create", "unarchive", "sync"}
)

#: (`first`, `second`) shapes that mutate despite costing as reads, denied
#: for reviewers on top of the shared list. The pacing heuristic costs them
#: as reads (checking out, branching, cloning, copying label
#: definitions, downloading artifacts), but none is commenting or
#: reviewing. `auth` beyond `status` lives in the shared list instead,
#: so every agent role keeps `status` only.
_REVIEWER_DENIED = frozenset(
    {
        ("pr", "checkout"),
        ("issue", "develop"),
        ("label", "clone"),
        ("repo", "clone"),
        ("gist", "clone"),
        ("release", "download"),
        ("run", "download"),
    }
)

#: Non-GET `gh api` endpoint shapes agents may still write, as
#: `(method, path-substring)` pairs matched case-sensitively. Empty: agent
#: api writes go through korapy verbs, which are exempt through the paced
#: marker, so no direct write is allowlisted today.
ALLOWED_API_WRITES: tuple = ()

#: `gh` entry points that never reach the API, so the shim logs them but
#: charges nothing (auth status reads the local keyring, config/alias are
#: local files, completion/help print text).
_LOCAL_SECOND = {
    "auth": {"status"},
    "config": set(),
    "alias": set(),
    "extension": {"list"},
}
_LOCAL_FIRST = {"completion", "help", "--help", "-h", "--version", "-V"}

#: Flags that never take a value, so a following token stays a command
#: word. Every other `-...` token mirrors cobra's `Find`: `gh` skips the
#: flag and, without an `=`, the next token too, assuming a value. Only
#: these booleans drop alone; anything unknown drops its neighbour exactly
#: like `gh` does, so the command words below are the ones `gh` dispatches.
#: Help for a refused verb is refused too: it points at the korapy verb.
_HELP_FLAGS = frozenset({"-h", "--help"})


def _command_words(argv):
    """Command tokens of argv with flag words removed.

    Drops `--flag value`, `--flag=value` and short flags (an attached
    short form like `-XPOST` drops whole; any other short flag drops its
    neighbour, the way `gh` assumes a value). A bare `--` ends flag
    parsing and keeps the rest verbatim, as `gh` does. The first two
    command words are the group and subcommand `gh` dispatches, so the
    deny list matches them instead of the raw positions: `gh pr --repo
    o/r merge` reads as `pr merge`, and a flag value can never smuggle
    a denied word past the match.
    """
    words = [str(word) for word in (argv or [])]
    out = []
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            out.append(word)
            out.extend(words[index + 1 :])
            break
        if len(word) > 1 and word.startswith("-"):
            if "=" in word or (len(word) > 2 and word[1] != "-"):
                index += 1
                continue
            if word in _HELP_FLAGS:
                index += 1
                continue
            index += 2
            continue
        out.append(word)
        index += 1
    return out


def _api_words(words, cmd):
    """The argv `api` analysis reads, or None when this is no `api` call.

    Plain `gh api ...` reads as-is. A leading `-R`/`--repo` pair (the
    value flag `gh` accepts at root) is stripped, so `gh --repo o/r api
    ...` reads from the `api` word on. Anything else before `api` is a
    shape `gh` itself rejects, so there is no analysis for it.
    """
    if not cmd or cmd[0] != "api":
        return None
    if words and words[0] == "api":
        return list(words)
    rest = list(words or [])
    while len(rest) > 1 and rest[0] in ("-R", "--repo"):
        del rest[:2]
    while rest and rest[0].startswith("--repo="):
        del rest[:1]
    if rest and rest[0] == "api":
        return rest
    return None


#: Subcommand words that mutate state, charged at the write cost. A
#: heuristic, not a rule: a missed word undercharges one call, and the
#: bucket is conservative enough to absorb it.
_WRITE_WORDS = frozenset(
    {
        "add",
        "cancel",
        "close",
        "comment",
        "create",
        "delete",
        "disable",
        "edit",
        "enable",
        "fork",
        "install",
        "lock",
        "merge",
        "pin",
        "remove",
        "reopen",
        "rerun",
        "resolve",
        "review",
        "run",
        "set",
        "sync",
        "transfer",
        "unlock",
        "unpin",
        "upload",
        "item-add",
        "item-edit",
        "item-delete",
        "item-archive",
        "ready",
        "update-branch",
    }
)

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_SINCE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdSMHD])?\s*$")
_SINCE_MULTIPLIER = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def log_path(directory=None):
    """The call log, `<state>/gh-calls.jsonl`; `directory` overrides the state dir."""
    base = paths.state_dir() if directory is None else directory
    return os.path.join(base, LOG_NAME)


def shim_dir(state=None):
    """Where the shim executable is installed: `<state>/dispatch` by default."""
    base = paths.state_dir() if state is None else state
    return os.path.join(base, SHIM_DIR_NAME)


def install_shim(directory=None, state=None):
    """Write the `gh` wrapper into `directory` (default `shim_dir()`); return its path.

    The wrapper names its own directory in SHIM_DIR_ENV, so the shim can skip
    it on PATH, exports KORAPY_STATE as the state dir at install time (`state`,
    default `paths.state_dir()`), and runs the interpreter that installed
    korapy. The export wins over whatever the agent's environment says, so
    every unit shares one bucket and one log. It is not put on any agent's
    PATH here.
    """
    target_dir = shim_dir() if directory is None else directory
    state_dir = paths.state_dir() if state is None else state
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, SHIM_NAME)
    body = (
        "#!/bin/sh\n"
        f"{WRAPPER_MARKER}\n"
        f"{STATE_ENV}={shlex.quote(os.path.realpath(state_dir))} "
        f"{SHIM_DIR_ENV}={shlex.quote(os.path.realpath(target_dir))} "
        f'exec {shlex.quote(sys.executable)} -P -m korapy.github.gh_shim "$@"\n'
    )
    paths.atomic_write_text(target, body)
    os.chmod(target, 0o755)
    return target


def caller_name(env=None):
    """Who made the call: the agent id from KORAPY_AGENT_ID, else "unknown"."""
    env = os.environ if env is None else env
    return (env.get(AGENT_ID_ENV) or "").strip() or "unknown"


def paced_marker_set(env=None):
    """Whether this call already went through the shared bucket.

    `gh.run(paced=True)` sets the marker on its children, which already
    charged the bucket and cooled it down on errors. An accounting hint
    only: the deny list never consults it.
    """
    env = os.environ if env is None else env
    return env.get(gh.PACED_MARKER) == "1"


def is_korapy_parent(exe_name, cmdline):
    """Whether a parent identity is korapy's own runner (pure).

    `exe_name` is the parent executable's basename, `cmdline` its argv
    words. Korapy always runs under a CPython interpreter whose program
    names korapy: the installed `korapy` script or `python -m korapy`.
    A shebang (or an explicit `python script`) puts the interpreter in
    argv[0] and the script in argv[1], so the program word is argv[0],
    or argv[1] when argv[0] is the interpreter itself. A shell, `gh`,
    `git` or anything else is not, and neither is a script that merely
    lives under a directory named korapy. A same-uid process can still
    fake this with a program file whose own name holds korapy (or
    `exec -a`), so this proves parentage only against the confused
    deputy, never against deliberate evasion.
    """
    if not (exe_name or "").startswith("python"):
        return False
    words = list(cmdline or [])
    if not words:
        return False
    if "korapy" in os.path.basename(words[0]):
        return True
    if not os.path.basename(words[0]).startswith("python") or len(words) < 2:
        return False
    if words[1] == "-m" or (words[1].startswith("-") and len(words) > 3 and words[2] == "-m"):
        rest = words[2:] if words[1] == "-m" else words[3:]
        return bool(rest) and rest[0] == "korapy"
    return "korapy" in os.path.basename(words[1])


def _read_parent_identity():
    """(Parent exe basename, parent argv words), from `/proc`.

    Raises OSError when the parent cannot be read (no procfs, a
    reaped parent, ...); the caller fails closed. Linux-only, like the
    rest of korapy.
    """
    with open("/proc/self/stat", encoding="utf-8") as handle:
        stat = handle.read()
    # The comm field (2) may hold spaces or parens, so split past its
    # closing paren: state is next, then the parent pid.
    rest = stat.rsplit(")", 1)[1].split()
    ppid = rest[1]
    exe = os.path.basename(os.readlink(f"/proc/{ppid}/exe"))
    with open(f"/proc/{ppid}/cmdline", "rb") as handle:
        raw = handle.read().split(b"\0")
    words = [word.decode("utf-8", "replace") for word in raw if word]
    return exe, words


def korapy_parent():
    """Whether this shim was spawned by korapy's own runner.

    The parent pid is assigned by the kernel, so a direct agent call
    can never carry a korapy parent no matter what it exports. False
    on any read failure.
    """
    try:
        exe, words = _read_parent_identity()
    except OSError:
        return False
    return is_korapy_parent(exe, words)


#: A second word that is a plain name (`list`, `create`). Anything else, such as
#: `repos/o/r`, a URL with a query string or credentials, is logged as <arg>.
_PLAIN_WORD = re.compile(r"[A-Za-z][\w-]*")


def short_argv(argv):
    """The first argv word verbatim, and the second only when it is a plain word."""
    words = [str(word) for word in list(argv or [])[:2]]
    if len(words) > 1 and not _PLAIN_WORD.fullmatch(words[1]):
        words[1] = "<arg>"
    return words


def resource_for(argv):
    """Shared-bucket resource a `gh` call spends: `"graphql"` or `"core"`.

    Next to `cost_for`: a GraphQL call spends the GraphQL sub-balance,
    anything else the REST one, so a REST burst never drains GraphQL
    headroom. Local-only calls also read as `"core"`; they cost nothing,
    so the resource never reaches the bucket.
    """
    words = [str(word) for word in (argv or [])]
    if _is_graphql(words):
        return "graphql"
    return "core"


def cost_for(argv):
    """Shared-bucket cost of a `gh` call, or None when it never hits the API.

    Mirrors the `paced_run`/`graphql` split: GraphQL 3 (5 for a mutation),
    REST 1 a read and 5 a mutative call. When the cost cannot be known (a
    GraphQL query read from a file or stdin) the higher cost applies.
    """
    words = [str(word) for word in (argv or [])]
    if not words:
        return None
    cmd = _command_words(words)
    if not cmd:
        return None
    first = cmd[0]
    if first in _LOCAL_FIRST:
        return None
    rest = cmd[1:]
    if first in _LOCAL_SECOND and _is_local(first, rest):
        # `auth status`, every `config`/`alias` read, `extension list`:
        # local files, never the API. Other subcommands (`auth login`,
        # `extension install`) fall through to normal costing below.
        return None
    if first == "api":
        api = _api_words(words, cmd)
        if api is None:
            # Flags `gh` itself rejects before `api`: never a cheap read.
            return gh.REST_WRITE_COST
        return _api_cost(api)
    if rest and rest[0] in _WRITE_WORDS:
        return gh.REST_WRITE_COST
    return gh.REST_READ_COST


def _api_cost(words):
    """Cost of a `gh api` call: GraphQL by its query, REST by its method."""
    rest = words[1:]
    if _is_graphql(words):
        query = _query_text(words)
        if query is None or query.lstrip().startswith("@"):
            # Query from a file or stdin: unknown, so assume the mutation cost.
            return gh.GRAPHQL_MUTATION_COST
        if re.search(r"\bmutation\b", " ".join(words)):
            return gh.GRAPHQL_MUTATION_COST
        return gh.GRAPHQL_CALL_COST
    method = _api_method(rest)
    if method is None:
        # gh sends a request with fields as POST, so fields make a write.
        return gh.REST_WRITE_COST if _has_body_flag(rest) else gh.REST_READ_COST
    if method == "GET":
        return gh.REST_READ_COST
    return gh.REST_WRITE_COST if method in _MUTATING_METHODS else gh.REST_READ_COST


def _api_method(rest):
    """The explicit HTTP method upper-cased (`-X POST`, `--method=post`, `-XPOST`), or None."""
    for index, word in enumerate(rest):
        if word in ("-X", "--method") and index + 1 < len(rest):
            return rest[index + 1].upper()
        if word.startswith("--method="):
            return word[len("--method=") :].upper()
        if word.startswith("-X") and len(word) > 2:
            return word[2:].upper()
    return None


#: Flags that send a request body or fields, so the call is a write unless
#: the method is explicitly GET. Attached forms (`-fkey=v`, `--field=k=v`)
#: are matched by prefix.
_BODY_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")


def _has_body_flag(rest):
    for word in rest:
        if word in _BODY_FLAGS:
            return True
        if any(word.startswith(flag + "=") for flag in _BODY_FLAGS if flag.startswith("--")):
            return True
        if word[:2] in ("-f", "-F") and len(word) > 2:
            return True
    return False


def _is_graphql(words):
    """Whether argv is a GraphQL call through `gh api`."""
    return (
        len(words) > 1 and words[0] == "api" and (words[1] == "graphql" or "graphql" in words[1:])
    )


#: Flags whose following (or `=`-attached) value can carry the GraphQL
#: query text (`-f query=...` in `gh.graphql`, `--raw-field`/`--field`
#: for hand-rolled agent calls).
_QUERY_FLAGS = ("-f", "-F", "--raw-field", "--field")

#: Longest shape token kept in the log; our shapes sit far below it.
_SHAPE_MAX_LEN = 80

#: GraphQL keywords that are never shape names.
_SKIP_WORDS = frozenset({"query", "mutation", "subscription", "fragment", "on"})


def _query_text(argv):
    """The GraphQL query text in argv, or None when no `query=` is set."""
    words = [str(word) for word in (argv or [])]
    for index, word in enumerate(words):
        if word in _QUERY_FLAGS:
            if index + 1 >= len(words):
                return None
            candidate = words[index + 1]
        else:
            candidate = None
            for flag in _QUERY_FLAGS:
                if word.startswith(flag + "="):
                    candidate = word[len(flag) + 1 :]
                    break
                if flag in ("-f", "-F") and word.startswith(flag) and (len(word) > len(flag)):
                    candidate = word[len(flag) :].lstrip("=")
                    break
            if candidate is None:
                continue
        if candidate.startswith("query="):
            return candidate[len("query=") :]
    return None


def _stripped(query):
    """Query text without strings or `#` comments (brace traps removed)."""
    chars = []
    i, end = 0, len(query)
    while i < end:
        ch = query[i]
        if ch == "#":
            while i < end and query[i] != "\n":
                i += 1
            continue
        if ch in "\"'":
            i += 1
            while i < end and query[i] != ch:
                if query[i] == "\\":
                    i += 1
                i += 1
            i += 1
            continue
        chars.append(ch)
        i += 1
    return "".join(chars)


def _preceded_by_spread(text, index):
    """Whether only whitespace and `...` sit right before index."""
    j = index - 1
    while j >= 0 and text[j] in " \t\r\n":
        j -= 1
    return text[max(0, j - 2) : j + 1] == "..."


def _is_mutation(query):
    """Whether GraphQL text opens with the `mutation` keyword.

    The word rule is shared with `shape_for`: `mutationx` is not a
    mutation, only the keyword followed by a non-name character.
    """
    head = _stripped(query).lstrip()
    return head.startswith("mutation") and (
        len(head) == len("mutation")
        or not (head[len("mutation")].isalnum() or head[len("mutation")] == "_")
    )


def _root_fields(query):
    """Sorted root selection names of one GraphQL operation.

    Strings and `#` comments are stripped first so braces inside them
    never count; arguments, directives and `$variables` never sit at
    depth 1 outside parentheses, so only real selections survive. []
    means the text was unreadable.
    """
    text = _stripped(query)
    start = text.find("{")
    if start < 0:
        return []
    names = set()
    depth = 0
    parens = 0
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
            i += 1
        elif ch == "}":
            depth -= 1
            if depth <= 0:
                break
            i += 1
        elif ch == "(":
            parens += 1
            i += 1
        elif ch == ")":
            parens = max(0, parens - 1)
            i += 1
        elif ch == "@":
            i += 1
            while i < len(text) and (text[i].isalnum() or text[i] in "_-"):
                i += 1
        elif ch.isalpha() or ch == "_":
            j = i
            while j < len(text) and (text[j].isalnum() or text[j] == "_"):
                j += 1
            word = text[i:j]
            if depth == 1 and parens == 0 and word not in _SKIP_WORDS:
                after = j
                while after < len(text) and text[after] in " \t\r\n":
                    after += 1
                if after < len(text) and text[after] == ":":
                    pass  # alias: caller-chosen, the real name follows
                elif _preceded_by_spread(text, i):
                    pass  # named fragment spread, not a schema root
                else:
                    names.add(word)
            i = j
        else:
            i += 1
    return sorted(names)


def shape_for(argv):
    """One query-shape token per GraphQL call, else None.

    The token names the operation's root selections (`user`,
    `repository+user`, `node`, `mutation:addProjectV2ItemById`), so a day
    of calls splits board reads from item reads at a glance. Roots are
    schema names, never query text, variables or secrets.
    """
    words = [str(word) for word in (argv or [])]
    if not _is_graphql(words):
        return None
    query = _query_text(words)
    if not query:
        return None
    mutation = _is_mutation(query)
    roots = _root_fields(query)
    if not roots:
        return None
    token = "+".join(roots[:5])
    if mutation:
        token = "mutation:" + token
    return token[:_SHAPE_MAX_LEN] or None


def _is_local(first, rest):
    """Whether a locally-handled entry point stays off the bucket."""
    allowed = _LOCAL_SECOND.get(first)
    if allowed is None:
        return False
    if first in ("config", "alias"):
        return True
    return bool(rest) and rest[0] in allowed


def role_of(env=None):
    """The agent role for this process, from the session's role file.

    None for an operator shell (no `SESSION_ENV` and no agent id), which
    keeps today's behaviour. A process with an agent id but no session
    reads as the worker role, so dropping the pointer never escapes the
    list below. A session without a readable known role reads as the
    worker role too, so every agent lands under the deny list.
    """
    source = os.environ if env is None else env
    session = (source.get(SESSION_ENV) or "").strip()
    if not session:
        if (source.get(AGENT_ID_ENV) or "").strip():
            return DEFAULT_ROLE
        return None
    try:
        with open(os.path.join(session, ROLE_FILE), encoding="utf-8") as handle:
            role = handle.read().strip()
    except OSError:
        return DEFAULT_ROLE
    if not role or role not in AGENT_ROLES:
        return DEFAULT_ROLE
    return role


def refusal_for(argv, role):
    """Why `role` must not run `argv`, else None.

    None for an operator shell (role None) and for anything the lists
    allow. Every other refusal names the korapy verb to use, or the
    operator when no verb performs it. Pure: no bucket, no clock, no log.
    """
    words = [str(word) for word in (argv or [])]
    if role is None:
        return None
    cmd = _command_words(words)
    hit = _agent_refusal(cmd, words, role)
    if hit is not None:
        return hit
    if role == REVIEWER_ROLE and not _reviewer_allowed(cmd, words):
        head = " ".join(cmd[:2]) if cmd else ""
        return (
            f"gh shim: refusing `gh {head}` for role reviewer: reviewers may only "
            "comment and review (reads plus `gh issue comment`, `gh pr comment` and "
            "`gh pr review` without --approve); use the korapy verb for anything "
            "else, or ask the operator instead"
        )
    return None


def _agent_refusal(cmd, words, role):
    """The shared deny list every agent role runs under, or None.

    `cmd` holds the command words (`_command_words`): the group and
    subcommand `gh` dispatches, whatever flags precede them. `words` is
    the raw argv, which the flag-content checks (token display in every
    spelling, `--approve`, `--dismiss`, label flags) read, since
    normalization drops those tokens. Merges, reverts, closes, approving or
    dismissing reviews, creating, syncing or unarchiving repositories,
    repository settings (deploy-key and autolink writes, rulesets),
    destructive repository changes, extension, account-key, variable,
    cache, run, release, fork, gist and workflow changes, codespace
    changes other than list and view, mutative project changes (plus
    link and unlink), moderation (lock, unlock, pin, unpin), issue,
    label and secret changes, auth beyond `status` (plus
    `git-credential` past `get`), alias writes, config set and clear,
    workflow runs, protected-label edits (by long or `-l` flag) and
    direct api writes are refused. Reads and the remaining writes pass;
    the reviewer allowlist narrows further in `refusal_for`.
    """
    if len(cmd) >= 2:
        first, second = cmd[0], cmd[1]
        # `auth git-credential get` stays open: it is the unit's push path
        # (the `!gh auth git-credential` helper `pushenv` installs, which
        # reviewers keep), and every same-uid reader finds the same token
        # in the shared gh config, so closing `get` would break pushes
        # without hiding the token. The uid boundary is the real fix.
        if first == "auth":
            if _shows_token(words):
                return (
                    f"gh shim: refusing `gh auth {second}` for role {role}: no korapy "
                    "verb shows tokens; ask the operator instead of using gh directly"
                )
            if second == "status" or (
                second == "git-credential" and len(words) > 2 and words[2] == "get"
            ):
                return None
            return (
                f"gh shim: refusing `gh auth {second}` for role {role}: no korapy verb "
                "changes auth or the credential store; ask the operator instead of "
                "using gh directly"
            )
        if first in ("issue", "pr") and second in ("close", "reopen"):
            return (
                f"gh shim: refusing `gh {first} {second}` for role {role}: no korapy "
                "verb closes or reopens issues or pulls; ask the operator instead "
                "of using gh directly"
            )
        if first in ("issue", "pr") and second in ("lock", "unlock", "pin", "unpin"):
            return (
                f"gh shim: refusing `gh {first} {second}` for role {role}: no korapy "
                "verb locks, unlocks, pins or unpins issues or pulls; ask the "
                "operator instead of using gh directly"
            )
        if first == "codespace" and second not in ("list", "view"):
            return (
                f"gh shim: refusing `gh codespace {second}` for role {role}: no korapy "
                "verb manages codespaces; ask the operator instead of using gh directly"
            )
        if first == "project" and second in (
            "create",
            "delete",
            "edit",
            "close",
            "link",
            "unlink",
            "item-add",
            "item-edit",
            "item-delete",
            "item-archive",
        ):
            return (
                f"gh shim: refusing `gh project {second}` for role {role}: no korapy "
                "verb changes projects; ask the operator instead of using gh directly"
            )
        if first == "alias" and second in ("set", "delete", "import"):
            return (
                f"gh shim: refusing `gh alias {second}` for role {role}: no korapy "
                "verb manages gh aliases; ask the operator instead of using gh "
                "directly"
            )
        if first == "config" and second in ("set", "clear"):
            return (
                f"gh shim: refusing `gh config {second}` for role {role}: no korapy "
                "verb changes gh config; ask the operator instead of using gh directly"
            )
        if first == "pr" and second == "merge":
            return (
                f"gh shim: refusing `gh pr merge` for role {role}: merge through "
                "`korapy merge` instead of merging with gh directly"
            )
        if first == "pr" and second == "revert":
            return (
                f"gh shim: refusing `gh pr revert` for role {role}: no korapy verb "
                "reverts pulls; ask the operator instead of using gh directly"
            )
        if first == "pr" and second == "review" and _has_approve(words):
            return (
                f"gh shim: refusing `gh pr review --approve` for role {role}: approvals "
                "are recorded with `korapy review record` by a separate reviewer, never "
                "posted with gh"
            )
        if first == "pr" and second == "review" and _has_dismiss(words):
            return (
                f"gh shim: refusing `gh pr review --dismiss` for role {role}: dismissing "
                "a review is moderation; no korapy verb dismisses reviews, so ask the "
                "operator instead of using gh directly"
            )
        if first == "repo" and second in _REPO_DENIED:
            return (
                f"gh shim: refusing `gh repo {second}` for role {role}: no korapy verb "
                "changes repositories; ask the operator instead of using gh directly"
            )
        if (
            first == "repo"
            and second == "deploy-key"
            and len(cmd) > 2
            and cmd[2] in ("add", "delete")
        ):
            return (
                f"gh shim: refusing `gh repo deploy-key {cmd[2]}` for role {role}: no "
                "korapy verb manages deploy keys; ask the operator instead of using "
                "gh directly"
            )
        if (
            first == "repo"
            and second == "autolink"
            and len(cmd) > 2
            and cmd[2] in ("create", "delete")
        ):
            return (
                f"gh shim: refusing `gh repo autolink {cmd[2]}` for role {role}: no "
                "korapy verb manages autolinks; ask the operator instead of using "
                "gh directly"
            )
        if first == "issue" and second in ("delete", "transfer"):
            return (
                f"gh shim: refusing `gh issue {second}` for role {role}: no korapy verb "
                "deletes or transfers issues; ask the operator instead of using gh directly"
            )
        if first == "release" and second == "delete":
            return (
                f"gh shim: refusing `gh release delete` for role {role}: no korapy verb "
                "deletes releases; ask the operator instead of using gh directly"
            )
        if first == "label" and second == "delete":
            return (
                f"gh shim: refusing `gh label delete` for role {role}: no korapy verb "
                "deletes labels; ask the operator instead of using gh directly"
            )
        if first == "secret" and second in ("set", "delete"):
            return (
                f"gh shim: refusing `gh secret {second}` for role {role}: repository "
                "secrets are the operator's; ask the operator instead of using gh directly"
            )
        if first == "ruleset" and second in ("create", "update", "delete"):
            return (
                f"gh shim: refusing `gh ruleset {second}` for role {role}: no korapy "
                "verb changes rulesets; ask the operator instead of using gh directly"
            )
        if first == "extension" and second in ("install", "remove", "upgrade", "create"):
            return (
                f"gh shim: refusing `gh extension {second}` for role {role}: no korapy "
                "verb manages gh extensions; ask the operator instead of using gh directly"
            )
        if first == "ssh-key" and second in ("add", "delete"):
            return (
                f"gh shim: refusing `gh ssh-key {second}` for role {role}: no korapy "
                "verb manages account keys; ask the operator instead of using gh directly"
            )
        if first == "gpg-key" and second in ("add", "delete"):
            return (
                f"gh shim: refusing `gh gpg-key {second}` for role {role}: no korapy "
                "verb manages account keys; ask the operator instead of using gh directly"
            )
        if first == "workflow" and second == "run":
            return (
                f"gh shim: refusing `gh workflow run` for role {role}: agents do not run "
                "workflows; ask the operator instead of using gh directly"
            )
        if first == "run" and second == "rerun":
            return (
                f"gh shim: refusing `gh run rerun` for role {role}: agents do not rerun "
                "workflows; ask the operator instead of using gh directly"
            )
        if first == "variable" and second in ("set", "delete"):
            return (
                f"gh shim: refusing `gh variable {second}` for role {role}: no korapy "
                "verb changes actions variables; ask the operator instead of using gh "
                "directly"
            )
        if first == "cache" and second == "delete":
            return (
                f"gh shim: refusing `gh cache delete` for role {role}: no korapy verb "
                "deletes caches; ask the operator instead of using gh directly"
            )
        if first == "run" and second in ("cancel", "delete"):
            return (
                f"gh shim: refusing `gh run {second}` for role {role}: no korapy verb "
                "cancels or deletes workflow runs; ask the operator instead of using gh "
                "directly"
            )
        if first == "release" and second in ("create", "upload"):
            return (
                f"gh shim: refusing `gh release {second}` for role {role}: no korapy "
                "verb creates or uploads releases; ask the operator instead of using gh "
                "directly"
            )
        if first == "repo" and second == "fork":
            return (
                f"gh shim: refusing `gh repo fork` for role {role}: no korapy verb "
                "forks repositories; ask the operator instead of using gh directly"
            )
        if first == "gist" and second in ("create", "edit", "delete", "rename"):
            return (
                f"gh shim: refusing `gh gist {second}` for role {role}: no korapy verb "
                "manages gists; ask the operator instead of using gh directly"
            )
        if first == "workflow" and second in ("disable", "enable"):
            return (
                f"gh shim: refusing `gh workflow {second}` for role {role}: no korapy "
                "verb changes workflows; ask the operator instead of using gh directly"
            )
        touched = {name.casefold() for name in _edit_labels(cmd, words)} & _PROTECTED_FOLDED
        if touched:
            names = "/".join(
                sorted(name for name in PROTECTED_LABELS if name.casefold() in touched)
            )
            return (
                f"gh shim: refusing `gh {first} {second}` for role {role}: the {names} "
                "label(s) are managed by the loop; no korapy verb changes them, so ask "
                "the operator instead"
            )
    api = _api_words(words, cmd)
    if api is None:
        write = (
            ("UNKNOWN", "flags the shim cannot read before `api`")
            if cmd and cmd[0] == "api"
            else None
        )
    else:
        write = _api_write(api)
    if write is not None and (api is None or not _api_allowlisted(api, write[0])):
        if any("merge" in word for word in words):
            return (
                f"gh shim: refusing `gh api` for role {role}: merge through "
                "`korapy merge` instead of merging with gh directly"
            )
        return (
            f"gh shim: refusing `gh api` for role {role}: direct api writes are not "
            "allowlisted for agents; use the korapy verb for the task or ask the "
            "operator instead"
        )
    return None


def _has_approve(words):
    """Whether argv posts an approving review (`--approve`, or `--approve=`)."""
    return any(word == "--approve" or word.startswith("--approve=") for word in words)


def _shows_token(words):
    """Whether argv asks `gh` to print the auth token.

    `--show-token` in bare and `--show-token=` form, plus the `-t`
    short form `gh auth status --help` lists. Read from the raw words
    (normalization drops flags) and only consulted for `auth`, so an
    unrelated `-t` elsewhere (`pr create -t title`) keeps working.
    """
    return any(
        word == "--show-token" or word.startswith("--show-token=") or word == "-t" for word in words
    )


def _has_dismiss(words):
    """Whether argv dismisses a review (`--dismiss`, or `--dismiss=`)."""
    return any(word == "--dismiss" or word.startswith("--dismiss=") for word in words)


def _edit_labels(cmd, words):
    """Label names an `issue`/`pr` `create` or `edit` assigns or removes, else [].

    `cmd` gates the shape (the command words, whatever flags precede
    them); the names are read from the raw `words`, since normalization
    drops flag values. `--label`, `--add-label` and `--remove-label`,
    both flag forms (`--add-label a,b` and `--add-label=a,b`), and the
    `-l` short form (`-l hold` and `-lhold`), repeatable and
    comma-separated; anything else sets no label.
    """
    if len(cmd) < 2 or cmd[0] not in ("issue", "pr") or cmd[1] not in ("create", "edit"):
        return []
    found = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("--label", "--add-label", "--remove-label") and index + 1 < len(words):
            found.extend(words[index + 1].split(","))
            index += 2
        elif word.startswith(("--label=", "--add-label=", "--remove-label=")):
            found.extend(word.split("=", 1)[1].split(","))
            index += 1
        elif word == "-l" and index + 1 < len(words):
            found.extend(words[index + 1].split(","))
            index += 2
        elif word.startswith("-l") and len(word) > 2 and not word.startswith("--"):
            found.extend(word[2:].lstrip("=").split(","))
            index += 1
        else:
            index += 1
    return [name.strip() for name in found if name.strip()]


def _api_write(words):
    """`(method, reason)` when this `gh api` call writes, else None.

    Reads are a bare endpoint, an explicit GET or HEAD, or a GraphQL
    query; anything else (an explicit mutating method, a body without an
    explicit GET, a mutation, or a query the shim cannot read) writes.
    """
    if not words or words[0] != "api":
        return None
    if _is_graphql(words):
        query = _query_text(words)
        if query is None or query.lstrip().startswith("@"):
            # A query read from a file or stdin is unknown, so it reads as
            # a write, the way the cost split charges it at mutation cost.
            return ("UNKNOWN", "a query the shim cannot read (from a file or stdin)")
        if _is_mutation(query):
            return ("MUTATION", "a GraphQL mutation")
        return None
    rest = words[1:]
    method = _api_method(rest)
    if method is None:
        if _has_body_flag(rest):
            return ("POST", "a request body without an explicit GET")
        return None
    if method in ("GET", "HEAD"):
        return None
    return (method, f"{method} with a request body")


def _api_allowlisted(words, method):
    """Whether a non-GET `gh api` call is allowlisted, by method and path."""
    for want_method, fragment in ALLOWED_API_WRITES:
        if method == want_method and any(fragment in word for word in words):
            return True
    return False


def _reviewer_allowed(cmd, words):
    """Whether a reviewer may run argv: reads, comments and reviews only.

    `cmd` holds the command words (`_command_words`), so flags before
    the subcommand cannot smuggle a write past the shape checks; the cost
    split (`cost_for`, which normalizes the same way) stays a pacing
    heuristic, not a security proof: a mutative verb it misses would pass
    here, so the residual is tracked, not claimed. Local-only commands
    and reads pass on cost; comment and review writes pass by shape.
    Shapes in `_REVIEWER_DENIED` mutate despite costing as reads
    (checkout, branching, cloning, copying labels, downloading
    artifacts), so they are refused explicitly; anything else costed
    as a write is refused too.
    """
    head = tuple(cmd[:2])
    if head in _REVIEWER_DENIED:
        return False
    cost = cost_for(words)
    if cost is None:
        return True
    if cost == gh.REST_READ_COST:
        return True
    if resource_for(words) == "graphql" and cost == gh.GRAPHQL_CALL_COST:
        return True
    return (
        list(head) == ["issue", "comment"]
        or list(head) == ["pr", "comment"]
        or list(head) == ["pr", "review"]
    )


def pace_before(cost, resource="graphql"):
    """Take `cost` points from the shared bucket; (waited_s, capped).

    `resource` is the `resource_for` word for the same argv, threaded
    through to `acquire` (and to `charge` on the cap path), so shimmed
    REST traffic spends the core sub-balance, never GraphQL headroom.
    Waits rather than fails, like `GraphqlPacer.acquire`. When the wait
    would exceed the pacer's cap the call goes through anyway, `capped` is
    true, and the cost is still charged (the balance may go negative), so
    later callers wait for it and the shim never blocks forever. A charge
    that cannot be written (an unwritable state file) still counts as capped.
    """
    pacer = gh._pacer()
    start = time.monotonic()
    try:
        pacer.acquire(cost=cost, resource=resource)
        return time.monotonic() - start, False
    except gh.GhError:
        try:
            pacer.charge(cost, resource=resource)
        except gh.GhError:
            pass
        return time.monotonic() - start, True


def pace_after(stderr_text):
    """Start the shared cooldown on a rate-limit answer in stderr; whether one was set.

    stderr is scanned whatever the exit code, so a warning on stderr that
    mentions a rate limit can start a cooldown. That false positive is accepted.
    """
    if not gh.is_rate_limited(stderr_text or ""):
        return False
    gh._pacer().cooldown(gh.retry_after_s(stderr_text))
    return True


def _parse_object(text):
    """The JSON object in `text`, else None."""
    try:
        payload = json.loads(text or "")
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _structured_limit(payload):
    """The message of a RATE_LIMITED item in a top-level `errors` list, else None."""
    errors = payload.get("errors")
    if not isinstance(errors, list):
        return None
    for item in errors:
        if isinstance(item, dict) and item.get("type") == "RATE_LIMITED":
            message = item.get("message")
            return message if isinstance(message, str) and message else "rate limit exceeded"
    return None


def _plain_limit(payload):
    """A top-level `message` that `gh.is_rate_limited` matches, else None."""
    message = payload.get("message")
    if isinstance(message, str) and gh.is_rate_limited(message):
        return message
    return None


def pace_after_payload(stdout_text, exit_code):
    """Start the shared cooldown on a rate-limit JSON payload on stdout.

    A structured payload counts on any exit code: an `errors` item typed
    RATE_LIMITED is a rate limit even when gh exits 0. A plain top-level
    `message` counts only on a non-zero exit, so a successful answer whose
    content mentions a rate limit never cools the host down. Whether one was set.
    """
    payload = _parse_object(stdout_text)
    if payload is None:
        return False
    limit = _structured_limit(payload)
    if limit is None and exit_code != 0:
        limit = _plain_limit(payload)
    if limit is None:
        return False
    gh._pacer().cooldown(gh.retry_after_s(limit))
    return True


def _append_record(path, rec):
    """Append one record as a JSON line, rotating past ROTATE_BYTES.

    Once the file reaches ROTATE_BYTES it moves to `<path>.1`, replacing the
    previous generation, so disk use is bounded at about twice the limit.
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    try:
        if os.path.getsize(path) >= ROTATE_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(rec, sort_keys=True) + "\n")


def append_call(
    path=None, *, caller, argv, exit_code, duration_s, throttled, paced=False, shape=None
):
    """Append one redacted call record, rotating past ROTATE_BYTES.

    `paced` flags calls the shared bucket already handled (the shim passed
    them through); `summarize` counts them like any other call. `shape`
    defaults to `shape_for(argv)`, so every GraphQL record carries its
    query-shape token without the caller passing one.
    """
    if path is None:
        path = log_path()
    if shape is None:
        try:
            shape = shape_for(argv)
        except Exception:
            shape = None
    _append_record(
        path,
        {
            "ts": time.time(),
            "caller": caller,
            "argv": short_argv(argv),
            "shape": shape,
            "exit": exit_code,
            "duration_s": round(duration_s, 3),
            "throttled": bool(throttled),
            "paced": bool(paced),
        },
    )


def parse_since(text, now=None):
    """Epoch cutoff for `--since 1h`; None means the whole log.

    Accepts `<n>[s|m|h|d]` (bare `<n>` is seconds). Raises ValueError on
    anything else.
    """
    if text is None or str(text).strip() == "":
        return None
    match = _SINCE_RE.match(str(text))
    if not match:
        raise ValueError("bad --since %r: want like 30m, 1h, 7d" % (text,))
    amount = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    now = time.time() if now is None else now
    return now - amount * _SINCE_MULTIPLIER[unit]


def summarize(path=None, *, since=None):
    """Fold the log into per-caller-per-minute counts plus throttled totals.

    `since` is an epoch cutoff (see `parse_since`). Bad lines are skipped,
    so a half-written tail never breaks the summary. Returns a plain dict
    with `calls`, `throttled`, `since`, `by_minute` [{minute, caller,
    calls}] sorted by minute then caller, `by_caller` {caller: calls},
    `by_shape` {shape: calls} over records carrying a shape (pre-token
    GraphQL lines count as `unknown`), and `by_caller_shape`
    {caller: {shape: calls}} splitting those shapes per caller, so the
    drive's own calls read separately from agent calls.
    """
    if path is None:
        path = log_path()
    per_minute = {}
    per_caller = {}
    per_shape = {}
    per_caller_shape = {}
    calls = 0
    throttled = 0
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            rec = json.loads(line)
            stamp = float(rec["ts"])
            caller = str(rec["caller"])
        except (ValueError, KeyError, TypeError):
            continue
        if since is not None and stamp < since:
            continue
        calls += 1
        if rec.get("throttled"):
            throttled += 1
        per_caller[caller] = per_caller.get(caller, 0) + 1
        minute = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(stamp))
        per_minute[(minute, caller)] = per_minute.get((minute, caller), 0) + 1
        shape = rec.get("shape")
        if not isinstance(shape, str):
            words = [str(word) for word in (rec.get("argv") or [])]
            shape = "unknown" if _is_graphql(words) else None
        if shape is not None:
            per_shape[shape] = per_shape.get(shape, 0) + 1
            caller_shapes = per_caller_shape.setdefault(caller, {})
            caller_shapes[shape] = caller_shapes.get(shape, 0) + 1
    rows = [
        {"minute": minute, "caller": caller, "calls": count}
        for (minute, caller), count in sorted(per_minute.items())
    ]
    return {
        "calls": calls,
        "throttled": throttled,
        "since": since,
        "by_minute": rows,
        "by_caller": dict(sorted(per_caller.items())),
        "by_shape": dict(sorted(per_shape.items())),
        "by_caller_shape": {
            caller: dict(sorted(shapes.items()))
            for caller, shapes in sorted(per_caller_shape.items())
        },
    }


def _shape_lines(summary):
    """`shape <token> <count>` lines, count-descending then by token."""
    return [
        "shape %s %d" % (shape, count)
        for shape, count in sorted(
            summary.get("by_shape", {}).items(), key=lambda item: (-item[1], item[0])
        )
    ]


def _caller_shape_lines(summary):
    """`caller <name> shape <token> <count>` lines, callers sorted.

    The per-caller split of the shape counts, so the drive's own calls
    (caller `drive`) read separately from agent calls. Shapes within a
    caller order like the global lines: count-descending, then by token.
    """
    lines = []
    for caller in sorted(summary.get("by_caller_shape", {})):
        shapes = summary["by_caller_shape"][caller]
        for shape, count in sorted(shapes.items(), key=lambda item: (-item[1], item[0])):
            lines.append("caller %s shape %s %d" % (caller, shape, count))
    return lines


def render_by_shape(summary):
    """`gh-calls --by-shape` output: per-shape counts, then per-caller shapes.

    Same `shape <token> <count>` lines as `render`, without the per-minute
    rows, so a day of calls splits board reads (`user`) from item reads
    (`node`, `repository+user`) at a glance. The trailing
    `caller <name> shape <token> <count>` lines split the same counts per
    caller, so the drive's own calls read separately from agent calls.
    """
    lines = ["gh-calls: %d calls, %d throttled" % (summary["calls"], summary["throttled"])]
    lines.extend(_shape_lines(summary))
    lines.extend(_caller_shape_lines(summary))
    return "\n".join(lines) + "\n"


def render(summary):
    """Human-readable `gh-calls` output: per-caller-per-minute rates."""
    lines = ["gh-calls: %d calls, %d throttled" % (summary["calls"], summary["throttled"])]
    for row in summary["by_minute"]:
        lines.append("%s %s %d" % (row["minute"], row["caller"], row["calls"]))
    lines.extend(_shape_lines(summary))
    return "\n".join(lines) + "\n"
