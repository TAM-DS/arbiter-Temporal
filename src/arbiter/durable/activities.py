"""Activities: the only place Arbiter touches models, files or the clock.

Control-plane activities run on ``arbiter-control``:
  * ``assess``: gate, classify and plan. Recorded in history, so the workflow replays
    the decision that was made, even after the rules change.
  * ``record_receipt``: append to the hash-chained ledger, idempotently.

Tier activities run on a tier's own queue, one worker pool per tier:
  * ``generate``: build the prompt, run the model, validate statically, scan the output
    with the gate. Raises:
      - ``ExecutorUnavailable`` (retryable): the model could not be reached. Temporal's
        RetryPolicy handles it with backoff.
      - ``ApplicationError(type=ValidationFailed, non_retryable)``: the model answered
        badly. Same prompt, same model, temperature 0: retrying would fail the same way,
        so the *workflow* escalates instead, with the error appended to the prompt.
      - ``ApplicationError(type=OutputSensitive, non_retryable)``: the output repeats a
        secret or personal data. Never retried, never escalated: back to the host.
      - ``ApplicationError(type=GenerationOverBudget, non_retryable)``: the model was still
        generating when the activity's time budget (its start-to-close timeout less a
        margin) ran out. Found in live run 2: letting Temporal time the activity out
        instead made the RetryPolicy re-run a 7-minute generation three times.
"""

from __future__ import annotations

from dataclasses import asdict

from temporalio import activity
from temporalio.exceptions import ApplicationError

from .. import gate
from ..classify import classify
from ..config import TIER_QUEUES, Settings, TierSpec
from ..executor import Executor, GenerationOverBudget, OllamaExecutor, OpenAICompatExecutor
from ..ledger import Ledger, sha256_text
from ..policy import plan_route
from ..router import build_prompt
from ..savings import Rates, estimate_tokens, frontier_cost, handoff_tokens, net_frontier_cost
from ..validate import validate
from .models import (
    OUTPUT_SENSITIVE,
    OVER_BUDGET,
    VALIDATION_FAILED,
    AssessInput,
    Assessment,
    GenerateInput,
    GenerateOutput,
    Receipt,
    ReceiptInput,
)

_REFACTOR = (
    "Refactor the code below as the task describes. Keep every top-level function and "
    "class, with the same parameters. Import only modules that exist. Return the full "
    "code in one ```python block."
)


def make_prompt(inp: GenerateInput) -> str:
    if inp.kind == "refactor":
        prompt = "\n\n".join(
            [_REFACTOR, f"Task: {inp.task}"] + ([f"Input:\n{inp.payload}"] if inp.payload else [])
        )
    else:
        prompt = build_prompt(inp.task, inp.payload, inp.kind)
    if inp.repair_hint:
        prompt += (
            "\n\nA previous attempt at this task was rejected by static validation:\n"
            f"{inp.repair_hint}\nFix that problem. Return only the corrected result."
        )
    return prompt


def assess_payload(task: str, payload: str, kind: str | None, settings: Settings) -> Assessment:
    findings = gate.scan(f"{task}\n{payload}")
    cls = classify(task, payload, kind)
    plan = plan_route(cls, {f.category for f in findings}, settings.enabled_queues())
    return Assessment(
        level=cls.level,
        complexity_reasons=cls.reasons,
        kind=kind,
        effective_kind=cls.effective_kind,
        payload_tokens=cls.payload_tokens,
        sensitivity=gate.sensitivity(findings),
        categories=sorted({f.category for f in findings}),
        finding_rules=sorted({f.rule for f in findings}),
        findings=[f.to_dict() for f in findings],
        ladder=plan.ladder,
        needs_approval=plan.needs_approval,
        approval_reason=plan.approval_reason,
        approve_as_is_allowed=plan.approve_as_is_allowed,
        plan_reasons=plan.reasons,
        policy_version=plan.policy_version,
        gate_engine=gate.engine(),
        payload_sha256=sha256_text(f"{task}\n{payload}"),
        handoff_tokens=handoff_tokens(task, payload),
        reviewers=list(settings.approval.reviewers),
        approval_timeout_s=settings.approval.timeout_s,
        tier_timeouts={
            q: {
                "start_to_close": settings.tiers[q].start_to_close_s,
                "schedule_to_start": settings.tiers[q].schedule_to_start_s,
                "heartbeat": settings.tiers[q].heartbeat_s,
            }
            for q in TIER_QUEUES
        },
        tier_models={q: settings.tiers[q].model for q in TIER_QUEUES},
    )


class ControlActivities:
    def __init__(self, settings: Settings, ledger: Ledger, rates: Rates | None):
        self.settings = settings
        self.ledger = ledger
        self.rates = rates

    @activity.defn(name="assess")
    def assess(self, inp: AssessInput) -> Assessment:
        return assess_payload(inp.task, inp.payload, inp.kind, self.settings)

    @activity.defn(name="record_receipt")
    def record_receipt(self, r: ReceiptInput) -> Receipt:
        a = r.assessment
        delegated = r.decision != "host"
        est = frontier_cost(r.input_tokens, r.output_tokens, self.rates) if delegated else None
        net = net_frontier_cost(r.output_tokens if delegated else 0, a.handoff_tokens, self.rates)
        entry = self.ledger.append(
            {
                "workflow_id": r.workflow_id,
                "run_id": r.run_id,
                "team": r.team,
                "requested_by": r.requested_by,
                "decision": r.decision,
                "tier": r.tier,
                "model": r.model,
                "level": a.level,
                "kind": a.kind,
                "validated_as": a.effective_kind,
                "sensitivity": a.sensitivity,
                "finding_rules": a.finding_rules,
                "policy_version": a.policy_version,
                "gate_engine": a.gate_engine,
                "ladder": a.ladder,
                "attempts": [asdict(x) for x in r.attempts],
                "approval": r.approval,
                "approval_wait_s": r.approval_wait_s,
                "review": r.review,
                "validation": r.validation,
                "payload_sha256": a.payload_sha256,
                "final_payload_sha256": r.final_payload_sha256,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "handoff_tokens": a.handoff_tokens,
                "est_frontier_cost": est,
                "est_net_frontier_cost": net,
                "actual_api_spend": None if r.decision == "frontier" else 0.0,
                "reason": r.reason,
            },
            idempotency_key=r.idempotency_key,
        )
        return Receipt(
            seq=entry["seq"],
            hash=entry["hash"],
            est_frontier_cost=entry.get("est_frontier_cost"),
            est_net_frontier_cost=entry.get("est_net_frontier_cost"),
        )


def build_executor(spec: TierSpec) -> Executor:
    if not spec.endpoint:
        raise ValueError(f"tier {spec.queue} has no endpoint configured")
    if spec.driver == "ollama":
        return OllamaExecutor(
            model=spec.model,
            host=spec.endpoint,
            timeout=spec.start_to_close_s,
            network=spec.network,
            allowed_hosts=spec.allowed_hosts,
        )
    if spec.driver == "openai":
        return OpenAICompatExecutor(
            model=spec.model,
            endpoint=spec.endpoint,
            network=spec.network,
            allowed_hosts=spec.allowed_hosts,
            timeout=spec.start_to_close_s,
            api_key_env=spec.api_key_env,
        )
    raise ValueError(f"unknown driver {spec.driver!r}")


class TierActivities:
    """One instance per tier worker. The activity name is the same on every queue:
    the task queue, not the function, decides which pool runs it."""

    def __init__(self, queue: str, executor: Executor):
        self.queue = queue
        self.executor = executor

    @activity.defn(name="generate")
    def generate(self, inp: GenerateInput) -> GenerateOutput:
        prompt = make_prompt(inp)

        def beat(chunks: int) -> None:
            activity.heartbeat(chunks)

        # Stop generating before Temporal's start-to-close timeout fires: a timeout is
        # retried by the RetryPolicy, an over-budget generation must not be.
        timeout = activity.info().start_to_close_timeout
        budget = max(timeout.total_seconds() - 15, 5) if timeout else None
        try:
            gen = self.executor.generate(prompt, on_progress=beat, budget_s=budget)
        except GenerationOverBudget as exc:
            raise ApplicationError(
                str(exc),
                {"check": "time_budget", "detail": str(exc), "model": self.executor.model},
                type=OVER_BUDGET,
                non_retryable=True,
            ) from exc
        check = validate(inp.kind, gen.text, inp.payload)
        if not check.ok:
            raise ApplicationError(
                f"{check.check}: {check.detail}",
                {"check": check.check, "detail": check.detail, "model": gen.model},
                type=VALIDATION_FAILED,
                non_retryable=True,
            )
        leaked = gate.scan(check.output)
        if leaked:
            rules = sorted({f.rule for f in leaked})
            raise ApplicationError(
                f"output contains sensitive content ({', '.join(rules)})",
                {"check": "output_gate", "detail": ", ".join(rules), "model": gen.model},
                type=OUTPUT_SENSITIVE,
                non_retryable=True,
            )
        return GenerateOutput(
            output=check.output,
            model=gen.model,
            queue=self.queue,
            input_tokens=estimate_tokens(prompt),
            output_tokens=gen.output_tokens or estimate_tokens(gen.text),
            seconds=gen.seconds,
            validation=check.to_dict(),
        )
