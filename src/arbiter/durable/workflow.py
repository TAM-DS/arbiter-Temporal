"""``RouteSubtask``: v1's ``route_subtask`` as a durable Temporal workflow.

    assess ──▶ needs approval? ──yes──▶ wait for ``review`` signal (fail closed on timeout)
                    │                      approve / redact (re-assessed) / deny
                    no                                  │
                    ▼                                   ▼
           for queue in ladder:  generate on that queue's worker pool
               transport failure   → Temporal RetryPolicy, backoff, then next queue
               no worker polling   → schedule-to-start timeout, next queue
               ValidationFailed    → next queue, with the AST error in the prompt
               OutputSensitive     → stop: host
               OverBudget          → stop: host (a bigger model would be slower still)
           all failed ─▶ host
                    ▼
           record_receipt (idempotent, hash-chained)

The workflow holds no policy and does no I/O. Every decision it acts on was recorded by
an activity, so the history replays to the same result, and the history itself is an
ordered, timestamped record of who decided what.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import ActivityError, ApplicationError, TimeoutType
from temporalio.exceptions import TimeoutError as ActivityTimeout

with workflow.unsafe.imports_passed_through():
    from .models import (
        OUTPUT_SENSITIVE,
        OVER_BUDGET,
        REVIEW_ACTIONS,
        REVIEW_SIGNAL,
        STATUS_QUERY,
        VALIDATION_FAILED,
        WORKFLOW_NAME,
        AssessInput,
        Assessment,
        Attempt,
        GenerateInput,
        GenerateOutput,
        Receipt,
        ReceiptInput,
        Review,
        RouteRequest,
        RouteResult,
        Status,
    )

CONTROL_QUEUE = "arbiter-control"
TIER_CLASS = {
    "local-ollama": "local",
    "local-ollama-14b": "local",
    "enterprise-vpc": "enterprise",
    "frontier-approved": "frontier",
}
ADVISORY = (
    "Sensitive content detected. Do not forward this payload to any external service. "
    "Findings list rule names only."
)

SA_STATE = SearchAttributeKey.for_keyword("ArbiterState")
SA_LEVEL = SearchAttributeKey.for_keyword("ArbiterLevel")
SA_SENSITIVITY = SearchAttributeKey.for_keyword("ArbiterSensitivity")
SA_TEAM = SearchAttributeKey.for_keyword("ArbiterTeam")
SA_DECISION = SearchAttributeKey.for_keyword("ArbiterDecision")
SEARCH_ATTRIBUTES = (SA_STATE, SA_LEVEL, SA_SENSITIVITY, SA_TEAM, SA_DECISION)

# Transport failures: retry with backoff on the same tier before moving down the ladder.
TRANSPORT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=3,
    non_retryable_error_types=[VALIDATION_FAILED, OUTPUT_SENSITIVE, OVER_BUDGET],
)
CONTROL_RETRY = RetryPolicy(maximum_attempts=5)
# Non-retryable tier failures and the attempt outcome each one records.
_STOP_OR_ESCALATE = {
    VALIDATION_FAILED: "validation_failed",  # escalate, with the error in the next prompt
    OUTPUT_SENSITIVE: "output_sensitive",  # stop: host
    OVER_BUDGET: "over_budget",  # stop: host; a bigger model would be slower still
}


@workflow.defn(name=WORKFLOW_NAME)
class RouteSubtaskWorkflow:
    def __init__(self) -> None:
        self._req: RouteRequest | None = None
        self._state = "assessing"
        self._assessment: Assessment | None = None
        self._attempts: list[Attempt] = []
        self._review: Review | None = None
        self._rejected: list[str] = []

    # ---------------------------------------------------------------- signal & query

    @workflow.signal(name=REVIEW_SIGNAL)
    def review(self, r: Review) -> None:
        problem = self._review_problem(r)
        if problem:
            self._rejected.append(f"{r.reviewer or '?'} {r.action}: {problem}")
            workflow.logger.warning("review rejected: %s", problem)
            return
        self._review = r

    def _review_problem(self, r: Review) -> str | None:
        a, req = self._assessment, self._req
        if self._state != "awaiting_approval" or a is None or req is None:
            return "this workflow is not waiting for approval"
        if self._review is not None:
            return "a review was already accepted"
        if r.action not in REVIEW_ACTIONS:
            return f"action must be one of {REVIEW_ACTIONS}"
        if not r.reviewer.strip():
            return "reviewer must be named"
        if r.reviewer == req.requested_by:
            return "the requester cannot review their own request"
        if a.reviewers and r.reviewer not in a.reviewers:
            return f"{r.reviewer} is not an approved reviewer"
        if r.action == "approve" and not a.approve_as_is_allowed:
            return "payload contains secrets: redact or deny, approve-as-is is not allowed"
        if r.action == "redact" and not (r.redacted_payload or "").strip():
            return "redact needs the redacted payload"
        return None

    @workflow.query(name=STATUS_QUERY)
    def status(self) -> Status:
        a = self._assessment
        return Status(
            state=self._state,
            level=a.level if a else None,
            sensitivity=a.sensitivity if a else None,
            finding_rules=a.finding_rules if a else [],
            ladder=a.ladder if a else [],
            approval_reason=a.approval_reason if a else None,
            approve_as_is_allowed=a.approve_as_is_allowed if a else True,
            requested_by=self._req.requested_by if self._req else None,
            attempts=list(self._attempts),
            rejected_reviews=list(self._rejected),
            review=self._review_meta(),
        )

    # ---------------------------------------------------------------------- run

    @workflow.run
    async def run(self, req: RouteRequest) -> RouteResult:
        self._req = req
        a = await workflow.execute_activity(
            "assess",
            AssessInput(req.task, req.payload, req.kind),
            result_type=Assessment,
            task_queue=CONTROL_QUEUE,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=CONTROL_RETRY,
        )
        self._assessment = a
        self._upsert(
            SA_LEVEL.value_set(a.level),
            SA_SENSITIVITY.value_set(a.sensitivity),
            SA_TEAM.value_set(req.team),
        )

        payload = req.payload
        approval: str | None = None
        wait_s: float | None = None
        ladder = list(a.ladder)
        reason = ""

        if a.needs_approval:
            approval = "requested"
            self._set_state("awaiting_approval")
            started = workflow.now()
            try:
                await workflow.wait_condition(
                    lambda: self._review is not None,
                    timeout=timedelta(seconds=a.approval_timeout_s),
                )
            except TimeoutError:
                approval = "timed_out"
            wait_s = round((workflow.now() - started).total_seconds(), 3)

            r = self._review
            if r is None:
                ladder, reason = [], "approval timed out: failing closed, keep with the host"
            elif r.action == "deny":
                ladder, reason = [], f"denied by {r.reviewer}: keep with the host"
            elif r.action == "redact":
                again = await workflow.execute_activity(
                    "assess",
                    AssessInput(req.task, r.redacted_payload or "", req.kind),
                    result_type=Assessment,
                    task_queue=CONTROL_QUEUE,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=CONTROL_RETRY,
                )
                if again.sensitivity != "open":
                    rules = ", ".join(again.finding_rules)
                    ladder, reason = [], f"redacted payload still contains {rules}: keep with host"
                else:
                    payload = r.redacted_payload or ""
                    ladder = list(again.ladder)

        self._set_state("running")
        out: GenerateOutput | None = None
        if ladder and not reason:
            out, reason = await self._climb(ladder, req, payload, a)
        elif not reason:
            reason = "; ".join(a.plan_reasons)

        decision = TIER_CLASS[out.queue] if out else "host"
        self._set_state("done")
        self._upsert(SA_DECISION.value_set(decision))

        info = workflow.info()
        receipt = await workflow.execute_activity(
            "record_receipt",
            ReceiptInput(
                idempotency_key=f"{info.workflow_id}/{info.run_id}",
                workflow_id=info.workflow_id,
                run_id=info.run_id,
                team=req.team,
                requested_by=req.requested_by,
                decision=decision,
                tier=out.queue if out else None,
                model=out.model if out else None,
                reason=reason,
                assessment=a,
                attempts=self._attempts,
                review=self._review_meta(),
                approval=approval,
                approval_wait_s=wait_s,
                validation=out.validation if out else None,
                input_tokens=out.input_tokens if out else 0,
                output_tokens=out.output_tokens if out else 0,
                final_payload_sha256=hashlib.sha256(f"{req.task}\n{payload}".encode()).hexdigest(),
            ),
            result_type=Receipt,
            task_queue=CONTROL_QUEUE,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=CONTROL_RETRY,
        )
        return RouteResult(
            decision=decision,
            reason=reason,
            workflow_id=info.workflow_id,
            output=out.output if out else None,
            tier=out.queue if out else None,
            model=out.model if out else None,
            level=a.level,
            sensitivity=a.sensitivity,
            finding_rules=a.finding_rules,
            attempts=self._attempts,
            review=self._review_meta(),
            validation=out.validation if out else None,
            input_tokens=out.input_tokens if out else 0,
            output_tokens=out.output_tokens if out else 0,
            handoff_tokens=a.handoff_tokens,
            receipt={
                "seq": receipt.seq,
                "hash": receipt.hash,
                "est_frontier_cost": receipt.est_frontier_cost,
                "est_net_frontier_cost": receipt.est_net_frontier_cost,
            },
            advisory=ADVISORY if a.sensitivity == "restricted" else None,
        )

    # ------------------------------------------------------------------ helpers

    async def _climb(
        self, ladder: list[str], req: RouteRequest, payload: str, a: Assessment
    ) -> tuple[GenerateOutput | None, str]:
        hint: str | None = None
        for queue in ladder:
            t = a.tier_timeouts[queue]
            try:
                out = await workflow.execute_activity(
                    "generate",
                    GenerateInput(req.task, payload, a.effective_kind, hint),
                    result_type=GenerateOutput,
                    task_queue=queue,
                    schedule_to_start_timeout=timedelta(seconds=t["schedule_to_start"]),
                    start_to_close_timeout=timedelta(seconds=t["start_to_close"]),
                    heartbeat_timeout=timedelta(seconds=t["heartbeat"]),
                    retry_policy=TRANSPORT_RETRY,
                )
            except ActivityError as err:
                cause = err.cause
                if isinstance(cause, ApplicationError) and cause.type in _STOP_OR_ESCALATE:
                    d = cause.details[0] if cause.details else {}
                    outcome = _STOP_OR_ESCALATE[cause.type]
                    self._attempts.append(
                        Attempt(
                            queue=queue,
                            outcome=outcome,
                            model=d.get("model"),
                            check=d.get("check"),
                            detail=d.get("detail"),
                            repaired=hint is not None,
                        )
                    )
                    if outcome == "output_sensitive":
                        return None, f"{queue} output contains sensitive content: keep with host"
                    if outcome == "over_budget":
                        return None, (
                            f"{queue} was still generating when its time budget ran out: "
                            "too large for the local tiers, keep with host"
                        )
                    hint = f"{d.get('check')}: {d.get('detail')}"
                    continue
                no_worker = (
                    isinstance(cause, ActivityTimeout)
                    and cause.type == TimeoutType.SCHEDULE_TO_START
                )
                self._attempts.append(
                    Attempt(
                        queue=queue,
                        outcome="no_worker" if no_worker else "unavailable",
                        model=a.tier_models.get(queue),
                        detail=str(cause or err),
                    )
                )
                continue
            self._attempts.append(
                Attempt(
                    queue=queue,
                    outcome="passed",
                    model=out.model,
                    check=str(out.validation.get("check")),
                    repaired=hint is not None,
                )
            )
            how = " after repair" if hint else ""
            check = out.validation["check"]
            return out, f"{a.level} complexity, {queue} output passed {check}{how}"

        tried = ", ".join(f"{x.queue} ({x.outcome})" for x in self._attempts)
        return None, f"escalated to host: every tier failed [{tried}]"

    def _review_meta(self) -> dict | None:
        r = self._review
        if r is None:
            return None
        return {
            "action": r.action,
            "reviewer": r.reviewer,
            "reason": r.reason,
            "redacted": r.action == "redact",
        }

    def _set_state(self, state: str) -> None:
        self._state = state
        self._upsert(SA_STATE.value_set(state))

    def _upsert(self, *updates) -> None:
        if self._req is not None and self._req.search_attributes:
            workflow.upsert_search_attributes(list(updates))


__all__ = ["RouteSubtaskWorkflow", "SEARCH_ATTRIBUTES"]
