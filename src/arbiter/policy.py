"""Which task queue a subtask goes to, and whether a person must approve it first.

Pure function, explainable reasons, no I/O. The durable workflow does not call this
directly: the ``assess`` activity does, and the workflow reads the recorded result. That
way a policy change applies to new workflows and never breaks the replay of ones that
are already running.

The table:

====================  ===========  ======================================  ==============
Complexity            Payload      Ladder (tried in order, then the host)  Human approval
====================  ===========  ======================================  ==============
LOW / MEDIUM          any          local-ollama -> local-ollama-14b        never
HIGH, code-shaped     open         enterprise-vpc                          no
HIGH, code-shaped     restricted   enterprise-vpc                          **yes**
HIGH, judgment        open         frontier-approved                       no
HIGH, judgment        restricted   frontier-approved                       **yes**
target tier disabled  any          (none) -> host                          no
====================  ===========  ======================================  ==============

"Code-shaped" means a code kind (refactor, tests, docstrings...) or work that is HIGH only
because the payload is too big for a 7B context window. Judgment work (design, debug,
review, root cause) goes to the frontier tier, which by default is not configured, so it
stays with the host agent exactly as in v1.

Restricted payloads never need approval to stay on loopback tiers: nothing leaves the
machine. Approval is asked for only when a restricted payload would cross the machine
boundary, and only if a tier across that boundary is actually configured.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .classify import HIGH, Classification
from .config import ENTERPRISE, FRONTIER, LOCAL, LOCAL_14B, LOOPBACK_TIERS
from .validate import CODE_KINDS

POLICY_VERSION = "2026-12.1"


@dataclass
class Plan:
    ladder: list[str]
    needs_approval: bool = False
    approval_reason: str | None = None
    # Secrets may be redacted or denied, never approved as-is. PII may be approved.
    approve_as_is_allowed: bool = True
    reasons: list[str] = field(default_factory=list)
    policy_version: str = POLICY_VERSION

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def plan_route(cls: Classification, categories: set[str], enabled: list[str] | set[str]) -> Plan:
    enabled = set(enabled)
    restricted = bool(categories)
    reasons: list[str] = []

    if cls.level != HIGH:
        ladder = [q for q in (LOCAL, LOCAL_14B) if q in enabled]
        reasons.append(f"{cls.level} complexity: local tiers, 7B then 14B on failure")
        if restricted:
            reasons.append("restricted payload stays on loopback tiers")
        return Plan(ladder=ladder, reasons=reasons)

    code_shaped = cls.size_bumped or (cls.effective_kind in CODE_KINDS)
    target = ENTERPRISE if code_shaped else FRONTIER
    reasons.append(
        "HIGH complexity, code-shaped work: enterprise GPU tier"
        if code_shaped
        else "HIGH complexity, judgment work: frontier-approved tier"
    )
    if target not in enabled:
        reasons.append(f"tier {target} is not configured: keep with the host agent")
        return Plan(ladder=[], reasons=reasons)

    if not restricted:
        return Plan(ladder=[target], reasons=reasons)

    assert target not in LOOPBACK_TIERS
    kinds = " and ".join(sorted(categories))
    secret = "secret" in categories
    reasons.append(f"restricted payload ({kinds}) would leave this machine: approval required")
    return Plan(
        ladder=[target],
        needs_approval=True,
        approval_reason=(
            f"Payload contains {kinds}. Routing it to {target} sends it off this machine."
            + (" Secrets must be redacted; approve-as-is is not allowed." if secret else "")
        ),
        approve_as_is_allowed=not secret,
        reasons=reasons,
    )
