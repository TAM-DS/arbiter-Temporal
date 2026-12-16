"""Workers: one control-plane worker, one pool per tier.

``arbiter worker --all`` runs every enabled queue in one process, which is what you
want on a laptop. In a real deployment each tier is its own deployment, sized for its
hardware: a few 14B workers on Apple Silicon, a GPU node group for ``enterprise-vpc``,
a horizontally scaled stateless pool for ``arbiter-control``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from ..config import CONTROL_QUEUE, Settings
from ..executor import Executor
from ..ledger import Ledger
from ..savings import Rates
from .activities import ControlActivities, TierActivities, build_executor
from .workflow import RouteSubtaskWorkflow


def control_worker(
    client: Client, settings: Settings, ledger: Ledger, rates: Rates | None
) -> Worker:
    acts = ControlActivities(settings, ledger, rates)
    return Worker(
        client,
        task_queue=CONTROL_QUEUE,
        workflows=[RouteSubtaskWorkflow],
        activities=[acts.assess, acts.record_receipt],
        activity_executor=ThreadPoolExecutor(max_workers=16),
    )


def tier_worker(client: Client, queue: str, executor: Executor, max_concurrent: int = 1) -> Worker:
    acts = TierActivities(queue, executor)
    return Worker(
        client,
        task_queue=queue,
        activities=[acts.generate],
        activity_executor=ThreadPoolExecutor(max_workers=max(max_concurrent, 1)),
        # Back-pressure lives here: a laptop GPU runs one generation at a time, and
        # further tasks wait in the queue instead of thrashing the model.
        max_concurrent_activities=max_concurrent,
    )


def build_workers(
    client: Client,
    settings: Settings,
    queues: Iterable[str],
    ledger: Ledger,
    rates: Rates | None,
) -> list[Worker]:
    workers = []
    for q in queues:
        if q == CONTROL_QUEUE:
            workers.append(control_worker(client, settings, ledger, rates))
            continue
        spec = settings.tiers[q]
        if not spec.enabled:
            raise ValueError(f"tier {q} is not configured (no endpoint in arbiter.toml)")
        workers.append(tier_worker(client, q, build_executor(spec), spec.max_concurrent))
    return workers


async def run_workers(workers: list[Worker]) -> None:
    await asyncio.gather(*(w.run() for w in workers))
