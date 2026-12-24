"""`korapy disk`: pressure, a reclaim plan, and an opt-in apply.

Plan-only by default. `--apply` removes only the safe `pr-body`,
`session` and hygiene candidates after re-verifying each proof;
worktree reclaim stays with `korapy gc --apply`. Declared
`[hygiene.*]` rules join the plan through `hygiene.plan`; a bad rule
refuses the command with exit 4, never silently doing nothing.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from typing import NamedTuple

from korapy import (
    disk,
    gc,
    gccli,
    gitenv,
    gitrun,
    hygiene,
    paths,
    projects,
    registry,
    settings,
    units,
    worktrees,
)

OK, NOTHING, UNREACHABLE, USAGE = 0, 1, 3, 4


def production_remove(roots):
    """The real destruction seam. Only the CLI builds it.

    `remove(path)` deletes one file or tree inside `roots` (symlinks
    resolved, escapes refused) and raises on anything else.
    """
    real_roots = tuple(os.path.realpath(r) for r in roots)

    def remove(path):
        real = os.path.realpath(path)
        if not disk._inside(real, real_roots):
            raise gc.GcError(f"{path} escapes the declared roots")
        for root in real_roots:
            if real == root:
                raise gc.GcError(f"refusing to remove a declared root: {path}")
        if os.path.islink(path):
            raise gc.GcError(f"refusing to remove a symlink: {path}")
        if os.path.isdir(path):
            shutil.rmtree(path)
        else:
            os.remove(path)

    return remove


#: The hygiene candidate kinds, split out of the disk plan for `hygiene.apply`.
HYGIENE_KINDS = (hygiene.HYGIENE_DIR, hygiene.HYGIENE_SESSION, hygiene.HYGIENE_IMAGE)


class WorktreeListing(NamedTuple):
    """Live worktrees and main clones per repo, for the ticket-keyed rules."""

    pairs: tuple
    mains: tuple
    notes: tuple
    failed: bool


def image_live_tags(root, hrules, listing, *, resolve=None):
    """The `live_tags` set for one ops root's image rules, None when unproven.

    The `hygiene.root_live_tags` assembly over this root's
    worktree listing (the `production_live_tags` seam runs each tag
    script; tests inject a fake). A missing or failed listing reads
    as None, so every image row is kept.
    """
    call = production_live_tags if resolve is None else resolve
    if listing is None or listing.failed:
        pairs, mains = None, ()
    else:
        pairs, mains = listing.pairs, listing.mains
    return hygiene.root_live_tags(root, hrules, mains, pairs, resolve=call)


def to_disk_candidate(row):
    """`row` as a `disk.Candidate`: the plan renders and applies both shapes."""
    return disk.Candidate(
        kind=row.kind, path=row.path, bytes=row.bytes, proof=row.proof, safe=row.safe
    )


def split_candidates(candidates):
    """`(core, hygiene)`: core rows for `disk.apply`, hygiene rows for `hygiene.apply`."""
    core = [c for c in candidates if c.kind not in HYGIENE_KINDS]
    extra = [c for c in candidates if c.kind in HYGIENE_KINDS]
    return core, extra


def production_scan(root):
    """The hygiene seam: immediate entries as `hygiene.DirEntry` rows.

    Sizes reuse the `disk.measure` walk and mtimes the
    `disk.newest_mtime` walk; symlinks are reported, never followed.
    A missing root scans as empty.
    """
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    found = []
    for name in names:
        path = os.path.join(root, name)
        try:
            is_link = os.path.islink(path)
        except OSError:
            continue
        if is_link:
            found.append(
                hygiene.DirEntry(
                    path=path,
                    mtime=disk.newest_mtime(path),
                    size=0,
                    is_symlink=True,
                    realpath=os.path.realpath(path),
                )
            )
            continue
        found.append(
            hygiene.DirEntry(
                path=path,
                mtime=disk.newest_mtime(path),
                size=disk.measure(path),
                is_symlink=False,
                realpath=os.path.realpath(path),
            )
        )
    return found


def ticket_worktrees(root, worktrees_setting, *, run=None):
    """`WorktreeListing` for every repo of the ops root.

    `pairs` is `((worktree path, repo), ...)` from `git worktree list`,
    `mains` the main-clone paths (never candidates). `run` is the git
    seam (`gc.git`); tests inject a fake. Any unreadable repo sets
    `failed`, and the caller keeps every ticket row: a listing that
    cannot prove a worktree is gone proves nothing.
    """
    if run is None:
        run = gc.git
    pairs: list = []
    mains: list = []
    notes: list = []
    failed = False
    try:
        names = settings.repo_names(root)
    except settings.SettingsError as err:
        return WorktreeListing((), (), (str(err),), True)
    for name in names:
        try:
            resolved = settings.load(root=root, repo=name)
            clone = resolved["clone.path"]
        except (settings.SettingsError, KeyError) as err:
            notes.append(f"repo {name}: {err}")
            failed = True
            continue
        clone = settings.abs_clone(root, clone)
        mains.append(os.path.realpath(clone))
        try:
            worktrees.root(os.path.realpath(clone), worktrees_setting)
        except worktrees.WorktreeError as err:
            notes.append(f"repo {name}: {err}")
            failed = True
            continue
        try:
            proc = run(["worktree", "list", "--porcelain"], cwd=clone)
        except Exception as err:  # noqa: BLE001 - an unreachable git keeps everything
            notes.append(f"repo {name}: worktree listing failed ({err})")
            failed = True
            continue
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip() or "git failed"
            notes.append(f"repo {name}: worktree listing failed ({detail})")
            failed = True
            continue
        try:
            listed = list(worktrees.parse_worktree_list(proc.stdout or ""))
        except worktrees.WorktreeError as err:
            notes.append(f"repo {name}: worktree listing failed ({err})")
            failed = True
            continue
        if not all(gitrun.is_exact(path) for path in listed):
            notes.append(f"repo {name}: worktree listing failed (a path is not valid UTF-8)")
            failed = True
            continue
        pairs.extend((path, name) for path in listed)
    return WorktreeListing(tuple(pairs), tuple(mains), tuple(notes), failed)


def docker_run(args):
    """The one docker seam: a CompletedProcess, never raised. Tests inject fakes."""
    return subprocess.run(["docker", *args], capture_output=True, text=True, env=gitenv.clean_env())


def _parse_docker_time(text):
    """Epoch seconds for a `docker images` CreatedAt value, None when unreadable."""
    import datetime

    try:
        stamp, _zone = (text or "").strip().rsplit(" ", 1)
        moment = datetime.datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        return None
    return moment.timestamp()


def _parse_docker_size(text):
    """Bytes for a `docker images` Size value, 0 when unreadable (ordering only)."""
    match = re.match(r"^\s*([\d.]+)\s*([a-zA-Z]*)\s*$", text or "")
    if match is None:
        return 0
    try:
        value = float(match.group(1))
    except ValueError:
        return 0
    unit = match.group(2).lower()
    if unit in ("", "b"):
        return int(value)
    if unit.endswith("ib"):
        base, prefix = 1024, unit[:-2]
    elif unit.endswith("b"):
        base, prefix = 1000, unit[:-1]
    else:
        return 0
    power = {"k": 1, "m": 2, "g": 3, "t": 4, "p": 5}.get(prefix)
    if power is None:
        return 0
    return int(value * base**power)


_IMAGE_FORMAT = "{{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}\t{{.Size}}"
_CONTAINER_FORMAT = "{{.ID}}\t{{.Image}}\t{{.Names}}"


def production_list_images(prefix, *, run=None):
    """The image seam: one `hygiene.ImageEntry` per listed tag, None when unreadable.

    Lists full IDs (`--no-trunc`) so the unreferenced proof matches
    container digests exactly. A missing daemon or a failed listing
    reads as None (every image row is then kept); a malformed line is
    skipped. `run` is the docker seam (`docker_run`); tests inject a
    fake, so no test spawns docker.
    """
    call = docker_run if run is None else run
    try:
        proc = call(
            [
                "images",
                "--no-trunc",
                "--filter",
                f"reference={prefix}:*",
                "--format",
                _IMAGE_FORMAT,
            ]
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    rows = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        repository, tag, image_id, created_at, size = parts
        digest = hygiene._normalize_digest(image_id)
        if not digest:
            continue
        rows.append(
            hygiene.ImageEntry(
                repository=repository.strip(),
                tag=tag.strip(),
                id=digest,
                created=_parse_docker_time(created_at),
                size=_parse_docker_size(size),
            )
        )
    return rows


def production_list_containers(*, run=None):
    """The container seam: one `hygiene.ContainerEntry` per container, None when unreadable.

    Reports full image digests (`--no-trunc`) so the unreferenced
    proof matches image IDs exactly. A missing daemon or a failed
    listing reads as None (every image row is then kept). `run` is
    the docker seam (`docker_run`); tests inject a fake.
    """
    call = docker_run if run is None else run
    try:
        proc = call(["ps", "--no-trunc", "--format", _CONTAINER_FORMAT])
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    rows = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        _cid, image, name = parts
        if not image.strip() or not name.strip():
            continue
        rows.append(hygiene.ContainerEntry(image=image.strip(), name=name.strip()))
    return rows


def _run_tag_script(args):
    """The one tag-script runner: a CompletedProcess, never raised. Tests inject fakes."""
    return subprocess.run(args, capture_output=True, text=True, env=gitenv.clean_env())


def production_live_tags(script, checkouts, *, run=None):
    """Live `repository:tag` set from the project's tag script, None when unproven.

    The one resolver every image plan reads through: `script` runs
    once per checkout path and its first stdout line is that
    checkout's live tag in spaceless `repository:tag` form (for
    example `acme-dev:aa00001`, never the bare tag). A script that
    cannot run, fails, prints no tag, or prints a line that is not
    `repository:tag` for any checkout reads the whole set as None
    (every image row is then kept): a partial live set could name a
    live image safe. `run` is the script seam; tests inject a fake,
    so no test spawns a real script. A checkout list that is empty
    resolves as empty, never as unknown.
    """
    call = _run_tag_script if run is None else run
    tags: set[str] = set()
    for path in checkouts:
        try:
            proc = call([script, path])
        except OSError:
            return None
        if proc.returncode != 0:
            return None
        lines = (proc.stdout or "").splitlines()
        if not lines or not lines[0].strip():
            return None
        tag = lines[0].strip()
        repo, sep, name = tag.partition(":")
        if not sep or not repo or not name:
            return None
        if any(ch.isspace() for ch in tag):
            return None
        tags.add(tag)
    return tags


def production_remove_image(image_id, *, run=None):
    """The image destruction seam. Only the CLI builds it.

    `remove_image(image_id)` runs `docker rmi` naming the ID, never a
    tag and never `--force`: a tag can move to a new image between
    plan and apply, an ID cannot, and the daemon still refuses an
    image a container started using. A failed removal raises, and
    the caller keeps the row with the reason.
    """
    call = docker_run if run is None else run
    proc = call(["rmi", image_id])
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip() or "docker rmi failed"
        raise gc.GcError(f"docker rmi {image_id} failed: {detail}")


def production_live():
    """The live `(repo, number)` tickets, or None when unreadable (keep)."""
    prefixes = {str(settings.REGISTRY["agents.unit_prefix"].default)}
    try:
        prefixes.update(p.unit_prefix for p in projects.load_all())
    except Exception:  # noqa: BLE001 - a broken registration keeps every session
        pass
    try:
        found = set()
        for prefix in prefixes:
            found.update(units.live_tickets(prefix, units.list_units(prefix)))
    except Exception:  # noqa: BLE001 - an unreachable manager keeps every session
        return None
    return found


def production_pr_index(clone):
    """The worktree-phase forge seam: `(index, note)` from `gccli.live_pr_index`.

    The one production reader the reclaim sweep's worktree phase runs
    per clone; tests inject a canned index, so no test reaches the
    forge.
    """
    return gccli.live_pr_index(clone)


def production_gc_rows(root, worktrees_setting):
    """`[(path, proof, planned)]` from `gc.plan` for every repo of the ops root."""
    rows = []
    notes = []
    try:
        names = settings.repo_names(root)
    except settings.SettingsError as err:
        return rows, [str(err)]
    for name in names:
        try:
            resolved = settings.load(root=root, repo=name)
            clone = resolved["clone.path"]
        except settings.SettingsError as err:
            notes.append(f"repo {name}: {err}")
            continue
        clone = settings.abs_clone(root, clone)
        if not os.path.isdir(os.path.join(clone, ".git")):
            notes.append(f"repo {name}: {clone} is not a git clone")
            continue
        index, note = gccli.live_pr_index(clone)
        if note:
            notes.append(f"repo {name}: {note}")
        try:
            checked = gc.plan(clone, pr_index=index, root=worktrees_setting)
        except (gc.GcError, worktrees.WorktreeError) as err:
            notes.append(f"repo {name}: {err}")
            continue
        for row in checked.registered:
            if row.planned:
                rows.append((row.path, row.reason, True))
        for row in checked.dangling:
            if row.planned:
                rows.append((row.path, row.reason, True))
    return rows, notes


def production_roots(root, worktrees_setting):
    """Every declared root: state, cache, sessions, plus each clone's worktree root."""
    roots = [paths.state_dir(), paths.cache_dir(), paths.sessions_dir()]
    try:
        names = settings.repo_names(root)
    except settings.SettingsError:
        return roots
    for name in names:
        try:
            resolved = settings.load(root=root, repo=name)
            clone = resolved["clone.path"]
        except settings.SettingsError:
            continue
        clone = settings.abs_clone(root, clone)
        if not os.path.isdir(os.path.join(clone, ".git")):
            continue
        try:
            roots.append(worktrees.root(os.path.realpath(clone), worktrees_setting))
        except worktrees.WorktreeError:
            continue
    return roots


def _free_text(reading):
    if reading.free is None or reading.total is None:
        return "unknown"
    pct = reading.free / reading.total * 100
    return f"{disk.format_gb(reading.free)} free ({pct:.0f}%)"


def format_plan(plan):
    """The human-readable pressure plus candidates, largest first."""
    lines = [f"pressure: {plan.pressure}"]
    for reading in plan.readings:
        lines.append(f"  {reading.path}: {_free_text(reading)}")
    for candidate in plan.candidates:
        flag = "safe" if candidate.safe else "keep"
        lines.append(
            f"  [{flag}] {candidate.kind} {candidate.path} "
            f"({candidate.bytes} bytes): {candidate.proof}"
        )
    for note in plan.notes:
        lines.append(f"  note: {note}")
    return "\n".join(lines)


def plan_json(plan, result=None):
    """The machine-readable plan, with the apply result nested when given."""
    doc = {
        "pressure": plan.pressure,
        "readings": [{"path": r.path, "total": r.total, "free": r.free} for r in plan.readings],
        "candidates": [
            {
                "kind": c.kind,
                "path": c.path,
                "bytes": c.bytes,
                "proof": c.proof,
                "safe": c.safe,
            }
            for c in plan.candidates
        ],
        "notes": list(plan.notes),
    }
    if result is not None:
        doc["apply"] = {
            "removed": list(result.removed),
            "kept": [{"path": p, "reason": r} for p, r in result.kept],
        }
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def _err(text):
    print(f"korapy disk: {text}", file=sys.stderr)


def cmd_disk(args):
    try:
        cfg = settings.load(root=settings.find_root(os.getcwd()))
    except settings.SettingsError as err:
        _err(str(err))
        return USAGE
    try:
        state_dir = paths.state_dir()
        cache_dir = paths.cache_dir()
        sessions_dir = paths.sessions_dir()
    except paths.PathError as err:
        _err(str(err))
        return USAGE
    root = settings.find_root(os.getcwd())
    worktrees_setting = cfg["git.worktrees"]
    try:
        hrules = hygiene.rules(root)
    except settings.SettingsError as err:
        _err(str(err))
        return USAGE
    try:
        hroots = hygiene.declared_roots(
            hrules, root=root, env=None, worktrees_setting=worktrees_setting
        )
    except settings.SettingsError as err:
        _err(str(err))
        return USAGE
    roots = production_roots(root, worktrees_setting) + list(hroots.values())
    gc_rows, gc_notes = production_gc_rows(root, worktrees_setting)
    try:
        entries = registry.load_all()
    except (paths.PathError, OSError) as err:
        _err(str(err))
        return UNREACHABLE
    import time

    now = time.time()
    checked = disk.plan(
        state_dir=state_dir,
        cache_dir=cache_dir,
        sessions_dir=sessions_dir,
        roots=roots,
        min_free_pct=cfg["disk.min_free_pct"],
        min_free_gb=cfg["disk.min_free_gb"],
        session_retention_days=cfg["disk.session_retention_days"],
        usage=disk.production_usage,
        walk=disk.measure,
        now=now,
        entries=entries,
        list_fn=production_live,
        gc_rows=gc_rows,
        managed=tuple(hroots.values()),
    )
    need_worktrees = any(
        (rule.kind == "dir" and rule.selector == "worktree") or rule.kind == "image"
        for rule in hrules.values()
    )
    listing = ticket_worktrees(root, worktrees_setting) if need_worktrees else None
    if hrules:
        hrows, hnotes = hygiene.plan(
            hrules,
            hroots,
            now=now,
            scan=production_scan,
            entries=entries,
            live=production_live(),
            worktrees=None
            if listing is not None and listing.failed
            else (listing.pairs if listing is not None else ()),
            mains=listing.mains if listing is not None else (),
            list_images=production_list_images,
            list_containers=production_list_containers,
            live_tags=image_live_tags(root, hrules, listing),
        )
        merged = list(checked.candidates) + [to_disk_candidate(row) for row in hrows]
        merged.sort(key=lambda c: c.bytes, reverse=True)
        hnotes = tuple(hnotes) + (tuple(listing.notes) if listing is not None else ())
        checked = disk.Plan(
            checked.pressure,
            checked.readings,
            tuple(merged),
            tuple(list(checked.notes) + list(hnotes)),
        )
    if gc_notes:
        checked = disk.Plan(
            checked.pressure,
            checked.readings,
            checked.candidates,
            tuple(list(checked.notes) + gc_notes),
        )
    result = None
    if args.apply:
        import time as _time

        apply_now = _time.time()
        remove = production_remove(roots)
        core, extra = split_candidates(checked.candidates)
        result = disk.apply(
            core,
            remove=remove,
            roots=roots,
            session_retention_days=cfg["disk.session_retention_days"],
            now=apply_now,
            entries=entries,
            list_fn=production_live,
        )
        if extra:
            relisting = ticket_worktrees(root, worktrees_setting) if need_worktrees else None
            hresult = hygiene.apply(
                extra,
                rules=hrules,
                roots=hroots,
                now=apply_now,
                scan=production_scan,
                entries=entries,
                live=production_live(),
                worktrees=None
                if relisting is not None and relisting.failed
                else (relisting.pairs if relisting is not None else ()),
                mains=relisting.mains if relisting is not None else (),
                remove=remove,
                remove_image=production_remove_image,
                list_images=production_list_images,
                list_containers=production_list_containers,
                live_tags=image_live_tags(root, hrules, relisting),
            )
            result.removed.extend(hresult.removed)
            result.kept.extend(hresult.kept)
    if args.json:
        sys.stdout.write(plan_json(checked, result))
    else:
        text = format_plan(checked)
        sys.stdout.write((text + "\n") if text else "")
    if result is not None:
        report = sys.stderr if args.json else sys.stdout
        for path in result.removed:
            print(f"applied: removed {path}", file=report)
        for path, reason in result.kept:
            print(f"kept: {path} ({reason})", file=report)
    return OK


def add_parser(sub):
    """Register `disk` on the top-level subparsers."""
    p = sub.add_parser(
        "disk",
        help="disk pressure and the reclaim plan; --apply removes safe pr-body, session and hygiene rows",
    )
    p.add_argument("--json", action="store_true", help="machine-readable plan")
    p.add_argument(
        "--apply",
        action="store_true",
        help="remove only the safe pr-body, session and hygiene candidates (never worktrees)",
    )
    p.set_defaults(func=cmd_disk)
