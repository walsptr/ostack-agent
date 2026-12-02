# Use the local virtualenv binaries when present, otherwise fall back to PATH.
VENV ?= .venv
ifneq ($(wildcard $(VENV)/bin/python),)
BIN := $(VENV)/bin/
else
BIN :=
endif

.PHONY: check test lint format-check bandit fmt install

check: test lint format-check bandit

test:
	$(BIN)pytest -q

lint:
	$(BIN)ruff check .

format-check:
	$(BIN)ruff format --check .

bandit:
	$(BIN)bandit -q -r src

fmt:
	$(BIN)ruff format .

install:
	$(BIN)pip install -e '.[dev,tui]'
