"""Command line: workers, the MCP server, routing, review and the ledger.

arbiter worker --all                     control plane + every configured tier
arbiter worker --queue local-ollama      one pool
arbiter serve                            MCP server on stdio
arbiter route "task" --payload-file f    run a route from the shell and wait
arbiter pending                          routes waiting for a reviewer
arbiter review <id> approve --as name    approve / redact / deny
arbiter status <id>
arbiter classify "task" [--payload-file f] [--kind k]
arbiter report | verify
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from .classify import KINDS
from .config import CONTROL_QUEUE, TIER_QUEUES, load_settings
from .ledger import Ledger


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


async def _worker(queues: list[str]) -> None:
    from .durable.client import connect
    from .durable.worker import build_workers, run_workers
    from .savings import load_rates

    settings = load_settings()
    client = await connect(settings)
    workers = build_workers(client, settings, queues, Ledger(), load_rates())
    print(f"arbiter: polling {', '.join(queues)} on {settings.temporal_address}", file=sys.stderr)
    await run_workers(workers)


async def _route(args) -> int:
    import dataclasses

    from .durable.client import connect, start_route, wait_for_route

    client = await connect(load_settings())
    payload = args.payload_file.read_text() if args.payload_file else ""
    handle = await start_route(
        client, args.task, payload, args.kind, requested_by=args.requested_by, team=args.team
    )
    result = await wait_for_route(handle, args.wait)
    if args.wait_approval and result["decision"] == "pending_approval":
        _print(result)
        print("waiting for a reviewer...", file=sys.stderr)
        result = dataclasses.asdict(await handle.result())
    _print(result)
    return 0


async def _review(args) -> int:
    import dataclasses
    import getpass
    import socket

    from .durable.client import connect, send_review
    from .durable.models import Review

    redacted = args.redacted_file.read_text() if args.redacted_file else None
    # Self-asserted name, plus the OS user and host, both recorded in history.
    identity = f"{args.reviewer} ({getpass.getuser()}@{socket.gethostname()})"
    client = await connect(load_settings(), identity=identity)
    st = await send_review(
        client, args.workflow_id, Review(args.action, args.reviewer, args.reason or "", redacted)
    )
    _print(dataclasses.asdict(st))
    accepted = st.review is not None and st.review.get("reviewer") == args.reviewer
    if not accepted:
        print("review was NOT accepted; see rejected_reviews", file=sys.stderr)
    return 0 if accepted else 1


async def _status(workflow_id: str) -> int:
    from .durable.client import connect, describe

    _print(await describe(await connect(load_settings()), workflow_id))
    return 0


async def _pending() -> int:
    from .durable.client import connect, list_pending

    _print(await list_pending(await connect(load_settings())))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="arbiter")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("serve", help="run the MCP server on stdio")

    w = sub.add_parser("worker", help="run Temporal workers")
    g = w.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true", help="control plane + every configured tier")
    g.add_argument("--queue", action="append", choices=[CONTROL_QUEUE, *TIER_QUEUES])

    r = sub.add_parser("route", help="route a subtask and wait for the result")
    r.add_argument("task")
    r.add_argument("--payload-file", type=Path)
    r.add_argument("--kind", choices=sorted(KINDS))
    r.add_argument("--requested-by", default="cli")
    r.add_argument("--team", default="default")
    r.add_argument("--wait", type=float, default=600)
    r.add_argument(
        "--wait-approval",
        action="store_true",
        help="if approval is needed, keep waiting for the reviewer",
    )

    v = sub.add_parser("review", help="approve, redact or deny a pending route")
    v.add_argument("workflow_id")
    v.add_argument("action", choices=["approve", "redact", "deny"])
    v.add_argument("--as", dest="reviewer", required=True)
    v.add_argument("--reason")
    v.add_argument("--redacted-file", type=Path)

    s = sub.add_parser("status", help="status or result of a route")
    s.add_argument("workflow_id")
    sub.add_parser("pending", help="routes waiting for a reviewer")

    c = sub.add_parser("classify", help="preview a routing decision")
    c.add_argument("task")
    c.add_argument("--payload-file", type=Path)
    c.add_argument("--kind", choices=sorted(KINDS))
    sub.add_parser("report", help="ledger totals")
    sub.add_parser("verify", help="verify the ledger hash chain")
    args = parser.parse_args(argv)

    if args.cmd == "serve":
        from .server import main as serve

        serve()
        return 0
    if args.cmd == "worker":
        settings = load_settings()
        queues = [CONTROL_QUEUE, *settings.enabled_queues()] if args.all else args.queue
        asyncio.run(_worker(queues))
        return 0
    if args.cmd == "route":
        return asyncio.run(_route(args))
    if args.cmd == "review":
        return asyncio.run(_review(args))
    if args.cmd == "status":
        return asyncio.run(_status(args.workflow_id))
    if args.cmd == "pending":
        return asyncio.run(_pending())
    if args.cmd == "classify":
        from .server import classify_subtask

        payload = args.payload_file.read_text() if args.payload_file else ""
        _print(classify_subtask(args.task, payload, args.kind))
        return 0
    if args.cmd == "report":
        _print(Ledger().summary())
        return 0
    ok, detail = Ledger().verify()
    print(detail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
