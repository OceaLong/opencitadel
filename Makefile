.PHONY: configure quickstart build lint quality-check test test-api test-api-strict test-capacity test-ui test-sandbox test-mcp-runner test-patrol test-patrol-fixtures test-actuator acceptance-e2e eval-gate

# Single source of truth for first-party Python lint scope (paths relative to
# api/, where the ruff-carrying venv lives). CI calls `make lint` — extend the
# scope here, not in .github/workflows/ci.yml.
PY_LINT_PATHS := . ../ops-actuator ../ops-collector ../sandbox ../mcp-runner ../scripts ../demo

configure:
	@bash scripts/configure-local.sh

quickstart:
	@bash scripts/quickstart.sh

build:
	docker compose build opencitadel-sandbox opencitadel-mcp-runner opencitadel-api opencitadel-execution-kernel opencitadel-ui

lint:
	cd api && uv run ruff check --config ../ruff.toml $(PY_LINT_PATHS)
	cd api && uv run ruff format --config ../ruff.toml --check $(PY_LINT_PATHS)

quality-check: lint
	cd api && uv run lint-imports
	cd api && uv run pytest -q \
		tests/app/contracts/test_architecture_debt.py \
		tests/app/contracts/test_quality_baseline.py \
		tests/app/contracts/test_explicit_composition_boundaries.py \
		tests/app/contracts/test_runtime_deployment_contract.py \
		tests/app/test_app_factory_process.py \
		tests/app/test_execution_kernel_process.py
	cd ui && npm run format:check
	cd ui && npm run i18n:check
	cd ui && npm run api:check
	cd ui && npm run typecheck
	cd ui && npm run lint

test-api:
	cd api && uv run pytest -q --ignore=tests/app/integration/test_execution_visualization_closed_loop.py

# Strict mode: Postgres/Redis-backed suites FAIL (not skip) when the backing
# services are unavailable — the anti-false-green variant CI relies on.
test-api-strict:
	cd api && OPENCITADEL_REQUIRE_POSTGRES_TESTS=1 OPENCITADEL_REQUIRE_REDIS_TESTS=1 uv run pytest -q --ignore=tests/app/integration/test_execution_visualization_closed_loop.py

# Capacity evidence helpers use API dependencies but live with their tooling.
# This suite includes large local proof fixtures; run it explicitly.
test-capacity:
	cd api && ENV=test PYTHONPATH=.:tests/scripts:.. uv run pytest -q ../scripts/execution_capacity/tests

test-ui:
	cd ui && npm run test

test-sandbox:
	cd sandbox && uv run pytest -q

test-mcp-runner:
	cd mcp-runner && uv run pytest -q

test-patrol:
	cd ops-collector && uv run pytest -q
	cd api && uv run pytest -q tests/app/domain/models/test_patrol_pack.py tests/app/domain/services/test_patrol_assertion_engine.py tests/app/application/services/test_patrol_pack_service.py tests/app/application/services/test_patrol_run_service.py

test-patrol-fixtures:
	./scripts/run-patrol-fixtures.sh

test-actuator:
	cd ops-actuator && uv run pytest -q
	cd api && uv run pytest -q \
		tests/app/alembic/test_greenfield_schema.py \
		tests/app/application/execution/test_activity_worker.py \
		tests/app/application/execution/test_family_decisions.py \
		tests/app/application/services/test_patrol_remediation_service.py \
		tests/app/contracts/test_greenfield_execution_boundaries.py \
		tests/app/integration/test_patrol_remediation_rbac.py

acceptance-e2e:
	./scripts/run-acceptance-e2e.sh

# Blocking evaluation gate: replay_full of a versioned bundle, zero provider calls.
# Paths are relative to the repository root. Exit 0 pass, 1 thresholds not met,
# 2 replay mismatch / infrastructure / invalid input. Refuses unless ENV=test.
EVAL_GATE_BUNDLE ?= api/evaluation_gate/bundle
EVAL_GATE_THRESHOLDS ?= api/evaluation_gate/eval-gate.yaml

eval-gate:
	cd api && uv run python -m app.eval_gate --bundle $(abspath $(EVAL_GATE_BUNDLE)) --thresholds $(abspath $(EVAL_GATE_THRESHOLDS)) --junit ../tmp/eval-gate/junit.xml --summary ../tmp/eval-gate/summary.md

# Full first-party test surface. quality-check carries the lint/i18n/contract
# gates; sandbox / ops-collector / ops-actuator suites run via their targets.
test: quality-check test-api test-ui test-sandbox test-mcp-runner test-patrol test-actuator
