# 31: trusted outside contributors

Status: design, awaiting maintainer approval (no product code ships with this doc).

Today every item whose author is not an operator, or which comes
from a fork, is external: sticky, read-only, unclaimable, its queued
writes dropped by the mirror pass, and skipped by the ready-made
policy. That is the safe default, and it stays. But it also means a
helpful outsider's issue or pull request can never join the agents'
workflow: a person must re-file or copy it before the loop will look
at it. This design adds the narrow exception: a per-account trust
list with levels, so named outside accounts join the workflow at an
explicit level, and every message the agents post back on their items
stays terse.

Conventions: module and function names quoted below were read from
the tree at design time (`board.py` with `is_external`,
`ExternalItem` and `AGENT_FIELDS`; `syncli.py` with `repo_operators`,
`_operators` and `operator_disagreement`; `mirror.py` with `_ops_for`
and the `mark_dropped("external")` path; `policies.py` with
`_selectable`; `eligibility.py` with `TicketRow`; `tracker.py` with
`comment`; `settings.py` with its registry; doc 04 section 2 with
the eligibility contract; doc 22 section 5 with the read-only
external rule; doc 24 with the lesson that a chatty bot is worse
than none). Behaviour not yet implemented is marked PROPOSED;
everything else describes the tree as it stands.

## 0. Scope and non-goals

PROPOSED: the trust list's shape and where it is configured
(section 1); its levels and what each level unlocks (section 2);
the one derivation every gate reads (section 3); the terse-message
rule for agents writing on trusted-outsider items (section 4); the
revocation rule (section 5); and the implementing tickets in order
(section 6).

Non-goals: changing what an operator is (`tracker.operators` and
its repo-owner fallback stand; trust never edits that meaning);
auto-trust by history, label or bot (every entry is hand-written);
a second external flag or a second operators resolver (one fact,
one place); inbound replies from outsiders (the loop posts outward
only); changing who merges (a maintainer merges; the loop's merge
step keeps its own switch); fork-branch safety beyond the existing
rules (the loop never pushes a branch itself, doc 22, and the merge
step refuses fork pull requests, the `fork` check in `merge.py`: a
maintainer merges those by hand; trusted author or not, both stand).

Relation to the pipeline docs: doc 04 owns the eligibility
contract this design extends with one field; doc 22 owns the
mechanical stages, which gain no new stage here; doc 24 owns the
maintainer channel, which this design only cites for its terseness
lesson and never sends through.

## 1. The list: per repo entry, keyed by account, hand-written

PROPOSED: one new per-`[[repo]]` setting beside `tracker.operators`,
named `tracker.trust`: a list of `login:level` strings, for example
`tracker.trust = ["alice:work"]`. The login is a tracker account;
matching is case-insensitive, the same membership rule the sync and
mirror steps decide on. The level names are fixed by section 2; an
unknown level, a missing colon, or an empty login is a configuration
error (exit 4), reported by `korapy doctor` shape-checking the
entries, never by reaching the network.

Why per repo entry: trust is granted in a repository's context, not
globally. An account trusted to report bugs against one tracker
repo is not trusted against every repo the host drives. Least
privilege falls out of the placement: each entry lists only the
accounts its project means to admit there.

Why a plain list of `login:level` strings and not a table: the
settings registry resolves scalar and list keys through the one
resolver with layering and provenance; a nested table would need a
second parsing path for one setting. One parser, beside
`syncli._operators`, turns the list into `{login: level}`; every
reader below goes through it.

Agreement: two projects naming one tracker repo must agree on the
trust map for that repo, the same way they must agree on operators
today (`operator_disagreement` is the one judge there). PROPOSED: a
sibling pure judge over the same claims shape, and the dispatch
pass and the doctor report both read through it. A shared repo with
different trust maps is a problem naming both projects, the repo
and the disagreement, and the pass refuses instead of driving half
the fleet under one trust and half under another.

## 2. Levels: three, each unlocking exactly one more gate

PROPOSED: exactly three levels. More levels would relitigate every
gate per level; fewer cannot separate "look at this" from "work on
this" from "take this over the line".

- `report`: the item joins the board like an operator's for
  reading and triage. The loop may label it, file derived tickets
  from it, and post terse status comments (section 4). No claim,
  no worker or reviewer launch on the item itself, no status or
  agent writes.
- `work`: everything `report` allows, plus the claim and the
  worker and reviewer launches, with the agent and status writes
  they need. A linked pull request from that author joins the
  reviewer-takeover and red-CI send-back verdicts. The loop still
  never pushes to a fork branch: fixes land on a project branch,
  and the merge step keeps its own switch.
- `land`: everything `work` allows, plus the merge-ready verdicts
  treat the item like an operator's, so an approved green pull
  from that author may take the loop's merge step where the
  project enabled it. A maintainer merging by hand is unchanged.

What is deliberately not a level: commenting alone. Comments are
the cheapest write and the noisiest, so they are bound to the
terse rule at every level instead of sold separately.

## 3. One derivation, read at the three gates that refuse today

Three places refuse external items today, and all three must agree
on trust or the feature silently half-works: the claim path, where
`claim`, `refresh_claim` and the agent/status `enqueue` raise
`ExternalItem`, while `release` clears the held claim and drains
silently on an external item, never raising, and `adopt_claim`
returns False; the mirror pass, which marks queued writes dropped
with reason `external`; and the ready-made policy, whose
`_selectable` returns False for `row.external`. PROPOSED: one pure
helper beside `is_external`, for example `trust_level(author,
mapping)`, returning the level name or the empty string, with the
mapping from section 1's single parser. Each gate consults it with
the item's author and the repo's trust map before refusing, at its
own minimum level: the claim path admits `work` and above
(claiming is work; `release` and `adopt_claim` keep their no-raise
behaviour at every level, which is what lets section 5 drain
in-flight runs); the mirror admits `work` and above (the outbox
carries only agent/status writes, which exist only with worker and
reviewer launches, while `report`-level labels and terse comments
bypass the outbox through direct tracker calls admitted at
`report` at their call sites); the ready-made policy selects
`work` rows and above (selection leads to a claim; `report` rows
stay readable and triageable but never selectable for start).
Anything below the gate's level refuses exactly as today, with the
same exit codes and the same drop reasons (a revoked write drops
as `trust-revoked`, section 5, so the journal tells it apart from
`external`).

The `TicketRow` contract in doc 04 section 2 gains one PROPOSED
plain-data field, for example `trust: str`, carrying the level
name or the empty string, so project policies see what the gates
see and the ready-made policy selects trusted rows at the level's
permitted kinds. This is a public interface change, which is why
this design waits for approval before any ticket implements it.

Nothing is stored sticky. The `external` bit stays sticky once
set, but trust is evaluated live from the resolved config on every
pass. Revocation (section 5) therefore needs no migration and no
backfill: the next pass simply reads a smaller map.

## 4. Terse messages: what agents may post on a trusted item

An outsider's thread is not the project's logbook. The lesson from
doc 24 holds here: every routine event posted in full trains the
reader to ignore the bot. PROPOSED: every agent comment on a
trusted-outsider item renders through one pure function over plain
data, for example `render_terse(event) -> str`, with a fixed
template per event (claimed, started, findings-ready, sent back,
merged, released). Each template is one or two short lines: what
happened, and where the detail lives (the derived
operator-owned ticket, the review record, the check run). No
findings prose, no questions, no option lists, no quota or account
numbers, no user paths. The loop posts at most one comment per
stage transition; a second event in the same stage edits nothing
and posts nothing.

Full findings go where they already go: the derived ticket the
triage step files in the project's own tracker, the review record,
the outcome. The outsider's thread carries only the pointer.

## 5. Revocation: immediate for new work, gentle for in-flight work

Removing an entry, or lowering its level, takes effect on the next
pass: new claims and new launches consult the smaller map and
refuse. In-flight runs are not killed: a worker already launched
finishes its run, because killing it mid-write strands more state
than it saves. But its further tracker writes drop with reason
`trust-revoked`, and the stuck sweep releases the claim at the
pass end like any claim whose eligibility withdrew. Lowering
`land` to `work` mid-flight only withholds the merge verdict; the
run itself continues.

## 6. Implementing tickets, in order

1. The setting and its parser: `tracker.trust` in the registry,
   the one `login:level` parser beside `syncli._operators`, the
   doctor shape check, and the agreement judge beside
   `operator_disagreement`, each with unit tests over plain data.
2. The derivation and the three gates: `trust_level` beside
   `is_external`, consulted by claim, mirror and the ready-made
   policy, plus the `TicketRow.trust` field, with tests proving a
   trusted row passes and an unlisted login refuses exactly as
   today.
3. The terse renderer and its call sites: `render_terse` with
   golden tests per template, wired to the comment paths that
   write on trusted items, with a test proving no template
   carries findings prose or secrets.
4. The revocation path: `trust-revoked` drops, the no-new-claims
   rule, the in-flight finish, with tests for removal and for
   lowering mid-flight.
5. Docs freshness in the last implementing PR: `configuration.md`
   gains the `tracker.trust` row, `commands.md` gains nothing (no
   verb changes), the README gains nothing (no pitch, install or
   quickstart change).
