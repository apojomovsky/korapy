"""The clone's merge setup: the mergiraf driver, rerere and zdiff3.

`make setup-hooks` applies it (through `main` below); `korapy doctor`
reports it (through `MergeSetup`, `problems` and `check_row`). The two
sides share every expected value here, so the report agrees with what
the setup writes; the Makefile only points at this module.

The `.gitattributes` file at the repository root routes the languages
mergiraf supports here (Python, TOML, YAML, JSON, Markdown, shell) to
`merge=mergiraf`, and the append-only index to `merge=union`.
Without the driver installed git falls back to its line merge for a
`merge=mergiraf` path, so a contributor without the program still
merges. The driver registration, `rerere.enabled`, `rerere.autoupdate`
and `merge.conflictstyle` live in the clone's git config, which every
worktree of the clone shares.
"""

import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import NamedTuple

from korapy.gitenv import clean_env

#: The driver name, as named by `.gitattributes` and `git config`.
DRIVER_NAME = "mergiraf"

#: The driver command, exactly as registered in the clone's config.
DRIVER_COMMAND = "mergiraf merge --git %O %A %B -s %S -x %X -y %Y -p %P -l %L"

#: The config keys the setup always writes, with the values it writes.
ALWAYS_SETTINGS = (
    ("rerere.enabled", "true"),
    ("rerere.autoupdate", "true"),
    ("merge.conflictstyle", "zdiff3"),
)

#: The config keys the setup writes only when mergiraf is on PATH.
DRIVER_SETTINGS = (
    ("merge.mergiraf.name", DRIVER_NAME),
    ("merge.mergiraf.driver", DRIVER_COMMAND),
)

#: The `.gitattributes` routing lines the doctor expects, in file order.
#: The union line comes last: when several patterns match one path, the
#: later line wins, so the append-only index keeps `merge=union` over
#: the `*.md` routing above it.
ATTRIBUTE_LINES = (
    "*.py merge=mergiraf",
    "*.toml merge=mergiraf",
    "*.yaml merge=mergiraf",
    "*.yml merge=mergiraf",
    "*.json merge=mergiraf",
    "*.md merge=mergiraf",
    "*.sh merge=mergiraf",
    "*.bash merge=mergiraf",
    "docs/README.md merge=union",
)

#: The name of the mergiraf entry in `system_deps.toml`, the one place
#: that records the host program (its probe and install command).
MERGIRAF_DEP_NAME = "mergiraf"


class MergeSetup(NamedTuple):
    """The clone's merge readings, as data. None means unread."""

    driver_value: str | None
    available: bool
    rerere_enabled: str | None
    rerere_autoupdate: str | None
    conflict_style: str | None
    attributes_text: str | None


class MergeRow(NamedTuple):
    """One merge-setup row; `doctor` renders it as a `Check`."""

    name: str
    status: str  # "ok" | "warn"
    detail: str
    fix: str


class SetupError(Exception):
    """The setup cannot run in this directory (exit 4)."""


def missing_routes(attributes_text: str | None) -> tuple[str, ...]:
    """The expected routing lines absent from the attributes text.

    Pure: None (an unreadable `.gitattributes`) reads as every line
    missing, so the row names the restore instead of passing silently.
    """
    if attributes_text is None:
        return ATTRIBUTE_LINES
    present = {
        line.strip()
        for line in attributes_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    return tuple(line for line in ATTRIBUTE_LINES if line not in present)


def misordered_routes(attributes_text: str | None) -> tuple[str, ...]:
    """The expected routing lines sitting out of their file order.

    Pure: later patterns win, so the expected lines must keep their
    `ATTRIBUTE_LINES` relative order; the append-only index in
    particular must stay after the `*.md` routing. The result is every
    expected line outside the longest in-order run, in attribute order;
    None and missing lines read as () here, `missing_routes` reports
    those. Nine lines at most, so the quadratic scan is trivial.
    """
    if attributes_text is None:
        return ()
    lines = [
        line.strip()
        for line in attributes_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    rank = {line: index for index, line in enumerate(ATTRIBUTE_LINES)}
    ordered = [line for line in lines if line in rank]
    runs: dict[str, list[str]] = {}
    for line in ordered:
        run = [line]
        for prev, prev_run in runs.items():
            if rank[prev] < rank[line] and len(prev_run) + 1 > len(run):
                run = [*prev_run, line]
        runs[line] = run
    longest = max(runs.values(), key=len) if runs else []
    return tuple(line for line in ATTRIBUTE_LINES if line in ordered and line not in longest)


def problems(setup: MergeSetup) -> tuple[str, ...]:
    """Every gap between the readings and the expected setup, in order.

    The rerere and conflict-style expectations come from
    `ALWAYS_SETTINGS`, the same tuple the setup writes, so the row can
    never warn against what the setup just wrote.
    """
    expected = dict(ALWAYS_SETTINGS)
    found = []
    if setup.driver_value != DRIVER_COMMAND:
        if setup.driver_value is None:
            found.append("the mergiraf driver is not registered in the clone's git config")
        else:
            found.append(
                "the mergiraf driver in the clone's git config is not the expected command"
            )
    if not setup.available:
        found.append("mergiraf is not on PATH, so merges fall back to the line merge")
    if setup.rerere_enabled != expected["rerere.enabled"]:
        found.append(
            f"rerere.enabled is not {expected['rerere.enabled']} in the clone's git config"
        )
    if setup.rerere_autoupdate != expected["rerere.autoupdate"]:
        found.append(
            f"rerere.autoupdate is not {expected['rerere.autoupdate']} in the clone's git config"
        )
    if setup.conflict_style != expected["merge.conflictstyle"]:
        found.append(
            f"merge.conflictstyle is not {expected['merge.conflictstyle']} in the clone's git config"
        )
    missing = missing_routes(setup.attributes_text)
    if missing:
        if setup.attributes_text is None:
            found.append("the .gitattributes routing is unreadable in this clone")
        else:
            found.append(f".gitattributes is missing {len(missing)} routing line(s)")
    misordered = misordered_routes(setup.attributes_text)
    if misordered:
        found.append(
            f".gitattributes has {len(misordered)} routing line(s) out of order"
            " (later patterns win)"
        )
    return tuple(found)


def check_row(setup: MergeSetup) -> MergeRow:
    """The one `merge-setup` row: ok when everything is active, else warn.

    Never fails: a missing driver only falls back to the line merge,
    and a missing rerere or routing only loses automatic resolutions,
    so every gap warns; routing gaps name the version-control restore
    first, every fix runs `make setup-hooks`.
    """
    gaps = problems(setup)
    if not gaps:
        return MergeRow(
            "merge-setup",
            "ok",
            "the mergiraf driver, the .gitattributes routing, rerere and zdiff3 are active",
            "",
        )
    missing = missing_routes(setup.attributes_text)
    misordered = misordered_routes(setup.attributes_text)
    if setup.attributes_text is None:
        fix = (
            "run `git checkout -- :/.gitattributes` to restore the routing,"
            " then run `make setup-hooks`"
        )
    elif missing or misordered:
        fix = (
            "restore the .gitattributes routing lines from version control"
            " (a line is missing or out of order), then run `make setup-hooks`"
        )
    else:
        fix = "run `make setup-hooks`, then run `korapy doctor` again"
    return MergeRow("merge-setup", "warn", "; ".join(gaps), fix)


def _read_config(
    git: Callable[[Sequence[str], str], object | None], key: str, cwd: str
) -> str | None:
    """One clone-local `git config --get` value, None when unset or unreadable.

    The setup writes clone-local keys, so the reading scopes to `--local`:
    a global registration must not report ok for this clone.
    """
    try:
        proc = git(["config", "--local", "--get", key], cwd)
    except Exception:
        return None
    if proc is None or getattr(proc, "returncode", 1) != 0:
        return None
    return (getattr(proc, "stdout", "") or "").strip() or None


def driver_available() -> bool:
    """Whether mergiraf resolves, through its `system_deps.toml` entry.

    The entry owns the probe and the fallback paths, so this never
    hard-codes how the program is found; it only asks. Anything the
    entry cannot load reads as unavailable, never a traceback.
    """
    try:
        from korapy import deps as _deps

        entries = [entry for entry in _deps.load() if entry.name == MERGIRAF_DEP_NAME]
    except Exception:
        return False
    if not entries:
        return False
    try:
        return _deps.check(entries[0], _deps.run_probe).ok
    except Exception:
        return False


def load(
    git: Callable[[Sequence[str], str], object | None],
    cwd: str,
    available_fn: Callable[[], bool] = driver_available,
) -> MergeSetup | None:
    """The clone's merge readings for `cwd`, or None outside a git clone.

    Read-only: five clone-local `git config --get` reads plus one
    `.gitattributes` file read. A git that cannot run, or a directory
    that is not a clone, reads as None (the doctor then carries no
    row); a directory that rev-parse rejects but that still holds a
    `.git` or `.gitattributes` marker reads as an all-None reading, so
    the row warns as unreadable instead of vanishing; any other single
    unreadable value reads as None inside a reading.
    """
    try:
        proc = git(["rev-parse", "--show-toplevel"], cwd)
    except Exception:
        proc = None
    if proc is None or getattr(proc, "returncode", 1) != 0:
        if not (
            os.path.exists(os.path.join(cwd, ".git"))
            or os.path.exists(os.path.join(cwd, ".gitattributes"))
        ):
            return None
        try:
            available = bool(available_fn())
        except Exception:
            available = False
        return MergeSetup(None, available, None, None, None, None)
    root = (getattr(proc, "stdout", "") or "").strip()
    if not root:
        return None
    try:
        available = bool(available_fn())
    except Exception:
        available = False
    try:
        with open(os.path.join(root, ".gitattributes"), encoding="utf-8") as handle:
            attributes_text: str | None = handle.read()
    except OSError:
        attributes_text = None
    return MergeSetup(
        driver_value=_read_config(git, "merge.mergiraf.driver", root),
        available=available,
        rerere_enabled=_read_config(git, "rerere.enabled", root),
        rerere_autoupdate=_read_config(git, "rerere.autoupdate", root),
        conflict_style=_read_config(git, "merge.conflictstyle", root),
        attributes_text=attributes_text,
    )


def production_git(args: Sequence[str], cwd: str) -> object | None:
    """The real git runner for the setup. Only `main` uses it; tests pass a fake."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=clean_env(),
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def setup_repo(
    cwd: str,
    git: Callable[[Sequence[str], str], object | None] = production_git,
    available_fn: Callable[[], bool] = driver_available,
) -> tuple[str, tuple[str, ...], bool]:
    """Register the merge setup in the clone holding `cwd`, idempotently.

    Writes the rerere and conflict-style keys always, and the driver
    keys only when mergiraf is on PATH; each key is written with
    `git config`, a set operation, so running the setup again changes
    nothing. Plain `git config` writes land in the clone's shared
    config, so every worktree of the clone shares them. Returns the
    clone root, the keys written, and whether the driver keys were
    skipped.
    """
    try:
        proc = git(["rev-parse", "--show-toplevel"], cwd)
    except Exception as err:
        raise SetupError(f"cannot find the clone holding {cwd}: {err}") from None
    if proc is None or getattr(proc, "returncode", 1) != 0:
        raise SetupError(f"cannot find the clone holding {cwd}: not a git repository")
    root = (getattr(proc, "stdout", "") or "").strip()
    if not root:
        raise SetupError(f"cannot find the clone holding {cwd}: not a git repository")
    try:
        available = bool(available_fn())
    except Exception as err:
        raise SetupError(f"cannot check for mergiraf: {err}") from None
    keys = list(ALWAYS_SETTINGS)
    skipped = False
    if available:
        keys = list(DRIVER_SETTINGS) + keys
    else:
        skipped = True
    written = []
    for key, value in keys:
        try:
            result = git(["config", key, value], root)
        except Exception as err:
            raise SetupError(f"cannot write {key} in {root}: {err}") from None
        if result is None or getattr(result, "returncode", 1) != 0:
            detail = ""
            if result is not None:
                detail = (getattr(result, "stderr", "") or "").strip()
            suffix = f": {detail}" if detail else ""
            raise SetupError(f"cannot write {key} in {root}{suffix}")
        written.append(key)
    return root, tuple(written), skipped


def main(argv: Sequence[str] | None = None) -> int:
    """Apply the merge setup to the clone holding the cwd.

    Exit 0 on success, 4 on a configuration or usage error (not a git
    clone, an unwritable config): the setup changes the clone, so a
    refusal is a configuration error, never "nothing to do".
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        print("usage: python -m korapy.mergesetup", file=sys.stderr)
        return 4
    try:
        root, written, skipped = setup_repo(os.getcwd())
    except SetupError as err:
        print(f"korapy mergesetup: {err}", file=sys.stderr)
        return 4
    print(f"korapy mergesetup: merge setup registered in {root} ({len(written)} keys)")
    if skipped:
        print("korapy mergesetup: mergiraf is not on PATH, the driver keys were skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
