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

Planning (`plan`) is pure over injected listings: `dir` rules plan
age, count and size selectors, `session` rules plan the `disk.py`
session proof unchanged (done registry entry, no live unit, older
than `retention_days`), and `image` rules plan one row per image ID
over the injected `images` and `containers` listings plus the
injected `keep_tags` needs. An image is safe when no running
container uses its ID, no live worktree or the default branch
resolves to one of its tags through the rule's `tag_resolver`, and,
when the rule sets `older_than_days`, its creation time is past the
floor; the row lists every tag sharing the ID so multi-tag images
never plan twice. `apply_images` re-lists both sides before
each removal, and removes by ID through the required
`remove_image` seam, never by tag.
"""

import os
from dataclasses import dataclass
from typing import NamedTuple

from korapy import disk, heavy, paths, prompts, registry, settings, worktrees

#: The fixed vocabulary of directory bases. Each resolves through its
#: existing helper; anything else is exit 4, never a guessed dir.
BASES = ("cache", "state", "sessions", "worktree")

DIR_SELECTORS = ("age", "count", "size")

#: The candidate kind directory rows join the `disk` plan as.
HYGIENE_DIR = "hygiene-dir"

#: The candidate kind proven-shape session rows join the `disk` plan
#: as. Leaves with no registry entry read as `disk.UNPROVEN` keep
#: rows instead, the `disk.py` precedent.
HYGIENE_SESSION = "hygiene-session"

#: The candidate kind image rows join the `disk` plan as, one row per
#: image ID listing every tag sharing it.
HYGIENE_IMAGE = "hygiene-image"

#: Seconds in a day, for the `age` cutoff.
DAY_S = 24 * 60 * 60


def _aged_days(now, mtime):
    """Whole days since `mtime`, never negative (a future mtime reads as 0)."""
    return max(0, int((now - mtime) // DAY_S))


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
class ImageEntry:
    """One image tag row, as the `list_images` seam reports it.

    One row per `repository:tag`, so several rows can share one `id`.
    `created` is the image creation time, None when unreadable;
    `size` is the image bytes. The planner groups rows by `id` and
    carries one candidate row per image.
    """

    repository: str
    tag: str
    id: str
    created: float | None
    size: int = 0


@dataclass(frozen=True)
class ContainerEntry:
    """One running container, as the `list_containers` seam reports it.

    `image_id` names the image the container runs from, in the same
    ID form the image rows use (both sides strip a `sha256:` scheme
    before comparing, so digests and short IDs meet).
    """

    name: str
    image_id: str


@dataclass(frozen=True)
class KeepTag:
    """One tag a live checkout needs, as the tag resolver reports it.

    `tag` is the full `repository:tag` reference the rule's
    `tag_resolver` command printed; `source` names the checkout that
    needs it (`worktree <path>` or `default branch <name>`).
    """

    tag: str
    source: str


@dataclass(frozen=True)
class KeepTags:
    """What an image rule must keep for live checkouts.

    `needs` is one entry per checkout whose tag the resolver
    returned; `unresolved` names the checkouts whose tag the
    resolver failed to return (a failed command, or output the
    contract does not define). An unresolved checkout keeps every
    image under the rule: its need is unknown, so no ID is proven
    unneeded.
    """

    needs: tuple[KeepTag, ...] = ()
    unresolved: tuple[str, ...] = ()


@dataclass(frozen=True)
class Candidate:
    """One reclaim row: what, how big, why, and whether proven safe."""

    kind: str
    path: str
    bytes: int
    proof: str
    safe: bool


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
    tag_resolver: str | None = None
    retention_days: int | None = None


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
    return {"age": "days", "count": "keep", "size": "max_bytes"}[selector]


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
    base = raw.get("base")
    if base not in BASES:
        raise _fail(where, name, f"base {base!r} must be one of {', '.join(BASES)}")
    path = raw.get("path")
    if not isinstance(path, str) or not path:
        raise _fail(where, name, f"path {path!r} must be a non-empty string")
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
    """`(prefix, older_than_days, tag_resolver)` for an image rule, repo-scoped."""
    allowed = {"repo", "kind", "prefix", "selector", "older_than_days", "tag_resolver"}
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
    resolver = raw.get("tag_resolver")
    if not isinstance(resolver, str) or not resolver:
        raise _fail(where, name, f"tag_resolver {resolver!r} must be a non-empty string")
    floor = raw.get("older_than_days")
    if floor is None:
        return prefix, None, resolver
    return prefix, _whole(floor, where, name, "older_than_days", 0), resolver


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
        prefix, floor, resolver = _check_image(raw, where, name, repo)
        return Rule(
            name=name,
            repo=repo,
            kind=kind,
            base=None,
            path=None,
            selector="unreferenced",
            prefix=prefix,
            older_than_days=floor,
            tag_resolver=resolver,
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
    prefixes with no overlaps. Any bad rule refuses the whole load.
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


def _abs_clone(root, clone):
    """A clone path as an absolute path, resolved against the ops root.

    The one place in `hygiene.py` a relative `clone.path` joins the ops
    root: both the base resolver and the protected-grounds listing read
    through here, so the worktree base and the recorded clone ground
    never disagree.
    """
    if os.path.isabs(clone):
        return clone
    return os.path.normpath(os.path.join(root, clone))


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
    clone = _abs_clone(root, resolved["clone.path"])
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
        clone = _abs_clone(root, resolved["clone.path"])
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
    ledger). Any refusal is exit 4, naming the rule. Image rules
    carry no directory root and are skipped.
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
    return found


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


def _canon_image_id(value):
    """The image ID past the `sha256:` scheme rendering.

    The lister and the container side may render the same image
    differently (a short ID beside a digest); both sides compare
    through here so the renderings meet. Nothing here guesses across
    distinct IDs: truncation is the seam's to normalize, never ours.
    """
    return value.removeprefix("sha256:")


def _group_images(rows):
    """`{id: [rows]}` with each group in `(repository, tag)` order.

    Groups key on the canonical ID, so one image reported under two
    renderings still plans as one row.
    """
    groups: dict[str, list[ImageEntry]] = {}
    for row in rows:
        groups.setdefault(_canon_image_id(row.id), []).append(row)
    for group in groups.values():
        group.sort(key=lambda row: (row.repository, row.tag))
    return groups


def resolve_keep_tags(rule, *, worktree_paths, default_branch, resolve_tag):
    """The `KeepTags` one image rule must keep for live checkouts.

    Calls `resolve_tag(rule.tag_resolver, subject)` for every live
    worktree path plus the default branch name: the one injectable
    seam, so tests inject a fake and production runs the rule's one
    declared command. The command prints the full `repository:tag`
    the checkout needs (surrounding whitespace is stripped; an empty
    answer or None means the checkout needs no image). A checkout
    whose tag the seam fails to return lands in `unresolved` instead
    of `needs`: its need is unknown, so the planner keeps every
    image under the rule rather than guessing.
    """
    assert rule.tag_resolver is not None
    needs = []
    unresolved = []
    subjects = [(path, f"worktree {path}") for path in worktree_paths]
    subjects.append((default_branch, f"default branch {default_branch}"))
    for subject, source in subjects:
        try:
            tag = resolve_tag(rule.tag_resolver, subject)
        except Exception:  # noqa: BLE001 - a failed resolution keeps everything
            unresolved.append(source)
            continue
        if tag is None:
            continue
        if not isinstance(tag, str):
            unresolved.append(source)
            continue
        cleaned = tag.strip()
        if not cleaned:
            continue
        needs.append(KeepTag(tag=cleaned, source=source))
    return KeepTags(needs=tuple(needs), unresolved=tuple(unresolved))


def _check_keep_keys(rules, keep_tags):
    """Refuse stale or missing keep-tags, naming the key (exit 4).

    A stale entry (a renamed rule) would silently drop the needs the
    resolver reported, and a missing entry (an image rule the
    resolver never ran for) would silently read as no worktree
    needing anything on a destructive path. Both refuse instead.
    """
    for key in keep_tags:
        rule = rules.get(key)
        if rule is None or rule.kind != "image":
            raise settings.SettingsError(f"[hygiene.{key}] has keep-tags but no image rule")
    for name, rule in rules.items():
        if rule.kind == "image" and name not in keep_tags:
            raise settings.SettingsError(f"[hygiene.{name}] has no keep-tags for its image rule")


def _plan_image(rule, groups, containers, *, now, keep, notes):
    """Safe and keep rows for one image rule, one row per image ID.

    Only groups with a tag under the rule's prefix belong to the
    rule; a group sharing a tag outside the prefix is dropped with a
    note, since removing by ID would reach past what the rule proves
    safe. An ID carrying a tag a live worktree or the default branch
    needs is kept naming the tag and who needs it; an ID kept while
    any checkout is unresolved names the failed checkouts instead. A
    referenced ID is kept naming every using container; an
    unreferenced ID past the `older_than_days` floor (when set) is
    safe. `apply_images` re-lists both sides before each
    `docker rmi <id>`: a tag can move and a container can start
    between plan and apply, including mid-apply.
    """
    assert rule.prefix is not None
    used = {}
    for found in containers:
        used.setdefault(_canon_image_id(found.image_id), []).append(found.name)
    cutoff = None if rule.older_than_days is None else now - rule.older_than_days * DAY_S
    wanted: dict[str, list[str]] = {}
    for need in keep.needs:
        wanted.setdefault(need.tag, []).append(need.source)
    rows = []
    for image_id in sorted(groups):
        group = groups[image_id]
        tags = sorted({f"{row.repository}:{row.tag}" for row in group})
        if not any(row.repository.startswith(rule.prefix) for row in group):
            continue
        foreign = sorted(
            {
                f"{row.repository}:{row.tag}"
                for row in group
                if not row.repository.startswith(rule.prefix)
            }
        )
        if foreign:
            notes.append(
                f"dropped {image_id}: shares tags outside "
                f"rule {rule.name}'s prefix {rule.prefix!r}: {', '.join(foreign)}"
            )
            continue
        if keep.unresolved:
            sources = ", ".join(sorted(set(keep.unresolved)))
            rows.append(
                Candidate(
                    HYGIENE_IMAGE,
                    image_id,
                    group[0].size,
                    f"kept: tag resolver failed for {sources} (rule {rule.name})",
                    False,
                )
            )
            continue
        hit = sorted({tag for tag in tags if tag in wanted})
        if hit:
            sources = ", ".join(sorted({source for tag in hit for source in wanted[tag]}))
            rows.append(
                Candidate(
                    HYGIENE_IMAGE,
                    image_id,
                    group[0].size,
                    f"kept: tag {', '.join(hit)} is needed by {sources} (rule {rule.name})",
                    False,
                )
            )
            continue
        names = sorted(set(used.get(_canon_image_id(image_id), ())))
        if names:
            quoted = ", ".join(f"'{name}'" for name in names)
            noun = "container" if len(names) == 1 else "containers"
            rows.append(
                Candidate(
                    HYGIENE_IMAGE,
                    image_id,
                    group[0].size,
                    f"kept: used by {noun} {quoted} (rule {rule.name})",
                    False,
                )
            )
            continue
        created = group[0].created
        if rule.older_than_days is not None and created is None:
            rows.append(
                Candidate(
                    HYGIENE_IMAGE,
                    image_id,
                    group[0].size,
                    f"kept: creation time is unreadable (rule {rule.name})",
                    False,
                )
            )
            continue
        aged = None if created is None else _aged_days(now, created)
        if cutoff is not None:
            assert created is not None and aged is not None
            if not created < cutoff:
                rows.append(
                    Candidate(
                        HYGIENE_IMAGE,
                        image_id,
                        group[0].size,
                        f"kept: built {aged}d ago, floor is {rule.older_than_days}d "
                        f"(rule {rule.name})",
                        False,
                    )
                )
                continue
        built = "" if aged is None else f"; built {aged}d ago"
        floor = "" if rule.older_than_days is None else f", floor {rule.older_than_days}d"
        rows.append(
            Candidate(
                HYGIENE_IMAGE,
                image_id,
                group[0].size,
                f"rule {rule.name}; tags {', '.join(tags)}; no container uses it{built}{floor}",
                True,
            )
        )
    listed = set()
    for group in groups.values():
        if any(row.repository.startswith(rule.prefix) for row in group):
            listed.update(f"{row.repository}:{row.tag}" for row in group)
    if keep.unresolved:
        sources = ", ".join(sorted(set(keep.unresolved)))
        notes.append(
            f"rule {rule.name}: tag resolver failed for {sources}: "
            f"keeping every image under {rule.prefix!r}"
        )
    for tag in sorted(wanted):
        if tag not in listed:
            sources = ", ".join(sorted(set(wanted[tag])))
            notes.append(f"rule {rule.name}: tag {tag} needed by {sources} matches no listed image")
    return rows


def plan(
    rules,
    roots,
    *,
    now,
    scan,
    entries=(),
    live=None,
    images=(),
    containers=(),
    keep_tags=None,
):
    """`(candidates, notes)` planning every rule kind over injected listings.

    `rules` is `{name: Rule}`, `roots` is `{name: realpath}` from
    `declared_roots` (a missing root for a planned `dir` or `session`
    rule refuses, naming the rule; image rules carry no directory
    root and need none), and `scan(root)` lists that root's
    `DirEntry` rows. `images` is the injected `list_images` output
    across rules (each rule plans the groups with a tag under its
    prefix) and `containers` is the injected `list_containers`
    output. `keep_tags` maps every image rule name to its `KeepTags` as
    `resolve_keep_tags` returned; a missing entry for an image rule,
    or a key naming no image rule, refuses with exit 4 (the disk
    wiring resolves every image rule before planning). `entries` is
    `registry.load_all()` output and
    `live` is the `(repo, number)` ticket set, None when the listing
    itself failed (every session leaf is then kept). Nothing is
    deleted and nothing joins a base and a path here;
    `declared_roots` stays the one join.
    """
    candidates: list[Candidate] = []
    notes: list[str] = []
    grounds = tuple(roots.values())
    groups = _group_images(images)
    resolved = keep_tags or {}
    _check_keep_keys(rules, resolved)
    for name, rule in rules.items():
        if rule.kind == "image":
            candidates.extend(
                _plan_image(
                    rule,
                    groups,
                    containers,
                    now=now,
                    keep=resolved[name],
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
        else:  # pragma: no cover - check_table refuses any other selector
            raise settings.SettingsError(
                f"[hygiene.{name}] selector {rule.selector!r} is not planned"
            )
    return tuple(candidates), tuple(notes)


def _covering_rule(image_rules, group):
    """The one image rule proving every tag in `group`, else None.

    Removal names an image ID, so every tag sharing the ID must sit
    under a single rule's prefix. Zero or several covering rules (a
    changed config between plan and apply) proves nothing: the
    caller keeps the ID.
    """
    covering = [
        rule for rule in image_rules if all(row.repository.startswith(rule.prefix) for row in group)
    ]
    if len(covering) != 1:
        return None
    return covering[0]


def apply_images(candidates, *, rules, list_images, list_containers, keep_tags, remove_image, now):
    """Remove safe `hygiene-image` candidates, re-verified just before removing.

    `list_images()` and `list_containers()` are the read seams, called
    fresh before each candidate so no plan-time listing is trusted: a
    tag can move and a container can start between plan and apply,
    including mid-apply. `keep_tags` maps every image rule name to
    its freshly resolved `KeepTags`; a missing entry, or a stale key
    naming no image rule, refuses naming the key. Resolve them
    immediately before calling, never reuse the plan-time set.
    `remove_image(image_id)` is the required destruction seam (no
    default): it runs non-force `docker rmi <id>`, naming the ID,
    never a tag, so the daemon refuses an image a container started
    using as a second guard. Anything else is kept with its reason:
    a non-image or unsafe row, an unreadable listing, an ID no
    longer listed, an ID whose fresh tags no single rule covers, an
    ID carrying a needed tag, an unresolved checkout, a fresh
    container reference, an unreadable creation time under a floor,
    or an ID younger than the floor. Returns a `disk.ApplyResult`.
    """
    result = disk.ApplyResult()
    image_rules = [rule for rule in rules.values() if rule.kind == "image"]
    resolved = keep_tags or {}
    _check_keep_keys(rules, resolved)
    for candidate in candidates:
        if candidate.kind != HYGIENE_IMAGE or not candidate.safe:
            result.kept.append((candidate.path, "not eligible for --apply"))
            continue
        try:
            images = list(list_images())
        except Exception as err:  # noqa: BLE001 - an unreadable listing keeps everything
            result.kept.append(
                (candidate.path, f"image listing failed: {str(err) or 'image listing failed'}")
            )
            continue
        try:
            containers = list(list_containers())
        except Exception as err:  # noqa: BLE001 - an unreadable listing keeps everything
            result.kept.append(
                (
                    candidate.path,
                    f"container listing failed: {str(err) or 'container listing failed'}",
                )
            )
            continue
        groups = _group_images(images)
        used: dict[str, list[str]] = {}
        for found in containers:
            used.setdefault(_canon_image_id(found.image_id), []).append(found.name)
        group = groups.get(_canon_image_id(candidate.path))
        if group is None:
            result.kept.append((candidate.path, "no longer listed"))
            continue
        rule = _covering_rule(image_rules, group)
        if rule is None:
            result.kept.append((candidate.path, "no single image rule covers it now"))
            continue
        assert rule.prefix is not None
        keep = resolved[rule.name]
        cutoff = None if rule.older_than_days is None else now - rule.older_than_days * DAY_S
        if keep.unresolved:
            sources = ", ".join(sorted(set(keep.unresolved)))
            result.kept.append(
                (candidate.path, f"tag resolver failed for {sources} now (rule {rule.name})")
            )
            continue
        wanted: dict[str, list[str]] = {}
        for need in keep.needs:
            wanted.setdefault(need.tag, []).append(need.source)
        tags = {f"{row.repository}:{row.tag}" for row in group}
        hit = sorted(tag for tag in tags if tag in wanted)
        if hit:
            sources = ", ".join(sorted({source for tag in hit for source in wanted[tag]}))
            result.kept.append(
                (
                    candidate.path,
                    f"tag {', '.join(hit)} is needed by {sources} now (rule {rule.name})",
                )
            )
            continue
        names = sorted(set(used.get(_canon_image_id(candidate.path), ())))
        if names:
            quoted = ", ".join(f"'{name}'" for name in names)
            noun = "container" if len(names) == 1 else "containers"
            result.kept.append((candidate.path, f"used by {noun} {quoted} now (rule {rule.name})"))
            continue
        created = group[0].created
        if rule.older_than_days is not None:
            if created is None:
                result.kept.append(
                    (candidate.path, f"creation time is unreadable now (rule {rule.name})")
                )
                continue
            aged = _aged_days(now, created)
            assert cutoff is not None
            if not created < cutoff:
                result.kept.append(
                    (
                        candidate.path,
                        f"built {aged}d ago, floor is {rule.older_than_days}d "
                        f"now (rule {rule.name})",
                    )
                )
                continue
        try:
            remove_image(candidate.path)
        except Exception as err:  # noqa: BLE001 - one failure must not stop the rest
            result.kept.append((candidate.path, str(err) or "removal failed"))
        else:
            result.removed.append(candidate.path)
    return result
