.DEFAULT_GOAL := help
.PHONY: help install lint format test test-integration check hooks clean download process \
	up down db-up db-init db-shell poll poll-loop airflow-db airflow-build airflow-logs

help:  ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

install:  ## Create .venv, install package + dev deps, install git hooks
	uv sync
	uv run pre-commit install

lint:  ## Check code with ruff (no changes)
	uv run ruff check .
	uv run ruff format --check .

format:  ## Auto-fix lint issues and format code
	uv run ruff check --fix .
	uv run ruff format .

test:  ## Run the fast tests (no services needed)
	uv run pytest

test-integration:  ## Run the tests that need services (start them first: make db-up)
	uv run pytest -m integration

check:  ## Run every pre-commit hook on every file
	uv run pre-commit run --all-files

download:  ## Download Rijden de Treinen monthly services into data/raw (skips existing)
	uv run python -m ns_delay.download

process:  ## Convert raw monthly CSVs in data/raw to Parquet in data/processed (overwrites)
	uv run python -m ns_delay.process

up:  ## Start everything (Postgres + Airflow, UI at http://localhost:8080) and wait until healthy
	docker compose up -d --wait

down:  ## Stop and remove all containers (data and logs in the volumes are kept)
	docker compose down

db-up:  ## Start only Postgres and wait until it is healthy
	docker compose up -d --wait postgres

db-init:  ## Create the database tables (safe to re-run; needs make db-up)
	uv run python -m ns_delay.db

airflow-db:  ## Create Airflow's database and user in Postgres (safe to re-run; needs make db-up)
	uv run python -m ns_delay.airflow_db

poll:  ## Poll NS live departures for the configured stations once (needs make db-init)
	uv run python -m ns_delay.poll

poll-loop:  ## Poll every 5 minutes until Ctrl-C (until Airflow takes over)
	uv run python -m ns_delay.poll --loop

airflow-build:  ## Rebuild the Airflow image (after changing dependencies or the Dockerfile)
	docker compose build

airflow-logs:  ## Follow the Airflow logs (Ctrl-C to stop following)
	docker compose logs -f airflow-api-server airflow-scheduler airflow-dag-processor

db-shell:  ## Open psql inside the Postgres container
	docker compose exec postgres sh -c 'psql -U "$$POSTGRES_USER" -d "$$POSTGRES_DB"'

clean:  ## Remove caches
	rm -rf .ruff_cache .pytest_cache
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
