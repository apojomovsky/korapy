.PHONY: help bootstrap deps sync setup-hooks test test-matrix format lint typecheck audit check pre-pr-check install dist release changelog

PYTHONS ?= 3.11 3.14
UNITTEST = python -m unittest discover -t . -s tests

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

test: ## Run the unittest suite on the pinned Python
	uv run --locked $(UNITTEST) -v

test-matrix: ## Run the suite on every supported Python in parallel (PYTHONS="3.11 3.14")
	@cache=$$(uv run --locked korapy paths cache --mkdir) && \
	tree_before=$$(git rev-parse 'HEAD^{tree}') && \
	logdir=$$(mktemp -d "$$cache/check-logs.XXXXXX") && \
	for v in $(PYTHONS); do \
	  (uv run --locked --isolated --python $$v $(UNITTEST) >"$$logdir/python-$$v.log" 2>&1; echo $$? >"$$logdir/python-$$v.status") & \
	done; wait; \
	fail=0; for v in $(PYTHONS); do \
	  code=$$(cat "$$logdir/python-$$v.status" 2>/dev/null); \
	  if [ "$$code" != "0" ]; then echo "test-matrix: Python $$v failed (see $$logdir/python-$$v.log)"; fail=1; fi; \
	done; \
	if [ $$fail != 0 ]; then echo "test-matrix: logs kept in $$logdir"; exit 1; fi; \
	rm -rf "$$logdir" && \
	tree_after=$$(git rev-parse 'HEAD^{tree}') && \
	if [ "$$tree_before" != "$$tree_after" ]; then \
	  echo "test-matrix: suite passed on $(PYTHONS) (tree changed mid-run, no proof stamped)"; \
	elif [ -z "$$(git status --porcelain)" ]; then \
	  now=$$(date +%s) && \
	  printf '%s %s %s\n' "$$tree_before" "$(PYTHONS)" "$$now" >"$$cache/korapy-check-stamp" && \
	  echo "test-matrix: the green matrix passed on $(PYTHONS) (proof in $$cache/korapy-check-stamp)"; \
	else \
	  echo "test-matrix: suite passed on $(PYTHONS) (tree is dirty, no proof stamped)"; \
	fi

format: ## Format the code (ruff, through uv)
	uv format --preview-features format-command

lint: ## Fail when the code is not formatted
	uv format --check --preview-features format-command

typecheck: ## Type-check the project (ty, through uv)
	uv check --locked --preview-features check-command

audit: ## Check the locked dependencies for known vulnerabilities
	uv audit --locked

check: lint typecheck test-matrix ## Everything CI runs

pre-pr-check: ## Takeoff ritual: PR_BODY=<file> required, TEST=1 also runs the suite
	@uv run --script scripts/pre_pr_check.py --body "$(PR_BODY)" --pythons "$(PYTHONS)" $(if $(filter 1,$(TEST)),--test,)

install: ## Install the korapy CLI for your user from this checkout (uv tool)
	uv tool install --reinstall .

dist: ## Build the wheel and the sdist with uv, writing SHA256SUMS next to them
	@trap 'rm -f src/korapy/_build_info.py' EXIT; \
	commit=$$(git rev-parse HEAD 2>/dev/null || true); \
	if [ -n "$$commit" ]; then printf 'BUILD_COMMIT = "%s"\n' "$$commit"; else printf 'BUILD_COMMIT = None\n'; fi > src/korapy/_build_info.py; \
	uv build --clear
	cd dist && sha256sum korapy-*.whl korapy-*.tar.gz > SHA256SUMS

release: ## Cut a release: VERSION=X.Y.Z required, DRY=1 prints without changing
	uv run --script scripts/release.py $(if $(DRY),--dry-run) $(VERSION)

changelog: ## Regenerate only the Unreleased section of CHANGELOG.md from the history
	uv run --script scripts/changelog.py update --relative-links
