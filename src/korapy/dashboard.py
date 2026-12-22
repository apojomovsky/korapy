"""Dashboard data panels (ticket 651): pure builders over plain data.

One reader per fact: every number the new panels show traces to one of
these helpers, and every helper reads its source as `unknown` when the
source is missing. No subprocess, no network, no file reads here; the
snapshot layer owns collecting, this module owns deriving.
"""

import math as _math
import re as _re
import time as _time

from korapy import reviewrecord, starve

#: Derived agent states, most urgent first. The order is the panel's
#: sort: blocked work beats questions, questions beat stalls, and
#: finished history sorts last.
DERIVED = (
    "blocked",
    "asking",
    "stalled",
    "testing",
    "building",
    "working",
    "idle",
    "review",
    "finished",
    "failed",
    "timed-out",
)

URGENCY = {name: rank for rank, name in enumerate(DERIVED)}

#: Quota error text shown on screen, trimmed to this many characters.
ERROR_TRIM = 120

#: Note-signal words, matched as whole words: substrings misclassify
#: notes like "task sync running" (which holds "ask") or "latest
#: deploy" (which holds "test"). `\w*` keeps inflections ("tests",
#: "asking", "building") matching while their carriers do not.
_SIGNAL = {
    name: _re.compile(r"\b" + name + r"\w*\b")
    for name in ("blocked", "waiting", "ask", "question", "test", "build", "review")
}


def _has(signal, text):
    """Whether the whole-word `signal` appears in `text`."""
    return _SIGNAL[signal].search(text) is not None


#: Fallback seconds between drive passes (the shipped
#: `korapy-drive.timer` gap): the plan band counts down
#: `pass_gap_s` from the drive section when it carries the resolved
#: `drive.period`, and this when it does not.
PLAN_PASS_S = 300


def _idle_s(entry, now):
    """Seconds since `last_seen` (else `started_at`), or `"unknown"`.

    A present but unreadable `last_seen` reads `unknown`: falling back
    to `started_at` would hide the broken stamp behind an older truth.
    """
    if not isinstance(entry, dict):
        return "unknown"
    last = entry.get("last_seen")
    if last is not None:
        if isinstance(last, bool) or not isinstance(last, (int, float)):
            return "unknown"
        try:
            return max(0, int(now - float(last)))
        except (TypeError, ValueError, OverflowError):
            return "unknown"
    start = entry.get("started_at")
    if isinstance(start, bool) or not isinstance(start, (int, float)):
        return "unknown"
    try:
        return max(0, int(now - float(start)))
    except (TypeError, ValueError, OverflowError):
        return "unknown"


#: How long an agent's heartbeat note stays fresh: a note written
#: within this many seconds of `now` names the ticket's standing, so
#: it wins over the derived sentence and the busy command. Older
#: notes read with their age beside the derived sentence, never
#: silently dropped. The ticket fixes the default at 20 minutes.
NOTE_FRESH_S = 1200

#: The longest doing line the panel sends: the note's first line,
#: trimmed, keeps this bound, like the stale-note prefix and its
#: beside sentence together.
DOING_MAX = 160


def _usable_number(value):
    """Whether `value` is a real number a bound or an age can read.

    Infinities and NaN read unusable, like bools and non-numbers: an
    infinite age is no proof of busyness and an infinite freshness
    bound would keep every note fresh.
    """
    return isinstance(value, (int, float)) and not isinstance(value, bool) and _math.isfinite(value)


def needsyou_format_span(seconds):
    """`seconds` as a short duration, or None when unreadable (pure).

    One reader beside `needsyou.format_span`: the stale-note prefix
    needs the unknown case told apart from a real span, so an
    unreadable age reads None instead of the word `unknown`.
    """
    from korapy import needsyou

    span = needsyou.format_span(seconds)
    return span if span != "unknown" else None


def _classify_command(name):
    """One busy command line's kind, or None (pure).

    `docker`, `checks` (a CI watch through `gh pr checks`), `make`,
    or `other`: only the kind decides the doing phrase, so no raw
    argv, path or option flag ever reaches a screen. Anything but a
    non-blank string reads None, never a guess.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    tokens = name.split()
    lowered = [token.lower() for token in tokens]
    basenames = [token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower() for token in tokens]
    if "docker" in basenames:
        return "docker"
    if "checks" in lowered and ("gh" in lowered or "pr" in lowered):
        return "checks"
    if "make" in basenames:
        return "make"
    return "other"


#: `make` flags that swallow the next argument (a directory, a
#: file, a job count): the phrase never names that argument, only a
#: real target. A bare number never reads as a target either, so
#: `make -j 4 check` reads `check`, never `4`.
_MAKE_SKIP_NEXT = frozenset({"-C", "-f", "-j", "-l", "-O", "-W"})

#: `make` long options that swallow the next argument, mirroring
#: `_MAKE_SKIP_NEXT`: only these skip, so argument-less flags like
#: `--silent` never consume the target. A bare `--output-sync`,
#: `--jobs` or `--load-average` takes no value, so the next token
#: still skips and a real target degrades to `running make`: the
#: skip set favors hiding an option value over naming a target,
#: matching the short flags (`-j`, `-O`).
_MAKE_SKIP_NEXT_LONG = frozenset(
    {
        "--directory",
        "--file",
        "--makefile",
        "--jobs",
        "--load-average",
        "--max-load",
        "--output-sync",
        "--include-dir",
        "--jobserver-auth",
        "--jobserver-fds",
        "--what-if",
        "--new-file",
        "--assume-new",
        "--old-file",
        "--assume-old",
        "--eval",
    }
)


def _make_target(tokens):
    """The `make` target a humanized phrase names, or None (pure).

    The search starts after the `make` token itself, so `sh -c make
    check` and `sudo make check` read `check` like a direct run.
    The first argument past it that is neither an option flag, a
    swallowed option value, a variable assignment nor a bare number,
    by basename, so `make -C subdir check` reads `check` and a bare
    `make` reads no target. Never a flag, never a path.
    """
    start = 0
    for index, token in enumerate(tokens):
        if token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower() == "make":
            start = index
            break
    skip_next = False
    for token in tokens[start + 1 :]:
        if skip_next:
            skip_next = False
            continue
        if token in _MAKE_SKIP_NEXT:
            skip_next = True
            continue
        if token in _MAKE_SKIP_NEXT_LONG:
            skip_next = True
            continue
        if token.startswith("-") or "=" in token or token.isdigit():
            continue
        base = token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        if base:
            return base
    return None


def human_command(command):
    """The busy command as a plain phrase, or None (pure).

    `command` is `registry.busy_command`'s fact; anything else shaped
    reads as no command, never a guess. A container run reads
    `container build or test`, a CI watch reads `waiting for CI
    checks`, a make run names its target (`running make check`), and
    anything else reads `running a command`, each with the command's
    age. An unreadable age reads no command: busyness needs proof.
    """
    if not isinstance(command, dict):
        return None
    name = command.get("name")
    age = command.get("age_s")
    kind = _classify_command(name)
    # `age < 0` alone misses `-0.0` (which equals `0`): the copysign
    # read catches that last sub-second skew shape, while `+0.0`
    # still reads as a just-started command.
    if (
        kind is None
        or not _usable_number(age)
        or age < 0
        or (age == 0 and _math.copysign(1.0, age) < 0)
    ):
        return None
    assert isinstance(name, str)
    span = needsyou_format_span(age)
    if span is None:
        return None
    if kind == "docker":
        return f"container build or test, {span}"
    if kind == "checks":
        return f"waiting for CI checks, {span}"
    if kind == "make":
        target = _make_target(name.split())
        if target is None:
            return f"running make, {span}"
        return f"running make {target}, {span}"
    return f"running a command, {span}"


def _usable_pull(value):
    """A pull-request number, or None when it names no pull."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _usable_round(value):
    """A pipeline round number, or None when it names no round."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


#: Short waiting kinds the loop records in a ticket's wait reason:
#: the refusal vocabulary from its single home (`starve`), read here
#: so the agent table and the Doing line name the same kinds the loop
#: records.
_WAIT_KINDS = starve.REFUSED_KINDS

#: Waiting kinds rendered verbatim in the agent table and the Doing
#: line. `slot` (an unrecognized refusal shape) is absent on purpose,
#: like `starve`'s waiting causes and notes: it reads the generic
#: `waiting for a free slot` instead of `waiting for a slot (slot)`.
_DISPLAY_KINDS = tuple(kind for kind in _WAIT_KINDS if kind != "slot")


def _waiting_sentence(wait) -> str:
    """The waiting stage words for a queued ticket's wait reason. Pure.

    A backoff wait already names its kind (`waiting for a slot
    (share)`); it renders verbatim so the agent table and the Doing
    line show why the ticket waits instead of a failure. An
    unrecognized refusal shape (`slot`) and any other wait read
    `waiting for a free slot`, as before.
    """
    if isinstance(wait, str):
        lowered = wait.lower()
        for kind in _DISPLAY_KINDS:
            if f"waiting for a slot ({kind})" in lowered:
                return f"waiting for a slot ({kind})"
    return "waiting for a free slot"


def describe_ticket(ticket, *, reviewer_live=False, ci=None):
    """One sentence on where the ticket stands, or None (pure).

    `ticket` is the snapshot ticket row (`stage`, `round`, `pull`,
    `wait`); anything unreadable reads None, never a guess. `ci`
    names the pull's check state (`running` while its checks watch
    runs, `red` on recorded failures, `green` or anything else for no
    clause). A merged pull reads `PR N merged`; an open one reads
    `PR N open` with its CI clause, its stage and its round (`CI red
    on PR N` leads when the checks failed). A watched ticket with no
    recorded pull reads its CI clause beside its stage. A queued
    ticket the loop waits on reads `waiting for a free slot`, or
    `waiting for a slot (kind)` when its wait names a known refusal
    kind (share, cap, load, pause, disk, slot); the fallback kind
    `slot` reads the generic `waiting for a free slot`, like any other
    wait;
    an in review ticket with a live reviewer reads `reviewer running`
    beside the pull, or `in review, reviewer running` with none.
    Every shape keeps the pull number early; the sentence reads at
    most 40 characters, dropping the stage word first when a long
    stage would overflow it, so the number survives the doing
    column uncut.
    """
    if not isinstance(ticket, dict):
        return None
    stage = ticket.get("stage")
    pull = _usable_pull(ticket.get("pull"))
    rnd = _usable_round(ticket.get("round"))
    if stage == "merged":
        return f"PR {pull} merged" if pull is not None else "merged"
    parts = []
    if pull is not None:
        if ci == "red":
            parts.append(f"CI red on PR {pull}")
        else:
            parts.append(f"PR {pull} open")
    if ci == "running":
        parts.append("CI running")
    elif ci == "red" and pull is None:
        parts.append("CI red")
    stage_part = None
    if stage == "in review" and reviewer_live:
        stage_part = "reviewer running" if pull is not None else "in review, reviewer running"
    elif ci != "running" or pull is None:
        if stage == "queued" and ticket.get("wait"):
            stage_part = _waiting_sentence(ticket.get("wait"))
        elif isinstance(stage, str) and stage:
            stage_part = stage
    if stage_part is not None:
        parts.append(stage_part)
    if rnd is not None:
        parts.append(f"round {rnd}")
    sentence = ", ".join(parts) or None
    if sentence is not None and len(sentence) > 40 and stage_part is not None:
        parts.remove(stage_part)
        sentence = ", ".join(parts) or None
    return sentence


def agent_state(
    entry,
    state,
    now,
    command=None,
    *,
    ticket=None,
    reviewer_live=False,
    ci=None,
    note_fresh_s=NOTE_FRESH_S,
    unpushed=None,
):
    """One agent's derived panel fact: `{derived, idle_s, doing, doing_source}` (pure).

    `state` is the registry status (`live`, `stale`, `finished`).
    Finished rows read their outcome (`failed` stays `failed`,
    `timed-out` stays `timed-out`, anything else reads `finished`).
    Stale rows read `stalled`: only a live unit is ever busy, so a
    command fact never overrides it. Live rows read
    their note's first signal word (blocked, asking, testing, building,
    review), else `working` while recently seen and `idle` when the
    note is empty and the row is old. `doing` names the ticket's
    standing in preference order: the agent's note while fresh (a
    heartbeat within `note_fresh_s`, default `NOTE_FRESH_S`), the
    derived sentence (`describe_ticket` over the snapshot ticket row,
    the live reviewer and the CI state), then the humanized busy
    command (`human_command`, never raw argv), else `"unknown"`. A
    stale note reads with its age (`note 2 h old: ...`, or `note age
    unknown: ...` when its age is unreadable) beside the sentence or
    the humanized command, never silently dropped. A checks-watching
    command reads as running CI beside an open pull unless `ci` says
    otherwise. Only live rows read the ticket or the command; stale
    and finished rows keep the note or `"unknown"`, as before.
    `unpushed` is the worktree's unpushed commit count: a live or
    finished row with a positive count reads `N local commits
    unpushed` instead of every tier above, so the count the loop
    noticed stays visible on the Doing line.
    `doing_source` names the tier the `doing` line leads with
    (`note`, `ticket`, `command`, `unpushed`, `unknown`). `idle_s` is seconds
    since `last_seen`, or `"unknown"` when unreadable.
    """
    note = entry.get("note") if isinstance(entry, dict) else None
    text = note if isinstance(note, str) else ""
    lowered = text.lower()
    idle = _idle_s(entry if isinstance(entry, dict) else {}, now)
    if state == "finished":
        outcome = entry.get("outcome") if isinstance(entry, dict) else None
        if outcome == "failed":
            derived = "failed"
        elif outcome == "timed-out":
            derived = "timed-out"
        else:
            derived = "finished"
    elif state == "stale":
        derived = "stalled"
    elif _has("blocked", lowered) or _has("waiting", lowered):
        derived = "blocked"
    elif "?" in text or _has("ask", lowered) or _has("question", lowered):
        derived = "asking"
    elif _has("test", lowered):
        derived = "testing"
    elif _has("build", lowered):
        derived = "building"
    elif _has("review", lowered):
        derived = "review"
    elif isinstance(entry, dict) and entry.get("role") == reviewrecord.REVIEWER_ROLE:
        derived = "review"
    elif not text.strip() and (idle == "unknown" or idle >= 300):
        derived = "idle"
    else:
        derived = "working"
    first = text.strip().splitlines()[0].strip() if text.strip() else ""
    doing = "unknown"
    source = "unknown"
    ahead = (
        unpushed
        if isinstance(unpushed, int) and not isinstance(unpushed, bool) and unpushed > 0
        else 0
    )
    if ahead and state in ("live", "finished"):
        noun = "commit" if ahead == 1 else "commits"
        doing = f"{ahead} local {noun} unpushed"
        source = "unpushed"
    elif state == "live":
        bound = note_fresh_s if _usable_number(note_fresh_s) and note_fresh_s > 0 else NOTE_FRESH_S
        if isinstance(command, dict):
            name = command.get("name")
        else:
            name = None
        if ci in ("running", "red", "green"):
            effective_ci = ci
        elif _classify_command(name) == "checks":
            effective_ci = "running"
        else:
            effective_ci = None
        sentence = describe_ticket(ticket, reviewer_live=bool(reviewer_live), ci=effective_ci)
        human = human_command(command)
        if first and idle != "unknown" and idle <= bound:
            doing = first[:DOING_MAX]
            source = "note"
        elif first:
            age = needsyou_format_span(idle)
            base = f"note {age} old: {first[:120]}" if age else f"note age unknown: {first[:120]}"
            beside = sentence or human
            doing = f"{base}; {beside}" if beside else base
            doing = doing[:DOING_MAX]
            source = "note"
        elif sentence is not None:
            doing = sentence
            source = "ticket"
        elif human is not None:
            doing = human
            source = "command"
        if derived == "idle" and (sentence is not None or human is not None):
            derived = "working"
    else:
        doing = first[:DOING_MAX] if first else "unknown"
        source = "note" if first else "unknown"
    return {"derived": derived, "idle_s": idle, "doing": doing, "doing_source": source}


#: Status words, one per agent row, decided here for every client.
#: The web words table (`web/next/words.js`, `AGENT_STATUSES`) labels
#: exactly these words: a new word fails the web suite until the table
#: learns its meaning, like the stages and the needs-you kinds.
STATUSES = ("running", "quiet", "lost", "failed", "ended")


def _finite_number(value):
    """Whether `value` is a finite int or float (bools are never numbers)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return _math.isfinite(value)


def _transcript_fresh(transcript_age_s, quiet_after_s):
    """Whether a transcript event is newer than the quiet bound (pure)."""
    return (
        _finite_number(transcript_age_s)
        and _finite_number(quiet_after_s)
        and 0 <= transcript_age_s < quiet_after_s
    )


def agent_status(row, quiet_after_s, unit_live=None, transcript_age_s=None):
    """One agent's status word from its snapshot row (pure).

    The one classifier every client reads: the web pane, Home and
    Tickets views render the row's `status` verbatim, and the TUI reads
    the same word. Finished rows read their outcome (`failed` stays
    `failed`, like `timed-out`, anything else reads `ended`). A stale
    row with a live unit and a transcript event newer than the quiet
    bound reads `running`: the heartbeat stopped but the session keeps
    writing, so the fleet shows it working instead of warning it quiet.
    A stale row with a live unit and no recent transcript event reads
    `quiet`: the agent runs without a fresh heartbeat and without fresh
    output. A stale row without a live unit reads `lost`: the unit
    reading never proved it live (a proven-dead unit drops out as
    `gone` before it lists). A live row carrying the snapshot's
    command reads `running` past the quiet bound, as does a live row
    with a fresh transcript event: the agent is silent because the work
    holds it, not because it went quiet. A silent row past the bound
    reads `quiet`, everything else reads `running`. Anything but a row
    reads `unknown`, never a guess; an unusable bound reads as no
    bound, so the row reads `running` instead of `quiet`, except a
    stale row with a live unit stays `quiet` without a fresh transcript.
    `unit_live` is the snapshot's unit reading for the row (True only
    when the manager lists the unit live); None reads as unproven,
    never as live. `transcript_age_s` is seconds since the newest
    transcript or command event for the row (None when unknown).
    """
    word = "unknown"
    if isinstance(row, dict):
        state = row.get("state")
        if state == "finished":
            word = "failed" if row.get("derived") in ("failed", "timed-out") else "ended"
        elif state == "stale":
            # `False` is defensive: the collector drops proven-dead
            # entries as `gone` before they reach this classifier.
            if unit_live is not True:
                word = "lost"
            elif _transcript_fresh(transcript_age_s, quiet_after_s):
                word = "running"
            else:
                word = "quiet"
        elif state == "live" and isinstance(row.get("command"), str) and row.get("command") != "":
            word = "running"
        elif _transcript_fresh(transcript_age_s, quiet_after_s):
            word = "running"
        elif (
            _finite_number(row.get("idle_s"))
            and _finite_number(quiet_after_s)
            and row.get("idle_s") >= quiet_after_s
        ):
            word = "quiet"
        else:
            word = "running"
    return word if word in STATUSES else "unknown"


def sort_key(row):
    """Urgency first, then project, ticket and id (pure)."""
    derived = row.get("derived") if isinstance(row, dict) else None
    rank = URGENCY.get(derived, len(URGENCY))
    project = row.get("project") or "" if isinstance(row, dict) else ""
    repo = row.get("repo") or "" if isinstance(row, dict) else ""
    number = row.get("number") if isinstance(row, dict) else None
    ident = row.get("id") or "" if isinstance(row, dict) else ""
    return (rank, project, repo, number is None, number or 0, ident)


#: The longest screen-safe activity phrase an agent row carries: a tool
#: plus a file name always fits a narrow terminal column.
ACTIVITY_MAX = 40

#: Words that name a credential and swallow the next token too: the
#: value after `Authorization:` or `Bearer` never reaches a screen.
_SECRET_WORDS = frozenset({"authorization", "bearer", "token", "password", "secret"})

#: `key=value` fragments that mark a credential (`?token=`, an
#: `api-key=` header value, a bare `KEY=` assignment, a pasted secret
#: assignment): the whole token is dropped, wherever it hides,
#: including inside a URL. The bare `key` needs a non-word boundary
#: before it, so `monkey=` stays a word while `KEY=` never reaches
#: a screen.
_SECRET_KV = _re.compile(
    r"(?i)(token|secret|passwd|password|api[_-]?key|auth[_-]?token|(?<![\w-])key)\s*="
)

#: A Windows drive path (`C:\...`, `C:/...`): an absolute path that
#: never reaches a screen, like any POSIX one.
_WINDOWS_PATH = _re.compile(r"^[A-Za-z]:[\\/]")

#: A long opaque blob: 32 or more base64-ish characters holding both
#: letters and digits, the shape of a pasted credential, never of a
#: tool or file name. Shorter hex (a commit SHA suffix) survives:
#: capping at 32 keeps the check from eating file stems while
#: dropping a 40-character deploy key whole, wherever it hides. A
#: letters-only token still reads like a word and survives,
#: truncated to `ACTIVITY_MAX`: the screen favors keeping SHAs over
#: dropping them, and the digit mix is what marks a blob a secret.
_BLOB_CHARS = _re.compile(r"[A-Za-z0-9+/=_-]+\Z")

#: Provider-issued tokens too short for the blob floor: the short
#: `gh` family and the long `github_pat_` form, dropped whole
#: wherever they hide. Spelled as a class plus a prefix, never as a
#: token: no staged line may carry anything token-shaped, even fake.
_GH_TOKEN = _re.compile(r"github_pat_[A-Za-z0-9]+|gh[phousr]_[A-Za-z0-9]+")
_BLOB_MIN = 32


def _is_blob(word):
    """Whether `word` looks like a pasted credential (pure)."""
    if len(word) < _BLOB_MIN or _BLOB_CHARS.match(word) is None:
        return False
    return any(char.isdigit() for char in word) and any(char.isalpha() for char in word)


def _is_home_dir(word):
    """Whether `word` is a home directory itself, not a file under one (pure).

    The basename of a home directory is a user name, so it is dropped
    whole; anything deeper keeps its basename, which names no one.
    The `home`/`Users` segment matches case-insensitively, so a
    non-canonical spelling still reads as a home directory and its
    user name never survives as a basename.
    """
    if word in ("~",):
        return True
    if word.startswith("~") and "/" not in word and "\\" not in word:
        return True
    segments = [seg for seg in _re.split(r"[\\/]", word) if seg]
    if len(segments) == 2 and segments[0].lower() in ("home", "users"):
        return True
    if len(segments) == 3 and not segments[0] and segments[1].lower() in ("home", "users"):
        return True
    if len(segments) == 3 and _WINDOWS_PATH.match(word) and segments[1].lower() == "users":
        return True
    return False


def _screen_token(word):
    """One doing token made screen-safe, or None to drop it (pure).

    Path tokens keep only their basename (never an absolute path, never
    a home directory); credential tokens (a secret word, a `key=value`
    fragment, a credentialed URL, a long blob) are dropped whole.
    """
    if _SECRET_KV.search(word):
        return None
    if _GH_TOKEN.search(word):
        return None
    if "://" in word and "@" in word:
        return None
    if _is_blob(word):
        return None
    if "/" in word or "\\" in word or word.startswith("~") or _WINDOWS_PATH.match(word):
        if _is_home_dir(word):
            return None
        segments = [seg for seg in _re.split(r"[\\/]", word) if seg]
        if not segments:
            return None
        base = segments[-1].split("?")[0].split("#")[0].split("::")[0]
        if _SECRET_KV.search(base) or _is_blob(base):
            return None
        return base or None
    return word


def activity(doing):
    """One short screen-safe phrase for a `doing` line (pure).

    The tool or verb plus a basename, at most `ACTIVITY_MAX`
    characters, never an absolute path, never a home directory, never
    an argument that looks like a token or a URL with credentials. A
    missing or empty line reads `unknown`, like the panel it derives
    from; a line whose every token is dropped reads `unknown` too,
    never a guess.
    """
    if not isinstance(doing, str):
        return "unknown"
    lines = doing.strip().splitlines()
    text = lines[0].strip() if lines else ""
    if not text:
        return "unknown"
    kept = []
    swallow = False
    for raw in text.split():
        word = raw.strip("\"'`()[],;:")
        if not word:
            continue
        if word.lower() in _SECRET_WORDS:
            swallow = True
            continue
        if swallow:
            swallow = False
            continue
        safe = _screen_token(word)
        if safe:
            kept.append(safe)
    phrase = ""
    for word in kept:
        if not phrase:
            phrase = word[:ACTIVITY_MAX]
            continue
        if len(phrase) + 1 + len(word) > ACTIVITY_MAX:
            break
        phrase += " " + word
    return phrase if phrase else "unknown"


#: Ended runs of history the long-runner verdict trusts for one project
#: and role: below this the role's runs across all projects decide.
LONG_RUN_MIN_HISTORY = 10

#: The verdict only ever looks this far back per group: old regimes
#: never judge today's run.
LONG_RUN_HISTORY = 50

#: The floor under every typical time: half an hour, so a fast role's
#: first slow run never reads long on noise.
LONG_RUN_FLOOR_S = 30 * 60


def _percentile_ninetieth(sorted_values):
    """The 90th percentile by nearest rank (pure, non-empty input)."""
    rank = _math.ceil(0.9 * len(sorted_values)) - 1
    return sorted_values[max(0, min(rank, len(sorted_values) - 1))]


def long_running(running_s, own, wide, max_time_s):
    """`(typical_s, long)`: whether this run has run unusually long (pure).

    `running_s` is how long the agent has run; `own` holds the ended
    durations of the same project and role, `wide` the role's across
    all projects (both oldest first, over-long lists read last-first).
    With at least `LONG_RUN_MIN_HISTORY` own runs the verdict trusts
    them, else the wide ones; the typical time is the largest of twice
    the median, the 90th percentile and `LONG_RUN_FLOOR_S`, and `long`
    is true when the running time exceeds it. With no runs at all,
    `typical_s` is None and `long` is true only past 80 percent of the
    unit's maximum run time (`max_time_s`), false when that is missing
    or the running time is unreadable.
    """
    own_runs = [run for run in list(own or ())[-LONG_RUN_HISTORY:] if _finite_number(run)]
    wide_runs = [run for run in list(wide or ())[-LONG_RUN_HISTORY:] if _finite_number(run)]
    history = own_runs if len(own_runs) >= LONG_RUN_MIN_HISTORY else wide_runs
    typical_s = None
    if history:
        ordered = sorted(history)
        median = (
            ordered[len(ordered) // 2]
            if len(ordered) % 2
            else (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2
        )
        typical_s = max(2 * median, _percentile_ninetieth(ordered), LONG_RUN_FLOOR_S)
    if not _finite_number(running_s):
        return typical_s, False
    if history:
        assert typical_s is not None  # a non-empty history always sets it
        return typical_s, bool(running_s > typical_s)
    if not _finite_number(max_time_s) or max_time_s < 1:
        return None, False
    return None, bool(running_s > 0.8 * max_time_s)


def agents_summary(rows):
    """`{"by_role", "by_status", "long"}` counts over the present agents (pure).

    Counts every row whose state is not `finished`: the live and stale
    agents both dashboards list, so neither client counts rows itself,
    except the old-schema backstops, which count rows when the snapshot
    carries no tally.
    A missing role or status counts as `unknown`, never dropped: the
    two tallies always sum to the listed rows. `long` counts only the
    running or quiet rows the server marked long, so the header's
    running-long clause never tallies an ended, failed or lost row.
    """
    by_role: dict = {}
    by_status: dict = {}
    long = 0
    for row in rows or ():
        if not isinstance(row, dict) or row.get("state") == "finished":
            continue
        role = row.get("role") or "unknown"
        status = row.get("status") or "unknown"
        by_role[role] = by_role.get(role, 0) + 1
        by_status[status] = by_status.get(status, 0) + 1
        if row.get("long") and status in ("running", "quiet"):
            long += 1
    return {"by_role": by_role, "by_status": by_status, "long": long}


def quota_honesty(provider):
    """One provider's honest panel fact (pure).

    `source` reads `measured` for fresh windows, `estimate` for stale
    ones (old numbers, labelled as such) and when the panel would
    otherwise show a guess, and `unknown` when there is no reading at
    all: a bare `ok` state with no windows and no `read_at` reads
    `unknown`, never a measured zero. `read_failed` names a recorded
    read failure; `error_trimmed` carries its text trimmed to
    `ERROR_TRIM`, or `"unknown"` when nothing was recorded.
    """
    if not isinstance(provider, dict):
        return {"source": "unknown", "read_failed": False, "error_trimmed": "unknown"}
    windows = provider.get("windows")
    error = provider.get("error")
    read_failed = isinstance(error, str) and bool(error)
    if isinstance(windows, dict) and windows:
        source = "estimate" if provider.get("stale") else "measured"
    elif provider.get("read_at") is not None and provider.get("state") in (
        "ok",
        "low",
        "exhausted",
    ):
        source = "measured"
    elif read_failed or provider.get("read_at") is not None:
        source = "estimate"
    else:
        source = "unknown"
    if read_failed:
        error_trimmed = error[:ERROR_TRIM]
    elif error is None:
        error_trimmed = "unknown" if source == "unknown" else "none"
    else:
        error_trimmed = "none"
    return {"source": source, "read_failed": read_failed, "error_trimmed": error_trimmed}


def with_honest_quota(quota_view):
    """`quota_view` with honesty fields merged per provider (pure).

    Each present window carries its provider's `source`, so the panel
    is honest per window; a null window stays null (no reading, never
    a stamped guess).
    """
    if not isinstance(quota_view, dict) or not isinstance(quota_view.get("providers"), dict):
        return quota_view
    providers = {}
    for name, info in quota_view["providers"].items():
        merged = dict(info) if isinstance(info, dict) else {}
        merged.update(quota_honesty(info if isinstance(info, dict) else None))
        windows = merged.get("windows")
        if isinstance(windows, dict):
            stamped = {}
            for window_id, entry in windows.items():
                if isinstance(entry, dict):
                    marked = dict(entry)
                    marked["source"] = merged["source"]
                    stamped[window_id] = marked
                else:
                    stamped[window_id] = entry
            merged["windows"] = stamped
        providers[name] = merged
    out = dict(quota_view)
    out["providers"] = providers
    return out


def _doctor_failing(doctor_view):
    """The failing doctor rows for the attention band (pure).

    Reads through `needsyou.doctor_failing`, the one owner of that
    extraction, so the band and the needs-you list never disagree: a
    failed doctor read is skipped in both, never an item.
    """
    from korapy import needsyou

    return needsyou.doctor_failing(doctor_view)


def held_attention(holds_view, *, now):
    """The held-ticket attention rows from the collected holds inputs (pure).

    One `{"ref", "reason"}` row per open held ticket carrying
    priority `"high"` or above, or idle past the view's
    `hold_max_age_s`, through the one derivation in `hold` (idle
    `tracker_updated_at` stands in for held time: the store records
    no hold start, so the caller keeps the board rank, the priority
    and the timestamp beside the rows the holds section already
    collects). Anything missing or wrong-shaped (no view, no rows, no
    label, no clock) reads `"unknown"`, never a reassuring empty
    list; an unreadable window reads as the default through the one
    normalization in `hold`.
    """
    from korapy import hold

    rows = _holds_rows(holds_view)
    if rows == "unknown" or not isinstance(holds_view, dict):
        return "unknown"
    label = holds_view.get("hold_label")
    if not isinstance(label, str) or isinstance(now, bool) or not isinstance(now, (int, float)):
        return "unknown"
    window = hold.window_or_default(holds_view.get("hold_max_age_s"))
    raw = holds_view.get("rows")
    sources = {}
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, dict):
                sources.setdefault((item.get("repo"), item.get("number")), item)
    enriched = []
    for row in rows:
        source = sources.get((row["repo"], row["number"]))
        if not isinstance(source, dict):
            source = {}
        priority = source.get("priority")
        extra = source.get("extra")
        enriched.append(
            {
                **row,
                "priority": priority if isinstance(priority, str) else "",
                "extra": dict(extra) if isinstance(extra, dict) else {},
                "tracker_updated_at": source.get("tracker_updated_at"),
            }
        )
    return hold.attention(enriched, hold_label=label, max_age_s=window, now=now)


def _ui_reviews(view):
    """The UI-waiting rows for the attention band (pure).

    A list of plain row dicts passes through; anything else (None,
    the `unknown` sentinel, an exception from a torn record, a
    wrong-shaped view) reads `unknown`, never an error, so the
    UI review read never breaks the band. Row shapes are the
    producer's contract (`uireview.waiting_rows`): each row names
    its `ref` and the `head` it waits for.
    """
    if isinstance(view, str) and view == "unknown":
        return "unknown"
    if view is None or isinstance(view, Exception):
        return "unknown"
    if not isinstance(view, (list, tuple)) or any(not isinstance(row, dict) for row in view):
        return "unknown"
    return list(view)


def attention(
    events,
    doctor_view=None,
    held="unknown",
    merge_refusals="unknown",
    ship_gave_up="unknown",
    ui_reviews="unknown",
):
    """The attention band from unresolved event rows (pure).

    `events` is `coordevents.unresolved` rows, None when uncollected,
    or the exception reading them raised. Anything else (a wrong-typed
    source or a row that is not a dict) reads `error`, never `ready`. `needs_decision` carries the
    question rows, `ready_to_merge` the held-merge rows, each with its
    ref and one line of evidence. `research` carries the answered
    research findings, each with its ref and the finding's first line.
    `coordinator_handled` counts the rows
    the coordinator owns (`coordinator-review`). `doctor_failing`
    carries the failing rows of the last recorded doctor run, each
    with its fix text, through the one reader `_doctor_failing`; the
    two sources fail independently, so a missing doctor record reads
    `unknown` beside healthy event rows and the reverse.
    `held_attention` carries the held high-priority and long-held rows
    from the store's labels, derived by `held_attention` from the
    collected holds inputs; `unknown` without a holds reading.
    `merge_refusals` carries the stale merge refusals (one row per
    PR refused longer than `merge.refusal_max_age_s`, each with its
    ref, the refusing row and its age); anything unreadable reads
    `unknown`, never an error, so a torn refusal record never breaks
    the band. `ship_gave_up` carries the gave-up ships (one row per
    ticket branch whose suite failed twice, each with its ticket,
    branch, failed tests, log path, age and retry verdict); anything
    unreadable reads `unknown`, never an error, like the refusals.
    `ui_reviews` carries the tickets waiting on a UI review (one
    row per `tui`-scoped ticket whose latest approving review head
    has no UI approval, each with its ref, the head it waits for
    and its title); anything unreadable reads `unknown`, like the
    refusals.
    """
    failing = _doctor_failing(doctor_view)
    refusals = _merge_refusals(merge_refusals)
    ships = _ship_give_ups(ship_gave_up)
    waiting = _ui_reviews(ui_reviews)
    if events is None:
        return {
            "state": "unknown",
            "needs_decision": "unknown",
            "ready_to_merge": "unknown",
            "research": "unknown",
            "coordinator_handled": "unknown",
            "doctor_failing": failing,
            "held_attention": held,
            "merge_refusals": refusals,
            "ship_gave_up": ships,
            "ui_reviews": waiting,
            "items": "unknown",
        }
    if isinstance(events, Exception):
        return {
            "state": "error",
            "needs_decision": [],
            "ready_to_merge": [],
            "research": [],
            "coordinator_handled": 0,
            "doctor_failing": failing,
            "held_attention": held,
            "merge_refusals": refusals,
            "ship_gave_up": ships,
            "ui_reviews": waiting,
            "items": [],
            "error": str(events) or repr(events),
        }
    if not isinstance(events, (list, tuple)) or any(not isinstance(row, dict) for row in events):
        return {
            "state": "error",
            "needs_decision": [],
            "ready_to_merge": [],
            "research": [],
            "coordinator_handled": 0,
            "doctor_failing": failing,
            "held_attention": held,
            "merge_refusals": refusals,
            "ship_gave_up": ships,
            "ui_reviews": waiting,
            "items": [],
            "error": f"attention events is {type(events).__name__}, want a list of rows",
        }
    needs = []
    merges = []
    findings = []
    handled = 0
    for row in events:
        kind = row.get("kind")
        ref = row.get("ref")
        if kind == "question":
            needs.append(
                {"ref": ref, "question": row.get("question") or row.get("evidence") or "unknown"}
            )
        elif kind == "held-merge":
            merges.append(
                {"ref": ref, "reason": row.get("reason") or row.get("evidence") or "unknown"}
            )
        elif kind == "research":
            findings.append(
                {"ref": ref, "findings": row.get("findings") or row.get("evidence") or "unknown"}
            )
        elif kind == "coordinator-review":
            handled += 1
    return {
        "state": "ready",
        "needs_decision": needs,
        "ready_to_merge": merges,
        "research": findings,
        "coordinator_handled": handled,
        "doctor_failing": failing,
        "held_attention": held,
        "merge_refusals": refusals,
        "ship_gave_up": ships,
        "ui_reviews": waiting,
        "items": list(needs) + list(merges) + list(findings),
    }


def _ship_give_ups(view):
    """The gave-up ship rows for the attention band (pure).

    A list of plain row dicts passes through; anything else (None,
    the `unknown` sentinel, an exception from a torn record, a
    wrong-shaped view) reads `unknown`, never an error, so the
    give-up read never breaks the band.
    """
    if isinstance(view, str) and view == "unknown":
        return "unknown"
    if view is None or isinstance(view, Exception):
        return "unknown"
    if not isinstance(view, (list, tuple)) or any(not isinstance(row, dict) for row in view):
        return "unknown"
    return list(view)


def _merge_refusals(view):
    """The stale merge-refusal rows for the attention band (pure).

    A list of plain row dicts passes through; anything else (None,
    the `unknown` sentinel, an exception from a torn record, a
    wrong-shaped view) reads `unknown`, never an error, so the
    refusal read never breaks the band.
    """
    if isinstance(view, str) and view == "unknown":
        return "unknown"
    if view is None or isinstance(view, Exception):
        return "unknown"
    if not isinstance(view, (list, tuple)) or any(not isinstance(row, dict) for row in view):
        return "unknown"
    return list(view)


def _wait_words(ticket, reason):
    """The journal reason without its `ticket: ` prefix (pure).

    Reads through `needsyou.wait_words`, the one owner of that
    stripping, so the band and the needs-you list never disagree.
    """
    from korapy import needsyou

    return needsyou.wait_words(ticket, reason)


def plan_projection(drive_view, now):
    """The plan band from the drive section (pure).

    `next` names the starts the loop would make next: one row per
    waited ticket while the daily budget holds, each carrying the
    ticket and the reason it waits (the named waits from the last
    pass, else the skip codes, else `slot free`). Identical waits
    collapse into one row with a count and the ticket list (every
    waited ticket, in journal order); free slots collapse into one
    `slot free` row with a count. The remaining count is an int, or
    None when the daily cap is off (then every waited ticket lists,
    with no `slot free` filler); anything else reads `error`, never
    a coerced ready list. With no starts left the list is
    empty, so the panel reads the empty state instead of naming starts
    that can never start. `next_pass_in_s` counts down from the last
    pass end on the timer gap, falling back to the last pass start
    while a pass is still running, and reading unknown while a
    running pass already exceeds the gap. A missing drive section reads
    `unknown`; a broken one reads `error`. A wrong-typed section (or
    wrong-typed counts inside it) reads `error` too, never an empty
    ready list. Neither invents candidates: with no pass data
    the panel says it does not know.
    """
    if drive_view is None:
        return {
            "state": "unknown",
            "next": "unknown",
            "waits": "unknown",
            "next_pass_in_s": "unknown",
            "starts_remaining": "unknown",
        }
    if isinstance(drive_view, Exception) or (
        isinstance(drive_view, dict) and "error" in drive_view
    ):
        detail = drive_view if isinstance(drive_view, Exception) else drive_view.get("error")
        return {
            "state": "error",
            "next": [],
            "waits": [],
            "next_pass_in_s": None,
            "starts_remaining": 0,
            "error": str(detail),
        }

    def _shape_error(what):
        return {
            "state": "error",
            "next": [],
            "waits": [],
            "next_pass_in_s": None,
            "starts_remaining": 0,
            "error": f"drive section {what}, want the drive_status dict",
        }

    if not isinstance(drive_view, dict):
        return _shape_error(f"is {type(drive_view).__name__}")
    raw_remaining = drive_view.get("starts_remaining", 0)
    if raw_remaining is None:
        # No daily cap: every waited ticket may start, with no free-slot
        # filler (free slots are unbounded, so the row would mislead).
        remaining: int | None = None
    else:
        if isinstance(raw_remaining, bool) or not isinstance(raw_remaining, int):
            return _shape_error(f"starts_remaining is {type(raw_remaining).__name__}")
        remaining = max(0, raw_remaining)
    skipped = drive_view.get("skipped_by_reason")
    if skipped is None:
        skipped = {}
    if not isinstance(skipped, dict):
        return _shape_error(f"skipped_by_reason is {type(skipped).__name__}")
    for code, count in skipped.items():
        if isinstance(count, bool) or not isinstance(count, int):
            return _shape_error(f"skipped_by_reason[{code!r}] is {type(count).__name__}")
    raw_waits = drive_view.get("waits")
    if raw_waits is None:
        # Sections that predate named waits: one row per skip code,
        # ticketless, with the recorded count.
        groups = [
            {"ticket": None, "waits": str(code), "count": skipped[code]}
            for code in sorted(skipped, key=str)
            if skipped[code] > 0
        ]
    elif not isinstance(raw_waits, (list, tuple)) or any(
        not isinstance(entry, dict) for entry in raw_waits
    ):
        return _shape_error(f"waits is {type(raw_waits).__name__}")
    else:
        # One row per waited ticket, in journal order; identical waits
        # collapse into the first row with a count and the ticket list,
        # so no capped ticket stays invisible.
        groups = []
        seen: dict[str, dict] = {}
        for entry in raw_waits:
            ticket = entry.get("ticket")
            if not isinstance(ticket, str) or not ticket:
                ticket = "unknown ticket"
            words = _wait_words(ticket, entry.get("reason"))
            if words in seen:
                seen[words]["count"] += 1
                seen[words]["tickets"].append(ticket)
            else:
                row = {"ticket": ticket, "tickets": [ticket], "waits": words, "count": 1}
                seen[words] = row
                groups.append(row)
    waits = sorted({str(row["waits"]) for row in groups})
    groups = groups[:3]
    if remaining is None:
        # No daily cap: every waited ticket may start, with no free-slot
        # filler (free slots are unbounded, so the row would mislead).
        nxt = [dict({"what": "start"}, **row) for row in groups]
    elif not remaining:
        nxt = []
    else:
        nxt = [dict({"what": "start"}, **row) for row in groups]
        target = min(remaining, 3)
        if len(nxt) < target:
            # Free capacity names no ticket: the source does not say
            # which ticket takes a free slot, so the row says so.
            nxt.append(
                {"what": "start", "ticket": None, "waits": "slot free", "count": target - len(nxt)}
            )
    ended = drive_view.get("last_pass_end_at")
    if isinstance(ended, bool) or not isinstance(ended, (int, float)):
        ended = None
    last = drive_view.get("last_pass_at")
    base = ended if ended is not None else last
    raw_gap = drive_view.get("pass_gap_s")
    if (
        isinstance(raw_gap, bool)
        or not isinstance(raw_gap, (int, float))
        or not _math.isfinite(raw_gap)
        or raw_gap < 0
    ):
        # No (or no usable) resolved gap: the section predates the
        # configured `drive.period`, so the band assumes the shipped
        # gap instead of pinning or over-reporting the wait. A zero
        # gap stays usable: a sub-second cadence has an imminent next
        # pass, so the band pins it at 0 instead of the fallback.
        gap = PLAN_PASS_S
    else:
        gap = raw_gap
    if isinstance(base, bool) or not isinstance(base, (int, float)):
        countdown = None
    else:
        try:
            gap_left = base + gap - float(now)
        except (TypeError, ValueError, OverflowError):
            countdown = None
        else:
            # A pass still running past the gap has no knowable next
            # start: the timer waits for this run to end first.
            if ended is None and gap_left < 0:
                countdown = None
            else:
                countdown = max(0, int(gap_left))
    return {
        "state": "ready",
        "next": nxt,
        "waits": waits,
        "next_pass_in_s": countdown,
        "starts_remaining": remaining,
    }


#: The holds loop when the drive section is missing or broken: every
#: field reads unknown, never a guessed unpaused loop.
UNKNOWN_LOOP = {
    "paused": "unknown",
    "frozen": "unknown",
    "reason": "unknown",
    "since": "unknown",
    "pause_kind": "unknown",
}


def _holds_loop(drive_view, holds_view):
    """The holds `loop` row from the drive section (pure).

    `since` is the freeze record's creation time while frozen (the
    pause file the freeze holds as fallback), the pause file's
    modification time while paused, else None. `pause_kind` names the
    standing operator pause file (`"hard"` or `"soft"`, None when
    neither stands), so a hard pause never reads like a soft one.
    Anything but a bool `paused`/`frozen` pair reads the unknown
    loop, never a guess.
    """
    if not isinstance(drive_view, dict) or "error" in drive_view:
        return dict(UNKNOWN_LOOP)
    paused = drive_view.get("paused")
    frozen = drive_view.get("frozen")
    if not isinstance(paused, bool) or not isinstance(frozen, bool):
        return dict(UNKNOWN_LOOP)
    reason = drive_view.get("pause_reason")
    if reason is not None and not isinstance(reason, str):
        return dict(UNKNOWN_LOOP)
    kind = drive_view.get("pause_kind")
    if kind is not None and kind not in ("hard", "soft"):
        return dict(UNKNOWN_LOOP)
    since = None
    if isinstance(holds_view, dict):
        freeze_created = holds_view.get("freeze_created")
        pause_since = holds_view.get("pause_since")
        if frozen and _is_time(freeze_created):
            since = freeze_created
        elif paused and _is_time(pause_since):
            since = pause_since
    return {
        "paused": paused,
        "frozen": frozen,
        "reason": reason,
        "since": since,
        "pause_kind": kind,
    }


def _is_time(value):
    """Whether `value` is epoch seconds (a bool never counts as one)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _holds_rows(holds_view):
    """The collected open board rows, or `"unknown"` when unreadable (pure).

    Malformed rows are skipped, so one bad row never blanks the list.
    """
    if not isinstance(holds_view, dict):
        return "unknown"
    rows = holds_view.get("rows")
    if rows == "unknown":
        return "unknown"
    if not isinstance(rows, (list, tuple)):
        return "unknown"
    kept = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        repo = item.get("repo")
        number = item.get("number")
        labels = item.get("labels")
        agent = item.get("agent", "")
        external = item.get("external", False)
        if (
            not isinstance(repo, str)
            or not repo
            or isinstance(number, bool)
            or not isinstance(number, int)
            or not isinstance(labels, list)
            or not all(isinstance(name, str) for name in labels)
            or not isinstance(agent, str)
            or not isinstance(external, bool)
        ):
            continue
        kept.append(
            {"repo": repo, "number": number, "labels": labels, "agent": agent, "external": external}
        )
    return kept


def holds(drive_view, holds_view=None):
    """The holds section: everything stopped on purpose, and why (pure).

    `drive_view` is the snapshot drive section; `holds_view` is the
    collected holds inputs (`freeze_created`/`pause_since` epoch times,
    the `hold_label`, open board `rows` as plain dicts, and the
    `repo_maps`/`project_prefix` maps), None when uncollected, or
    the exception collecting it raised. No subprocess, no network, no
    file reads here; the snapshot layer owns collecting, this module
    owns deriving.

    `loop` carries the pause/freeze state with its reason and start;
    `tickets` carries one row per open ticket wearing the hold label
    (`ref`, `project` through the one resolver
    `repomaps.tracker_project` over the per-project maps, else null;
    the store records no hold setter, time or note, so `by`, `since`
    and `reason` read null); `area_locks` carries one row per
    claim-held area (`area`, holder `ref`). Only claim-held areas
    list: open-pull holders need a tracker read, so the pass-time
    lock stays wider than this list. Rows no project drives
    contribute no area. A missing source reads `unknown` beside the
    healthy parts, never an error that would degrade the server.
    """
    from korapy import eligibility, hold, repomaps

    loop = _holds_loop(drive_view, holds_view)
    if not isinstance(holds_view, dict):
        return {"loop": loop, "tickets": "unknown", "area_locks": "unknown"}
    rows = _holds_rows(holds_view)
    if rows == "unknown":
        return {"loop": loop, "tickets": "unknown", "area_locks": "unknown"}
    label = holds_view.get("hold_label")
    if not isinstance(label, str):
        return {"loop": loop, "tickets": "unknown", "area_locks": "unknown"}
    maps = holds_view.get("repo_maps")
    prefixes = holds_view.get("project_prefix")
    if not isinstance(prefixes, dict):
        prefixes = {}
    tickets = []
    locks = []
    seen = set()
    for item in rows:
        ref = f"{item['repo']}#{item['number']}"
        project = repomaps.tracker_project(item["repo"], maps)
        if hold.labels_held(item["labels"], label):
            tickets.append(
                {"ref": ref, "project": project, "by": None, "since": None, "reason": None}
            )
        agent = item["agent"]
        if agent and not item["external"] and project is not None:
            prefix = prefixes.get(project)
            if isinstance(prefix, str) and prefix:
                for path in eligibility.area_paths(item["labels"], prefix=prefix):
                    key = (":".join(path), ref)
                    if key not in seen:
                        seen.add(key)
                        locks.append({"area": key[0], "holder": ref})
    tickets.sort(key=lambda ticket: (ticket["project"] or "", ticket["ref"]))
    locks.sort(key=lambda lock: (lock["area"], lock["holder"]))
    return {"loop": loop, "tickets": tickets, "area_locks": locks}


def local_offset_s(now=None):
    """The machine's local UTC offset in seconds (one reader)."""
    moment = _time.time() if now is None else float(now)
    return int(_time.localtime(moment).tm_gmtoff)


def now_iso(now=None):
    """`now` as an ISO timestamp carrying the local offset (one reader)."""
    from datetime import datetime, timezone

    moment = _time.time() if now is None else float(now)
    local = datetime.fromtimestamp(moment).astimezone()
    try:
        reference = datetime.fromtimestamp(moment, tz=timezone.utc).astimezone(local.tzinfo)
        return reference.isoformat()
    except (OverflowError, OSError, ValueError):
        return local.isoformat()
