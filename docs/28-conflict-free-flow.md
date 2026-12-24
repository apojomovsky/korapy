# 28: never blocked by a merge conflict

Status: design, awaiting maintainer approval (no product code ships with this doc).

All contributions come from one host, so everything needed to predict
a conflict is local: every active branch is in the same git object
store, the worktrees are known, and `git merge-tree` computes a merge
without touching any tree. Today a conflict is discovered at the end
(when a branch ships), costs a worker round and a re-review, and the
pipeline spends hours of wall time on it. The goal: a conflict never
blocks a ticket; at most a ticket waits for one more CI round on an
updated branch.

Conventions: module, function and file names quoted below were read
from the tree at design time (`mergeup.py`, `merge.py`, `diffscope.py`,
`worktrees.py`, `launch.py`, `drive.py`, `snapshot.py`, `settings.py`,
`runtimes/`). Behavior not yet implemented is marked PROPOSED;
everything else describes the tree as it stands.

## 0. Scope and non-goals

PROPOSED: a conflict radar (section 1), a proactive integrator
(section 2) and file-aware scheduling (section 3) as loop stages and
rules, the merge-time ship step (section 4), the irreducible remainder
(section 5), the rejected alternatives (section 6), and the
implementing tickets in section 7.

Relation to doc 22 (the loop owns the pipeline): the radar and the
integrator become stages and rules there. The radar enriches the
per-pass derivation the loop already runs; the integrator's merge-up,
its agent message and its real-conflict task are actions beside
`request_fix_round` and `request_merge`; the declared-paths check joins
the gate beside `area_hold`; the ship auto-update extends the merging
rules. No new stage in version one; the pipeline stages in doc 22
section 1 are unchanged.

Non-goals: changing what a review record means or who writes it
(doc 17 stands); a second merge path (the loop reuses
`merge.run_merge` under the per-repo lock); a second reviewer path;
changing rebase policy (`merge.py` refuses rebase and keeps refusing
it); cross-project branches (section 5 of doc 22 stands: an agent
never branches outside its ticket's repository); a hosted merge queue
(decided in section 4).

## 1. A conflict radar

PROPOSED: every pass, for each active branch, compute (a) branch
against the default branch and (b) branch against every other active
branch, classify each as clean, auto-resolvable or real, keep the live
touch set, and publish the graph.

An active branch is a driven row with a branch: an open linked pull
head, else the worktree branch (`worktrees.py` names it
`<type>/<n>-<slug>`), including unclaimed rows with open linked
pulls. The default tip is `origin/master`
(`diffscope.DEFAULT_BASE`), resolved once per pass and reused for
every derivation in that pass. The branch-against-default
computation runs for every active branch; the pairwise computation
runs only over active branches with a non-empty live touch set, and
is capped at PROPOSED `drive.conflict_pair_cap` (default 30 pairs,
registered in `settings.py` so the generated table in
[`configuration.md`](configuration.md) picks it up; overflow pairs
read as unknown, never as clean), pairs considered in sorted
(branch-name, branch-name) order so the unknown set is deterministic
across passes, so a long tail of idle open pulls
cannot turn the pass quadratic: a few dozen `merge-tree` calls at
most, each local and far below a second.

Pure core, thin git seam. One pure function over plain data, beside
the existing pure cores (`classify_stuck`, `clean_mergeup_parent`):

```python
def classify(tree_exit: int, tree_out: str, attrs_a: Mapping[str, str], attrs_b: Mapping[str, str]) -> str: ...
```

`clean` when the merge-tree exits 0. Otherwise the conflicts are
parsed from its output: `auto-resolvable` when every conflicting path
carries a trusted `merge=` attribute (mergiraf for the languages it
supports, `union` for append-only files) with both sides agreeing,
else `real`, meaning hunks overlap and no driver resolves them. The
attribute maps are read from both refs under test
(`git show <ref>:<path>` lineage per side, default tip included);
a path counts as driver-covered only when both sides name the same
trusted driver for it, so a driver declared on one side alone reads
as `real` and the gate fails closed. One seam runs git, shaped like
`mergeup._git` (subprocess with `gitenv.clean_env()`, a short
timeout, None or nonzero reads as its own outcome, never an
exception): `git merge-tree --write-tree --no-messages <first>
<second>`. Like `clean_mergeup_parent`, every git failure reads as
one of the classified outcomes (here: `real`, so the loop looks
instead of assuming clean), and the gate fails closed.

The live touch set is the files and hunks a branch changed relative
to the default branch: `git diff --unified=0 <merge-base> <branch>`
parsed to (path, changed line ranges), rename-aware through the same
shape `diffscope.py` already owns, where `<merge-base>` is
`git merge-base <per-pass default tip> <branch>` against the single
default tip the pass resolved once, so every derivation in one pass
shares a base. Overlap is intersecting ranges in
one path. The reads resolve through the branch refs in the shared
object store; worktree checkouts are never entered for reads, so the
radar never disturbs a live agent's tree, not even by reading it.
Agents commit at each checkpoint, so refs stay fresh; uncommitted
edits between checkpoints are invisible to the radar, which bounds
the blind window to one worker round. Touch sets cover committed refs
only: until the first commit lands, the declared-paths lock
(section 3) is the cover for uncommitted intent. A failed touch-set derivation
(`merge-base` or `diff` error) reads as unknown for the pass: the
branch keeps no touch set, its pairs read as unknown in sorted pair
order, and the declared-paths gate treats the missing touch set as
overlap for kind `start` (refused with exit 1) until a later pass
derives a touch set.

Publish in three places. A snapshot row per ticket (beside the drive
section `snapshot.py` builds): the classification against the default
branch, the list of real edges, and the count and pair names still
`unknown` under the pair cap, so "not computed" never reads as
"clean". PROPOSED: `korapy why <ticket>` prints one ticket's edges
with the overlapping paths and hunks, plus its `unknown` pairs, for
the agent and the operator. `unknown` never pages the needs-you
list; only real conflicts do, and only after they have outlived a
grace period, PROPOSED
`drive.conflict_grace_s` (default 3600 seconds, resolved through
`settings` like every other drive tunable, default in
[`configuration.md`](configuration.md)): fresh overlap is the
integrator's job and pages nobody; a conflict still real after the
grace period is a task, not news. First-seen per real edge lives in
one state file resolved through `paths` (one fact, one place), keyed
by sorted pair names; the snapshot row publishes the derived age
while the state file owns it.

Cost per pass: n active branches cost n merge-trees against the
default branch plus n local diffs, and m non-empty live touch sets
cost at most m(m-1)/2 pairwise merge-trees under the per-pass pair
cap. All local, zero GitHub calls, zero network. The pairwise term
is the only quadratic piece and it ranges over touch sets, not
driven rows, so idle open pulls with no touches add one
branch-against-default call each and no pairwise calls.

## 2. A proactive integrator

PROPOSED: keep branches fresh instead of integrating at the end. The
loop records the default tip it saw (one state file resolved through
`paths`, one fact one place). When the tip moves, every active branch
merges it in, each by the rule for its liveness.

No live agent (the registry shows no live unit for the ticket): first
prove a clean tree (`git status --porcelain` empty) or stash the
uncommitted edits (`git stash push`), then merge the new default tip
into the branch in its worktree, with the merge drivers from
`.gitattributes` (mergiraf for the languages it supports, `union` for
append-only files) and rerere enabled, then run the fast check: the
same gate a push runs (the type check plus the affected tests,
planned through `affected.py`, never the whole suite). A dirty idle
tree is always stashed first; only a failed `git stash push` defers
the merge-up for the pass: the branch and its working tree stay
untouched and the journal and snapshot row record `dirty-deferred`,
distinct from an abort. The merge runs with `git merge --no-commit
--no-ff`, so nothing is committed before the check and a
strictly-behind branch never fast-forwards past it (`--no-commit`
alone still moves the ref on a fast-forward, leaving no merge to
abort). Only a merge that completes cleanly is kept: merge exit 0 and
a green fast check commits the merge-up in the branch, then the loop
pops the stash (`git stash pop`) to restore the in-progress edits; a
merge that starts and then fails or checks red is aborted (`git merge
--abort`), the branch head left byte-identical, then the stash is
popped to restore the working tree, and the abort recorded in the
journal and the snapshot row as `aborted`, distinct from
`dirty-deferred` (the stash push failed so no merge started, branch
and working tree untouched). A merge that reports already-up-to-date
with no `MERGE_HEAD` is a no-op: it is kept without a commit (skip
commit and abort) before the stash pop, and the journal and the
snapshot row record it as kept, trivially unchanged. A conflicting
pop on any stashed path stops the merge-up as a precise task under
the exit below, never a silent loss, so no uncommitted work is lost,
per the proof-before-removal rule, and the journal and the snapshot
row record it as `pop-conflict`, distinct from `kept`, `aborted` and
`dirty-deferred`. On the kept path the committed merge stays while
only the restore stops, so recording `kept` would hide the unrestored
edits and the conflict. Pops apply only when the pass
pushed a stash; a clean tree that never stashed pops nothing.

Every pop restores the pass's own entry, never whatever is on top. A
leftover entry can already be there: a conflicting pop keeps its
entry, and git keeps one stash list for all worktrees of a clone, so
another worktree's entry shows up too. The push therefore carries a
unique name (`git stash push -m "korapy-mergeup <branch> <token>"`,
the token fresh for each push), and the pass finds that name in `git
stash list` right after the push and keeps the entry's commit id.

Only the push itself says whether it saved anything. git exits 0 both
ways, so the pass reads the output (under `LC_ALL=C`): "Saved working
directory and index state" is a save, "No local changes to save" (only
untracked files are dirty) means there is nothing to pop, and any
other output or a nonzero exit is a failed push. A missing name never
means "saved nothing": after a real save it means another worktree
dropped the entry in between. That is an error with a record: no
merge starts, the journal and the snapshot row record `stash-missing`
with the entry's name, and the precise task carries that name, so the
unrestored edits are never silent.

"Pop" in this doc is then two steps: `git stash apply <commit id>`,
and only after a clean apply, a drop of the entry holding that id.
`git stash pop` and `git stash drop` take a position, not a commit id,
and positions shift when any worktree pushes, so the position is
looked up immediately before the drop; if the id the drop reports is
not the pass's own, the pass puts that entry back under its original
name with `git stash store -m "<original name>" <id>`, reading the
name from the dropped commit's subject (without `-m` git relabels the
entry and its owner can no longer find it), then looks its own
position up again. If its own id is no longer listed after a clean
apply, the edits are already restored and there is nothing to drop. A
conflicting apply drops nothing: the `pop-conflict` record in the
journal and the snapshot row names the entry left behind (its name and
commit id), and the precise task carries both, so the owning agent can
recover the edits and drop that entry. A pass never applies or drops
an entry it did not push.

A kept merge-up stays local until ship: pushing it now would spend a
CI run per master move on every branch, and section 4 pushes the
merged head anyway.

A live agent owns its worktree, so the loop never touches it: no
merge, no checkout, no read beyond the shared object store. The agent
gets a message at its next safe point asking it to merge now. Where
the runtime supports a cross-session message the loop sends one
through that runtime's seam (`runtimes/` owns the per-runtime shape);
otherwise the order rides the next resume through `launch.resume`,
the same path as the doc 22 send-back resumes. Either way the message
carries the touch-set overlap that motivated it: the paths and hunks
the default branch changed under the agent, so the agent merges with
its eyes open instead of diffing blind.

The exit: a conflict no driver resolves is a real conflict and goes
to the owning agent as a precise task, early, while the delta is
small. The task names the conflicting hunks on both sides and the
other ticket's intent (its title and declared touches, section 3),
delivered through the resume or outbox path above and recorded in the
journal. Small deltas are the whole point: a one-hunk overlap on day
one is a two-minute merge; the same overlap found at ship time is a
worker round plus a re-review.

## 3. File-aware scheduling

PROPOSED: two kinds of locking, both advisory and both local. Neither
is a person: both resolve inside the pass from state the host already
holds.

Declared paths. A ticket may declare the paths it will edit: a
`touches:` line the triage agent writes beside the doc 22 triage
record, or the worker writes in its first checkpoint. Format is
repo-rooted paths, one per line entry, directories named with a
trailing slash, no globs in version one. The worker's first
checkpoint wins over the triage record when both exist; before the
worker declares, the triage record stands. The gate compares at path
level only: a declared path overlaps a live touch set when it equals
a touched path or is a directory prefix of one (and symmetrically a
touched directory prefix of a declared file). Hunk ranges refine the
message but never the verdict. The loop reads declared
paths like it reads labels and avoids starting, or queues behind, a
ticket whose declared paths overlap a live touch set (section 1). It
joins the gate beside `area_hold` from doc 18 (after the linked-pull
fresh-start check, before `hold`), refuses kind `start` only, and is
bypassed by `resume`, `fix` and `review` on a claimed row, for the
same reason area locks bypass them: same-ticket rounds always
proceed. It clears when the claim releases. Labels stay the
project-declared coarse areas (doc 18); touches are the
agent-declared fine paths. Both are advisory: a refusal costs exit 1
(nothing to do), never a flag, and the queued ticket starts when the
overlap clears.

Observed overlap. When two live branches begin to edit the same
hunks, the later one is told to integrate the earlier one's branch
now. Because worktrees share one object store the later agent merges
the other local branch directly (`git merge --no-ff
<earlier-branch>`), with no fetch and no remote round trip, so a
strictly-behind stack still lands as a merge commit: a fast-forward
would leave the unwind below without
the stack-merge commit its replay range anchors on. The ship order is
made explicit at
the same time through a separate `ships_after` edge stored beside the
ticket state: earlier ships first, so the later branch never merges
before the branch it contains. It is deliberately not the stored
`blocked_by` ref, which the gate (`drive.py`, before claim routing,
for every request kind with no bypass) would otherwise turn into a
start freeze that also blocks the later ticket's own resume, fix and
review rounds, so the integrate-now order could never be delivered.
The `ships_after` edge is read only by the merge step; the gate never
refuses on it, so same-ticket resume, fix and review rounds always
proceed and only ship waits.

When the earlier branch is rejected or reworked, the edge dissolves
by rule, not by judgment. Rejected (closed unmerged): the edge
clears, and the owning agent drops the stacked merge by resetting to
the pre-stack head the owning agent recorded immediately before the
stack merge (no intervening commits) in one
state file resolved through `paths`, beside the `ships_after` edge
(section 7 ticket 6 makes that recording mandatory, so unwind is one
command and never a reconstruction; the record clears when the edge
clears). The loop never runs that reset on a live
tree: it rides the resume path to the owning agent, which first
proves a clean tree (`git status --porcelain` empty) or stashes, then
resets, then pops the stash to restore the in-progress edits (its own
entry by commit id, under the section 2 rule, the push named
`korapy-unwind <branch> <token>`, and `stash-missing` stopping before
the reset); if the
pop conflicts the unwind stops and the conflict is a precise task
under section 2, and the journal and the snapshot row record it as
`pop-conflict`, the same record as the merge-up conflicting pop in
section 2. No uncommitted work is lost, per the
proof-before-removal rule. Committed post-stack own work is replayed,
not dropped: the agent lists its own non-merge first-parent commits
strictly after the stack merge (`--no-merges`, so the stack merge
commit itself is never replayed) and cherry-picks them onto the
pre-stack head; a replay conflict is a precise task under section 2.
A stack merge that reports already-up-to-date stacked nothing: no
commit is created, the edge still orders ship, and on rejection the
edge clears with no reset and no replay, since there is nothing
stacked to drop. Reworked (a new head): the later branch
merges the new head; any new conflict is a precise task under section
2. Squash merges compose with stacking without history rewriting.
When the earlier branch lands via squash, the default branch holds
equivalent content under a new commit; the later branch merges the
default branch, identical hunks resolve cleanly (same content on both
sides is never a real conflict), and the later pull's diff then shows
only its own commits. Rebase stays refused: nothing here needs it.

## 4. Merge-time

The only remaining wait is a CI round on a branch updated at the last
moment. The ship step keeps that wait minimal: merge the default
branch immediately before the push (the worktree-side half,
`korapy push`), push, then merge the pull through `merge.run_merge`
with the pushed head pinned (the forge-side half). The push and the
merge are as close as the CI duration allows: CI must run on the
pushed head, so one CI round is the floor and this design reaches it.

A default-branch move during CI triggers an automatic update and a
rerun, not a human or agent step. The loop already reads the linked
pull's checks state every pass (doc 22 section 7 prices it); when the
head it waits on falls behind the default tip, the pass orders a
merge-up and a push through the section 2 machinery, and CI reruns on
the new head. Pending checks still derive no event and the pass still
never holds the per-repo lock while polling.

One integration at a time needs no new component. The local queue is
the per-repo lock `merge.py` already takes (a lost race is exit 2,
recorded, never retried in the same pass) plus the loop's ordering:
stacked edges first (section 3), then the auto-update above. A hosted
merge queue service is evaluated and refused: it needs per-repository
hosted configuration outside the tree, a second merge path beside
`run_merge` (one fact one place: the loop merges through exactly one
verb), and projects own their forge settings while korapy owns the
mechanics. The lock plus the loop rules already serialize
integration; the hosted service would add a service, not a property.

## 5. What can never be removed

Two overlaps survive every rule above, and both resolve without a
person.

Semantic overlaps: two agents change the same behavior differently in
different hunks. The radar reports clean (no hunk intersects), so the
radar cannot see it. Detection is CI on the merged head (behavioral
tests break) and the reviewer (the record verdict). Resolution is the
owning agent with the other change in view: the send-back carries the
other branch's diff and intent beside the failing checks, through the
same resume path as section 2. Cost: one agent round with full
context, ordered early by the integrator, never a human triage step.

Merges that apply cleanly but break the build: detected the same way
(CI on the merged head, or the fast check on a merge-up), resolved by
the owning agent with the failing check names, which the red-CI
send-back already carries (doc 22 section 2). The loop never merges
past red and never asks a person to read a log first.

So "never blocked" means exactly this: never waiting for a person,
and rarely for an agent round. The remaining waits are a CI round
(section 4) and, for semantic overlaps only, one agent round that
arrives with both changes in view.

## 6. Alternatives considered

A version control system with first-class conflicts (conflicts
recorded in commits, descendants rebased automatically) is the
radical option. The gains are real: stacking and unwind would be
primitive operations and part of the radar would come built in. The
cost is a cutover, not an adoption: every git call site assumes the
git CLI and git SHAs (`mergeup`, `worktrees`, `merge`, the hooks),
the forge interface speaks git, both runtimes' agents know git, and
the hooks that gate every push would be rewritten. During migration
two dialects would coexist, against the one-version rule, and every
project would relearn landing at once. Refused: the loop rules above
capture most of the value (early detection, stacking, automatic
unwind) with none of the cutover. Revisit only if git itself gains
conflict commits; no ticket watches for that because the cost is
structural, not a version number.

Stacked-change tools are refused for a smaller version of the same
reason: a second branch-layout owner beside `worktrees.py` (one fact
one place), interactive assumptions a headless loop cannot keep, and
one more dialect per tool. The section 3 edge plus a local merge is
the stacker the loop already owns.

Making files smaller so edits do not overlap (the `drive.py` split
precedent, per-section modules for the snapshot document) lowers the
overlap probability and stays good practice, but it is a supporting
practice, not a substitute: semantic overlaps are behavior-level and
survive any file layout. No ticket here; file splits stay per-project
decisions.

## 7. Implementation tickets, in order

Each ticket tests against real git repositories in temp dirs (the
`test_mergeup.py` pattern: `origin/master` is a local ref, no network,
no state dir), and states its per-pass GitHub cost (zero new calls in
every ticket below: the radar and the integrator are all local git).

1. Touch set and classify. The diff parser (`git diff --unified=0`
   against `git merge-base` with the per-pass default tip, to path
   plus changed ranges, renames paired) and the pure
   `classify` over merge-tree output plus both sides' attribute maps
   (auto-resolvable only on same-driver agreement, else real). Tests
   in temp repos: disjoint files clean, disjoint hunks in one file
   clean, same-hunk edits real, driver-attributed paths
   auto-resolvable, one-sided driver declarations real, rename pairs
   as one path, seam failure (merge-tree error) reads as real,
   derivation failure (merge-base or diff error) reads as unknown
   with no touch set kept.
   No GitHub calls.
2. Radar pass. Per-pass derivation over the driven rows (branch
   against default, pairwise over non-empty touch sets under
   PROPOSED `drive.conflict_pair_cap`, default 30 pairs, registered
   in `settings.py` so the generated table in
   [`configuration.md`](configuration.md) picks it up), the live
   touch sets, the snapshot rows, the journal wording, and
   `drive.conflict_grace_s` (default 3600 seconds, registered in
   `settings.py` so the generated table in
   [`configuration.md`](configuration.md) picks it up; first-seen
   per real edge lives in one state file resolved through `paths`,
   keyed by sorted pair names) keeping fresh overlap off the
   needs-you list. Tests
   in temp repos with three branches: clean, driver and real edges
   each reported; fresh real overlap absent from needs-you, aged
   overlap present; over-cap pairs read as unknown in sorted pair
   order (assert the exact unknown pairs), stay visible in
   the row, and stay off needs-you; assert
   `drive.conflict_pair_cap` is registered in `settings.py` with
   default 30. Cost: n plus at most
   m(m-1)/2 local merge-trees under the cap, zero GitHub calls.
3. Idle-branch integrator. Merge-up with drivers and rerere, the fast
   check (type check plus affected tests), clean-tree proof or stash
   push before the merge with a stash pop after on every stashed path
   (kept, aborted, and no-op all restore the working tree; a
   conflicting pop stops as a precise task under section 2 with the
   record `pop-conflict`, naming the entry left behind), each push
   named and each pop taking the pass's own entry by commit id,
   keep-or-abort with the branch head byte-identical and the working
   tree restored on abort, `dirty-deferred` only when the stash push
   itself fails (no merge started) versus `aborted` when a started
   merge is aborted, and the journal plus snapshot record. The git
   runner is an injectable seam shaped like `mergeup._git`, a required
   argument with no default (fails closed). Tests in temp repos with a
   stubbed fast check: clean merge kept, conflicting merge aborted
   with the record, failing fast check aborts (including a
   strictly-behind branch where the fast check fails: the head stays
   unmoved), an already-up-to-date merge is a no-op kept without
   commit or abort with the journal plus snapshot row asserting `kept`,
   trivially unchanged, dirty idle tree stashed then merged with the pop
   restoring the edits on the kept path and on the aborted path (head
   byte-identical, working tree restored), conflicting pop stops as a
   precise task with the journal plus snapshot row asserting
   `pop-conflict` (including on the kept path, where the committed
   merge stays while only the restore stops) and naming the leftover
   entry, a pre-existing stash entry (left by an earlier conflicting
   pop, and one pushed from another worktree): push over it, then pop
   restores the pass's own edits and the older entry survives
   untouched, an entry pushed on top between push and pop also
   survives, a push that saves nothing over a leftover entry pops
   nothing, a wrongly dropped entry (another worktree pushes between
   the position lookup and the drop) comes back under its original
   name and its owner still restores it, a name missing after a real
   save starts no merge and records `stash-missing`, failed stash push
   defers with no merge started and records `dirty-deferred`. Cost:
   one
   local merge per idle branch per default-tip move, zero GitHub
   calls.
4. Live-agent message. The next-safe-point order through the
   cross-session seam where the runtime supports it else the next
   resume, carrying the motivating overlap; proof the worktree is
   untouched while the agent is live. Tests with a fake
   `launch.resume`: the message carries hunks and branch; heads and
   mtimes unchanged. Zero GitHub calls.
5. Declared touches and scheduling. The `touches:` parse
   (repo-rooted paths, trailing slash for directories, no globs;
   worker first checkpoint wins over triage), the gate check beside
   `area_hold` refusing kind `start` on path-level overlap with a
   live touch set, the
   bypass for same-ticket rounds, release on claim release. Tests
   over plain rows: overlap refuses, disjoint proceeds, resume
   bypasses, release clears, triage-versus-worker precedence holds.
   Zero GitHub calls.
6. Stacking and ship order. Merge-earlier-now order, the separate
   `ships_after` edge read only by the merge step (never the
   `blocked_by` gate ref), mandatory agent-side pre-stack head recording
   immediately before the stack merge (no intervening commits: HEAD is
   asserted equal to the recorded head immediately before the stack
   merge, fail closed or re-record) in one
   state file resolved through `paths`, beside the `ships_after` edge
   (cleared when the edge clears), agent-side unwind to the recorded
   head on rejection with a clean-tree proof or stash first and a
   stash pop after the reset (a conflicting pop stops the unwind as a
   precise task under section 2 with the journal plus snapshot row
   asserting `pop-conflict`),
   re-merge on rework, squash composition through the default branch.
   The git runner (merge, reset, stash pop) is an injectable seam
   shaped like `mergeup._git`, a required argument with no default
   (fails closed). Tests in temp repos for each case: clean reset,
   stash-then-pop restore, a pre-existing stash entry (push over the
   leftover, reset, then pop restores the unwind's own edits and the
   older entry survives untouched), a name missing after a real save
   stops before the reset and records `stash-missing`,
   conflicting pop stops as a precise task
   with the journal plus snapshot row asserting `pop-conflict` and
   with the retry guard (never `reset --hard` over a dirty tree;
   re-derivation stashes first), stack merge refused unless HEAD still
   equals the recorded head (fail closed or re-record), unwind replays
   only own non-merge first-parent commits strictly after the stack
   merge onto the pre-stack head (`--no-merges`, with stacked-in
   second-parent commits present and asserted excluded from the replay),
   a strictly-behind stack lands as a merge commit under `--no-ff`
   (assert no fast-forward; the unwind anchors on that commit), an
   already-up-to-date stack creates no commit and unwinds by edge-clear
   only (assert no reset, no replay),
   re-merge on rework, squash composition through the default branch.
   Zero GitHub calls.
7. Ship step and CI auto-update. Merge-before-push ordering, the
   behind-tip derivation from the checks read, automatic merge-up
   plus push plus rerun with no human or agent step. Tests with a
   fake forge: a move during CI derives the update, pending checks
   still derive nothing, refused merges keep the doc 22 `merging`
   behavior. Per-merge price unchanged from doc 19.
8. Surfaces. The snapshot conflicts rows (real edges plus the
   `unknown` count and pairs), PROPOSED `korapy why <ticket>`
   (edges plus `unknown` pairs), and the grace-gated needs-you list
   (real only, `unknown` never pages). Tests render pure data. The
   new verb updates `docs/commands.md` in the same PR (the reference
   owns every verb). Zero GitHub calls.

## Options:

1. Radar plus integrator plus scheduling as loop stages and rules (recommended)
2. Radar only; integration stays a ship-time step
3. Integrator only; no radar and no scheduling
4. A hosted merge queue instead of the loop rules
5. A cutover to first-class-conflict version control
6. Do nothing: conflicts stay a ship-time surprise
