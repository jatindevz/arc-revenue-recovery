# ARC — one-command entry points.
#
# `make demo` is the path a reviewer takes: it sets up a virtualenv, trains the
# scorer, runs a batch, and prints the honest evaluation. It needs no credentials
# and no network.

PY      := .venv/bin/python
PIP     := .venv/bin/pip
VENV    := .venv
PORT    ?= 8080
EVENTS  ?= 600
TRAIN_EVENTS ?= 6000

export PYTHONPATH := src

.PHONY: help
help:
	@echo "ARC — Autonomous Recovery Controller"
	@echo ""
	@echo "  make demo        setup + train + run a batch + print the evaluation"
	@echo "  make setup       create .venv and install pinned dependencies"
	@echo "  make train       fit the recoverability scorer (temporal split)"
	@echo "  make run         run a recovery batch (EVENTS=$(EVENTS))"
	@echo "  make compare     ARC vs a rules-only baseline on the same batch"
	@echo "  make ingest FILE= run the pipeline over a real payments export"
	@echo "  make serve       start the API + operator console on :$(PORT)"
	@echo "  make test        run the test suite"
	@echo "  make doctor      show what is configured and validate it"
	@echo "  make verify      recompute the audit hash chain"
	@echo "  make replay ID=  reconstruct one decision from the audit log"
	@echo "  make clean       remove generated artifacts (keeps .venv)"
	@echo ""
	@echo "  Runs with no credentials. See .env.example for optional ones."

$(VENV)/bin/python:
	python3 -m venv $(VENV)
	$(PIP) install --quiet --upgrade pip
	$(PIP) install --quiet -e ".[dev]"

.PHONY: setup
setup: $(VENV)/bin/python
	@echo "dependencies installed into $(VENV)"

models/recoverability.pkl: setup
	$(PY) -m arc.cli train --events $(TRAIN_EVENTS)

.PHONY: train
train: setup
	$(PY) -m arc.cli train --events $(TRAIN_EVENTS)

.PHONY: run
run: models/recoverability.pkl
	$(PY) -m arc.cli run --events $(EVENTS)

.PHONY: demo
demo: models/recoverability.pkl
	@$(PY) -m arc.cli doctor
	@$(PY) -m arc.cli run --events $(EVENTS)
	@echo ""
	@echo "  Open reports/last_run.html for the same numbers with the caveats inline."
	@echo "  Then: make serve   (operator console, needs ARC_ADMIN_TOKEN)"

.PHONY: compare
compare: models/recoverability.pkl
	$(PY) -m arc.cli compare --events $(EVENTS)

.PHONY: ingest
ingest: models/recoverability.pkl
	@test -n "$(FILE)" || (echo "usage: make ingest FILE=path/to/export.csv" && exit 1)
	$(PY) -m arc.cli ingest $(FILE)

.PHONY: serve
serve: setup
	$(PY) -m arc.cli serve --host 0.0.0.0 --port $(PORT)

.PHONY: test
test: setup
	$(PY) -m pytest

.PHONY: doctor
doctor: setup
	$(PY) -m arc.cli doctor

.PHONY: verify
verify: setup
	$(PY) -m arc.cli verify-audit

.PHONY: replay
replay: setup
	@test -n "$(ID)" || (echo "usage: make replay ID=pay_..." && exit 1)
	$(PY) -m arc.cli replay $(ID)

.PHONY: clean
clean:
	rm -rf data/runs reports/last_run.* .pytest_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +

.PHONY: distclean
distclean: clean
	rm -rf $(VENV) models/recoverability.pkl models/recoverability.metrics.json
