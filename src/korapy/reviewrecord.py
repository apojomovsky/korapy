"""Review records: proof that a separate reviewer looked at a change.

The review gate says a change is reviewed before it lands. A ``## Review``
paragraph is free text anyone can type, so it proves nothing. The record
makes the review a machine fact instead of a promise:

* A review runs as its own process, against a diff, and writes a record
  under the ticket's session dir (``<sessions>/<repo>-<n>/reviews/``).
* The record names the reviewer (its agent id, its own session), the
  commit it read and its verdict. It is written once and never edited in
  place: a re-review after a fix writes a new record against the new
  commit.
* Takeoff and the merge path read the same record, so one proof serves
  both gates.

The record is small and boring on purpose: JSON, one file per reviewed
commit, under the host's session root, written by the reviewer process
itself. It holds no verdict the reviewer did not state.

Records are plain files, not signatures: the reviewer and author ids are
what the processes said they were. Separation is as strong as the
process separation on the host, which is what the review gate asks for.
"""

import hashlib
import json
import os
import tempfile
import time

from korapy import paths, prompts, units

#: Where review records live under a ticket's session dir.
REVIEWS_DIRNAME = "reviews"

#: The reviewer role: only a session the drive launched under this
#: role can back a record. The spelling agrees with `prompts.ROLES`,
#: with the role leaves the drive starts, and with the bundled
#: `/next` UI's `REVIEWER_ROLE` wire spelling; `test_reviewrecord`
#: pins the Python spellings together and `test_web_tickets_view`
#: pins the UI spelling to this constant, so a rename fails there
#: instead of silently unproving every review. `drive` spells the
#: role through this constant, and the same test fails on any
#: inline copy.
REVIEWER_ROLE = "reviewer"


def _pairs(short_to_tracker):
    """`(short, tracker)` pairs for a map or an iterable of pairs. Pure.

    A per-project `{project: {short: tracker}}` map is refused loudly:
    its project names would otherwise read as short names and resolve
    the wrong tracker. Callers holding per-project maps flatten them
    to pairs first (the drive pass does this once per pass).
    """
    if hasattr(short_to_tracker, "items"):
        pairs = list(short_to_tracker.items())
        if any(hasattr(tracker, "items") for _short, tracker in pairs):
            raise ValueError(
                "per-project repo maps cannot resolve here: pass (short, tracker) pairs"
            )
        return pairs
    return [(short, tracker) for short, tracker in (short_to_tracker or ())]


def local_repo(repo, short_to_tracker):
    """The session-dir repo name for a store key or entry name. Pure.

    `short_to_tracker` is the `{short [[repo]] name: tracker repo}`
    map (the drive pass builds it once per pass through its one
    resolver; single-root callers through the shared per-repo map),
    or an iterable of `(short, tracker)` pairs when two projects name
    the same short for different tracker repos: pairs keep both
    trackers, which a map keyed by the short name cannot. A per-project
    `{project: {short: tracker}}` map is refused with ValueError: pass
    pairs instead.
    Records live beside the ticket's session dir, which is named for
    the short entry name, while the store and the loop key tickets by
    the tracker repo: this is the one place that spelling is decided,
    so writers and every reader agree on the directory.

    A known short name reads as itself; a known tracker repo reads as
    its short name (the first entry wins when two shorts feed one
    tracker repo). Any other plain name keeps itself, so records
    written under a short name no project registers anymore still
    read. Anything else (a tracker repo no entry feeds, a blank)
    raises ValueError naming the key: the caller reports it, never an
    empty result from a swallowed lookup.
    """
    pairs = _pairs(short_to_tracker)
    key = str(repo or "")
    if any(short == key for short, _tracker in pairs):
        return key
    for short, tracker in pairs:
        if tracker == key:
            return short
    if paths.plain_repo_name(key):
        return key
    raise ValueError(f"unknown repository {key!r}: no [[repo]] entry feeds it")


def store_reader(short_to_tracker, sessions_root=None):
    """A `review_records_for` read over store keys: `(repo, number) -> record`.

    Translates the store's tracker repo through :func:`local_repo`
    before reading the ticket's latest record, so the loop finds the
    record the reviewer wrote under the short name. `sessions_root`
    pins the session tree (tests); None reads the host default. An
    unresolvable key raises ValueError naming it, for the caller to
    report loudly; a per-project map is refused the same way `local_repo`
    refuses it: pass `(short, tracker)` pairs.
    """

    def read(repo, number):
        return latest_record(local_repo(repo, short_to_tracker), number, sessions_root)

    return read


#: The verdicts a reviewer may state.
VERDICTS = ("approve", "approve-with-findings", "block")

#: The record file name prefix.
RECORD_PREFIX = "review-"

_HEX = frozenset("0123456789abcdef")


def reviews_dir(repo, number, sessions_root=None):
    """The reviews dir of one ticket."""
    return os.path.join(paths.ticket_session_dir(repo, number, root=sessions_root), REVIEWS_DIRNAME)


def commit_id(commit):
    """A short, stable id for a commit: its first 12 hex digits."""
    if isinstance(commit, dict):
        commit = commit.get("sha") or commit.get("id") or ""
    commit = str(commit or "").strip().lower()
    if not commit:
        return ""
    if len(commit) >= 12 and set(commit) <= _HEX:
        return commit[:12]
    return hashlib.sha256(commit.encode("utf-8")).hexdigest()[:12]


def record_path(repo, number, commit, sessions_root=None):
    """The record file for one commit of one ticket."""
    name = f"{RECORD_PREFIX}{commit_id(commit)}.json"
    return os.path.join(reviews_dir(repo, number, sessions_root), name)


def _full(commit):
    """The lowercase commit text a record stores and compares against."""
    if isinstance(commit, dict):
        commit = commit.get("sha") or commit.get("id") or ""
    return str(commit or "").strip().lower()


def write_record(
    repo,
    number,
    commit,
    reviewer,
    verdict,
    author,
    findings=None,
    question="",
    session="",
    sessions_root=None,
    now=None,
):
    """Write one review record; returns the path. Raises ValueError.

    ``reviewer`` is the reviewing agent's id, ``author`` the agent that
    wrote the change: both are required, and a record naming the author
    as its own reviewer is refused. ``verdict`` is one of
    :data:`VERDICTS`, ``findings`` the findings it stated (each a dict
    with at least a severity).

    A commit is reviewed once. The file is created exclusively, so the
    first record wins even when two reviewers race: a later write is a
    no-op when it repeats the same reviewer and verdict (a retried
    reviewer loses nothing), and refused otherwise. One exception: a
    record the drive started overrules an unproven file for the same
    commit. A forged record would otherwise wedge the slot: the drive
    reader drops it as unproven while the exclusive create refuses
    the real reviewer's record, forcing a fresh commit per forgery.
    A proven record always stands, so only an unproven file is ever
    replaced, and only by a record with a proving leaf behind it.
    """
    verdict = str(verdict or "").strip().lower()
    if verdict not in VERDICTS:
        raise ValueError(f"review verdict must be one of {VERDICTS}, got {verdict!r}")
    reviewer = str(reviewer or "").strip()
    if not reviewer:
        raise ValueError("a review record needs the reviewer's agent id")
    author = str(author or "").strip()
    if not author:
        raise ValueError("a review record needs the change's author, to refuse a self-review")
    if is_self_review({"reviewer": reviewer, "author": author}):
        raise ValueError(f"{repo} {number}: the author ({author}) cannot be its own reviewer")
    if not commit_id(commit):
        raise ValueError("a review record needs the reviewed commit")
    path = record_path(repo, number, commit, sessions_root)
    payload = {
        "repo": repo,
        "number": int(number),
        "commit": _full(commit),
        "reviewer": reviewer,
        "author": author,
        "verdict": verdict,
        "findings": list(findings or []),
        "question": str(question or ""),
        "session": str(session or ""),
        "at": float(now if now is not None else time.time()),
    }
    paths.ensure_dir(os.path.dirname(path))
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".review.", suffix=".tmp")
    try:
        with paths.open_fd(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        # link() fails when the name exists: a create-exclusive publish
        # of a file that is already complete.
        os.link(tmp, path)
    except FileExistsError:
        existing = _load(path) or {}
        if (
            proving_leaf(existing, repo, number, sessions_root) is None
            and proving_leaf(payload, repo, number, sessions_root) is not None
        ):
            os.replace(tmp, path)
            return path
        if existing.get("reviewer") == reviewer and existing.get("verdict") == verdict:
            return path
        raise ValueError(
            f"{repo} {number} commit {commit_id(commit)} was already reviewed "
            f"({existing.get('verdict')!r} by {existing.get('reviewer')!r}); "
            "a new review needs a new commit"
        ) from None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return path


def _load(path):
    """The record at ``path`` when it is a valid one, else None."""
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("verdict") not in VERDICTS:
        return None
    if not payload.get("reviewer"):
        return None
    return payload


def read_record(repo, number, commit, sessions_root=None):
    """The record for exactly this commit, or None.

    File names carry a 12-digit prefix; the stored commit must also be
    the one asked for, so two commits sharing a prefix never share a
    record.
    """
    payload = _load(record_path(repo, number, commit, sessions_root))
    if payload is None or payload.get("commit") != _full(commit):
        return None
    return payload


def is_self_review(record) -> bool:
    """Whether a record names its own author as the reviewer. Pure.

    The one definition of a self-review, read by both the writer
    (`write_record` refuses to write one) and every gate (`approves`
    never honors one). Blank ids read as no self-review here: the
    writer refuses blanks first, and `approves` refuses them too.
    """
    if not isinstance(record, dict):
        return False
    reviewer = str(record.get("reviewer") or "").strip()
    author = str(record.get("author") or "").strip()
    return bool(reviewer) and reviewer == author


def _under(candidate, leaf):
    """Whether `candidate` is the leaf dir or lies under it. Pure.

    Only an absolute path can sit under a leaf: a blank or relative
    session never proves anything. Symlinks resolve on both sides so
    a symlinked sessions root still matches the leaf it holds.
    """
    if not isinstance(candidate, str) or not os.path.isabs(candidate):
        return False
    try:
        leaf_real = os.path.realpath(leaf)
        return os.path.commonpath([os.path.realpath(candidate), leaf_real]) == leaf_real
    except (OSError, ValueError):
        return False


def proving_leaf(record, repo, number, sessions_root=None):
    """The drive-started reviewer session backing `record`, or None.

    A record counts only when its `reviewer` names a unit the drive
    started in one of the ticket's reviewer-role sessions (that
    session's `units.log` proves the start, never the record's own
    words) and its `session` lies under that same session's leaf.
    The ticket identity is the caller's `(repo, number)`, never the
    record's free-text fields. Anything else (a blank reviewer or
    session, a reviewer the drive never started for this ticket, a
    session outside every started reviewer leaf, an unreadable
    session tree) reads as no proof: the merge and takeoff gates
    fail the review row instead of merging on it.
    """
    if not isinstance(record, dict):
        return None
    reviewer = str(record.get("reviewer") or "").strip()
    session = str(record.get("session") or "").strip()
    if not reviewer or not session:
        return None
    try:
        leaves = prompts.ticket_sessions(repo, number, root=sessions_root)
    except (paths.PathError, OSError, ValueError):
        return None
    for leaf in leaves:
        if leaf.role != REVIEWER_ROLE:
            continue
        try:
            started = units.started_units(leaf.path)
        except units.UnitsError:
            continue
        if reviewer not in started:
            continue
        if _under(session, leaf.path):
            return leaf.path
    return None


def approves(record):
    """Whether a record lets a change through: approve, with or without findings.

    Only from a reviewer other than the author: a self-review, or a
    record naming no reviewer or author to tell them apart, never
    approves, so no gate can merge on it. The verdict level only:
    the merge and takeoff gates additionally require `proving_leaf`
    to name the drive-started reviewer session behind the record.
    """
    if not isinstance(record, dict):
        return False
    if record.get("verdict") not in ("approve", "approve-with-findings"):
        return False
    reviewer = str(record.get("reviewer") or "").strip()
    author = str(record.get("author") or "").strip()
    if not reviewer or not author:
        return False
    return not is_self_review(record)


#: Finding severities, highest first. The shared vocabulary a fix-round
#: threshold is graded against; reviewers record one per finding and the
#: loop opens a fix round only for findings at or above its threshold.
SEVERITIES = ("high", "normal", "low")

#: The finding verdict naming work the worker cannot do: a measurement
#: to confirm later, an action only the maintainer can take. The
#: reviewer records it on the finding (`verdict` key); the loop files
#: such findings as follow-ups instead of sending the ticket back.
UNFIXABLE = "unfixable"


def is_unfixable(entry) -> bool:
    """Whether a finding is marked as work the worker cannot do. Pure.

    Only an explicit `unfixable` verdict reads as unfixable: anything
    else (a missing, blank or unknown verdict, a bare string finding)
    reads as fixable, so the loop never silently files a finding it
    cannot grade.
    """
    if not isinstance(entry, dict):
        return False
    return str(entry.get("verdict") or "").strip().lower() == UNFIXABLE


def fixable_findings(findings) -> list:
    """The findings the worker can fix, in order. Pure.

    Every finding without the `unfixable` verdict, including bare
    string findings that carry no verdict at all.
    """
    return [entry for entry in findings or () if not is_unfixable(entry)]


def unfixable_findings(findings) -> list:
    """The findings the worker cannot fix, in order. Pure.

    The follow-up set: the loop files these instead of sending the
    ticket back.
    """
    return [entry for entry in findings or () if is_unfixable(entry)]


def _finding_key(entry):
    """One finding's normalized identity for repeat comparison. Pure.

    Dicts key on their lowercased severity plus their stripped
    location and text; anything else keys on its stripped text, so a
    bare string finding still compares.
    """
    if isinstance(entry, dict):
        severity = entry.get("severity")
        severity = str(severity).strip().lower() if isinstance(severity, str) else ""
        location = entry.get("location")
        location = str(location).strip() if isinstance(location, str) else ""
        text = entry.get("text")
        text = str(text).strip() if isinstance(text, str) else ""
        return (severity, location, text)
    return ("", "", str(entry).strip())


def same_fixable_findings(previous, current) -> bool:
    """Whether two finding lists ask the worker for the same fix. Pure.

    Compares the sorted normalized keys of the fixable findings on
    both sides, so a reorder or a newly filed unfixable finding reads
    as the same ask while any changed, added or dropped fixable
    finding reads as a new one. Needs a fixable ask on both sides:
    two empty asks read as no repeat, never a match.
    """
    before = sorted(_finding_key(entry) for entry in fixable_findings(previous))
    after = sorted(_finding_key(entry) for entry in fixable_findings(current))
    return bool(after) and before == after


#: The default fix-round threshold: findings at or above `normal` open a
#: fix round, so approving reviews with only lows are merge-ready. One
#: constant on purpose: the settings default, the gate default and the
#: grading defaults below all read it, and an agreement test pins them.
DEFAULT_FIX_THRESHOLD = "normal"


def severity_rank(severity) -> int:
    """One severity's rank, higher first. Pure.

    Known severities rank over `SEVERITIES` in order; anything else
    (including a blank) ranks above `high`: the loop never silently
    merges a finding it cannot grade, so an ungraded finding always
    opens a fix round.
    """
    name = str(severity or "").strip().lower()
    if name in SEVERITIES:
        return len(SEVERITIES) - SEVERITIES.index(name)
    return len(SEVERITIES) + 1


def check_threshold(value) -> str:
    """One configured fix-round threshold, normalized. For the settings layer.

    Takes the stripped lowercase name; anything outside `SEVERITIES`
    raises ValueError. The settings layer reports the failure naming
    the file and key, so the check only states the rule.
    """
    name = str(value).strip().lower() if isinstance(value, str) else ""
    if name not in SEVERITIES:
        raise ValueError(f"must be one of {SEVERITIES}, not {value!r}")
    return name


def meets_threshold(findings, threshold=DEFAULT_FIX_THRESHOLD) -> bool:
    """Whether any fixable finding reaches `threshold`. Pure.

    An unknown threshold raises ValueError; an unknown severity reads
    as above every threshold, so ungraded findings always meet it. A
    finding with the `unfixable` verdict never meets any threshold:
    the loop files it as a follow-up instead of sending the ticket
    back. No findings never meet any threshold.
    """
    want = check_threshold(threshold)
    bar = severity_rank(want)
    for entry in fixable_findings(findings):
        severity = entry.get("severity") if isinstance(entry, dict) else ""
        if severity_rank(severity) >= bar:
            return True
    return False


def fix_wanted(record, threshold=DEFAULT_FIX_THRESHOLD) -> bool:
    """Whether a review record asks for a fix round. Pure.

    No record says nothing, so no fix. Anything that does not approve
    (`block`, a self-review, a record naming no reviewer or author)
    always wants one, even with no findings. An approving verdict
    (`approve` or `approve-with-findings`) wants one only when a
    fixable finding meets the threshold: lows alone are merge-ready
    and stay in the record for the coordinator to file as issues, and
    unfixable-only findings are merge-ready with the unfixable set
    filed as follow-ups instead of a fix round. A block naming no
    fixable finding still wants a fix at this gate; the send-back
    dispatch raises `attention` for that record instead of resuming
    with nothing to say (see `drive.sendback_fix_round`).
    """
    if record is None:
        return False
    if not approves(record):
        return True
    return meets_threshold(record.get("findings") or (), threshold)


def all_records(repo, number, sessions_root=None):
    """The ticket's valid review records, oldest first. Reads only.

    The same scan `latest_record` runs, kept whole: corrupt or
    invalid files are ignored, and records missing their `at` stamp
    sort first. Serve's shipped `rounds` is the length of this list
    (the valid-record count, not the ticket attempt `round`) and the
    tickets section reads the latest fix-wanting verdict from it, so
    one reader serves both instead of rescanning per question.
    """
    directory = reviews_dir(repo, number, sessions_root)
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    found = []
    for name in names:
        if not (name.startswith(RECORD_PREFIX) and name.endswith(".json")):
            continue
        payload = _load(os.path.join(directory, name))
        if payload is None:
            continue
        stamp = payload.get("at")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
            stamp = 0
        found.append((stamp, name, payload))
    found.sort(key=lambda entry: (entry[0], entry[1]))
    return [payload for _, _, payload in found]


def latest_record(repo, number, sessions_root=None):
    """The ticket's newest valid review record, or None. Reads only.

    The last of `all_records`: one scan serves both readers, so the
    two can never disagree on which record is newest. Corrupt or
    invalid files are ignored there.
    """
    records = all_records(repo, number, sessions_root)
    return records[-1] if records else None
