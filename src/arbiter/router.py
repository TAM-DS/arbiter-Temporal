"""The routing decision: gate, classify, try local, validate, write a receipt.

Arbiter has two outcomes. ``local``: a free local model did the work and it passed
validation. ``host``: the host agent should do it itself. Arbiter never calls a paid
API, so the worst case of any decision is that the host does the work it would have
done anyway.
"""

from __future__ import annotations

from typing import Any

from . import gate
from .classify import HIGH, classify
from .executor import Executor, ExecutorUnavailable
from .ledger import Ledger, sha256_text
from .savings import Rates, estimate_tokens, frontier_cost, handoff_tokens, net_frontier_cost
from .validate import CODE_KINDS, validate

_INSTRUCTIONS = {
    "unit_tests": "Write pytest unit tests for the code below. Import the code under test; "
    "do not copy it into the test file. Return one ```python block.",
    "docstring": "Add clear docstrings to the code below. Return the full code in one "
    "```python block.",
    "type_hints": "Add type hints to the code below. Return the full code in one ```python block.",
    "rename": "Apply the rename described in the task. Return the full code in one "
    "```python block.",
    "format": "Reformat the code below to PEP 8. Return the full code in one ```python block.",
    "boilerplate": "Write the boilerplate described in the task. Return one ```python block.",
    "comments": "Add comments to the code below without changing it. Return the full code in "
    "one ```python block.",
}


def build_prompt(task: str, payload: str, kind: str | None) -> str:
    lead = _INSTRUCTIONS.get(kind or "", "Complete the task below. Be concise.")
    parts = [lead, f"Task: {task}"]
    if payload:
        parts.append(f"Input:\n{payload}")
    return "\n\n".join(parts)


def route(
    task: str,
    payload: str = "",
    kind: str | None = None,
    *,
    executor: Executor | None,
    ledger: Ledger | None,
    rates: Rates | None = None,
) -> dict[str, Any]:
    findings = gate.scan(f"{task}\n{payload}")
    sens = gate.sensitivity(findings)
    cls = classify(task, payload, kind)
    vkind = cls.effective_kind
    prompt = build_prompt(task, payload, vkind)
    input_tokens = estimate_tokens(prompt)
    handoff = handoff_tokens(task, payload)

    result: dict[str, Any] = {
        "decision": "host",
        "complexity": cls.to_dict(),
        "sensitivity": sens,
        "findings": [f.to_dict() for f in findings],
        "output": None,
        "validation": None,
        "model": None,
        "input_tokens": input_tokens,
        "output_tokens": 0,
        "est_frontier_cost": None,
        "handoff_tokens": handoff,
        "est_net_frontier_cost": net_frontier_cost(0, handoff, rates),
        "actual_api_spend": 0.0,
    }
    if sens == "restricted":
        result["advisory"] = (
            "Sensitive content detected. Do not forward this payload to any external "
            "service. Findings list rule names only."
        )

    if cls.level == HIGH:
        result["reason"] = "HIGH complexity: keep with the host agent"
    elif executor is None:
        result["reason"] = "no local executor configured"
    else:
        try:
            gen = executor.generate(prompt)
        except ExecutorUnavailable as exc:
            result["reason"] = str(exc)
        else:
            check = validate(vkind, gen.text, payload)
            out_tokens = gen.output_tokens or estimate_tokens(gen.text)
            out_findings = gate.scan(check.output)
            result.update(
                model=gen.model,
                validation=check.to_dict(),
                output_tokens=out_tokens,
                local_seconds=gen.seconds,
                output_findings=[f.to_dict() for f in out_findings],
            )
            if check.ok and out_findings:
                rules = ", ".join(sorted({f.rule for f in out_findings}))
                result["reason"] = f"local output contains sensitive content ({rules})"
            elif check.ok:
                result.update(
                    decision="local",
                    output=check.output,
                    reason=f"{cls.level} complexity, local output passed {check.check}",
                    est_frontier_cost=frontier_cost(input_tokens, out_tokens, rates),
                    est_net_frontier_cost=net_frontier_cost(out_tokens, handoff, rates),
                )
            else:
                result["reason"] = f"local output failed {check.check}: {check.detail}"

    if ledger is not None:
        receipt = ledger.append(
            {
                "decision": result["decision"],
                "level": cls.level,
                "kind": kind,
                "sensitivity": sens,
                "finding_rules": sorted({f.rule for f in findings}),
                "output_finding_rules": sorted(
                    {f["rule"] for f in result.get("output_findings", [])}
                ),
                "validated_as": vkind,
                "payload_sha256": sha256_text(f"{task}\n{payload}"),
                "model": result["model"],
                "validation": result["validation"],
                "input_tokens": input_tokens,
                "output_tokens": result["output_tokens"],
                "est_frontier_cost": result["est_frontier_cost"],
                "handoff_tokens": handoff,
                "est_net_frontier_cost": result["est_net_frontier_cost"],
                "reason": result.get("reason"),
            }
        )
        result["receipt"] = {"seq": receipt["seq"], "hash": receipt["hash"]}
    return result


__all__ = ["route", "build_prompt", "CODE_KINDS"]
