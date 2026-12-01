# Releases: milestones, versioning and release policy

Status: design: the release policy and milestone map; no product code ships with this doc.

How the project versions its releases, what each milestone means, what
must hold before a release is cut, and how the dispatch loop and the
priority labels steer work toward the next release.

## Versioning

Releases follow semantic versioning, cut as tags named `vMAJOR.MINOR.PATCH`
(for example `v0.2.0`). While the major version is zero the project is
pre-1.0, so the minor line carries the breaking changes:

- A minor release (for example `v0.2.0` to `v0.3.0`) may break: flags,
  config keys, store schemas and command output can change, and the
  changelog says so under that release.
- A patch release (for example `v0.2.0` to `v0.2.1`) only fixes: it
  changes no interface and adds no behavior, so it is safe to take
  without reading anything first.

## Milestones

Each minor line has a milestone carrying the work that release must
contain. The table below is generated from the tracker by
`scripts/gen_releases_table.py`: the doc never hand-copies a due date
or a count, so rerun that script whenever a milestone opens, closes,
retitles, or gains a due date. The counts are a snapshot, not a scope:
issues close and move every day.

<!-- releases-table:start -->
Counts as of 2026-12-01.

| Milestone | Scope | Due | Open | Closed |
| --- | --- | --- | --- | --- |
| `v0.2.0 Safe and cheap` | safe and cheap passes | 2026-12-07 | 29 | 0 |
| `v0.3.0 Visible` | the visible dashboard | 2026-12-14 | 16 | 0 |
| `v0.4.0 Self-driving` | the self-driving loop | 2026-12-28 | 11 | 0 |
| `v0.5.0 Onboard and extend` | onboarding and extension | 2027-01-18 | 2 | 0 |
| `Housekeeping` | cleanup riding along | none | 49 | 0 |
<!-- releases-table:end -->

What each milestone means:

- `v0.2.0 Safe and cheap`: security fixes, GitHub cost and budget,
  stability of the pass, safe git flow. Its gate also requires the
  release tooling and the changelog to exist.
- `v0.3.0 Visible`: the web dashboard redesign
  ([27-web-ui-redesign.md](27-web-ui-redesign.md)): the data sections,
  the new interface, the switch-over, and the visual QA pass.
- `v0.4.0 Self-driving`: the loop owns the pipeline
  ([22-loop-owns-the-pipeline.md](22-loop-owns-the-pipeline.md)), plus
  the coordinator wake, conflict-free flow, the notifier, focus, and
  project shares.
- `v0.5.0 Onboard and extend`: guided onboarding, the usage and quota
  interface ([23-usage-and-quota.md](23-usage-and-quota.md)), the TUI
  ([20-tui-dashboard.md](20-tui-dashboard.md)), integration tests
  ([21-integration-tests.md](21-integration-tests.md)), and the hub
  between passes.
- `Housekeeping`: low-severity review findings and cleanup. It has no
  release of its own and no due date: an item rides along with the next
  release that touches the same files.

## The release gate

Before a release is cut, all four hold:

1. Every issue in the milestone is closed or explicitly moved. A move
   leaves a comment on the ticket saying where it went and why, so the
   milestone history explains itself.
2. `make check` is green on the tagged tree: the format check, the type
   check, and the suite on every supported Python.
3. The changelog carries a section for the release, opening with a
   Highlights paragraph that says what changed and why, in the order a
   reader upgrading cares about.
4. The release tooling runs with `--dry-run` first, and the dry run is
   clean, before the real run.

## Cadence

- An intermediate release closes each versioned milestone: when the
  gate above holds for a milestone, that milestone ships as its minor
  version.
- A patch release fixes a released version: it branches from that
  version and carries only the fix, never new behavior.
- Hotfix flow: branch from the tag, fix, release the patch, then merge
  the branch back so the fix is not lost on the main line.
- Never: no release from a dirty tree, and no force-moved tag. A tag
  that went out wrong stays where it is; the fix is a new release.

## Priority labels

The labels carry the triage rank, highest first, and the bootstrap set
in the tracker defines their meanings:

- `priority:high`: a correctness bug, a broken gate, a privacy leak, or
  a flaky test.
- `priority:normal`: a feature.
- `priority:low`: cleanup or docs.
- `priority:backlog`: someday, when nothing else waits.
- A bare `low` label predates the `priority:` prefix and is ignored
  by the loop: `priority_of` in `src/korapy/github/tracker.py` only
  reads `priority:` labels, so a ticket carrying only bare `low`
  parses as unprioritized. Retriage such tickets to `priority:low`;
  new tickets always use the prefixed form.
- `priority:urgent` is the maintainers' alone: handled first, set only
  by a maintainer.

A ticket enters a milestone through triage, which sets all four: the
type, the priority, the milestone, and the dependencies. Work missing
any of the four waits untriaged; a ticket whose scope changes gets a
comment saying what moved, and the release's Highlights paragraph notes
it, so the changelog matches what shipped.

## How the loop works the milestones

The loop orders this project's start requests milestone first (see
`eligibility.milestone_first` in
[`configuration.md`](configuration.md) and the ordering section of
[`04-dispatch-loop.md`](04-dispatch-loop.md)): the earliest due
milestone first, then priority within it, then repository and ticket
number. Priority still decides what matters, but only inside the
release the loop is driving toward.

An urgent fix jumps that order through the focus feature, when it
exists. Until then a maintainer marks the ticket `priority:urgent` or
moves it to the earliest due milestone, and the next pass picks it up
first.

## The first release

The first release is a baseline pre-release, `v0.1.0`, cut once the
release tooling and the changelog have merged: it proves the machinery
before any milestone depends on it. Then `v0.2.0` ships at the end of
its milestone, through the gate above, and the cadence takes over from
there.
