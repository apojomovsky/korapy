"""The one runner for git calls: argv, environment, capture, failures.

Modules keep their injectable seams (`syncli.git`, the `git` parameter of
`leakcli.collect`); this is the body behind them, so the argv shape, the
environment scrub and the failure contract are written once. It is never the
default of a seam that deletes: those take their implementation as a required
argument.

A name read from git and then acted on (a branch, a path) must pass
`is_exact` first: replacement is for scanning text, not for naming things.

`read` and `attempt` turn a git that fails into one error a verb reports on
one line. They take the caller's seam, so each module keeps its own fake.
"""

import functools
import subprocess

from korapy import cmdtext
from korapy.gitenv import clean_env

#: How long a diff or log read over a whole range may take.
RANGE_TIMEOUT_S = 60

#: How long a single lookup (the origin remote) may take.
LOOKUP_TIMEOUT_S = 30

#: What stands in the output for each byte sequence that is not UTF-8.
UNDECODABLE = "\ufffd"


#: Before every subcommand: read the objects a push sends, not the ones a local
#: `git replace` ref shows in their place.
REAL_OBJECTS = "--no-replace-objects"

#: In the environment of every call: read the parents a push sends, not the
#: ones a local `info/grafts` file names. The path can never exist, which git
#: takes as no grafts. `/dev/null` would work too, but git then prints its
#: advice about graft files on stderr, where a caller looks for an error.
NO_GRAFTS = {"GIT_GRAFT_FILE": "/dev/null/none"}

#: The start of every diff a gate reads. The options undo the user's config
#: that would hide a file or change how it prints: `diff.relative` drops the
#: files outside the working directory, `diff.ignoreSubmodules` a submodule.
DIFF = (
    "diff",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-relative",
    "--ignore-submodules=none",
    "--submodule=short",
)

#: The start of every log a gate reads messages from: in the encoding `decode`
#: reads, whatever `i18n.logOutputEncoding` says.
LOG = ("log", "--encoding=UTF-8")


class GitError(RuntimeError):
    """A git read failed: a gate must fail, not pass on what it did not read."""


def is_exact(name):
    """Whether `name` is the real name, so it may be acted on.

    False when a byte was not UTF-8: replaced by `run`, or surrogate-escaped
    by a directory listing. Two such names can read alike, or like a third.
    """
    return UNDECODABLE not in name and shown(name) == name


def shown(name):
    """`name` for a report: it always encodes, and is never acted on."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def decode(raw):
    """Git's output as text. The one decoding rule: UTF-8 on every host, and
    `UNDECODABLE` for bytes that are not, so it never raises."""
    return raw.decode("utf-8", "replace")


def run(args, cwd=None, *, timeout=RANGE_TIMEOUT_S, env=None):
    """`git <args>` in `cwd` as a CompletedProcess, whatever its exit code.

    Git reads the real objects (`REAL_OBJECTS`) and parents (`NO_GRAFTS`). The
    output is decoded by `decode`: every line and all the ASCII text survive for
    a scan, a CR included (text mode would turn it into a newline): split the
    output with `lines`. Several bad bytes may become one `UNDECODABLE`, and a path holding
    it may not name the real file. The result encodes as UTF-8 (surrogate
    escapes would not); printing it to an ASCII stdout still raises.

    `env` is the whole environment but for `NO_GRAFTS`; None is
    `gitenv.clean_env()`.

    Raises `OSError` when git cannot start and
    `subprocess.TimeoutExpired` when it hangs.
    """
    proc = subprocess.run(
        ["git", REAL_OBJECTS, *args],
        cwd=cwd,
        capture_output=True,
        env={**(clean_env() if env is None else env), **NO_GRAFTS},
        timeout=timeout,
    )
    out, err = (decode(raw) for raw in (proc.stdout, proc.stderr))
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def lines(text):
    """The lines of `text` as git counts them: only a newline ends one.

    The one splitter for text a gate scans. `str.splitlines` also breaks at a
    form feed, a lone CR, U+2028 and others, which are content to git: the
    rest of an added line would lose its `+` and go unscanned. The CR of a
    CRLF ending is dropped, so a match at the end of the line still works.
    """
    found = text.split("\n")
    if not found[-1]:
        found.pop()
    return [line.rstrip("\r") for line in found]


def run_or_none(args, cwd=None, *, timeout=LOOKUP_TIMEOUT_S):
    """`run`, reading a git that cannot start or hangs as None."""
    try:
        return run(args, cwd, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def attempt(git, args, cwd, failing, error=GitError):
    """`git(args, cwd)` whatever its exit code, for a caller that reads the code.

    A git that cannot start or hangs raises `error`, starting with `failing`.
    """
    try:
        return git(args, cwd)
    except subprocess.TimeoutExpired as err:
        raise error(f"{failing}: git timed out after {err.timeout:g} seconds") from None
    except (OSError, subprocess.SubprocessError) as err:
        reason = getattr(err, "strerror", None) or cmdtext.error_text(err)
        raise error(f"{failing}: cannot run git: {reason}") from None


def run_or_raise(args, cwd, error, *, timeout):
    """`run` whatever git's exit code; a git that cannot start or hangs raises `error`."""
    runner = functools.partial(run, timeout=timeout)
    return attempt(runner, args, cwd, f"git {args[0]} in {cwd}", error)


def read(git, args, cwd, failing, error=GitError):
    """stdout of one git read that must succeed.

    `attempt`, with a nonzero exit raising the same one-line `error`.
    """
    proc = attempt(git, args, cwd, failing, error)
    if proc.returncode != 0:
        reason = " ".join((proc.stderr or "").split())
        if not reason and proc.returncode < 0:
            reason = f"git was killed by signal {-proc.returncode}"
        raise error(f"{failing}: {reason or f'git exited with status {proc.returncode}'}")
    return proc.stdout
