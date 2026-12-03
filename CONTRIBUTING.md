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

### Type check rules

`make typecheck` runs `uv check --locked --preview-features check-command`
(ty): the same command the pre-push hook runs, pinned by
`tests/test_typecheck.py`. The severity of every rule is pinned in
`pyproject.toml [tool.ty.rules]`; the table below is the same record, and
the test fails when the two drift apart. There is no placement for this
table under `docs/`, which documents the operator's product, so it lives
here with the development workflow.

ty and uv are young, so an upgrade can change what clean means without
any code change. A ty or uv bump goes in its own PR with the diagnostic
diff in the body: re-measure every candidate rule with
`ty check --error <rule>` on the `uv check` file set (every Python file
except PEP 723 scripts, which `uv check` skips) and record the counts.
The ty version is resolved from `uv.lock`: the dev pin names it and
`tests/test_typecheck.py` pins the two together. `make check` runs
`uv lock --check`, so a stale lock fails before the suite pays for it.
Never add a second type checker: the check stays one tool, one command.

<!-- ty-rules:start -->
| Rule | Level | Why |
| --- | --- | --- |
| `abstract-and-final-method` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `abstract-class-instantiation` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `abstract-method-call` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `abstract-method-in-final-class` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `assert-type-unspellable-subtype` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `call-to-function-with-unknown-signature` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `conflicting-declarations` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `conflicting-metaclass` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `cyclic-class-definition` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `cyclic-type-alias-definition` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `disjoint-type-is-narrowing` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `duplicate-base` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `duplicate-kw-only` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `escape-character-in-forward-annotation` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `final-on-non-method` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `final-without-value` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `implicit-string-concatenation-in-annotation` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `import-not-found` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `incompatible-attribute-override` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `incompatible-method-override` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `incompatible-mutable-override` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `incompatible-property-override` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `inconsistent-mro` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `inconsistent-overload-decorator` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `inconsistent-overload-implementation` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `index-out-of-bounds` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `instance-layout-conflict` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-argument-type` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-assignment` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-attribute-access` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-await` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-base` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-context-manager` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-dataclass` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-dataclass-field-order` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-dataclass-override` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-dataclass-post-init` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-declaration` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-exception-caught` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-explicit-override` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-explicit-return` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-frozen-dataclass-subclass` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-generator-return-type` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-generic-class` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-generic-enum` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-implicit-return` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-implicit-return-in-function-with-stub-body` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-init-type-variable` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-legacy-type-variable` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-match-pattern` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-metaclass` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-module-getattr-call` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-named-tuple` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-newtype` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-parameter-default` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-paramspec` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-protocol` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-raise` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-super-argument` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-syntax-in-forward-annotation` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-total-ordering` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-type-alias-type` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-type-arguments` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-type-checking-constant` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-type-form` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-type-guard-definition` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-type-variable-bound` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-type-variable-constraints` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-type-variable-default` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-typed-dict-field` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-typed-dict-header` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-typed-dict-key` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-typed-dict-statement` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `invalid-yield` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `isinstance-against-protocol` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `isinstance-against-typed-dict` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `lost-keyword-for-regular-parameter` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `misplaced-overload-decorator` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `missing-argument` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `missing-attribute` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `missing-module-member` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `missing-overload-implementation` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `missing-slot` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `missing-typed-dict-key` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `missing-union-attribute` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `no-matching-overload` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `non-callable-init-subclass` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `non-literal-typed-dict-key` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `not-callable` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `not-iterable` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `not-subscriptable` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `override-of-final-method` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `override-of-final-variable` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `parameter-already-assigned` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `positional-only-parameter-as-kwarg` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `raw-string-type-annotation` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `shadowed-type-variable` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `static-assert-error` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `subclass-of-final-class` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `super-call-in-named-tuple-method` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `too-many-positional-arguments` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `type-assertion-failure` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `unavailable-implicit-super-arguments` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `unbound-type-variable` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `unknown-argument` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `unknown-typed-dict-constructor-key` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `unresolved-reference` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `unsupported-bool-conversion` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `unsupported-operator` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `zero-stepsize-in-slice` | error | ty default; pinned so an upgrade cannot weaken it silently |
| `ambiguous-protocol-member` | error | no findings at pin time; enabled |
| `blanket-ignore-comment` | error | no findings at pin time; enabled |
| `deprecated` | error | no findings at pin time; enabled |
| `division-by-zero` | error | no findings at pin time; enabled |
| `dynamic-function-decorator-return` | error | no findings at pin time; enabled |
| `experimental-syntax` | error | no findings at pin time; enabled |
| `ineffective-final` | error | no findings at pin time; enabled |
| `invalid-enum-member-annotation` | error | no findings at pin time; enabled |
| `invalid-ignore-comment` | error | no findings at pin time; enabled |
| `invalid-legacy-positional-parameter` | error | no findings at pin time; enabled |
| `invalid-named-tuple-override` | error | no findings at pin time; enabled |
| `mismatched-enum-name` | error | no findings at pin time; enabled |
| `mismatched-namedtuple-name` | error | no findings at pin time; enabled |
| `mismatched-newtype-name` | error | no findings at pin time; enabled |
| `mismatched-paramspec-name` | error | no findings at pin time; enabled |
| `mismatched-sentinel-name` | error | no findings at pin time; enabled |
| `mismatched-type-alias-name` | error | no findings at pin time; enabled |
| `mismatched-typeddict-name` | error | no findings at pin time; enabled |
| `mismatched-typevar-name` | error | no findings at pin time; enabled |
| `mismatched-typevartuple-name` | error | no findings at pin time; enabled |
| `missing-direct-dependency` | error | no findings at pin time; enabled |
| `possibly-missing-attribute` | error | no findings at pin time; enabled |
| `possibly-missing-implicit-call` | error | no findings at pin time; enabled |
| `possibly-missing-import` | error | no findings at pin time; enabled |
| `possibly-missing-submodule` | error | no findings at pin time; enabled |
| `pydantic-discarded-extra-argument` | error | no findings at pin time; enabled |
| `redundant-cast` | error | no findings at pin time; enabled |
| `redundant-condition` | error | no findings at pin time; enabled |
| `redundant-final-classvar` | error | no findings at pin time; enabled |
| `renamed-rule-in-ignore-comment` | error | no findings at pin time; enabled |
| `single-overload` | error | no findings at pin time; enabled |
| `subclass-of-dataclass-with-order` | error | no findings at pin time; enabled |
| `suspicious-type-is-narrowing` | error | no findings at pin time; enabled |
| `truthiness-test-of-callable` | error | no findings at pin time; enabled |
| `truthiness-test-of-iterable` | error | no findings at pin time; enabled |
| `undefined-reveal` | error | no findings at pin time; enabled |
| `unknown-rule-in-ignore-comment` | error | no findings at pin time; enabled |
| `unresolved-global` | error | no findings at pin time; enabled |
| `unsound-yield` | error | no findings at pin time; enabled |
| `unsupported-base` | error | no findings at pin time; enabled |
| `unsupported-dynamic-base` | error | no findings at pin time; enabled |
| `unused-awaitable` | error | no findings at pin time; enabled |
| `unused-ignore-comment` | error | no findings at pin time; enabled |
| `unused-type-ignore-comment` | error | no findings at pin time; enabled |
| `useless-overload-body` | error | no findings at pin time; enabled |
| `disjoint-cast` | error | 1 findings, fixed in #1172 |
| `possibly-unresolved-reference` | error | 2 findings, fixed in #1172 |
| `redundant-condition-strict` | error | 29 findings, fixed in #1172 |
| `unsound-assignment` | error | 9 findings, fixed in #1172 |
| `missing-override-decorator` | ignore | 429 findings at pin time; follow-up #1184 |
| `missing-type-argument` | ignore | 420 findings at pin time; follow-up #1184 |
| `truthiness-test-of-none-union` | ignore | 64 findings at pin time; follow-up #1184 |
| `unsound-return` | ignore | 122 findings at pin time; follow-up #1184 |
<!-- ty-rules:end -->

## Review gate

1. Develop in the worktree, tests first, with your own verification.
2. Dispatch a separate reviewer: a different agent, not the author, with no stake in the change.
3. Fix small findings in place, or file the rest as issues with `needs-triage` and a priority label.
4. Takeoff: `make pre-pr-check PR_BODY=<file>`, plus `TEST=1` for the full suite, and `make check`.
5. Open the PR once, ready for review: `Closes #N` first, then what and why, then a `## Review` section.

Where this file and `AGENTS.md` disagree, `AGENTS.md` wins.
