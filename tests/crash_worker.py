"""A worker process for tests/test_durability.py to kill with SIGKILL.

Runs the control worker and a ``local-ollama`` worker whose model never finishes: it
writes a marker file when generation starts, then streams (heartbeats) until the process
is killed. Not a test module; pytest does not collect it.

    python crash_worker.py <temporal-address> <namespace> <ledger-path> <marker-path>
"""

from __future__ import annotations

import asyncio
import dataclasses
import pathlib
import sys
import time

from temporalio.client import Client

from arbiter.config import DEFAULT_TIERS, LOCAL, ApprovalPolicy, Settings
from arbiter.durable.client import data_converter
from arbiter.durable.codec import load_codec
from arbiter.durable.worker import control_worker, tier_worker
from arbiter.executor import Generation
from arbiter.ledger import Ledger

HEARTBEAT_S = 2


def crash_settings() -> Settings:
    tiers = {
        q: dataclasses.replace(spec, schedule_to_start_s=10, heartbeat_s=HEARTBEAT_S)
        for q, spec in DEFAULT_TIERS.items()
    }
    return Settings(tiers=tiers, approval=ApprovalPolicy())


class NeverFinishes:
    model = "doomed:7b"

    def __init__(self, marker: pathlib.Path):
        self.marker = marker

    def generate(self, prompt: str, on_progress=None, budget_s=None) -> Generation:
        self.marker.write_text("generating")
        chunk = 0
        while True:  # until SIGKILL
            chunk += 1
            if on_progress:
                on_progress(chunk)
            time.sleep(0.2)


async def main(address: str, namespace: str, ledger: str, marker: str) -> None:
    client = await Client.connect(
        address, namespace=namespace, data_converter=data_converter(load_codec())
    )
    cfg = crash_settings()
    workers = [
        control_worker(client, cfg, Ledger(pathlib.Path(ledger)), None),
        tier_worker(client, LOCAL, NeverFinishes(pathlib.Path(marker))),
    ]
    await asyncio.gather(*(w.run() for w in workers))


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:5]))
