# 36: the UI review step on `tui` tickets

Status: built (ticket 2337, `korapy review ui-record`; sections 1 to 4 below).

A ticket whose title scope is `(tui)` waits after its code review
for a UI review: a person renders the TUI against a snapshot
carrying the case under review, walks the checklist in section 2,
then records the pass with `korapy review ui-record` for the exact
head. The pipeline ships the ticket only once the record file for
that head exists; a ticket still waiting lists in snapshot
attention with the head it waits for. No new setting, no second
record shape: one `.ok` file per ticket and head, written by the
one verb, read by the one waiting derivation (see `uireview`).

Conventions: command and file names quoted below were read from the
tree at implementation time (`reviewcli.py`, `uireview.py`,
`dashboard.py`, `snapshot.py`, `coord.py`, `timeline.py`). The TUI
views and steps named here are the ones `docs/20-tui-dashboard.md`
defines; this doc adds no screen word and no view.

## 1. When the step applies

The rule is the title scope, exactly one spelling. The scope is
the parenthesized group after the type word
(`feat(tui): ...`, `fix(tui,docs): ...`): the step applies when
`tui` is one of the comma-separated scopes there, matched
case-insensitively, so `feat(TUI): ...` still counts. A title that
spells `tui` without parentheses (`feat tui: ...`, `tui: ...`)
never matches, and the ticket skips the step silently: only the
conventional `(scope)` spelling counts, never a bare word. The
timeline's `ui_review` step reads the same rule (`ui_required`),
so a required review the snapshot cannot place reads `unknown`,
and anything outside the scope reads `na`. Merged tickets never
wait: the waiting derivation skips terminal stages, since a merged
ticket left the pipeline for the log.

The step waits on the code review: the verb refuses a head with no
approving review record covering exactly that head, and attention
derives the waited-on head from the latest approving review head,
so a `block` verdict keeps the ticket in fix flow instead of paging
it as UI-waiting.

## 2. What the review covers

Render the case the way section 3 says, then walk every view the
case touches against the committed design (doc 20), checking only
what the snapshot sent:

- Home reads as sent: the title bar freshness, the verdict line
  verbatim, the loop chip and limit chips, the pipeline strip
  counts, and the Running now and Needs you tables with their
  detail line. Refs keep their number, truncated refs keep the
  shared marker, and the DOING column never leaks a raw command
  line, a home path or a credential.
- The Log tab ladder for the ticket tells the true story: every
  shown step matches the ticket's state, exactly one step reads
  current, past the queue no earlier step reads waiting, and the
  UI review step reads `? unknown` with the `required, no record
  kind yet` detail (never `na`) while it waits.
- Peek shows the selected ticket's text, scrolled with the
  movement keys, with the saved-copy first row when a copy is
  shown and the one outage sentence when down.
- At 80 and 120 columns every row fits its frame, and `NO_COLOR`
  keeps every glyph and word. Nothing on screen contradicts the
  snapshot it was polled from: an old reading reads as old data,
  never as current.

A finding is a sentence naming the view, the row and the
mismatch; cosmetic-only drift outside the case is a follow-up,
never a reason to hold the pass.

## 3. How to render the TUI against the case

The TUI polls `korapy snapshot --json` on the host, so the review
renders the live snapshot while the case is under it:

1. Confirm the snapshot carries the case: `korapy snapshot
   --json` names the ticket row (its stage, round, open pull and
   check state) and attention carries no unrelated error that
   would mask the views.
2. Walk the case in the interactive TUI from Home: the ticket's
   Running now and Needs you rows, the Enter popup with its
   Summary, Log and Peek tabs, and the Log tab's twelve steps up
   to the UI review step.
3. For a pasteable record, print the ladder without a box:
   `korapy-tui --plain log REPO#N` carries the same steps as the
   Log tab, including the UI review step, and carries no escape
   on a pipe; the waited-on head itself reads in snapshot
   attention, not in the ladder. The `serve --snapshot-file`
   route stays dev-only (screenshots and the fixture): a UI
   review always renders the live snapshot, never a saved file.

## 4. Recording the pass and reading the wait

Record one head at a time, from a checkout of the reviewed code:

`korapy review ui-record REPO N --pr P --head SHA`

The verb pins the head three ways before writing anything: the
`--head` must resolve to a full commit here, it must equal the
PR's current `head_sha` from the forge (a moved head is refused
with exit 1, so the file always belongs to one head), and an
approving review record must cover exactly that head. The record
is `<state>/ui-reviews/<repo>-<number>-<head>.ok`, resolved
through `paths` in one place; re-recording the same head is a
no-op, and a new head writes a new file while the old one stays
as audit. Exit 0 records (or repeats) the pass, 1 refuses a stale
head or a missing code review, 3 reports an unreachable forge, 4
reports usage.

A ticket whose latest approving review head has no record lists
in snapshot attention as one `ui_reviews` row with its ref, the
head it waits for and its title, and in the coordinator brief as
kind `ui-review` (`waits on <head12>`). A passed review lists
nothing; a stale head lists the newer one; a title outside the
scope never lists. The pipeline's exact-head file check stays
authoritative: attention names the reviewed head, while only the
record file for the shipped head releases the ship.
