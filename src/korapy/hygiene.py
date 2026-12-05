"""Project-declared host hygiene rules for `korapy gc` and `korapy disk`.

Design: docs/15-project-hygiene.md. Rules live in the ops root's
`korapy.toml` as top-level `[hygiene.<name>]` tables, one table per
rule. Each rule names the repo it belongs to and exactly one kind
(`dir`, `image`, `session`). `check_table` validates the shape with
strict keys (an unknown key is exit 4, never a silent default);
`rules` reads and validates the ops root's tables, refusing the whole
load when any rule is bad; `declared_roots` is the one function that
joins a rule's `base` and `path`, and refuses roots that escape their
base or touch protected ground. Validation errors are
`settings.SettingsError` (exit 4, configuration error), keeping the
public meaning.

Shape validation (`check_table`) is pure over the parsed table.
Placement validation (`declared_roots`) resolves real paths: callers
must call both before planning anything, and the disk wiring refuses
the command when either raises. Live worktree leaves under a
worktree-base root are not enumerated here (listing them needs the
git seam); the worktree root itself is protected ground, and the
per-ticket planning tickets exclude live leaves at plan time.

Planning (`plan`) is pure over injected scans: `dir` rules plan age,
count, size and worktree selectors, `image` rules plan the
unreferenced proof over injected image and container listings (one
row per image ID, safe when no container uses it, no live tag names
it and the creation floor passes), and `session` rules plan the
`disk.py` session proof
unchanged (done registry entry, no live unit, older than
`retention_days`). The worktree selector keys per-ticket build
directories off the live worktrees and the ticket proof: a matching
entry is a candidate when its worktree is gone, or its ticket is
done with no live unit, and nothing wrote to it within
`grace_hours`. `apply` re-plans from a fresh scan and removes only
rows safe in both runs, through its required `remove` and
`remove_image` seams (no defaults). Image removal names the ID,
never a tag, so a tag that moves between plan and apply is still
removed.
"""

import errno
import os
import re
from dataclasses import dataclass
from typing import NamedTuple

from korapy import disk, heavy, paths, prompts, registry, settings, worktrees

#: The fixed vocabulary of directory bases. Each resolves through its
#: existing helper; anything else is exit 4, never a guessed dir.
BASES = ("cache", "state", "sessions", "worktree")

DIR_SELECTORS = ("age", "count", "size", "worktree")

#: The candidate kind directory rows join the `disk` plan as.
HYGIENE_DIR = "hygiene-dir"

#: The candidate kind unreferenced-image rows join the `disk` plan as.
#: The row path carries the image ID, never a tag.
HYGIENE_IMAGE = "hygiene-image"

#: The candidate kind proven-shape session rows join the `disk` plan
#: as. Leaves with no registry entry read as `disk.UNPROVEN` keep
#: rows instead, the `disk.py` precedent.
HYGIENE_SESSION = "hygiene-session"

#: Seconds in a day, for the `age` cutoff.
DAY_S = 24 * 60 * 60

#: Seconds in an hour, for the `worktree` grace cutoff.
HOUR_S = 60 * 60


def _aged_days(now, mtime):
    """Whole days since `mtime`, never negative (a future mtime reads as 0)."""
    return max(0, int((now - mtime) // DAY_S))


def _aged_hours(now, mtime):
    """Whole hours since `mtime`, never negative (a future mtime reads as 0)."""
    return max(0, int((now - mtime) // HOUR_S))


def worktree_token(worktree_path):
    """The dashed worktree basename a ticket template renders for one worktree.

    The one resolver for it: every template match, every expected-name
    rendering and every main-clone exclusion reads through here, never a
    second basename copy. A `<n>-<slug>` worktree renders as its own
    basename; the main clone renders as its directory name.
    """
    return os.path.basename(os.path.normpath(worktree_path))


@dataclass(frozen=True)
class DirEntry:
    """One immediate entry under a rule root, as the `scan` seam reports it.

    `mtime` is the newest modification time under the entry, None when
    unreadable; `size` is the bytes under it. `realpath` is the entry
    resolved past symlinks (the scanner resolves it); it defaults to
    `path` when the scanner already hands back resolved paths.
    """

    path: str
    mtime: float | None
    size: int
    is_symlink: bool = False
    realpath: str | None = None


@dataclass(frozen=True)
class Candidate:
    """One directory row: what, how big, why, and whether proven safe."""

    kind: str
    path: str
    bytes: int
    proof: str
    safe: bool


@dataclass(frozen=True)
class ImageEntry:
    """One image row, as the `list_images` seam reports it.

    `id` is the full image digest in hex, without a scheme; `created`
    is epoch seconds, None when the listing cannot parse it; `size`
    is bytes.
    """

    repository: str
    tag: str
    id: str
    created: float | None
    size: int


@dataclass(frozen=True)
class ContainerEntry:
    """One container row, as the `list_containers` seam reports it.

    `image` is the digest (maybe `sha256:`-prefixed) or the
    `repository:tag` the container runs; `name` names the container.
    """

    image: str
    name: str


class Rule(NamedTuple):
    """One validated `[hygiene.<name>]` rule, exactly as declared."""

    name: str
    repo: str
    kind: str
    base: str | None
    path: str | None
    selector: str | None
    days: int | None = None
    keep: int | None = None
    max_bytes: int | None = None
    prefix: str | None = None
    older_than_days: int | None = None
    tag_script: str | None = None
    retention_days: int | None = None
    owner: str | None = None
    template: str | None = None
    grace_hours: int | None = None


def _fail(where, name, text):
    """A shape error naming the file and the rule (exit 4)."""
    return settings.SettingsError(f"{where}: [hygiene.{name}] {text}")


def _whole(value, where, name, what, minimum):
    """`value` as an int of at least `minimum`, else a refusal.

    Integral floats read as ints (the `heavy` caps precedent); bools,
    strings and fractions are refused, never truncated.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _fail(where, name, f"{what} must be a number, not {value!r}")
    if isinstance(value, float):
        if not value.is_integer():
            raise _fail(where, name, f"{what} must be a whole number, not {value!r}")
        value = int(value)
    if value < minimum:
        raise _fail(where, name, f"{what} {value!r} must be at least {minimum}")
    return value


def _check_repo(raw, where, name):
    repo = raw.get("repo")
    if not isinstance(repo, str) or not paths.plain_repo_name(repo):
        raise _fail(where, name, f"repo {repo!r} is not a plain repository name")
    return repo


def _selector_key(selector):
    """The numeric key a directory `selector` takes."""
    return {"age": "days", "count": "keep", "size": "max_bytes", "worktree": "grace_hours"}[
        selector
    ]


def _check_base_path(raw, where, name):
    """`(base, path)` for a directory rule: a known base and a relative path."""
    base = raw.get("base")
    if base not in BASES:
        raise _fail(where, name, f"base {base!r} must be one of {', '.join(BASES)}")
    path = raw.get("path")
    if not isinstance(path, str) or not path:
        raise _fail(where, name, f"path {path!r} must be a non-empty string")
    return base, path


def _check_template(raw, where, name):
    """The ticket template: exactly one `{worktree}`, naming one entry."""
    template = raw.get("template")
    if not isinstance(template, str) or not template:
        raise _fail(where, name, f"worktree needs template, not {template!r}")
    if template.count("{worktree}") != 1:
        raise _fail(
            where,
            name,
            f"template {template!r} must contain exactly one '{{worktree}}'",
        )
    if "/" in template or os.sep in template or template.startswith("~"):
        raise _fail(where, name, f"template {template!r} must name one entry, never a path")
    return template


def _check_worktree_dir(raw, where, name):
    """`(base, path, owner, template, grace_hours)` for a ticket-keyed rule."""
    allowed = {"repo", "kind", "base", "path", "selector", "owner", "template", "grace_hours"}
    for key in raw:
        # None reads as absent (dict-built rules; TOML has no nulls).
        if key not in allowed and raw[key] is not None:
            raise _fail(where, name, f"has no key {key!r}")
    base, path = _check_base_path(raw, where, name)
    if raw.get("owner") != "worktree":
        raise _fail(where, name, f"worktree needs owner 'worktree', not {raw.get('owner')!r}")
    template = _check_template(raw, where, name)
    grace = raw.get("grace_hours")
    if grace is None:
        return base, path, "worktree", template, 1
    return base, path, "worktree", template, _whole(grace, where, name, "grace_hours", 0)


def _check_dir(raw, where, name):
    """`(base, path, selector, days, keep, max_bytes)` for a dir rule."""
    selector = raw.get("selector")
    if selector not in DIR_SELECTORS:
        raise _fail(where, name, f"selector {selector!r} must be one of {', '.join(DIR_SELECTORS)}")
    allowed = {"repo", "kind", "base", "path", "selector", _selector_key(selector)}
    for key in raw:
        # None reads as absent (dict-built rules; TOML has no nulls),
        # so a count rule carrying `"days": None` is not an extra key.
        if key not in allowed and raw[key] is not None:
            raise _fail(where, name, f"has no key {key!r}")
    base, path = _check_base_path(raw, where, name)
    want = _selector_key(selector)
    if raw.get(want) is None:
        raise _fail(where, name, f"{selector} needs {want}")
    value = _whole(raw.get(want), where, name, want, 1)
    return (
        base,
        path,
        selector,
        value if selector == "age" else None,
        (value if selector == "count" else None),
        (value if selector == "size" else None),
    )


def _check_image(raw, where, name, repo):
    """`(prefix, older_than_days, tag_script)` for an image rule, repo-scoped.

    `tag_script` is the project's tag script (the one resolver): the
    rule declares it, and the caller runs it once per live checkout
    to learn which tags are still live. A rule without it cannot prove
    the current image is not live, so it is required, never defaulted.
    """
    allowed = {"repo", "kind", "prefix", "selector", "older_than_days", "tag_script"}
    for key in raw:
        if key not in allowed and raw[key] is not None:
            raise _fail(where, name, f"has no key {key!r}")
    if raw.get("selector") != "unreferenced":
        raise _fail(where, name, f"selector {raw.get('selector')!r} must be 'unreferenced'")
    prefix = raw.get("prefix")
    if (
        not isinstance(prefix, str)
        or not prefix
        or not (prefix.startswith(repo + "-") or prefix.startswith(repo + "/"))
        or len(prefix) <= len(repo) + 1
    ):
        raise _fail(
            where,
            name,
            f"prefix {prefix!r} must start with the rule's repo {repo!r} plus '-' or '/'",
        )
    script = raw.get("tag_script")
    if not isinstance(script, str) or not script:
        raise _fail(where, name, f"tag_script {script!r} must be the project's tag script path")
    floor = raw.get("older_than_days")
    if floor is None:
        return prefix, None, script
    return prefix, _whole(floor, where, name, "older_than_days", 0), script


def _check_session(raw, where, name):
    """`(base, path, retention_days)` for a session rule."""
    allowed = {"repo", "kind", "base", "path", "retention_days"}
    for key in raw:
        if key not in allowed and raw[key] is not None:
            raise _fail(where, name, f"has no key {key!r}")
    base = raw.get("base")
    if base not in BASES:
        raise _fail(where, name, f"base {base!r} must be one of {', '.join(BASES)}")
    path = raw.get("path")
    if not isinstance(path, str) or not path:
        raise _fail(where, name, f"path {path!r} must be a non-empty string")
    if raw.get("retention_days") is None:
        raise _fail(where, name, "session needs retention_days")
    return base, path, _whole(raw.get("retention_days"), where, name, "retention_days", 1)


def _rule(name, raw, where):
    """The validated `Rule` for one `[hygiene.<name>]` table."""
    if not isinstance(name, str) or not name:
        raise settings.SettingsError(f"{where}: [hygiene] rule names must be non-empty strings")
    if not isinstance(raw, dict):
        raise _fail(where, name, "must be a table")
    kind = raw.get("kind")
    if kind not in ("dir", "image", "session"):
        raise _fail(where, name, f"kind {kind!r} must be one of dir, image, session")
    repo = _check_repo(raw, where, name)
    if kind == "dir":
        if raw.get("selector") == "worktree":
            base, path, owner, template, grace = _check_worktree_dir(raw, where, name)
            return Rule(
                name=name,
                repo=repo,
                kind=kind,
                base=base,
                path=path,
                selector="worktree",
                owner=owner,
                template=template,
                grace_hours=grace,
            )
        base, path, selector, days, keep, max_bytes = _check_dir(raw, where, name)
        return Rule(
            name=name,
            repo=repo,
            kind=kind,
            base=base,
            path=path,
            selector=selector,
            days=days,
            keep=keep,
            max_bytes=max_bytes,
        )
    if kind == "image":
        prefix, floor, script = _check_image(raw, where, name, repo)
        return Rule(
            name=name,
            repo=repo,
            kind=kind,
            base=None,
            path=None,
            selector="unreferenced",
            prefix=prefix,
            older_than_days=floor,
            tag_script=script,
        )
    base, path, retention = _check_session(raw, where, name)
    return Rule(
        name=name,
        repo=repo,
        kind=kind,
        base=base,
        path=path,
        selector=None,
        retention_days=retention,
    )


def _check_prefix_overlap(rules, where):
    """Refuse image prefixes where one starts with the other.

    Two rules racing `docker rmi` over the same image must fail here,
    naming both rules, never at apply time.
    """
    images = sorted(
        (rule for rule in rules.values() if rule.kind == "image"),
        key=lambda rule: rule.name,
    )
    for pos, first in enumerate(images):
        for second in images[pos + 1 :]:
            assert first.prefix is not None and second.prefix is not None
            if first.prefix.startswith(second.prefix) or second.prefix.startswith(first.prefix):
                raise settings.SettingsError(
                    f"{where}: [hygiene.{first.name}] prefix {first.prefix!r} "
                    f"overlaps [hygiene.{second.name}] prefix {second.prefix!r}"
                )


def check_table(raw, where):
    """The validated `[hygiene]` table as `{name: Rule}`, or {} when absent.

    `raw` is the carried table (the `[heavy]` precedent): strict keys,
    one kind per rule with exactly its own keys, repo-scoped image
    prefixes with no overlaps, every image rule declaring the
    project's tag script. Any bad rule refuses the whole load.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise settings.SettingsError(f"{where}: [hygiene] must be a table of rules")
    rules = {name: _rule(name, entry, where) for name, entry in raw.items()}
    _check_prefix_overlap(rules, where)
    return rules


def rules(root):
    """The validated hygiene rules in the ops root's `korapy.toml`.

    `{}` when there is no root, no file, or no `[hygiene]` table. A
    bad rule refuses the whole load with exit 4, naming the rule.
    """
    if not root:
        return {}
    table = settings.read_project(root)
    return check_table(table.get("hygiene", {}), os.path.join(root, settings.PROJECT_FILE))


def _base_dir(rule, root, env, worktrees_setting):
    """The base directory a directory rule's `path` sits under.

    Each base resolves through its existing helper, never a second
    copy. The worktree base resolves through the rule's repo clone
    and the `git.worktrees` setting, defaulting to the registered
    default when the caller passes none.
    """
    if rule.base == "cache":
        return paths.cache_dir(env)
    if rule.base == "state":
        return paths.state_dir(env)
    if rule.base == "sessions":
        return paths.sessions_dir(env)
    if root is None:
        raise settings.SettingsError(f"[hygiene.{rule.name}] base 'worktree' needs the ops root")
    try:
        resolved = settings.load(root=root, repo=rule.repo, env=env)
    except settings.SettingsError as err:
        raise settings.SettingsError(f"[hygiene.{rule.name}] {err}") from None
    clone = settings.abs_clone(root, resolved["clone.path"])
    setting = worktrees_setting
    if setting is None:
        setting = settings.REGISTRY["git.worktrees"].default
    try:
        return worktrees.root(os.path.realpath(clone), setting)
    except worktrees.WorktreeError as err:
        raise settings.SettingsError(f"[hygiene.{rule.name}] {err}") from None


def _protected_dirs(rule, root, env, home, worktrees_setting):
    """`(label, path)` pairs no rule root may be or contain.

    Bases resolve through `env`, so tests redirect them at temp dirs
    and never touch the real state, sessions or cache dirs. `root` is
    the ops root: `declared_roots` refuses before reaching here
    without it, so the clone and worktree-root entries below are
    only skipped by direct callers passing none.
    """
    state = paths.state_dir(env)
    found = [
        ("the home directory", home if home is not None else os.path.expanduser("~")),
        ("the state directory", state),
        ("the cache directory", paths.cache_dir(env)),
        ("the sessions directory", paths.sessions_dir(env)),
        ("the heavy ledger dir", heavy.runs_dir(state_dir=state)),
        ("the host ledger file", paths.host_ledger_path(env)),
    ]
    if root is None:
        return found
    setting = worktrees_setting
    if setting is None:
        setting = settings.REGISTRY["git.worktrees"].default
    for repo in settings.repo_names(root):
        try:
            resolved = settings.load(root=root, repo=repo, env=env)
        except settings.SettingsError as err:
            raise settings.SettingsError(f"[hygiene.{rule.name}] {err}") from None
        clone = settings.abs_clone(root, resolved["clone.path"])
        found.append((f"the clone of repo {repo!r}", clone))
        try:
            grounds = worktrees.root(os.path.realpath(clone), setting)
        except worktrees.WorktreeError as err:
            raise settings.SettingsError(f"[hygiene.{rule.name}] {err}") from None
        found.append((f"the worktree root of repo {repo!r}", grounds))
    return found


def declared_roots(rules, *, root, env=None, worktrees_setting=None, home=None):
    """`{name: realpath}` for every rule with a directory root.

    The one function that joins a rule's `base` and `path`. `root` is
    the ops root and is required: without it the clone and
    worktree-root entries of protected ground would be silently
    skipped, so any rule with a directory root refuses naming the
    rule instead. The root must sit strictly below its base (never
    equal to it, never escaping it, symlinks resolved), must not name
    a `reviews` record dir, and must neither be nor contain protected
    ground (home, clones, worktree roots, state, sessions, cache,
    ledger). Overlapping dir-rule roots are refused the same way, so
    two rules never race `apply` over one tree. Any refusal is exit
    4, naming the rule. Image rules carry no directory root and are
    skipped.
    """
    if root is None:
        offenders = sorted(name for name, rule in rules.items() if rule.kind != "image")
        if offenders:
            raise settings.SettingsError(f"[hygiene.{offenders[0]}] needs the ops root")
        return {}
    found = {}
    for name, rule in rules.items():
        if rule.kind == "image":
            continue
        assert rule.base is not None and rule.path is not None
        base_dir = _base_dir(rule, root, env, worktrees_setting)
        real_base = os.path.realpath(base_dir)
        real = os.path.realpath(os.path.join(base_dir, rule.path))
        if real == real_base:
            raise settings.SettingsError(
                f"[hygiene.{name}] root must sit strictly below its base, never equal to it: {real}"
            )
        if not worktrees.inside(real, real_base):
            raise settings.SettingsError(f"[hygiene.{name}] root resolves outside its base: {real}")
        if "reviews" in os.path.normpath(rule.path).split(os.sep):
            raise settings.SettingsError(
                f"[hygiene.{name}] root must never name a reviews record dir"
            )
        for label, grounds in _protected_dirs(rule, root, env, home, worktrees_setting):
            real_grounds = os.path.realpath(grounds)
            if real == real_grounds:
                raise settings.SettingsError(f"[hygiene.{name}] root {real} is {label}")
            if worktrees.inside(real_grounds, real):
                raise settings.SettingsError(
                    f"[hygiene.{name}] root {real} contains {label} {real_grounds}"
                )
        found[name] = real
    _check_root_overlap(found, rules)
    return found


def _check_root_overlap(found, rules):
    """Refuse dir rules whose roots overlap, naming both rules.

    Two rules racing `apply` over the same tree must fail here,
    never at apply time: ticket identity is only `(repo, number)`
    parsed from the entry name, so overlapping roots across repos
    could delete one repo's open ticket build dir as another
    repo's done one. The `_check_prefix_overlap` precedent for
    image prefixes.
    """
    names = sorted(name for name, rule in rules.items() if rule.kind == "dir" and name in found)
    for pos, first in enumerate(names):
        for second in names[pos + 1 :]:
            one, other = found[first], found[second]
            if one == other or _below_any(one, (other,)) or _below_any(other, (one,)):
                raise settings.SettingsError(
                    f"[hygiene.{first}] root {one} overlaps [hygiene.{second}] root {other}"
                )


def cross_root_overlaps(swept):
    """`(skipped, notes)` for ops roots sharing ground across projects.

    `swept` is `[(ops_root, {name: real})]` holding every swept
    root's declared roots. `declared_roots` already refuses overlaps
    inside one ops root, but two projects sharing one host cache dir
    can still declare the same real root under different repos and
    race `apply` over one tree, so an overlap across different ops
    roots skips every ops root touching it here, naming both rule
    names, instead of planning either. Pure: the sweep only reads
    the verdict.
    """
    flat = [
        (ops_root, name, real)
        for ops_root, hroots in swept
        for name, real in sorted(hroots.items())
    ]
    skipped: set = set()
    notes: list[str] = []
    for pos, (root, name, real) in enumerate(flat):
        for other_root, other_name, other in flat[pos + 1 :]:
            if root == other_root:
                continue
            if real == other or _below_any(real, (other,)) or _below_any(other, (real,)):
                skipped.add(root)
                skipped.add(other_root)
                notes.append(
                    f"reclaim skipped {root}: [{name}] root {real} overlaps "
                    f"[{other_name}] root {other} of {other_root}"
                )
    return skipped, notes


def _resolved(entry):
    """The entry resolved past symlinks, as the scanner reported it."""
    return entry.realpath if entry.realpath is not None else entry.path


def _below_any(resolved, roots):
    """Whether `resolved` sits strictly below one of `roots` (pure strings)."""
    for root in roots:
        try:
            if worktrees.inside(resolved, root):
                return True
        except ValueError:
            continue
    return False


def _drop_note(found, roots):
    """The drop note for an unscannable entry, else None.

    Symlinks are never candidates and never followed; anything resolving
    outside every declared root is dropped. Both drops are notes, never
    rows: a dropped path must not read as kept or safe.
    """
    if found.is_symlink:
        return f"dropped {found.path}: is a symlink"
    if not _below_any(_resolved(found), roots):
        return f"dropped {found.path}: resolves outside a declared root"
    return None


def _eligible(rule, entries, roots, notes):
    """`(kept, live)` after the symlink and escape drops."""
    kept = []
    live = []
    for found in entries:
        dropped = _drop_note(found, roots)
        if dropped is not None:
            notes.append(dropped)
            continue
        if found.mtime is None:
            kept.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: modification time is unreadable (rule {rule.name})",
                    False,
                )
            )
            continue
        live.append(found)
    return kept, live


def _session_eligible(rule, entries, roots, notes):
    """`(kept, live)` for a session rule after the session drops.

    Symlink and escape drops read as notes, the directory precedent. A
    `reviews` record dir is never a candidate (review evidence is
    append-only proof), and a leaf whose ticket belongs to another
    repo is skipped with a note, never a candidate under this rule.
    Ticket identity is `prompts.leaf_ticket`, so a `<ticket>/<role>-<gen>`
    leaf keys on its parent ticket. An unreadable
    mtime is a `hygiene-session` keep row, the `disk.py` session
    precedent, never a `hygiene-dir` row.
    """
    kept = []
    live = []
    for found in entries:
        dropped = _drop_note(found, roots)
        if dropped is not None:
            notes.append(dropped)
            continue
        if os.path.basename(found.path) == "reviews":
            notes.append(
                f"dropped {found.path}: reviews record dirs are never candidates (rule {rule.name})"
            )
            continue
        parsed = prompts.leaf_ticket(found.path)
        if parsed is not None and parsed[0] != rule.repo:
            notes.append(
                f"dropped {found.path}: belongs to repo {parsed[0]!r}, rule is for {rule.repo!r}"
            )
            continue
        if found.mtime is None:
            kept.append(
                Candidate(
                    HYGIENE_SESSION,
                    found.path,
                    found.size,
                    f"kept: its modification time is unreadable (rule {rule.name})",
                    False,
                )
            )
            continue
        live.append(found)
    return kept, live


def _plan_session(rule, idle, *, now, entries, live, notes):
    """Safe rows for done, idle leaves past `retention_days`, keeps else.

    The `disk.py` session proof unchanged: the registry entry for the
    ticket is done, no live unit holds it, and the newest mtime under
    the leaf is older than `retention_days`. Leaves that do not
    resolve to a ticket through `prompts.leaf_ticket`, or resolve but
    hold no registry entry, are `disk.UNPROVEN` keep rows. A
    `<ticket>/<role>-<gen>` leaf keys on its parent ticket. A `None`
    live set (the listing itself failed) keeps every leaf with its
    reason, once noted.
    """
    assert rule.retention_days is not None
    cutoff = now - rule.retention_days * DAY_S
    done = disk.done_tickets(entries, now)
    rows = []
    for found in idle:
        assert found.mtime is not None
        name = os.path.basename(found.path)
        parsed = prompts.leaf_ticket(found.path)
        ticket = None
        if parsed is not None:
            if parsed in done:
                ticket = parsed
            else:
                for record in entries:
                    if registry.ticket_of(record) == parsed:
                        ticket = parsed
                        break
        if ticket is None:
            label = name
            if parsed is not None and name != f"{parsed[0]}-{parsed[1]}":
                label = f"{name} (ticket {parsed[0]}-{parsed[1]})"
            rows.append(
                Candidate(
                    disk.UNPROVEN,
                    found.path,
                    found.size,
                    f"rule {rule.name}; session dir {label} has no registry entry: "
                    "cannot prove nothing is lost",
                    False,
                )
            )
            continue
        state = "done" if ticket in done else "open"
        is_live = live is not None and ticket in live
        aged = _aged_days(now, found.mtime)
        old = found.mtime < cutoff
        if state == "done" and not is_live and live is not None and old:
            rows.append(
                Candidate(
                    HYGIENE_SESSION,
                    found.path,
                    found.size,
                    f"rule {rule.name}; registry done; no live unit; "
                    f"untouched for {aged}d, rule keeps {rule.retention_days}d",
                    True,
                )
            )
            continue
        reasons = []
        if state != "done":
            reasons.append("the registry entry is still open")
        if live is None:
            reasons.append("the live listing failed")
        elif is_live:
            reasons.append("a live unit holds it")
        if not old:
            reasons.append("it was modified within the retention")
        rows.append(
            Candidate(
                HYGIENE_SESSION,
                found.path,
                found.size,
                f"kept: {'; '.join(reasons)} (rule {rule.name})",
                False,
            )
        )
    if (
        live is None
        and rows
        and not any(
            note.startswith(f"rule {rule.name}:") and "live units unreadable" in note
            for note in notes
        )
    ):
        notes.append(f"rule {rule.name}: live units unreadable: session candidates are kept")
    return rows


def _plan_age(rule, live, *, now):
    """Safe rows for entries older than `rule.days`, keep rows for the rest."""
    assert rule.days is not None
    cutoff = now - rule.days * DAY_S
    rows = []
    for found in live:
        assert found.mtime is not None
        aged = _aged_days(now, found.mtime)
        if found.mtime < cutoff:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"rule {rule.name}; untouched for {aged}d, rule keeps {rule.days}d",
                    True,
                )
            )
        else:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: touched {aged}d ago, rule keeps {rule.days}d",
                    False,
                )
            )
    return rows


def _by_mtime_name(found):
    """Oldest first; ties break by ascending basename (the count/size order)."""
    assert found.mtime is not None
    return (found.mtime, os.path.basename(found.path))


#: A ticket number leading a worktree token: `<n>-<slug>` or a bare `<n>`.
_TOKEN_TICKET_RE = re.compile(r"(\d+)(?:-|$)")


def _token_ticket(token, repo):
    """`(repo, number)` the template token names, else None.

    Only a leading ticket number proves the ticket: a token with no
    number cannot name the entry's owner, so it is never a candidate.
    """
    match = _TOKEN_TICKET_RE.match(token)
    if match is None:
        return None
    return (repo, int(match.group(1)))


def _template_pattern(template):
    """The entry-name match for one ticket template (the one compilation)."""
    head, _, tail = template.partition("{worktree}")
    return re.compile(re.escape(head) + "(.+)" + re.escape(tail) + r"\Z")


def matches_ticket_template(rules, name):
    """Whether `name` has the entry shape of a ticket-keyed dir rule.

    The one shape check for scans outside planning: `disk` planning
    drops non-matching names with a note through `_template_pattern`
    (the one compilation), so any other scan must read through here,
    never a second pattern.
    """
    for rule in rules.values():
        if rule.kind == "dir" and rule.selector == "worktree":
            assert rule.template is not None
            if _template_pattern(rule.template).match(name) is not None:
                return True
    return False


def _render(rule, token):
    """The entry name one worktree token renders to under `rule`'s template.

    The one rendering: every expected-name lookup and every main-clone
    exclusion reads through here, so the template maps exactly one way.
    """
    assert rule.template is not None
    head, _, tail = rule.template.partition("{worktree}")
    return head + token + tail


def _expected_names(rule, ticket_worktrees):
    """`{entry name: [(worktree path, repo)]}` the live worktrees render to."""
    found: dict[str, list] = {}
    for wt_path, repo in ticket_worktrees:
        found.setdefault(_render(rule, worktree_token(wt_path)), []).append((wt_path, repo))
    return found


def _main_names(rule, mains):
    """The entry names the main clones render to: never candidates."""
    return {_render(rule, worktree_token(main)) for main in mains}


def _plan_worktree(rule, idle, *, now, entries, live, ticket_worktrees, mains, notes):
    """Safe rows for ticket-owned entries past `grace_hours`, keep rows else.

    A matching entry is ticket-owned: a candidate when its worktree no
    longer exists, or its ticket is done by the existing proof (done
    registry entries, no live unit), and nothing wrote to it within
    `grace_hours`. Open tickets and the main clone's entry are never
    candidates; entries matching no template are dropped with a note
    (shared caches stay out). A `None` live set or `None` worktree
    listing (the listing itself failed) keeps every entry, once noted.
    """
    assert rule.template is not None and rule.grace_hours is not None
    pattern = _template_pattern(rule.template)
    cutoff = now - rule.grace_hours * HOUR_S
    done = disk.done_tickets(entries, now)
    holding = {ticket for record in entries if (ticket := registry.ticket_of(record)) is not None}
    if ticket_worktrees is None:
        rows = [
            Candidate(
                HYGIENE_DIR,
                found.path,
                found.size,
                f"kept: the worktree listing failed (rule {rule.name})",
                False,
            )
            for found in idle
        ]
        notes.append(f"rule {rule.name}: worktree listing unreadable: ticket candidates are kept")
        return rows
    expected = _expected_names(rule, ticket_worktrees)
    main_rendered = _main_names(rule, mains)
    rows = []
    noted_live = False
    for found in idle:
        assert found.mtime is not None
        name = os.path.basename(found.path)
        match = pattern.match(name)
        if match is None:
            notes.append(f"dropped {found.path}: matches no ticket template (rule {rule.name})")
            continue
        if name in main_rendered:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: the main clone owns it (rule {rule.name})",
                    False,
                )
            )
            continue
        if live is None:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: the live listing failed (rule {rule.name})",
                    False,
                )
            )
            if not noted_live:
                notes.append(f"rule {rule.name}: live units unreadable: ticket candidates are kept")
                noted_live = True
            continue
        owners = expected.get(name, [])
        if owners and any(repo != rule.repo for _, repo in owners):
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: a live worktree of another repo owns it (rule {rule.name})",
                    False,
                )
            )
            continue
        ticket = _token_ticket(match.group(1), rule.repo)
        aged = _aged_hours(now, found.mtime)
        old = found.mtime < cutoff
        if ticket is None:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: cannot prove the ticket it belongs to (rule {rule.name})",
                    False,
                )
            )
            continue
        number = f"{ticket[0]}-{ticket[1]}"
        if ticket in holding - done:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: ticket {number} is still open (rule {rule.name})",
                    False,
                )
            )
            continue
        if ticket in live:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: a live unit holds ticket {number} (rule {rule.name})",
                    False,
                )
            )
            continue
        if ticket not in done and not owners:
            if old:
                rows.append(
                    Candidate(
                        HYGIENE_DIR,
                        found.path,
                        found.size,
                        f"rule {rule.name}; worktree gone; no registry entry; "
                        f"untouched for {aged}h, grace {rule.grace_hours}h",
                        True,
                    )
                )
            else:
                rows.append(
                    Candidate(
                        HYGIENE_DIR,
                        found.path,
                        found.size,
                        f"kept: touched {aged}h ago, grace is {rule.grace_hours}h "
                        f"(rule {rule.name})",
                        False,
                    )
                )
            continue
        if ticket not in done:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: has no registry entry: cannot prove nothing is lost (rule {rule.name})",
                    False,
                )
            )
            continue
        if not old:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: touched {aged}h ago, grace is {rule.grace_hours}h (rule {rule.name})",
                    False,
                )
            )
            continue
        if owners:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"rule {rule.name}; ticket {number} done; no live unit; "
                    f"untouched for {aged}h, grace {rule.grace_hours}h",
                    True,
                )
            )
        else:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"rule {rule.name}; ticket {number} done; worktree gone; "
                    f"untouched for {aged}h, grace {rule.grace_hours}h",
                    True,
                )
            )
    return rows


def _plan_count(rule, live, *, notes):
    """All but the newest `rule.keep` are safe; the survivors are named."""
    assert rule.keep is not None
    ordered = sorted(live, key=_by_mtime_name)
    survivors = ordered[-rule.keep :] if rule.keep else []
    safe = {found.path for found in ordered[: len(ordered) - len(survivors)]}
    rows = []
    for found in live:
        if found.path in safe:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"rule {rule.name}; outside newest {rule.keep} by mtime",
                    True,
                )
            )
        else:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: within newest {rule.keep} by mtime (rule {rule.name})",
                    False,
                )
            )
    if survivors:
        notes.append(f"rule {rule.name}: keeps {', '.join(found.path for found in survivors)}")
    return rows


def _plan_size(rule, live, unreadable_bytes):
    """Oldest first, safe until the root would measure under `max_bytes`."""
    assert rule.max_bytes is not None
    ordered = sorted(live, key=_by_mtime_name)
    remaining = unreadable_bytes + sum(found.size for found in ordered)
    rows = []
    for found in ordered:
        if remaining <= rule.max_bytes:
            rows.append(
                Candidate(
                    HYGIENE_DIR,
                    found.path,
                    found.size,
                    f"kept: under budget now (rule {rule.name})",
                    False,
                )
            )
            continue
        rows.append(
            Candidate(
                HYGIENE_DIR,
                found.path,
                found.size,
                f"rule {rule.name}; oldest-first until under {rule.max_bytes} bytes",
                True,
            )
        )
        remaining -= found.size
    return rows


def _image_age(now, created):
    """`created` as `8d` or `21h` ago, never negative."""
    days = int((now - created) // DAY_S)
    if days >= 1:
        return f"{days}d"
    return f"{max(0, int((now - created) // HOUR_S))}h"


def _normalize_digest(text):
    """An image digest without its scheme, for the unreferenced match."""
    digest = text.strip()
    if digest.startswith("sha256:"):
        digest = digest[len("sha256:") :]
    return digest


def _image_user(image_id, tags, containers):
    """The container name running the image, by digest or tag, else None."""
    names = {image_id} | set(tags)
    for container in containers:
        if _normalize_digest(container.image) in names:
            return container.name
    return None


def _plan_image_id(rule, image_id, rows, *, now, containers, unreadable, live_tags):
    """The one row for an image ID: safe when unused, untagged-live, past the floor.

    An ID carrying a tag the project's tag script resolves for a live
    checkout is always kept: the next start from that checkout would
    rebuild or repull it. `live_tags=None` (the script was unreadable)
    keeps everything: an unknown live set proves nothing.
    """
    tags = sorted(f"{row.repository}:{row.tag}" for row in rows)
    size = max(row.size for row in rows)
    known = [row.created for row in rows if row.created is not None]
    created = max(known) if known else None
    if unreadable:
        return Candidate(
            HYGIENE_IMAGE,
            image_id,
            size,
            f"kept: container listing unreadable (rule {rule.name})",
            False,
        )
    if live_tags is None:
        return Candidate(
            HYGIENE_IMAGE,
            image_id,
            size,
            f"kept: live tags unreadable (rule {rule.name})",
            False,
        )
    live = sorted(set(tags) & set(live_tags))
    if live:
        return Candidate(
            HYGIENE_IMAGE,
            image_id,
            size,
            f"kept: tag {live[0]} is live (rule {rule.name})",
            False,
        )
    user = _image_user(image_id, tags, containers)
    if user is not None:
        return Candidate(
            HYGIENE_IMAGE,
            image_id,
            size,
            f"kept: used by container {user} (rule {rule.name})",
            False,
        )
    floor = rule.older_than_days
    if floor is not None:
        if created is None:
            return Candidate(
                HYGIENE_IMAGE,
                image_id,
                size,
                f"kept: creation time is unreadable (rule {rule.name})",
                False,
            )
        if created >= now - floor * DAY_S:
            return Candidate(
                HYGIENE_IMAGE,
                image_id,
                size,
                f"kept: built {_image_age(now, created)} ago, floor is {floor}d (rule {rule.name})",
                False,
            )
        return Candidate(
            HYGIENE_IMAGE,
            image_id,
            size,
            f"rule {rule.name}; tags {', '.join(tags)}; no container uses it; "
            f"built {_image_age(now, created)} ago, floor {floor}d",
            True,
        )
    tail = f"; built {_image_age(now, created)} ago" if created is not None else ""
    return Candidate(
        HYGIENE_IMAGE,
        image_id,
        size,
        f"rule {rule.name}; tags {', '.join(tags)}; no container uses it{tail}",
        True,
    )


def root_live_tags(root, rules, mains, pairs, *, resolve):
    """The `repository:tag` set for one ops root's image rules, None when unproven.

    The one assembly every image plan reads through: each image
    rule's tag script (a relative path joins `root`, the ops root
    declaring it) runs once per checkout (the main-clone paths
    plus the rule repo's live worktree paths) through
    `resolve(script, checkouts)`. `pairs=None` (the worktree listing
    failed) reads as None: unknown checkouts prove nothing. Roots
    with no image rules resolve as empty without running anything;
    any `None` resolution reads the whole set as None, never
    partial: a partial live set could name a live image safe.
    """
    if not any(rule.kind == "image" for rule in rules.values()):
        return set()
    if pairs is None:
        return None
    tags: set[str] = set()
    for rule in rules.values():
        if rule.kind != "image":
            continue
        assert rule.tag_script is not None
        script = rule.tag_script
        if not os.path.isabs(script):
            script = os.path.normpath(os.path.join(root, script))
        checkouts = list(mains) + [path for path, repo in pairs if repo == rule.repo]
        resolved = resolve(script, checkouts)
        if resolved is None:
            return None
        tags.update(resolved)
    return tags


def _plan_image(rule, *, now, list_images, list_containers, live_tags, notes):
    """Safe rows for images no container uses past the floor, keeps else.

    One row per image ID listing all its tags, so tags sharing one ID
    never plan twice. A row whose repository is not the rule prefix is
    dropped with a note. A `None` image listing (Docker or the daemon
    is unreachable) plans no candidates, once noted. A `None`
    container listing keeps every row with its reason, once noted,
    and so does a `None` live-tag set (the tag script was
    unreadable). Missing seams refuse naming the rule: a declared
    image rule with no wiring fails loudly, never silently doing
    nothing.
    """
    if list_images is None or list_containers is None:
        raise settings.SettingsError(f"[hygiene.{rule.name}] needs the image listing seams")
    rows = list_images(rule.prefix)
    if rows is None:
        notes.append(f"rule {rule.name}: image listing unreadable: no image candidates are planned")
        return []
    containers = list_containers()
    if containers is None:
        notes.append(f"rule {rule.name}: container listing unreadable: image candidates are kept")
    if live_tags is None:
        notes.append(f"rule {rule.name}: tag script unreadable: image candidates are kept")
    groups: dict[str, list[ImageEntry]] = {}
    for row in rows:
        if row.repository != rule.prefix:
            notes.append(
                f"dropped {row.repository}:{row.tag}: repository is outside prefix {rule.prefix}"
            )
            continue
        groups.setdefault(row.id, []).append(row)
    unreadable = containers is None
    return [
        _plan_image_id(
            rule,
            image_id,
            grouped,
            now=now,
            containers=() if unreadable else containers,
            unreadable=unreadable,
            live_tags=live_tags,
        )
        for image_id, grouped in sorted(groups.items())
    ]


def plan(
    rules,
    roots,
    *,
    now,
    scan,
    entries=(),
    live=None,
    worktrees=(),
    mains=(),
    list_images=None,
    list_containers=None,
    live_tags=None,
):
    """`(candidates, notes)` planning every rule kind over injected seams.

    `rules` is `{name: Rule}`, `roots` is `{name: realpath}` from
    `declared_roots` (a missing root for a planned dir or session rule
    refuses, naming the rule), and `scan(root)` lists that root's
    `DirEntry` rows. `entries` is `registry.load_all()` output and
    `live` is the `(repo, number)` ticket set, None when the listing
    itself failed (every session leaf is then kept). `worktrees` is
    the live `(worktree path, repo)` pairs, None when that listing
    itself failed (every ticket entry is then kept), and `mains` is
    the main-clone paths (never candidates). `list_images(prefix)`
    lists `ImageEntry` rows and `list_containers()` lists
    `ContainerEntry` rows; both are required when an image rule
    exists, and a declared image rule with no wiring refuses naming
    the rule instead of planning nothing. `live_tags` is the
    `repository:tag` set the caller resolved through each image
    rule's tag script, None when a script was unreadable (every image
    row is then kept: an unknown live set proves nothing). Nothing is
    deleted and nothing joins a base and a path here;
    `declared_roots` stays the one join.
    """
    candidates: list[Candidate] = []
    notes: list[str] = []
    grounds = tuple(roots.values())
    for name, rule in rules.items():
        if rule.kind == "image":
            candidates.extend(
                _plan_image(
                    rule,
                    now=now,
                    list_images=list_images,
                    list_containers=list_containers,
                    live_tags=live_tags,
                    notes=notes,
                )
            )
            continue
        root = roots.get(name)
        if root is None:
            raise settings.SettingsError(f"[hygiene.{name}] has no declared root")
        if rule.kind == "session":
            kept, idle = _session_eligible(rule, scan(root), grounds, notes)
            candidates.extend(kept)
            candidates.extend(
                _plan_session(rule, idle, now=now, entries=entries, live=live, notes=notes)
            )
            continue
        kept, idle = _eligible(rule, scan(root), grounds, notes)
        candidates.extend(kept)
        if rule.selector == "age":
            candidates.extend(_plan_age(rule, idle, now=now))
        elif rule.selector == "count":
            candidates.extend(_plan_count(rule, idle, notes=notes))
        elif rule.selector == "size":
            candidates.extend(_plan_size(rule, idle, sum(found.bytes for found in kept)))
        elif rule.selector == "worktree":
            candidates.extend(
                _plan_worktree(
                    rule,
                    idle,
                    now=now,
                    entries=entries,
                    live=live,
                    ticket_worktrees=worktrees,
                    mains=mains,
                    notes=notes,
                )
            )
        else:  # pragma: no cover - check_table refuses any other selector
            raise settings.SettingsError(
                f"[hygiene.{name}] selector {rule.selector!r} is not planned"
            )
    return tuple(candidates), tuple(notes)


#: Errnos that read as somebody else's files: container builds that
#: ran as root leave files the invoking user cannot delete.
ROOT_OWNED_ERRNOS = frozenset({errno.EACCES, errno.EPERM})


def removal_reason(size, err):
    """The kept reason for a failed path removal.

    Permission failures read as root-owned files with the fix (run the
    build container as the invoking user), so one unremovable entry is
    reported, never fatal. A read-only mount reads as read-only with
    its own fix: rerunning the container as the invoking user cannot
    help there. Anything else keeps the error text. The sweep
    continues either way.
    """
    if isinstance(err, OSError) and err.errno == errno.EROFS:
        return f"read-only filesystem ({size} bytes), remount read-write or drop the rule"
    if isinstance(err, OSError) and err.errno in ROOT_OWNED_ERRNOS:
        return f"root-owned files ({size} bytes), run the build container as the invoking user"
    return str(err) or "removal failed"


def find_root_owned(rules, roots, *, stat=os.stat, euid=None):
    """`["rule <name> (project <repo>): <path>", ...]` for unremovable entries.

    `roots` is `{rule name: realpath}` from `declared_roots`, and the
    project is each rule's repo. Removal needs write permission on the
    parent directory, not ownership of the entry itself, so a
    foreign-owned file directly under a writable root unlinks fine and
    is not flagged; a foreign-owned directory usually fails the
    sweep's tree removal, so it is flagged. A user-owned directory
    holding a foreign-owned entry one level down fails the same way
    (the observed root-owned log inside a build directory), so the
    nested entry is flagged too. Only two levels are read: a full
    walk is too heavy for a health report. Symlinks are never flagged
    and never followed: unlinking the link itself always succeeds, and
    descending through one would audit trees outside the declared
    root. `stat` and `euid` are seams; tests inject fakes, so no test
    depends on who owns the checkout.
    """
    try:
        me = os.geteuid() if euid is None else euid
    except (AttributeError, OSError):
        return []
    if me == 0:
        return []
    found = []
    for name, root in sorted(roots.items()):
        rule = rules.get(name)
        repo = rule.repo if rule is not None else "?"
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in names:
            path = os.path.join(root, entry)
            if os.path.islink(path):
                continue
            try:
                owned = stat(path).st_uid == me
            except OSError:
                continue
            if not owned:
                if os.path.isdir(path):
                    found.append(f"rule {name} (project {repo}): {path}")
                continue
            if not os.path.isdir(path):
                continue
            try:
                children = sorted(os.listdir(path))
            except OSError:
                continue
            for child in children:
                nested = os.path.join(path, child)
                if os.path.islink(nested):
                    continue
                try:
                    if stat(nested).st_uid != me:
                        found.append(f"rule {name} (project {repo}): {nested}")
                except OSError:
                    continue
    return found


def _apply_image(candidate, fresh_by_path, *, remove_image, result):
    """Remove one safe image row still safe on a fresh plan, else keep it.

    Image rows never touch the path containment or symlink checks:
    the row path is an image ID, and removal names it through
    `remove_image`, never through the path remover. A row gone from
    the fresh listing is kept: an image that cannot be resolved
    proves nothing.
    """
    if not candidate.safe:
        result.kept.append((candidate.path, "not eligible for --apply"))
        return
    again = fresh_by_path.get(candidate.path)
    if again is None or again.kind != HYGIENE_IMAGE:
        result.kept.append((candidate.path, "no longer listed"))
        return
    if not again.safe:
        result.kept.append((candidate.path, again.proof))
        return
    try:
        remove_image(candidate.path)
    except Exception as err:  # noqa: BLE001 - one failure must not stop the rest
        result.kept.append((candidate.path, str(err) or "removal failed"))
    else:
        result.removed.append(candidate.path)


def apply(
    candidates,
    *,
    rules,
    roots,
    now,
    scan,
    entries=(),
    live=None,
    worktrees=(),
    mains=(),
    remove,
    remove_image,
    list_images=None,
    list_containers=None,
    live_tags=None,
):
    """Remove only the safe hygiene rows still safe on a fresh plan.

    `remove(path)` and `remove_image(image_id)` are the required
    destruction seams (no defaults): a caller that passes nothing
    fails closed instead of falling back to a real deletion. Apply
    re-plans once first and deletes only rows safe in both runs: the
    `scan`, `list_images` and `list_containers` reader seams run anew
    inside apply, so a touched entry, a container started since the
    plan, or an image gone from the listing is kept with its fresh
    reason. `entries`, `live`, `worktrees`, `mains` and `live_tags`
    are the caller's snapshot: a caller that separates plan from
    apply in time re-reads them before calling (the `disk --apply`
    path re-reads the live set and the worktree listing, and
    `drive.reclaim_sweep` re-reads its snapshots just before
    applying), and a stale snapshot leaves its window open.
    Containment mirrors the plan: inside a declared root, never a
    root itself, never a symlink. Returns a `disk.ApplyResult`.
    """
    grounds = tuple(roots.values())
    fresh, _ = plan(
        rules,
        roots,
        now=now,
        scan=scan,
        entries=entries,
        live=live,
        worktrees=worktrees,
        mains=mains,
        list_images=list_images,
        list_containers=list_containers,
        live_tags=live_tags,
    )
    fresh_by_path = {found.path: found for found in fresh}
    result = disk.ApplyResult()
    for candidate in candidates:
        if candidate.kind == HYGIENE_IMAGE:
            _apply_image(candidate, fresh_by_path, remove_image=remove_image, result=result)
            continue
        if candidate.kind not in (HYGIENE_DIR, HYGIENE_SESSION) or not candidate.safe:
            result.kept.append((candidate.path, "not eligible for --apply"))
            continue
        if not _below_any(os.path.realpath(candidate.path), grounds):
            result.kept.append((candidate.path, "resolves outside a declared root"))
            continue
        if os.path.islink(candidate.path):
            result.kept.append((candidate.path, "is a symlink"))
            continue
        again = fresh_by_path.get(candidate.path)
        if again is None or not again.safe:
            result.kept.append(
                (candidate.path, again.proof if again is not None else "no longer safe")
            )
            continue
        try:
            remove(candidate.path)
        except Exception as err:  # noqa: BLE001 - one failure must not stop the rest
            result.kept.append((candidate.path, removal_reason(candidate.bytes, err)))
        else:
            result.removed.append(candidate.path)
    return result
