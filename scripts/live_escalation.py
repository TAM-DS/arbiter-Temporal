"""Live escalation study: the 40 eval subtasks through the real durable workflow.

Real qwen2.5-coder 7B and 14B through Ollama, a real Temporal dev server, no fault
injection. For each subtask: did 7B pass, did 14B fix what 7B broke, or did it go back to
the host? HIGH subtasks stay with the host under the default config, as in v1.

    python scripts/live_escalation.py                  # needs Ollama + both models
    python scripts/live_escalation.py --only t01,t07   # a subset

Writes results/live_escalation_<7b>_<14b>.json. Outputs that passed are saved so a person
can review them: passing static validation is not proof of correctness (see v1's run 2,
where a unit test with a wrong expected value passed).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import os
import shutil
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from temporalio.testing import WorkflowEnvironment  # noqa: E402

from arbiter.config import DEFAULT_TIERS, LOCAL, LOCAL_14B, Settings  # noqa: E402
from arbiter.durable.client import data_converter, start_route  # noqa: E402
from arbiter.durable.codec import EncryptionCodec  # noqa: E402
from arbiter.durable.worker import control_worker, tier_worker  # noqa: E402
from arbiter.durable.workflow import SEARCH_ATTRIBUTES  # noqa: E402
from arbiter.executor import OllamaExecutor  # noqa: E402
from arbiter.ledger import Ledger  # noqa: E402


def outcome(r) -> str:
    seq = [a.outcome for a in r.attempts]
    if r.decision == "host" and not seq:
        return "kept_with_host"
    if seq == ["passed"]:
        return "passed_7b"
    if seq and seq[-1] == "passed":
        return "fixed_by_14b" if seq[0] == "validation_failed" else "passed_14b_after_unavailable"
    if seq.count("validation_failed") == 2:
        return "failed_both"
    return "host_" + "_".join(seq)


async def main(only: set[str] | None) -> int:
    host = os.environ.get("ARBITER_OLLAMA_HOST", "http://localhost:11434")
    m7 = os.environ.get("ARBITER_MODEL", "qwen2.5-coder:7b")
    m14 = os.environ.get("ARBITER_MODEL_14B", "qwen2.5-coder:14b")
    rows = [json.loads(x) for x in (ROOT / "eval" / "subtasks.jsonl").open()]
    if only:
        rows = [r for r in rows if r["id"] in only]

    work = Path(tempfile.mkdtemp(prefix="arbiter-live-"))
    env = await WorkflowEnvironment.start_local(
        data_converter=data_converter(EncryptionCodec(os.urandom(32))),
        search_attributes=list(SEARCH_ATTRIBUTES),
        dev_server_existing_path=os.environ.get("ARBITER_TEMPORAL_BIN") or shutil.which("temporal"),
    )
    tiers = {q: dataclasses.replace(s, schedule_to_start_s=900) for q, s in DEFAULT_TIERS.items()}
    settings = Settings(tiers=tiers)
    ledger = Ledger(work / "ledger.jsonl")
    small = OllamaExecutor(m7, host, timeout=600)
    big = OllamaExecutor(m14, host, timeout=900)

    records = []
    async with contextlib.AsyncExitStack() as stack:
        for w in (
            control_worker(env.client, settings, ledger, None),
            tier_worker(env.client, LOCAL, small),
            tier_worker(env.client, LOCAL_14B, big),
        ):
            await stack.enter_async_context(w)
        for row in rows:
            start = time.monotonic()
            h = await start_route(
                env.client, row["task"], row["payload"], row["kind"], search_attributes=True
            )
            r = await h.result()
            secs = round(time.monotonic() - start, 2)
            rec = {
                "id": row["id"],
                "task": row["task"],
                "level": r.level,
                "outcome": outcome(r),
                "decision": r.decision,
                "tier": r.tier,
                "seconds": secs,
                "attempts": [dataclasses.asdict(a) for a in r.attempts],
                "output": r.output,
            }
            records.append(rec)
            steps = (
                " -> ".join(
                    f"{a.queue}:{a.outcome}"
                    + (f"({a.check})" if a.check and a.outcome != "passed" else "")
                    for a in r.attempts
                )
                or "-"
            )
            print(
                f"{row['id']}  {r.level:<6} {rec['outcome']:<16} {secs:>6.1f}s  {steps}", flush=True
            )
    await env.shutdown()

    counts = Counter(r["outcome"] for r in records)
    routed = [r for r in records if r["outcome"] != "kept_with_host"]
    failed_7b = [
        r for r in routed if r["attempts"] and r["attempts"][0]["outcome"] == "validation_failed"
    ]
    fixed = [r for r in failed_7b if r["outcome"] == "fixed_by_14b"]
    lat = sorted(r["seconds"] for r in routed)
    summary = {
        "models": {"7b": m7, "14b": m14},
        "subtasks": len(records),
        "routed_local": len(routed),
        "outcomes": dict(sorted(counts.items())),
        "failed_on_7b": len(failed_7b),
        "fixed_by_14b": len(fixed),
        "repair_rate": round(len(fixed) / len(failed_7b), 3) if failed_7b else None,
        "local_pass_rate": round(sum(r["decision"] == "local" for r in routed) / len(routed), 3)
        if routed
        else None,
        "median_seconds_routed": lat[len(lat) // 2] if lat else None,
        "median_seconds_fixed_by_14b": sorted(r["seconds"] for r in fixed)[len(fixed) // 2]
        if fixed
        else None,
        "ledger_verified": ledger.verify()[0],
    }
    name = f"live_escalation_{m7.replace(':', '_')}_{m14.split(':')[-1]}.json"
    if not only:
        (ROOT / "results" / name).write_text(
            json.dumps({"summary": summary, "records": records}, indent=2) + "\n"
        )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated subtask ids")
    a = ap.parse_args()
    sys.exit(asyncio.run(main(set(a.only.split(",")) if a.only else None)))
