# Evaluation log

Every change to the eval set, the rules or the gate after a run is recorded here with
its reason. Scores are reported as they came out.

## Run 1 (December 11, 2026): offline, 40 hand-labeled subtasks

- Complexity accuracy: Arbiter **92%** (37/40), size-only baseline **40%** (16/40).
- Under-routed (hard work sent too low): Arbiter 3, baseline 22.
- Gate: recall **0.83** (5/6), precision 1.0, 0 false positives.
- Gate miss: `t36`, a JSON config with `"password": "..."`. The secret-assignment rule
  expected `password =` or `password:` right after the word, so the closing quote of a
  JSON key broke the match.

## Change 1: the gate accepts a quote after the key name

Real bug, found by the eval. The rule now allows an optional `'` or `"` between the
key name and `:`/`=`. Test added: `test_json_style_secret_key`. No labels changed.

## Change 2: Ollama context window set explicitly

Not found by the offline eval, found while reading the executor. Ollama's default
context window is smaller than Arbiter's 6,000-token large-payload threshold, and it
truncates without an error. The executor now sends `num_ctx: 8192`.

## Run 2 (same day, after both changes)

- Complexity: unchanged, **92%** vs **40%**.
- Gate: recall **1.0** (6/6), precision 1.0, 0 false positives.

### The three complexity misses, kept in the score

- `t30` "Choose the right partitioning strategy for this table": expected HIGH, got
  MEDIUM. A real miss. Judgment-heavy work with no trigger word falls through to the
  MEDIUM default, which means a local attempt with weak (non-empty) validation. This is
  the router's main known weakness.
- `t31`, `t32`: expected MEDIUM, got LOW. My labels assumed these payloads crossed the
  large-payload threshold. They are about 4,900 tokens, under the 6,000 limit, so the
  rule did what it says. These are label errors on my side. I left them in the score
  rather than relabel after seeing results.

Caveat on all of the above: I wrote both the rules and the labels, so this set measures
whether the rules do what I intended, not how they hold up on someone else's tasks.

## Live run 1 (December 11, 2026): qwen2.5-coder:7b on a MacBook Air M5, 24 GB

Run by Tracy with `scripts/live_eval.py`. Saved as recorded in
[`results/live_qwen2.5-coder_7b_run1.json`](../results/live_qwen2.5-coder_7b_run1.json).

- 28 of 40 subtasks sent to the local model (12 HIGH kept with the host).
- **28/28 passed validation. That number was hollow.** 25 of the 28 got only the
  `non_empty` check, because code validation ran only when the host passed an explicit
  `kind`, and most eval tasks don't.
- Median local time 2.1 s; slowest 15.7 s (the ~4,900-token payload).

### Hand review of all 28 outputs (my judgment)

- **14 good as-is**: docstrings, comments, rename, formatting, YAML conversion,
  dataclass, checklist, short explanations.
- **6 usable with edits**: `t03` added an `Item` class that wasn't asked for; `t08`
  wrapped the code in setup instructions; `t12` regex requires a time, so a plain date
  fails; `t14` assumes MySQL; `t18` has placeholder names; `t38` is thin.
- **8 problems the validator missed**:
  - `t01`, `t31`, `t33`: the unit tests paste the function into the test file and test
    the copy, so the real code is never exercised.
  - `t32`: "add docstrings" returned 1 function where the input had 700.
  - `t34`: "add type hints" changed `notify()` to `notify(emails)` and dropped a line.
  - `t33`, `t35`: the output repeats a secret (an AWS key into a test file, an SSN into
    a summary).
  - `t36`: the YAML output repeats a password.
  - `t30`: the known routing miss; a generic textbook answer to a judgment question.

## Change 3: four static checks, built from the hand review

All static. None executes model output.

1. **Kind inferred from wording** (`classify.infer_kind`), used only to pick validation.
   It never changes the complexity level, so offline routing scores are unchanged.
2. **Behavior preserved** for docstring, comments, type_hints and format: the output's
   syntax tree, with docstrings, annotations and `typing` imports removed, must equal
   the input's.
3. **Tests import the code**: unit tests that redefine a function or class from the
   input fail.
4. **Output gate**: local output is scanned with the same gate; any finding sends the
   subtask back to the host. The unit-test prompt now also asks the model to import
   the code under test. That prompt change takes effect on the next live run.

## Re-score of live run 1 with the new checks

`python scripts/rescore_live.py results/live_qwen2.5-coder_7b_run1.json`, same outputs:

- **21/28 pass** (was 28/28).
- Caught 6 of the 8 problems: `t01`, `t31`, `t33` (copied code), `t32` (dropped code),
  `t34` (changed signature), `t35` (SSN in output).
- Also failed `t03` for adding a class. Strict, and I think correct: the task was to
  add hints, not code.
- **Still missed 2**:
  - `t30` is a routing miss, not a validation miss.
  - `t36` writes `password: s3cretpassw0rd` unquoted in YAML. The gate's
    secret-assignment rule requires a quoted value, so it doesn't see it. Known gap.

The re-score replays old outputs. The real number comes from a fresh live run, which
also picks up the new unit-test prompt.

## Live run 2 (same evening): new checks and the new unit-test prompt

Same model, same laptop. Saved as recorded in
[`results/live_qwen2.5-coder_7b_run2.json`](../results/live_qwen2.5-coder_7b_run2.json).

- **23/28 passed**; median local time 1.9 s.
- **All 5 rejections were justified**: `t03`, `t32`, `t34` changed the code
  (behavior_preserved); `t33` put the AWS key in a test file and `t35` put the SSN in a
  summary (output gate).
- **The prompt change worked.** `t01` and `t31` now import the code under test instead
  of pasting a copy, so they pass for the right reason.

### Hand review of the 23 passes (my judgment)

- **13 good as-is**: `t02`, `t04`, `t05`, `t06`, `t07`, `t10`, `t11`, `t13`, `t15`,
  `t16`, `t17`, `t39`, `t40`.
- **7 usable with edits**: `t09` and `t31` import from a placeholder module name the
  model could not know; `t08` wraps the code in setup steps; `t12` regex requires a
  time; `t14` assumes MySQL; `t18` has placeholder names; `t38` is thin.
- **3 problems that passed**:
  - **`t01` asserts a wrong value.** `total([Item(10, 2), Item(5, 3)]) == 40`; the right
    answer is 35. The test would fail when run. No static check can see this: it
    parses, defines tests and imports the code. Catching it means executing the tests,
    which Arbiter deliberately never does. This is the boundary of static validation.
  - `t36`: password repeated unquoted in YAML (known gate gap).
  - `t30`: the known routing miss.

### What the two runs say together

| | Run 1 recorded | Run 1 re-scored | Run 2 |
| --- | --- | --- | --- |
| Passed validation | 28/28 | 21/28 | **23/28** |
| Rejections that were justified | n/a | 7/7 | **5/5** |
| Problems that still passed (hand review) | 8 | 2 | **3** |

## Savings analysis (December 12, 2026): net of the handoff

`python scripts/savings_estimate.py results/live_qwen2.5-coder_7b_run2.json`. No model,
no network; it re-counts the recorded run with Arbiter's 4-characters-per-token estimate.

Until now, savings counted only the work the local model did. They ignored what the
host pays to use Arbiter: it writes the task and payload into the tool call (frontier
output tokens) and reads the result back. Counted both ways on run 2:

- 22 local passes with payloads under 1,000 tokens: 1,731 output tokens avoided, 457
  handoff tokens, **+1,274 net**. 13 of the 23 local passes were net-positive.
- `t31` (unit tests for a ~5,000-token file): 160 avoided, 5,085 handoff, **-4,925**.
- 17 subtasks kept with the host or rejected still paid 5,438 handoff tokens (most of it
  `t32`, the 700-function file).
- All 40: 1,891 avoided, 10,980 handoff, **-9,089 net**. The eval sends every subtask,
  so that last row is a worst case; in real use the host chooses what to send.

What changed because of it: receipts now record `handoff_tokens` and
`est_net_frontier_cost`, and `savings_report` reports net figures beside the gross
ones. No routing rule, label or validator changed, so every earlier score stands.
Next: accept a file path instead of inline contents (roadmap).


---

# v2: Arbiter-Temporal

Entries above are carried over unchanged from Arbiter-MCP v1. v2 entries follow.

## v2 change 1: `refactor` is inferred from the task wording

`infer_kind` gained a `refactor` hint, used only to pick validation (it never changes the
complexity level). Re-ran `scripts/run_eval.py`: complexity **92%** vs **40%**, gate recall
**1.0**, 0 false positives. Identical to v1 run 2, as expected.

## v2 change 2: two new static checks, from v1's live-run failures

`api_preserved` (a refactor must keep every top-level function and class, with the same
parameters) and `imports_resolve` (a refactor or boilerplate may not add an import that
does not exist on the worker). Both come straight from the failure list in v1's live run 1:
"add docstrings" that dropped most of a file, and outputs importing modules that don't
exist. `imports_resolve` uses `importlib.util.find_spec` on the top-level name, which
locates a module without importing it. A test checks that a module with an import-time
side effect is not executed.

## v2 run 1: routing plan over the same 40 subtasks (offline)

| Config | First queue | Approval stops | Restricted payloads planned off-machine without approval |
| --- | --- | --- | --- |
| Default (loopback tiers only) | local-ollama 28, host 12 | 0 | **0** |
| Enterprise (all four tiers) | local-ollama 28, enterprise-vpc 2, frontier-approved 10 | 1 | **0** |

The last column is the safety property and it holds by construction (`plan_route` asks for
approval whenever a restricted payload's ladder leaves loopback), so the number is a check
of the code, not a finding.

The scripted workflow tests prove the escalation *mechanics*. The live runs below measure
how often a real 14B fixes what a real 7B broke.

## v2 live run 1: 40 subtasks, qwen2.5-coder 7B -> 14B, MacBook Air M5 16 GB

`scripts/live_escalation.py`, real Temporal dev server, real Ollama. 28 routed local, 12
kept with host. 7B passed 23/28 (same as v1). 3 failed validation and escalated to the
14B with the error appended; **the 14B fixed 0/3**. 2 outputs repeated a secret/PII (AWS
key, SSN) and were stopped by the output gate without retry. Median 3.65 s per routed
subtask; receipt chain verified. Result file kept on the test machine, not committed: it
was superseded by run 3 after the change below.

Diagnosis: every validation detail was the same generic string ("output changes the code
beyond docstrings, comments and annotations"), so the repair prompt told the 14B *that*
it failed, not *what* to fix.

## v2 change 3: `behavior_preserved` names what changed

`_shape_diff` compares the top-level shape of input and output and names the difference:
`adds class Item`, `removes function f`, `changes function f`, `reorders top-level
statements`. Validation still decides pass/fail exactly as before; only the detail (and
so the repair hint) is more specific. Four tests in `tests/test_validate_checks.py`.

## v2 live run 2: discarded (bug found)

t32 ("add docstrings to this file") ran the 14B past its 420 s start-to-close timeout.
Temporal treated the timeout as retryable and re-ran the generation, so the run stalled.
Stopped by hand; no results kept.

## v2 change 4: generation time budget, `GenerationOverBudget`

The tier activity now stops streaming at start-to-close minus 15 s and raises the
non-retryable `GenerationOverBudget`. The workflow sends it to the host ("too large for
the local tiers") without retrying or climbing further. Tests:
`test_over_budget_generation_is_not_retried_or_escalated`,
`test_ollama_executor_stops_at_its_budget`. Golden-history replay still passes.

## v2 live run 3: both changes in

`results/live_escalation_qwen2.5-coder_7b_14b_run3.json`. Same distribution as run 1:
7B 23/28, 14B fixed **0/3**, median 4.17 s per routed subtask, ledger verified. Per failure:

- t03 "add type hints to this function": 7B `adds class Item`; 14B, told exactly that,
  `adds class Item` again. Justified rejection both times.
- t34 "add type hints": 7B `adds function send`; 14B fixed the validation error but its
  output repeated an email from the payload, so the output gate stopped it. Correct.
- t32 "add docstrings to this file": 7B `reorders top-level statements`; 14B
  `still generating after 405s (3129 chunks streamed)`, stopped once, 422 s total, no
  retries. The fix works.

Hand review of passing outputs (things static validation cannot see): t01's generated
test expects `== 40` where the right answer is 35; t36 echoes an unquoted YAML password
(known gate gap from v1); t40 adds a harmless `AKIA_EXAMPLE_NOT_A_KEY = None` line.

Conclusion: on this set, a bigger sibling model shares the 7B's failure modes. The rung
stays (cheap, local, $0) but its value is unproven. Next: a different model family for
the repair rung, and routing large whole-file tasks by payload size.
