"""Tiers, approval policy and Temporal connection settings.

A *tier* is a Temporal task queue plus the kind of worker that polls it. The control
plane only ever names a queue; which machine, GPU or model serves it is the worker's
business. That is the decoupling: you scale or move a pool by starting workers, not by
redeploying the router.

Defaults keep v1's promise. Only the two loopback tiers are enabled out of the box.
``enterprise-vpc`` and ``frontier-approved`` stay disabled until ``arbiter.toml`` gives
them an endpoint, so a fresh clone never sends a byte off the laptop.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .executor import DEFAULT_HOST

CONTROL_QUEUE = "arbiter-control"
LOCAL = "local-ollama"
LOCAL_14B = "local-ollama-14b"
ENTERPRISE = "enterprise-vpc"
FRONTIER = "frontier-approved"
TIER_QUEUES = (LOCAL, LOCAL_14B, ENTERPRISE, FRONTIER)

# What the host agent is told about who produced the output.
TIER_CLASS = {LOCAL: "local", LOCAL_14B: "local", ENTERPRISE: "enterprise", FRONTIER: "frontier"}
# Tiers a restricted payload may reach without a human decision.
LOOPBACK_TIERS = frozenset({LOCAL, LOCAL_14B})


@dataclass(frozen=True)
class TierSpec:
    queue: str
    driver: str  # "ollama" | "openai"
    model: str
    endpoint: str | None
    network: str  # see executor.NETWORK_CLASSES
    allowed_hosts: tuple[str, ...] = ()
    api_key_env: str | None = None
    max_concurrent: int = 1
    start_to_close_s: int = 300
    schedule_to_start_s: int = 60
    heartbeat_s: int = 60

    @property
    def enabled(self) -> bool:
        return bool(self.endpoint)


DEFAULT_TIERS: dict[str, TierSpec] = {
    LOCAL: TierSpec(
        LOCAL, "ollama", "qwen2.5-coder:7b", DEFAULT_HOST, "loopback", start_to_close_s=180
    ),
    LOCAL_14B: TierSpec(
        LOCAL_14B, "ollama", "qwen2.5-coder:14b", DEFAULT_HOST, "loopback", start_to_close_s=420
    ),
    ENTERPRISE: TierSpec(
        ENTERPRISE,
        "openai",
        "qwen2.5-coder-32b-instruct",
        None,
        "private",
        max_concurrent=8,
        start_to_close_s=600,
    ),
    FRONTIER: TierSpec(
        FRONTIER,
        "openai",
        "approved-frontier-model",
        None,
        "allowlist",
        max_concurrent=8,
        start_to_close_s=600,
    ),
}


@dataclass(frozen=True)
class ApprovalPolicy:
    # Who may answer an approval request. Empty means any named reviewer except the
    # requester. Production should also enforce this with Temporal namespace RBAC.
    reviewers: tuple[str, ...] = ()
    timeout_s: int = 24 * 3600


@dataclass(frozen=True)
class Settings:
    tiers: dict[str, TierSpec] = field(default_factory=lambda: dict(DEFAULT_TIERS))
    approval: ApprovalPolicy = ApprovalPolicy()
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"

    def enabled_queues(self) -> list[str]:
        return [q for q in TIER_QUEUES if self.tiers[q].enabled]


def config_path() -> Path:
    return Path(os.environ.get("ARBITER_CONFIG", "arbiter.toml"))


def _tier_from(base: TierSpec, raw: dict[str, Any]) -> TierSpec:
    allowed = {f for f in TierSpec.__dataclass_fields__ if f != "queue"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"[tiers.{base.queue}] has unknown keys {sorted(unknown)}")
    if "allowed_hosts" in raw:
        raw = {**raw, "allowed_hosts": tuple(raw["allowed_hosts"])}
    return replace(base, **raw)


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    candidate = Path(path) if path else config_path()
    data: dict[str, Any] = {}
    if candidate.is_file():
        with candidate.open("rb") as f:
            data = tomllib.load(f)

    tiers = dict(DEFAULT_TIERS)
    for name, raw in (data.get("tiers") or {}).items():
        if name not in tiers:
            raise ValueError(f"unknown tier {name!r}; expected one of {list(TIER_QUEUES)}")
        tiers[name] = _tier_from(tiers[name], raw)

    # v1 environment variables still steer the 7B tier.
    if os.environ.get("ARBITER_MODEL"):
        tiers[LOCAL] = replace(tiers[LOCAL], model=os.environ["ARBITER_MODEL"])
    if os.environ.get("ARBITER_OLLAMA_HOST"):
        host = os.environ["ARBITER_OLLAMA_HOST"]
        tiers[LOCAL] = replace(tiers[LOCAL], endpoint=host)
        tiers[LOCAL_14B] = replace(tiers[LOCAL_14B], endpoint=host)

    for q in LOOPBACK_TIERS:
        if tiers[q].network != "loopback":
            raise ValueError(f"tier {q} must stay network = 'loopback'")

    raw_approval = data.get("approval") or {}
    approval = ApprovalPolicy(
        reviewers=tuple(raw_approval.get("reviewers", ())),
        timeout_s=int(raw_approval.get("timeout_hours", 24) * 3600),
    )
    temporal = data.get("temporal") or {}
    return Settings(
        tiers=tiers,
        approval=approval,
        temporal_address=os.environ.get(
            "TEMPORAL_ADDRESS", temporal.get("address", "localhost:7233")
        ),
        temporal_namespace=os.environ.get(
            "TEMPORAL_NAMESPACE", temporal.get("namespace", "default")
        ),
    )
