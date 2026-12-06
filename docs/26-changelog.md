# Release changelog

Status: built: `scripts/changelog.py` and `make changelog` ship the generator, the Unreleased refresh, and the 0.1.0 baseline in `CHANGELOG.md`.

`CHANGELOG.md` is generated from Conventional Commit subjects by
`scripts/changelog.py` (standard library only), in the
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) shape.
`make changelog` regenerates only the Unreleased section; the
maintainer curates the Highlights paragraph above it at release time.

## Why generated

Commit subjects already say what changed for a reader (the
Conventional Commit rule in `CONTRIBUTING.md` requires it), so the
changelog renders that record instead of maintaining a parallel one.
Never hand-edit between the `changelog:generated` markers: the next
`make changelog` replaces that block. Write lasting prose only in a
Highlights paragraph or a design doc.

## Layout

```markdown
## [Unreleased]

### Highlights

No highlights recorded yet.

<!-- changelog:generated:start -->
(generated: sections by type, then one counting line)
<!-- changelog:generated:end -->

## [0.1.0] - 2026-11-30

### Highlights

(The curated 0.1.0 summary, by area.)

<!-- changelog:baseline: <full sha of the last covered commit> -->
<details>
<summary>Full generated list (339 entries from 374 commits, through 2ab12b5)</summary>

(generated: the same sections, frozen at release time)

</details>
```

`update` replaces only the generated block, creating the Unreleased
section (or the file) when missing, and never touches Highlights.
The baseline section is frozen history: regenerate it only by an
explicit `render` for a new version, never through `update`.

## Sections

| Section | Commit types |
| --- | --- |
| Breaking Changes | any type with `!` or a `BREAKING CHANGE` footer, first |
| Added | `feat` |
| Fixed | `fix`, except Security below |
| Security | `fix` with a security scope (`serve`, `gh`), a labelled ticket, or security wording |
| Changed | `refactor`, `perf`, `revert`, anything unshaped |
| Documentation | `docs` |

`test`, `build`, `chore` and `ci` commits never list: they collapse to
one line carrying their count. Each entry is the subject without its
type, then the issue or pull request number. Entries sharing a scope
render under one scope heading once the scope has three or more
entries. Links are relative (`../../issues/N`), so the output carries
no host or owner names.

## Noise folding

One ticket appears once. Merge commits, `Revert "..."` wrappers,
Unreleased-regen commits (`docs(26)` subjects starting with
`regenerate Unreleased ...`, so a reader-facing fix about
regeneration, another scope, or a non-conventional subject still
lists; a breaking-marked regen still folds) and
review-findings follow-ups fold into their ticket's entry and never
list on their own; the ticket's most descriptive breaking commit
represents it when the ticket has one, else its most descriptive
commit. A ticket with only review-flavored commits still appears
once (its work is real), while a ticket with only merge commits,
only `Revert "..."` wrappers, or only regen commits lists nothing
(none carries a reader-facing change of its own). Folding regens
keeps the generator convergent: committing a regen never
invalidates the file it just wrote.

## Ranges and determinism

`render` reads `--from REF` to `--to REF` (both default to the full
history). `update` defaults `--from` to the last tag, else to the
`changelog:baseline` boundary recorded in the file, so Unreleased
always covers exactly what no release covers yet. The output is a pure
function of the input commits and flags: the same range renders the
same file, which `tests/test_changelog.py` pins.

## Security scopes

`--security-scope S` (repeatable) replaces the default list;
`--security-ticket N` (repeatable) labels individual tickets.
`make changelog` uses the defaults. No GitHub calls are made: ticket
labels come only from these flags.
