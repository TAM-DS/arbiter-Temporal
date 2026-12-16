# Arbiter-Temporal: instructions for Claude Code

Arbiter routes AI coding subtasks across tiered Temporal task queues with a policy gate,
static validation, escalation and human approval. Read `README.md` before changing
behaviour. v1 (single-process MCP server) is https://github.com/TAM-DS/arbiter-mcp.

## The invariant

**Arbiter proposes a route. Validation decides whether output is good enough. A person
decides whether a sensitive payload may leave the machine. The host agent decides what
happens.**

### Control plane
- The workflow (`durable/workflow.py`) does no I/O. Every effect (gate, classify, plan,
  model call, ledger write) is an activity. `test_workflow_does_no_io` enforces it.
- Policy is evaluated in the `assess` activity, never inside the workflow, so rule
  changes never break replay. Bump `policy.POLICY_VERSION` when rules change.
- Any change to `RouteSubtaskWorkflow` that alters the sequence of commands must pass
  `tests/test_replay.py`. If it can't, gate it with `workflow.patched()` and record a new
  history with `scripts/record_histories.py`. Never delete an old history to make CI pass.
- Queue names are an API. Renaming one strands running workflows.
- `ValidationFailed` and `OutputSensitive` are non-retryable. Transport errors are
  retryable. Do not blur the two.

### Data
- Tiers are bound to network classes. `local-ollama*` stay `loopback`; do not relax
  `check_endpoint`, `_is_loopback` or `_is_private`.
- Defaults enable only loopback tiers. Never ship a default endpoint for
  `enterprise-vpc` or `frontier-approved`.
- A restricted payload may leave loopback only after an accepted review. Secrets are
  never approved as-is. Redacted payloads are re-gated.
- Everything written to Temporal goes through `EncryptionCodec`. Never put payload data
  in workflow IDs, search attributes or log lines.
- Receipts hold metadata only. Never write a payload, model output or matched secret to
  the ledger.

### MCP surface
- Exactly four tools, listed in `server.TOOL_NAMES`. No tool may send a review signal:
  the agent that asks never approves. `tests/test_invariants.py` enforces it.
- Validation is static. Never execute model output inside `src/`.
- No paid-API SDKs in `src/`. Savings stay `null` until the user sets rates; report net
  of the handoff beside gross.
- Two gate engines, one rule set: change a rule in `gate.py` and `gate-rs/` together and
  run `tests/test_gate_parity.py`.

## Evaluation rules
- `results/*.json` is written only by scripts in `scripts/`. Benchmarks report ratios.
- A label or rule change after a run is logged in `docs/eval-log.md` with its reason.

## Commands

```bash
pip install -e ".[dev]"
pytest -q                          # needs the Temporal CLI on PATH (or ARBITER_TEMPORAL_BIN)
ruff check . && ruff format --check .
python scripts/run_eval.py         # offline scoring + routing plan
python scripts/demo.py             # scripted end-to-end tour, own Temporal server
python scripts/record_histories.py # after an intentional workflow change

make dev                           # temporal server start-dev, SQLite, search attributes
make worker                        # arbiter worker --all

# Rust gate (optional)
cd gate-rs && cargo fmt --check && cargo clippy --all-targets -- -D warnings && cargo test
pip install ./gate-rs && ARBITER_GATE=rust ARBITER_REQUIRE_NATIVE=1 pytest -q
```
