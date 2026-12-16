"""Record golden workflow histories for ``tests/test_replay.py``.

Run once per intentional workflow change, review the diff, commit. CI replays every
recorded history against the current ``RouteSubtaskWorkflow``: if a code change would
make a workflow that is already running take a different path, replay fails in CI
instead of in production. (When a change *must* alter the path, gate it with
``workflow.patched()`` and record a new history beside the old one.)

    python scripts/record_histories.py   # needs the Temporal CLI on PATH
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from conftest import TEST_CODEC_KEY, ScriptedExecutor, temporal_binary  # noqa: E402

os.environ["ARBITER_CODEC_KEY"] = TEST_CODEC_KEY

from temporalio.testing import WorkflowEnvironment  # noqa: E402
from test_workflow import (  # noqa: E402
    AWS,
    BROKEN,
    CODE,
    DROPPED,
    EMAIL,
    GOOD_DOCS,
    REFACTORED,
    plane,
    settings,
    wait_state,
)

from arbiter.config import ENTERPRISE, LOCAL, LOCAL_14B  # noqa: E402
from arbiter.durable.client import data_converter, send_review, start_route  # noqa: E402
from arbiter.durable.codec import EncryptionCodec  # noqa: E402
from arbiter.durable.models import Review  # noqa: E402
from arbiter.durable.workflow import SEARCH_ATTRIBUTES  # noqa: E402
from arbiter.ledger import Ledger  # noqa: E402

OUT = ROOT / "tests" / "histories"


async def main() -> None:
    codec = EncryptionCodec(base64.b64decode(TEST_CODEC_KEY))
    env = await WorkflowEnvironment.start_local(
        data_converter=data_converter(codec),
        search_attributes=list(SEARCH_ATTRIBUTES),
        dev_server_existing_path=temporal_binary(),
    )
    ledger = Ledger(OUT / ".scratch-ledger.jsonl")
    try:

        async def record(name, handle):
            await handle.result()
            hist = await handle.fetch_history()
            (OUT / f"{name}.json").write_text(hist.to_json())
            print("recorded", name)

        tiers = {
            LOCAL: ScriptedExecutor([DROPPED, BROKEN]),
            LOCAL_14B: ScriptedExecutor([GOOD_DOCS, BROKEN], model="scripted:14b"),
            ENTERPRISE: ScriptedExecutor([REFACTORED], model="scripted:32b"),
        }
        async with plane(env, ledger, tiers, settings(timeout_s=2)) as client:
            h = await start_route(
                client, "Add docstrings to calc", CODE, "docstring", search_attributes=True
            )
            await record("escalate_7b_to_14b", h)

            h = await start_route(
                client, "Write pytest unit tests", CODE, "unit_tests", search_attributes=True
            )
            await record("escalate_to_host", h)

            h = await start_route(
                client,
                "Refactor calc",
                CODE + f"K = '{AWS}'\n",
                "refactor",
                requested_by="claude-code",
                search_attributes=True,
            )
            await wait_state(h, "awaiting_approval")
            await send_review(client, h.id, Review("approve", "claude-code"))  # rejected
            await send_review(
                client,
                h.id,
                Review("redact", "security-lead", "env var", CODE + "K = os.environ['K']\n"),
            )
            await record("approval_redact", h)

            h = await start_route(
                client, "Refactor calc", CODE + f"# {EMAIL}\n", "refactor", search_attributes=True
            )
            await record("approval_timeout", h)
    finally:
        ledger.path.unlink(missing_ok=True)
        await env.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
