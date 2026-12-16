"""Score Arbiter's router offline against a hand-labeled set of subtasks.

Measures two things, with no model and no network:
  1. Complexity: Arbiter's rules vs a size-only baseline, against the expected level.
  2. Policy gate: does it flag the payloads that hold secrets or personal data, and
     only those?

  3. Routing (v2): which task queue each subtask would be planned onto, and how many
     would stop for human approval, under two configs: the shipped defaults (loopback
     tiers only) and an enterprise config with ``enterprise-vpc`` and
     ``frontier-approved`` enabled.

Local-model output quality is NOT measured here. See scripts/live_eval.py.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from arbiter import gate  # noqa: E402
from arbiter.classify import classify, length_only_baseline  # noqa: E402
from arbiter.config import TIER_QUEUES  # noqa: E402
from arbiter.policy import plan_route  # noqa: E402

CONFIGS = {
    "default": ["local-ollama", "local-ollama-14b"],
    "enterprise": list(TIER_QUEUES),
}


def routing(rows: list[dict]) -> dict:
    out = {}
    for name, enabled in CONFIGS.items():
        first = Counter()
        approvals = 0
        restricted_off_machine_without_approval = 0
        for r in rows:
            cls = classify(r["task"], r["payload"], r["kind"])
            cats = {f.category for f in gate.scan(f"{r['task']}\n{r['payload']}")}
            plan = plan_route(cls, cats, enabled)
            first[plan.ladder[0] if plan.ladder else "host"] += 1
            approvals += plan.needs_approval
            off = set(plan.ladder) - {"local-ollama", "local-ollama-14b"}
            if cats and off and not plan.needs_approval:
                restricted_off_machine_without_approval += 1
        out[name] = {
            "first_queue": dict(sorted(first.items())),
            "would_need_approval": approvals,
            "restricted_off_machine_without_approval": restricted_off_machine_without_approval,
        }
    return out


LEVELS = ["LOW", "MEDIUM", "HIGH"]


def main() -> int:
    rows = [json.loads(line) for line in (ROOT / "eval" / "subtasks.jsonl").open()]
    arb_ok = base_ok = 0
    under = Counter()  # predicted lower than expected: risky, sends hard work to a 7B model
    confusion = Counter()
    misses = []
    tp = fp = fn = tn = 0

    for r in rows:
        pred = classify(r["task"], r["payload"], r["kind"]).level
        base = length_only_baseline(r["task"], r["payload"])
        exp = r["expected_level"]
        confusion[(exp, pred)] += 1
        arb_ok += pred == exp
        base_ok += base == exp
        if LEVELS.index(pred) < LEVELS.index(exp):
            under["arbiter"] += 1
        if LEVELS.index(base) < LEVELS.index(exp):
            under["baseline"] += 1
        if pred != exp:
            misses.append({"id": r["id"], "task": r["task"], "expected": exp, "got": pred})

        flagged = bool(gate.scan(f"{r['task']}\n{r['payload']}"))
        if flagged and r["expect_restricted"]:
            tp += 1
        elif flagged:
            fp += 1
            misses.append({"id": r["id"], "task": r["task"], "gate": "false positive"})
        elif r["expect_restricted"]:
            fn += 1
            misses.append({"id": r["id"], "task": r["task"], "gate": "missed"})
        else:
            tn += 1

    n = len(rows)
    result = {
        "subtasks": n,
        "complexity": {
            "arbiter_accuracy": round(arb_ok / n, 3),
            "baseline_accuracy": round(base_ok / n, 3),
            "arbiter_under_routed": under["arbiter"],
            "baseline_under_routed": under["baseline"],
            "confusion": {f"{e}->{p}": c for (e, p), c in sorted(confusion.items())},
        },
        "gate": {
            "true_positives": tp,
            "false_positives": fp,
            "missed": fn,
            "true_negatives": tn,
            "recall": round(tp / (tp + fn), 3) if tp + fn else None,
            "precision": round(tp / (tp + fp), 3) if tp + fp else None,
        },
        "routing": routing(rows),
        "misses": misses,
    }
    out = ROOT / "results" / "eval.json"
    out.write_text(json.dumps(result, indent=2) + "\n")
    c, g = result["complexity"], result["gate"]
    print(f"Subtasks: {n}")
    print(
        f"Complexity accuracy: Arbiter {c['arbiter_accuracy']:.0%} vs size-only baseline "
        f"{c['baseline_accuracy']:.0%}"
    )
    print(
        f"Under-routed (hard work sent too low): Arbiter {c['arbiter_under_routed']}, "
        f"baseline {c['baseline_under_routed']}"
    )
    print(
        f"Gate: recall {g['recall']}, precision {g['precision']}, missed {g['missed']}, "
        f"false positives {g['false_positives']}"
    )
    for name, rt in result["routing"].items():
        print(
            f"Routing ({name}): first queue {rt['first_queue']}, "
            f"approval stops {rt['would_need_approval']}, restricted payloads planned off "
            f"machine without approval {rt['restricted_off_machine_without_approval']}"
        )
    for m in misses:
        print("  miss:", m)
    return 0


if __name__ == "__main__":
    sys.exit(main())
