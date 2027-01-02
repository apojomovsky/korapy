"""External-call guard for the test suite.

The suite must never reach GitHub, systemd, docker, omp, muse, claude, loginctl, tailscale or a
non-loopback network address, whichever runner starts it. ``install()`` runs
from ``tests/__init__.py`` at import, so every entry point gets the same
protection. Three layers:

* shims: failing stand-ins for the external CLIs, first on PATH. Each call is
  recorded and exits 1, the way an unreachable service would.
* git: the real git behind a wrapper that refuses network verbs (push, fetch,
  pull, ls-remote, clone, archive --remote, submodule) against any remote
  that is not a local path. All-absolute-local operands take a shell fast
  path past the Python helper; everything else still goes through it.
* sockets: connect, connect_ex, sendto, create_connection and getaddrinfo
  refuse every non-loopback address, which covers urllib (quota readers,
  the fleet API) in-process.

A fourth check fails, by name, each test that leaves a file, a socket or a
database open (``_run_closing``).

Each record names the running test: ``TestCase.run`` exports its id in
``KORAPY_GUARD_TEST``. The run fails when the log holds records. The check
runs from the ``load_tests`` wrapper in ``tests/__init__.py``; an atexit
fallback covers runners that never call ``load_tests`` (for example
``python -m unittest tests.test_x``).

Run as a script (``python suiteguard.py LOG REAL_GIT ARGS...``) it is the git
wrapper used by the shim. With ``--blocked LOG TOOL ARGS...`` it records and
reports one blocked call for the other shims.
"""

import atexit
import errno
import gc
import ipaddress
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import warnings

CALLER_ENV = "KORAPY_GUARD_TEST"
SHIM_TOOLS = (
    "gh",
    "systemctl",
    "systemd-run",
    "omp",
    "muse",
    "claude",
    "docker",
    "loginctl",
    "tailscale",
    "netbird",
)
GIT_NETWORK_VERBS = frozenset(
    ("push", "fetch", "pull", "ls-remote", "clone", "archive", "submodule")
)
_SUBMODULE_NETWORK_SUBCOMMANDS = frozenset(("add", "update", "sync", "set-url", "foreach"))
_ROOT_PREFIX = "korapy-guard-"
_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_SCP = re.compile(r"^[^/:@]+@[^/:]+:")
_HOST_PATH = re.compile(r"^[^/:]+:")
_GIT_VALUE_OPTS = frozenset(("-C", "-c", "--git-dir", "--work-tree", "--namespace"))
_BLOCKED = "--blocked"
_REFUSED = "korapy suite: external connection refused"

_LOG = ""  # the run log; install() sets it
_checked = False
_frozen = False
_memory_databases = 0  # in-memory databases opened so far; see _run_closing
_real = {}


def record(call, log=None):
    """Append one call to the run log, attributed to the running test."""
    path = log or _LOG
    caller = os.environ.get(CALLER_ENV, "<no-test>")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{caller}\t{call.replace(chr(10), ' ')}\n")


def _shown(argv):
    """`argv` as the run may print it: environment names, never values."""
    try:
        from korapy import cmdtext

        return cmdtext.render(argv)
    except Exception:
        # A broken checkout must still record the call, by its tool alone.
        return f"{argv[0]} <arguments not shown>"


def blocked_main(argv):
    """argv: LOG TOOL ARGS... Record and report one blocked tool call."""
    log, *command = argv
    call = _shown(command)
    record(call, log)
    sys.stderr.write(f"korapy suite: blocked external call: {call}\n")
    return 0


def read_offenders(path=None):
    """Return the recorded calls of the run, empty when there are none."""
    try:
        with open(path or _LOG, encoding="utf-8") as handle:
            return [line.rstrip("\n") for line in handle if line.strip()]
    except FileNotFoundError:
        return []


def _failure_message(offenders):
    shown = "\n".join(f"  {entry}" for entry in offenders)
    return f"{len(offenders)} external call(s) recorded in this run (tests/suiteguard.py):\n{shown}"


# --- git -------------------------------------------------------------------


def _is_external_url(url):
    match = _SCHEME.match(url)
    if match:
        return match.group(1).lower() != "file"
    # _HOST_PATH, not _SCP: a configured remote may be scp-like without
    # user@ (host:path). Direct operands use _HOST_PATH only in first
    # position (see _git_targets), so push refspecs (HEAD:refs/...) still
    # never count as remotes.
    return bool(_HOST_PATH.match(url))


def _split_global(args):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_VALUE_OPTS else 1
    return args[:i], args[i:]


def _remote_url(real, global_opts, name):
    proc = subprocess.run(
        [real, *global_opts, "remote", "get-url", name], capture_output=True, text=True
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_targets(real, global_opts, verb, operands):
    positional = [a for a in operands if not a.startswith("-")]
    if verb == "clone":
        return [p for p in positional if _SCHEME.match(p) or _HOST_PATH.match(p)]
    if verb == "archive":
        # Only --remote reaches the network; a local archive has no targets
        # and must not fall through to the origin check below.
        for i, arg in enumerate(operands):
            if arg == "--remote" and i + 1 < len(operands):
                return [operands[i + 1]]
            if arg.startswith("--remote="):
                return [arg.split("=", 1)[1]]
        return []
    if verb == "submodule":
        sub = positional[0] if positional else None
        if sub not in _SUBMODULE_NETWORK_SUBCOMMANDS:
            # status, summary, init and friends stay local.
            return []
        urls = [p for p in positional[1:] if _SCHEME.match(p) or _HOST_PATH.match(p)]
        if urls or sub in ("add", "set-url"):
            # add/set-url carry their URL; without one they are malformed
            # and the real git errors out below.
            return urls
        # update/sync/foreach consult configured URLs: approximate with the
        # origin check below, as for a bare fetch.
    targets = []
    for index, name in enumerate(positional):
        url = _remote_url(real, global_opts, name)
        if url is not None:
            targets.append(url)
        elif _SCHEME.match(name) or _SCP.match(name) or (index == 0 and _HOST_PATH.match(name)):
            # Only the first positional can be the remote: later ones are
            # refspecs, so a bare host:path matches there but a
            # HEAD:refs/... refspec never does.
            targets.append(name)
    if not targets:
        url = _remote_url(real, global_opts, "origin")
        if url is not None:
            targets.append(url)
    return targets


def git_main(argv):
    """argv: LOG REAL_GIT ARGS... Refuse external network git, exec the rest."""
    log, real, *args = argv
    global_opts, rest = _split_global(args)
    if rest and rest[0] in GIT_NETWORK_VERBS:
        targets = _git_targets(real, global_opts, rest[0], rest[1:])
        if any(_is_external_url(t) for t in targets):
            call = _shown(["git", *args])
            record(call, log)
            sys.stderr.write(f"korapy suite: blocked external git call: {call}\n")
            return 1
    os.execv(real, [real, *args])
    return 1


# --- sockets ---------------------------------------------------------------


def _loopback(host):
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _external_address(address, call):
    if not isinstance(address, tuple) or not address:
        return False
    host = address[0]
    if _loopback(host):
        return False
    port = address[1] if len(address) > 1 else ""
    record(f"socket {call} {host}:{port}")
    return True


def _patch_sockets():
    _real["connect"] = socket.socket.connect
    _real["connect_ex"] = socket.socket.connect_ex
    _real["sendto"] = socket.socket.sendto
    _real["create_connection"] = socket.create_connection
    _real["getaddrinfo"] = socket.getaddrinfo

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and _external_address(
            address, "connect"
        ):
            raise OSError(errno.ENETUNREACH, _REFUSED)
        return _real["connect"](self, address)

    def connect_ex(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and _external_address(
            address, "connect_ex"
        ):
            return errno.ENETUNREACH
        return _real["connect_ex"](self, address)

    def sendto(self, data, *args):
        # sendto(data, address) or sendto(data, flags, address).
        address = args[-1] if args else None
        if self.family in (socket.AF_INET, socket.AF_INET6) and _external_address(
            address, "sendto"
        ):
            raise OSError(errno.ENETUNREACH, _REFUSED)
        return _real["sendto"](self, data, *args)

    def create_connection(address, *args, **kwargs):
        if _external_address(address, "create_connection"):
            raise OSError(errno.ENETUNREACH, _REFUSED)
        return _real["create_connection"](address, *args, **kwargs)

    def getaddrinfo(host, port, *args, **kwargs):
        # A bare DNS lookup otherwise bypasses the connect guard. Only
        # loopback (and None, a server bind) goes to the real resolver.
        if host and not _loopback(host):
            record(f"socket getaddrinfo {host}:{port}")
            raise OSError(errno.ENETUNREACH, _REFUSED)
        return _real["getaddrinfo"](host, port, *args, **kwargs)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.socket.sendto = sendto
    socket.create_connection = create_connection  # ty: ignore[invalid-assignment]
    socket.getaddrinfo = getaddrinfo  # ty: ignore[invalid-assignment]


def _patch_sqlite():
    """Count the in-memory databases: they hold no descriptor to notice."""
    import sqlite3  # here, so that the git wrapper does not pay for it

    _real["sqlite"] = sqlite3.connect

    def connect(database, *args, **kwargs):
        global _memory_databases
        conn = _real["sqlite"](database, *args, **kwargs)
        name = os.fsdecode(database)
        # A file whose name matches only costs one needless collection.
        if not name or ":memory:" in name or "mode=memory" in name:
            _memory_databases += 1
        return conn

    sqlite3.connect = connect  # ty: ignore[invalid-assignment]


# --- shims -----------------------------------------------------------------


def _write_script(path, body):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)


# Shell predicate for the git shim's fast path: true when argv names only
# absolute local paths, so the shim can skip the Python helper. Anything
# else (a URL, scp-like or host:path remote, a relative path, a remote
# name, a refspec, or no operand at all, where the configured remote would
# decide) returns false and still goes through the guard. A colon anywhere
# refuses the fast path outright: every network spelling carries one.
_LOCAL_ONLY_SH = """\
_korapy_git_local_only() {
  for _korapy_git_a in "$@"; do
    case "$_korapy_git_a" in
      *:* ) return 1 ;;
    esac
  done
  _korapy_git_skip=0
  _korapy_git_seen=0
  _korapy_git_hit=0
  for _korapy_git_a in "$@"; do
    if [ "$_korapy_git_skip" = 1 ]; then
      _korapy_git_skip=0
      continue
    fi
    if [ "$_korapy_git_seen" = 0 ]; then
      case "$_korapy_git_a" in
        -C|-c|--git-dir|--work-tree|--namespace) _korapy_git_skip=1 ;;
        -*) ;;
        *) _korapy_git_seen=1 ;;
      esac
    else
      case "$_korapy_git_a" in
        -*) ;;
        /*) _korapy_git_hit=1 ;;
        *) return 1 ;;
      esac
    fi
  done
  [ "$_korapy_git_hit" = 1 ]
}
"""


def _tool_shim(tool, log):
    # The arguments can hold environment values, so only the helper prints
    # them. When it cannot run, the shell still records the tool's name.
    helper = os.path.abspath(__file__)
    return (
        f"{shlex.quote(sys.executable)} {shlex.quote(helper)} {_BLOCKED} "
        f'{shlex.quote(log)} {tool} "$@" && exit 1\n'
        f"printf '%s\\t%s\\n' \"${{{CALLER_ENV}:-<no-test>}}\" {tool} >> {shlex.quote(log)}\n"
        f"printf 'korapy suite: blocked external call: %s\\n' {tool} >&2\n"
        "exit 1\n"
    )


def _git_shim(log, real):
    helper = os.path.abspath(__file__)
    return (
        _LOCAL_ONLY_SH + 'case " $* " in\n'
        '  *" push "* | *" fetch "* | *" pull "* | *" ls-remote "* | *" clone "*'
        ' | *" archive "* | *" submodule "*)'
        '    if _korapy_git_local_only "$@"; then\n'
        f'      exec {shlex.quote(real)} "$@"\n'
        "    fi\n"
        f"    exec {shlex.quote(sys.executable)} {shlex.quote(helper)} "
        f'{shlex.quote(log)} {shlex.quote(real)} "$@" ;;\n'
        "esac\n"
        f'exec {shlex.quote(real)} "$@"\n'
    )


def _outside_guard_path():
    return os.pathsep.join(
        p for p in os.environ.get("PATH", "").split(os.pathsep) if _ROOT_PREFIX not in p
    )


# --- leaks -----------------------------------------------------------------


#: The warnings about a handle that holds a descriptor: a file, a socket, a
#: database, or a named temp file. An in-memory database holds none, so
#: ``_patch_sqlite`` counts those. Any other leak without a descriptor shows
#: nothing that would tie it to the test that made it.
_OPEN_HANDLE = re.compile(r"unclosed|Implicitly cleaning up <_TemporaryFileWrapper")


def _open_fds():
    """The descriptors this process holds open."""
    return set(os.listdir("/dev/fd"))


def _run_closing(real_run, case, result):
    """Run ``case``, then fail it by name when it left a file or a database open.

    Python warns about an unclosed handle when it frees it, on whatever
    stderr is current then, so a leak surfaces in an unrelated test. Here the
    warnings are recorded, and the handles are freed before the next test
    starts: the attributes the test set on its case go, then the collector
    takes the cycles. It runs only when a new descriptor is open or the test
    opened an in-memory database, because a collection after every test slows
    the suite.

    Limits: databases warn from Python 3.13; named temp files warn on 3.14,
    not on 3.13 and older. A handle that outlives its test, in a module global
    or a running thread, fails the later test in which it is freed. A cycle
    whose handle reuses the number of a descriptor the test closed is missed.
    """
    global _frozen
    if not _frozen:
        # Discovery is over, so every loaded module lives for the whole run:
        # keep them out of the collections below, which are then cheap.
        _frozen = True
        gc.collect()
        gc.freeze()
    leaks = []
    with warnings.catch_warnings():
        show = warnings.showwarning

        def record_leak(message, category, filename, lineno, file=None, line=None):
            if issubclass(category, ResourceWarning) and _OPEN_HANDLE.match(str(message)):
                leaks.append(f"{message} (freed at {filename}:{lineno})")
            else:
                show(message, category, filename, lineno, file, line)

        warnings.simplefilter("always", ResourceWarning)
        warnings.showwarning = record_leak  # ty: ignore[invalid-assignment]
        before = set(vars(case))
        fds = _open_fds()
        databases = _memory_databases
        returned = real_run(case, result)
        for name in set(vars(case)) - before:
            delattr(case, name)
        if _memory_databases != databases or _open_fds() - fds:
            gc.collect()
    outcome = result if result is not None else returned
    if leaks and outcome is not None:
        shown = "\n".join(f"  {leak}" for leak in leaks)
        try:
            raise AssertionError(f"the test left {len(leaks)} handle(s) open:\n{shown}")
        except AssertionError:
            # The case has stopped, so a buffering result has already put the
            # real stdout back and would fail reading its buffer.
            buffered, outcome.buffer = outcome.buffer, False
            outcome.addFailure(case, sys.exc_info())
            outcome.buffer = buffered
    return returned


# --- install ---------------------------------------------------------------


class ExternalCallCheck(unittest.TestCase):
    """Carrier for the run-level failure reported by ``report``."""

    def test_no_external_calls(self):
        """Never run: the failure is attached by ``report``."""


def report(result):
    """Fail ``result`` when any external call was recorded during the run."""
    global _checked
    _checked = True
    offenders = read_offenders()
    if not offenders:
        return
    try:
        raise AssertionError(_failure_message(offenders))
    except AssertionError:
        result.addFailure(ExternalCallCheck("test_no_external_calls"), sys.exc_info())


def _fallback(root):
    """Fail the process for runners that never reached ``report``."""
    if _checked:
        return
    offenders = read_offenders()
    if offenders:
        sys.stdout.flush()
        sys.stderr.write(_failure_message(offenders) + "\n")
        sys.stderr.flush()
        shutil.rmtree(root, True)
        os._exit(1)


def install():
    """Install shims, PATH, socket guard and per-test attribution; return the log path."""
    global _LOG
    root = tempfile.mkdtemp(prefix=_ROOT_PREFIX)
    _LOG = os.path.join(root, "calls.log")
    open(_LOG, "w", encoding="utf-8").close()
    shim_dir = os.path.join(root, "bin")
    os.mkdir(shim_dir)
    for tool in SHIM_TOOLS:
        _write_script(os.path.join(shim_dir, tool), _tool_shim(tool, _LOG))
    real_git = shutil.which("git", path=_outside_guard_path())
    if real_git:
        _write_script(os.path.join(shim_dir, "git"), _git_shim(_LOG, real_git))
    os.environ["PATH"] = shim_dir + os.pathsep + os.environ.get("PATH", "")
    _patch_sockets()
    _patch_sqlite()

    real_run = unittest.TestCase.run

    def run(self, result=None):
        os.environ[CALLER_ENV] = self.id()
        try:
            return _run_closing(real_run, self, result)
        finally:
            os.environ.pop(CALLER_ENV, None)

    unittest.TestCase.run = run
    # atexit runs last-registered first: the fallback must run before the
    # rmtree, so it is registered after it.
    atexit.register(shutil.rmtree, root, True)
    atexit.register(_fallback, root)
    return _LOG


if __name__ == "__main__":
    # As a script, only the directory of this file is on the path.
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))
    if sys.argv[1:2] == [_BLOCKED]:
        sys.exit(blocked_main(sys.argv[2:]))
    sys.exit(git_main(sys.argv[1:]))
