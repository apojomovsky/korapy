"""Plan-only hygiene audit for one clone.

For every local branch the audit reports one stable category:

- `landed`: its tip is an ancestor of the base ref;
- `superseded`: its tip commit subject already sits in the base history
  under another name (a squash-merge under a different branch);
- `merged-pr`: the injected forge index reports a merged PR for it;
- `live-remote`: it still has an upstream on the remote;
- `no-upstream`: its commits live only here and nothing proves them landed;
- `unknown`: anything else.

Only the first three are safe to delete, and even those are never
deleted here: the plan prints the exact `git branch -d` command per
safe branch for the maintainer to run. Doubt resolves to keeping.

Worktrees under the clone's `.worktrees/` root are planned for removal
when they are provably lossless: a registered worktree whose branch is
`landed` or `merged-pr`, whose tree is clean and which holds no commit
outside the base; or an unregistered directory git no longer tracks
whose content is provably empty of anything git could lose. A path
that escapes the root (after resolving symlinks) is refused, never
touched. `git worktree prune` is planned when git reports stale
entries.

A merged ticket's per-worktree build cache under the repo's
`builds` cache root is planned the same way: the entry
`build-<n>-<slug>` goes when its worktree's branch is `landed` or
`merged-pr` (or the forge index still names it merged), no live
agent holds the ticket, and the entry sits strictly inside the
declared cache root. A cache owned by a live agent, one with no
merge proof, or one that cannot be removed stays kept with its
reason; nothing is escalated. Entries that match no ticket shape
are shared caches and stay out silently. `apply` re-verifies each
proof just before deleting and reports the bytes reclaimed per
ticket.

Everything that deletes runs behind the required `remove` seam of
`apply` (no default); everything that reads git runs behind the
injectable `run` seam. The forge index is a required argument: the
caller passes `{branch: "merged" | "open" | "closed"}`. This module
never calls `gh` itself.

A branch name or a path that is not UTF-8 is kept and reported with
U+FFFD in it, never acted on: the text git's output decodes to may be
the name of something else (`gitrun.is_exact`).
"""

import os
import shlex
from dataclasses import dataclass, field

from korapy import diffscope, disk, gitrun, paths, worktrees

#: Branch verdicts, ordered from "provably resolved" to "do not touch".
LANDED = "landed"
SUPERSEDED = "superseded"
MERGED_PR = "merged-pr"
LIVE_REMOTE = "live-remote"
NO_UPSTREAM = "no-upstream"
UNKNOWN = "unknown"

#: Verdicts whose branch the maintainer may delete.
SAFE = (LANDED, SUPERSEDED, MERGED_PR)


class GcError(RuntimeError):
    """The clone is unreachable or a removal failed (exits 3 through the CLI)."""


def git(args, cwd):
    """The one git seam: a CompletedProcess whatever git's exit code.

    A git that cannot start or hangs raises `GcError`, so no caller can read
    it as an answer. Tests inject fakes.
    """
    return gitrun.run_or_raise(args, cwd, GcError, timeout=worktrees.GIT_TIMEOUT_S)


def _tail(proc):
    lines = (proc.stderr or "").strip().splitlines()
    return lines[-1] if lines else "git failed"


def clone_root(repo, run):
    """The real path of the clone holding `repo`."""
    proc = run(["rev-parse", "--show-toplevel"], cwd=repo)
    if proc.returncode != 0:
        raise GcError(f"not a git clone: {repo}")
    if not gitrun.is_exact(proc.stdout):
        raise GcError(f"the clone path of {gitrun.shown(repo)} is not valid UTF-8")
    return os.path.realpath(proc.stdout.strip())


@dataclass
class BranchInfo:
    name: str
    tip: str
    subject: str
    upstream: str | None
    gone: bool


@dataclass
class Audit:
    branch: BranchInfo
    category: str
    evidence: str


@dataclass
class RegisteredRow:
    path: str
    branch: str
    category: str | None
    planned: bool
    reason: str


@dataclass
class DanglingRow:
    path: str
    planned: bool
    reason: str


@dataclass
class CacheRow:
    """One per-worktree build-cache entry: what, whose, how big, and why."""

    path: str
    ticket: str
    bytes: int
    planned: bool
    reason: str


@dataclass
class Plan:
    repo: str
    base: str
    base_ok: bool
    root: str
    audits: list[Audit]
    registered: list[RegisteredRow] = field(default_factory=list)
    dangling: list[DanglingRow] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    prune: bool = False
    forge_note: str | None = None
    caches: list[CacheRow] = field(default_factory=list)
    cache_root: str | None = None


@dataclass
class ApplyResult:
    pruned: bool = False
    prune_error: str | None = None
    removed: list[str] = field(default_factory=list)
    kept: list[tuple[str, str]] = field(default_factory=list)


def classify(*, ancestor, subject_hit, pr_state, upstream, gone):
    """The pure verdict: `(category, evidence)` from plain facts, no git.

    `pr_state` is the forge index value for the branch (`"merged"`,
    `"open"`, `"closed"` or None when the index says nothing).
    """
    if ancestor:
        return LANDED, "tip is an ancestor of the base"
    if subject_hit:
        return SUPERSEDED, "tip subject already sits in the base history"
    if pr_state == "merged":
        return MERGED_PR, "a merged PR names this branch"
    if upstream is None:
        return NO_UPSTREAM, "never pushed; the only copy is local"
    if not gone:
        return LIVE_REMOTE, f"upstream {upstream} still exists"
    return UNKNOWN, "remote branch gone but no merge evidence found"


def local_branches(repo, run=git):
    """Every local branch except the current one, with tracking info."""
    fmt = "%(refname:short)\t%(objectname)\t%(subject)\t%(upstream:short)\t%(upstream:track)"
    out = []
    head = run(["branch", "--show-current"], cwd=repo)
    if head.returncode != 0:
        raise GcError(f"cannot read the current branch in {repo}: {_tail(head)}")
    current = head.stdout.strip()
    proc = run(["branch", "--format", fmt], cwd=repo)
    if proc.returncode != 0:
        raise GcError(f"cannot list branches in {repo}: {_tail(proc)}")
    # Not splitlines(): it also splits on characters a name may hold.
    for line in proc.stdout.split("\n"):
        parts = (line.split("\t") + ["", "", "", "", ""])[:5]
        name, tip, subject, upstream, track = parts
        if not name or name == current:
            continue
        out.append(
            BranchInfo(
                name=name,
                tip=tip,
                subject=subject,
                upstream=upstream or None,
                gone="gone" in track,
            )
        )
    return out


def _base_subjects(repo, base, run):
    """The set of commit subjects reachable from `base`; empty when unresolvable."""
    proc = run(["log", base, "--format=%s"], cwd=repo)
    if proc.returncode != 0:
        return set()
    return {line for line in proc.stdout.split("\n") if line}


def _is_ancestor(repo, tip, base, run):
    if not tip or not base:
        return False
    return run(["merge-base", "--is-ancestor", tip, base], cwd=repo).returncode == 0


def _ref_exists(repo, ref, run):
    proc = run(["rev-parse", "--verify", "-q", ref], cwd=repo)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def audit_branches(repo, base, *, pr_index, run=git):
    """One Audit per local branch (minus the current one).

    `pr_index` is required: `{branch: state}` from the forge seam.
    Never raises for an unresolvable base: verdicts that need it simply
    never fire (fail closed).
    """
    if run(["rev-parse", "--show-toplevel"], cwd=repo).returncode != 0:
        raise GcError(f"not a git clone: {repo}")
    base_ok = _ref_exists(repo, base, run)
    subjects = _base_subjects(repo, base, run) if base_ok else set()
    audits = []
    for branch in local_branches(repo, run):
        if not gitrun.is_exact(branch.name):
            audits.append(Audit(branch, UNKNOWN, "the branch name is not valid UTF-8"))
            continue
        # Two different subjects can read alike once bytes are replaced.
        subject_hit = (
            bool(branch.subject) and gitrun.is_exact(branch.subject) and branch.subject in subjects
        )
        category, evidence = classify(
            ancestor=base_ok and _is_ancestor(repo, branch.tip, base, run),
            subject_hit=subject_hit,
            pr_state=pr_index.get(branch.name),
            upstream=branch.upstream,
            gone=branch.gone,
        )
        audits.append(Audit(branch=branch, category=category, evidence=evidence))
    return audits


def registered_worktrees(repo, run=git):
    """`(path, branch)` per registered non-detached worktree.

    `GcError` for a listing that cannot be trusted whole: a worktree missing
    from it would read as an unregistered directory. An empty one is refused
    too, since git always lists the main checkout.
    """
    proc = run(["worktree", "list", "--porcelain"], cwd=repo)
    if proc.returncode != 0:
        raise GcError(f"cannot list worktrees in {repo}: {_tail(proc)}")
    try:
        records = worktrees.worktree_records(proc.stdout)
    except worktrees.WorktreeError as err:
        raise GcError(f"cannot list worktrees in {repo}: {err}") from None
    if not records:
        raise GcError(f"cannot list worktrees in {repo}: git listed none")
    return [(path, ref.rsplit("refs/heads/", 1)[-1]) for path, ref in records if ref]


def _own_checkout(path, run):
    """Whether `path` is itself the root of a checkout; None when git finds none.

    git run in a plain directory answers for the checkout around it, so
    without this every later answer may be about the main clone.
    """
    proc = run(["rev-parse", "--show-toplevel"], cwd=path)
    if proc.returncode != 0:
        return None
    top = proc.stdout.removesuffix("\n")
    return bool(top) and gitrun.is_exact(top) and os.path.realpath(top) == os.path.realpath(path)


def _status_clean(path, run):
    """True when clean, False when dirty, None when git cannot tell."""
    proc = run(["status", "--porcelain"], cwd=path)
    if proc.returncode != 0:
        return None
    return not proc.stdout.strip()


def _outside_count(repo, ref, base, run):
    """Commits `ref` holds outside `base`; None when uncountable (keep)."""
    proc = run(["rev-list", "--count", f"{base}..{ref}"], cwd=repo)
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def _refs_outside_count(path, base, run):
    """Commits any ref in `path` holds outside `base`; None when uncountable (keep)."""
    proc = run(["rev-list", "--count", "--all", "--not", base], cwd=path)
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def _stash_empty(path, run):
    """True when `path` holds no stash entries; None when git cannot tell (keep)."""
    proc = run(["stash", "list"], cwd=path)
    if proc.returncode != 0:
        return None
    return not proc.stdout.strip()


def _managed(real, managed):
    """Whether `real` sits at or below a hygiene-managed root (realpaths).

    The one check is `disk._inside`, which the `disk` plan uses to hide
    the same roots; this delegates to it instead of re-spelling the
    containment, so the two plans cannot diverge.
    """
    return disk._inside(real, managed)


def _scan_root(root_real, known):
    """`(dangling, refused)` under the worktree root.

    `known` holds real paths git still registers. A directory that is
    an ancestor of a registered path (a leftover parent) is not
    dangling. A path escaping the root (after resolving symlinks) is
    refused. Plain files are not worktree remains and are skipped.
    """
    dangling, refused = [], []
    if not os.path.isdir(root_real):
        return dangling, refused
    for entry in sorted(os.listdir(root_real)):
        full = os.path.join(root_real, entry)
        if not os.path.lexists(full):
            continue
        if not os.path.isdir(full) and not os.path.islink(full):
            continue
        real = os.path.realpath(full)
        if not worktrees.inside(real, root_real):
            refused.append(gitrun.shown(full))
            continue
        if real in known or any(k.startswith(real + os.sep) for k in known):
            continue
        dangling.append(full)
    return dangling, refused


def prune_needed(repo, run=git):
    """True when git reports stale worktree entries (a dry run, read-only)."""
    proc = run(["worktree", "prune", "-n", "-v"], cwd=repo)
    if proc.returncode != 0:
        return False
    # git reports what it would prune on stderr, not stdout.
    return bool((proc.stdout or "").strip() or (proc.stderr or "").strip())


def _registered_row(repo, base, path, branch, categories, run):
    """The plan row for one registered worktree (read-only)."""
    category = categories.get(branch)
    if not (gitrun.is_exact(path) and gitrun.is_exact(branch)):
        return RegisteredRow(path, branch, category, False, "its path or branch is not valid UTF-8")
    if category not in (LANDED, MERGED_PR):
        return RegisteredRow(path, branch, category, False, f"branch is {category or 'unknown'}")
    if not os.path.isdir(path):
        return RegisteredRow(path, branch, category, False, "its directory is gone")
    if not _own_checkout(path, run):
        return RegisteredRow(path, branch, category, False, "not a checkout of its own")
    clean = _status_clean(path, run)
    if clean is None:
        return RegisteredRow(path, branch, category, False, "cannot read tree state")
    if not clean:
        return RegisteredRow(path, branch, category, False, "tree is dirty")
    outside = _outside_count(repo, branch, base, run)
    if outside is None:
        return RegisteredRow(path, branch, category, False, "cannot count commits outside base")
    if outside:
        return RegisteredRow(
            path, branch, category, False, f"{outside} unpushed commit(s) outside the base"
        )
    return RegisteredRow(
        path,
        branch,
        category,
        True,
        f"branch {category}, clean, nothing outside {diffscope.base_name(base)}",
    )


def _dangling_row(repo, base, path, run):
    """The plan row for one unregistered directory (read-only).

    Removable only with proof: an empty directory, a lone dangling
    `.git` pointer with nothing beside it, or a still-valid checkout
    of its own (`_own_checkout`) that is clean, holds no commit outside
    the base on any ref, and holds no stash entries. Anything else is
    kept: untracked content or hidden refs git cannot account for, and
    files that only the clone around them answers for. A path that is not UTF-8 is
    kept too: git's worktree list cannot say it is unregistered.
    """
    if not (gitrun.is_exact(path) and gitrun.is_exact(os.path.realpath(path))):
        return DanglingRow(gitrun.shown(path), False, "its path is not valid UTF-8")
    try:
        entries = sorted(os.listdir(path))
    except OSError:
        return DanglingRow(path, False, "cannot read directory")
    if not entries:
        return DanglingRow(path, True, "empty directory")
    own = _own_checkout(path, run)
    if own is False:
        return DanglingRow(path, False, "not a checkout of its own")
    clean = _status_clean(path, run) if own else None
    if clean is not None:
        if not clean:
            return DanglingRow(path, False, "tree is dirty")
        head = run(["rev-parse", "--verify", "-q", "HEAD"], cwd=path)
        if head.returncode == 0 and head.stdout.strip():
            outside = _outside_count(path, "HEAD", base, run)
            if outside != 0:
                return DanglingRow(path, False, "holds commits outside the base")
            stash = _stash_empty(path, run)
            if stash is None:
                return DanglingRow(path, False, "cannot read stash")
            if not stash:
                return DanglingRow(path, False, "has stashed changes")
            refs_outside = _refs_outside_count(path, base, run)
            if refs_outside is None:
                return DanglingRow(path, False, "cannot count commits outside the base")
            if refs_outside:
                return DanglingRow(path, False, "holds commits outside the base")
            return DanglingRow(path, True, f"clean, nothing outside {diffscope.base_name(base)}")
        return DanglingRow(path, False, "cannot resolve HEAD")
    gitfile = os.path.join(path, ".git")
    if entries == [".git"] and os.path.isfile(gitfile) and not os.path.islink(gitfile):
        try:
            with open(gitfile, encoding="utf-8") as handle:
                line = handle.read().strip()
        except OSError:
            return DanglingRow(path, False, "cannot read .git pointer")
        except UnicodeDecodeError:
            return DanglingRow(path, False, "its .git pointer is not valid UTF-8")
        if line.startswith("gitdir:"):
            target = line.split(":", 1)[1].strip()
            if not os.path.isabs(target):
                target = os.path.normpath(os.path.join(path, target))
            if not os.path.exists(target):
                return DanglingRow(path, True, "dangling .git pointer, no other content")
    return DanglingRow(path, False, "unverified content: git cannot account for it")


def _merged_token(token, categories, pr_index):
    """True when the worktree token's branch reads merged.

    Either a local branch ending in `/<token>` is `landed` or
    `merged-pr`, or the forge index still names such a branch merged
    (the local branch may already be deleted). Per-worktree keying
    means two caches for one ticket number are judged one by one.
    """
    suffix = f"/{token}"
    for branch, category in categories.items():
        if (branch == token or branch.endswith(suffix)) and category in (LANDED, MERGED_PR):
            return True
    for branch, state in (pr_index or {}).items():
        if (branch == token or branch.endswith(suffix)) and state == "merged":
            return True
    return False


def _cache_row(cache_real, name, *, repo_name, categories, pr_index, live, walk, managed_roots):
    """The plan row for one build-cache entry, or None when not ticket-shaped.

    Returns `("refused", path)` for an entry escaping the cache root.
    Shared caches (names matching no ticket shape) read as None, never
    as kept or safe.
    """
    if not name.startswith(paths.BUILD_CACHE_PREFIX):
        return None
    token = name[len(paths.BUILD_CACHE_PREFIX) :]
    number = paths.parse_worktree_token(token)
    if number is None:
        return None
    path = os.path.join(cache_real, name)
    ticket = f"{repo_name}-{number}" if repo_name else f"#{number}"
    try:
        real = os.path.realpath(path)
    except OSError:
        return CacheRow(path, ticket, 0, False, "cannot read directory")
    if real == cache_real or not worktrees.inside(real, cache_real):
        return ("refused", path)
    try:
        is_link = os.path.islink(path)
    except OSError:
        return CacheRow(path, ticket, 0, False, "cannot read directory")
    if is_link:
        return CacheRow(path, ticket, 0, False, "is a symlink")
    if not os.path.lexists(path):
        return CacheRow(path, ticket, 0, False, "no longer present")
    if not os.path.isdir(path):
        return CacheRow(path, ticket, 0, False, "not a directory")
    if _managed(real, managed_roots):
        return CacheRow(path, ticket, 0, False, "hygiene-managed: see korapy disk")
    if repo_name is None:
        return CacheRow(path, ticket, 0, False, "cannot prove the ticket it belongs to")
    if not _merged_token(token, categories, pr_index):
        return CacheRow(path, ticket, 0, False, f"no merge proof for ticket {ticket}")
    if live is None:
        return CacheRow(path, ticket, 0, False, "live listing unreadable")
    if (repo_name, number) in live:
        return CacheRow(path, ticket, 0, False, f"a live unit holds ticket {ticket}")
    try:
        size = int(walk(real))
    except Exception:  # noqa: BLE001 - an unreadable size still frees the disk
        size = 0
    return CacheRow(
        path, ticket, size, True, f"ticket {ticket} merged; no live unit; {size} bytes reclaimable"
    )


def _scan_caches(
    cache_real, *, repo_name, categories, pr_index, live, walk, list_dir, managed_roots
):
    """`(caches, refused)` under the build-cache root (read-only)."""
    try:
        names = (
            sorted(list_dir(cache_real)) if list_dir is not None else sorted(os.listdir(cache_real))
        )
    except OSError:
        return [], []
    caches, refused = [], []
    for name in names:
        row = _cache_row(
            cache_real,
            name,
            repo_name=repo_name,
            categories=categories,
            pr_index=pr_index,
            live=live,
            walk=walk,
            managed_roots=managed_roots,
        )
        if row is None:
            continue
        if isinstance(row, tuple):
            refused.append(row[1])
        else:
            caches.append(row)
    return caches, refused


def plan(
    repo,
    *,
    pr_index,
    root,
    base=None,
    run=git,
    forge_note=None,
    managed=(),
    build_cache_root=None,
    repo_name=None,
    live=None,
    walk=None,
    list_dir=None,
):
    """The full audit for one clone. Reads only; never deletes.

    `pr_index` (the forge seam) and `root` (the `git.worktrees`
    setting value, resolved to a real path through `korapy.worktrees`)
    are required. `base` goes through `diffscope.default_base`: no
    second base resolver lives here. `managed` holds hygiene-managed
    realpaths: rows at or below one are kept with a hygiene reason
    (the `disk` plan hides the same roots), so the two plans never
    disagree about what is reclaimable. `build_cache_root` is the
    repo's `builds` cache root (None disables build-cache planning);
    `repo_name` scopes ticket identity, `live` is the `(repo, number)`
    set holding a live unit (None keeps everything), `walk` measures
    bytes (defaults to the `disk.measure` walk), and `list_dir`
    lists the cache root (defaults to `os.listdir`). Tests inject
    fakes at every seam.
    """
    main = clone_root(repo, run)
    base = diffscope.default_base(base, git=run, cwd=main)
    real_root = worktrees.root(main, root)
    managed_roots = tuple(managed)
    audits = audit_branches(main, base, pr_index=pr_index, run=run)
    categories = {a.branch.name: a.category for a in audits}
    known = {os.path.realpath(path) for path, _ in registered_worktrees(main, run=run)}
    rows = []
    for path, branch in registered_worktrees(main, run=run):
        real = os.path.realpath(path)
        if real == main:
            rows.append(RegisteredRow(path, branch, None, False, "main checkout"))
            continue
        if not worktrees.inside(real, real_root):
            rows.append(
                RegisteredRow(
                    path, branch, categories.get(branch), False, "outside the worktree root"
                )
            )
            continue
        if _managed(real, managed_roots):
            rows.append(
                RegisteredRow(
                    path,
                    branch,
                    categories.get(branch),
                    False,
                    "hygiene-managed: see korapy disk",
                )
            )
            continue
        rows.append(_registered_row(main, base, path, branch, categories, run))
    dangling_paths, refused = _scan_root(real_root, known)
    dangling = []
    for path in dangling_paths:
        if _managed(os.path.realpath(path), managed_roots):
            shown = gitrun.shown(path)
            dangling.append(DanglingRow(shown, False, "hygiene-managed: see korapy disk"))
        else:
            dangling.append(_dangling_row(main, base, path, run))
    caches = []
    cache_real = None
    if build_cache_root is not None:
        cache_real = os.path.realpath(build_cache_root)
        found, cache_refused = _scan_caches(
            cache_real,
            repo_name=repo_name,
            categories=categories,
            pr_index=pr_index,
            live=live,
            walk=disk.measure if walk is None else walk,
            list_dir=list_dir,
            managed_roots=managed_roots,
        )
        caches = found
        refused = refused + cache_refused
    return Plan(
        repo=main,
        base=base,
        base_ok=_ref_exists(main, base, run),
        root=real_root,
        audits=audits,
        registered=rows,
        dangling=dangling,
        refused=refused,
        prune=prune_needed(main, run=run),
        forge_note=forge_note,
        caches=caches,
        cache_root=cache_real,
    )


def actionable(plan):
    """True when the plan holds anything worth doing or saying."""
    return (
        any(a.category in SAFE for a in plan.audits)
        or any(r.planned for r in plan.registered)
        or any(d.planned for d in plan.dangling)
        or any(c.planned for c in plan.caches)
        or plan.prune
    )


def format_plan(plan):
    """The human-readable plan: categories, worktrees, build caches, prune, notes."""
    lines = []
    if plan.forge_note:
        lines.append(f"note: {plan.forge_note}")
    if not plan.base_ok:
        lines.append(
            f"note: base ref {diffscope.base_name(plan.base)} does not resolve here: landed and superseded never fire"
        )
    by_cat: dict[str, list[Audit]] = {}
    for audit in plan.audits:
        by_cat.setdefault(audit.category, []).append(audit)
    order = [LANDED, SUPERSEDED, MERGED_PR, LIVE_REMOTE, NO_UPSTREAM, UNKNOWN]
    labels = {
        LANDED: "landed, safe to delete",
        SUPERSEDED: "tip already landed under another name, safe to delete",
        MERGED_PR: "merged PR found, safe to delete",
        LIVE_REMOTE: "remote branch still exists, DO NOT DELETE",
        NO_UPSTREAM: "never pushed anywhere, DO NOT DELETE without inspecting",
        UNKNOWN: "no evidence either way, needs manual review",
    }
    for cat in order:
        group = by_cat.get(cat)
        if not group:
            continue
        lines.append(f"{labels[cat]}:")
        for audit in sorted(group, key=lambda a: a.branch.name):
            lines.append(f"  {audit.branch.name}  ({audit.evidence})")
            if cat in SAFE:
                lines.append(f"    git branch -d {shlex.quote(audit.branch.name)}")
        lines.append("")
    if plan.registered:
        lines.append("registered worktrees:")
        for row in plan.registered:
            state = "planned for removal" if row.planned else f"kept ({row.reason})"
            lines.append(f"  {row.path}  ({row.branch})  {state}")
        lines.append("")
    if plan.dangling:
        lines.append("unregistered directories under the worktree root:")
        for row in plan.dangling:
            state = "planned for removal" if row.planned else f"kept ({row.reason})"
            lines.append(f"  {row.path}  {state}")
        lines.append("")
    if plan.caches:
        lines.append("build caches:")
        for row in sorted(plan.caches, key=lambda c: c.path):
            state = "planned for removal" if row.planned else f"kept ({row.reason})"
            lines.append(f"  {row.path}  (ticket {row.ticket}, {row.bytes} bytes)  {state}")
        lines.append("")
    if plan.refused:
        lines.append("refused (escape their declared root, never touched):")
        for path in plan.refused:
            lines.append(f"  {path}")
        lines.append("")
    if plan.prune:
        lines.append("stale worktree entries: git worktree prune (runs under --apply)")
        lines.append("")
    return "\n".join(lines).rstrip("\n")


def plan_dict(plan):
    """The machine-readable plan."""
    return {
        "repo": plan.repo,
        "base": diffscope.base_name(plan.base),
        "base_ok": plan.base_ok,
        "root": plan.root,
        "forge_note": plan.forge_note,
        "branches": [
            {
                "name": a.branch.name,
                "category": a.category,
                "evidence": a.evidence,
                "delete_command": f"git branch -d {shlex.quote(a.branch.name)}"
                if a.category in SAFE
                else None,
            }
            for a in sorted(plan.audits, key=lambda a: a.branch.name)
        ],
        "worktrees": [
            {
                "path": r.path,
                "branch": r.branch,
                "category": r.category,
                "planned": r.planned,
                "reason": r.reason,
            }
            for r in plan.registered
        ],
        "dangling": [
            {"path": d.path, "planned": d.planned, "reason": d.reason} for d in plan.dangling
        ],
        "build_caches": [
            {
                "path": c.path,
                "ticket": c.ticket,
                "bytes": c.bytes,
                "planned": c.planned,
                "reason": c.reason,
            }
            for c in plan.caches
        ],
        "cache_root": plan.cache_root,
        "refused": list(plan.refused),
        "prune": plan.prune,
    }


def apply(
    repo,
    *,
    pr_index,
    root,
    remove,
    base=None,
    run=git,
    forge_note=None,
    managed=(),
    build_cache_root=None,
    repo_name=None,
    live=None,
    walk=None,
    list_dir=None,
    live_source=None,
):
    """Plan, then perform only the safe bookkeeping: prune and removals.

    `remove(path)` is the required destruction seam (no default): it
    deletes one planned path and raises on failure. Every candidate is
    re-verified just before removal: inside the declared root
    (symlinks resolved, escapes refused), outside every hygiene-managed
    root, clean tree, no commits outside the base, and for a registered
    worktree a `landed` or `merged-pr` branch. A build cache is
    re-verified the same way: still inside the cache root, still
    merged against the plan-time index and categories, with its live
    proof re-listed just before removal through `live_source` when
    given (a callable returning the current `(repo, number)` live
    set, or None when unreadable, which keeps everything). Without
    `live_source` the live proof is the single plan-time snapshot.
    A re-check git cannot answer, or a removal that fails, keeps the
    path with its reason; nothing is escalated. Returns `(plan, result)`.
    """
    managed_roots = tuple(managed)
    checked = plan(
        repo,
        pr_index=pr_index,
        root=root,
        base=base,
        run=run,
        forge_note=forge_note,
        managed=managed_roots,
        build_cache_root=build_cache_root,
        repo_name=repo_name,
        live=live,
        walk=walk,
        list_dir=list_dir,
    )
    result = ApplyResult()
    if checked.prune:
        try:
            proc = run(["worktree", "prune"], cwd=checked.repo)
        except GcError as err:
            result.prune_error = str(err)
        else:
            result.pruned = proc.returncode == 0
            result.prune_error = None if result.pruned else _tail(proc)
    for row in checked.registered:
        if not row.planned:
            continue
        if not worktrees.inside(os.path.realpath(row.path), checked.root):
            result.kept.append((row.path, "escapes its declared root"))
            continue
        if _managed(os.path.realpath(row.path), managed_roots):
            result.kept.append((row.path, "hygiene-managed: see korapy disk"))
            continue
        categories = {a.branch.name: a.category for a in checked.audits}
        try:
            fresh = _registered_row(
                checked.repo, checked.base, row.path, row.branch, categories, run
            )
        except GcError as err:
            result.kept.append((row.path, str(err)))
            continue
        if not fresh.planned:
            result.kept.append((row.path, fresh.reason))
            continue
        try:
            remove(row.path)
        except Exception as err:  # noqa: BLE001 - one failure must not stop the rest
            result.kept.append((row.path, str(err) or "removal failed"))
        else:
            result.removed.append(row.path)
    for row in checked.dangling:
        if not row.planned:
            continue
        if not worktrees.inside(os.path.realpath(row.path), checked.root):
            result.kept.append((row.path, "escapes its declared root"))
            continue
        if _managed(os.path.realpath(row.path), managed_roots):
            result.kept.append((row.path, "hygiene-managed: see korapy disk"))
            continue
        try:
            fresh = _dangling_row(checked.repo, checked.base, row.path, run)
        except GcError as err:
            result.kept.append((row.path, str(err)))
            continue
        if not fresh.planned:
            result.kept.append((row.path, fresh.reason))
            continue
        try:
            remove(row.path)
        except Exception as err:  # noqa: BLE001 - one failure must not stop the rest
            result.kept.append((row.path, str(err) or "removal failed"))
        else:
            result.removed.append(row.path)
    for row in checked.caches:
        if not row.planned:
            continue
        if checked.cache_root is None:
            result.kept.append((row.path, "no cache root"))
            continue
        if os.path.realpath(row.path) == checked.cache_root or not worktrees.inside(
            os.path.realpath(row.path), checked.cache_root
        ):
            result.kept.append((row.path, "escapes its declared root"))
            continue
        if _managed(os.path.realpath(row.path), managed_roots):
            result.kept.append((row.path, "hygiene-managed: see korapy disk"))
            continue
        if live_source is not None:
            try:
                fresh_live = live_source()
            except Exception:  # noqa: BLE001 - an unreadable listing keeps everything
                fresh_live = None
        else:
            fresh_live = live
        fresh = _cache_row(
            checked.cache_root,
            os.path.basename(row.path),
            repo_name=repo_name,
            categories={a.branch.name: a.category for a in checked.audits},
            pr_index=pr_index,
            live=fresh_live,
            walk=disk.measure if walk is None else walk,
            managed_roots=managed_roots,
        )
        if not isinstance(fresh, CacheRow) or not fresh.planned:
            result.kept.append(
                (
                    row.path,
                    fresh.reason if isinstance(fresh, CacheRow) else "escapes its declared root",
                )
            )
            continue
        try:
            remove(row.path)
        except Exception as err:  # noqa: BLE001 - one failure must not stop the rest
            result.kept.append((row.path, str(err) or "removal failed"))
        else:
            result.removed.append(row.path)
    for path in checked.refused:
        result.kept.append((path, "escapes its declared root"))
    return checked, result
