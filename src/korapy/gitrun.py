"""The one runner for local git calls: argv, scrubbed environment, capture.

Modules keep their injectable seams (`syncli.git`, the `git` parameter of
`leakcli.collect`); this is the body behind them, so the argv shape, the
environment scrub and the failure contract are written once. It is never the
default of a seam that deletes: those take their implementation as a required
argument.
"""

import subprocess

from korapy.gitenv import clean_env

#: How long a diff or log read over a whole range may take.
RANGE_TIMEOUT_S = 60

#: How long a single lookup (the origin remote) may take.
LOOKUP_TIMEOUT_S = 30


def run(args, cwd=None, *, timeout=RANGE_TIMEOUT_S):
    """`git <args>` in `cwd` as a CompletedProcess, whatever its exit code.

    Raises `OSError` when git cannot start and
    `subprocess.TimeoutExpired` when it hangs.
    """
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=clean_env(),
        timeout=timeout,
    )


def run_or_none(args, cwd=None, *, timeout=LOOKUP_TIMEOUT_S):
    """`run`, reading a git that cannot start or hangs as None."""
    try:
        return run(args, cwd, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
