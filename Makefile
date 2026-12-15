# For developers. CI calls the tools directly, so editing this file cannot skip a check.
SHELL := /bin/bash
ENGINE ?= $(shell command -v docker >/dev/null 2>&1 && echo docker || echo podman)
COMPOSE ?= $(if $(filter docker,$(ENGINE)),docker compose,podman-compose)
UV ?= uv

.PHONY: sync lint types unit integration invariants no-real-data sast check build smoke eval

sync:
	$(UV) sync --frozen

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .

types:
	$(UV) run mypy

unit:
	$(UV) run pytest tests/unit tests/invariants --cov --cov-report=term-missing \
		--cov-fail-under=$$(cat ci/coverage-floor.txt)

integration:
	ENGINE=$(ENGINE) ci/with-postgres.sh $(UV) run pytest tests/integration

# Same flags as ci.yml.
invariants:
	shopt -s globstar nullglob; set -e; for file in tests/invariants/**/test_*.py; do \
		PYTEST_ADDOPTS= PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 $(UV) run pytest -c /dev/null \
		--rootdir=. --confcutdir=tests/invariants --import-mode=importlib -o pythonpath=. $$file; \
	done

no-real-data:
	$(UV) run python ci/no_real_data.py --staged --show-paths

sast:
	$(UV) run bandit -q -ll --ignore-nosec --ini /dev/null -r relance ci

check: lint types unit integration invariants no-real-data sast

build:
	$(ENGINE) build -f Containerfile -t localhost/relance:ci .

smoke:
	COMPOSE="$(COMPOSE)" ci/smoke.sh

eval:
	@if [ -f eval/baseline.json ]; then $(UV) run python scripts/eval.py --baseline eval/baseline.json; \
		else echo "No eval baseline yet: extraction arrives in P2."; fi
