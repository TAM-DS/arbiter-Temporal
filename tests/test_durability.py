"""Chaos tests: the control plane survives losing its workers.

The README claims a route survives process and worker restarts. These tests make that a
measured fact, not a property inherited from Temporal's marketing:

1. SIGKILL the whole worker process (control plane and model tier) while a model is
   mid-generation. Fresh workers finish the same route: Temporal notices the missed
   heartbeats, retries the generation on the new pool, and the new control worker
   rebuilds the workflow's state by replaying history. Exactly one receipt is written.
2. Stop every worker while a route is parked for human approval, send the approval while
   no worker is running, then start fresh workers. The signal is durable; nothing is lost.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import signal
import subprocess
import sys
import time

import pytest
from conftest import ScriptedExecutor
from crash_worker import HEARTBEAT_S, crash_settings
from temporalio.api.enums.v1 import EventType, TimeoutType
from test_workflow import CODE, EMAIL, GOOD_TESTS, REFACTORED, plane, settings, wait_state

from arbiter.config import ENTERPRISE, LOCAL, LOCAL_14B
from arbiter.durable.client import start_route, status
from arbiter.durable.models import REVIEW_SIGNAL, Review
from arbiter.durable.worker import STICKY_TIMEOUT

pytestmark = pytest.mark.asyncio(loop_scope="session")

HERE = pathlib.Path(__file__).parent


async def _wait_for(path: pathlib.Path, proc: subprocess.Popen, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        if proc.poll() is not None:
            raise AssertionError(f"crash worker exited early: {proc.stderr.read().decode()}")
        await asyncio.sleep(0.1)
    raise AssertionError("crash worker never started generating")


async def test_sigkill_mid_generation_and_a_fresh_pool_finishes_the_route(
    temporal_env, ledger, tmp_path
):
    marker = tmp_path / "generating"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(HERE / "crash_worker.py"),
            temporal_env.client.service_client.config.target_host,
            temporal_env.client.namespace,
            str(ledger.path),
            str(marker),
        ],
        env=os.environ.copy(),
        stderr=subprocess.PIPE,
    )
    try:
        handle = await start_route(
            temporal_env.client, "Write pytest unit tests for add()", CODE, "unit_tests"
        )
        await _wait_for(marker, proc)
        proc.send_signal(signal.SIGKILL)  # no graceful shutdown, no failure reported
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    killed_at = time.monotonic()
    fresh = ScriptedExecutor([GOOD_TESTS])
    big = ScriptedExecutor([GOOD_TESTS], model="scripted:14b")
    async with plane(temporal_env, ledger, {LOCAL: fresh, LOCAL_14B: big}, crash_settings()):
        r = await asyncio.wait_for(handle.result(), timeout=60)
    recovery_s = time.monotonic() - killed_at

    # Same route, same tier, finished by the new pool; the 14B was never needed.
    assert r.decision == "local" and r.tier == LOCAL
    assert [(a.queue, a.outcome) for a in r.attempts] == [(LOCAL, "passed")]
    assert len(fresh.prompts) == 1 and big.prompts == []

    # History shows why: attempt 1 timed out on heartbeat, attempt 2 ran on the new pool.
    events = [e async for e in handle.fetch_history_events()]
    started = [
        e.activity_task_started_event_attributes
        for e in events
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
    ]
    generate = started[1]  # [assess, generate, record_receipt]
    assert generate.attempt == 2
    timeout = generate.last_failure.timeout_failure_info.timeout_type
    assert timeout == TimeoutType.TIMEOUT_TYPE_HEARTBEAT

    # The ledger holds exactly one receipt for the route, and the chain verifies.
    entries = ledger.entries()
    assert len(entries) == 1 and entries[0]["decision"] == "local"
    assert ledger.verify()[0]

    # Recovery is bounded, not luck: heartbeat timeout (detect the dead model call) +
    # retry backoff (2 s) + sticky timeout (hand the workflow to a live control worker).
    # Measured ~8 s; was ~15 s with the SDK's default 10 s sticky timeout.
    budget = HEARTBEAT_S + 2 + STICKY_TIMEOUT.total_seconds()
    assert recovery_s < budget + 4, f"recovered in {recovery_s:.1f}s, budget {budget:.0f}s"


async def test_approval_sent_while_no_worker_runs_is_not_lost(temporal_env, ledger):
    enterprise = ScriptedExecutor([REFACTORED], model="scripted:32b")
    cfg = settings(reviewers=("security-lead",))
    payload = CODE + f"# owner: {EMAIL}\n"

    async with plane(temporal_env, ledger, {}, cfg) as client:
        handle = await start_route(client, "Refactor calc", payload, "refactor")
        await wait_state(handle, "awaiting_approval")
    # Every worker is gone now. The reviewer approves anyway.
    await handle.signal(REVIEW_SIGNAL, Review("approve", "security-lead", "SEC-7"))

    async with plane(temporal_env, ledger, {ENTERPRISE: enterprise}, cfg):
        r = await asyncio.wait_for(handle.result(), timeout=30)
        st = await status(handle)  # queries work on the fresh worker too

    assert r.decision == "enterprise" and r.review["reviewer"] == "security-lead"
    assert st.state == "done"
    assert len(enterprise.prompts) == 1
    assert len(ledger.entries()) == 1
