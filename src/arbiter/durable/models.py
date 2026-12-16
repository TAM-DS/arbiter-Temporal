"""Workflow and activity inputs and outputs.

Plain dataclasses with no imports from the rest of Arbiter, so the workflow sandbox can
load them without pulling in the gate, the executors or the network.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

WORKFLOW_NAME = "RouteSubtask"
REVIEW_SIGNAL = "review"
STATUS_QUERY = "status"

# ApplicationError types raised by tier activities. All are non-retryable: retrying
# the same prompt on the same model at temperature 0 would fail the same way.
VALIDATION_FAILED = "ValidationFailed"
OUTPUT_SENSITIVE = "OutputSensitive"
OVER_BUDGET = "GenerationOverBudget"

REVIEW_ACTIONS = ("approve", "redact", "deny")


@dataclass
class RouteRequest:
    task: str
    payload: str = ""
    kind: str | None = None
    requested_by: str = "host-agent"
    team: str = "default"
    # Set by the starter after checking the namespace has Arbiter's search attributes.
    search_attributes: bool = False


@dataclass
class AssessInput:
    task: str
    payload: str
    kind: str | None


@dataclass
class Assessment:
    level: str
    complexity_reasons: list[str]
    kind: str | None
    effective_kind: str | None
    payload_tokens: int
    sensitivity: str
    categories: list[str]
    finding_rules: list[str]
    findings: list[dict[str, Any]]
    ladder: list[str]
    needs_approval: bool
    approval_reason: str | None
    approve_as_is_allowed: bool
    plan_reasons: list[str]
    policy_version: str
    gate_engine: str
    payload_sha256: str
    handoff_tokens: int
    # Recorded here, not read inside the workflow, so replay stays deterministic.
    reviewers: list[str]
    approval_timeout_s: int
    tier_timeouts: dict[str, dict[str, int]]
    tier_models: dict[str, str]


@dataclass
class GenerateInput:
    task: str
    payload: str
    kind: str | None
    repair_hint: str | None = None


@dataclass
class GenerateOutput:
    output: str
    model: str
    queue: str
    input_tokens: int
    output_tokens: int
    seconds: float
    validation: dict[str, Any]


@dataclass
class Review:
    action: str  # one of REVIEW_ACTIONS
    reviewer: str
    reason: str = ""
    redacted_payload: str | None = None


@dataclass
class Attempt:
    queue: str
    # passed | validation_failed | output_sensitive | over_budget | unavailable | no_worker
    outcome: str
    model: str | None = None
    check: str | None = None
    detail: str | None = None
    repaired: bool = False


@dataclass
class ReceiptInput:
    idempotency_key: str
    workflow_id: str
    run_id: str
    team: str
    requested_by: str
    decision: str
    tier: str | None
    model: str | None
    reason: str
    assessment: Assessment
    attempts: list[Attempt]
    review: dict[str, Any] | None
    approval: str | None  # None | requested | timed_out
    approval_wait_s: float | None
    validation: dict[str, Any] | None
    input_tokens: int
    output_tokens: int
    final_payload_sha256: str


@dataclass
class Receipt:
    seq: int
    hash: str
    est_frontier_cost: float | None
    est_net_frontier_cost: float | None


@dataclass
class RouteResult:
    decision: str  # local | enterprise | frontier | host
    reason: str
    workflow_id: str
    output: str | None = None
    tier: str | None = None
    model: str | None = None
    level: str | None = None
    sensitivity: str | None = None
    finding_rules: list[str] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)
    review: dict[str, Any] | None = None
    validation: dict[str, Any] | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    handoff_tokens: int = 0
    receipt: dict[str, Any] | None = None
    advisory: str | None = None


@dataclass
class Status:
    state: str  # assessing | awaiting_approval | running | done
    level: str | None = None
    sensitivity: str | None = None
    finding_rules: list[str] = field(default_factory=list)
    ladder: list[str] = field(default_factory=list)
    approval_reason: str | None = None
    approve_as_is_allowed: bool = True
    requested_by: str | None = None
    attempts: list[Attempt] = field(default_factory=list)
    rejected_reviews: list[str] = field(default_factory=list)
    review: dict[str, Any] | None = None
