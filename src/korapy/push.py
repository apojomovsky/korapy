"""Verified push with one shared suite proof per tree.

Pushes die after a long pre-push hook: git opens the SSH connection,
the hook runs the suite for minutes, then the pack goes over the idle
connection the server already dropped. Two halves fix it:

- `korapy push` pushes, then compares `git ls-remote origin
  <branch>` with `HEAD`. On mismatch it retries once. Exit codes follow
  the public table: 0 landed and verified, 1 hook refusal or a missing
  ref after retry, 3 unreachable remote, 4 usage error.
- The retry must not pay for the suite twice. The pre-push hook reads
  the same proof `make check` writes (`checkstamp`, under the cache
  dir); a fresh proof for the identical clean tree skips the suite, and
  a hook that runs the full suite itself stamps the pinned proof, so a
  retry reuses it. One proof per tree: the takeoff, the gate and the
  ship all read the same file through the same helper.

Seams: every git call goes through `run`, stamp reads/writes through
`read_text`/`write_text`, so tests run with fakes and no network.
`env` carries a per-launch HTTPS fallback (see `korapy.pushenv`); None
pushes exactly as before.
"""

import os
import subprocess
import time

from korapy import checkstamp, cmdtext, gitrun

OK, FAILED, API, CONFIG = 0, 1, 3, 4

#: Push stderr fragments that mean the remote was never reached. A dead
#: connection retries cleanly; anything else (hook refusal, rejection)
#: must not loop.
UNREACHABLE_MARKERS = (
    "could not read from remote",
    "could not resolve",
    "connection timed out",
    "connection reset",
    "connection refused",
    "network is unreachable",
    "no route to host",
    "operation timed out",
    "temporary failure",
    "failed to connect",
    "unable to connect",
    "ssh: connect",
    "ssh: Could not resolve",
)


#: `git push` runs the pre-push hook, which runs the full suite (minutes
#: on a typical host); every other git call is quick.
GIT_TIMEOUT_S = 300
PUSH_TIMEOUT_S = 3600


def default_run(argv, timeout=None, env=None):
    """The git seam: `argv` starts with `git`. A git that cannot run reads as exit 127."""
    if timeout is None:
        timeout = PUSH_TIMEOUT_S if "push" in argv[3:4] else GIT_TIMEOUT_S
    try:
        # The whole process environment, GIT_* included: a push honours the
        # user's GIT_SSH_COMMAND, and `env` carries GIT_CONFIG_* entries.
        return gitrun.run(argv[1:], timeout=timeout, env={**os.environ, **(env or {})})
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 127, "", cmdtext.error_text(exc))


def read_text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def write_text(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _git(cwd, args, run, env=None):
    return run(["git", "-C", cwd, *args], env=env)


def tree_hash(cwd, run=None, env=None):
    run = run or default_run
    proc = _git(cwd, ["rev-parse", "HEAD^{tree}"], run, env)
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def record_pass(cwd=None, run=None, write=None, tree=None, env=None, now=None):
    """Stamp the pinned proof after the hook's own full-suite pass.

    One proof per tree: the hook writes the same stamp file `make check`
    writes (`checkstamp`), for the pinned interpreter only, so a retry on
    this tree reuses it instead of running the suite again. Only a full
    suite pass stamps: a subset or skipped gate proves nothing and writes
    nothing. Returns True when written.
    """
    write = write or write_text
    cwd = cwd or os.getcwd()
    tree = tree if tree is not None else tree_hash(cwd, run, env)
    moment = time.time() if now is None else now
    if not tree:
        return False
    try:
        write(
            checkstamp.stamp_path(tree, env),
            checkstamp.format_stamp(tree, checkstamp.LOCAL_PYTHONS, moment),
        )
    except OSError:
        return False
    return True


def working_dirty(cwd, run=None, env=None):
    """True when the working tree has uncommitted changes.

    An unreadable status reads as dirty: a tree the gate cannot see
    never skips the suite (fail closed).
    """
    run = run or default_run
    proc = _git(cwd, ["status", "--porcelain"], run, env)
    if proc.returncode != 0:
        return True
    return bool((proc.stdout or "").strip())


def proof_decision(matrix_text, *, tree, now, dirty):
    """One resolver for the hook's skip: the shared proof in, one decision out.

    `matrix_text` is the shared stamp file content ("" when missing);
    `tree` the current `HEAD^{tree}`, `now` epoch seconds, `dirty`
    whether the working tree has uncommitted changes. The need is always
    the pinned set: a matrix stamp covers it as a superset, so the local
    proof and the matrix proof are one file (`checkstamp`). Returns
    `(skip, reason)`: `skip` True only for a fresh proof covering the
    pinned set on the identical clean tree; `reason` is "proof" for a
    skip, else the miss word ("dirty-tree", or the checkstamp verdict)
    that tells the hook to run the suite as before.
    """
    if dirty:
        return False, "dirty-tree"
    if checkstamp.stamp_covers(matrix_text, tree, checkstamp.LOCAL_PYTHONS, now):
        return True, "proof"
    return False, checkstamp.stamp_status(matrix_text, tree, checkstamp.LOCAL_PYTHONS, now)


def hook_decision(cwd=None, run=None, matrix_read=None, env=None, now=None):
    """Gather the hook's real inputs and resolve the skip.

    Called by the pre-push hook: the tree, the shared stamp text, the
    dirt flag and the clock arrive from git and the cache dir (resolved
    through `paths`, never trusted across trees). Every input stays
    injectable, so tests run with fakes. Returns `(skip, reason)` like
    `proof_decision`.
    """
    cwd = cwd or os.getcwd()
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    tree = tree_hash(cwd, run, env)
    return proof_decision(
        checkstamp.read_stamp(tree, env, matrix_read),
        tree=tree,
        now=now,
        dirty=working_dirty(cwd, run, env),
    )


def current_branch(cwd, run=None, env=None):
    run = run or default_run
    proc = _git(cwd, ["branch", "--show-current"], run, env)
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def local_head(cwd, run=None, env=None):
    run = run or default_run
    proc = _git(cwd, ["rev-parse", "HEAD"], run, env)
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def remote_head(cwd, remote, branch, run=None, env=None):
    """(sha, proc) for the remote ref; sha is "" when missing or unreadable."""
    run = run or default_run
    proc = _git(cwd, ["ls-remote", remote, f"refs/heads/{branch}"], run, env)
    if proc.returncode != 0:
        return "", proc
    for line in (proc.stdout or "").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == f"refs/heads/{branch}":
            return fields[0], proc
    return "", proc


def looks_unreachable(text):
    lowered = (text or "").lower()
    return any(marker.lower() in lowered for marker in UNREACHABLE_MARKERS)


def hook_refused(push_proc):
    """True when the push died in our own pre-push hook: retrying would just
    re-run the failing suite, so the helper stops after the first attempt."""
    combined = (push_proc.stdout or "") + "\n" + (push_proc.stderr or "")
    return "pre-push:" in combined


def do_push(cwd, remote, branch, run, env=None):
    return _git(cwd, ["push", remote, branch], run, env)


def verified_push(cwd, remote="origin", branch=None, run=None, out=None, env=None):
    """Push, verify the remote ref, retry once on mismatch. Returns exit code."""
    run = run or default_run
    emit = out or print
    branch = branch or current_branch(cwd, run, env)
    if not branch:
        emit("korapy push: no current branch (detached HEAD); pass a branch name")
        return CONFIG
    if not gitrun.is_exact(branch):
        emit(f"korapy push: branch name {gitrun.shown(branch)} is not valid UTF-8")
        return CONFIG
    head = local_head(cwd, run, env)
    if not head:
        emit("korapy push: cannot resolve HEAD")
        return CONFIG

    def verify():
        sha, proc = remote_head(cwd, remote, branch, run, env)
        return sha, proc

    first = do_push(cwd, remote, branch, run, env)
    if first.returncode != 0:
        if hook_refused(first):
            emit((first.stderr or "").strip() or "korapy push: pre-push hook refused the push")
            return FAILED
        if looks_unreachable((first.stdout or "") + "\n" + (first.stderr or "")):
            emit(
                f"korapy push: remote unreachable ({remote}); "
                f"{((first.stderr or '').strip() or 'push failed')[:200]}"
            )
            return API
    sha, ls_proc = verify()
    if ls_proc.returncode != 0:
        emit(
            f"korapy push: cannot verify {remote}/{branch} "
            f"({((ls_proc.stderr or '').strip() or 'ls-remote failed')[:200]})"
        )
        return API
    if sha == head:
        emit(f"korapy push: {branch} verified at {head[:12]}")
        return OK
    emit(
        f"korapy push: {remote}/{branch} is "
        f"{(sha[:12] if sha else '(missing)')}, HEAD is {head[:12]}; "
        "retrying once"
    )
    second = do_push(cwd, remote, branch, run, env)
    if second.returncode != 0 and looks_unreachable(
        (second.stdout or "") + "\n" + (second.stderr or "")
    ):
        emit(f"korapy push: remote unreachable on retry ({remote})")
        return API
    sha, ls_proc = verify()
    if ls_proc.returncode != 0:
        emit(f"korapy push: cannot verify {remote}/{branch} after retry")
        return API
    if sha == head:
        emit(f"korapy push: {branch} verified at {head[:12]} after retry")
        return OK
    emit(
        f"korapy push: {remote}/{branch} still "
        f"{(sha[:12] if sha else '(missing)')} after retry; "
        f"HEAD is {head[:12]}"
    )
    return FAILED
