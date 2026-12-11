# 23: a tool-agnostic usage and quota interface that knows models

Status: design, awaiting maintainer approval (no product code ships with this doc). It designs one usage and quota interface that every tool
reports through and every gate reads from, with quota states keyed
by model family (AR-20) and spend attributed per ticket (AR-31),
first for muse, then for a second provider. Implementation waits
for approval and follows the tickets in section 10.

Conventions: module, function and file names quoted below were
read from the tree at design time (`quota.py` with
`provider_state`, `role_state`, `gate` and `chain_provider`,
`models.py` with `validate`, `reroute`, `check`, `primary`,
`missing_default_chain` and `earliest_reset`, `accounts.py`
with the `Reader` protocol, `quota_ledger.py` with
`record_reading`, `record_failure`, `post_mark` and its
extra-key passthrough, `quotacli.py` with `snapshot` and
`refresh`, `snapshot.py` with the quota view, `dashboard.py`
with `with_honest_quota`, `drive.py` with `_project_quota`
and the quota gate row, `runtimes/muse.py` with `classify`,
`paths.py`, `settings.py`, `docs/02-accounts-quota.md`,
`docs/03-muse-runtime.md` and `docs/09-host-resource-governance.md`).
Behaviour not yet implemented is marked PROPOSED; everything
else describes the tree as it stands. Evidence provenance is
marked per statement: DOCUMENTED (a cited doc or help text),
OBSERVED (a dated read-only probe in Appendix B, values
redacted), or UNKNOWN (approval-blocking until probed).
Appendix A names the second provider's public documented API
surface; every fact there comes from the provider's public
docs, never from a deployment, so no account, quota number or
incident appears. Nothing else in this doc names a person, a
host, an account or a private repository; the generic
stand-ins (`provider-a`, `host-1`, `repo-a`) come from the
existing docs and tests.

## 0. Scope and non-goals

The interface adds: one tool-neutral shape for quota readings
that carries an optional model family per window; quota states
keyed by `provider/family` with the bare provider as fallback,
evaluated per chain entry instead of per provider; one
tool-neutral shape for per-run spend keyed by full chain entry;
a spend ledger keyed by ticket; per-ticket totals in the
snapshot; and one more gate row, a per-ticket ceiling. The first
tool on the interface is muse (`muse usage --json` for
quota, the run stream's `run.usage` records for spend); the
second is provider-b, sequenced after the muse slices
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
from scratch. muse exposes `muse usage --json` (account
allowance) plus per-model token counts in the run stream;
the second provider exposes a documented allowance endpoint
plus a per-model usage endpoint (Appendix A). Without one
interface, the second tool repeats the parsing, ledger and
gate work of the first, and the gate learns each tool's model
names by hand.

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
    def parse_limit_error(self, text: str, now: float,
                          family: str | None = None) -> float | None: ...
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
entry. It returns `{}` only when the run reports no spend
records at all, which the snapshot shows as missing data,
never as zero. It lives on the runtime adapter next to
`classify`: `muse.spend_of` reads that runtime's `run.usage`
records, and an adapter with no usage records returns `{}`.
Unknown record types land under that provider's reserved
`_unattributed` model key, exactly like records naming a
model the run's recorded chain never named: a runtime upgrade
that adds a record type can only over-count toward the
ceiling, never spend dark. `_unattributed` is a reserved
model and family name, never a real one: `family_of` never
returns it (a mapping that would yield it returns `None` and
reads the bare provider state instead), `spend_of` refuses a
chain entry whose model part is literally `_unattributed`,
and refuses a stream record whose model field is literally
`_unattributed` even when no chain entry names it (a
configuration error either way, never merged into the
unattributed bucket), and `usage_ledger.session_key` refuses
a field equal to it, the way it refuses a field containing
`/`. The
snapshot shows the `_unattributed` key, the ceiling counts
it, and the doctor warns on tickets whose spend is missing
or `_unattributed` only, so silent runs stay visible
instead of looking frugal.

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
  `unknown_blocks` applies as today). Marks are looked up by
  the same key, with the same bare-provider fallback, so a
  `(provider, family)` mark exhausts only its entries while a
  bare mark still blocks the whole provider. Keying by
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

A new ledger file, `usage.json` beside `quota.json` in the
host state dir (PROPOSED), records cumulative per-model tokens
keyed by ticket. One fact, one place: a tiny new module owns
both the path and the key, mirroring `quota_ledger`:
`usage_ledger.ledger_path()` resolves through
`paths.state_dir()` exactly like
`quota_ledger.ledger_path`, and `usage_ledger.session_key(
project, repo, ticket, role, generation)` owns the key. No
reader, view or gate builds either string by hand.

```json
{"spend": {"a-project/repo-a/12/default/0": {
  "models": {"muse/muse-spark": {"input_tokens": 1000, "output_tokens": 500}},
  "runs": ["uuid-1"],
  "read_at": 0}}}
```

The key is one string of five fields in a fixed order, joined
so that no field's own characters collide (fields never
contain `/` unescaped and are never literally
`_unattributed`; the helper refuses a field that does
either).
The launch path records the key at session setup, where it
already knows all five: the project from its own
registration, repo and ticket and role and generation from the
launch (the session directory itself keys only
`<repo>-<number>` per `paths.ticket_session_dir`, so the
recorder never re-derives the key from the directory).
Recording happens once per finished run, from the terminal
stream through that run's `spend_of`, as one
quota-style `update()`: a locked read-modify-write on the
usage file's own `<file>.lock` (the same per-target
`<target>.lock` discipline `quota_ledger._locked` uses), so
concurrent recorders serialize and every contribution lands.
A crash between parse and write leaves the file untouched:
missing data, never a partial write. A retried or resumed run
that replays the same terminal stream writes once: each
contribution carries the run's uuid (generated at setup, as
`muse.new_session_id` already does for muse), the ticket key
keeps the uuids it has folded in (`runs`), and a replayed
uuid is a no-op. A corrupt file raises `LedgerError` instead
of reading empty, exactly like the quota ledger: corruption
never silently lifts the ceiling. A run with no usage records
writes nothing: absence of spend is missing data, never zero
spend, and the snapshot says so.

The snapshot gains the per-ticket totals (PROPOSED): each live
ticket carries its summed tokens across models, roles and
generations, plus the newest `read_at` as an age. Cumulative
counters take no `stale` flag: the quota freshness rule (half
the strictest `stale_after`) answers "is this reading still
fresh", and a counter that only grows is never stale, only
old, so there is no providers'-bound question to answer.
Tickets with no recorded spend show missing rather than a
zero that would read as frugal. The snapshot document gains
one panel key for this (`usage_by_ticket`);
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
The ceiling gate reads the ledger through the same helper,
so an unreadable spend ledger at launch refuses with the D1
exit instead of skipping the ceiling row: corruption fails
closed, never as missing spend that would silently lift the
ceiling. Operator relief is symmetric with marks:
`korapy usage release <session-key> [--reason]` (PROPOSED)
drops one ticket key the way `korapy quota unmark` drops one
provider mark, and T5 covers its acceptance. Release on an
unknown key fails closed with exit 1 (nothing to do) and
changes nothing, so a mistyped key during a ceiling outage
cannot report success while the next launch still refuses.

## 5. First tool: muse

muse reports through both reads with no new credentials:
allowance by poll, spend by stream.

Quota: the ops-side reader polls `muse usage --json` on a
schedule, exactly as doc 03 section 6 describes, and maps
`window` and `weekly` to two windows. DOCUMENTED (doc 03):
the output is one object with `allowance.weekly` and
`allowance.window`, each carrying `usedPercent` and
`resetsAtMs`. OBSERVED (Appendix B, probe 1): the same call
carries three more top-level fields the reader ignores
(`allowance.asOfMs`, `allowance.source`, `allowance.tier`,
plus `hint`, `reason`, `schemaVersion`), and no field names
a model or a family. Family tags therefore arrive only when
the metering grain is learned elsewhere: until a probe shows
which models share a meter, the reader reports untagged
windows and `family_of` returns `None`, which is the
bare-provider fallback of section 3 and behaves exactly as
today. UNKNOWN (approval-blocking, question Q1 in section
11): whether one allowance covers every model or each family
meters separately; the usage command cannot settle it, and
`muse model-profile` cannot either, because it resolves one
named model per call and lists no catalog (OBSERVED, probes
3 to 4), so no offline listing exists to diff against
allowance levels. If a later probe shows which models share
a meter, the reader tags windows from that field; otherwise
`family_of` stays `None` and per-model blocking comes only
from reactive marks below.

Spend: `muse.spend_of` reads the run stream's `run.usage`
records (DOCUMENTED in doc 03 section 4: `calls`, per-model
token counts, and a populated `allowance` beside them, null
under echo). The exact record fields that name the model are
confirmed in T3 against a real worker stream; until then
section 2's `_unattributed` rule holds the shape honest. The
adapter takes only the per-model counts and keys them by the
run's configured chain entries. Echo and offline runs report
no usable records and write nothing.

Reactive marks are scoped to the failing model, not the
provider (PROPOSED). When an agent run ends in a rate-limit
or quota error, the loop records a mark keyed
`provider/family` for the chain entry that failed, leaving
sibling families of the same provider live: a 429 on the
costliest model no longer blocks the model that still
answers. The parse seam stays per runtime, next to
`classify`: the reader protocol gains
`parse_limit_error(text, now, family=None)`, where the loop
passes the failing entry's family through `family_of` and
the reader maps the error text to an `until` epoch. The
default `None` keeps existing readers compiling and means
"family unknown": the mark lands on the bare provider key,
which blocks the whole provider exactly as today, so an
unparseable error can only over-block, never slip through.
The `until` is the reset the error names; when it names none,
the mark runs to now plus the provider's `cooldown_s`
(default one hour, DOCUMENTED in `accounts.py`), so every
mark is bounded with no new setting. Each mark carries
`reason` (the trimmed error) and `source` (`"reactive"`),
reusing the existing `post_mark` fields. A spend spike never
posts a mark: marks answer failures, and spend is per ticket.
The ceiling in section 4 is the only automatic consequence
of spend.

## 6. Second tool: the concrete surface (Appendix A)

provider-b reports through the same two reads, after the
muse slices land, so the second tool proves the interface
is tool-agnostic instead of muse-shaped. Its surface is no
longer a placeholder: Appendix A transcribes the provider's
public documented API (fetched 2026-11-30), which names an
allowance endpoint, a per-model usage endpoint, and the 429
semantics. What korapy may rely on, per that appendix:

- Allowance: `GET /api/balance` (bearer, DOCUMENTED).
  Credit plans report `included.balance_usd` against
  `included.allowance_usd` with a `period` (`from`/`until`);
  legacy plans report `session`/`weekly` with
  `remaining_percent` (100 minus used) and `resets_at`.
  The reader maps either shape to windows the way the muse
  reader maps `weekly`/`window`. Poll budget is DOCUMENTED:
  10 requests per minute per user, poll once per minute.
- Spend: `GET /api/usage?range=...&group_by=model`
  (DOCUMENTED). Totals and per-model `groups` carry
  `request_count` and `usage_usd`; totals also carry input,
  cached-input and output tokens. Two limits follow: the
  per-model groups carry no token split (cost attribution
  stays USD, never tokens), and new usage lags
  ("may take time to appear", DOCUMENTED), so this endpoint
  feeds estimates and the ceiling, never the launch gate.
- 429: the error body follows the provider's JSON error
  format and the response carries a `Retry-After` header in
  seconds (DOCUMENTED). The reader's `parse_limit_error`
  returns now plus that header: the named-reset case needs
  no backoff design.
- No per-model allowance is documented: the balance is
  account-wide on both plan shapes. Family tags for this
  provider come only from reactive marks (section 5) until
  a probe shows otherwise.

Two verification probes remain, each safe and each named in
Appendix A: P-a replays the allowance query with call-time
credentials and spends no model turn; P-b records one
terminal record from a maintainer-spend run of exactly one
short turn, and needs the maintainer's go-ahead like any
spend. If provider-b reports no per-model counts, its
`spend_of` returns `{}` and only its quota read lands; the
interface holds that shape on purpose.

Sequencing is load-bearing: no provider-b slice starts
before the muse quota and spend slices pass review, so a
flaw in the shared shapes is found once, in the first tool,
not twice.

## 7. Settings and policy

Three additions, all host-level in the shared config (the
ledgers are shared: two projects must not disagree about a
ceiling, a threshold or a guard the way they must not
disagree about an unknown provider, doc 02 section on
states). The first is this doc's own proposal; the second
and third answer the ticket's policy questions, with the
maintainer's pick recorded as D2 and D3 in section 11:

- `quota.per_ticket_ceiling`: tokens per ticket, input plus
  output. Unset means no ceiling. A set value must be a
  positive integer; zero and negatives are configuration
  errors, never "no ceiling by another spelling". This
  ceiling is new surface this doc proposes (it answers spend
  attribution, not the `low` question); D1 asks whether it
  ships at all.
- `quota.head_low_blocks` (PROPOSED, D2): when true, a chain
  whose head entry's family reads `low` loses the head entry
  before launch, so a run at 99% stops starting the
  costliest model while siblings still run. The head is the
  costliest entry by chain order (`models.primary` already
  names it the model a single-model runtime runs). Default
  false: `low` warns today and never blocks (`gate` shuts a
  role only on `exhausted`, DOCUMENTED in `quota.py`), so
  flipping the default would change every fleet's launch
  behaviour silently.
- `models.require_explicit_model` (PROPOSED, D3): when true,
  a launch or resume whose resolved chain entry names no
  model (a bare provider id) is refused instead of silently
  taking the runtime default. The detector is the existing
  `models.missing_default_chain` helper (DOCUMENTED in doc
  10), extended from the default role to the launched role;
  one helper still decides what "no explicit model" means.
  Refusal is exit 4 (configuration error), not 75: no wait
  clears it.
- No setting for families. The reader owns the grain; a
  setting would be a second resolver for the same fact.

All are read through `settings` like every other quota
setting, and `docs/configuration.md` gains its rows from the
registry in the implementation slice (the table is generated,
so no hand copy can drift).

## 8. Surface

- `korapy quota` (text and `--json`): one row per state key
  (`provider-a`, or `provider-a/spark` when tagged), each with
  its age and stale reason as today, plus a `source` reusing
  the `with_honest_quota` vocabulary: `measured` for a fresh
  reader window, `estimate` for a stale window or while an
  active reactive mark decides (the row says which), and
  `unknown` when neither exists. The dashboard can finally
  tell a read allowance from a reactive mark. No new verb,
  no new flag.
- `korapy usage` (PROPOSED, new verb): the per-ticket view,
  text and `--json`, from `usage.json`: each key's per-model
  tokens, its total, its newest `read_at` as an age (no stale
  flag, per section 4), and whether any model is missing
  data. It reads ledgers only and never calls a reader, so it
  works offline. Its reference row lands in `docs/commands.md`
  in the implementation slice, with `test_docs` covering the
  new subcommand the way it covers every verb.
- Snapshot and dashboard: the quota section carries family
  rows; the new `usage_by_ticket` panel carries per-ticket
  totals. Panels format; they derive nothing.
- Doctor: one row per unreadable spend ledger (corrupt file
  reads as an error, never as empty spend that would silently
  lift every ceiling), reusing the ledger's `LedgerError`
  shape; the launch gate refuses on the same error instead
  of skipping the ceiling row (section 4). Plus one row per
  live ticket whose spend is missing or `_unattributed`
  only, so silent runs stay visible.

## 9. Test plan: fakes only, at the single seam

No test runs a real tool binary, reads a real home config,
touches the network, or uses the echo provider as an oracle:
`tests/suiteguard.py` already refuses all of that. Production
seams, one per tool: the quota reader behind
`accounts.load_reader` (tests inject fakes, as today) and the
spend parse behind the runtime adapter's `spend_of` (tests feed
canned stream lines, as `test_tail.py` does today).

New `tests/test_usage.py` (spend ledger and key: key rejects a
field with `/` or equal to `_unattributed`; recording adds
per-model tokens under the ticket key and leaves other keys
alone; off-chain models and unknown record types land under
`_unattributed` and count toward the total, while a literal
`_unattributed` model or family never merges into that
bucket; a replayed run uuid writes once; concurrent
`update()` calls serialize and every contribution lands;
corrupt file raises, never reads empty; release drops one
key and fails closed with exit 1 on an unknown key);
extended `tests/test_quota.py` (family filtering:
tagged windows decide only their family, untagged decide all;
per-entry gate: one exhausted family blocks only its entries;
fallback: unknown family reads the bare provider; marks: a
`(provider, family)` mark exhausts only its entries, an
unnamed-reset failure marks to now plus `cooldown_s`,
`parse_limit_error` gains the optional family); extended
`tests/test_models.py` (reroute removes entries, keeps order,
keeps the live sibling family; head pre-block drops a `low`
head when the setting is on, keeps it when off; explicit-model
refusal fires on a model-less entry when the setting is on);
extended `tests/test_quotacli.py` (snapshot rows per state
key with `source`, `--json` keys); extended
`tests/test_snapshot.py` (per-ticket totals with age and no
`stale` flag, missing data shown as missing);
`tests/test_drive.py` (ceiling row refuses at the bound, passes
below, unset passes all; an unreadable spend ledger at launch
refuses with the D1 exit); doctor tests (corrupt spend ledger
errors, missing/`_unattributed`-only tickets warn). Golden
ledger shapes sit in fixtures, cut from the doc's examples.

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
  state key with `source`, the snapshot text rendering and
  the doctor reading the new keys. Reactive marks keyed
  `provider/family` with the family threaded through
  `parse_limit_error`; unnamed-reset marks run to now plus
  `cooldown_s`. Acceptance: a two-family chain keeps the
  live sibling; a 429 on one family leaves the other live;
  the hint names the blocking family's reset.
- T3: spend parse and recording. `spend_of` on the runtime
  protocol (`muse` first, others return `{}`),
  `usage_ledger.py` with `ledger_path()` (via
  `paths.state_dir()`) and `session_key`, record-once per
  finished run keyed by run uuid, unknown types under
  `_unattributed`. Acceptance: canned `run.usage` lines
  attribute per model; echo runs write nothing; a replayed
  uuid writes once; two concurrent writers both land; a
  corrupt file raises; a literal `_unattributed` model or
  family never merges into the unattributed bucket, in a
  chain entry or in a stream record.
- T4: spend surface. `korapy usage` verb, snapshot
  `usage_by_ticket` panel, doctor rows, `commands.md` and
  generated settings rows. Acceptance: `test_docs` green
  without narrowing; offline `usage` reads canned ledgers.
- T5: the ceiling gate row (ships only on a yes to D1).
  `quota.per_ticket_ceiling` setting, launch and drive
  refusal, `korapy usage release` for operator relief.
  Acceptance: at-bound refuses, below passes, unset passes;
  an unreadable spend ledger at launch refuses with the D1
  exit; release drops one key and reads back empty, and
  release on an unknown key fails with exit 1 and changes
  nothing; exit code per D1. Plus D2/D3 policy:
  `quota.head_low_blocks` and `models.require_explicit_model`
  each land with their
  setting, gate row and tests, or stay out on a no.
- T6: provider-b quota read (ops side, after T1 lands).
  Reader against Appendix A's allowance surface
  (`GET /api/balance`, both plan shapes) with probe P-a
  confirming the mapping. Acceptance: fake-endpoint tests
  map canned balance documents to windows; failure raises
  `ReaderError`; the reader lives outside korapy.
- T7: provider-b spend read (after T3 and probe P-b).
  `spend_of` for its terminal records, or `{}` with the
  reason recorded when it reports none; the usage endpoint
  feeds estimates only. Acceptance: like T3 against its
  fixtures, or an explicit no-spend note with the blocking
  fact.

## 11. Decisions for the maintainer

Q1 to Q3 are approval-blocking unknowns: the design is sound
without their answers, but T1/T2 key states at the wrong grain
if the answers surprise. D1 to D3 are policy picks in the
`Options:` micro-format (numbered lines, each under 60
characters, one marked recommended).

Q1. Allowance grain for muse: one pool for every model, or
one meter per model family? The usage command cannot say
(Appendix B, probe 1) and no catalog listing exists to diff
against (probes 3 to 4). Until answered, `family_of` returns
`None` and per-model blocking comes only from reactive marks.

Q2. 429 reset semantics for muse: what does the error body
carry (reset time, which limit), and does the headroom
refusal name itself differently from exhaustion? No failure
wording is observed anywhere in the tree (`classify` knows
only exit-2 usage lines; `parse_limit_error` returns `None`
for every input). A first wording captured in normal fleet
operation settles it; until then marks key on the parsed
`until` or fall back to `cooldown_s`.

Q3. Changelog: the binary ships no changelog subcommand
(probe 2), so meter changes arrive unannounced. The design
assumes no new usage field appears without a reader update;
the `_unattributed` rule is the backstop.

D1. The per-ticket ceiling is this doc's own addition: it
answers spend attribution (scope item 4), not the ticket's
`low` question (scope item 5). Ship it?
Options:
1. yes, exit 1, a gate said no (recommended)
2. yes, exit 75, try later like quota
3. no, ceiling warns only, never refuses

Option 1 keeps "try later" honest: a blown ceiling clears by
operator action or a new ticket, never by waiting. Option 3
is a no that keeps the ledger and the view without the
refusal surface.

D2. Should `low` pre-block the costliest model's launches
ahead of time (ticket scope item 5, `quota.head_low_blocks`,
default false)?
Options:
1. yes, behind the setting, default off (recommended)
2. yes, always pre-block a low head
3. no, low warns only, as today

Option 1 stops 99% runs from starting the costliest model
without changing any fleet that leaves the setting off.

D3. Refuse a launch or resume whose chain entry names no
model (ticket scope item 5, `models.require_explicit_model`)?
Options:
1. yes, refuse with exit 4 (recommended)
2. warn and take the runtime default, as today
3. no guard at all

Option 1 fails closed: no wait clears a missing model, so
75 would lie, and the detector stays the one existing
helper.

## Appendix A. Second tool: public documented surface

Dated 2026-11-30. Every statement below is DOCUMENTED in the
second provider's public API docs for its cloud service;
no brand, account, quota number or deployment fact appears.
Normative sections of this doc still say "provider-b": the
appendix binds that name to a concrete surface.

- Allowance: `GET /api/balance` on the provider's cloud host
  with a bearer token (`Authorization: Bearer <token>`). Credit
  plans return `included` with `balance_usd`,
  `allowance_usd` and a `period` (`from`/`until`), plus
  `purchased` with `balance_usd`. Legacy plans return
  `included` with `session`/`weekly`, each carrying
  `remaining_percent` (75 means 75% remains) and
  `resets_at` in UTC. Used percent is `100` minus
  `remaining_percent`, or `1` minus
  `balance_usd / allowance_usd` for credit plans.
- Spend history: `GET /api/usage` on the provider's cloud host
  with `range` of `24h`, `7d` or `30d` and optional
  `group_by=model`. Totals carry `request_count`,
  `usage_usd`, `input_tokens`, `cached_input_tokens` and
  `output_tokens`; per-model `groups` carry `model`,
  `request_count` and `usage_usd` (no token split).
  Buckets are hourly (`24h`) or daily (`7d`, `30d`), the
  newest bucket is `partial`, and new usage may lag the
  request that spent it.
- Pacing and errors: the balance endpoint allows 10
  requests per minute per user with a poll-once-per-minute
  recommendation. A 429 carries a `Retry-After` header in
  seconds; errors follow the provider's JSON error format.
- Verification probes: P-a replays the balance query with
  call-time credentials (no model turn, no spend); P-b
  records one terminal record from a maintainer-spend run
  of exactly one short turn (needs the maintainer's
  go-ahead like any spend).

## Appendix B. Scope-0 probe log (muse)

Dated 2026-11-30, binary `muse 1.4.25`. Every probe is
read-only: no model turn, no prompt sent, no credential
stored. Values are redacted throughout: only field names,
shapes and exit codes appear, never percentages, tiers or
timestamps.

1. `muse usage --json` (exit 0): one object. Top level:
   `allowance`, `hint` (null), `reason` (null),
   `schemaVersion`. Under `allowance`: `weekly` and
   `window`, each with `usedPercent` and `resetsAtMs`,
   plus `asOfMs`, `source` and `tier` strings. No field
   names a model or a family. Verdict: the usage command
   exposes no per-model grain (Q1 stays open).
2. `muse --help` (exit 0): documents `--model`, `--provider
   echo|meta|local`, `--reasoning-effort` tiers, and the
   `usage` subcommand ("Show your subscription allowance
   (no model turn)"). No changelog or catalog subcommand.
3. `muse usage --help` (exit 0): only `--json`. No grain
   or filter flag exists.
4. `muse model-profile --help` and `muse model-profile
   list` (exit 0): only `show <model> [--effort]`; `list`
   is refused. The catalog resolves one named model per
   call and enumerates nothing, so no offline listing
   exists to diff against allowance levels (Q1 stays open).
5. 429 body: UNKNOWN. No failure wording is observed in
   the tree, in fixtures, or in these probes; forcing one
   would spend shared quota. Q2 stays open until a first
   wording is captured in normal operation.
