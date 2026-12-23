.PHONY: help bootstrap deps sync setup-hooks test test-matrix test-pinned format lint typecheck audit check pre-pr-check install dist release changelog tui tui-check

PYTHONS ?= 3.11 3.14
PINNED := $(shell cat .python-version 2>/dev/null)
UNITTEST = python -m unittest discover -t . -s tests
# MATRIX=1 runs the full interpreter matrix (CI); the local default is the
# pinned interpreter only, so one green proof per tree is cheap to mint.
MATRIX ?= 0
# The lane is opt-in: LANE=1 queues this invocation on the shared test
# lane, LANE=0 forces no lane, and unset the agent overlay's
# KORAPY_LANE=1 decides (every agent unit exports it, a person's shell
# never does). The make variable wins over the environment.
LANE ?=
export LANE
LANE_TESTS = $(if $(filter 1,$(LANE)),korapy lane run --name tests --,$(if $(LANE),,$(if $(filter 1,$(KORAPY_LANE)),korapy lane run --name tests --)))

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/:.*## /\t/' | expand -t 16

bootstrap: ## First run: needs only uv; sets up Python, the venv, the hooks, then checks the host
	@command -v uv >/dev/null || { \
	  echo "bootstrap: uv is missing. Install it, open a new shell, and re-run make bootstrap:"; \
	  echo; echo "  curl -LsSf https://astral.sh/uv/install.sh | sh"; exit 1; }
	uv sync --locked
	@$(MAKE) --no-print-directory setup-hooks
	@$(MAKE) --no-print-directory deps

deps: ## Check the host programs in system-deps.toml; print how to install what is missing
	@uv run --locked korapy deps

sync: ## Install the locked environment into .venv
	uv sync --locked

setup-hooks: ## Point git at .githooks, register the mergiraf driver, rerere and zdiff3
	git config core.hooksPath .githooks
	uv run --locked python -m korapy.mergesetup
	@echo "git hooks installed (commit-msg, pre-commit, pre-push)"

test: ## Run the unittest suite on the pinned Python through the test lane
	uv run --locked $(LANE_TESTS) $(UNITTEST) -v

test-pinned: ## Run the suite once on the pinned interpreter, stamping the proof
	@cache=$$(uv run --locked korapy paths cache --mkdir) && \
	tree_before=$$(git rev-parse 'HEAD^{tree}') && \
	logdir=$$(mktemp -d "$$cache/check-logs.XXXXXX") && \
	uv run --locked $(LANE_TESTS) $(UNITTEST) >"$$logdir/python-pinned.log" 2>&1; \
	code=$$?; \
	if [ "$$code" = "75" ]; then echo "test-pinned: test lane busy, retry to reuse the running suite's proof"; rm -rf "$$logdir"; exit 75; fi; \
	if [ "$$code" != "0" ]; then echo "test-pinned: pinned suite failed; last 80 lines of the log:"; tail -n 80 "$$logdir/python-pinned.log" 2>/dev/null || true; exit 1; fi; \
	rm -rf "$$logdir" && \
	tree_after=$$(git rev-parse 'HEAD^{tree}') && \
	if [ "$$tree_before" != "$$tree_after" ]; then \
	  echo "test-pinned: suite passed on $(PINNED) (tree changed mid-run, no proof stamped)"; \
	elif [ -z "$$(git status --porcelain)" ]; then \
	  now=$$(date +%s) && \
	  printf '%s %s %s\n' "$$tree_before" "$(PINNED)" "$$now" >"$$cache/korapy-check-stamp-$$tree_before" && \
	  echo "test-pinned: the green proof passed on $(PINNED) (proof in $$cache/korapy-check-stamp-$$tree_before)"; \
	else \
	  echo "test-pinned: suite passed on $(PINNED) (tree is dirty, no proof stamped)"; \
	fi

test-matrix: ## Run the suite on every supported Python in parallel (PYTHONS="3.11 3.14")
	@cache=$$(uv run --locked korapy paths cache --mkdir) && \
	tree_before=$$(git rev-parse 'HEAD^{tree}') && \
	logdir=$$(mktemp -d "$$cache/check-logs.XXXXXX") && \
	for v in $(PYTHONS); do \
	  (uv run --locked --isolated --python $$v $(LANE_TESTS) $(UNITTEST) >"$$logdir/python-$$v.log" 2>&1; echo $$? >"$$logdir/python-$$v.status") & \
	done; wait; \
	fail=0; busy=0; for v in $(PYTHONS); do \
	  code=$$(cat "$$logdir/python-$$v.status" 2>/dev/null); \
	  if [ "$$code" = "75" ]; then echo "test-matrix: Python $$v lane busy, retry to reuse the running suite's proof"; busy=1; \
	  elif [ "$$code" != "0" ]; then echo "test-matrix: Python $$v failed; last 80 lines of the log:"; tail -n 80 "$$logdir/python-$$v.log" 2>/dev/null || true; fail=1; fi; \
	done; \
	if [ $$fail != 0 ]; then echo "test-matrix: logs kept in $$logdir"; exit 1; fi; \
	if [ $$busy != 0 ]; then rm -rf "$$logdir"; echo "test-matrix: test lane busy, retry to reuse the running suite's proof"; exit 75; fi; \
	rm -rf "$$logdir" && \
	tree_after=$$(git rev-parse 'HEAD^{tree}') && \
	if [ "$$tree_before" != "$$tree_after" ]; then \
	  echo "test-matrix: suite passed on $(PYTHONS) (tree changed mid-run, no proof stamped)"; \
	elif [ -z "$$(git status --porcelain)" ]; then \
	  now=$$(date +%s) && \
	  printf '%s %s %s\n' "$$tree_before" "$(PYTHONS)" "$$now" >"$$cache/korapy-check-stamp-$$tree_before" && \
	  echo "test-matrix: the green matrix passed on $(PYTHONS) (proof in $$cache/korapy-check-stamp-$$tree_before)"; \
	else \
	  echo "test-matrix: suite passed on $(PYTHONS) (tree is dirty, no proof stamped)"; \
	fi

format: ## Format the code (ruff, through uv)
	uv format --preview-features format-command

lint: ## Fail when the code is not formatted or ruff check fails
	uv format --check --preview-features format-command
	uv run --locked ruff check

typecheck: ## Type-check the project (ty, through uv)
	uv check --locked --preview-features check-command

lockcheck: ## Fail when the locked dependencies are stale
	uv lock --check

audit: ## Check the locked dependencies for known vulnerabilities
	uv audit --locked

check: lint lockcheck typecheck $(if $(filter 1,$(MATRIX)),test-matrix,test-pinned) ## Check: full matrix with MATRIX=1 (CI), else the pinned proof

pre-pr-check: ## Takeoff ritual: PR_BODY=<file> required, TEST=1 also runs the suite
	@uv run --script scripts/pre_pr_check.py --body "$(PR_BODY)" --pythons "$(PINNED)" $(if $(filter 1,$(TEST)),--test,)

install: ## Install the korapy CLI for your user from this checkout (uv tool)
	uv tool install --reinstall .

# Keep the `; \` chain intact: the trap fires only after `uv build`.
dist: ## Build the wheel and the sdist with uv, writing SHA256SUMS next to them
	@trap 'rm -f src/korapy/_build_info.py' EXIT; \
	commit=$$(git rev-parse HEAD 2>/dev/null || true); \
	if [ -n "$$commit" ]; then printf 'BUILD_COMMIT = "%s"\n' "$$commit"; else printf 'BUILD_COMMIT = None\n'; fi > src/korapy/_build_info.py; \
	rm -f dist/korapy-* dist/SHA256SUMS; \
	uv build --clear
	cd dist && sha256sum korapy-*.whl korapy-*.tar.gz > SHA256SUMS

release: ## Cut a release: VERSION=X.Y.Z required, DRY=1 prints without changing
	uv run --script scripts/release.py $(if $(DRY),--dry-run) $(VERSION)

changelog: ## Regenerate only the Unreleased section of CHANGELOG.md from the history
	uv run --script scripts/changelog.py update --relative-links

# The named build contexts the TUI image needs beyond tui/ itself,
# the one place listing them: passed as argv to korapy.tuibuild by the
# `tui` Docker fallback and used directly by `tui-check`, so the two
# Docker recipes agree.
TUI_BUILD_CONTEXTS = --build-context fixture=docs/assets --build-context words=src/korapy/web/next

# The prune step of the `tui-check` image stage: `TUI_PRUNE_PRE` records
# the image ID the tag points to before the build; `TUI_PRUNE_POST`
# (with `$$code` and `$$prev` set) removes that ID by ID after a
# successful retag, never forced and never by tag, so only the latest
# TUI image is kept. A failed or skipped build removes nothing; a
# refused removal prints a note and never fails the build; the build
# cache layers are left to the daemon. The `tui` Docker fallback keeps
# the same step inside korapy.tuibuild, pinned by its own tests.
TUI_PRUNE_PRE = prev=$$(docker image inspect korapy-tui:local --format "{{.Id}}" 2>/dev/null || true)
TUI_PRUNE_POST = new=$$(docker image inspect korapy-tui:local --format "{{.Id}}" 2>/dev/null || true); if [ "$$code" = "0" ] && [ -n "$$prev" ] && [ -n "$$new" ] && [ "$$prev" != "$$new" ]; then docker image rm "$$prev" >/dev/null 2>&1 || echo "tui: leaving previous image $$prev in place"; fi

tui: ## Build the TUI natively with cargo when it is on PATH (DOCKER=1 forces the Docker build), with no lane queue unless LANE=1 opts in.
	uv run --locked $(LANE_TESTS) python -m korapy.tuibuild $(TUI_BUILD_CONTEXTS)

tui-check: ## The Rust gate: fmt, clippy as errors, tests, the image test stage when Docker is available, and the pty smoke test
	uv run --locked $(LANE_TESTS) sh -c 'cd tui && cargo fmt --check && CARGO_BUILD_JOBS=2 cargo clippy --locked --offline --all-targets -- -D warnings && CARGO_BUILD_JOBS=2 cargo test --locked --offline'
	uv run --locked $(LANE_TESTS) sh -c 'command -v docker >/dev/null || { echo "tui-check: no docker on this host, image stage skipped"; exit 0; }; $(TUI_PRUNE_PRE); docker buildx build -f tui/Dockerfile $(TUI_BUILD_CONTEXTS) --target build -t korapy-tui:local --load tui; code=$$?; if [ "$$code" != "0" ]; then exit $$code; fi; $(TUI_PRUNE_POST)'
	uv run --locked $(LANE_TESTS) python -m unittest tests.test_tui_smoke -v
