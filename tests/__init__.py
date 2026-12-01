"""Suite-wide guards: no test reaches the outside world or real state.

Installed at import, so every runner (discover, -k, named modules) is
covered: `suiteguard` puts failing shims for the external CLIs first on PATH,
refuses network git against non-local remotes and non-loopback sockets, and
`load_tests` fails the run on any recorded call. Every tempfile fixture lands
in one per-run root, and the state and session roots point at empty per-run
dirs, so no test can read or dirty the machine's real fleet.
`HOME` and the XDG base dirs point at per-run dirs under that root too,
with a minimal global gitconfig (suite identity, a fixed default branch,
no hooks) and the system gitconfig ignored, so no test reads the user's
real sessions or git setup.
"""

import atexit
import os
import shutil
import tempfile
import unittest

from . import suiteguard

suiteguard.install()

#: Minimum free bytes a tmpfs base must offer before the suite trusts it
#: with its temp root: below this, fall back to the default temp dir.
MIN_TMPFS_FREE_BYTES = 1 << 30


def _parse_mounts(text):
    """{mount point: (fstype, options)} for /proc/mounts-style text.

    One pure parse: every mount fact (type and options) comes from this
    one helper, so `noexec` and fstype can never disagree about a mount.
    """
    mounts = {}
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) >= 4:
            mounts[fields[1].replace("\\040", " ")] = (fields[2], tuple(fields[3].split(",")))
    return mounts


def _mount_attrs(path, mounts):
    """(fstype, options) of the deepest mount point at or above `path`."""
    best, found = "", ("", ())
    for mount, attrs in mounts.items():
        candidate = mount.rstrip("/") or "/"
        if path == candidate or path.startswith(candidate.rstrip("/") + "/") or candidate == "/":
            if len(candidate) > len(best):
                best, found = candidate, attrs
    return found


def _fstype(path, mounts):
    """The fstype of the deepest mount point at or above `path`."""
    return _mount_attrs(path, mounts)[0]


def _tmpfs_candidates(env=None):
    """Tmpfs bases the suite prefers, in order: shared memory first."""
    env = os.environ if env is None else env
    bases = ["/dev/shm"]
    runtime = env.get("XDG_RUNTIME_DIR")
    if runtime:
        bases.append(runtime)
    return bases


def choose_tmp_base(entries):
    """The first executable tmpfs entry with room, else None. Pure.

    `entries` are `(path, fstype, free_bytes, options)` in preference
    order; `free_bytes` None means unmeasurable, which never wins, and
    a `noexec` mount never wins either: fixtures execute from the temp
    root, so a non-executing tmpfs fails far from its cause.
    """
    for path, fstype, free, options in entries:
        if (
            fstype == "tmpfs"
            and free is not None
            and free >= MIN_TMPFS_FREE_BYTES
            and "noexec" not in (options or ())
        ):
            return path
    return None


def _suite_tmp_root():
    """The suite temp root: tmpfs where available, else the default.

    Most of the suite wall time is disk syncs in fixture clones, not
    test logic; shared memory (then the per-user runtime dir) removes
    them when it exists, is tmpfs, and has room. Anything else falls
    back to today's default temp dir.
    """
    mounts = {}
    try:
        with open("/proc/mounts", encoding="utf-8") as handle:
            mounts = _parse_mounts(handle.read())
    except OSError:
        pass
    entries = []
    for base in _tmpfs_candidates():
        if not os.path.isdir(base):
            continue
        try:
            free = shutil.disk_usage(base).free
        except OSError:
            free = None
        fstype, options = _mount_attrs(base, mounts)
        entries.append((base, fstype, free, options))
    base = choose_tmp_base(entries)
    if base is None:
        return tempfile.mkdtemp(prefix="korapy-suite-tmp-")
    return tempfile.mkdtemp(prefix="korapy-suite-tmp-", dir=base)


SUITE_TMP_ROOT = _suite_tmp_root()
os.environ["TMPDIR"] = SUITE_TMP_ROOT
tempfile.tempdir = SUITE_TMP_ROOT
atexit.register(shutil.rmtree, SUITE_TMP_ROOT, True)

#: A per-run home: nothing under it existed before the run, so a test
#: that resolves `~` (muse sessions, the omp fallback) stays inside the
#: suite temp root instead of reading the user's real files.
_SUITE_HOME = os.path.join(SUITE_TMP_ROOT, "home")
os.makedirs(_SUITE_HOME, exist_ok=True)
os.environ["HOME"] = _SUITE_HOME

#: The XDG base dirs: per-run dirs under the suite root, so an outer
#: XDG override can never point a resolver at the user's real config,
#: data, state or cache.
for _var, _sub in (
    ("XDG_CONFIG_HOME", "xdg-config"),
    ("XDG_DATA_HOME", "xdg-data"),
    ("XDG_STATE_HOME", "xdg-state"),
    ("XDG_CACHE_HOME", "xdg-cache"),
):
    _dir = os.path.join(SUITE_TMP_ROOT, _sub)
    os.makedirs(_dir, exist_ok=True)
    os.environ[_var] = _dir

#: The suite's global gitconfig: an identity so fixture commits never
#: need one, a fixed default branch, and nothing else (in particular no
#: `core.hooksPath`, no signing): the user's git setup stays unread.
with open(os.path.join(_SUITE_HOME, ".gitconfig"), "w", encoding="utf-8") as _handle:
    _handle.write(
        "[user]\n"
        "\tname = korapy suite\n"
        "\temail = suite@korapy.invalid\n"
        "[init]\n"
        "\tdefaultBranch = master\n"
    )
#: Ignore `/etc/gitconfig` for every git call in the run: with the suite
#: HOME, only the file above decides user-level git state. `clean_env()`
#: preserves this flag, so fixture calls via `clean_env()` skip the
#: system file the same way direct calls do.
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
#: A second global gitconfig would silently replace the file above, so
#: no outer `GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM` survives into the run.
for _var in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
    os.environ.pop(_var, None)

for _var in ("KORAPY_STATE", "KORAPY_SESSIONS", "KORAPY_CONFIG", "KORAPY_CACHE"):
    os.environ[_var] = tempfile.mkdtemp(prefix=_var.lower() + "-")


class _GuardedSuite(unittest.TestSuite):
    """Run the loaded tests, then fail the run if any external call was recorded."""

    def run(self, result, debug=False):
        result = super().run(result, debug)
        suiteguard.report(result)
        return result


def load_tests(loader, standard_tests, pattern):
    here = os.path.dirname(os.path.abspath(__file__))
    return _GuardedSuite(
        [loader.discover(here, pattern=pattern or "test*.py", top_level_dir=os.path.dirname(here))]
    )
