# Zero-setup local control plane. Needs: Python 3.11+, the Temporal CLI, and (for real
# models) Ollama. `brew install temporal ollama` on a Mac.

DB ?= .arbiter/temporal.db
SA = --search-attribute ArbiterState=Keyword --search-attribute ArbiterLevel=Keyword \
     --search-attribute ArbiterSensitivity=Keyword --search-attribute ArbiterTeam=Keyword \
     --search-attribute ArbiterDecision=Keyword

.PHONY: install dev worker demo demo-live test lint eval models histories

install:
	pip install -e ".[dev]"

models:
	ollama pull qwen2.5-coder:7b
	ollama pull qwen2.5-coder:14b

dev:            ## Temporal dev server, SQLite-backed, UI on :8233
	mkdir -p $(dir $(DB))
	temporal server start-dev --db-filename $(DB) $(SA)

worker:         ## control plane + every configured tier, one process
	arbiter worker --all

demo:           ## scripted models, starts its own server, ~20s
	python scripts/demo.py

demo-live:      ## real 7B/14B through Ollama
	python scripts/demo.py --live

test:
	pytest -q

lint:
	ruff check . && ruff format --check .

eval:
	python scripts/run_eval.py

histories:      ## re-record golden histories after an intentional workflow change
	python scripts/record_histories.py
