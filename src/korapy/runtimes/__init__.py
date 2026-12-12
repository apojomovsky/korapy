"""Agent runtime adapters: how korapy launches, resumes and reads each runtime.

One adapter per runtime, and korapy supports one major version of each at a
time (AGENTS.md, "One version of each runtime"). `omp` and `muse`
are the two adapters; `get` returns one by name, and `record`/`recorded`
keep the runtime a session started on, so a resume uses the same runtime
(`recorded_or_none` is the raw read, None when no record names one).

Every adapter writes only into the session directory it is given. It never
writes a user's home config (`~/.omp/`, `~/.config/muse/`); it reads the
muse session logs under `~/.local/share/muse/sessions/`; each launch gets
a full per-launch overlay instead.

Binaries: each adapter resolves its binary once per process, from PATH,
else beside the running korapy executable, else its usual install
location under the home directory when that exists. A unit inherits
the user manager's thin PATH (no per-user bin dir), so the middle
step is what keeps a unit working where a shell works. A binary
missing everywhere raises `FileNotFoundError` naming the bare
executable only, never a path.
"""

import os
import shutil
import sys
from typing import Protocol

from korapy import paths

#: The session file that names the runtime a session was launched on.
RUNTIME_FILE = "runtime"
#: A session with no recorded runtime was launched on omp.
DEFAULT_RUNTIME = "omp"
NAMES = ("omp", "muse")
#: Runtimes korapy no longer ships. Naming one in any config is a
#: configuration error (exit 4) with REMOVED_MESSAGE; re-adding one is
#: a new adapter ticket.
REMOVED = ("opencode",)
REMOVED_MESSAGE = "opencode support was removed; re-adding it is a new adapter ticket"
#: Runtimes that silently run their own default model when the profile
#: declares no model chain. A missing `[models.default]` chain on one of
#: these warns in the doctor and earns a placeholder from `init` instead
#: of failing: every launch and resume would otherwise bill a model
#: nobody chose. A runtime that refuses a model-less run never joins.
DEFAULT_MODEL_RUNTIMES = frozenset({"muse"})
#: The run time limit handed to a runtime that takes one.
DEFAULT_MAX_TIME = "3h"


class UnknownRuntime(ValueError):
    """A runtime name korapy does not support (exit 4, usage error)."""


#: The runtime a session with no recorded runtime ran on: sessions record
#: their runtime at launch, and only sessions from before recording read
#: this. New launches resolve their runtime from the resolved profile.
#: `get` is where a profile's runtime name is checked.


def check_prompt(prompt):
    """Refuse a prompt a runtime would read as a flag: it is the last argument."""
    if isinstance(prompt, str) and prompt.startswith("-"):
        raise ValueError("a prompt must not start with '-': a runtime reads it as a flag")
    return prompt


def korapy_bindir() -> str | None:
    """Directory of the running korapy executable, or None when it cannot be told.

    The unit starts korapy by an absolute path, so `sys.argv[0]` names
    its directory; a bare name resolves through PATH, and anything
    else reads as unknown instead of guessed. Best effort: a caller
    that already knows the directory passes it as `extra_dir`.
    """
    argv0 = sys.argv[0] if sys.argv else ""
    if not argv0:
        return None
    if os.path.dirname(argv0):
        return os.path.dirname(os.path.abspath(argv0))
    found = shutil.which(argv0)
    return os.path.dirname(found) if found else None


def resolve_binary(name, *, extra_dir=None) -> str:
    """The executable for runtime `name`: PATH, then beside korapy, then home.

    `shutil.which` wins first, so a shell PATH and a fixed unit PATH
    agree. When the bare name is not on PATH, the next place is the
    korapy executable's own directory (`extra_dir`, defaulting to the
    running executable through `korapy_bindir`), so a unit with a thin
    PATH still works where korapy and the runtime share an install
    dir; then the usual per-user install location. A candidate counts
    only when it is an executable file. Everything missing raises
    `FileNotFoundError` naming the bare executable only: the note is
    safe to serve, with no environment value or home path in it.
    """
    found = shutil.which(name)
    if found:
        return found
    if extra_dir is None:
        extra_dir = korapy_bindir()
    candidates = []
    if extra_dir:
        candidates.append(os.path.join(extra_dir, name))
    candidates.append(os.path.expanduser(os.path.join("~", ".local", "bin", name)))
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise FileNotFoundError(f"{name} not found on PATH")


class Runtime(Protocol):
    """What the rest of korapy asks of a runtime adapter."""

    name: str
    #: Exact process names that run on this adapter (`comm`, an `argv[0]`
    #: basename, or the head of a rewritten process title). `coord`
    #: reads these to name the holder's runtime, so the mapping lives
    #: with the adapter it names, never a second table.
    process_names: tuple[str, ...]

    def argv(
        self,
        session_dir: str,
        prompt: str,
        *,
        model: str | None = None,
        resume: str | None = None,
        max_time: str = DEFAULT_MAX_TIME,
        reviewer: bool = False,
    ) -> list[str]:
        """The command line for one headless run. `resume` is a `resume_handle`."""
        ...

    def env(self, session_dir: str) -> dict[str, str]:
        """Environment entries the run needs, on top of the unit's own."""
        ...

    def write_config(self, session_dir: str, config: dict) -> None:
        """Write the per-launch config into `session_dir`, never a home config."""
        ...

    def with_models(self, config: dict, chains: dict) -> dict:
        """`config` with the live chains laid over it, for the per-launch overlay."""
        ...

    def resume_handle(self, session_dir: str) -> str | None:
        """The newest session file or id in `session_dir`, or None."""
        ...

    def activity_file(self, session_dir: str) -> str | None:
        """The file tail reads for this session's activity, or None."""
        ...

    def options_schema(self) -> dict:
        """Allowed profile option key to its type, one-line meaning and,
        optionally, its allowed values as a third tuple element."""
        ...


def get(name: str) -> Runtime:
    """The adapter for `name`; UnknownRuntime for anything else."""
    from korapy.runtimes import muse, omp

    if name in REMOVED:
        raise UnknownRuntime(REMOVED_MESSAGE)
    adapters = {"omp": omp.RUNTIME, "muse": muse.RUNTIME}
    if name not in adapters:
        raise UnknownRuntime(f"unknown runtime {name!r}: want one of {', '.join(NAMES)}")
    return adapters[name]


def record(session_dir: str, name: str) -> None:
    """Write `name` as the runtime of the session in `session_dir`."""
    get(name)
    paths.ensure_dir(session_dir)
    paths.atomic_write_text(os.path.join(session_dir, RUNTIME_FILE), name + "\n")


def recorded_or_none(session_dir: str) -> str | None:
    """The recorded runtime name of one session dir, else None.

    The one reader for the runtime record: a missing file, an
    unreadable file, and a blank record are all no record (None),
    so callers never re-implement the open-and-strip. What the name
    means (valid adapter, removed runtime, default) stays with
    `get` and `recorded`.
    """
    try:
        with open(os.path.join(session_dir, RUNTIME_FILE), encoding="utf-8") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def recorded(session_dir: str) -> str:
    """The runtime the session was launched on; omp when none was recorded."""
    return recorded_or_none(session_dir) or DEFAULT_RUNTIME
