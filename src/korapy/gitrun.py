"""The one runner for local git calls: argv, environment, capture, failures.

Modules keep their injectable seams (`syncli.git`, the `git` parameter of
`leakcli.collect`); this is the body behind them, so the argv shape, the
environment scrub and the failure contract are written once. It is never the
default of a seam that deletes: those take their implementation as a required
argument.

`read` and `attempt` turn a git that fails into one error a verb reports on
one line. They take the caller's seam, so each module keeps its own fake.
"""

import subprocess

from korapy.gitenv import clean_env

#: How long a diff or log read over a whole range may take.
RANGE_TIMEOUT_S = 60

#: How long a single lookup (the origin remote) may take.
LOOKUP_TIMEOUT_S = 30

#: What stands in the output for each byte sequence that is not UTF-8.
UNDECODABLE = "\ufffd"


class GitError(RuntimeError):
    """A git read failed: a gate must fail, not pass on what it did not read."""


def run(args, cwd=None, *, timeout=RANGE_TIMEOUT_S):
    """`git <args>` in `cwd` as a CompletedProcess, whatever its exit code.

    The one decoding rule: UTF-8 on every host, and `UNDECODABLE` for bytes
    that are not. Decoding never raises, and every line and all the ASCII text
    survive for a scan. Several bad bytes may become one `UNDECODABLE`, and a
    path holding it may not name the real file. The result encodes as UTF-8
    (surrogate escapes would not); printing it to an ASCII stdout still raises.

    Raises `OSError` when git cannot start and
    `subprocess.TimeoutExpired` when it hangs.
    """
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=clean_env(),
        timeout=timeout,
    )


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
        reason = getattr(err, "strerror", None) or str(err)
        raise error(f"{failing}: cannot run git: {reason}") from None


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
