# 31: trusted outside contributors

Status: design, awaiting maintainer approval (no product code ships with this doc).

Today every item whose author is not an operator, or which comes
from a fork, is external: sticky, read-only, unclaimable, its queued
writes dropped by the mirror pass, and skipped by the ready-made
policy. That safe default stays. But a helpful outsider's issue or
pull request can then never join the agents' workflow: a person must
re-file or copy it before the loop looks at it. This design adds the
narrow exception: a per-account trust list with levels, so accounts
a maintainer names join the workflow at an explicit level, and every
message the agents post back on their items stays terse. Merging a
fork pull request stays a maintainer act at every level.

Conventions: module and function names quoted below were read from
the tree at design time (`board.py` with `is_external` and
`ExternalItem`; `syncli.py` with `repo_operators`, `_operators`,
`_operators_key` and `operator_disagreement`; `mirror.py` with the
`mark_dropped("external")` path; `policies.py` with `_selectable`;
`eligibility.py` with `TicketRow`; `merge.py` with the `fork` check;
`trackers.py` with `comment`; `settings.py` with its registry; doc 04
section 2 with the eligibility contract; doc 22 with the pipeline
stages; doc 24 with the notifier voice; doc 29 with the coordinator
wake). Behaviour not yet implemented is marked PROPOSED; everything
else describes the tree as it stands.

## 0. Scope and non-goals

PROPOSED: the three levels and what each unlocks (section 1); where
the list lives and how it is managed (section 2); the one-list rule
(section 3); what runs where at each level (section 4); approving
held workflow runs (section 5); the terse-message rule (section 6);
issue triage (section 7); failure and abuse (section 8); the registry
shape, the exit codes, the one resolver, and the implementing tickets
in order (section 9).

Non-goals: changing what an operator is (`tracker.operators` and its
repo-owner fallback stand); auto-trust by history, label or bot
(every entry is hand-written); a second external flag or a second
operators resolver (one fact, one place); inbound replies from
outsiders (the loop posts outward only); changing who merges. The
loop's merge step keeps its own switch and its `fork` check refuses
fork pull requests at every level, trusted author or not: a
maintainer merges those by hand, and both stand.

Relation to #1027 (the manual exception): #1027 stays the only route
for an unlisted account: an agent works on outside work only when a
maintainer names that account in its session. The trust list adds
loop autonomy for listed accounts; it never widens a session's
scope, and naming an account in a session never edits the list.
Section 3 states the shared list both routes read.

Relation to docs/24 (the notifier): section 6 reuses its voice
(terse, outward-only, no questions, no detail) and its attention
source. Every "needs you" item below (approve workflows, confirm
triage) is recorded where the notifier and the dashboard attention
band already read, never as a chatty comment.

Relation to docs/29 (the coordinator wake): this design adds no new
wake trigger. The coordinator meets trusted-outsider work on its
normal wake through the same attention items: it proposes triage for
`known`-only issues (section 7) and picks up "needs you" items a
pass recorded. Deterministic trust checks stay in the loop and never
wake a model.

Relation to the merge gate: `merge.py`'s `fork` check ("the PR is
from a fork: a maintainer merges those by hand") stands unchanged at
every level. `flow` ends at "ready to merge", which for a fork pull
request means ready for the maintainer: the loop's merge step still refuses
it. A possible later `merge` level is discussed at the end of
section 1 and nowhere else.

## 1. Levels: known, trusted, flow; each adds to the one before

PROPOSED: exactly three levels with fixed names, granted per
account. Each level adds to the one before; no level is a subset
skip.

- `known`: the loop sees the account's issues and pull requests for
  reading and triage: labels, derived tickets, terse status comments
  (section 6). A reviewer agent reviews the pull request: checkout
  and test runs under the section 4 rules, findings in one review
  comment. Nothing is pushed anywhere: no branch writes, no
  fork-head pushes, no workflow approvals, no merge verdicts.
- `trusted`: everything `known` allows, plus two narrow powers.
  First, agents may merge the default branch into the pull request's
  head branch, and only when the pull request allows maintainer
  edits: the loop posts the conflict comment first (section 6), then
  pushes a merge of the default branch with nothing else changed.
  Before pushing, the loop verifies the merge commit's diff against
  the head contains only default-branch content; when it does not
  (conflict resolution added other content), the loop stops and
  posts the sent-back note (section 6) instead of pushing.
  This is the one deliberate exception to the no-push rule: the push
  is mechanical, announced first, and carries no other content.
  Second, agents may fix small review findings: the fixes land on a
  project-owned branch and are proposed in the one review comment;
  the fork head receives only default-branch merges, never fix
  commits.
- `flow`: everything `trusted` allows, plus the loop treats the pull
  request like its own up to "ready to merge": red-CI send-back,
  reviewer-takeover and merge-ready verdicts run, and held workflow
  runs may be approved under section 5. The merge step itself stays
  with the maintainer: the `fork` check refuses, so "ready to merge"
  means ready for the maintainer.

Possible later `merge` level (not proposed): a fourth level is not
part of this design. If a later design wants it, its gate would be
all of these: the head sha pinned by an approving review record,
green checks on that exact sha, and a path filter with no workflow,
hook, Makefile, dependency, lock, `.githooks/` or `scripts/` file
changed. That needs its own design and maintainer approval.

## 2. Where the list lives, and how it is managed

PROPOSED: one new per-`[[repo]]` setting beside
`tracker.operators`, named `tracker.trust`: a list of
`login:level` strings, for example
`tracker.trust = ["contributor-a:known"]`. Trust is granted in a
repository's context, not globally: an account trusted against one
tracker repo is not trusted against every repo the host drives.
Project files live on the host under `~/.config/korapy/projects.d/`
(docs/configuration.md, guide), never in the public repository, so
the nothing-personal rule holds and no pull request can ever edit
the list.

The setting is registered in the settings registry with default
`[]` and documented in `configuration.md` (last implementing
ticket). Every pass reads it at call time through the one resolver
(section 9): never cached across passes, never sent to the tracker,
never written to the journal or session logs. The doctor row below
renders entries to the local operator's terminal only, and its
standard state-dir copy stays on the host.

Management is three PROPOSED verbs, documented in `commands.md`,
editing the host-side project file, never a clone:

- `korapy contributors list [--repo NAME]`: handles with levels for
  the named repos, all repos when omitted. Exit 0, even when empty.
- `korapy contributors add REPO login:level`: exit 0 when added or
  the level changed; exit 1 when the entry already reads exactly so
  (nothing to do); exit 4 on a malformed argument.
- `korapy contributors remove REPO LOGIN`: exit 0 when removed;
  exit 1 when no such entry exists (nothing to do).

Additions, removals and level changes take effect on the next pass,
since every pass reads at call time; no restart or reload step is
needed.

Doctor gains one PROPOSED `trust:repo` row per repo with a known
tracker name: fail on a malformed entry (naming the entry shape) and
fail when two projects mapping one tracker repo disagree (the same
judge as operators, section 9); otherwise ok, listing `login:level`
pairs to the local operator only. No emails, no URLs, no account
numbers: the handle is the most it exposes.

## 3. One list for every rule

The same map answers who may be named in a session under #1027, who
the loop picks up, who a reviewer reviews, and who gets which
message. A session may touch a listed account's items only when a
maintainer-written prompt names that account in that session; the
list is then consulted only as the level ceiling (work proceeds at
or below the listed level), never as the authorizer. Unlisted
accounts still need the maintainer to name them explicitly in that
session. No second list exists: no session allowlist, no reviewer
allowlist, no notifier allowlist.

Three places refuse external items today, and all three must agree
on trust or the feature silently half-works: the claim path, where
`claim`, `refresh_claim` and the agent/status `enqueue` raise
`ExternalItem`, while `release` of a correctly-held claim (matching
holder and epoch; a mismatch still raises `Claimed`) clears the
claim and drains silently on an external item, and `adopt_claim`
returns False; the mirror pass, which marks queued writes dropped
with reason `external`; and the ready-made policy, whose
`_selectable` returns False for `row.external`. PROPOSED: one pure
helper beside `is_external`, for example `trust_level(author,
mapping)`, returning the level name or the empty string, with the
mapping from section 2's single parser. Each gate consults it with
the item's author and the repo's trust map before refusing, at its
own minimum level: reviewer launches admit `known` and above (a
review writes only the review record and the one comment, and
`known`-level triage writes only the seen label and the derived
triage proposal, each through direct tracker calls admitted at
`known` at their call sites, all routed through the same helper);
worker and fix launches, and the
agent/status writes they need, admit `trusted` and above, so the
claim path and the mirror admit `trusted` and above (`release` of a
correctly-held claim and `adopt_claim` keep their no-raise behaviour
at every level, holder/epoch mismatch still raising `Claimed`, which
is what lets section 8 drain in-flight runs); the ready-made policy
selects `trusted` rows and above (selection leads to a worker
claim; `known` rows stay readable, triageable and reviewable but
never selectable for start).

Matching reuses the operators' normalization (case-insensitive
membership; order and repeats never count), so no call site
reimplements the comparison and the two can never drift.

Anything below the gate's level refuses exactly as today, with the
same exit codes and the same drop reasons (a revoked queued write
drops as `trust-revoked`, section 8, so the journal tells it apart
from `external`; direct tracker call sites instead re-evaluate
`trust_level` before each write and refuse with exit 1 once the
level is gone).

The `TicketRow` contract in doc 04 section 2 gains one PROPOSED
plain-data field, for example `trust: str`, carrying the level name
or the empty string, so project policies see what the gates see.
This is a public interface change, which is why this design waits
for approval before any ticket implements it.

Nothing is stored sticky. The `external` bit stays sticky once set,
but trust is evaluated live from the resolved config on every pass.
Revocation (section 8) therefore needs no migration and no backfill:
the next pass simply reads a smaller map.

## 4. Code execution, per level: what runs where

A fork pull request means running someone else's code: on CI as the
held workflow, and on the host as the reviewer's checkout and test
runs. The rule per level:

- `known` and `trusted`: local test runs happen only after a
  maintainer has seen the current head diff (recorded as a comment
  from an operator login, reusing the operators comparison, on that
  exact head sha, carrying an explicit attestation marker, for
  example a `seen-head` line stating the diff was reviewed; any
  other operator comment on the sha does not count), or inside the
  sandbox below.
  Nothing runs in the agent's normal worktree with its token, ever.
- `flow`: test runs happen only inside the sandbox, even when a
  maintainer saw the diff. Volume is higher and approval is
  automatic, so the stronger rule applies.
- Every level: pushes are limited to section 1 (none at `known`;
  default-branch merges only at `trusted` and above), and the path
  filter below sends the item back to the maintainer before anything runs.

PROPOSED sandbox: a throwaway clone in a temp dir inside a declared
root (resolved through `paths`, beside the existing cache roots);
the clone is disposable (the remote is the source of truth, results
return as plain data, so removal loses nothing) and only that
declared root is ever removed;
the environment is scrubbed of tokens and credential files; the run
has no read access to the user's home, the state dir, or any token
file, and no host network beyond loopback. Dependencies come only
from what is already installed: no fetching. The reviewer's test
command runs there and returns plain results. Tests use a fake
sandbox: no network, no real clone of another project.

PROPOSED path filter, checked on the head diff before any run or
approval at every level, pinned to the reviewed head sha and
re-verified after checkout (a force-push between the check and the
checkout invalidates the pass; the new head is re-checked before
anything runs): workflow files (`.github/**`), hooks
(`.githooks/**`), the `Makefile`, dependency and lock files
(`uv.lock`, `pyproject.toml`, `system_deps.toml`), and `scripts/**`.
A hit stops automation for that item: the loop posts the terse
sent-back note (section 6), records a needs-you attention item, and
the maintainer takes it. The trust list itself needs no filter entry: it
lives in host config outside every clone, so no pull request can
touch it.

## 5. Workflow approval: the endpoint, and when it may be called

A fork pull request's workflow runs stay held until someone
approves them. The approving call is PROPOSED through the forge
seam (loop code never shapes the URL itself, per the tracker/forge
rule): `POST /repos/{owner}/{repo}/actions/runs/{run_id}/approve`
(approve a workflow run for a fork pull request), owned by the
GitHub forge adapter like every other `gh` call shape.

It may be called only when all of these hold: the pull request's
author is `flow`; the section 4 path filter passes on the head
diff; the diff-size limit passes (PROPOSED `trust.max_diff_lines`,
default 2000 added plus removed lines, registered and documented
beside `tracker.trust`); and the held run belongs to the reviewed
head sha. `trust.max_diff_lines` is global: one host-wide value
under the `trust.` prefix applying the same limit to every repo,
while `tracker.trust` stays per-`[[repo]]`. When any condition
fails, or the level is below `flow`,
the loop never calls it: it records a "needs you: approve
workflows" attention item (dashboard attention band and notifier
channel, docs/24) and the pull request waits. Approval is once per
head sha: a force-push re-runs every check in this section.

## 6. Terse messages in the notifier's voice

An outsider's thread is not the project's logbook. The lesson from
doc 24 holds here: every routine event posted in full trains the
reader to ignore the bot. PROPOSED: every agent comment on a
trusted-outsider item renders through one pure function over plain
data, for example `render_terse(event) -> str`, with a fixed
template per event. Each template is one or two short lines: what
happened, and where the detail lives. No findings prose, no
questions, no option lists, no quota or account numbers, no user
paths. No @-mention is needed: the author is notified already.

- review started: `Review started on this head. One comment will
  carry the findings.`
- conflict resolved: `Merged the default branch into this head to
  clear conflicts. Nothing else was pushed.`
- CI approved and running: `Workflows approved and running on this
  head. Results next.`
- review findings: one GitHub review comment, not a worker resume
  (there is no worker session for an outside author): short verdict
  lines plus a pointer to the review record and the derived
  operator-owned ticket. Full prose lives there, not in the thread.
- ready for maintainer merge: `Ready to merge: review approved and
  checks green on this head. A maintainer merges.`
- merged with thanks: `Merged. Thanks for the contribution.`
  (posted by the loop after it observes the maintainer's merge.)
- sent back to the maintainer: `Needs a maintainer: <reason>. Automation
  stops here.` (path-filter hit or red CI at `flow`; the only
  template section 4 may trigger.)

Cap: at most one comment per stage transition and at most six
comments per pull request in total. Further events update only the
review record and the derived ticket. The cap is enforced beside
the renderer (counted in the review record), with tests. Priority
under the cap goes to terminal states: sent-back and ready-for-merge
are always posted, and an earlier non-terminal stage comment is
skipped instead once six are posted.

## 7. Issues from trusted accounts

At `trusted` and above the loop triages like operator-owned issues:
type labels, priority, and milestone are applied directly. At
`known` only, judgment stays with the maintainer: the loop labels the issue as
seen and files a derived triage proposal, but type, priority and
milestone wait. The coordinator proposes (on its wake, docs/29,
from the derived ticket) and a maintainer confirms; the loop
applies them only after confirmation. The list grants visibility at
`known`, not judgment.

## 8. Failure and abuse

- Compromised account: removing or lowering the entry stops all new
  work on the next pass: no new claims, launches, approvals, or
  comments. In-flight runs are not killed by the trust pass itself:
  a run already launched finishes, its queued tracker writes drop
  with reason `trust-revoked`, its direct tracker call sites
  re-check `trust_level` before each write and refuse (exit 1) once
  the level is gone, and the stuck sweep releases the claim at
  the pass end like any claim whose eligibility withdrew.
  Compromise differs from ordinary removal in one respect: for a
  suspected compromise the maintainer additionally freezes the loop
  (`korapy freeze start`) and stops the ticket's live agents
  (`korapy stop REPO N`), because code from a compromised account
  must not keep running to completion.
- Force-pushed head after review: the review record pins the head
  sha, so a new head invalidates the review exactly like our own
  pull requests: merge-ready verdicts withhold until a fresh review
  of the new head, and workflow approval (section 5) re-checks the
  new diff.
- A pull request changing the trust list or the rules: impossible
  for the list (host config outside every clone, section 2). A
  pull request touching repo rules, policy or pipeline files trips
  the section 4 path filter and goes to the maintainer.
- Two conflicting pull requests from one contributor: independent
  items. The loop works the mergeable one; the other waits under
  the normal conflict treatment (`trusted` and above: default-branch
  merge with the comment first; otherwise it waits). One
  contributor's pull request is never merged into another's.
- An outside account not on the list: unchanged, ignored. External
  as today: no pickup, no review, no comment.

## 9. Interface, and the implementing tickets in order

Registry shape: `tracker.trust` is a list of `login:level` strings
(section 2); `trust.max_diff_lines` is an integer (section 5). One
parser beside `syncli._operators` turns the list into
`{login: level}`, reusing the operators' normalization; one pure
`trust_level(author, mapping)` beside `is_external` returns the
level or `""`; one agreement judge beside
`operator_disagreement` covers two projects naming one tracker repo
with different trust maps, read by both the dispatch pass and the
doctor report.

Exit codes: refusal for an account below the gate's level is exit 1
(nothing to do: `ExternalItem`, `board.py`). Malformed trust entries
(unknown level, missing colon, empty login) are exit 4
(configuration error, AGENTS.md), reported by the parser and by the
doctor shape check.

Ordered implementing tickets, with tests (`unittest`, fakes at the
seams: fake forge, fake tracker, fake sandbox; no network, no real
clone of another project):

1. The setting and its parser: `tracker.trust` and
   `trust.max_diff_lines` in the registry, the one `login:level`
   parser beside `syncli._operators`, the `contributors` verbs, the
   doctor `trust:repo` row and shape check, and the agreement judge
   beside `operator_disagreement`, each with unit tests over plain
   data.
2. The derivation and the gates: `trust_level` beside
   `is_external`, consulted by claim, mirror, the ready-made
   policy, reviewer-takeover verdicts, session naming (#1027) and
   workflow approval, plus the `TicketRow.trust` field, with tests
   proving a trusted row passes at its level, an unlisted login
   refuses exactly as today (exit 1), a malformed entry exits 4,
   and a `known`-only triage label lands through the admitted
   direct-call path.
3. Execution and approval: the sandbox, the path filter, the
   diff-size limit, and the forge approval call, with tests proving
   approval happens only at `flow` with a clean filter and a small
   diff on the reviewed head, and everything else records the
   needs-you item.
4. The terse renderer and its call sites: `render_terse` with
   golden tests per template, the per-PR cap, wired to the comment
   paths that write on trusted items, with a test proving no
   template carries findings prose or secrets.
5. The revocation and abuse paths: `trust-revoked` drops, the
   no-new-work rule, the freeze-and-stop rule for compromise (tests
   inject the fake freeze and stop seams, which take their
   implementation as a required argument and fail closed),
   force-push invalidation, conflicting pairs, and the
   unlisted-ignored rule.
6. Docs freshness in the last implementing PR: `configuration.md`
   gains the `tracker.trust` and `trust.max_diff_lines` rows,
   `commands.md` gains the `contributors` verbs and the
   `trust:repo` doctor row, the README gains nothing (no pitch,
   install or quickstart change).

Options:
1. Adopt known/trusted/flow as written (recommended)
2. Adopt known only; defer trusted and flow
3. Keep the manual #1027 route; drop this design
