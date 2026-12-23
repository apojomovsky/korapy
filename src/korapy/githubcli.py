"""`korapy github setup`: bootstrap labels, boards and their mapping.

Runs the idempotent ensure operations on every named ``[[repo]]``
entry: the label bootstrap always runs, and the board ensure runs when
the entry's ``tracker.variant`` is ``board`` (or when the operator
passes ``--board`` for a labels entry to pre-provision before a flip).
After a board ensure, the provisioned identifiers are written into the
ops root's ``korapy.toml`` through ``init``'s TOML machinery, the same
way ``init`` writes that file. ``--populate`` adopts the tracker
repo's open issues onto a provisioned board, and ``--plan`` prints
what setup would do and changes nothing.

Exit codes: 0 something was created (or would be, under ``--plan``)
with nothing refused and nothing failed, 1 something was refused or
everything was already kept, 3 any entry unreachable (even when
another entry created something), 4 usage or configuration error.

Besides ``setup``, the group holds five verbs for coordinator scripts and
ship pipelines, each a thin CLI over one interface method, paced on the
shared bucket with the reset-wait retry: ``pr-state`` reads one pull
request, ``pr-merge`` merges one under the per-repo merger lock,
``issue-labels`` reads or writes one item's labels, ``comment`` lists one
item's comments live then posts, and ``rate-limit`` reads the quota. The
verbs take plain ``owner/name`` spellings and build no provider URLs: only
the adapters do. Exits follow the public table: 0 done (including ``already posted``),
1 the provider answered but refused (or the thing is missing), 2 the
merger lock is held, 3 the provider is unreachable, 4 usage.
"""

import argparse
import datetime
import functools
import json
import os
import sys

from korapy import forge as forge_iface
from korapy import init, merge, settings, syncli
from korapy import tracker as iface
from korapy.github import readcache

OK, NOTHING, RACE, UNREACHABLE, USAGE = 0, 1, 2, 3, 4


def _err(text, err):
    print(text, file=err)


def _setup_err(text, err):
    print(f"korapy github setup: {text}", file=err)


def _read_text(path):
    """The file's text, or None when it cannot be read."""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return None


def setup_root(
    root,
    names,
    *,
    entry_factory,
    tracker_factory,
    provisioner_factory,
    out,
    err,
    board=False,
    populate=False,
    plan=False,
    areas=(),
    pools=(),
    board_owner=None,
    board_title=None,
    cache=None,
) -> int:
    """Ensure labels, boards and their mapping on every named repo entry.

    ``entry_factory`` maps an entry name to its plain-data
    ``SetupEntry``, ``tracker_factory`` maps the entry to its label-half
    tracker, and ``provisioner_factory`` builds the board provisioner;
    all seams injected. Every named entry is attempted, in entry order,
    and a per-entry failure of any kind is recorded while the loop
    continues with the next entry. A labels entry without ``board``
    runs its label half only, byte-identical to the label bootstrap.
    """
    try:
        wanted = settings.repo_names(root)
    except settings.SettingsError as problem:
        _setup_err(str(problem), err)
        return USAGE
    if not wanted:
        _setup_err(f"{root}: no [[repo]] entries to set up", err)
        return USAGE
    unknown = [name for name in names if name not in wanted]
    if unknown:
        _setup_err(f"unknown repo {unknown[0]!r} (not a [[repo]] entry in {root})", err)
        return USAGE
    made = 0
    failed = 0
    refused = 0
    usage = 0
    for name in names or wanted:
        try:
            resolved = entry_factory(name)
        except ValueError as problem:
            _setup_err(f"[[repo]] {name}: {problem}", err)
            usage += 1
            continue
        outcome = _setup_entry(
            root,
            resolved,
            tracker_factory=tracker_factory,
            provisioner_factory=provisioner_factory,
            out=out,
            err=err,
            board=board,
            populate=populate,
            plan=plan,
            areas=areas,
            pools=pools,
            board_owner=board_owner,
            board_title=board_title,
            cache=cache,
        )
        made += outcome[0]
        failed += outcome[1]
        refused += outcome[2]
        usage += outcome[3]
    if usage:
        return USAGE
    if failed:
        return UNREACHABLE
    if refused:
        return NOTHING
    if made:
        return OK
    return NOTHING


def _setup_entry(
    root,
    resolved,
    *,
    tracker_factory,
    provisioner_factory,
    out,
    err,
    board,
    populate,
    plan,
    areas,
    pools,
    board_owner,
    board_title,
    cache=None,
):
    """One entry's labels, board, mapping and populate. Returns ``(made, failed, refused, usage)``."""
    try:
        repo_tracker = tracker_factory(resolved)
    except ValueError as problem:
        _setup_err(f"[[repo]] {resolved.name}: {problem}", err)
        return (0, 0, 0, 1)
    made, failed, refused, usage = _setup_labels(
        resolved, repo_tracker, out, err, plan=plan, cache=cache
    )
    if failed or usage:
        return (made, failed, refused, usage)
    if resolved.variant == "board" or board:
        return _setup_board(
            root,
            resolved,
            provisioner_factory,
            out,
            err,
            plan=plan,
            populate=populate,
            areas=areas,
            pools=pools,
            board_owner=board_owner,
            board_title=board_title,
            carried=(made, failed, refused, usage),
        )
    if not populate:
        return (made, failed, refused, usage)
    provisioner = _board_provisioner(resolved, provisioner_factory, err)
    if provisioner is None:
        return (made, failed, refused, usage + 1)
    return _setup_populate(
        resolved,
        provisioner,
        None,
        out,
        err,
        plan=plan,
        board_ran=False,
        carried=(made, failed, refused, usage),
    )


def _setup_labels(resolved, repo_tracker, out, err, *, plan, cache=None):
    """One entry's label half: ensure, or list what is missing under ``--plan``.

    The hold entry is ensured under the entry's resolved
    `board.hold_label`, never a fixed literal.
    """
    repo = resolved.tracker_repo
    hold_label = resolved.hold_label
    try:
        if plan:
            missing = repo_tracker.missing_labels(repo, hold_label=hold_label)
            for name in missing:
                out.write(f"would create label {name} on {repo}\n")
            return (len(missing), 0, 0, 0)
        report = repo_tracker.ensure_labels(repo, hold_label=hold_label)
    except ValueError as problem:
        _setup_err(f"[[repo]] {resolved.name}: {problem}", err)
        return (0, 0, 0, 1)
    except iface.TrackerRejected as problem:
        _setup_err(f"{repo}: {problem}", err)
        return (0, 0, 1, 0)
    except iface.TrackerError as problem:
        _setup_err(f"{repo}: {problem}", err)
        return (0, 1, 0, 0)
    if cache is not None:
        cache.invalidate_repo_labels(repo)
    out.write(iface.render_ensure(repo, report))
    return (len(report.created), 0, len(report.refused), 0)


def _board_provisioner(resolved, provisioner_factory, err):
    """The entry's provisioner, or None with the usage error printed."""
    try:
        provisioner = provisioner_factory()
    except ValueError as problem:
        _setup_err(f"[[repo]] {resolved.name}: {problem}", err)
        return None
    ensure = getattr(provisioner, "ensure_board", None)
    if not callable(ensure):
        _setup_err(
            f"[[repo]] {resolved.name}: this tracker does not provision boards",
            err,
        )
        return None
    return provisioner


def _setup_board(
    root,
    resolved,
    provisioner_factory,
    out,
    err,
    *,
    plan,
    populate,
    areas,
    pools,
    board_owner,
    board_title,
    carried,
):
    """One entry's board half: ensure (or preview), mapping write, populate."""
    made, failed, refused, usage = carried
    provisioner = _board_provisioner(resolved, provisioner_factory, err)
    if provisioner is None:
        return (made, failed, refused, usage + 1)
    try:
        spec = iface.effective_spec(
            variant=resolved.variant,
            board=resolved.board,
            repo=resolved.tracker_repo,
            title=board_title,
            owner=board_owner,
            areas=areas,
            pools=pools,
        )
    except ValueError as problem:
        _setup_err(f"[[repo]] {resolved.name}: {problem}", err)
        return (made, failed, refused, usage + 1)
    try:
        if plan:
            preview = getattr(provisioner, "dry_run", None)
            if not callable(preview):
                _setup_err(
                    f"[[repo]] {resolved.name}: this tracker does not preview boards",
                    err,
                )
                return (made, failed, refused, usage + 1)
            provision = preview(spec)
        else:
            provision = provisioner.ensure_board(spec)
    except ValueError as problem:
        _setup_err(f"[[repo]] {resolved.name}: {problem}", err)
        return (made, failed, refused, usage + 1)
    except iface.TrackerError as problem:
        _setup_err(f"{resolved.tracker_repo}: {problem}", err)
        return (made, failed + 1, refused, usage)
    if plan:
        for name in provision.created:
            out.write(f"would create {name} on {resolved.tracker_repo}\n")
        made += len(provision.created)
    else:
        out.write(iface.render_provision(resolved.tracker_repo, provision))
        made += len(provision.created)
    refused += len(provision.refused)
    wrote = _setup_mapping(root, resolved, spec, provision, out, err, plan=plan)
    if wrote is None:
        return (made, failed, refused, usage + 1)
    made += 1 if wrote else 0
    _next_step(resolved, out)
    if not populate:
        return (made, failed, refused, usage)
    return _setup_populate(
        resolved,
        provisioner,
        provision,
        out,
        err,
        plan=plan,
        board_ran=True,
        carried=(made, failed, refused, usage),
    )


def _setup_mapping(root, resolved, spec, provision, out, err, *, plan):
    """Write the provisioned mapping into the ops root's file: True/False, None on refusal.

    Under ``--plan`` the write is shown as the diff and no file byte
    changes. A provision with no address yet (a bootstrap plan against
    a board that does not exist) notes the deferred table instead: its
    number is unknowable until the board exists.
    """
    toml_target = settings.project_path(root)
    if plan and provision.number is None and not provision.project_id:
        out.write(f"would write the [repo.board] table for {resolved.name} once the board exists\n")
        return False
    try:
        new_text, noop = init.board_table_change(toml_target, resolved.name, spec, provision)
    except init.InitError as problem:
        _setup_err(str(problem), err)
        return None
    if plan:
        if not noop:
            current = _read_text(toml_target)
            out.write(init.plan_diff(current, new_text, os.path.basename(toml_target)))
            return True
        return False
    if noop:
        return False
    try:
        with open(toml_target, "w", encoding="utf-8") as handle:
            handle.write(new_text)
    except OSError as problem:
        _setup_err(f"{toml_target}: cannot write the board table: {problem}", err)
        return None
    out.write(f"wrote [repo.board] for {resolved.name}\n")
    return True


def _next_step(resolved, out):
    """The operator's next step after one entry's board half converged."""
    if resolved.variant == "board":
        out.write("next: korapy doctor\n")
    else:
        out.write(
            "next: drain the outbox, backfill the board fields from the labels,"
            ' set tracker.variant = "board", resync, then korapy doctor\n'
        )


def _setup_populate(resolved, provisioner, provision, out, err, *, plan, board_ran, carried):
    """Adopt the entry's open issues onto its board. Returns the running totals.

    Uses the fresh provision's node id when the board half ran, else
    the table's node id; a table carrying only the per-owner number
    cannot populate without an ensure, and neither can a table-less
    labels entry without ``--board``.
    """
    made, failed, refused, usage = carried
    project_id = None
    if board_ran:
        project_id = provision.project_id if provision is not None else None
    elif resolved.board is not None:
        project_id = getattr(resolved.board, "project_id", None)
    if not project_id:
        if plan:
            out.write(f"would populate {resolved.tracker_repo} once the board exists\n")
            return (made, failed, refused, usage)
        _setup_err(
            f"[[repo]] {resolved.name}: cannot populate {resolved.tracker_repo}"
            " with no board node id: pass --board to ensure the board first",
            err,
        )
        return (made, failed, refused, usage + 1)
    populate_call = getattr(provisioner, "populate" if not plan else "preview_populate", None)
    if not callable(populate_call):
        _setup_err(
            f"[[repo]] {resolved.name}: this tracker does not populate boards",
            err,
        )
        return (made, failed, refused, usage + 1)
    try:
        report = populate_call(project_id, resolved.tracker_repo)
    except ValueError as problem:
        _setup_err(f"[[repo]] {resolved.name}: {problem}", err)
        return (made, failed, refused, usage + 1)
    except iface.TrackerError as problem:
        _setup_err(f"{resolved.tracker_repo}: {problem}", err)
        return (made, failed + 1, refused, usage)
    if plan:
        for name in report.added:
            out.write(f"would add {name} to the board\n")
        made += len(report.added)
    else:
        out.write(iface.render_populate(resolved.tracker_repo, report))
        made += len(report.added)
    refused += len(report.refused)
    return (made, failed, refused, usage)


def _repo_ok(repo, verb, err) -> bool:
    """Whether ``repo`` is an ``owner/name`` spelling, else the usage error.

    The shape is the adapter's fact, reached through the production-wiring
    module, so the verbs never import the adapter to check it.
    """
    from korapy import trackers

    if trackers.github_forge.is_repo_name(repo):
        return True
    _err(f"{verb}: needs REPO as owner/name, got {repo!r}", err)
    return False


def _iso(epoch) -> str:
    """One reset epoch as UTC ``2026-01-02T03:04:05Z``, else ``"unknown"``.

    A reset outside the clock range reads as unknown instead of raising
    out of the verb.
    """
    try:
        moment = datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "unknown"
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


#: The pull request fields a cache entry carries: the full ``--json``
#: document, so a hit prints byte-identical output to a live read.
_PR_FIELDS = (
    "repo",
    "number",
    "state",
    "base_ref",
    "base_sha",
    "head_ref",
    "head_sha",
    "author",
    "from_fork",
    "labels",
    "checks_state",
    "merge_sha",
    "checks_pending",
    "body",
    "opened_at",
    "merge_state",
)


def _pr_to_payload(pr) -> dict:
    """One pull request as a JSON-ready cache payload."""
    data = {name: getattr(pr, name) for name in _PR_FIELDS}
    data["labels"] = list(data["labels"])
    return data


def _pr_from_payload(repo, number, payload):
    """A cached payload back as a pull request, or None (read live).

    Anything short of the full shape is a miss, never a guess: the
    caller then reads live and overwrites the entry. Case variants of
    one repository share the entry, and the request keeps the provider's
    own spelling, as a live read does.
    """
    from korapy import paths

    if not isinstance(payload, dict):
        return None
    if not set(_PR_FIELDS) <= set(payload):
        return None
    try:
        labels = payload["labels"]
        merge_sha = payload["merge_sha"]
        checks_pending = payload["checks_pending"]
        body = payload["body"]
        opened_at = payload["opened_at"]
        merge_state = payload["merge_state"]
        if (
            isinstance(payload["number"], bool)
            or payload["number"] != number
            or not isinstance(payload["repo"], str)
            or paths.fold_repo(payload["repo"]) != paths.fold_repo(repo)
        ):
            return None
        if not isinstance(labels, list) or any(not isinstance(name, str) for name in labels):
            return None
        if merge_sha is not None and not isinstance(merge_sha, str):
            return None
        if isinstance(checks_pending, bool) or not isinstance(checks_pending, int):
            return None
        if isinstance(opened_at, bool) or not isinstance(opened_at, (int, float)):
            return None
        if not isinstance(body, str):
            return None
        if not isinstance(merge_state, str):
            return None
        if not all(
            isinstance(payload[name], str)
            for name in (
                "base_sha",
                "head_sha",
                "checks_state",
                "base_ref",
                "head_ref",
                "author",
            )
        ):
            return None
        if payload["state"] not in (forge_iface.OPEN, forge_iface.MERGED, forge_iface.CLOSED):
            return None
        if not isinstance(payload["from_fork"], bool):
            return None
        pr = forge_iface.PullRequest(
            repo=payload["repo"],
            number=payload["number"],
            state=payload["state"],
            base_ref=payload["base_ref"],
            base_sha=payload["base_sha"],
            head_ref=payload["head_ref"],
            head_sha=payload["head_sha"],
            author=payload["author"],
            from_fork=payload["from_fork"],
            labels=tuple(labels),
            checks_state=payload["checks_state"],
            merge_sha=merge_sha,
            checks_pending=checks_pending,
            body=body,
            opened_at=opened_at,
            merge_state=merge_state,
        )
    except (KeyError, TypeError):
        return None
    # Every field above is validated at the payload boundary (where the
    # values are still untyped), so the built request is trusted here.
    return pr


def _render_pr(pr, out, *, json_mode) -> None:
    """One pull request as the verb prints it: state, or the full document."""
    if json_mode:
        out.write(
            json.dumps(
                {
                    "repo": pr.repo,
                    "number": pr.number,
                    "state": pr.state,
                    "base_ref": pr.base_ref,
                    "base_sha": pr.base_sha,
                    "head_ref": pr.head_ref,
                    "head_sha": pr.head_sha,
                    "author": pr.author,
                    "from_fork": pr.from_fork,
                    "labels": list(pr.labels),
                    "checks_state": pr.checks_state,
                    "merge_sha": pr.merge_sha,
                },
                sort_keys=True,
            )
            + "\n"
        )
    else:
        out.write(f"{pr.state}\n")


def _production_cache():
    """The host-shared read cache for the verbs.

    Built on the one ``paths`` resolver with the hashed ``gh`` token as
    the login memo's tenant key. A cache fault never fails the verb:
    entries fail open while the verbs below fail closed.
    """
    from korapy import paths

    return readcache.ReadCache(
        paths.github_cache_dir(), token_hash=readcache.production_token_hash()
    )


def pr_state(repo, number, *, forge, out, err, json_mode=False, cache=None) -> int:
    """One pull request's state: 0 with the state, 1 when it is missing.

    A missing PR is exit 1, never 3: the provider answered. Anything else
    unusable is 3, a bad repo spelling is 4. Costs one REST read, or
    nothing on a cache hit within the PR TTL.
    """
    from korapy import trackers

    if not _repo_ok(repo, "pr-state", err):
        return USAGE
    if cache is not None:
        try:
            login = cache.cached_login(forge.current_user)
        except (forge_iface.ForgeError, ValueError) as exc:
            _err(f"pr-state: forge unreachable: {exc}", err)
            return UNREACHABLE
        pr = _pr_from_payload(repo, number, cache.get_pr(login, repo, number))
        if pr is None:
            try:
                pr = forge.pull_request(repo, number)
            except forge_iface.ForgeError as exc:
                if trackers.github_forge.is_not_found(exc):
                    _err(f"pr-state: no such PR: {repo}#{number}", err)
                    return NOTHING
                _err(f"pr-state: forge unreachable: {exc}", err)
                return UNREACHABLE
            cache.put_pr(login, repo, number, _pr_to_payload(pr))
        _render_pr(pr, out, json_mode=json_mode)
        return OK
    try:
        pr = forge.pull_request(repo, number)
    except forge_iface.ForgeError as exc:
        if trackers.github_forge.is_not_found(exc):
            _err(f"pr-state: no such PR: {repo}#{number}", err)
            return NOTHING
        _err(f"pr-state: forge unreachable: {exc}", err)
        return UNREACHABLE
    _render_pr(pr, out, json_mode=json_mode)
    return OK


def pr_merge(repo, number, *, head, method, forge, locker, out, err, cache=None) -> int:
    """Merge one pull request pinned to ``head`` under the merger lock.

    ``locker`` is a required seam (no default to a real lock): production
    passes ``merge.locked``, the same per-repo lock ``korapy merge`` takes,
    so two ships racing one PR resolve to 0 plus 2, never a double merge.
    0 merged, printing the SHA; 1 refused or missing; 2 the lock is held; 3
    unreachable; 4 a bad repo, head, method, or lock. The merge runs under
    the lock, and the adapter's own merge-if-not-merged check converges a
    retried merge, so the verb reads nothing itself. Costs what the adapter
    costs: 3 calls for squash (pre-read, PUT, verify read), 4 for a merge
    commit (plus the parents read); 1 for squash and 2 for a merge commit
    when merge-if-not-merged short-circuits on the pre-read.
    """
    from korapy import trackers

    if not _repo_ok(repo, "pr-merge", err):
        return USAGE
    head = str(head or "").strip()
    if not merge.FULL_SHA.fullmatch(head):
        _err(f"pr-merge: needs --head as a full commit SHA, got {head!r}", err)
        return USAGE
    head = head.lower()
    if method not in merge.METHODS:
        _err(
            f"pr-merge: needs --method in {list(merge.METHODS)}, got {method!r}",
            err,
        )
        return USAGE
    try:
        with locker(repo):
            try:
                sha = forge.merge(repo, number, head_sha=head, method=method)
            except forge_iface.ForgeRefused as exc:
                _err(f"pr-merge refused: {exc}", err)
                return NOTHING
            except forge_iface.ForgeError as exc:
                if trackers.github_forge.is_not_found(exc):
                    _err(f"pr-merge: no such PR: {repo}#{number}", err)
                    return NOTHING
                _err(f"pr-merge: forge unreachable: {exc}", err)
                return UNREACHABLE
    except merge.MergeBusy as exc:
        _err(f"pr-merge: {exc}", err)
        return RACE
    except merge.MergeError as exc:
        _err(f"pr-merge: {exc}", err)
        return USAGE
    out.write(f"merged {sha}\n")
    if cache is not None:
        cache.invalidate_pr(repo, number)
    return OK


def issue_labels(
    repo, number, *, add=None, remove=None, tracker, out, err, cache=None, current_user=None
) -> int:
    """One item's labels: list them, or add or remove one loop-owned label.

    With neither flag the verb lists one label per line. 0 done; 1 the
    tracker rejected or refused; 3 unreachable; 4 a bad repo, both flags
    at once, or a label outside the loop-owned set. Costs one REST read
    for a listing (or nothing on a cache hit within the labels TTL), one
    write for an add or remove, plus invalidation with no call.
    """
    if not _repo_ok(repo, "issue-labels", err):
        return USAGE
    if add is not None and remove is not None:
        _err("issue-labels: pass --add or --remove, not both", err)
        return USAGE
    if add is None and remove is None and cache is not None and current_user is not None:
        return _issue_labels_cached(
            repo,
            number,
            tracker=tracker,
            cache=cache,
            current_user=current_user,
            out=out,
            err=err,
        )
    if add is None and remove is None:
        try:
            found = tracker.item(repo, number)
        except iface.TrackerRejected as exc:
            _err(f"issue-labels: {exc}", err)
            return NOTHING
        except iface.TrackerError as exc:
            _err(f"issue-labels: tracker unreachable: {exc}", err)
            return UNREACHABLE
        for name in found.labels:
            out.write(f"{name}\n")
        return OK
    label = add if add is not None else remove
    write = tracker.add_label if add is not None else tracker.remove_label
    action, glue = ("added", "to") if add is not None else ("removed", "from")
    try:
        write(repo, number, label)
    except ValueError as exc:
        _err(f"issue-labels: {exc}", err)
        return USAGE
    except iface.TrackerRejected as exc:
        _err(f"issue-labels: {exc}", err)
        return NOTHING
    except iface.TrackerError as exc:
        _err(f"issue-labels: tracker unreachable: {exc}", err)
        return UNREACHABLE
    out.write(f"{action} {label} {glue} {repo}#{number}\n")
    if cache is not None:
        cache.invalidate_labels(repo, number)
    return OK


def _issue_labels_cached(repo, number, *, tracker, cache, current_user, out, err) -> int:
    """One item's labels from the cache, falling back to a live read.

    A hit lists with no call; a miss lists live and stores the names.
    Comments are never cached, so the comment verb invalidates nothing.
    """
    try:
        login = cache.cached_login(current_user)
    except (forge_iface.ForgeError, ValueError) as exc:
        _err(f"issue-labels: forge unreachable: {exc}", err)
        return UNREACHABLE
    names = cache.get_labels(login, repo, number)
    if names is None:
        try:
            found = tracker.item(repo, number)
        except iface.TrackerRejected as exc:
            _err(f"issue-labels: {exc}", err)
            return NOTHING
        except iface.TrackerError as exc:
            _err(f"issue-labels: tracker unreachable: {exc}", err)
            return UNREACHABLE
        names = list(found.labels)
        cache.put_labels(login, repo, number, names)
    for name in names:
        out.write(f"{name}\n")
    return OK


def comment(repo, number, *, body=None, body_file=None, expect=None, tracker, out, err) -> int:
    """Post ``body`` on one item, unless ``expect`` is already posted.

    The verb always lists the item's comments live, then posts, unless an
    ``--expect`` line matches a whole line of a listed comment: then it
    prints ``already posted`` and posts nothing, so a re-run after a
    timeout converges instead of posting twice. A substring of a longer
    line does not match. ``--expect`` holds one line: anything spanning
    lines never matches and is refused. 0 posted or already posted;
    1 refused; 3 unreachable; 4 a bad repo, a bad body, or a blank or
    multi-line ``--expect``.
    Costs the listing (usually one page) plus one post, or the listing
    alone when the expect line hits.
    """
    if not _repo_ok(repo, "comment", err):
        return USAGE
    if (body is None) == (body_file is None):
        _err("comment: pass exactly one of --body or --body-file", err)
        return USAGE
    if body_file is not None:
        try:
            with open(body_file, encoding="utf-8") as handle:
                body = handle.read()
        except (OSError, UnicodeError) as exc:
            _err(f"comment: cannot read --body-file {body_file}: {exc}", err)
            return USAGE
    if not body:
        _err("comment: refusing to post an empty body", err)
        return USAGE
    if expect is not None and not expect.strip():
        _err("comment: --expect names no line when it is blank", err)
        return USAGE
    if expect is not None and expect.splitlines() != [expect]:
        _err("comment: --expect must be one line, got a newline", err)
        return USAGE
    try:
        bodies = tracker.comments(repo, number)
    except iface.TrackerRejected as exc:
        _err(f"comment: {exc}", err)
        return NOTHING
    except iface.TrackerError as exc:
        _err(f"comment: tracker unreachable: {exc}", err)
        return UNREACHABLE
    if expect is not None and any(
        expect == line for existing in bodies for line in existing.splitlines()
    ):
        out.write(f"already posted to {repo}#{number}\n")
        return OK
    try:
        tracker.comment(repo, number, body)
    except iface.TrackerRejected as exc:
        _err(f"comment: {exc}", err)
        return NOTHING
    except iface.TrackerError as exc:
        _err(f"comment: tracker unreachable: {exc}", err)
        return UNREACHABLE
    out.write(f"posted to {repo}#{number}\n")
    return OK


def rate_limit(*, reader, out, err, json_mode=False, cache=None, current_user=None) -> int:
    """The remaining quota and reset per resource: 0 with the reading.

    A resource the provider does not name reads as unknown, never a
    guess. Any failure is 3, never 1: the reading has no refusal. Costs
    one REST read, or nothing on a cache hit within the rate-limit TTL.
    The retry path's own budget read stays live, never cached: a reset
    decision on a stale reading would wait wrong.
    """
    limits = None
    login = None
    if cache is not None and current_user is not None:
        try:
            login = cache.cached_login(current_user)
        except forge_iface.ForgeError as exc:
            _err(f"rate-limit: forge unreachable: {exc}", err)
            return UNREACHABLE
        except ValueError as exc:
            _err(f"rate-limit: unusable login: {exc}", err)
            return USAGE
        limits = cache.get_rate_limit(login)
    if limits is None:
        try:
            limits = reader()
        except Exception as exc:
            _err(f"rate-limit: tracker unreachable: {exc}", err)
            return UNREACHABLE
        if login is not None and cache is not None:
            cache.put_rate_limit(login, limits)
    if json_mode:
        out.write(json.dumps(limits, sort_keys=True) + "\n")
        return OK
    for name in ("core", "graphql"):
        entry = limits.get(name, {}) if isinstance(limits, dict) else {}
        remaining = entry.get("remaining") if isinstance(entry, dict) else None
        reset = entry.get("reset") if isinstance(entry, dict) else None
        if isinstance(remaining, bool) or not isinstance(remaining, int):
            remaining = "unknown"
        if isinstance(reset, bool) or not isinstance(reset, (int, float)):
            when = "unknown"
        else:
            when = _iso(reset)
        out.write(f"{name}: {remaining} remaining, reset {when}\n")
    return OK


def cmd_setup(args: argparse.Namespace) -> int:
    from korapy import trackers

    root = settings.find_root(os.getcwd())
    if root is None:
        _setup_err("no korapy.toml above here", sys.stderr)
        return USAGE
    return setup_root(
        root,
        args.repo,
        entry_factory=functools.partial(trackers.setup_entry, root, git=syncli.git),
        tracker_factory=functools.partial(trackers.setup_tracker, caller="github"),
        provisioner_factory=trackers.production_board_provisioner,
        out=sys.stdout,
        err=sys.stderr,
        board=args.board,
        populate=args.populate,
        plan=args.plan,
        areas=args.area or (),
        pools=args.pool or (),
        board_owner=args.board_owner,
        board_title=args.board_title,
        cache=_production_cache(),
    )


def add_parser(sub) -> None:
    """Register `github` on the top-level subparsers."""
    parser = sub.add_parser("github", help="tracker-side setup for the board repositories")
    verbs = parser.add_subparsers(dest="github_verb", required=True)
    p = verbs.add_parser(
        "setup",
        help=(
            "create the missing board labels on the tracker, provision the board"
            " for board entries, and write the mapping"
        ),
    )
    p.add_argument(
        "repo",
        nargs="*",
        default=[],
        help="the [[repo]] entries to set up (default: every entry)",
    )
    p.add_argument(
        "--board",
        action="store_true",
        help="provision the board too, for a labels entry pre-provisioning before a flip",
    )
    p.add_argument(
        "--populate",
        action="store_true",
        help="add the tracker repo's open issues missing from the board",
    )
    p.add_argument(
        "--plan",
        action="store_true",
        help="print what setup would do and change nothing",
    )
    p.add_argument(
        "--area",
        action="append",
        default=None,
        help="declare an Area option the provision creates the field with (repeatable)",
    )
    p.add_argument(
        "--pool",
        action="append",
        default=None,
        help="declare a Pool option the provision creates the field with (repeatable)",
    )
    p.add_argument(
        "--board-owner",
        default=None,
        help="the board owner login (default: the config's owner, else the tracker repo's)",
    )
    p.add_argument(
        "--board-title",
        default=None,
        help='the board title (default: "<repo> board" from the tracker repo name)',
    )
    p.set_defaults(func=cmd_setup)
    p = verbs.add_parser(
        "pr-state",
        help="print one pull request's state",
    )
    p.add_argument("repo", help="the forge repository as owner/name")
    p.add_argument("number", type=int, help="the pull request number")
    p.add_argument("--json", action="store_true", help="print the pull request as JSON")
    p.set_defaults(func=cmd_pr_state)
    p = verbs.add_parser(
        "pr-merge",
        help="merge one pull request pinned to its head, under the merger lock",
    )
    p.add_argument("repo", help="the forge repository as owner/name")
    p.add_argument("number", type=int, help="the pull request number")
    p.add_argument("--head", default=None, help="the exact head SHA to merge")
    p.add_argument(
        "--method",
        default="squash",
        help="the merge method: squash or merge (default: squash)",
    )
    p.set_defaults(func=cmd_pr_merge)
    p = verbs.add_parser(
        "issue-labels",
        help="list one item's labels, or add or remove one loop-owned label",
    )
    p.add_argument("repo", help="the tracker repository as owner/name")
    p.add_argument("number", type=int, help="the item number")
    p.add_argument("--add", default=None, metavar="LABEL", help="add one loop-owned label")
    p.add_argument("--remove", default=None, metavar="LABEL", help="remove one loop-owned label")
    p.set_defaults(func=cmd_issue_labels)
    p = verbs.add_parser(
        "comment",
        help="post a comment on one item unless the expect line is posted",
    )
    p.add_argument("repo", help="the tracker repository as owner/name")
    p.add_argument("number", type=int, help="the item number")
    p.add_argument("--body", default=None, help="the comment body")
    p.add_argument("--body-file", default=None, metavar="FILE", help="read the body from a file")
    p.add_argument(
        "--expect",
        default=None,
        metavar="LINE",
        help="skip the post when a listed comment already holds this line",
    )
    p.set_defaults(func=cmd_comment)
    p = verbs.add_parser(
        "rate-limit",
        help="print the remaining quota and reset per resource",
    )
    p.add_argument("--json", action="store_true", help="print the reading as JSON")
    p.set_defaults(func=cmd_rate_limit)


def cmd_pr_state(args: argparse.Namespace) -> int:
    from korapy import trackers

    return pr_state(
        args.repo,
        args.number,
        forge=trackers.production_forge(),
        out=sys.stdout,
        err=sys.stderr,
        json_mode=args.json,
        cache=_production_cache(),
    )


def cmd_pr_merge(args: argparse.Namespace) -> int:
    from korapy import trackers

    return pr_merge(
        args.repo,
        args.number,
        head=args.head,
        method=args.method,
        forge=trackers.production_forge(),
        locker=merge.locked,
        out=sys.stdout,
        err=sys.stderr,
        cache=_production_cache(),
    )


def cmd_issue_labels(args: argparse.Namespace) -> int:
    from korapy import trackers

    return issue_labels(
        args.repo,
        args.number,
        add=args.add,
        remove=args.remove,
        tracker=trackers.production_tracker(),
        out=sys.stdout,
        err=sys.stderr,
        cache=_production_cache(),
        current_user=trackers.production_forge().current_user,
    )


def cmd_comment(args: argparse.Namespace) -> int:
    from korapy import trackers

    return comment(
        args.repo,
        args.number,
        body=args.body,
        body_file=args.body_file,
        expect=args.expect,
        tracker=trackers.production_tracker(),
        out=sys.stdout,
        err=sys.stderr,
    )


def cmd_rate_limit(args: argparse.Namespace) -> int:
    from korapy import trackers

    return rate_limit(
        reader=trackers.production_rate_limit,
        out=sys.stdout,
        err=sys.stderr,
        json_mode=args.json,
        cache=_production_cache(),
        current_user=trackers.production_forge().current_user,
    )
