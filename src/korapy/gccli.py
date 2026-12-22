"""`korapy gc`: the plan-only hygiene audit for one clone.

Prints the plan (branches by verdict with `git branch -d` commands for
the safe ones, worktree targets, build caches with their sizes,
refused escapes, stale prune state) and, only with `--apply`,
performs the safe bookkeeping: `git worktree prune` plus removing a
planned worktree, unregistered directory, or merged ticket's
per-worktree build cache. A build cache goes only after proof its
ticket merged and no live agent holds it; a live or unremovable one
is kept and named. Branch deletion is never performed. Paths under
hygiene-managed roots are kept with a hygiene reason instead of
planned, so the plan agrees with `korapy disk` (a bad hygiene rule
refuses with exit 4). Exit codes: 0 plan printed (or applied),
1 nothing to do, 3 git unreachable, 4 usage error.
"""

import argparse
import json
import os
import shutil
import sys
from collections.abc import Callable

from korapy import gc, hygiene, paths, settings, worktrees

OK, NOTHING, UNREACHABLE, USAGE = 0, 1, 3, 4

#: The forge has no data for a clone whose origin names no GitHub repo
#: (or names none at all): merged-pr never fires, and the plan says so.
NO_ORIGIN_NOTE = "no forge repo from the origin remote: merged-pr never fires"


def empty_pr_index():
    """An empty forge index: nothing is merged."""
    return {}


def _production_forge():
    """The live forge over the production `gh` runner.

    The call log tag is `gc`, apart from the drive loop's own
    `drive`, so `gh-calls` attributes the verb's reads on their own.
    The reads are productive, so they draw the agent class, spending
    the reserve the loop's own reads stop at.
    """
    from korapy.github import forge as ghforge
    from korapy.github import gh

    return ghforge.GithubForge(
        lambda args, **kwargs: gh.paced_run_with_reset_wait(
            args, caller="gc", priority=gh.AGENT_PRIORITY, **kwargs
        ),
        caller="gc",
        priority=gh.AGENT_PRIORITY,
    )


def live_pr_index(repo, _forge=None):
    """`(index, note)` for the clone's origin repo on the forge.

    The repo name comes from the origin remote; when it cannot be
    derived, or the forge is unreachable, the index is empty (merged-pr
    never fires) with a note saying so, and the exit is unchanged.
    Tests pass a fake forge; production builds the GitHub adapter.
    """
    from korapy import forge as iface
    from korapy.github import forge as ghforge

    origin = ghforge.origin_repo(repo, gc.git)
    if origin is None:
        return {}, NO_ORIGIN_NOTE
    adapter = _forge if _forge is not None else _production_forge()
    try:
        return adapter.pr_index(origin), None
    except iface.ForgeError as err:
        return {}, f"forge unreachable ({err}): merged-pr never fires"


def plan_json(plan, result=None):
    """The machine-readable plan, with the apply result nested when given."""
    doc = gc.plan_dict(plan)
    if result is not None:
        doc["applied"] = {
            "pruned": result.pruned,
            "prune_error": result.prune_error,
            "removed": list(result.removed),
            "kept": [{"path": path, "reason": reason} for path, reason in result.kept],
        }
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def production_live():
    """The live `(repo, number)` tickets, or None when unreadable (keep).

    A failed listing proves nothing, so every build cache is kept with
    its reason instead of removed.
    """
    from korapy import projects, units

    prefixes = {str(settings.REGISTRY["agents.unit_prefix"].default)}
    try:
        prefixes.update(p.unit_prefix for p in projects.load_all())
    except Exception:  # noqa: BLE001 - a broken registration keeps everything
        pass
    try:
        found = set()
        for prefix in prefixes:
            found.update(units.live_tickets(prefix, units.list_units(prefix)))
    except Exception:  # noqa: BLE001 - an unreachable manager keeps everything
        return None
    return found


def production_remove(
    repo: str, root_real: str, cache_root: str | None = None
) -> Callable[[str], None]:
    """The real destruction seam. Only the CLI builds it.

    Tests use a fake through `_run_gc`; only the test named
    `test_real_production_remove_contained_to_temp_dir` calls this,
    against a temp dir. Containment is `worktrees.inside`: the path
    must sit strictly below the worktree root or, when given, the
    build-cache root, symlinks resolved. A cache entry is removed
    directly (it is no worktree); anything else goes through
    `git worktree remove` with the rmtree fallback.
    """

    def remove(path: str) -> None:
        real = os.path.realpath(path)
        if cache_root is not None and real != os.path.realpath(cache_root):
            if worktrees.inside(real, os.path.realpath(cache_root)):
                if os.path.islink(path):
                    raise gc.GcError(f"refusing to remove a symlink: {path}")
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                return
        if not worktrees.inside(real, root_real):
            raise gc.GcError(f"refusing to remove {path}: escapes its declared root")
        proc = gc.git(["worktree", "remove", path], cwd=repo)
        if proc.returncode == 0:
            return
        if "not a working tree" in (proc.stderr or ""):
            shutil.rmtree(path)
            return
        lines = (proc.stderr or "").strip().splitlines()
        raise gc.GcError(f"cannot remove worktree {path}: {lines[-1] if lines else 'git failed'}")

    return remove


def _err(text):
    print(f"korapy gc: {text}", file=sys.stderr)


def cmd_gc(args: argparse.Namespace) -> int:
    repo = os.path.abspath(args.repo or os.getcwd())
    top = gc.git(["rev-parse", "--show-toplevel"], cwd=repo)
    if top.returncode != 0:
        _err(f"not a git clone: {repo}")
        return UNREACHABLE
    repo = os.path.realpath(top.stdout.strip())
    ops_root = settings.find_root(repo)
    try:
        cfg = settings.load(root=ops_root)
        root_setting = cfg["git.worktrees"]
    except settings.SettingsError as err:
        _err(str(err))
        return USAGE
    try:
        hroots = hygiene.declared_roots(
            hygiene.rules(ops_root),
            root=ops_root,
            env=None,
            worktrees_setting=root_setting,
        )
    except settings.SettingsError as err:
        _err(str(err))
        return USAGE
    managed = tuple(hroots.values())
    index, note = live_pr_index(repo)
    try:
        repo_name = settings.covering_repo(ops_root, repo) if ops_root else None
    except settings.SettingsError:
        repo_name = None
    if repo_name is None:
        cache_root = None
        live: set | None = set()
    else:
        try:
            cache_root = os.path.realpath(paths.worktree_build_cache_root(repo_name))
        except paths.PathError:
            cache_root = None
            repo_name = None
        try:
            live = production_live()
        except Exception:  # noqa: BLE001 - an unreadable listing keeps everything
            live = None
    try:
        wt_root = worktrees.root(repo, root_setting)
        if args.apply:
            plan, result = gc.apply(
                repo,
                pr_index=index,
                root=root_setting,
                remove=production_remove(repo, wt_root, cache_root),
                forge_note=note,
                managed=managed,
                build_cache_root=cache_root,
                repo_name=repo_name,
                live=live,
                live_source=production_live,
            )
        else:
            plan = gc.plan(
                repo,
                pr_index=index,
                root=root_setting,
                forge_note=note,
                managed=managed,
                build_cache_root=cache_root,
                repo_name=repo_name,
                live=live,
            )
            result = None
    except worktrees.WorktreeError as err:
        _err(str(err))
        return USAGE
    except gc.GcError as err:
        _err(str(err))
        return UNREACHABLE
    if args.json:
        sys.stdout.write(plan_json(plan, result))
    else:
        text = gc.format_plan(plan)
        sys.stdout.write((text + "\n") if text else "")
    if not gc.actionable(plan):
        if not args.json:
            print("nothing to do")
        return NOTHING
    if result is not None:
        # stdout stays one JSON document under --json; the report goes to stderr.
        report = sys.stderr if args.json else sys.stdout
        if result.pruned:
            print("applied: pruned stale worktree entries", file=report)
        elif result.prune_error is not None:
            print(f"kept: prune failed ({result.prune_error})", file=report)
        cache_bytes = {c.path: c.bytes for c in plan.caches}
        for path in result.removed:
            if path in cache_bytes:
                print(f"applied: removed {path} ({cache_bytes[path]} bytes)", file=report)
            else:
                print(f"applied: removed {path}", file=report)
        for path, reason in result.kept:
            print(f"kept: {path} ({reason})", file=report)
    return OK


def add_parser(sub) -> None:
    """Register `gc` on the top-level subparsers."""
    p = sub.add_parser(
        "gc",
        help="plan-only hygiene audit: landed, superseded and merged branches, worktree and build-cache cleanup",
    )
    p.add_argument("--repo", default=None, help="the clone to audit (default: cwd)")
    p.add_argument("--json", action="store_true", help="machine-readable plan")
    p.add_argument(
        "--apply",
        action="store_true",
        help="also prune stale entries and remove planned worktree and build-cache paths (never branches)",
    )
    p.set_defaults(func=cmd_gc)
