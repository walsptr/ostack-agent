# Use the local virtualenv binaries when present, otherwise fall back to PATH.
VENV ?= .venv
ifneq ($(wildcard $(VENV)/bin/python),)
BIN := $(VENV)/bin/
else
BIN :=
endif

.PHONY: check test lint format-check bandit fmt install wheelhouse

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

# Offline bundle of the dependencies for a RHEL 9 runtime host (needs network;
# the script uses .venv/bin/python when present, like BIN above).
wheelhouse:
	runtime/build-wheelhouse.sh
