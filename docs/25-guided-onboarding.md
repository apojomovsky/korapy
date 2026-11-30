# 25: guided onboarding from nothing to a working korapy

Status: design, awaiting maintainer approval. No code ships with this doc.

Today the path from an empty host to a first working agent exists, but
it is scattered: `korapy deps`, `make install`, `korapy init` (or
`korapy new`), `korapy github setup`, the accounts file, `korapy
doctor --fix`, and `korapy launch` each cover one stretch, and the
operator must discover the order, the re-runnable shape of each step,
and which steps are theirs to run by hand. A person meets this as
documentation to read in the right order; an agent meets it as flags
to guess (`--yes`, `--set`, `--plan`) with no machine-readable notion
of "what is done and what is next". Implementation waits for approval
and follows the tickets in section 7.

Conventions: module, verb and file names quoted below were read from
the tree at design time (`init` and `new` writers, `doctor` with
`--fix`, `github setup`, `launch`, `deps`, `prompts`, `korapy.toml`,
`agents.overlay.md`, `docs/01-onboarding.md`, `docs/06-korapy-new.md`,
`docs/guide.md` and `docs/commands.md`). Behaviour not yet implemented
is marked PROPOSED; everything else describes the tree as it stands.

## 0. Scope and non-goals

PROPOSED: one guided verb, `korapy onboard`, that walks one project
from an empty host to readiness (section 2), the same way for a person
and for an agent (section 3), by orchestrating the existing writers
and checks and never adding a second one (section 4), with a test plan
(section 6) and implementing tickets (section 7).

Non-goals: installing software (printed as commands, as `deps` and
`doctor` do today); any outward write by the guide itself (labels, a
board, a remote repository, a ticket: printed for the operator, per
the `init` precedent); multi-host and hub setup (doc 08 owns it);
changing what `init`, `new`, `doctor` or `github setup` write or
check (they stay the single writers); a second profile, prompt or
settings system (docs 10, 01 section 4 and the settings registry
stand); bulk onboarding of several projects in one run (a second
project repeats the project stage against the same ops root, as
`init --ops` does today); a graphical or web walkthrough (the terminal
is the interface, so agents can drive it too).

This design revises nothing in docs 01 or 06. It sequences them.

## 1. The problem

Three gaps, all visible from the existing path.

First, the order is tribal knowledge. Doc 01 section 1 lists the
path, but nothing enforces or reports it: a newcomer who
runs `init` before the accounts file exists, or `launch` before the
labels exist, learns the order from one failure at a time. `doctor`
checks the end state, not the next step.

Second, the person path and the agent path share no shape. A person
gets questions with detected defaults; an agent gets `--yes` and
`--set` on `init` and `new`, but nothing machine-readable says which
stages are done. An agent onboarding headless replays the whole path
blind and parses prose to find what stopped.

Third, the last stretch has no definition of done. `doctor` exits 0
with warnings, yet a fresh project still cannot start an agent: no
default profile is declared (the guide shows the `profile-default`
row failing on a fresh tree), no ticket may exist to launch on, and
the launch command itself stays an explicit operator step with no
bridge from "ready" to "running".

## 2. The guided path: one verb, six stages

PROPOSED: `korapy onboard` takes one project from nothing to ready.
It writes nothing itself. Each stage delegates to the existing writer
or check (section 4); the verb only orders the stages, asks the
stage's questions once, and reports what is done and what is next.

```bash
korapy onboard [--path DIR] [--ops PATH] [--yes] [--set key=value]
  [--plan] [--from STAGE] [--json]
```

Stages, in order. Each stage has a done predicate, recomputed on
every run from the same reads `doctor` makes, so a re-run skips what
holds and resumes where it stopped, with no new state file to drift.

| Stage | What it does | Done when |
| --- | --- | --- |
| `host` | runs the `deps` check, read-only | every required program reports `ok` |
| `install` | prints the install commands for what `host` missed | `korapy` runs from `PATH` (this verb is running, so this stage is done by construction once reached) |
| `project` | runs the `init` writer on an existing clone, or the `new` writer when the directory does not exist yet | `korapy.toml` parses and the host registration points at the clone |
| `accounts` | asks which providers back the agent profiles and where their quota readers come from (doc 02), then prints the accounts-file entries to add | every model in the project's profiles names a provider the accounts file knows |
| `tracker` | prints `korapy github setup` (labels, board, mapping) for the operator to run; never runs it | the labels exist and the board mapping resolves |
| `ready` | runs `doctor --fix` (local, safe, reversible fixes only, per doc 01 section 6), then the read-only `doctor` | `doctor` exits 0 |

The `install` stage looks empty, and that is deliberate: korapy never
installs software on its own (`deps` prints commands; `make
bootstrap` needs only `uv`). Before korapy is installed at all, the
guide is copy-paste shell from the README (clone, `make install`),
which the person runs and which an agent's operator runs once. The
stage exists so `--plan` and `--json` name the whole path from zero,
not so the verb can reach outside the user.

Outward steps are printed, never run. `tracker` prints the exact
`github setup` invocation (and, for a brand-new remote, the `gh repo
create` line `new` prints today); filing the first ticket, when the
project has none to launch on, is printed the same way. This keeps
the `init` precedent (section 3 of doc 01): anything on GitHub is an
outward action the operator runs. An agent driving onboarding runs the
printed commands itself, in its own session, where the decision to
act outward stays visible.

`ready` ends at readiness, not at a running agent. The first launch
stays an explicit operator step: it spends quota other fleets share,
and admission may refuse it (exit 75). `onboard` finishes by printing
the exact launch command for the chosen ticket (`korapy launch REPO
N`, with the profile the `accounts` stage settled), once a startable
ticket exists. When no ticket exists yet, it prints the tracker
command that files one instead, and stops. Done means `doctor` exits
0 and the next command is known, not that an agent is running.

`--plan` prints the stages with their done state and the commands
each pending stage would run, and changes nothing, matching `init
--plan`, `new --plan` and `github setup --plan`. `--from STAGE`
re-enters at one stage (its predicate is still checked first, so a
done stage reports done rather than re-asking). Exit codes follow the
fixed set: 0 when the run advanced something or confirmed readiness,
1 when every stage was already done (nothing to do), 4 on a usage or
configuration error, 3 when a check the guide reads (the tracker
visibility read, the `gh` login read) cannot be reached.

## 3. One shape for a person and an agent

The person and the agent run the same verb and answer the same
questions; only the asking differs.

A person on a terminal gets prompts with detected defaults, the way
`init` asks today: the remote and default branch from the clone, the
test command from the files in the tree, the layout (inline or
`--ops`) and ticket home (public or private) from the forge
visibility read. Every answer is shown before anything is written,
and `--plan` shows what would be written without asking at all.

An agent gets the headless form: `--yes` accepts the detected
defaults, `--set key=value` overrides one, and `--json` reports each
stage as a machine-readable row (`stage`, `state`, `detail`, and the
command to run when the stage is the operator's). No prose parsing:
`done`, `pending-operator` (printed command, waiting on the operator)
and `failed` (with the fix, as `doctor` rows do) are the only states.
`init` already takes `--yes` and `--set` for headless runs, and
`new` takes `--set` with the same meaning; `onboard` passes its own
answers through those flags, so the writers see one input shape
however the answers were collected. (`new` has no `--yes` today;
ticket 2 names whether it needs one or keeps relying on `init`'s.)

Prompts come from built-in templates with named placeholders, as role
prompts do (doc 01 section 4: `{issue}`, `{branch}`, `{overlay}` and
the rest). A project that needs different wording ejects and edits
the template; korapy warns when the built-in template changes after
the ejected copy was taken. Agent-driving prompts (the overlay, the
leak guard terms) are never printed into the project's tracked files
in the split layout: the project stage writes through the same writer
`init` uses, which already confines tracked writes to local git state
there (doc 01 R1).

## 4. One fact, one place

`onboard` adds no second resolver, writer or checker for anything:

- `korapy.toml`, the overlay and the hooks come only from the `init`
  writer (`init.render` and its apply path); `onboard` collects
  answers and passes them as `--set`, `--runtime`, `--cap`,
  `--test-cmd`, `--ops` and `--ops-name`, the flags the writers
  already take. A new project goes through the `new` writer first,
  which itself runs the `init` writer (doc 06).
- readiness comes only from `doctor`: each stage predicate reuses the
  row `doctor` already reports (`deps` rows for `host`, the
  registration rows for `project`, the accounts rows for `accounts`,
  the label and mapping rows for `tracker`). `onboard` never
  re-implements a check the guide then disagrees with.
- outward writes stay with `github setup` and `gh`, run by the
  operator from the printed commands. The guide takes no forge or
  tracker seam of its own.
- profiles stay doc 10's system. The `accounts` stage settles the
  runtime and chain the project wants; whether that lands in
  `korapy.toml` through existing `--set` keys or needs a small
  `init` extension is ticket 3's call, and the ticket may not invent
  a second settings path: one key, one writer.

Private terms (doc 01, layouts) are collected in the project stage
for the split layout, alongside the visibility question, and written
only into the ops root by the same writer. Like `init` output, the
guide's own transcript never carries private terms further than the
session: `--json` rows name stages and commands, never values.

## 5. What changes in the existing docs

In this design's own PR: this doc plus its index row. Nothing else.

When the implementing tickets land, docs freshness (AGENTS.md) applies
as usual, in those PRs, not here:

- `docs/commands.md` gains one `korapy onboard` row (the table test
  in `tests/test_docs.py` fails without it the moment the verb
  exists, so the implementing PR cannot forget it).
- `docs/guide.md` gains a section that walks the six stages; its
  shell blocks are parsed by `tests/test_guide.py`, so every command
  shown must resolve through the real parsers.
- `docs/configuration.md` changes only if a ticket adds a setting;
  the table is generated from the registry, so a new key appears
  there by construction.
- the README changes only if the quickstart changes; if the
  quickstart keeps pointing at the guide, the README stays short and
  the PR says why.

## 6. Testing onboarding

`onboard` is tested the way `init` and `new` are (doc 01 section 7),
with one addition for the guide shape:

- fixture repositories in temporary directories (empty, Python with
  uv, Node, a tree that already has `AGENTS.md` and hooks), plus a
  fixture for each layout (inline and split). Each `--plan` run
  produces golden files; re-running after apply must produce no diff.
- GitHub and the host registration go through fake seams, as
  everywhere else. A refused label or board is exit 1 with the fix
  named, mirroring `github setup`.
- headless runs set `--yes` with `--set` overrides and assert the
  same tree as the answered run. Interactive runs drive a piped stdin
  against the same question set; the recorded answers must render
  the same `--plan` diff.
- resume: stop after each stage (through `--from`) and re-run from
  the top; done stages report done and ask nothing. A full second
  run is exit 1 (nothing to do).
- `--json` rows are asserted as parsed JSON against the stage table:
  every stage named, every state in the closed set, no values where
  commands belong.
- the guide's own prose guard: no shell block in this doc is parsed
  (the parser conformance test covers `guide.md` only), so examples
  here stay illustrative until the implementing PR moves them into
  the guide, where they become tested.

## 7. Tickets, in order

1. The stage model and `--plan`: one pure transition over the six
   stages with done predicates read from the existing checks,
   `--plan` rendering, and the exit-code contract. Tests: golden
   `--plan` on each fixture, re-run idempotence, exit 1 when done.
2. The project stage: answer collection with detected defaults and
   passthrough to the `init` and `new` flags, settling whether `new`
   needs its own `--yes` or keeps relying on `init`'s. Tests:
   headless and piped-stdin runs render the same diff on every
   fixture and layout.
3. The accounts stage: runtime and chain selection through existing
   settings keys, or the smallest `init` extension that keeps one
   writer per key. Tests: profiles resolve, unknown providers refuse
   with the fix named.
4. The tracker and ready stages: printed outward commands, the
   `doctor --fix` delegation, and the closing launch (or file-first)
   command. Tests: fake-seam refusals, first-ticket-missing stop,
   doctor-green gate.
5. `--json` progress rows and the headless contract. Tests: parsed
   row assertions, the closed state set, no values leaked.
6. The guide section, the `commands.md` row, and the README verdict,
   per section 5. Tests: the existing table and parser conformance
   tests cover them; no new tests.

