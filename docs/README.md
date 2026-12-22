# Docs

| Document | What it is |
| --- | --- |
| [`00-design.md`](00-design.md) | the design: the problem, where korapy's line falls, and how the pieces fit |
| [`01-onboarding.md`](01-onboarding.md) | onboarding a project in the inline or split layout, and the layout decisions behind it |
| [`02-accounts-quota.md`](02-accounts-quota.md) | the accounts file, quota readers, the ledger, and the gate over model chains |
| [`03-muse-runtime.md`](03-muse-runtime.md) | design for the muse runtime adapter: argv, overlay, sessions, resume, errors, quota, sandbox, tests |
| [`04-dispatch-loop.md`](04-dispatch-loop.md) | the dispatch loop: process model, eligibility, ordering, claims, lifecycle, safety |
| [`05-dashboard-api.md`](05-dashboard-api.md) | design for the read-only dashboard API: routes, loopback HTTP plus SSE, token rules, schema stability, test plan, tickets |
| [`06-korapy-new.md`](06-korapy-new.md) | design for `korapy new`: scaffold templates, the `init` writer, the forge side, label bootstrap, idempotence, test plan, tickets |
| [`07-board-fields.md`](07-board-fields.md) | the board-field tracker variant: project board fields behind the tracker interface, and the tickets to build it |
| [`08-hub-multihost.md`](08-hub-multihost.md) | the hub design: multi-host claims, leases, the aggregated dashboard, hub operations, and the rollout tickets |
| [`09-host-resource-governance.md`](09-host-resource-governance.md) | host resource governance: the host budget, per-project shares, the ledger, and the tickets to build them |
| [`10-agent-profiles.md`](10-agent-profiles.md) | agent profiles: one selectable setup (runtime, model chains, options) with local, project and per-ticket scope, and the tickets to build it |
| [`11-board-standard.md`](11-board-standard.md) | the standard project board: its fields and options, idempotent provisioning, the `korapy.toml` mapping write, adoption, doctor checks, and the tickets to build it |
| [`12-web-dashboard.md`](12-web-dashboard.md) | design for the web dashboard: a read-only browser UI over `korapy serve` and the hub, the stack choice, token handling on arbitrary devices, and the tickets to build it |
| [`13-agent-ergonomics.md`](13-agent-ergonomics.md) | agent ergonomics: wait, events, the review-report reader, merge, and the gate |
| [`14-heavy-lane.md`](14-heavy-lane.md) | the heavy lane: weighted slots, learned costs and pressure-aware admission for bursty work |
| [`15-project-hygiene.md`](15-project-hygiene.md) | project-declared hygiene rules: dev images, build caches, scratch and old sessions for gc and disk |
| [`16-tracker-repo-resolver.md`](16-tracker-repo-resolver.md) | one tracker-repo resolver for `[[repo]]` entries: the shared helper, the doctors' delegation, and the tickets to build them |
| [`17-loop-review-record.md`](17-loop-review-record.md) | reviewers that end with prose and no record: prompt-first checklist plus one loop resume |
| [`18-area-locks.md`](18-area-locks.md) | area locks for the dispatch loop: no two agents in overlapping areas |
| [`19-github-calls.md`](19-github-calls.md) | one place for every GitHub call: retry-until-reset, forge and tracker verbs, the read cache, and the tickets to build them |
| [`20-tui-dashboard.md`](20-tui-dashboard.md) | design for the ratatui TUI dashboard: a read-only Rust sub-project over the dashboard API, its panels, polling contract, Docker build gate, and the tickets to build it |
| [`21-integration-tests.md`](21-integration-tests.md) | integration and end-to-end scenario tests: a fake-host harness, a 29-scenario catalog in three tiers, a 60 second CI budget, and the tickets to build them |
| [`22-loop-owns-the-pipeline.md`](22-loop-owns-the-pipeline.md) | the loop owning the pipeline: per-ticket stages with one transition function, send-back and merge rules, triage-agent intake, and the migration that retires the coordinator's mechanical daemon |
| [`23-usage-and-quota.md`](23-usage-and-quota.md) | a tool-agnostic usage and quota interface that knows models: family-keyed states, per-ticket spend, first muse, then a second provider |
| [`24-notifier.md`](24-notifier.md) | the notifier: one interface with stdout and Telegram adapters, the tiny push criteria, the volume controls, the secrets rule, the shared source with the dashboard, and the tickets to build it |
| [`25-getting-started.md`](25-getting-started.md) | getting started from nothing to a working korapy: one guided verb, the same shape for a person and an agent, and the tickets to build it |
| [`26-changelog.md`](26-changelog.md) | the release changelog: generated sections, noise folding, Highlights, and `make changelog` |
| [`27-web-ui-redesign.md`](27-web-ui-redesign.md) | the web UI redesign: twelve confusions found, one vocabulary, four views with wireframes, a visual system, static mockups, data gaps, migration and the tickets to build it |
| [`28-conflict-free-flow.md`](28-conflict-free-flow.md) | never blocked by a merge conflict: a conflict radar, a proactive integrator and file-aware scheduling |
| [`29-coordinator-wake.md`](29-coordinator-wake.md) | korapy waking its own coordinator: the cheap periodic check, the judgment-tier triggers, the budget guards, the coordinator run, park states, the decide-alone list, the upgrade verb, status and failure modes, the fleet-fed invariants and self-heal |
| [`30-releases.md`](30-releases.md) | releases: milestones, versioning and the release policy, the gate and cadence, priority labels, milestone-first ordering, and the first release |
| [`31-trusted-contributors.md`](31-trusted-contributors.md) | trusted outside contributors: a per-account trust list with levels, so their issues and pull requests join the agents' workflow with terse messages, and the tickets to build it |
| [`32-focus-and-critical-path.md`](32-focus-and-critical-path.md) | a declared top priority (focus) that shapes scheduling along the critical path and keeps milestones honest, and the tickets to build it |
| [`33-github-identities.md`](33-github-identities.md) | one GitHub identity per role, optional but recommended: a separate agent account with per-role tokens and a safe single-account default |
| [`34-batch-related-tickets.md`](34-batch-related-tickets.md) | batch related tickets into one pull request: the pair scorer, the batch state and launch path, the combined brief and review, and the tickets to build them |
| [`35-default-branch-failure-watcher.md`](35-default-branch-failure-watcher.md) | a watcher that files a ticket when the default branch has a failing job: detection beside the gate verdict, file-or-comment dedupe, ownership, rerun handling, and the tickets to build it |
| [`36-ui-review.md`](36-ui-review.md) | the UI review step on `tui` tickets: when the title scope applies, what the visual pass covers, how to render the TUI against the case, and the verb that records it |
| [`architecture-review.md`](architecture-review.md) | the architecture review: 39 ranked findings across reliability, performance, security, operability, maintainability, tests and product, what must not change, a roadmap in waves, and the decisions it needs |
| [`guide.md`](guide.md) | the operator's guide: running korapy on one host and driving a fleet with it |
| [`ticketing.md`](ticketing.md) | the ticketing rules: six earned rules with their incidents, the supported dependency syntax, and the filing gate |
| [`adr/`](adr/) | decision records |

Each numbered doc carries a `Status` line from a small vocabulary: `built` (the subject ships), `partly built` (what ships and what remains), `design` (no product code ships with that doc). `00-design.md` is the overview; per-slice build state lives on each numbered doc. `01-onboarding.md` records decisions (the R1 to R7 requirements and what each one settled) alongside the flow they shape. New decision records go in `adr/`.
