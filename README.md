# Arbiter-Temporal

**A durable control plane for AI coding work: route each subtask to the right model tier, prove the output is safe to use, and leave an audit trail that replays.**

Python · Temporal · optional Rust policy gate (PyO3) · local models via Ollama · $0 API spend by default

[Arbiter-MCP](https://github.com/TAM-DS/arbiter-mcp) (v1) is an MCP server that lets a coding agent such as Claude Code hand routine subtasks (unit tests, docstrings, renames) to a free local model, with a policy gate, static validation and a hash-chained receipt ledger. It runs as one process on one laptop. If that process dies mid-task, the task is gone.

Arbiter-Temporal is v2. The same `route_subtask` call now starts a **Temporal workflow**. The routing decision, every model attempt, every retry, every escalation and every human approval becomes a step in a durable, replayable workflow history. Model work runs on **worker pools behind task queues**, one queue per tier, so the control plane never needs to know which machine or GPU serves a tier.

```bash
python scripts/demo.py     # starts its own Temporal server; no Ollama needed; ~20 s
```

## What changed from v1

| | v1: Arbiter-MCP | v2: Arbiter-Temporal |
| --- | --- | --- |
| Execution | One function call in one process | Temporal workflow; survives worker process crashes (SIGKILL-tested in CI, ~8 s recovery) |
| Where models run | Hard-coded: Ollama on localhost | Task queues: `local-ollama`, `local-ollama-14b`, `enterprise-vpc`, `frontier-approved` |
| Bad model output | Back to the host agent | 7B fails AST check -> 14B retries **with the error in the prompt** -> then host |
| Model unreachable | Back to the host agent | Temporal `RetryPolicy` with backoff; no worker polling -> schedule-to-start timeout -> next tier |
| Secrets on a remote-bound task | n/a (no remote tier) | Workflow **parks** on a Temporal Signal until a named reviewer approves, redacts or denies; fails closed on timeout |
| Audit trail | Hash-chained ledger | Ledger **plus** Temporal history, linked by workflow ID; history encrypted client-side |
| MCP tools | 3 | 4 (`route_status` added); still no tool can approve anything |
| Tests | 80 Python + 5 Rust; MCP stdio run by hand | 155 Python + 5 Rust, incl. real-server workflow tests, chaos (SIGKILL) tests, golden-history replay and MCP stdio end-to-end |

## Architecture

```mermaid
flowchart LR
    A[Host agent<br/>Claude Code] -- route_subtask --> M[MCP server]
    M -- start workflow --> T[(Temporal<br/>start-dev + SQLite<br/>or a cluster)]
    T <--> C[arbiter-control worker<br/>RouteSubtask workflow<br/>assess · record_receipt]
    T <--> L1[local-ollama<br/>7B, loopback]
    T <--> L2[local-ollama-14b<br/>14B, loopback]
    T <--> E[enterprise-vpc<br/>GPU pool, private net]
    T <--> F[frontier-approved<br/>allow-listed HTTPS]
    R[Reviewer<br/>arbiter review] -- signal --> T
    C --> LG[(Hash-chained<br/>ledger)]
```

The `RouteSubtask` workflow:

```
assess (gate + classify + plan; recorded) ──▶ needs approval? ──yes──▶ wait for "review" signal
                                                  │                    approve │ redact (re-gated) │ deny
                                                  no                   timeout ─▶ fail closed: host
                                                  ▼
                       for queue in ladder:   generate on that queue's worker pool
                         transport failure ─▶ RetryPolicy (3 attempts, exp. backoff), then next queue
                         no worker polling ─▶ schedule-to-start timeout, next queue
                         ValidationFailed  ─▶ next queue, AST error appended to the prompt
                         OutputSensitive   ─▶ stop: host (never retried)
                       all failed ─▶ host
                                                  ▼
                       record_receipt (idempotent on workflow_id/run_id, hash-chained)
```

Arbiter still never decides alone what the host agent must do. It proposes a route, validation decides whether output is good enough, a person decides whether a sensitive payload may leave the machine, and the host agent decides what happens next.

## The four upgrades

### 1. Task-queue-based tiered routing

`policy.plan_route` turns the gate's findings and the classifier's level into a **ladder** of task queues:

| Complexity | Payload | Ladder (then host) | Human approval |
| --- | --- | --- | --- |
| LOW / MEDIUM | any | `local-ollama` -> `local-ollama-14b` | never: nothing leaves the machine |
| HIGH, code-shaped (refactor, or too big for 7B context) | clean | `enterprise-vpc` | no |
| HIGH, code-shaped | secrets or PII | `enterprise-vpc` | **yes** |
| HIGH, judgment (design, debug, root cause) | clean | `frontier-approved` | no |
| HIGH, judgment | secrets or PII | `frontier-approved` | **yes** |
| target tier not configured | any | none | no |

Sensitive code stays on loopback; clean heavy refactoring goes to an internal GPU pool. Every tier is bound to a **network class** that its executor enforces before sending a byte: `loopback` for the Ollama tiers (and config cannot change that), `private` for `enterprise-vpc` (RFC 1918/ULA, checked **after DNS resolution**, so a hostname cannot point a "VPC" tier at the internet; the cloud metadata address 169.254.169.254 is refused), and `allowlist` for `frontier-approved` (HTTPS to named hosts only).

Out of the box only the two loopback tiers are enabled. `enterprise-vpc` and `frontier-approved` stay off until `arbiter.toml` gives them an endpoint, so judgment work stays with the host agent exactly as in v1, and **a fresh clone never sends a payload off the laptop or calls a paid API.**

**Why the policy runs in an activity, not in the workflow:** the workflow reads a decision recorded in history. Changing the rules (`POLICY_VERSION`) affects new routes and never breaks the replay of ones already in flight. Each receipt records the policy version that decided it.

### 2. Durable retries and escalation

Two kinds of failure, handled by two different mechanisms on purpose:

- **Infrastructure failure** (Ollama down, connection reset, worker crash): Temporal's `RetryPolicy` retries the same tier with exponential backoff. Executors stream, and every chunk heartbeats, so a dead GPU worker is detected within the heartbeat timeout instead of after the whole start-to-close timeout. If no worker is polling a queue at all (nobody pulled the 14B model), a **schedule-to-start timeout** moves on instead of waiting forever.
- **Semantic failure** (the model answered, badly): the tier activity raises a **non-retryable** `ApplicationError(type="ValidationFailed")` carrying the check and detail. Retrying the same prompt at temperature 0 would fail identically, so the *workflow* catches it and escalates: the 14B prompt gets the 7B's AST error appended ("`api_preserved`: output drops `discount`, which the input defines"). If 14B fails too, the host agent gets the work back with every attempt listed.

Two new static checks come straight from v1's live-run failure list: `api_preserved` (a refactor must keep every top-level function and its parameters: catches dropped functions) and `imports_resolve` (no import of a module that doesn't exist: located with `find_spec`, never imported). Output that repeats a secret raises `OutputSensitive` and is never retried or escalated.

### 3. Human-in-the-loop approval signals

When the gate finds secrets or PII on a task whose ladder leaves the machine, the workflow sets `ArbiterState=awaiting_approval` and waits on a `review` **Signal**. The MCP tool returns `pending_approval` immediately with the workflow ID; the agent carries on and polls with `route_status`. The workflow keeps waiting across restarts, for up to `timeout_hours`, then **fails closed** (host keeps the work).

```bash
arbiter pending
arbiter review arbiter-default-571a2f6d0bd4 redact --as security-lead \
    --reason "key moved to env (SEC-118)" --redacted-file calc_redacted.py
```

The workflow enforces, and tests prove:
- **Separation of duties.** No MCP tool can send a review (`tests/test_invariants.py` checks the server source and the tool list), and the requester cannot review their own request.
- **Named reviewers.** If `[approval] reviewers` is set, nobody else's review is accepted.
- **Secrets are never approved as-is.** PII may be approved; secrets must be redacted or denied.
- **Redactions are re-checked.** A redacted payload goes back through the gate; if anything is still flagged, the host keeps the work.
- Rejected reviews are kept and visible through the `status` query; accepted reviews land in the receipt (`action`, `reviewer`, `reason`, wait time) and Temporal records the sending client's identity on each signal event.

### 4. Zero-setup local dev: `temporal server start-dev` + SQLite

```bash
brew install temporal ollama        # or the Temporal CLI binary from GitHub releases
pip install -e ".[dev]"
make models                         # qwen2.5-coder:7b and :14b
make dev                            # terminal 1: temporal server start-dev --db-filename .arbiter/temporal.db + search attributes
make worker                         # terminal 2: arbiter worker --all
arbiter route "Write pytest unit tests for total()" --payload-file calc.py   # terminal 3
claude mcp add arbiter -- arbiter serve                                      # wire into Claude Code
```

One binary, one SQLite file, a Web UI on `:8233`, no Docker, no cloud account, $0. The same code points at a self-hosted cluster or Temporal Cloud by setting `TEMPORAL_ADDRESS`, `TEMPORAL_NAMESPACE` and `TEMPORAL_API_KEY` (or mTLS cert and key).

## What the demo shows

`python scripts/demo.py` (scripted models; `--live` uses real 7B/14B through Ollama, `--hold` keeps the Temporal UI up):

```
1. Tiered routing by task queue
   'Write pytest unit tests for total()'  (LOW, clean)
   decision local  tier=local-ollama  model=scripted:qwen2.5-coder:7b
   'Refactor total() to use operator.mul'  (HIGH refactor, clean)
   decision enterprise  tier=enterprise-vpc  model=scripted:vpc-32b

2. Durable escalation: AST failure on 7B -> repair prompt on 14B
   decision local  tier=local-ollama-14b  model=scripted:qwen2.5-coder:14b
   attempt: local-ollama / validation_failed / behavior_preserved
   attempt: local-ollama-14b / passed / python_syntax+behavior_preserved (repaired)

3. Human in the loop: a secret on a task bound for the GPU tier
   decision pending_approval  findings=['aws_access_key']
   agent tries to approve itself -> rejected: the requester cannot review their own request
   security lead tries approve-as-is -> rejected: payload contains secrets: redact or deny
   security lead redacts -> payload re-scanned by the gate -> resumes
   decision enterprise  tier=enterprise-vpc  model=scripted:vpc-32b

4. Durability: the 7B worker pool goes offline
   after 3s: workflow state=running; the task is waiting in its queue
   starting a fresh local-ollama worker…
   decision local  tier=local-ollama

Ledger: receipts 5, routed_local 3, routed_enterprise 2, escalated_after_validation_failure 1,
        approvals {redact: 1}, ledger_verified True
```

Scripted means the model replies are fixed so the run is deterministic and needs no GPU. Everything else in the demo is real: the Temporal server, queues, retry policies, timeouts, signals, codec and ledger.

## Failure behaviour, measured

Durable execution is a claim until something is killed. [`tests/test_durability.py`](tests/test_durability.py) does the killing on a real Temporal server, in CI, on every push:

| Fault injected | What happens | Measured |
| --- | --- | --- |
| `SIGKILL` the whole worker process (control plane **and** model tier) mid-generation | Missed heartbeats -> Temporal times out attempt 1 -> retries on a fresh pool; a fresh control worker rebuilds workflow state by replaying history. Same route, same tier, one receipt, ledger chain intact | **~8 s** from kill to result |
| Every worker stopped while a route waits for approval; reviewer approves with **no worker running** | The signal is stored in history; fresh workers pick it up and finish the route; queries work on the new worker | No lost approvals |
| Model pool for a tier never comes up | Schedule-to-start timeout -> next tier on the ladder | `test_missing_worker_pool_times_out_and_falls_through` |
| Model endpoint refuses connections | `RetryPolicy` with backoff on the same tier, not escalated | `test_transport_failure_is_retried_by_temporal_not_escalated` |
| Model streams forever | Activity stops at its own budget, non-retryable, goes to host once (no retry storm) | Live run: 405 s budget, 1 attempt |

The chaos test found a real tuning problem: recovery first took **~15 s**, 10 s of it with the workflow parked on the *dead* control worker's sticky queue (the SDK default). A route's history is a few dozen events and replays in milliseconds, so a cache miss is free and waiting on a dead worker is not: the sticky timeout is now 3 s (`STICKY_TIMEOUT` in `durable/worker.py`), and recovery is ~8 s = 2 s heartbeat timeout + 2 s retry backoff + 3 s sticky timeout. The test asserts that budget, so a regression fails CI.

**Latency, including the tail** (live run on an M5, 28 routed subtasks): p50 **2.4 s** and p95 **13.7 s** for the 23 that passed on the 7B; one whole-file docstring task (t32) took **422 s** before its time budget sent it to the host. Budgets cap the worst case per tier (7B 165 s, 14B 405 s); the fix for that tail is routing by payload size, before generation starts (roadmap).


**Two records, linked.** Temporal history is an ordered, timestamped, replayable record of every decision, attempt, signal and timeout. The ledger is a compact, hash-chained, tamper-evident receipt per route, keyed by `workflow_id`/`run_id`. Either can be checked against the other.

**History is encrypted client-side.** Temporal stores every workflow input, activity result and signal. Unprotected, that would include the very payloads the gate flagged. An AES-256-GCM `PayloadCodec` encrypts everything on the client and worker before it reaches the server, and the failure converter encrypts error messages too. A test reads raw history with a key-less client and checks that every payload is ciphertext and neither the seeded secret nor the email appears anywhere. The only plaintext is what the server must index: search-attribute labels (`LOW`, `restricted`, `awaiting_approval`...), which the same test restricts to a fixed vocabulary. Keys rotate via `ARBITER_CODEC_OLD_KEYS`.

**Receipts are exactly-once.** Temporal may retry an activity whose side effect already happened. `record_receipt` is idempotent on `workflow_id/run_id`, and appends hold a file lock, so concurrent workers cannot fork the chain (tested with 64 concurrent appends).

**Replay is tested, not assumed.** `tests/histories/` holds recorded histories (escalation, escalation to host, approval with redaction, approval timeout). CI replays them against the current workflow code, so a change that would break in-flight workflows fails CI, not production. A second test proves the net works: a workflow with one extra timer fails replay.

**Operators can query it.** Custom search attributes (`ArbiterState`, `ArbiterSensitivity`, `ArbiterLevel`, `ArbiterTeam`, `ArbiterDecision`) make questions like *every restricted route awaiting approval for team payments* a single visibility query. They're detected at start; if the namespace doesn't have them, Arbiter runs untagged.

### Known gaps, stated plainly

- **Reviewer identity is asserted, not authenticated.** `--as security-lead` is a name the reviewer types; Temporal also records the client identity (`name (user@host)`) on the signal event. In production, who may signal must be enforced by the Temporal namespace (Temporal Cloud RBAC, or a custom authorizer with mTLS), not by Arbiter.
- **The codec key lives on the laptop** (`~/.arbiter/codec.key`, mode 0600). A real deployment would use a KMS and, to see payloads in the Temporal UI, a codec server behind SSO. Neither is built.
- **Payloads travel inside workflow history**, so they're bounded by Temporal's ~2 MB per-payload limit. Passing a file reference instead (v1's top roadmap item) would fix both size and history volume.
- **`enterprise-vpc` and `frontier-approved` are tested with scripted executors only.** The OpenAI-compatible streaming client is written against the documented SSE format but has not been run against vLLM or a gateway yet.
- **The 14B repair step has not yet fixed a real failure.** In the live study it repaired 0 of 3 7B failures (below). The escalation *mechanics* are proven; its *value* on this eval set is not.

## Results carried from v1

Offline evaluation, 40 hand-labeled subtasks, no model, no network ([`scripts/run_eval.py`](scripts/run_eval.py), [`results/eval.json`](results/eval.json)); identical to v1 run 2:

| Measure | Arbiter | Size-only baseline |
| --- | --- | --- |
| Complexity level correct | **92%** (37/40) | 40% (16/40) |
| Hard work sent too low | **3** | 22 |
| Gate recall on seeded secrets and PII | **1.0** (6/6) | n/a |
| Gate false positives on clean payloads | **0** (0/34) | n/a |

New in v2, the routing plan over the same 40:

| Config | First queue | Stops for approval | Restricted payloads planned off-machine without approval |
| --- | --- | --- | --- |
| Default (loopback tiers only) | local-ollama 28, host 12 | 0 | **0** |
| All four tiers enabled | local-ollama 28, enterprise-vpc 2, frontier-approved 10 | 1 | **0** |

v1's live-run findings (qwen2.5-coder:7b on a MacBook Air M5: ~2 s median, 23/28 local outputs passed, 5/5 rejections justified, and the honest net-of-handoff savings analysis) still apply to the local tier and are in the [v1 README](https://github.com/TAM-DS/arbiter-mcp#results). The Rust gate is unchanged from v1: linear-time regex (no ReDoS), ~14× faster than Python, parity-tested on 540 inputs.

## Live escalation study (v2)

[`scripts/live_escalation.py`](scripts/live_escalation.py) runs all 40 eval subtasks through the real workflow on a real Temporal dev server, with qwen2.5-coder:7b and :14b on Ollama, on a MacBook Air M5 (16 GB). Result: [`results/live_escalation_qwen2.5-coder_7b_14b_run3.json`](results/live_escalation_qwen2.5-coder_7b_14b_run3.json).

| Measure | Result |
| --- | --- |
| Routed local / kept with host by policy | 28 / 12 |
| Passed on the 7B first try | **23/28** (82%, same as v1's single-tier run) |
| Output gate stopped a repeated secret or PII | 2 (AWS key, SSN), never retried |
| 7B failed validation, escalated to 14B with the specific error | 3 |
| Fixed by the 14B | **0/3** |
| Median seconds per routed subtask | 4.2 (p95 of passes 13.7 s; worst case 422 s, t32) |
| Receipt chain verified after the run | yes |

Why the 14B fixed none of them, read from the records:

- **t03 "add type hints"**: both models add a `class Item` the code never had. The 14B was told exactly that (`adds class Item`) and did it again. The rejection is correct: the task was annotations only.
- **t34 "add type hints"**: the 14B *did* fix the validation error, but its output repeated an email address from the payload, so the output gate stopped it. Correct.
- **t32 "add docstrings to this file"**: the 7B reordered top-level statements; the 14B was still streaming after 405 s. It now stops once, non-retryably, as `GenerationOverBudget` and goes to the host.

Two fixes came out of the live runs, both now in the code and tests: validation errors name *what* changed (`adds class Item`, `reorders top-level statements`) instead of a generic message, and a generation that runs past its time budget is a non-retryable `GenerationOverBudget` instead of a start-to-close timeout that Temporal would retry (run 2 stalled on exactly that). Full run history in [`docs/eval-log.md`](docs/eval-log.md).

What this says, plainly: on this eval set the 7B either passes or fails for reasons a bigger local model shares. Escalating to 14B costs little (seconds, $0) and stays on the laptop, so it stays in the ladder, but its value is unproven here. Hand review also found issues static validation can't see: a unit test with a wrong expected value (t01) and a YAML conversion that echoes an unquoted password (t36, a known gate gap carried from v1).

## What is and is not tested

| Claim | Evidence |
| --- | --- |
| LOW work goes to `local-ollama`; clean refactors to `enterprise-vpc`; judgment work stays with host when frontier is off | `tests/test_workflow.py`, `tests/test_policy.py` |
| A restricted payload is never planned off-machine without approval (every task shape x both categories) | `tests/test_policy.py`, `scripts/run_eval.py` |
| 7B validation failure escalates to 14B **with the AST error in the prompt** | `test_validation_failure_escalates_to_14b_with_the_ast_error` |
| Dropped functions and hallucinated imports are caught | `test_dropped_function_on_refactor_is_caught_by_api_check`, `test_hallucinated_import_is_caught`, `tests/test_validate_checks.py` |
| Transport failure is retried by `RetryPolicy` on the same tier, not escalated | `test_transport_failure_is_retried_by_temporal_not_escalated` |
| Missing worker pool -> schedule-to-start timeout -> next tier | `test_missing_worker_pool_times_out_and_falls_through` |
| Output repeating a secret is never retried; the secret never reaches the ledger | `test_output_repeating_a_secret_is_never_retried` |
| Approval: self-review refused, non-listed reviewer refused, approve-as-is refused for secrets, incomplete redaction -> host, deny -> host, timeout fails closed | `tests/test_workflow.py` (6 tests) |
| No MCP tool can approve; exactly four tools; read-only tools marked | `tests/test_invariants.py` |
| Workflow code does no I/O (imports limited to Temporal, asyncio, hashlib, datetime) | `test_workflow_does_no_io` |
| History holds only ciphertext (plus fixed-vocabulary search attributes) | `test_history_is_encrypted_and_replays_deterministically` |
| Recorded histories replay; a nondeterministic change is caught | `tests/test_replay.py` |
| SIGKILL of the worker process mid-generation: route completes on fresh workers, one receipt, bounded recovery | `test_sigkill_mid_generation_and_a_fresh_pool_finishes_the_route` |
| An approval sent while no worker runs is not lost | `test_approval_sent_while_no_worker_runs_is_not_lost` |
| Receipts idempotent; concurrent appends keep one chain | `tests/test_config_codec.py` |
| Network classes: loopback/private/allowlist, DNS-checked, metadata IP refused | `tests/test_config_codec.py` |
| MCP stdio end to end: classify, route, pending, out-of-band approval, `route_status`, report | `tests/test_mcp_stdio.py` (v1 had this as a manual check only) |
| Rust and Python gates identical | `tests/test_gate_parity.py`; CI reruns the whole suite on the Rust engine |
| Live 7B/14B quality and escalation rates | `scripts/live_escalation.py`, one 40-subtask run on an M5 (above); one machine, one model family |
| A generation past its budget stops once and is not retried | `test_over_budget_generation_is_not_retried_or_escalated`, `test_ollama_executor_stops_at_its_budget` |

155 Python tests and 5 Rust tests. Workflow tests run against a real Temporal dev server started by the test session (the CLI binary; no Docker). CI runs everything on Python 3.11–3.13, requires the Temporal tests to run (not skip), re-runs the suite on the Rust gate, and runs the demo as a smoke test.

## The four MCP tools

| Tool | What it does | Writes |
| --- | --- | --- |
| `route_subtask` | Starts a `RouteSubtask` workflow; returns `local`/`enterprise` with validated output, `host` with a reason, or `pending_approval` with a workflow ID | One receipt per route |
| `route_status` | Result or state of a pending or running route | Nothing |
| `classify_subtask` | Preview: complexity, findings, planned ladder, whether approval would be needed | Nothing |
| `savings_report` | Ledger totals per tier, escalations, approvals, tokens, gross and net savings, chain verification | Nothing |

## Roadmap

- **Make the second rung earn its place.** Try a different model family for the repair rung (not a bigger sibling), and task-specific guidance for annotation-only tasks; re-run the live study and keep the rung only if it repairs something.
- **Route by payload size.** A whole-file docstring task (t32) is too big for a local model's budget; send it up the ladder (or to the host) before spending 7 minutes finding out.
- **Semantic checks for generated tests** (t01's wrong expected value passes every static check).
- **Payload by reference** (v1's top item): pass a file path or blob reference instead of the content; fixes the handoff cost and the history-size limit.
- **Worker Versioning** (build IDs) so tier workers can roll out without draining queues.
- **Codec server + KMS** so authorized reviewers can read payloads in the Temporal UI.
- **Temporal Updates with validators** for reviews, so a rejected review fails synchronously instead of being recorded as a no-op signal.
- OpenTelemetry tracing and Prometheus metrics from the SDK interceptors.
- Carry over from v1: unquoted YAML secrets in the gate, configurable gate rules (the Rust engine's linear-time guarantee is what makes user-written patterns safe), stronger checks for MEDIUM text tasks.

## Built with

Built with Claude Code, from [Arbiter-MCP](https://github.com/TAM-DS/arbiter-mcp). Part of a series of governed AI reference builds: [FirstSync](https://github.com/TAM-DS/firstsync), [BingeBook](https://github.com/TAM-DS/bingebook), [DeadBolt](https://github.com/TAM-DS/deadbolt).

Apache 2.0 · Tracy Anne Griffin Manning
