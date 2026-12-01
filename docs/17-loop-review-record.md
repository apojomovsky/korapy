# 17: reviewers that end with prose and no record

Status: built (option 1: the loop reorders the reviewer prompt checklist-first and resumes a recordless reviewer once). This doc decides how the loop recovers when a
reviewer finishes with a prose verdict and never runs `korapy
review record`.

Conventions: module, function and file names quoted below were
read from the tree at design time (`drive.py`,
`reviewrecord.py`, `reviewcli.py`, `merge.py`, `takeoff.py`,
`launch.py`, `prompts/reviewer.md`, `runtimes/__init__.py`).
Behavior not yet implemented is marked PROPOSED; everything else
describes the tree as it stands.

## 1. The failure

A reviewer runs as its own process and proves its verdict by
writing a record (`reviewrecord.py`: JSON, one file per reviewed
commit, written by the reviewer process itself). Takeoff and the
merge path read the same record, so one proof serves both gates.
A prose verdict in the reviewer's final message proves nothing:
the loop cannot tell it from a missing record.

Observed: a reviewer session ended with `Verdict: approve, no
findings` but never ran `korapy review record` (the session's
`out.log` shows the command only inside the prompt text). The
next loop pass logged `reviewer finished without a review
record, review missing, skipped` (`drive.py`
`log_missing_reviews`), and the merge path reported `no
approving review record` for the head (`merge.py`
`_check_review`). The same shape recurred on two further
tickets. Result: the loop's own review step never produces a
mergeable ticket, so a coordinator has to re-review by hand.

Seen in the same run but out of scope here: `Failed to spawn:
ruff` from the sandbox, so the reviewer's format check could
not run. That is a runtime/sandbox matter, not a record
matter; it should be filed separately, not fixed by this
design.

After the skip the ticket is stuck, not merely delayed: the
gate keeps skipping it as `review-missing` until the worker
produces a new commit, which discards a review that already
happened and spends a full new review to replace it.

## 2. Options

(a) Prompt first. Move the record step to the top of
`prompts/reviewer.md` as a checklist item (record first, then
findings, then summary) instead of last. Nearly free, and it
lowers the incidence: a reviewer that stops early has already
seen the command. But it is still a request to the model, and
the observed failure is exactly a model ignoring the prompt.
It also recovers nothing: already-finished sessions stay
recordless, and the next pass spends a full new review.

(b) Resume once. When the unit ends without a record, the loop
resumes the reviewer session once with the exact record
command and waits; if there is still no record, today's skip
stands. Deterministic recovery at the cost of one cheap
resumed turn instead of one full review. Needs a durable
"already reprompted" mark per reviewer session (loop passes
are stateless across processes), and a pure decision helper
so the gate stays testable.

(c) Parse the prose. Require the reviewer to print a
structured verdict line and have the loop record it. Rejected:
it breaks the one load-bearing property of the record
(`reviewrecord.py`: a paragraph of free text proves nothing).
Prose is forgeable by anything that can write the session log,
parsing is brittle across runtimes (one runtime version at a
time, but prompt dialects still drift), and a loop-written
record destroys the reviewer/author separation the
self-review refusal exists to protect.

(d) PROPOSED, recommended: (a) plus (b). The prompt reorder
is prevention at negligible cost; the single resume is the
backstop that makes the observed failure class self-healing.
Neither changes what a record means or who writes it, so (c)
stays rejected and its reasons stay standing.

## 3. Recommended change (d): what moves

Prompt (`prompts.py`, `prompts/reviewer.md`): the record
command becomes checklist item one, with the same exact
command template, before the findings and summary steps. One
template, one place: the resume message in `drive.py` reuses
`prompts.review_record_command(repo, number, commit, author)`'s
string, never a second copy (AGENTS.md "One fact, one place",
and a test pins the two identical). The builder renders the
verdict alternation from `reviewrecord.VERDICTS`, so the
spelling cannot drift again, and it takes no reviewer id: no
caller knows one at render time. The prompt template carries
the builder's output with placeholders, the resume message
carries it with pinned values, and the fix hint in
`takeoff.py` `_check_review` carries it with
` --reviewer <reviewer-id>` appended for the coordinator
shell. Three separate pins keep them honest: template
against the builder, message against the builder, and hint
against the builder plus the suffix.

Loop (`drive.py`): pure helper
`needs_reprompt(holder, newest, reviews, key, reprompted)`
beside `_review_missing`, sharing its per-ticket inputs plus
the reprompt mark set;
PROPOSED planning step that turns a `review-missing` skip
with no mark into one resume request carrying the exact
command (commit pinned to the ticket branch tip read fresh
from the remote at plan time, the same tip `merge --plan`
compares against `pr.head_sha`; author pinned to the worker
id parsed from the stored reviewer prompt below; verdict left
to the reviewer).
Freshness comes first: the plan reads the tip through the
existing `push.remote_head(cwd, "origin", branch)`, the one
resolver for the remote-tip fact (its injectable `run` seam
keeps tests offline), with `cwd` the launch target's clone
(`tgt.clone` for the ticket's repo entry, the same checkout
the loop launches from), and passes it as a full SHA so
`reviewcli._commit` takes it verbatim. All three tip reads,
the plan-time pin, the pre-resume revalidation and the
post-resume revalidation, go through that same helper;
within `drive.py` the resume path adds no second resolver
for the remote-tip fact (`drive.py` read no remote tip
before this change). `takeoff._check_review` still resolves
the local HEAD through its own `takeoff._git`
(`takeoff.py`), not `mergeup.resolve_commit`: pre-existing,
out of scope here (filed separately as a follow-up cleanup
issue). When the tip
cannot be read, or the tip moved between the pin and the
pre-resume revalidation, no resume is spent, the skip
stands, and the ticket waits for a fresh review of the new
tip, so the one resume never burns on a record that cannot
unblock the gate. A tip that moves after the resume already
ran just proceeds: the mark is spent, and the next pass
orders a fresh review of the new tip in a new reviewer leaf.
The resume goes through the existing `launch.resume` seam
with role reviewer (read-only preserved), so runtimes need no
new interface (`resume_handle` already exists per runtime).

Author: the exact source is the finished reviewer leaf's
stored prompt (`prompt.md`, written by `launch._write_session`
next to the role file; it embeds `reviewer_author_block`
with the pre-takeover worker id from the original review
launch). That leaf survives into the resume pass, while the
same-pass capture (`_capture_finished_holders`) is usually
empty and the `resolve_finished` newest entry is the
reviewer itself, so neither can name the worker; the
`(released or {}).get(key)` rule feeds the original review
launch only, never the resume. Empty or mismatch means no
resume and the skip stands: an unreadable prompt, no worker
id in it, or a parsed id that still names the finished
reviewer itself would record a self-review, which
`write_record` refuses.

Mark: PROPOSED one empty marker file per reprompted reviewer
session inside that session's own leaf,
`os.path.join(paths.role_session_dir(repo, number,
"reviewer", gen), ".reprompted")` with `gen` from
`units.parse_unit(projects.unit_prefix(root, resolved),
<finished unit name>)`, the one resolver for the unit-name
fact (`units._gen_of` is prefix-free and would parse another
fleet's unit, so it is not used). A unit name that does not
parse (the capture drive-id flavor, which `parse_unit`
refuses) is an explicit no-resume branch with the skip
standing, so no caller ever defaults to `gen=0` and marks
the wrong leaf. A file directly under the
ticket root is refused: `prompts._legacy_session` reads any
direct child file as a legacy generation-0 session, so every
reprompted ticket would gain a phantom
`Session(ticket-root, worker-default, 0)` from
`ticket_sessions`, and `launch._leaves` would union that
phantom worker leaf into stop and close-previous. Inside the
leaf the mark changes neither half of `ticket_sessions`:
`_legacy_session` lists only the ticket root's direct
children, and `_role_leaves` still sees the same
`<role>-<gen>` dir with its prompt; `latest_record` scans
only `reviews/`, so it never sees the mark. The mark leaves
with the leaf under the existing session gc proofs, and a
resume preserves it (a flagless resume only adds the
message file, so the mark survives; config is rewritten only
on a flagged resume, and the mark file itself is never
touched), so the post-resume pass
still reads "already reprompted" and never spends a second
resume. The mark is
written before the resume is requested; a crash between mark
and spawn reads as "already reprompted" and fails closed to
today's skip. A mark that cannot be written also fails
closed: the skip stands, no resume is requested, the pass
never crashes and never reprompts without a mark.

## 4. Exit codes, settings, failing closed

Exit codes: none change. The resumed reviewer exits through
the existing unit outcome (`ok` or not); the gate's skip
verdicts and `review show`/`merge --plan` codes (`0`
approving, `1` missing or block, `3` unreachable, `4` usage)
are untouched. A reprompt that still yields no record is
indistinguishable from today: `review-missing` skip,
once-per-pass log line, merge gate fails its review check.

Settings: none added in version one. Exactly one resume per
reviewer session is fixed loop behavior, like the existing
takeover rule, not operator tuning. If operators later need a
kill switch, that is a separate ticket with its own default
(`drive.fix_round_threshold` agreement pattern applies).

Failing closed, in order: resume refused (no session, held
ticket, runtime refuses the handle) leaves the mark set and
the skip standing, never a forged record; a record appearing
mid-resume from the original session still wins by
create-exclusive write (`write_record`: first record wins, a
retry with the same reviewer and verdict is a no-op); a
self-reviewing resume is refused by `write_record` as today;
the mark lives inside the declared session root, so gc's
proofs still cover it.

## 5. GitHub calls per pass

None added. The record check reads local session dirs, the
resume spawns a local unit through the existing launch seam,
and the prompt reorder is text. Zero tracker or forge API
calls; up to three git-protocol remote reads (`ls-remote`
via `push.remote_head`) per missing-record pass.
`review-missing` detection, the reprompt decision and the
resume all stay behind the current seams.

## 6. Test plan (fakes at the existing seams)

Pure core first: `needs_reprompt(holder, newest, reviews,
key, reprompted)` over plain data covering reviewer-ok with
no record and no mark (true), mark present (false), non-`ok`
outcome (false, never a protocol failure), record present
(false), worker role (false). Agreement tests: the prompt
template carries the builder's output rendered with
placeholders, the resume message carries it rendered with
pinned values, and the `_check_review` fix hint carries it
with ` --reviewer <reviewer-id>` appended; the builder's
verdict alternation follows `reviewrecord.VERDICTS`, so no
spelling can drift.

Drive plan tests with a fake `launch.resume` at the existing
seam: missing-record pass requests exactly one resume with
the exact command (commit and author pinned); second pass
with the mark requests none; head moved between plan and
resume requests none and keeps the skip for a fresh review;
resume success plus a record written by the fake reviewer
clears the skip; resume refusal keeps the skip and the log
line; an unwritable mark keeps the skip with no resume and
no failed pass; a tip that moves after the resume just
proceeds with the mark spent and a fresh-review line. A
fake `run` behind `push.remote_head`
where the remote tip (B) differs from the plan-time pin (A),
or cannot be read at all, requests no resume and keeps the
skip. A production-shaped case proves the resume fires: the
newest finished entry is reviewer-ok with an empty capture,
and the reviewer leaf's stored prompt names worker W, so the
plan requests one resume with `--author W`. Author cases
request no resume and keep the skip: an unreadable leaf
prompt, no worker id in it, a parsed id that still names the
finished reviewer itself, and an unparseable generation
(`units.parse_unit` returns None for the drive-id flavor).
The mid-resume race lands the original session's record
during the resume and resolves by create-exclusive
first-wins (`write_record`: a retry with the same reviewer
and verdict is a no-op, anything else is refused), so the
gate reads the winner and never a duplicate. Mark placement
tests use a fake sessions root: with `.reprompted` inside
the reviewer leaf, the legacy-session check stays false and
`prompts.ticket_sessions` returns the same leaves as without
the mark. Runtime side: fake `resume_handle` per
runtime, reviewer stays read-only after resume (existing
launch guarantee). No test touches the network, a real
session dir, or a live unit; the suite guard keeps it
honest.

## 7. Tickets to file on approval

One to implement this design (prompt reorder, mark,
`needs_reprompt`, plan wiring, tests); one for the sandbox
`ruff` spawn failure seen in the same run, against the
runtime, not the loop; one to route the takeoff review HEAD
check through `mergeup.resolve_commit` or record why not
(filed separately as a follow-up cleanup issue).

## 8. Provenance: only a drive-started reviewer session counts

Status: implemented. A record is valid only when its `reviewer`
names a unit the drive started in a reviewer-role session for
that ticket (the session leaf's `units.log` proves the start)
and its `session` lies under that same leaf
(`reviewrecord.proving_leaf`). The merge gate
(`merge._check_review`, `merge._check_objectives`) and the
takeoff review row fail a record no leaf proves, before the
self-review and verdict checks. The loop's review reader drops
unproven records the same way, so a forged record reads as
`review-missing` (with one reprompt) instead of wedging the
ticket as merge-ready. The gates fail closed: a reviewer the
drive did not start, including one a coordinator runs outside
the launch path, never counts until a verb exists that
registers an external reviewer identity for a ticket.

The reviewer passes its own leaf without spelling a host path:
every unit carries its session leaf in `KORAPY_SESSION`
(`launch._env`), `korapy review record --session` defaults to
it, and the reviewer prompt passes it explicitly. `merge.auto`
defaults to false, so a pass only merges for a project that
opts in with `merge.auto = true`; `korapy doctor` warns once
per opted-in project (`merge-auto:project` rows).

Second layer, operator-owned: protect the default branch with
a branch ruleset that requires a status check only the
coordinator identity posts. The core never posts status
checks itself, so no agent-run process can satisfy that rule
on its own, even with a proven record in hand.

## Options:

1. Checklist-first prompt plus one resume (recommended)
2. Prompt-first checklist only, no loop change
3. One loop resume only, prompt unchanged
4. Loop parses a structured verdict line
5. Leave the skip; coordinator re-reviews by hand
