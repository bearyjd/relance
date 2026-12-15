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

# Ignores pyproject's test settings so that nothing there can deselect these.
invariants:
	PYTEST_ADDOPTS= $(UV) run python -m pytest -c /dev/null --rootdir=. tests/invariants

no-real-data:
	$(UV) run python ci/no_real_data.py

sast:
	$(UV) run bandit -q -ll -r relance ci

check: lint types unit integration invariants no-real-data sast

build:
	$(ENGINE) build -f Containerfile -t localhost/relance:ci .

smoke:
	COMPOSE="$(COMPOSE)" ci/smoke.sh

eval:
	@test -f eval/baseline.json && { echo "eval harness missing"; exit 1; } \
		|| echo "No eval baseline yet: extraction arrives in P2."
