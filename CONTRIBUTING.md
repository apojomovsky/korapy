# Contributing

korapy is opinionated: one fact in one place, pure cores with thin seams, and no test that touches the outside world. `AGENTS.md` has the full rules, and they apply to human contributors too. If a change could go several ways, ask in an issue first: a scope question is cheaper there than in a PR.

## Setup

```bash
make bootstrap    # Python, the locked environment, git hooks, then the host check
```

`make setup-hooks` (part of the bootstrap) points git at `.githooks`
and registers the merge setup in the clone's git config: the mergiraf
driver when the program is on PATH, plus `rerere.enabled`,
`rerere.autoupdate` and `merge.conflictstyle=zdiff3`, so a conflict
resolved once is resolved the same way when it recurs. Every worktree
of the clone shares that config. The `.gitattributes` file routes
Python, TOML, YAML, JSON, Markdown and shell files to `merge=mergiraf`
and the append-only index (`docs/README.md`) to `merge=union`; without the driver git
falls back to its line merge, so nothing breaks for a contributor who
lacks it. `korapy doctor` reports the setup in its `merge-setup` row.

## Loop

1. Write the tests first, with fakes at the seams (`unittest`, never `pytest`).
2. Work in a worktree under `.worktrees/`, on a branch named `<type>/<issue>-<slug>`, never on `master`.
3. Commit with Conventional Commits: a single subject line, at most 3 lines, no trailers, no em-dashes. The subject must say what changed for a reader: `CHANGELOG.md` is generated from subjects by `scripts/changelog.py` (see `docs/26-changelog.md`), so never hand-edit between its generated markers.
4. Run `make check`: lint (format check plus `ruff check` with the measured rule set and the seam bans from `pyproject.toml`), type check, and the suite on Python 3.11 and 3.14. A green matrix stamps its proof under the cache dir, so the pre-push hook and the takeoff skip their gates for the identical clean tree instead of running them again. Either proof is cache state, never trusted across trees: a dirty tree, or a missing, stale, corrupt or foreign proof, always runs the gates. The local hooks stay fast on purpose: pre-commit runs the format check, `ruff check` on the staged Python files, plus a staged-line scan (every `# noqa` on an added line needs its codes and a reason) and no tests, and pre-push runs the type check plus only the tests the push touches (neither for a docs-only push). The AST guard in `tests/test_board_items_query.py` is the one enforcement of "no module binds the same top-level name twice"; it runs in the suite. The ruff configuration in `pyproject.toml` is the one enforcement of the seam and layering bans; `tests/test_lintconfig.py` pins it.
5. Merge `origin/master` into your branch when master moves on; never rebase a pushed branch.

## Review gate

1. Develop in the worktree, tests first, with your own verification.
2. Dispatch a separate reviewer: a different agent, not the author, with no stake in the change.
3. Fix small findings in place, or file the rest as issues with `needs-triage` and a priority label.
4. Takeoff: `make pre-pr-check PR_BODY=<file>`, plus `TEST=1` for the full suite, and `make check`.
5. Open the PR once, ready for review: `Closes #N` first, then what and why, then a `## Review` section.

Where this file and `AGENTS.md` disagree, `AGENTS.md` wins.
