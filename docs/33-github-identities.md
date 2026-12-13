# 33: one GitHub identity per role, optional but recommended

Status: design, awaiting maintainer approval (no product code ships with this doc).

One account bounds nothing. The `gh` shim (#803) refuses dangerous
commands by role, but it is a speed bump: an agent that runs as the
operator can still call the real `gh` or `git` directly with the
operator's credentials. What really bounds the damage of a mistaken or
hijacked agent is what its credential is allowed to do. Today every
actor (the loop, workers, reviewers, a coordinator) acts as one
account, usually the operator's own, with that account's full reach.

korapy must keep working with exactly that one account. A new user must
be able to install it and start with no second account and no extra
token: setup friction is a feature-killer. A separate identity for
agents is a recommended hardening step the tool explains, detects and
makes easy, never a prerequisite.

Relation to #803 (the shim): the shim stays the guard in
single-account mode and a courtesy second layer once identities split;
this design never weakens it. Relation to #1029 (trusted contributors
and their sandbox rule): the sandbox runs untrusted code with a
scrubbed environment, while identities bound what a credential can do;
the two compose, and neither replaces the other. Relation to docs/23
(quota readers): readers already take call-time credentials and never
return them; identities reuse that shape for GitHub tokens. Relation
to the secrets rule in AGENTS.md: every token below is read at call
time and never stored or logged, and the same holds for account
metadata beyond usage numbers.

Conventions: module, function and file names quoted below were read
from the tree at design time (`github/ghshim.py` with `AGENT_ROLES`,
`DEFAULT_ROLE`, `refusal_for` and `role_of`, `github/gh_shim.py`,
`github/retry.py`, `github/readcache.py`, `github/transport.py`,
`github/gh.py`, `forge.py`, `github/forge.py`, `github/tracker.py`,
`settings.py`, `doctor.py`, `snapshot.py`, `gitenv.py`, `launch.py`,
`docs/02-accounts-quota.md`, `docs/04-dispatch-loop.md`,
`docs/19-github-calls.md`, `docs/23-usage-and-quota.md`,
`docs/31-trusted-contributors.md`). Behaviour not yet implemented is
marked PROPOSED; everything else describes the tree as it stands.
Stand-ins below are `bot-account` and `operator`, with `example/demo`
for the repository: no person, host, account or token appears.

## 0. Scope and non-goals

PROPOSED: the single-account default and what it does and does not
protect (section 1); the roles and the least each needs (section 2);
the one resolver from role to credential (section 3); the recommended
setup and the verb that prints and checks it (section 4); read-only
verification of what each identity can and cannot do (section 5); the
commit identity (section 6); degraded modes and failures (section 7);
the relation to the shim and to OS isolation (section 8); setting
names, the `identities` verbs with exit codes, and the ordered
implementing tickets with tests (section 9). Design only: the
maintainer approved writing this doc and stopping for review, so no
product code ships with it.

Non-goals: changing what any pass decides (identities bound what a
credential can do, never which ticket starts); a second tracker or
forge interface (every call still goes through the two adapters, which
stay the only callers of `gh`); running agents as a different OS user
(described as the next step up, not built here); repository settings
changes by korapy (korapy never edits branch protection or
collaborators); a second quota file format (budgets split per
identity inside the existing pacer state).

## 1. The default stays single-account and zero-config

A fresh install does exactly what korapy does today: one token, the
operator's login through the default `gh` auth, for every role. The
shim is the guard: its per-role allow list (`ghshim.refusal_for`,
`ghshim.role_of`, roles `worker`, `reviewer`, `triage`, `research`,
`coordinator`, unknown sessions reading as `worker`) refuses what a
role must never run, exit 4 naming the role, the command and the
list. What that does and does not protect is stated honestly: it
stops accidental misuse through the shimmed `gh`, it does not stop a
deliberate direct call with the operator's credentials, and the docs
say so in these words.

`korapy doctor` reports the posture honestly as one advisory row,
for example `identities: agents act as the operator; recommended: a
separate agent identity (run `korapy identities setup`)`. The row is
advisory only: it never reads as a failure, it never changes any exit
code, and after it is acknowledged once (`korapy identities setup
--ack`, recorded in the state dir) it reads ok and never nags again.
An unacknowledged single-account host keeps the advisory; a host with
per-role identities configured reads ok with the per-identity summary.
The acknowledged flag lives in host state, never in the repository, so
clones stay free of posture records.

## 2. The roles and what each needs, minimal

PROPOSED: one table, read at REST and git level. Least privilege per
role; anything unlisted is refused by the token before the shim ever
sees it.

| Role | Tracker and forge needs | Token minimum on `example/demo` |
| --- | --- | --- |
| loop and merge path | claims, labels, board writes, comments; merges pinned to the head | issues write, pull-requests write, contents write (merges only; no branch pushes by branch protection, not by token, exactly like the worker row below), actions read (checks); administration: no access |
| worker | pushes to its own branches, opens pull requests, comments | contents write (branch pushes), pull-requests write, issues write (comments only); no merge by branch protection, not by token (contents write can merge via a direct API call; OWNER step 5 is the backstop), no settings |
| reviewer | reads code, posts reviews and review comments | contents read, pull-requests write (reviews need it; policy restricts it to reviews, section 8), issues read; no merge, no push, no settings |
| coordinator | the loop's rights plus issue triage | the loop set plus issues write; no settings |
| triage and research | reads code and issues; triage labels what it triages | contents read, issues read (triage adds issues write for labels only); no merge, no push, no settings |

Two honest limits ship in the doc, not as footnotes. First, GitHub
permission scopes cannot express "reviews but not merges" or "push
only your own branches": the reviewer token grants pull-requests write
because reviews need it, and the worker token grants contents write
because branch pushes need it. The token is the coarse bound; the shim
allow list and the loop's own verbs are the fine one (section 8), and
the setup verb prints this pairing so nobody mistakes the token for a
complete policy. Second, administration stays absent from every agent
token at every role: checks that need settings read fail closed with
the fix line naming the operator step (section 5), never with a wider
token.

## 3. How an identity is chosen at call time

PROPOSED: one resolver, `identity(role)` beside `ghshim.role_of`, read
at call time and never stored or logged (the existing secrets rule).
It accepts six roles: `loop` plus the five shim session roles
(`worker`, `reviewer`, `coordinator`, `triage`, `research`). `loop`
is never produced by `ghshim.role_of` (which knows only the five
session roles and coerces anything else to `worker`): loop and merge
callers pass the string `loop` directly, while agent-session callers
pass through `role_of` first. An unset role falls back to the default
identity, never to "no auth" and never to another role's key: every
call carries exactly one identity, so a configured `github.identity_loop`
is always the key the loop reads.

Sources, all named by value shapes that hold no secret:

- `login` (the default): the operator's login through the default
  `gh` auth. This is the zero-config single-account behaviour.
- `profile:NAME`: a named `gh` auth profile for the agent account
  (read-only `gh auth token --user NAME`, never a switch).
- `env:VARNAME`: the environment variable named `VARNAME` holds the
  token at call time. The setting names the variable, never the token.
- `file:PATH`: a token file read at call time. A relative PATH
  resolves against the config root that set the value (the host
  config dir for host settings, the project root holding the
  `korapy.toml` for per-project values), never against the caller
  cwd. Values arriving through the `KORAPY_*` environment or CLI
  flags carry no config root, so a relative PATH there is a
  configuration error (exit 4) naming the setting and requiring an
  absolute path. Symlinks resolve to their target first
  (`realpath`), then the target must be a regular file with
  owner-only mode (0600); anything else is a configuration error
  (exit 4) naming the path and the fix (`chmod 600`), never the
  token content.

Settings, one per key in the registry beside the other `github.*`
keys, with the same five layers as every setting (host config, the
ops root `korapy.toml` shared tables then the `[[repo]]` entry,
`KORAPY_*` environment, CLI flags): the same names work in the host
config and per project, and the per-project value wins.

- `github.identity` (default `login`): the fallback every role
  without its own entry uses.
- `github.identity_loop`, `github.identity_worker`,
  `github.identity_reviewer`, `github.identity_coordinator`,
  `github.identity_triage`, `github.identity_research` (each default
  unset, meaning the fallback).

An unknown source shape is a configuration error (exit 4) naming the
setting and the four shapes, failing at resolve time before any GitHub
call. The token itself is materialised only inside the one seam that
runs the call (for example `token_for(source)` beside the `gh` seam),
and tests inject a fake token source there: no test holds a real
token, token file, or account. The same materialised token serves
both transports. The existing once-per-pass in-memory token cache
(`transport.py`: `gh_auth_token_source` fetches once and caches) is
keyed per `(role, full source value)` (for example
`worker:env:VARNAME`, not the `env:` kind alone), never shared
across identities, and a call that fails on credentials drops its
entry so the next call re-reads at call time: rotation and the
mid-ticket switch
(section 7) take effect on the next call, never later than one
failed call. The repository joins no cache key: the per-pass cache
keys on the resolved source string, so one pass touching two
repositories where the worker resolves to `env:A` in one and `env:B`
in the other holds two entries, while the same source string means
the same token. `gh` calls carry it as `GH_TOKEN` in the spawned
call's environment. Git pushes keep the existing
`credential.https://github.com.helper` value (`!gh auth git-credential`
from `pushenv.py`): the launch overlay exports the role's materialised
token as `GH_TOKEN` (and `GITHUB_TOKEN`) into the unit's environment,
which the helper already honours, so a worker identity of
`env:WORKER_TOKEN` pushes as the worker without touching any git
config. The `login` shape exports nothing and pushes as today.
`profile:NAME` resolves through the `gh` seam as `gh auth token
--user NAME`: the read-only subcommand that prints the token `gh`
holds for that profile. It never runs `gh auth switch` and never
rewrites the host's default `gh` auth, so the home config is never
written (the never-edit-home-config rule). A NAME `gh` does not
know is a configuration error (exit 4) naming the profile, before
any call.

## 4. Recommended setup, step by step

`korapy identities setup` prints the exact steps below and checks each
one as it goes, without ever changing repository settings. Steps only
a repository owner can do are marked OWNER, and korapy never performs
them: no collaborator invite, no token mint, no branch-protection edit
runs through korapy at any role.

1. OWNER: create the agent account (for example `bot-account`) and
   add it as a collaborator on the repository with write access only.
2. OWNER: mint one fine-grained token scoped to that one repository
   with the section 2 permissions for the roles it will serve, plus
   one token for reviewers with the section 2 reviewer set (contents
   read, pull-requests write because reviews need it, issues read:
   a contents-read-only token fails `check` against the reviewer
   minimum).
3. Store each token outside the config: an environment variable or an
   owner-only file. The config holds `env:VARNAME` or `file:PATH`,
   never secret material. The verb checks the file exists, is
   owner-only, and is a file (never a directory or symlink escape),
   and checks the variable is set without ever printing its value.
4. Set `github.identity` (and any per-role overrides) in the host
   config, with per-repo overrides in the ops root where one
   repository needs its own account. The verb prints the exact keys
   it resolved and which layer each came from.
5. OWNER: turn on branch protection on the default branch: pull
   request before merge, required checks, no force pushes, and merges
   only through the operator's account or the loop. The verb reads
   and reports the protection state; it never writes it.
6. Run `korapy identities check` (section 5) and confirm the matrix
   before the first agent start.

`--ack` records the posture acknowledgement in the state dir (section
1); without it the verb only prints and checks. The flag persists
independently of the check outcome: `setup --ack` silences the
single-account nag even when a check fails (exit 1), and it never
masks a failure (the next `check` still fails the same way). Exit 0
when every check passes, 1 when a check fails, 3 when GitHub is
unreachable, 4 on a configuration error.

## 5. Verification without changing anything

PROPOSED: `korapy identities check [--json]` calls the API as each
configured identity and proves what each can and cannot do. Scopes
and refused settings edits are proven read-only: the verb reads the
token scopes the API reports and the permission level the forge
adapter returns, and it attempts the settings read it must be
refused. Branch-push ability is proven with a throwaway ref: the verb
pushes an empty commit to `refs/heads/korapy-identities-check-<nonce>`
under a per-run nonce, then deletes the ref and verifies the deletion
(the ref reads absent afterwards, which is the proof before removal);
a server that refuses even the throwaway creation reports cannot-push
with the fix line instead of inferring push from scopes. A ref that
survives deletion (the delete refused, or raced a protection rule) is
a check failure (exit 1) naming the leftover ref and the exact
cleanup (`git push --delete origin korapy-identities-check-<nonce>`):
the probe proved push but left residue, so the "without changing
anything" claim no longer holds until the ref reads absent. It never
merges, posts, or edits settings. It also reads the default branch's
branch-protection state (the same read as setup step 5), because a
contents-write token can merge via a direct API call and only
protection makes that power ineffective (section 2). The matrix
renders per identity (can read, can push branches via the probe,
token-level merge power, effective merge on the default branch
given the protection state, cannot edit settings: refused). A
capability the reads and the probe cannot decide reads as unknown
with the reason, never as granted.

The result shows in two places, in the same words: the advisory
`identities` doctor row (section 1) and the dashboard limits view
(the `github` section of `korapy snapshot`, which the dashboard
serves unchanged). Exit 0 when every identity proves at least its
section 2 minimum (scopes plus the throwaway push-delete probe where
the role needs push) and holds nothing it must not have at the
effective level: token-level merge on a role whose section 2 row
marks it "by branch protection, not by token" is reported with the
protection state, not failed, and fails only when protection is off
or absent (with the fix line pointing at setup step 5). Exit 1 when
a check fails (an identity below its minimum, an unprotected merge
power its role must not have, a settings power anywhere, or a
leftover probe ref after a proved push, each naming the token source
shape and the fix, never the token), 3 when GitHub is unreachable,
4 on a configuration error.

## 6. Commit identity

The agent identity's commits carry a no-reply address owned by that
account, never the operator's personal address. PROPOSED: one
resolver, for example `author_for(role, login)` beside
`gitenv.clean_env`, returning the display name and the
`{login}@users.noreply.github.com` no-reply email for the resolved
identity. The login is resolved once per launch through the forge
adapter (a single authenticated-user read with the role's
materialised token) and passed in, never stored or logged beyond the
launch environment; the resolver itself stays pure over the
(role, login) pair (no GitHub call). When that once-per-launch login
read fails (for example the role token was revoked between setup and
first launch and the read 401s), the launch blocks with exit 3 and a
`needs you` item naming the role and the full source value (for
example `worker:env:VARNAME`) with the exact fix, and never falls
back to the operator author or any other identity. The launch
overlay exports the
result as `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`,
`GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` for every agent
launch, so the commit author follows the role even when the worktree
config names someone else. Single-account mode passes no login and
resolves to the operator's existing authoring, changing nothing.

Squash merges keep their GitHub authorship rule: GitHub authors a
squash from the pull request author's profile, so a worker's pull
request squashes as the agent account. Merge commits made through the
API record the merging identity. Tests pin the login-to-address
mapping over plain pairs, the single-account no-change rule, and the
launch-time login-read failure (exit 3 with the `needs you` item, and
no fallback author).

## 7. Degraded modes and failures

A token that expires or is revoked stops its role with a clear exit 3
(GitHub unreachable in the credential sense) and a `needs you` item
naming the role and the full source value (for
example `worker:env:VARNAME`) with the exact fix (re-mint,
restore the file, re-export the variable). It never falls back
silently to a more powerful identity: a missing credential is a stop,
never an upgrade, and the pass treats it like any refused read (the
loop-share and pacer accounting in doc 19 apply unchanged).

A missing permission fails with the permission named and the fix
line: for example a worker push refused on a read-only token names
contents write and points at step 2 of section 4. Configuration
errors (unknown source shape, unreadable or group-readable token
file, unknown role) stay exit 4 at resolve time, before any call.

Rate limits are per identity because the REST budget is per account:
the pacer keys its sub-balances as `(repo, role, full source value)`
(for example `example/demo:worker:env:VARNAME`; same state file,
same lock, never token material and never a token hash, so rotation
keeps the balance and nothing secret-derived is stored; the repo
sits first so two repositories sharing one state file and one
variable name never throttle each other; the read cache in doc 19
section 3 already keys entries by login, so the two compose). One
identity's reset never throttles another, and the downward-only
reconciliation in doc 19 section 5 applies per sub-balance.
`korapy github rate-limit` reports per identity (one row per
`(repo, role, full source value)` key).

An identity switch mid-ticket takes effect on the next call, because
the resolver reads at call time and section 3 keys the token cache
per identity with drop-on-credential-failure: at most the call in
flight uses the old credential. A call whose credential died between
resolve and use fails that call with exit 3 and the `needs you`
item above; in-flight agents are never re-credentialed mid-call, and
a revoked identity never inherits the default's powers for the rest
of the run. Claim hygiene follows the existing revoked pattern (doc
31 section 8): queued writes drop with the reason staled, and the
stuck sweep releases the claim at pass end.

## 8. Relation to the shim and OS isolation

In single-account mode the shim is the guard, unchanged: the allow
lists, the worker default for unreadable sessions, and exit 4 naming
the role, the command and the list all stand. In multi-identity mode
the shim stays as a courtesy second layer with the same lists: a
coarse token plus a fine allow list (section 2), so a confused agent
is stopped twice and a hijacked credential is still bounded by the
token.

What identities do not fix is stated plainly. `ghshim` already notes
that a reviewer can rewrite its own role file and read as worker, and
that only a separate OS user closes that hole: per-role tokens do not
change it, because the token follows the claimed role. Running agents
as a different OS user is therefore described as the next step up for
hosts that need it, not built here: same allow lists, same resolver,
tighter uid boundary. #1029's sandbox stays the mechanism for running
untrusted code (throwaway clone, scrubbed tokens, no home or network);
identities stay the mechanism for bounding trusted code's credential.
Either may land first; neither assumes the other.

## 9. Interface, and the implementing tickets in order

Settings (section 3): `github.identity` plus the six per-role keys,
registered in the settings registry with the documented defaults,
resolved through the five layers, per-project value winning. Verbs,
documented in `docs/commands.md` in the implementing PRs, not in this
doc:

| Verb | Exit codes |
| --- | --- |
| `korapy identities setup [--ack]` | 0 every check passes, 1 a check fails, 3 GitHub unreachable, 4 configuration error |
| `korapy identities check [--json]` | 0 every identity proves its section 2 minimum and holds nothing more at the effective level (section 5), 1 a check fails, 3 GitHub unreachable, 4 configuration error |

The doctor's advisory `identities` row (section 1) never fails and
never changes an exit code; the acknowledged flag is host state.

Ordered implementing tickets, with tests (`unittest`, fakes at the
seams: a fake `gh` runner, a fake forge, a fake token source; no
network, no real accounts, no real token files outside temp dirs):

1. The settings and the resolver: the seven keys in the registry,
   `identity(role)` with the fallback and the four source shapes,
   `token_for(source)` with the owner-only file check, the
   read-only `profile:NAME` read (`gh auth token --user NAME` in
   the `gh` seam, never a switch, unknown NAME exits 4), the token
   cache keyed per `(role, full source value)` (for example
   `worker:env:VARNAME`) with
   drop-on-credential-failure, and the absolute-path rule for
   `file:` values in the environment and CLI-flag layers; unit
   tests over plain data (unknown shape exits 4, unset role falls
   back, group-readable file refuses naming the fix, relative path
   in an env layer exits 4, one identity's cached token never
   serves another).
2. The verbs and the doctor row: `setup` printing the six steps with
   per-step checks, `check` rendering the matrix from a fake forge
   with the merge verdict folded over the fake protection state,
   the advisory row (warn until ack or multi-identity, ok after,
   never fail), and `--ack` persisting the flag; tests pin each exit
   code and the never-nag rule.
3. Budgets per identity: pacer sub-balances keyed by `(repo, role,
   full source value)` (old state files without the keys pace as one
   shared balance, the same `.get` default rule as doc 19 section
   1), per-identity `rate-limit` reporting, and the snapshot
   `github` strings; tests prove one identity's reset never
   throttles another and that rotation keeps the balance (no
   token-derived key).
4. Commit identity: the pure `author_for(role, login)` resolver and
   the launch overlay wiring (login resolved once per launch
   through the forge adapter), with tests pinning the
   login-to-address mapping over plain pairs, the
   single-account no-change rule, and the launch-time login-read
   failure (exit 3 with the `needs you` item, and no fallback
   author).
5. Degraded modes: revoked-token exit 3 with the `needs you` item and
   no silent fallback (a test proves the fallback never fires), the
   named missing-permission fix lines, and the mid-ticket switch rule
   with the revoked-pattern claim release.
6. Docs freshness in the last implementing PR: `commands.md` gains
   the two `identities` rows plus the per-identity `github
   rate-limit` reporting row (the table test fails without them the
   moment the verbs exist), `configuration.md` gains the seven rows
   from the registry by construction, and `guide.md` gains a section
   walking the setup with parsed shell blocks. The root README gains
   nothing (no pitch, install or quickstart change).

Options:
1. Per-role tokens, single-account default (recommended)
2. Single account only; drop this design
3. Per-role tokens on the operator account, no second one
4. One agent token shared by every role
