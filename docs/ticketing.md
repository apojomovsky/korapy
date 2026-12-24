# Ticketing

Short rules for filing tickets, each grown from an incident: when an
incident exposes a gap, the fix ships its rule and its check together.
Lint a draft file or an open issue with `korapy ticket lint
[--repo R] [--json] FILE|N` (exit 0 clean, 1 findings, 3 tracker
unreachable, 4 usage error; a number needs `--repo owner/name`). The
same checks run as the advisory `ticket-lint` doctor row over R2, R3
and R5; a pure R3 confirmation (a proper `Depends on` line and nothing
else) never flags the row.

The supported dependency syntax is one line containing `Depends on`
naming the ticket refs, for example `Depends on: example/demo#12`.
Only that line creates a dependency; every other wording is prose,
even when it names a ticket.

Before filing: lint the draft by hand (`korapy ticket lint [--repo
R] FILE`) and refuse to file while R1 fires; fix or reword the rest
first. Nothing in the tool files issues, so no verb runs this check;
it is a must-do step for every filer. When the tool learns to file
issues, that path wires in `refuses()` (R1 refuses, exit 4); a guard
test pins the seam create-free until then.

## R1 privacy

Incident: a ticket body carrying real quota percentages was refused,
because the repository is public and forbids deployment-tied numbers.
Rule: no email addresses, home paths, IP addresses, host names,
account handles naming anyone but the repository owner, or quota or
usage percentages tied to a deployment. Host names count only under
private suffixes (`local`, `lan`, `home`, `internal`, `intranet`,
`corp`, tailnet `ts.net` names); any other hostname reads as prose
the check cannot tell from a word, so keep those out by hand. Quota
or usage percentages count only when at most 12 characters on the same
line separate the number and the keyword, in either order (as in
`quota at 87%`). The window is deliberate: a percentage further out
reads as prose the check cannot tie to a deployment, so a longer
phrasing (`usage is currently at about 87%`) passes the check, and you
reword it by hand.
Handles inside fenced code or inline code never count (a decorator in
pasted code is not a mention). Every other R1 kind, a quota percentage
included, fires inside fenced code and inline code too: a leak in a
fence is still a leak. Check: the R1 lint finding;
never file while it fires.

## R2 refs

Incident: a pull-request number written as a bare issue reference was
taken for an issue dependency, so the ticket read as blocked by
something that was never an issue. Rule: a bare `#N` must name an
issue; a pull request reads `PR N`. Check: the R2 lint finding, which
resolves every bare ref through the tracker and flags pulls and
missing numbers.

## R3 dependencies

Incident: a sentence read like a dependency the tool never created, so
nobody could tell what blocked the ticket. Rule: dependency wording
(`depends on`, `blocked by`, `blocks`, `after`, `requires` followed by
`#N`) is listed so the author confirms each one is real; only the
`Depends on` line above creates a dependency. Check: the R3 lint
finding, read through the same `depends_on` resolver the gate uses.

## R4 acceptance

Incident: a ticket with no acceptance criteria and open TODOs started
work nobody could verify as done. Rule: the body carries acceptance
criteria and no unfinished-work markers (`TODO`, `FIXME`, `XXX`,
`HACK`, `TBD`, `WIP`, any case). Acceptance and markers inside fenced
code or inline code never count (a pasted snippet is neither criteria
nor unfinished work). Check: the R4 lint finding.

## R5 pickup

Incident: a well-formed ticket without labels or a milestone sat
unpicked with no message to the author, because the loop silently
ignores it. Rule: the type (`bug` or `enhancement` label), a
`priority:*` label and a milestone are all present. Check: the R5 lint
finding, which names each missing piece.

## R6 terms

Incident: tickets agents filed called the maintainer `the human`, so
the habit spread through the product's own words. Rule: a ticket body
calls the person `the maintainer`, never `the human` (or `a human`).
Check: the R6 lint finding, which flags the article `the` or `a`
directly followed by the word `human`, except before `readable`,
`view` or `factor` (`human-readable` output and the printed `human
view` name no person).
