"""The real MCP server over stdio, against the real control plane.

v1's README listed "works end to end over MCP stdio" as run by hand only. This closes
that gap: a subprocess runs ``arbiter.server`` exactly as Claude Code would, and the
test talks to it with the MCP client.
"""

from __future__ import annotations

import json
import os
import sys

import pytest
from conftest import TEST_CODEC_KEY, ScriptedExecutor
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_workflow import CODE, EMAIL, GOOD_TESTS, REFACTORED, plane

from arbiter.config import ENTERPRISE, LOCAL
from arbiter.durable.client import send_review
from arbiter.durable.models import Review

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _json(result) -> dict:
    return json.loads(result.content[0].text)


async def test_route_over_mcp_stdio(temporal_env, ledger, tmp_path):
    cfg = tmp_path / "arbiter.toml"
    cfg.write_text('[tiers.enterprise-vpc]\nendpoint = "http://10.0.0.5:8000"\n')
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "arbiter.server"],
        env={
            **os.environ,
            "TEMPORAL_ADDRESS": temporal_env.client.service_client.config.target_host,
            "ARBITER_CODEC_KEY": TEST_CODEC_KEY,
            "ARBITER_LEDGER": str(ledger.path),
            "ARBITER_CONFIG": str(cfg),
            "ARBITER_REQUESTER": "claude-code",
            "ARBITER_WAIT_SECONDS": "30",
        },
    )
    local = ScriptedExecutor([GOOD_TESTS])
    enterprise = ScriptedExecutor([REFACTORED])
    async with (
        plane(temporal_env, ledger, {LOCAL: local, ENTERPRISE: enterprise}) as client,
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        names = sorted(t.name for t in (await session.list_tools()).tools)
        assert names == ["classify_subtask", "route_status", "route_subtask", "savings_report"]

        preview = _json(
            await session.call_tool(
                "classify_subtask",
                {"task": "Refactor calc", "payload": CODE + f"# {EMAIL}\n", "kind": "refactor"},
            )
        )
        assert preview["needs_approval"] and preview["ladder"] == [ENTERPRISE]

        r = _json(
            await session.call_tool(
                "route_subtask",
                {
                    "task": "Write pytest unit tests for add()",
                    "payload": CODE,
                    "kind": "unit_tests",
                },
            )
        )
        assert r["decision"] == "local" and "def test_add" in r["output"]

        pending = _json(
            await session.call_tool(
                "route_subtask",
                {"task": "Refactor calc", "payload": CODE + f"# {EMAIL}\n", "kind": "refactor"},
            )
        )
        assert pending["decision"] == "pending_approval"
        wf = pending["workflow_id"]

        # A person approves out of band; the agent only polls.
        await send_review(client, wf, Review("approve", "security-lead"))
        await (client.get_workflow_handle(wf)).result()
        done = _json(await session.call_tool("route_status", {"workflow_id": wf}))
        assert done["decision"] == "enterprise"
        assert done["review"]["reviewer"] == "security-lead"

        report = _json(await session.call_tool("savings_report", {}))
        assert report["routed_local"] == 1 and report["routed_enterprise"] == 1
        assert report["approvals"]["approve"] == 1 and report["ledger_verified"]
