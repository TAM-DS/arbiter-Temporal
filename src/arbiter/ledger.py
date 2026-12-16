"""Hash-chained, append-only receipt log.

Each line carries the hash of the line before it, so editing, deleting or reordering
any entry breaks verification. Receipts hold metadata only: the payload is stored as a
SHA-256 digest, and gate findings keep their rule names, never the matched text.

v2 adds two things the durable control plane needs:

* **A file lock.** Several activity threads (and processes) may append at once. The
  lock makes read-last-hash-then-append atomic, so the chain cannot fork.
* **Idempotency keys.** Temporal retries an activity whose completion was lost, even if
  its side effect happened. ``append(..., idempotency_key=...)`` returns the receipt
  already written for that key instead of writing a second one. The workflow uses
  ``workflow_id/run_id``, so every workflow run has exactly one receipt.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GENESIS = "0" * 64
DELEGATED = ("local", "enterprise", "frontier")
_THREAD_LOCK = threading.Lock()


def default_path() -> Path:
    return Path(os.environ.get("ARBITER_LEDGER", Path.home() / ".arbiter" / "ledger.jsonl"))


def _digest(entry: dict[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Ledger:
    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path) if path else default_path()

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.path.open() as f:
            return [json.loads(line) for line in f if line.strip()]

    def append(self, event: dict[str, Any], idempotency_key: str | None = None) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _THREAD_LOCK, self.path.open("a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                existing = [json.loads(line) for line in f if line.strip()]
                if idempotency_key is not None:
                    for e in existing:
                        if e.get("idempotency_key") == idempotency_key:
                            return e
                prev = existing[-1]["hash"] if existing else GENESIS
                entry = {
                    "seq": len(existing) + 1,
                    "ts": datetime.now(UTC).isoformat(timespec="seconds"),
                    "prev_hash": prev,
                    **event,
                }
                if idempotency_key is not None:
                    entry["idempotency_key"] = idempotency_key
                entry["hash"] = _digest(entry)
                f.seek(0, os.SEEK_END)
                f.write(json.dumps(entry, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
                return entry
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def verify(self) -> tuple[bool, str]:
        prev = GENESIS
        for i, entry in enumerate(self.entries(), start=1):
            if entry.get("seq") != i:
                return False, f"entry {i}: sequence is {entry.get('seq')}"
            if entry.get("prev_hash") != prev:
                return False, f"entry {i}: chain broken"
            if _digest(entry) != entry.get("hash"):
                return False, f"entry {i}: contents changed after it was written"
            prev = entry["hash"]
        return True, "ok"

    def summary(self) -> dict[str, Any]:
        entries = self.entries()
        ok, detail = self.verify()
        local = [e for e in entries if e.get("decision") == "local"]
        delegated = [e for e in entries if e.get("decision") in DELEGATED]
        priced = [
            e["est_frontier_cost"] for e in delegated if e.get("est_frontier_cost") is not None
        ]
        reviews = [e["review"]["action"] for e in entries if isinstance(e.get("review"), dict)]
        frontier = [e for e in entries if e.get("decision") == "frontier"]
        net = [
            e["est_net_frontier_cost"]
            for e in entries
            if e.get("est_net_frontier_cost") is not None
        ]
        return {
            "receipts": len(entries),
            "routed_local": len(local),
            "routed_enterprise": sum(1 for e in entries if e.get("decision") == "enterprise"),
            "routed_frontier": len(frontier),
            "kept_with_host": len(entries) - len(delegated),
            "escalated_after_validation_failure": sum(
                1
                for e in entries
                if any(a.get("outcome") == "validation_failed" for a in e.get("attempts", []))
            ),
            "approvals": {a: reviews.count(a) for a in ("approve", "redact", "deny")}
            | {"timed_out": sum(1 for e in entries if e.get("approval") == "timed_out")},
            "restricted_payloads": sum(1 for e in entries if e.get("sensitivity") == "restricted"),
            "local_tokens": sum(
                e.get("input_tokens", 0) + e.get("output_tokens", 0) for e in local
            ),
            "est_frontier_cost_avoided": round(sum(priced), 4) if priced else None,
            "handoff_tokens": sum(e.get("handoff_tokens", 0) for e in entries),
            "net_output_tokens_avoided": sum(e.get("output_tokens", 0) for e in delegated)
            - sum(e.get("handoff_tokens", 0) for e in entries),
            "est_net_frontier_cost_avoided": round(sum(net), 4) if net else None,
            # Only the frontier tier can bill anyone, and only if you configure it.
            "actual_api_spend": 0.0 if not frontier else None,
            "ledger_verified": ok,
            "ledger_detail": detail,
        }
