# Follow-up issue draft: remote-host unreachable rows (maintainer tooling)

File this as a GitHub issue, then delete this file before opening
the PR. Suggested labels: `needs-triage` plus a `priority:*` label.
Lint the body with `korapy ticket lint FILE` before filing.

---

Title: feat(tui): an unreachable remote host reads `unreachable since HH:MM` with its last state dimmed

Body:

The local-fleet change keeps the local fleet on the direct read and
removes the saved-copy feed. That change covers the local host only:
when more than one host is registered, an unreachable remote host
has no row of its own yet.

Repro: register two hosts, take the remote host down, keep the local
fleet healthy. No row reads `unreachable since`, so the operator
cannot tell the remote host is down.

Expected: a row for a host that cannot be reached reads
`unreachable since HH:MM`, shows its last known state dimmed with
its age, and never prints a live-looking status word from a saved
copy. A reachable host reads as live.

Acceptance:

- [ ] A rendered-frame test with two hosts registered and the
      remote fake down reads `unreachable since` with the dimmed
      last state and its age.
- [ ] A rendered-frame test with the remote fake reachable reads
      the remote row as live.
- [ ] No live-looking status word ever renders from a saved copy
      for an unreachable host.
- [ ] The new words follow the TUI banned-word rule in
      `docs/20-tui-dashboard.md`.
