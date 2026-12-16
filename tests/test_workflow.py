"""The durable control plane, end to end, on a real Temporal dev server.

Models are scripted (no Ollama, no network beyond loopback to the dev server). Everything
else is the real thing: the workflow, the task queues, the retry policies, the timeouts,
the signals, the codec and the ledger.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import json

import pytest
from conftest import ScriptedExecutor
from temporalio.client import Client
from temporalio.worker import Replayer

from arbiter.config import (
    CONTROL_QUEUE,
    DEFAULT_TIERS,
    ENTERPRISE,
    LOCAL,
    LOCAL_14B,
    ApprovalPolicy,
    Settings,
)
from arbiter.durable.client import (
    data_converter,
    describe,
    list_pending,
    send_review,
    start_route,
    status,
    wait_for_route,
)
from arbiter.durable.models import Review, RouteResult
from arbiter.durable.worker import control_worker, tier_worker
from arbiter.durable.workflow import RouteSubtaskWorkflow
from arbiter.executor import ExecutorUnavailable, GenerationOverBudget

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
GOOD_TESTS = "```python\nfrom calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n```"
BROKEN = "```python\ndef test_add(:\n    pass\n```"
AWS = "AKIAABCDEFGHIJKLMNOP"
EMAIL = "jane.doe@example.com"
GOOD_DOCS = (
    '```python\ndef add(a, b):\n    """Add."""\n    return a + b\n\n\n'
    'def sub(a, b):\n    """Subtract."""\n    return a - b\n```'
)
DROPPED = '```python\ndef add(a, b):\n    """Add."""\n    return a + b\n```'
REFACTORED = (
    "```python\nimport operator\n\n\ndef add(a, b):\n    return operator.add(a, b)\n\n\n"
    "def sub(a, b):\n    return operator.sub(a, b)\n```"
)


def settings(**approval) -> Settings:
    tiers = {
        q: dataclasses.replace(spec, schedule_to_start_s=3, heartbeat_s=10)
        for q, spec in DEFAULT_TIERS.items()
    }
    tiers[ENTERPRISE] = dataclasses.replace(tiers[ENTERPRISE], endpoint="http://10.0.0.5:8000")
    return Settings(tiers=tiers, approval=ApprovalPolicy(**approval))


@contextlib.asynccontextmanager
async def plane(env, ledger, tiers, cfg: Settings | None = None):
    cfg = cfg or settings()
    workers = [control_worker(env.client, cfg, ledger, None)]
    workers += [tier_worker(env.client, q, ex) for q, ex in tiers.items()]
    async with contextlib.AsyncExitStack() as stack:
        for w in workers:
            await stack.enter_async_context(w)
        yield env.client


async def route(client, task, payload=CODE, kind=None, **kw) -> RouteResult:
    handle = await start_route(client, task, payload, kind, search_attributes=True, **kw)
    return await handle.result()


async def wait_state(handle, state, timeout=10.0):
    for _ in range(int(timeout / 0.1)):
        st = await status(handle)
        if st.state == state:
            return st
        await asyncio.sleep(0.1)
    raise AssertionError(f"workflow never reached {state}")


# --------------------------------------------------------------- tiered routing


async def test_low_clean_subtask_runs_on_local_queue(temporal_env, ledger):
    local = ScriptedExecutor([GOOD_TESTS])
    async with plane(temporal_env, ledger, {LOCAL: local}) as client:
        r = await route(client, "Write pytest unit tests for add()", kind="unit_tests")
    assert r.decision == "local" and r.tier == LOCAL
    assert "def test_add" in r.output
    assert [a.outcome for a in r.attempts] == ["passed"]
    entry = ledger.entries()[-1]
    assert entry["workflow_id"] == r.workflow_id and entry["decision"] == "local"
    assert ledger.verify() == (True, "ok")


async def test_restricted_low_subtask_stays_on_loopback_without_approval(temporal_env, ledger):
    local = ScriptedExecutor([GOOD_TESTS])
    enterprise = ScriptedExecutor([REFACTORED], model="scripted:32b")
    payload = CODE + f"# owner: {EMAIL}\n"
    async with plane(temporal_env, ledger, {LOCAL: local, ENTERPRISE: enterprise}) as client:
        r = await route(client, "Write pytest unit tests for add()", payload, "unit_tests")
    assert r.decision == "local" and r.sensitivity == "restricted"
    assert r.review is None and r.advisory
    assert enterprise.prompts == []


async def test_clean_heavy_refactor_routes_to_enterprise_gpu_queue(temporal_env, ledger):
    local = ScriptedExecutor([GOOD_TESTS])
    enterprise = ScriptedExecutor([REFACTORED], model="scripted:32b")
    async with plane(temporal_env, ledger, {LOCAL: local, ENTERPRISE: enterprise}) as client:
        r = await route(client, "Refactor calc to use the operator module", kind="refactor")
    assert r.decision == "enterprise" and r.tier == ENTERPRISE
    assert r.validation["check"] == "python_syntax+api_preserved"
    assert local.prompts == []


async def test_judgment_work_stays_with_host_when_frontier_is_not_configured(temporal_env, ledger):
    local = ScriptedExecutor([GOOD_TESTS])
    async with plane(temporal_env, ledger, {LOCAL: local}) as client:
        r = await route(client, "Design the auth architecture for the billing service")
    assert r.decision == "host" and "frontier-approved is not configured" in r.reason
    assert local.prompts == [] and r.attempts == []


# --------------------------------------------------------- retries & escalation


async def test_validation_failure_escalates_to_14b_with_the_ast_error(temporal_env, ledger):
    small = ScriptedExecutor([DROPPED])
    big = ScriptedExecutor([GOOD_DOCS], model="scripted:14b")
    async with plane(temporal_env, ledger, {LOCAL: small, LOCAL_14B: big}) as client:
        r = await route(client, "Add docstrings to calc", kind="docstring")
    assert r.decision == "local" and r.tier == LOCAL_14B
    assert [(a.queue, a.outcome) for a in r.attempts] == [
        (LOCAL, "validation_failed"),
        (LOCAL_14B, "passed"),
    ]
    assert r.attempts[1].repaired and "after repair" in r.reason
    # The 14B prompt carries the 7B failure, verbatim from the validator.
    assert "behavior_preserved" in big.prompts[0]
    assert "behavior_preserved" not in small.prompts[0]


async def test_dropped_function_on_refactor_is_caught_by_api_check(temporal_env, ledger):
    enterprise = ScriptedExecutor([DROPPED])
    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}) as client:
        r = await route(client, "Refactor calc", kind="refactor")
    assert r.decision == "host"
    assert r.attempts[0].check == "api_preserved" and "sub" in r.attempts[0].detail


async def test_hallucinated_import_is_caught(temporal_env, ledger):
    fake = "```python\nimport totally_not_a_real_module_xyz\n\n" + REFACTORED[10:]
    enterprise = ScriptedExecutor([fake])
    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}) as client:
        r = await route(client, "Refactor calc", kind="refactor")
    assert r.decision == "host" and r.attempts[0].check == "imports_resolve"


async def test_both_tiers_fail_then_host(temporal_env, ledger):
    small, big = ScriptedExecutor([BROKEN]), ScriptedExecutor([BROKEN], model="scripted:14b")
    async with plane(temporal_env, ledger, {LOCAL: small, LOCAL_14B: big}) as client:
        r = await route(client, "Write pytest unit tests for add()", kind="unit_tests")
    assert r.decision == "host" and r.output is None
    assert r.reason.startswith("escalated to host")
    assert [a.outcome for a in r.attempts] == ["validation_failed", "validation_failed"]
    assert ledger.summary()["escalated_after_validation_failure"] == 1


async def test_transport_failure_is_retried_by_temporal_not_escalated(temporal_env, ledger):
    flaky = ScriptedExecutor([ExecutorUnavailable("connection refused"), GOOD_TESTS])
    big = ScriptedExecutor([GOOD_TESTS], model="scripted:14b")
    async with plane(temporal_env, ledger, {LOCAL: flaky, LOCAL_14B: big}) as client:
        r = await route(client, "Write pytest unit tests for add()", kind="unit_tests")
    assert r.decision == "local" and r.tier == LOCAL
    assert len(flaky.prompts) == 2  # RetryPolicy, same queue
    assert big.prompts == []


async def test_over_budget_generation_is_not_retried_or_escalated(temporal_env, ledger):
    # Live run 2, t32: a 14B docstring pass over a ~5,000-token file ran past its
    # start-to-close timeout, and the RetryPolicy re-ran it. Now the activity stops at its
    # own budget and fails non-retryably; a bigger model would only be slower.
    slow = ScriptedExecutor([GenerationOverBudget("still generating after 165s")])
    big = ScriptedExecutor([GOOD_TESTS], model="scripted:14b")
    async with plane(temporal_env, ledger, {LOCAL: slow, LOCAL_14B: big}) as client:
        r = await route(client, "Write pytest unit tests for add()", kind="unit_tests")
    assert r.decision == "host" and "time budget" in r.reason
    assert [(a.queue, a.outcome, a.check) for a in r.attempts] == [
        (LOCAL, "over_budget", "time_budget")
    ]
    assert len(slow.prompts) == 1 and big.prompts == []


async def test_missing_worker_pool_times_out_and_falls_through(temporal_env, ledger):
    # No worker polls local-ollama-14b (say, nobody pulled the 14B model).
    small = ScriptedExecutor([BROKEN])
    async with plane(temporal_env, ledger, {LOCAL: small}) as client:
        r = await route(client, "Write pytest unit tests for add()", kind="unit_tests")
    assert r.decision == "host"
    assert [a.outcome for a in r.attempts] == ["validation_failed", "no_worker"]


async def test_output_repeating_a_secret_is_never_retried(temporal_env, ledger):
    leaky = ScriptedExecutor([f"```python\nKEY = '{AWS}'\ndef test_k():\n    pass\n```"])
    big = ScriptedExecutor([GOOD_TESTS], model="scripted:14b")
    async with plane(temporal_env, ledger, {LOCAL: leaky, LOCAL_14B: big}) as client:
        r = await route(client, "Write pytest unit tests for add()", kind="unit_tests")
    assert r.decision == "host" and r.attempts[0].outcome == "output_sensitive"
    assert big.prompts == [] and len(leaky.prompts) == 1
    assert AWS not in json.dumps(ledger.entries())


# ----------------------------------------------------------- human in the loop


async def test_pii_on_remote_tier_waits_for_an_approved_reviewer(temporal_env, ledger):
    enterprise = ScriptedExecutor([REFACTORED], model="scripted:32b")
    cfg = settings(reviewers=("security-lead",))
    payload = CODE + f"# owner: {EMAIL}\n"
    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}, cfg) as client:
        handle = await start_route(
            client,
            "Refactor calc",
            payload,
            "refactor",
            requested_by="claude-code",
            search_attributes=True,
        )
        early = await wait_for_route(handle, 10)
        assert early["decision"] == "pending_approval"
        assert "approve" in early["reviewer_command"]
        assert enterprise.prompts == []

        st = await send_review(client, handle.id, Review("approve", "claude-code"))
        assert "cannot review their own" in st.rejected_reviews[-1]
        st = await send_review(client, handle.id, Review("approve", "intern"))
        assert "not an approved reviewer" in st.rejected_reviews[-1]
        assert st.state == "awaiting_approval"

        assert [p["workflow_id"] for p in await list_pending(client)] == [handle.id]

        await send_review(client, handle.id, Review("approve", "security-lead", "ticket SEC-42"))
        r = await handle.result()
    assert r.decision == "enterprise"
    assert r.review == {
        "action": "approve",
        "reviewer": "security-lead",
        "reason": "ticket SEC-42",
        "redacted": False,
    }
    entry = ledger.entries()[-1]
    assert entry["approval"] == "requested" and entry["review"]["reviewer"] == "security-lead"
    assert entry["approval_wait_s"] > 0


async def test_secrets_cannot_be_approved_as_is_only_redacted(temporal_env, ledger):
    enterprise = ScriptedExecutor([REFACTORED], model="scripted:32b")
    payload = CODE + f"AWS_KEY = '{AWS}'\n"
    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}) as client:
        handle = await start_route(
            client, "Refactor calc", payload, "refactor", search_attributes=True
        )
        await wait_state(handle, "awaiting_approval")
        st = await send_review(client, handle.id, Review("approve", "security-lead"))
        assert "approve-as-is is not allowed" in st.rejected_reviews[-1]

        redacted = CODE + "AWS_KEY = os.environ['AWS_KEY']\n"
        await send_review(
            client, handle.id, Review("redact", "security-lead", "moved to env", redacted)
        )
        r = await handle.result()
    assert r.decision == "enterprise" and r.review["redacted"] is True
    assert AWS not in enterprise.prompts[0] and "os.environ" in enterprise.prompts[0]
    entry = ledger.entries()[-1]
    assert entry["final_payload_sha256"] != entry["payload_sha256"]


async def test_incomplete_redaction_goes_back_to_the_host(temporal_env, ledger):
    enterprise = ScriptedExecutor([REFACTORED])
    payload = CODE + f"AWS_KEY = '{AWS}'\n"
    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}) as client:
        handle = await start_route(client, "Refactor calc", payload, "refactor")
        await wait_state(handle, "awaiting_approval")
        await send_review(
            client, handle.id, Review("redact", "security-lead", "", CODE + f"# {EMAIL}\n")
        )
        r = await handle.result()
    assert r.decision == "host" and "still contains email" in r.reason
    assert enterprise.prompts == []


async def test_deny_keeps_it_with_the_host(temporal_env, ledger):
    enterprise = ScriptedExecutor([REFACTORED])
    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}) as client:
        handle = await start_route(client, "Refactor calc", CODE + f"# {EMAIL}\n", "refactor")
        await wait_state(handle, "awaiting_approval")
        await send_review(client, handle.id, Review("deny", "security-lead", "customer data"))
        r = await handle.result()
    assert r.decision == "host" and r.reason.startswith("denied by security-lead")
    assert enterprise.prompts == []


async def test_approval_timeout_fails_closed(temporal_env, ledger):
    enterprise = ScriptedExecutor([REFACTORED])
    cfg = settings(timeout_s=2)
    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}, cfg) as client:
        r = await route(client, "Refactor calc", CODE + f"# {EMAIL}\n", "refactor")
    assert r.decision == "host" and "timed out" in r.reason
    assert enterprise.prompts == []
    assert ledger.entries()[-1]["approval"] == "timed_out"
    assert ledger.summary()["approvals"]["timed_out"] == 1


# --------------------------------------------- audit: history, codec, visibility


async def test_history_is_encrypted_and_replays_deterministically(temporal_env, ledger):
    small = ScriptedExecutor([BROKEN])
    big = ScriptedExecutor([GOOD_TESTS], model="scripted:14b")
    payload = CODE + f"# {EMAIL} {AWS}\n"
    async with plane(temporal_env, ledger, {LOCAL: small, LOCAL_14B: big}) as client:
        handle = await start_route(
            client,
            "Write pytest unit tests for add()",
            payload,
            "unit_tests",
            search_attributes=True,
        )
        await handle.result()
        history = await handle.fetch_history()

    # A client with no codec key sees only ciphertext.
    raw = await Client.connect(
        temporal_env.client.service_client.config.target_host,
        namespace=temporal_env.client.namespace,
    )
    raw_history = await raw.get_workflow_handle(handle.id).fetch_history()
    payloads = list(_payloads(raw_history.to_json_dict(), ""))
    assert len(payloads) > 10, "expected payloads in history"
    for path, meta, data in payloads:
        assert EMAIL.encode() not in data and AWS.encode() not in data
        if ".searchAttributes." in path:
            # The server must index these, so they stay readable: enum labels only.
            assert json.loads(data) in SA_VOCAB, (path, data)
        else:
            assert base64.b64decode(meta["encoding"]) == b"binary/encrypted", path

    # And the run replays against the current workflow code.
    await Replayer(
        workflows=[RouteSubtaskWorkflow], data_converter=temporal_env.client.data_converter
    ).replay_workflow(history)


async def test_search_attributes_let_operators_find_pending_approvals(temporal_env, ledger):
    enterprise = ScriptedExecutor([REFACTORED])
    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}) as client:
        handle = await start_route(
            client,
            "Refactor calc",
            CODE + f"# {EMAIL}\n",
            "refactor",
            team="payments",
            search_attributes=True,
        )
        await wait_state(handle, "awaiting_approval")
        query = (
            "ArbiterState = 'awaiting_approval' AND ArbiterTeam = 'payments' "
            "AND ArbiterSensitivity = 'restricted'"
        )
        found = []
        for _ in range(50):
            found = [wf.id async for wf in client.list_workflows(query)]
            if handle.id in found:
                break
            await asyncio.sleep(0.1)
        assert handle.id in found
        await send_review(client, handle.id, Review("deny", "security-lead"))
        await handle.result()
        done = await describe(client, handle.id)
    assert done["decision"] == "host"


SA_VOCAB = {
    "LOW",
    "MEDIUM",
    "HIGH",
    "open",
    "restricted",
    "default",
    "payments",
    "assessing",
    "awaiting_approval",
    "running",
    "done",
    "local",
    "enterprise",
    "frontier",
    "host",
}


def _payloads(node, path):
    if isinstance(node, dict):
        meta = node.get("metadata")
        if isinstance(meta, dict) and "encoding" in meta and "data" in node:
            yield path, meta, base64.b64decode(node["data"])
        for k, v in node.items():
            yield from _payloads(v, f"{path}.{k}")
    elif isinstance(node, list):
        for v in node:
            yield from _payloads(v, path)


@pytest.mark.filterwarnings("ignore")
def test_control_queue_name_is_stable():
    # Renaming the queue strands running workflows: treat it as an API.
    assert CONTROL_QUEUE == "arbiter-control"
    assert data_converter is not None
