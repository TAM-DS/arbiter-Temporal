"""Connect to Temporal with Arbiter's encrypted data converter, and start/inspect routes.

Works against ``temporal server start-dev`` on a laptop and, unchanged, against a
self-hosted cluster or Temporal Cloud: set ``TEMPORAL_ADDRESS``, ``TEMPORAL_NAMESPACE``
and either ``TEMPORAL_API_KEY`` or ``TEMPORAL_TLS_CERT`` + ``TEMPORAL_TLS_KEY``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import uuid
from pathlib import Path
from typing import Any

from temporalio.client import Client, WorkflowExecutionStatus, WorkflowHandle
from temporalio.converter import DataConverter, DefaultFailureConverterWithEncodedAttributes
from temporalio.service import TLSConfig

from ..config import CONTROL_QUEUE, Settings
from .codec import EncryptionCodec, load_codec
from .models import REVIEW_SIGNAL, STATUS_QUERY, WORKFLOW_NAME, Review, RouteRequest, RouteResult
from .models import Status as RouteStatus
from .workflow import SEARCH_ATTRIBUTES


def data_converter(codec: EncryptionCodec | None = None) -> DataConverter:
    return dataclasses.replace(
        DataConverter.default,
        payload_codec=codec or load_codec(),
        failure_converter_class=DefaultFailureConverterWithEncodedAttributes,
    )


async def connect(
    settings: Settings, codec: EncryptionCodec | None = None, identity: str | None = None
) -> Client:
    tls: bool | TLSConfig = False
    cert, key = os.environ.get("TEMPORAL_TLS_CERT"), os.environ.get("TEMPORAL_TLS_KEY")
    if cert and key:
        tls = TLSConfig(
            client_cert=Path(cert).read_bytes(), client_private_key=Path(key).read_bytes()
        )
    api_key = os.environ.get("TEMPORAL_API_KEY")
    return await Client.connect(
        settings.temporal_address,
        namespace=settings.temporal_namespace,
        data_converter=data_converter(codec),
        tls=tls or bool(api_key),
        api_key=api_key,
        # Temporal records the sending client's identity on every signal event.
        **({"identity": identity} if identity else {}),
    )


async def search_attributes_registered(client: Client) -> bool:
    """True if the namespace has Arbiter's custom search attributes.

    They let operators ask Temporal things like "every restricted route awaiting
    approval for team payments". If they are missing, Arbiter still runs; it just
    doesn't tag workflows.
    """
    from temporalio.api.operatorservice.v1 import ListSearchAttributesRequest

    try:
        resp = await client.operator_service.list_search_attributes(
            ListSearchAttributesRequest(namespace=client.namespace)
        )
    except Exception:  # noqa: BLE001 - permission or server differences: just don't tag
        return False
    return all(k.name in resp.custom_attributes for k in SEARCH_ATTRIBUTES)


async def start_route(
    client: Client,
    task: str,
    payload: str = "",
    kind: str | None = None,
    *,
    requested_by: str = "host-agent",
    team: str = "default",
    search_attributes: bool | None = None,
) -> WorkflowHandle:
    if search_attributes is None:
        search_attributes = await search_attributes_registered(client)
    req = RouteRequest(task, payload, kind, requested_by, team, search_attributes)
    return await client.start_workflow(
        WORKFLOW_NAME,
        req,
        id=f"arbiter-{team}-{uuid.uuid4().hex[:12]}",
        task_queue=CONTROL_QUEUE,
        result_type=RouteResult,
    )


async def status(handle: WorkflowHandle) -> RouteStatus:
    return await handle.query(STATUS_QUERY, result_type=RouteStatus)


async def send_review(client: Client, workflow_id: str, review: Review) -> RouteStatus:
    handle = client.get_workflow_handle(workflow_id)
    await handle.signal(REVIEW_SIGNAL, review)
    # Signals are fire-and-forget; read back whether the workflow accepted it.
    for _ in range(20):
        st = await status(handle)
        if st.review is not None or len(st.rejected_reviews) > 0 or st.state != "awaiting_approval":
            return st
        await asyncio.sleep(0.1)
    return st


def pending_response(workflow_id: str, st: RouteStatus) -> dict[str, Any]:
    allowed = "approve|redact|deny" if st.approve_as_is_allowed else "redact|deny"
    return {
        "decision": "pending_approval",
        "workflow_id": workflow_id,
        "level": st.level,
        "sensitivity": st.sensitivity,
        "finding_rules": st.finding_rules,
        "approval_reason": st.approval_reason,
        "reason": (
            "A person must approve before this payload leaves the machine. Do not approve "
            "it yourself. Continue with other work, or do this subtask yourself without "
            "forwarding the payload. Check back with route_status."
        ),
        "reviewer_command": f"arbiter review {workflow_id} <{allowed}> --as <name>",
    }


async def wait_for_route(handle: WorkflowHandle, wait_s: float) -> dict[str, Any]:
    """Wait up to ``wait_s`` for a result; return early if the workflow parks for approval."""
    result_task = asyncio.ensure_future(handle.result())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    try:
        while True:
            done, _ = await asyncio.wait({result_task}, timeout=0.5)
            if done:
                return dataclasses.asdict(result_task.result())
            st = await status(handle)
            if st.state == "awaiting_approval" and st.review is None:
                return pending_response(handle.id, st)
            if loop.time() >= deadline:
                return {
                    "decision": "running",
                    "workflow_id": handle.id,
                    "state": st.state,
                    "attempts": [dataclasses.asdict(a) for a in st.attempts],
                    "reason": "still running; check back with route_status",
                }
    finally:
        if not result_task.done():
            result_task.cancel()


async def describe(client: Client, workflow_id: str) -> dict[str, Any]:
    handle = client.get_workflow_handle(workflow_id, result_type=RouteResult)
    desc = await handle.describe()
    if desc.status == WorkflowExecutionStatus.COMPLETED:
        return dataclasses.asdict(await handle.result())
    if desc.status != WorkflowExecutionStatus.RUNNING:
        return {
            "decision": "host",
            "workflow_id": workflow_id,
            "reason": f"workflow ended {desc.status.name}: do the work yourself",
        }
    st = await status(handle)
    if st.state == "awaiting_approval" and st.review is None:
        return pending_response(workflow_id, st)
    return {
        "decision": "running",
        "workflow_id": workflow_id,
        "state": st.state,
        "attempts": [dataclasses.asdict(a) for a in st.attempts],
    }


async def list_pending(client: Client) -> list[dict[str, Any]]:
    query = f"WorkflowType = '{WORKFLOW_NAME}' AND ExecutionStatus = 'Running'"
    out = []
    async for wf in client.list_workflows(query):
        st = await status(client.get_workflow_handle(wf.id))
        if st.state == "awaiting_approval" and st.review is None:
            out.append(
                {
                    "workflow_id": wf.id,
                    "started": wf.start_time.isoformat(),
                    **pending_response(wf.id, st),
                }
            )
    return out
