# 25: getting started from nothing to a working korapy

Status: design, awaiting maintainer approval (no product code ships with this doc).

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

This doc sequences docs 01 and 06; it revises nothing in them. Doc 01
stays the layout reference (inline versus split, R1 to R7). Doc 06
stays the `new` reference. The guide stays the operator's manual and
points here for the first run. One canonical path: a newcomer reads
this doc, an implementer builds its tickets, and the guide links both.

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

## 1. What korapy cannot do for you

Read this first, so no step surprises. The guide never does these;
the operator does, once, by hand:

- create the repository (on the forge or on disk) and the local clone;
- create the bot or machine account, if the project uses one;
- run `gh auth login` (or store the token where `gh` reads it);
- approve the unit install (`drive install-timer` writes user units
  and reloads the manager: that is an explicit yes, never a default);
- grant the token the scopes the chosen tracker mode needs;
- spend quota: the first launch is always an explicit operator step.

Everything else the guide either runs (local, reversible writes
through the existing writers) or prints (outward commands the
operator runs, per the `init` precedent in doc 01 section 3).

## 2. The guided path: one verb, eleven stages

PROPOSED: `korapy onboard` takes one project from nothing to ready.
It writes nothing itself except its own progress file (section 4).
Each stage delegates to the existing writer or check; the verb only
orders the stages, asks each stage's questions once, and reports what
is done and what is next.

```bash
korapy onboard [--path DIR] [--ops PATH] [--answers FILE]
  [--yes] [--set key=value] [--plan] [--from STAGE] [--json]
```

Ask, then verify. For everything the flow needs from the person (a
token, a repository name, a project number, a runtime login) the
prompt says what it is, why it is needed, where to get it, and how to
supply it: typed at a hidden prompt, or read from the environment or
an answers file, never pasted into a shell history or a log. Then the
stage verifies it with a read-only call and prints one plain
confirmation or one plain failure with the fix. No stage proceeds on
a failed check.

Rerunning is safe and resumable. Every stage has a done predicate,
recomputed on every run from the same reads `doctor` makes; progress
is also recorded in the ops root (section 4), so an interrupted run
resumes where it stopped. `--plan` shows what is done, what is next,
and what each pending stage would change, and changes nothing,
matching `init --plan`, `new --plan` and `github setup --plan`.
`--from STAGE` re-enters at one stage (its predicate is still checked
first, so a done stage reports done rather than re-asking).

Stages, in order. One row per stage: what it asks, what it checks,
the confirmation line, and the failure with its fix.

| Step | Asks | Checks | OK line | Failure and fix |
| --- | --- | --- | --- | --- |
| `host` | nothing | `deps` check: programs from `system-deps.toml`, versions, the Python | `host: ok (N programs, python X.Y)` | `host: missing P` plus the printed install command |
| `install` | nothing | `korapy` runs from `PATH` | `install: korapy V ready` | `install: not on PATH` plus the printed `uv tool install` line |
| `github` | login; token via `gh` (never pasted) | read-only `gh auth status`; scope read against the chosen mode; repo visibility read | `github: connected as <login>, scopes ok for board mode` | `github: no login, run gh auth login`; `github: token lacks project scope, grant it, then re-run` |
| `tracker` | issues-only (default) or board (section 5, Q1) | labels exist; board mapping resolves; fields match doc 11 | `tracker: issues-only, labels ok` or `tracker: board N mapped, fields ok` | `tracker: <what> refused` plus the printed `korapy github setup` line and the hand steps |
| `runtime` | muse (default) or omp (section 5, Q3); model choice | runtime login present; model pinned; quota reader read-only probe of remaining allowance | `runtime: muse logged in, model M pinned, N pct allowance left` | `runtime: not logged in, run <login>`; `runtime: quota spent, wait or switch provider` |
| `project` | path, layout, visibility, test command, prompts | `init` writer on a clone, `new` writer on a missing dir; `korapy.toml` parses; registration points at the clone | `project: korapy.toml parses, host registration ok` | `project: <row> failed` plus the `init`/`new` fix line |
| `sizing` | host budget, role costs, per-project ceiling and share | settings parse: `agents.cap` against the host budget; role costs priced (doc 09) | `sizing: ceiling C of host budget B, roles priced` | `sizing: ceiling C exceeds budget B, lower agents.cap` |
| `daemon` | explicit approval to install units (never a default) | `drive install-timer` writes the user units, reloads the manager, enables the timer | `daemon: timer enabled, gap N s` | `daemon: approval missing, run the printed install-timer line` |
| `dryrun` | nothing | `drive --plan`, read-only; each line explained in the guide words | `dryrun: plan clean, K candidate(s)` | `dryrun: <blocker>` plus the named fix; nothing starts |
| `first` | ticket number, or file-first when none exists | ticket exists and is startable; prints the exact `launch` line | `first: launch line printed for REPO#N` | `first: no startable ticket` plus the printed file-first command |
| `stop` | nothing | hooks and registration `init` wrote still present | `stop: undo lines printed (uninit, pause, freeze)` | none, print-only: nothing runs until the operator runs it |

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

`ready` is the whole run's end, and it ends at readiness, not at a
running agent. The first launch stays an explicit operator step: it
spends quota other fleets share, and admission may refuse it
(exit 75). `onboard` finishes by printing the exact launch command
for the chosen ticket (`korapy launch REPO N`, with the profile the
`runtime` stage settled), once a startable ticket exists. When no
ticket exists yet, it prints the tracker command that files one
instead, and stops. Done means `doctor` exits 0 and the next command
is known, not that an agent is running.

The `stop` stage prints the undo lines beside the launch line, so the path
is reversible from the start: `korapy uninit [--plan]` removes the
hooks and the registration `init` wrote; an operator pause stops
starts (`drive` reports the pause and exits 1); `korapy freeze start`
holds the loop until the named tickets close. Undo is read-only
printing until the operator runs it.

Exit codes follow the fixed set: 0 when the run advanced something
or confirmed readiness, 1 when every stage was already done (nothing
to do), 4 on a usage or configuration error, 3 when a check
the guide reads (the tracker visibility read, the `gh` login read)
cannot be reached. There is deliberately no exit 2: neither
delegated writer serializes local contention (`init` defines no race
path; `new` returns its race code only for the remote-create race),
so two concurrent runs converge by re-checking predicates
(section 4) instead of electing a loser. Exit 75 never comes from
`onboard` itself: it spends no quota and starts no agent, so
admission has nothing to refuse; 75 surfaces only from the printed
launch line the operator runs next.

## 3. One shape for a person and an agent

The person and the agent run the same verb and answer the same
questions; only the asking differs.

A person on a terminal gets prompts with detected defaults, the way
`init` asks today: the remote and default branch from the clone, the
test command from the files in the tree, the layout (inline or
`--ops`) and ticket home (public or private) from the forge
visibility read. Every answer is shown before anything is written,
and `--plan` shows what would be written without asking at all.

An agent gets the headless form: `--answers FILE` supplies every
answer up front from one machine-readable file (non-secret answers;
secrets arrive via the environment or a hidden prompt, never in the
file), `--yes` accepts the detected defaults, `--set key=value`
overrides one, and `--json` reports each stage as a machine-readable
row (`stage`, `state`, `detail`, and the command to run when the
stage is the operator's). No prose parsing: `done`,
`pending-operator` (printed command, waiting on the operator)
and `failed` (with the fix, as `doctor` rows do) are the only states.
Section 5 names the key that closes each branch headless; the model
pin is the one branch with no closed key yet (asked until ticket 3).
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
  registration rows for `project`, the accounts rows for `runtime`,
  the label and mapping rows for `tracker`). `onboard` never
  re-implements a check the guide then disagrees with.
- outward writes stay with `github setup` and `gh`, run by the
  operator from the printed commands. The guide takes no forge or
  tracker seam of its own.
- profiles stay doc 10's system. The `runtime` stage settles the
  runtime and chain the project wants; whether that lands in
  `korapy.toml` through existing `--set` keys or needs a small
  `init` extension is ticket 3's call, and the ticket may not invent
  a second settings path: one key, one writer.

Progress is recorded in the ops root, as the ticket requires: one
JSON file beside `korapy.toml` records each stage's state. The
recomputed predicates stay authoritative: a re-run skips a recorded
stage only while its predicate still holds, otherwise it re-runs the
stage and repairs the file. The file is a cache, ignored by git and
deletable at any time; deleting it forces re-checks, never damage.
This is the deliberate exception to "no new state file": resume
across sessions needs one place, and the predicate rule keeps it from
drifting.

Concurrency follows the writers. `onboard` takes no lock of its own
and defines no exit 2: two runs re-check the same predicates, and
the idempotent writers converge them. Two runs with the same answers
write the same bytes; two runs with different answers meet the
writers' own refusals (a conflicting `[[repo]]` entry is exit 4),
and a mixed tree is repaired by re-running with one answer set,
since every predicate is rechecked. Progress writes are atomic
(temporary file plus rename), so an interleaved write cannot corrupt
the file, and a stale `done` is repaired by the predicate rule above.

Private terms (doc 01, layouts) are collected in the project stage
for the split layout, alongside the visibility question, and written
only into the ops root by the same writer. Like `init` output, the
guide's own transcript never carries private terms further than the
session: `--json` rows name stages and commands, never values.

## 5. Branches, not noise

Each choice below is one question with a recommended default, the
place that states the consequence, and the key that closes it
headless. Unused branches never appear: a `--plan` or `--json` run
names only the branch taken, and headless runs close every decided
branch with `--set` keys, so no prompt fires when everything is
supplied, except the model pin (Q3), which stays asked until
ticket 3 settles its key.

- Q1. Tracker: issues-only (default) or a project board? Issues-only
  needs no scope beyond reading issues; board mode needs the project
  scope and a owner who can create fields (consequence: section 2
  `tracker` row; fields: doc 11). Closed by `--set
  tracker.variant=issues|board` (answers-file key `tracker`).
- Q2. Projects: one (default) or several? One run onboards one
  project; a second project repeats the project stage against the
  same ops root as `[[repo]]` entries (consequence: doc 01 R7 and
  `tracker.repo` per entry). There is no multi-project key: the
  branch is closed by invocation scope (one run, one project). Bulk
  onboarding in one run is a non-goal (section 0).
- Q3. Runtime: muse (default) or omp? The default follows the
  project's profile; with no profile yet it is muse (consequence:
  doc 03 for the adapter, doc 02 for the quota reader). The runtime
  choice is closed by `--runtime muse|omp` (the existing `init`
  flag; answers-file key `runtime`). The model pin has no closed key
  yet: until ticket 3 settles whether it travels through existing
  `--set` keys or needs a small `init` extension (section 4), it is
  exempt from the no-prompt claim and stays an asked question.
- Q4. Policy template: minimal (default) or a language template?
  The default writes the smallest policy that passes `doctor`; a
  named template scaffolds more (consequence: doc 06 template
  list). Closed by `--set template=<name>` on the `new` path.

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
  the same `--plan` diff. `--answers FILE` runs assert the same tree
  again with no prompt fired, except the model pin (section 5, Q3),
  which stays asked until ticket 3 closes its key.
- resume: stop after each stage (through `--from`) and re-run from
  the top; done stages report done and ask nothing. A full second
  run is exit 1 (nothing to do). Deleting the progress file forces
  re-checks and must still end done.
- `--json` rows are asserted as parsed JSON against the stage table:
  every stage named, every state in the closed set, no values where
  commands belong.
- the guide's own prose guard: no shell block in this doc is parsed
  (the parser conformance test covers `guide.md` only), so examples
  here stay illustrative until the implementing PR moves them into
  the guide, where they become tested.

Each pitfall from real onboardings is a named test case, not prose:

- a board that already exists with different fields: fixture board
  with a renamed field behind the fake tracker; the run must refuse
  with the adopt-or-fix line, never silently use the wrong field.
- a token without the project scope: fake `gh` auth listing scopes
  without it; the `github` stage must fail naming the grant.
- a muse default model that differs from the pin: fake runtime
  reporting default M1 against profile pin M2; the `runtime` stage
  must refuse and name `profile set`.
- an agent launched without a model: profile resolution yielding no
  model; the printed launch line must be withheld and the fix named
  (exit 4), never a bare `launch` that fails later.
- a quota window nobody knew was nearly spent: fake quota reader at
  98 pct with a short reset; the `runtime` stage must warn and the
  `first` stage must withhold the launch line until it clears.
- a loop pass spending the whole request budget on a large board:
  fake paged board of 500 items with a call counter; the `dryrun`
  stage must show the pass staying within `board.add_per_pass`,
  `board.status_per_pass` and `drive.pulls_max_calls`, and the
  summary line must count the listing calls.
- a coordinator that must survive a reboot: fake manager asserting
  `install-timer` writes user units, reloads, and enables the timer
  with the baked gap; the `daemon` stage must refuse without
  explicit approval.
- `/tmp` cleaned under the tooling: no stage writes outside the
  clone, the ops root or the state dir; a run with an emptied
  `TMPDIR` must still resume from the ops-root progress file.

## 7. Tickets, in order

1. The stage model and `--plan`: one pure transition over the eleven
   stages with done predicates read from the existing checks,
   `--plan` rendering, the progress file, and the exit-code contract
   (0/1/3/4; never 2 or 75). Tests: golden `--plan` on each fixture,
   re-run idempotence, exit 1 when done, concurrent same-answer runs
   converging with no loser. GitHub calls: none.
2. The `host`, `install` and `github` stages: read-only probes
   (`deps` rows, `PATH` check, `gh auth status` plus the scope and
   visibility reads). Tests: fixtures with missing programs, a fake
   `gh` refusing auth and omitting the project scope. GitHub calls:
   `gh auth status` and one repository visibility read, both
   read-only; failures are exit 3 (unreachable) or exit 1 with the
   fix, never a write.
3. The `tracker` stage: issues-only versus board, provision-or-adopt
   through the printed `github setup` line, field comparison against
   doc 11. Tests: board-exists-with-different-fields and
   token-without-scope fixtures from section 6. GitHub calls: none
   by the guide itself; the printed `github setup` line owns the
   label, board and mapping writes when the operator runs it.
4. The `runtime` stage: muse versus omp selection, model pin,
   read-only quota probe. Tests: default-model-differs, no-model,
   and nearly-spent-quota fixtures from section 6. GitHub calls:
   none.
5. The `project` stage: answer collection with detected defaults and
   passthrough to the `init` and `new` flags, settling whether `new`
   needs its own `--yes` or keeps relying on `init`'s. Tests:
   headless, `--answers FILE` and piped-stdin runs render the same
   diff on every fixture and layout; the no-prompt assertion covers
   every branch with a closed key (section 5), with the model pin
   exempt until ticket 3. GitHub calls: none by the
   guide; the printed `gh repo create` line owns the remote create.
6. The `sizing`, `daemon` and `dryrun` stages: `agents.cap` against
   the host budget, `install-timer` behind explicit approval,
   `drive --plan` explained line by line in the guide's words.
   Tests: over-budget ceiling refused, timer-installed and
   approval-missing fixtures, reboot-survival and budget-cap
   fixtures from section 6. GitHub calls: none.
7. The `first` and `stop` stages, `--json` rows and the headless contract:
   printed launch or file-first line, the `stop` row's printed undo lines,
   parsed row assertions, the closed state set, no values leaked.
   Tests: no-startable-ticket stop, `--json` schema assertions.
   GitHub calls: none.
8. The guide section, the `commands.md` row, and the README verdict,
   per section 8. Tests: the existing table and parser conformance
   tests cover them; no new tests.

## 8. What changes in the existing docs

In this design's own PR: this doc plus its index row, plus the
`DocsIndex` guard test that keeps every numbered doc visible. That
test is test-only code, not feature code: the ticket's "no code"
means no shipped behaviour, and the guard is the exception the
review accepted, recorded here so a strict scope reading does not
flag it.

When the implementing tickets land, docs freshness (AGENTS.md) applies
as usual, in those PRs, not here:

- `docs/commands.md` gains one `korapy onboard` row (the table test
  in `tests/test_docs.py` fails without it the moment the verb
  exists, so the implementing PR cannot forget it).
- `docs/guide.md` gains a section that walks the eleven stages; its
  shell blocks are parsed by `tests/test_guide.py`, so every command
  shown must resolve through the real parsers. The `drive --plan`
  lines get their line-by-line explanation there, tested the same
  way.
- `docs/configuration.md` changes only if a ticket adds a setting;
  the table is generated from the registry, so a new key appears
  there by construction.
- the README changes only if the quickstart changes; if the
  quickstart keeps pointing at the guide, the README stays short and
  the PR says why.

Options:
1. progress file in ops root (recommended)
2. predicates only, no new state file
3. `new` gains `--yes` for headless runs
4. `new` keeps relying on `init --yes`
