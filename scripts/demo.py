"""One-command tour of the durable control plane.

    python scripts/demo.py            # scripted models: no Ollama needed, ~20 seconds
    python scripts/demo.py --live     # real qwen2.5-coder 7B/14B through Ollama
    python scripts/demo.py --hold     # keep the Temporal UI up afterwards to explore

It starts its own Temporal dev server (the same single binary as
``temporal server start-dev``, SQLite-backed, with the Web UI), the control-plane worker
and a worker pool per tier, then walks through four scenarios:

  1. Tiered routing      unit tests -> local-ollama; a heavy refactor -> enterprise-vpc
  2. Escalation          7B fails AST validation -> 14B retries with the error -> passes
  3. Human in the loop   a secret on a remote-bound task parks the workflow; the agent's
                         self-approval is refused; a security lead redacts; it resumes
  4. Durability          the 7B pool is offline; the task waits in its queue; a worker
                         starts; the task completes. Nothing was lost or re-sent.

In ``--live`` mode the enterprise tier is a stand-in (the 14B model on loopback) and the
7B failure in scenario 2 is *injected* (its output has a function removed), because a
healthy 7B model would usually pass. Both are labeled when they happen.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import os
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from temporalio.testing import WorkflowEnvironment  # noqa: E402

from arbiter.config import DEFAULT_TIERS, ENTERPRISE, LOCAL, LOCAL_14B, Settings  # noqa: E402
from arbiter.durable.client import (  # noqa: E402
    data_converter,
    send_review,
    start_route,
    status,
    wait_for_route,
)
from arbiter.durable.codec import EncryptionCodec  # noqa: E402
from arbiter.durable.models import Review  # noqa: E402
from arbiter.durable.worker import control_worker, tier_worker  # noqa: E402
from arbiter.durable.workflow import SEARCH_ATTRIBUTES  # noqa: E402
from arbiter.executor import Generation, OllamaExecutor  # noqa: E402
from arbiter.ledger import Ledger  # noqa: E402

CALC = """def total(items):
    return sum(i.price * i.qty for i in items)


def discount(amount, pct):
    return amount * (1 - pct / 100)
"""
SECRET_CALC = CALC + 'AWS_ACCESS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"\n'
REDACTED_CALC = CALC + 'AWS_ACCESS_KEY_ID = os.environ["AWS_ACCESS_KEY_ID"]\n'

B, D, G, Y, R, X = "\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[31m", "\033[0m"


def say(msg: str = "") -> None:
    print(msg, flush=True)


def head(n: int, title: str) -> None:
    say(f"\n{B}{n}. {title}{X}")


class Scripted:
    def __init__(self, model: str, replies: dict[str, str]):
        self.model, self.replies = model, replies

    def generate(self, prompt: str, on_progress=None, budget_s=None) -> Generation:
        if on_progress:
            on_progress(1)
        time.sleep(0.3)
        key = next(k for k in self.replies if k in prompt)
        if "previous attempt" in prompt and key + "+repair" in self.replies:
            key += "+repair"
        return Generation(self.replies[key], self.model, 60, 0.3)


class DropLastFunction:
    """Fault injection for --live: removes the last function from the model's output."""

    def __init__(self, inner):
        self.inner, self.model = inner, inner.model

    def generate(self, prompt: str, on_progress=None, budget_s=None) -> Generation:
        g = self.inner.generate(prompt, on_progress, budget_s)
        if "docstring" in prompt.lower() and "previous attempt" not in prompt:
            cut = g.text.rfind("\ndef ")
            if cut > 0:
                say(f"   {Y}[fault injected] removed the last function from 7B output{X}")
                g = dataclasses.replace(g, text=g.text[:cut] + "\n```")
        return g


DOCS = '"""{}."""'
SCRIPTED_7B = {
    "pytest": "```python\nfrom calc import total\n\n\ndef test_total_empty():\n"
    "    assert total([]) == 0\n```",
    # Drops discount(): exactly the failure seen in v1's live run.
    "docstring": f"```python\ndef total(items):\n    {DOCS.format('Sum of price*qty')}\n"
    "    return sum(i.price * i.qty for i in items)\n```",
}
SCRIPTED_14B = {
    "docstring": f"```python\ndef total(items):\n    {DOCS.format('Sum of price*qty')}\n"
    "    return sum(i.price * i.qty for i in items)\n\n\ndef discount(amount, pct):\n"
    f"    {DOCS.format('Apply a percent discount')}\n    return amount * (1 - pct / 100)\n```",
}
SCRIPTED_VPC = {
    "Refactor": "```python\nimport os\nfrom operator import mul\n\n\ndef total(items):\n"
    "    return sum(mul(i.price, i.qty) for i in items)\n\n\ndef discount(amount, pct):\n"
    "    return amount * (1 - pct / 100)\n\n\n"
    "AWS_ACCESS_KEY_ID = os.environ['AWS_ACCESS_KEY_ID']\n```",
}


def executors(live: bool):
    if not live:
        return (
            Scripted("scripted:qwen2.5-coder:7b", SCRIPTED_7B),
            Scripted("scripted:qwen2.5-coder:14b", SCRIPTED_14B),
            Scripted("scripted:vpc-32b", SCRIPTED_VPC),
        )
    host = os.environ.get("ARBITER_OLLAMA_HOST", "http://localhost:11434")
    small = DropLastFunction(OllamaExecutor("qwen2.5-coder:7b", host))
    big = OllamaExecutor("qwen2.5-coder:14b", host, timeout=420)
    vpc = OllamaExecutor("qwen2.5-coder:14b", host, timeout=420, network="private")
    return small, big, vpc


def show(r: dict) -> None:
    color = G if r["decision"] != "host" else Y
    say(f"   decision {color}{B}{r['decision']}{X}  tier={r.get('tier')}  model={r.get('model')}")
    for a in r.get("attempts", []):
        bits = [a["queue"], a["outcome"]] + ([a["check"]] if a.get("check") else [])
        say(f"   {D}attempt: {' / '.join(bits)}{' (repaired)' if a.get('repaired') else ''}{X}")
    say(f"   {D}reason: {r['reason']}{X}")
    if r.get("receipt"):
        say(f"   {D}receipt #{r['receipt']['seq']} {r['receipt']['hash'][:16]}…{X}")


async def main(live: bool, hold: bool) -> int:
    binary = os.environ.get("ARBITER_TEMPORAL_BIN") or shutil.which("temporal")
    work = Path(tempfile.mkdtemp(prefix="arbiter-demo-"))
    codec = EncryptionCodec(os.urandom(32))
    say(f"{B}Arbiter-Temporal demo{X} ({'live Ollama' if live else 'scripted models'})")
    say(f"{D}starting Temporal dev server (SQLite at {work / 'temporal.db'})…{X}")
    env = await WorkflowEnvironment.start_local(
        data_converter=data_converter(codec),
        search_attributes=list(SEARCH_ATTRIBUTES),
        dev_server_existing_path=binary,
        dev_server_database_filename=str(work / "temporal.db"),
        ui=True,
        ui_port=(ui_port := _free_port()),
    )
    client = env.client
    tiers = {q: dataclasses.replace(s, schedule_to_start_s=60) for q, s in DEFAULT_TIERS.items()}
    tiers[ENTERPRISE] = dataclasses.replace(tiers[ENTERPRISE], endpoint="http://127.0.0.1:1")
    settings = Settings(tiers=tiers)
    ledger = Ledger(work / "ledger.jsonl")
    small, big, vpc = executors(live)

    async with contextlib.AsyncExitStack() as stack:
        for w in (
            control_worker(client, settings, ledger, None),
            tier_worker(client, LOCAL_14B, big),
            tier_worker(client, ENTERPRISE, vpc),
        ):
            await stack.enter_async_context(w)
        local_pool = tier_worker(client, LOCAL, small)
        await stack.enter_async_context(local_pool)

        head(1, "Tiered routing by task queue")
        say("   'Write pytest unit tests for total()'  (LOW, clean)")
        h = await start_route(
            client,
            "Write pytest unit tests for total()",
            CALC,
            "unit_tests",
            search_attributes=True,
        )
        show(await wait_for_route(h, 600))
        say("   'Refactor total() to use operator.mul'  (HIGH refactor, clean)")
        if live:
            say(f"   {Y}[stand-in] enterprise-vpc is served by the 14B model on loopback{X}")
        h = await start_route(
            client, "Refactor total() to use operator.mul", CALC, "refactor", search_attributes=True
        )
        show(await wait_for_route(h, 600))

        head(2, "Durable escalation: AST failure on 7B -> repair prompt on 14B")
        h = await start_route(
            client, "Add docstrings to calc.py", CALC, "docstring", search_attributes=True
        )
        show(await wait_for_route(h, 900))

        head(3, "Human in the loop: a secret on a task bound for the GPU tier")
        h = await start_route(
            client,
            "Refactor total() to use operator.mul",
            SECRET_CALC,
            "refactor",
            requested_by="claude-code",
            search_attributes=True,
        )
        p = await wait_for_route(h, 60)
        say(f"   decision {Y}{B}{p['decision']}{X}  findings={p['finding_rules']}")
        say(f"   {D}{p['approval_reason']}{X}")
        say(f"   reviewer runs: {p['reviewer_command']}")
        st = await send_review(client, h.id, Review("approve", "claude-code"))
        say(f"   {R}agent tries to approve itself -> rejected:{X} {st.rejected_reviews[-1]}")
        st = await send_review(client, h.id, Review("approve", "security-lead"))
        say(f"   {R}security lead tries approve-as-is -> rejected:{X} {st.rejected_reviews[-1]}")
        await send_review(
            client,
            h.id,
            Review("redact", "security-lead", "key moved to env (SEC-118)", REDACTED_CALC),
        )
        say(f"   {G}security lead redacts{X} -> payload re-scanned by the gate -> resumes")
        show(await wait_for_route(h, 600))

        head(4, "Durability: the 7B worker pool goes offline")
        await local_pool.shutdown()
        say("   local-ollama pool stopped. Submitting a route anyway…")
        h = await start_route(
            client,
            "Write pytest unit tests for total()",
            CALC,
            "unit_tests",
            search_attributes=True,
        )
        await asyncio.sleep(3)
        st = await status(h)
        say(f"   after 3s: workflow state={st.state}; the task is waiting in its queue")
        say("   starting a fresh local-ollama worker…")
        await stack.enter_async_context(tier_worker(client, LOCAL, small))
        show(await wait_for_route(h, 600))

        say(f"\n{B}Ledger{X}")
        s = ledger.summary()
        for k in (
            "receipts",
            "routed_local",
            "routed_enterprise",
            "kept_with_host",
            "escalated_after_validation_failure",
            "approvals",
            "ledger_verified",
        ):
            say(f"   {k}: {s[k]}")
        say(f"   {D}{ledger.path}{X}")
        expected = s["receipts"] == 5 and s["ledger_verified"] and s["kept_with_host"] == 0
        if not live and not expected:
            say(f"{R}demo did not end as scripted{X}")
            return 1
        say(f"\n{D}Temporal history is AES-256-GCM encrypted: the server stored ciphertext.{X}")
        if hold:
            say(
                f"\n{B}Temporal UI:{X} http://localhost:{ui_port}  "
                "(payloads show as encrypted; that is the point)"
            )
            say("Ctrl-C to stop.")
            with contextlib.suppress(asyncio.CancelledError, KeyboardInterrupt):
                await asyncio.Event().wait()
    await env.shutdown()
    return 0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="use real Ollama models")
    ap.add_argument("--hold", action="store_true", help="keep the Temporal UI running")
    a = ap.parse_args()
    sys.exit(asyncio.run(main(a.live, a.hold)))
