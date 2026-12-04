"""Build the TUI binary: native cargo for a person, Docker as fallback.

`make tui` runs this module. It builds natively with cargo when cargo is
on PATH (`DOCKER=1` or no cargo falls back to the Docker build), prints
what it is doing with the elapsed time, copies the binary to
`tui/target/korapy-tui` atomically, and prints the built-for pair the
binary reports. A person's run never queues: the Makefile takes a lane
slot only for runs with the lane switch set, so this module never
touches the lane itself. The named Docker build contexts arrive as
argv from the Makefile's `TUI_BUILD_CONTEXTS`, the one place listing
them; anything else on the command line is a usage error.

Pure core, thin seams: `plan` and `needs_fetch` are pure decisions over
plain data, and every subprocess goes through the injected `run` seam
(`argv, cwd, capture` to a `Proc` with the exit and the captured output).
Tests inject fakes there; the file copies use the real filesystem in a
temp tree.
"""

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

#: The installed binary name, shared by both build paths.
BINARY_NAME = "korapy-tui"

#: The Docker tag the fallback build retags, like the Makefile did.
IMAGE_TAG = "korapy-tui:local"

#: Where the image stage exports the release binary.
IN_IMAGE_PATH = "/repo/korapy-tui"

#: Offline-build output fragments that mean the crate cache is
#: incomplete, so one network fetch may fix the build. Anything else is
#: a real build error the fetch must not paper over.
OFFLINE_MARKERS = (
    "offline",
    "failed to download",
    "no matching package",
    "not in the cache",
    "could not be downloaded",
)


@dataclass(frozen=True)
class Proc:
    """One finished command: its exit code and its captured output."""

    exit: int
    out: str


def live_run(argv: list[str], cwd: str, capture: bool) -> Proc:
    """Run one build command: stream it, or capture its output.

    A streamed command inherits stdio so cargo and docker print their
    own progress with no silence; a captured command returns its
    combined output for a decision or a print.
    """
    if not capture:
        proc = subprocess.run(argv, cwd=cwd)
        return Proc(proc.returncode, "")
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    return Proc(proc.returncode, (proc.stdout or "") + (proc.stderr or ""))


def live_which(name: str) -> str | None:
    """The PATH lookup for one program, or None when it is absent."""
    return shutil.which(name)


def want_docker(env: Mapping[str, str]) -> bool:
    """Whether the Docker build is forced: only `DOCKER=1` forces it."""
    return env.get("DOCKER") == "1"


def plan(env: Mapping[str, str], which: Callable[[str], str | None]) -> str:
    """`native` or `docker` for this environment and PATH.

    `DOCKER=1` forces Docker; otherwise cargo on PATH builds natively
    and its absence falls back to Docker.
    """
    if want_docker(env):
        return "docker"
    if which("cargo") is None:
        return "docker"
    return "native"


def needs_fetch(output: str) -> bool:
    """Whether offline output asks for one network fetch of the crates."""
    lowered = output.casefold()
    return any(marker in lowered for marker in OFFLINE_MARKERS)


def _say(text: str) -> None:
    print(text, flush=True)


def _err(text: str) -> None:
    print(text, file=sys.stderr)


def _image_id(run: Callable[[list[str], str, bool], Proc], root: str) -> str:
    """The ID the `korapy-tui:local` tag points to now, or "" when none."""
    proc = run(["docker", "image", "inspect", IMAGE_TAG, "--format", "{{.Id}}"], root, True)
    return proc.out.strip() if proc.exit == 0 else ""


def _copy_in_place(src: str, dest: str) -> None:
    """Copy `src` to `dest` atomically through a same-dir temp file."""
    tmp = dest + ".tmp"
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _remove_tmp(dest: str) -> None:
    try:
        os.unlink(dest + ".tmp")
    except OSError:
        pass


def _build_args(locked: bool) -> list[str]:
    args = ["cargo", "build"]
    if locked:
        args.append("--locked")
    args.extend(["--offline", "--release"])
    return args


def build_native(
    env: Mapping[str, str],
    root: str,
    run: Callable[[list[str], str, bool], Proc],
) -> int:
    """Build with cargo and install the binary; the tool's exit on failure."""
    tui = os.path.join(root, "tui")
    release = os.path.join(tui, "target", "release", BINARY_NAME)
    out = os.path.join(tui, "target", BINARY_NAME)
    _say("tui: building natively with cargo")
    lock = os.path.join(tui, "Cargo.lock")
    if os.path.isfile(lock):
        probe = run(
            ["cargo", "metadata", "--locked", "--offline", "--format-version", "1"], tui, True
        )
        if probe.exit != 0 and needs_fetch(probe.out):
            _say("tui: the crate cache is incomplete, fetching crates over the network once")
            fetched = run(["cargo", "fetch"], tui, False)
            if fetched.exit != 0:
                _err("tui: cargo fetch failed")
                return fetched.exit
        args = _build_args(locked=True)
    else:
        _say("tui: no Cargo.lock, fetching crates over the network once")
        fetched = run(["cargo", "fetch"], tui, False)
        if fetched.exit != 0:
            _err("tui: cargo fetch failed")
            return fetched.exit
        args = _build_args(locked=False)
    built = run(args, tui, False)
    if built.exit != 0:
        _err("tui: cargo build failed")
        _remove_tmp(out)
        return built.exit
    try:
        _copy_in_place(release, out)
    except OSError as err:
        _err(f"tui: cannot install the binary: {err}")
        return 1
    return 0


def build_docker(
    reason: str,
    root: str,
    run: Callable[[list[str], str, bool], Proc],
    contexts: list[str],
) -> int:
    """Build in Docker and extract the binary; the tool's exit on failure.

    `contexts` is the argv the Makefile passed (its `TUI_BUILD_CONTEXTS`
    verbatim), spliced into the build command unchanged.
    """
    _say(f"tui: building in Docker ({reason})")
    out = os.path.join(root, "tui", "target", BINARY_NAME)
    tmp = out + ".tmp"
    prev = _image_id(run, root)
    build = run(
        [
            "docker",
            "buildx",
            "build",
            "-f",
            "tui/Dockerfile",
            "--load",
            *contexts,
            "--target",
            "build",
            "-t",
            IMAGE_TAG,
            "tui",
        ],
        root,
        False,
    )
    code = build.exit
    if code == 0:
        new = _image_id(run, root)
        if prev and new and new != prev:
            removed = run(["docker", "image", "rm", prev], root, True)
            if removed.exit != 0:
                _say(f"tui: leaving previous image {prev} in place")
    else:
        _err("tui: docker build failed")
        _remove_tmp(out)
        return code
    try:
        os.makedirs(os.path.join(root, "tui", "target"), exist_ok=True)
    except OSError as err:
        _err(f"tui: cannot make tui/target: {err}")
        return 1
    created = run(["docker", "create", IMAGE_TAG], root, True)
    if created.exit != 0 or not created.out.strip():
        _err("tui: docker create failed")
        _remove_tmp(out)
        return created.exit or 1
    cid = created.out.strip()
    copied = run(["docker", "cp", f"{cid}:{IN_IMAGE_PATH}", tmp], root, False)
    run(["docker", "rm", cid], root, True)
    if copied.exit != 0:
        _err("tui: docker cp failed")
        _remove_tmp(out)
        return copied.exit
    try:
        os.replace(tmp, out)
    except OSError as err:
        _err(f"tui: cannot install the binary: {err}")
        _remove_tmp(out)
        return 1
    return 0


def print_built_for(root: str, run: Callable[[list[str], str, bool], Proc]) -> int:
    """Print the installed binary's built-for pair; nonzero when it fails."""
    out = os.path.join(root, "tui", "target", BINARY_NAME)
    proc = run([out, "--version"], root, True)
    line = proc.out.strip().splitlines()
    if proc.exit != 0 or not line or not line[0].strip():
        _err("tui: the built binary failed --version")
        return 1
    _say(line[0].strip())
    return 0


def parse_contexts(argv: list[str]) -> list[str] | None:
    """The `--build-context SPEC` pairs from argv, or None when malformed.

    Pure: only even-length runs of `--build-context SPEC` pairs parse,
    so a stray flag fails closed as a usage error instead of reaching
    the Docker command.
    """
    if len(argv) % 2:
        return None
    for index in range(0, len(argv), 2):
        if argv[index] != "--build-context" or not argv[index + 1]:
            return None
    return list(argv)


def usage() -> int:
    _err("usage: python -m korapy.tuibuild [--build-context SPEC ...]")
    return 4


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    root: str | None = None,
    run: Callable[[list[str], str, bool], Proc] | None = None,
    which: Callable[[str], str | None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> int:
    """Build the TUI and print the pair; see the module docstring."""
    args = list(sys.argv[1:] if argv is None else argv)
    contexts = parse_contexts(args)
    if contexts is None:
        return usage()
    resolved_env = env if env is not None else os.environ
    resolved_root = root if root is not None else os.getcwd()
    resolved_run = run if run is not None else live_run
    resolved_which = which if which is not None else live_which
    resolved_clock = monotonic if monotonic is not None else time.monotonic
    if not os.path.isfile(os.path.join(resolved_root, "tui", "Cargo.toml")):
        _err("tui: no tui/Cargo.toml under this directory")
        return 4
    start = resolved_clock()
    mode = plan(resolved_env, resolved_which)
    if mode == "native":
        code = build_native(resolved_env, resolved_root, resolved_run)
    elif want_docker(resolved_env):
        code = build_docker("DOCKER=1", resolved_root, resolved_run, contexts)
    else:
        code = build_docker("cargo is not on PATH", resolved_root, resolved_run, contexts)
    if code != 0:
        return code
    code = print_built_for(resolved_root, resolved_run)
    if code != 0:
        return code
    elapsed = resolved_clock() - start
    _say(f"tui: built tui/target/{BINARY_NAME} in {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
