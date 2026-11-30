# 23: a tool-agnostic usage and quota interface that knows models

Status: design, awaiting maintainer approval. No code ships with
this doc. It designs one usage and quota interface that every tool
reports through and every gate reads from, with quota states keyed
by model family (AR-20) and spend attributed per ticket (AR-31),
first for Muse Code, then for Ollama Cloud. Implementation waits
for approval and follows the tickets in section 10.

Conventions: module, function and file names quoted below were
read from the tree at design time (`quota.py` with
`provider_state`, `role_state`, `gate` and `chain_provider`,
`models.py` with `validate`, `reroute`, `check` and
`earliest_reset`, `accounts.py` with the `Reader` protocol,
`quota_ledger.py` with `record_reading`, `record_failure`,
`post_mark` and its extra-key passthrough, `quotacli.py` with
`snapshot` and `refresh`, `snapshot.py` with the quota view,
`drive.py` with `_project_quota` and the quota gate row,
`runtimes/muse.py` with `classify`, `paths.py`, `settings.py`,
`docs/02-accounts-quota.md`, `docs/03-muse-runtime.md` and
`docs/09-host-resource-governance.md`). Behaviour not yet
implemented is marked PROPOSED; everything else describes the
tree as it stands. Ollama Cloud endpoint paths, field names and
metering grain could not be verified from the tree and are marked
UNVERIFIED, each with the safe read-only probe that settles it
(section 6). Nothing in this doc names a person, a host, an
account or a private repository; the generic stand-ins
(`provider-a`, `host-1`, `repo-a`) come from the existing docs
and tests.

## 0. Scope and non-goals

The interface adds: one tool-neutral shape for quota readings
that carries an optional model family per window; quota states
keyed by `provider/family` with the bare provider as fallback,
evaluated per chain entry instead of per provider; one
tool-neutral shape for per-run spend keyed by full chain entry;
a spend ledger keyed by ticket; per-ticket totals in the
snapshot; and one more gate row, a per-ticket ceiling. The first
tool on the interface is Muse Code (`muse usage --json` for
quota, the run stream's `run.usage` records for spend); the
second is Ollama Cloud, sequenced after the Muse Code slices
land.

Non-goals: CPU and memory budgets (doc 09 owns them; this doc
counts model tokens, never cores), pacing, calibration and
tapering (doc 02 defers them to a reader or a later step and
that standstill holds), cost weighting across models (recorded
counts stay raw; weighting is a later step), per-ticket priority
(doc 14 defers it), and a second quota file format (the ledger
shapes below extend the existing files, they do not replace
them).

## 1. The problem

Three gaps, two filed as architecture review findings, one as
the ticket title.

First, the gate meters the wrong grain (AR-20). `quota.py`
reduces every window to one state per provider and `models.py`
re-routes providers, not models. A provider that meters per
model family (one allowance for one family, another for the
next) is either overblocked (one family at 100 blocks every
sibling family) or invisible (no window hits 100, so nothing
blocks until a reactive mark blocks the whole provider). The
accounts file already names providers as the prefix of a model
id; it names no family, and no reader reports one.

Second, spend has no attribution (AR-31). The day cap counts
launches, the ledger is per provider and chain, and nothing
records spend per ticket. A runaway ticket spends like a frugal
one until the shared provider runs dry, and then every ticket
pays. The session layout already knows most of the key: one
directory per `<repo>-<number>` with one leaf per role
generation, but no ledger records it.

Third, each tool reports differently and each reader starts
from scratch. Muse Code exposes `muse usage --json` (account
allowance) plus per-model token counts in the run stream;
Ollama Cloud exposes its own usage surface (UNVERIFIED,
section 6). Without one interface, the second tool repeats the
parsing, ledger and gate work of the first, and the gate learns
each tool's model names by hand.

## 2. The shape: one interface, two reads

One tool reports through two reads, and korapy owns the shapes
of both. The quota read says what is left (allowance); the
usage read says what was spent (tokens). Both key every number
by model, never by tool: a chain entry `provider-a/model-x`
names provider `provider-a` (as today, through
`quota.chain_provider`) and model `model-x` (as today, through
`models.bare_id`). The interface knows models in exactly this
sense: no gate, ledger or view ever pools two models' numbers
without naming which models they came from.

The two reads live in different places, because they answer to
different owners. The quota read stays ops-side with the quota
readers (`accounts.py`): allowance endpoints need call-time
credentials, and only provider-specific code knows which models
share a meter. The spend read stays in korapy with the runtime
adapters: the run stream is runtime code with no secrets, and
the adapter already owns its stream shape (`tail.py` parses per
runtime). One fact, one place, each way: the reader owns the
metering grain, the adapter owns the stream shape, and the core
owns the ledger, the states and the gate.

```python
class Reader(Protocol):  # PROPOSED: extends accounts.Reader
    def read(self, now: float) -> Reading: ...
    def parse_limit_error(self, text: str, now: float) -> float | None: ...
    def family_of(self, model: str) -> str | None: ...  # NEW, default None
```

`family_of` maps a bare model id (the part after the first `/`)
to the meter it draws from, or `None` when the provider meters
as one pool or the mapping is unknown. It is a pure function of
the model id: no network, no clock. A reader that does not
override it meters every model of its provider together, which
is exactly today's behaviour, so existing readers keep working
unchanged.

```python
class Spend(NamedTuple):  # PROPOSED, per model per run
    input_tokens: int
    output_tokens: int

def spend_of(lines) -> Mapping[str, Spend]: ...  # PROPOSED, per runtime adapter
```

`spend_of` parses one finished run's raw stream records (the
stream lines `runtimes/tail.py` already reads, not `render`'s
display lines) into per-model token counts keyed by full chain
entry. It returns `{}` when the run reports no spend. It lives
on the runtime adapter next to `classify`: `muse.spend_of`
reads that runtime's `run.usage` records, and an adapter with
no usage records returns `{}`. Unknown record types are
skipped, so a new record never misattributes. A record naming
a model the run's recorded chain never named is not dropped:
it lands under that provider's reserved `_unattributed` model
key, which the snapshot shows and the ceiling counts, so a
naming mismatch can only over-count, never silently waive.

## 3. Quota that knows families (AR-20)

A window gains one optional tag. `quota_ledger._check_windows`
already passes extra keys through, so a reader may report
`{"used_pct": 80, "resets_at": T, "family": "spark"}` today and
the ledger stores it unchanged. This doc standardises the key
name (`family`) and gives it meaning; the ledger code does not
change.

States key by `provider/family`, with the bare provider as
fallback:

- `quota.provider_state` gains an optional `family` argument
  (PROPOSED, default `None` keeps today's call working). With a
  family given, only windows tagged with that family decide;
  untagged windows count for every family, so a reader that
  tags nothing behaves exactly as today.
- The gate and `models.reroute` evaluate per chain entry, not
  per provider (PROPOSED). Each entry maps to `(provider,
  family)` through the pool reader's `family_of`; entries whose
  `(provider, family)` state blocks are removed, and the rest
  stay in order. A chain that names two families of one
  provider keeps the live one.
- The state dict keys become `provider/family` for tagged
  families and the bare `provider` when the reading carries no
  family or the reader maps nothing. Fallback rule, in one
  line: an entry with an unknown family reads the bare
  provider's state, never a synthetic `unknown`-family key
  (the bare state itself may still be `unknown`, and then
  `unknown_blocks` applies as today). Keying by
  `provider/family` changes the `providers` keys of
  `quotacli.snapshot`, whose name-keyed consumers (the
  snapshot text rendering, the doctor) are updated in the same
  slice.

`quotacli.snapshot` shows one row per state key
(`provider-a/spark: low (window 92%)`), so the dashboard and
the doctor read families without a second query. The view
mapping carries the `family` tag through: today it rebuilds
each window as only `used_pct` and `resets_at`, which would
drop the tag. The text view keeps one line per row; the
`--json` schema gains no new top level field, only more keys
in `providers`. `earliest_reset`
takes the same `(provider, family)` pairs the gate judged by,
so the "try later" hint names the reset of the family that
actually blocked.

## 4. Spend that knows tickets (AR-31)

A new ledger file, `usage.json` in the host state dir beside
`quota.json` (PROPOSED), records cumulative per-model tokens
keyed by ticket:

```json
{"spend": {"a-project/repo-a/12/default/0": {
  "models": {"muse/muse-spark": {"input_tokens": 1000, "output_tokens": 500}},
  "read_at": 0}}}
```

The key is one string owned by one helper (PROPOSED,
`usage.session_key(project, repo, ticket, role, generation)`):
five fields in a fixed order, joined so that no field's own
characters collide (fields never contain `/` unescaped; the
helper refuses a field that does). The launch path records the
key at session setup, where it already knows all five: the
project from its own registration, repo and ticket and role and
generation from the launch (the session directory itself keys
only `<repo>-<number>` per `paths.ticket_session_dir`, so the
recorder never re-derives the key from the directory).
Recording happens once per finished run, from the terminal
stream through that run's `spend_of`, under the ledger lock
next to the quota ledger. A run with no usage records writes
nothing: absence of spend is missing data, never zero spend,
and the snapshot says so.

The snapshot gains the per-ticket totals (PROPOSED): each live
ticket carries its summed tokens across models, roles and
generations, plus the newest `read_at` and a `stale` flag on
the same freshness rule as quota (half the strictest
`stale_after`, the `Refreshing in the dispatch pass` section of
doc 02). Tickets with no recorded spend show no total rather
than a zero that would read as frugal. The snapshot document
gains one panel key for this (`usage_by_ticket`);
`test_docs.SnapshotSections` names the consequence, so the
panel lands with its test updated in the same slice.

One more gate row closes the loop (PROPOSED): a host-level
setting `quota.per_ticket_ceiling` (tokens, input plus output,
unset means no ceiling) refuses a new launch for a ticket
already at or above it. Decision D1 (section 11) fixes the exit
code; the proposal is `1` (a gate said no), not `75`: a blown
ceiling never clears by waiting, so "try later" would lie. Raw
tokens stay the unit: cost weighting across models is a later
step, and a coarse ceiling now beats a priced one never.
Operator relief is symmetric with marks: `korapy usage release
<session-key> [--reason]` (PROPOSED) drops one ticket key the
way `korapy quota unmark` drops one provider mark, and T5
covers its acceptance.

## 5. First tool: Muse Code

Muse Code reports through both reads with no new credentials:
allowance by poll, spend by stream.

Quota: the ops-side reader polls `muse usage --json` on a
schedule, exactly as doc 03 section 6 describes, and maps
`window` and `weekly` to two windows. Family tags arrive only
when the metering grain is learned: until a probe shows which
models share a meter, the reader reports untagged windows and
`family_of` returns `None`, which is the bare-provider fallback
of section 3 and behaves exactly as today. The safe probe is
read-only and spends no model turn: run `muse usage --json`
while configured models from two families (if two exist) sit at
different allowance levels, and check whether any field names a
family or model. If it does, the reader tags windows from that
field; if it does not, `family_of` maps from the model catalog
the binary already resolves offline (`muse model-profile show`
in doc 03) and the mapping ships as data with the reader, not
as korapy code. The catalog lists models, not meters, so that
mapping is UNVERIFIED like the endpoint shapes in section 6:
it is confirmed by the same read-only probe (a catalog listing
beside allowance levels that differ by model), and until then
`family_of` returns `None`.

Spend: `muse.spend_of` reads the run stream's `run.usage`
records (observed populated in a real worker run per doc 03:
weekly and window allowance entries beside per-model token
counts, null under echo). The exact record fields that name
the model are confirmed in T3 against a real worker stream;
until then section 2's `_unattributed` rule holds the shape
honest. The adapter takes only the per-model counts and keys
them by the run's configured chain entries. Echo and offline
runs report no usable records and write nothing.

Reactive marks stay provider-worded and therefore ops-side
(`parse_limit_error`, unchanged). A spend spike never posts a
mark: marks block providers, and spend is per ticket. The
ceiling in section 4 is the only automatic consequence of
spend.

## 6. Second tool: Ollama Cloud

Ollama Cloud reports through the same two reads, after the
Muse Code slices land, so the second tool proves the interface
is tool-agnostic instead of muse-shaped. Everything about its
surface is UNVERIFIED: the usage endpoint path, the field names
for allowance and per-model counts, and whether it meters per
model, per family or per key. Each is settled by a safe
read-only probe before the slice that needs it: an allowance
query with call-time credentials that spends no model turn
(probe P-a), and one recorded terminal record from a
maintainer-spend run that spends exactly one short turn (probe
P-b, needs the
maintainer's go-ahead like any spend). If Ollama Cloud reports
no per-model counts, its `spend_of` returns `{}` and only its
quota read lands; the interface holds that shape on purpose.

Sequencing is load-bearing: no Ollama Cloud slice starts
before the Muse Code quota and spend slices pass review, so a
flaw in the shared shapes is found once, in the first tool,
not twice.

## 7. Settings

Two additions, both host-level in the shared config (the
ledgers are shared: two projects must not disagree about a
ceiling or a family the way they must not disagree about an
unknown provider, doc 02 section on states):

- `quota.per_ticket_ceiling`: tokens per ticket, input plus
  output. Unset means no ceiling. A set value must be a
  positive integer; zero and negatives are configuration
  errors, never "no ceiling by another spelling".
- No setting for families. The reader owns the grain; a
  setting would be a second resolver for the same fact.

Both are read through `settings` like every other quota
setting, and `docs/configuration.md` gains its rows from the
registry in the implementation slice (the table is generated,
so no hand copy can drift).

## 8. Surface

- `korapy quota` (text and `--json`): one row per state key
  (`provider-a`, or `provider-a/spark` when tagged), each with
  its age and stale reason as today. No new verb, no new flag.
- `korapy usage` (PROPOSED, new verb): the per-ticket view,
  text and `--json`, from `usage.json`: each key's per-model
  tokens, its total, its newest `read_at`, and whether any
  model is missing data. It reads ledgers only and never calls
  a reader, so it works offline. Its reference row lands in
  `docs/commands.md` in the implementation slice, with
  `test_docs` covering the new subcommand the way it covers
  every verb.
- Snapshot and dashboard: the quota section carries family
  rows; the new `usage_by_ticket` panel carries per-ticket
  totals. Panels format; they derive nothing.
- Doctor: one row per unreadable spend ledger (corrupt file
  reads as an error, never as empty spend that would silently
  lift every ceiling), reusing the ledger's `LedgerError`
  shape.

## 9. Test plan: fakes only, at the single seam

No test runs a real tool binary, reads a real home config,
touches the network, or uses the echo provider as an oracle:
`tests/suiteguard.py` already refuses all of that. Production
seams, one per tool: the quota reader behind
`accounts.load_reader` (tests inject fakes, as today) and the
spend parse behind the runtime adapter's `spend_of` (tests feed
canned stream lines, as `test_tail.py` does today).

New `tests/test_usage.py` (spend ledger and key: key rejects a
field with `/`; recording adds per-model tokens under the
ticket key and leaves other keys alone; off-chain models land
under `_unattributed` and count toward the total; corrupt file
raises, never reads empty; release drops one key); extended
`tests/test_quota.py` (family filtering: tagged windows decide
only their family, untagged decide all; per-entry gate: one
exhausted family blocks only its entries; fallback: unknown
family reads the bare provider); extended `tests/test_models.py`
(reroute removes entries, keeps order, keeps the live sibling
family); extended `tests/test_quotacli.py` (snapshot rows per
state key, `--json` keys); extended `tests/test_snapshot.py`
(per-ticket totals, missing data shown as missing);
`tests/test_drive.py` (ceiling row refuses at the bound, passes
below, unset passes all). Golden ledger shapes sit in fixtures,
cut from the doc's examples.

## 10. Implementation tickets

Each is one agent of work with its own tests; none needs a new
public surface beyond sections 7 and 8.

- T1: family tags and per-family states. Window `family` key
  standardised, `provider_state(family=...)` filtering,
  `provider/family` state keys with bare fallback, the view
  mapping in `quotacli.snapshot` carrying the tag through.
  Acceptance: the family tests in section 9 pass; untagged
  readers behave exactly as today; `make check` green.
- T2: per-entry gate and reroute. `family_of` on the protocol
  (default `None`), gate and `reroute` per entry,
  `earliest_reset` per blocking family, snapshot rows per
  state key, the snapshot text rendering and the doctor
  reading the new keys. Acceptance: a two-family chain keeps
  the live sibling; the hint names the blocking family's
  reset.
- T3: spend parse and recording. `spend_of` on the runtime
  protocol (`muse` first, others return `{}`), `usage.json`
  ledger with `session_key`, record-once per finished run.
  Acceptance: canned `run.usage` lines attribute per model;
  echo runs write nothing.
- T4: spend surface. `korapy usage` verb, snapshot
  `usage_by_ticket` panel, doctor row, `commands.md` and
  generated settings rows. Acceptance: `test_docs` green
  without narrowing; offline `usage` reads canned ledgers.
- T5: the ceiling gate row. `quota.per_ticket_ceiling`
  setting, launch and drive refusal, `korapy usage release`
  for operator relief. Acceptance: at-bound refuses, below
  passes, unset passes; release drops one key and reads back
  empty; exit code per D1.
- T6: Ollama Cloud quota read (ops side, after T1 lands).
  Reader against the allowance surface with the section 6
  window and family mapping. Acceptance: fake-endpoint tests
  map a canned allowance document to tagged windows; failure
  raises `ReaderError`; the reader lives outside korapy.
- T7: Ollama Cloud spend read (after T3 and probe P-b). `spend_of`
  for its terminal records, or `{}` with the reason recorded
  when it reports none. Acceptance: like T3 against its
  fixtures, or an explicit no-spend note with the blocking
  fact.

## 11. Decisions for the maintainer

D1. The ceiling's exit code. Options:
1. exit 1, a gate said no (recommended)
2. exit 75, try later like quota
3. ceiling warns only, never refuses

Option 1 keeps "try later" honest: a blown ceiling clears by
operator action or a new ticket, never by waiting.
