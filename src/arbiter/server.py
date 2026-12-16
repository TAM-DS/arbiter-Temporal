"""Arbiter's MCP server: four tools, stdio transport.

``route_subtask`` starts a durable ``RouteSubtask`` workflow and waits a bounded time
for it. If the workflow parks for human approval, the tool returns at once with
``pending_approval`` and the workflow ID; the host agent carries on and checks back with
``route_status``. The workflow keeps waiting even if this server, the agent or the
laptop restarts.

No tool can approve, redact or deny. Approval is a Temporal signal sent by a person
(``arbiter review``), never by the agent that asked: separation of duties.
``tests/test_invariants.py`` holds the server to that.
"""

from __future__ import annotations

import os
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .classify import KINDS
from .config import load_settings
from .durable.activities import assess_payload
from .durable.client import connect, describe, start_route, wait_for_route
from .ledger import Ledger

TOOL_NAMES = ("route_subtask", "route_status", "classify_subtask", "savings_report")

mcp = MCPServer(
    "arbiter",
    instructions=(
        "Arbiter decides where a subtask should run: a free local model, an internal "
        "enterprise GPU pool, or back to you. Call classify_subtask to preview, "
        "route_subtask to run it, route_status to check on one that is pending, and "
        "savings_report for totals. If the decision is 'host', do the work yourself. If "
        "it is 'pending_approval', a person must approve: never try to approve it "
        "yourself."
    ),
)

_client = None


async def _connected():
    global _client
    if _client is None:
        _client = await connect(load_settings())
    return _client


@mcp.tool(
    description=(
        "Route a subtask through Arbiter's durable control plane. Returns decision "
        "'local' or 'enterprise' with validated output, 'host' with the reason you "
        "should do it yourself, or 'pending_approval' with a workflow_id if the payload "
        "holds secrets or personal data and would leave this machine. Use for unit tests, "
        "docstrings, type hints, renames, formatting, refactors and similar. Optional "
        f"kind: one of {', '.join(sorted(KINDS))}. Every route writes a receipt with "
        "metadata only."
    ),
    annotations=ToolAnnotations(read_only_hint=False, open_world_hint=False),
)
async def route_subtask(task: str, payload: str = "", kind: str | None = None) -> dict[str, Any]:
    client = await _connected()
    handle = await start_route(
        client,
        task,
        payload,
        kind,
        requested_by=os.environ.get("ARBITER_REQUESTER", "host-agent"),
        team=os.environ.get("ARBITER_TEAM", "default"),
    )
    return await wait_for_route(handle, float(os.environ.get("ARBITER_WAIT_SECONDS", "240")))


@mcp.tool(
    description=(
        "Check a route that returned 'pending_approval' or 'running'. Returns the final "
        "result once it has finished. Reads only."
    ),
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
async def route_status(workflow_id: str) -> dict[str, Any]:
    return await describe(await _connected(), workflow_id)


@mcp.tool(
    description=(
        "Preview a routing decision without running anything: complexity with reasons, "
        "whether the payload holds secrets or personal data, which task queues it would "
        "try, and whether a person would have to approve. Writes nothing."
    ),
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
def classify_subtask(task: str, payload: str = "", kind: str | None = None) -> dict[str, Any]:
    a = assess_payload(task, payload, kind, load_settings())
    return {
        "complexity": {
            "level": a.level,
            "reasons": a.complexity_reasons,
            "kind": a.kind,
            "inferred_kind": a.effective_kind,
            "payload_tokens": a.payload_tokens,
        },
        "sensitivity": a.sensitivity,
        "findings": a.findings,
        "ladder": a.ladder,
        "needs_approval": a.needs_approval,
        "approval_reason": a.approval_reason,
        "plan_reasons": a.plan_reasons,
        "policy_version": a.policy_version,
    }


@mcp.tool(
    description=(
        "Totals from the receipt ledger: routed per tier, kept with the host, escalations, "
        "approvals, tokens, frontier cost avoided gross and net of the handoff (null "
        "until rates are configured), and whether the hash chain verifies."
    ),
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
def savings_report() -> dict[str, Any]:
    return Ledger().summary()


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
