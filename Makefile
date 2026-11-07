# Developer shortcuts. Every target is a thin wrapper around one command, so
# reading this file is enough to run the same thing without make.

PY ?= python

.PHONY: help install test test-integration smoke lint format format-check typecheck check lock up down logs

help:
	@echo "install           install runtime (locked) + dev dependencies"
	@echo "test              unit tests"
	@echo "test-integration  tests against PostgreSQL (needs TEST_DATABASE_URL)"
	@echo "smoke             start the stack with docker compose and probe it"
	@echo "lint / format     ruff check / black + isort"
	@echo "typecheck         mypy"
	@echo "check             everything CI runs except integration tests"
	@echo "lock              regenerate requirements.lock (needs Docker)"
	@echo "up / down / logs  docker compose stack"

install:
	$(PY) -m pip install --require-hashes -r requirements.lock
	$(PY) -m pip install -r requirements-dev.txt

test:
	$(PY) -m pytest -q

test-integration:
	$(PY) -m pytest -m integration -q -rs

smoke:
	sh scripts/smoke.sh

lint:
	$(PY) -m ruff check .

format:
	$(PY) -m isort bot tests scripts
	$(PY) -m black bot tests scripts

format-check:
	$(PY) -m isort --check-only bot tests scripts
	$(PY) -m black --check bot tests scripts

typecheck:
	$(PY) -m mypy bot

check: lint format-check typecheck test

lock:
	sh scripts/lock-deps.sh

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f bot
