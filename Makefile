# Makefile

PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
CONFIG ?=

default:
	@echo "Choose a target: lint, test, run, format"

.PHONY: lint lint-yaml lint-py lint-web
lint: lint-yaml lint-py lint-web

lint-yaml:
	$(PY) -m yamllint --strict .

lint-py:
	$(PY) -m black --check --diff app tests
	$(PY) -m isort --check-only --diff app tests
	$(PY) -m flake8 app tests
	$(PY) -m mypy app/krakenui
	$(PY) -m pylint app/krakenui

lint-web:
	npm run lint

.PHONY: format
format:
	$(PY) -m isort app tests
	$(PY) -m black app tests

.PHONY: test test-py test-js
test: test-py test-js

test-py:
	$(PY) -m pytest -q tests

test-js:
	node --test tests/js/

.PHONY: run
run:
	cd app && ../$(PY) -m krakenui $(if $(CONFIG),--config $(CONFIG))
