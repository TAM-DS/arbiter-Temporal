import pytest

from arbiter.classify import classify
from arbiter.config import ENTERPRISE, FRONTIER, LOCAL, LOCAL_14B, TIER_QUEUES, load_settings
from arbiter.policy import plan_route

ALL = set(TIER_QUEUES)
DEFAULT = load_settings().enabled_queues()


def plan(task, kind=None, payload="", categories=(), enabled=ALL):
    return plan_route(classify(task, payload, kind), set(categories), enabled)


def test_defaults_enable_only_loopback_tiers():
    assert DEFAULT == [LOCAL, LOCAL_14B]


@pytest.mark.parametrize("cats", [(), ("pii",), ("secret",)])
def test_low_work_goes_local_then_14b_and_never_needs_approval(cats):
    p = plan("Write pytest unit tests", "unit_tests", categories=cats)
    assert p.ladder == [LOCAL, LOCAL_14B] and not p.needs_approval


def test_clean_refactor_goes_to_enterprise_gpu():
    p = plan("Refactor the module", "refactor")
    assert p.ladder == [ENTERPRISE] and not p.needs_approval


def test_restricted_refactor_needs_approval_pii_may_be_approved():
    p = plan("Refactor the module", "refactor", categories=("pii",))
    assert p.ladder == [ENTERPRISE] and p.needs_approval and p.approve_as_is_allowed


def test_secrets_must_be_redacted_not_approved():
    p = plan("Refactor the module", "refactor", categories=("secret", "pii"))
    assert p.needs_approval and not p.approve_as_is_allowed
    assert "redacted" in p.approval_reason


def test_oversized_payload_is_code_shaped_and_goes_to_enterprise():
    p = plan("tidy this", payload="x = 1\n" * 6000)
    assert p.ladder == [ENTERPRISE]


def test_judgment_work_goes_to_frontier_tier():
    assert plan("Design the auth architecture").ladder == [FRONTIER]


def test_disabled_target_means_host_and_no_approval_prompt():
    p = plan("Refactor", "refactor", categories=("secret",), enabled=DEFAULT)
    assert p.ladder == [] and not p.needs_approval
    p = plan("Find the root cause of the race condition", enabled=DEFAULT)
    assert p.ladder == []


def test_restricted_payload_never_planned_off_machine_without_approval():
    for task, kind in [
        ("Refactor", "refactor"),
        ("Design the system", None),
        ("Write unit tests", "unit_tests"),
        ("summarize", "summarize"),
    ]:
        for cats in [("pii",), ("secret",)]:
            p = plan(task, kind, categories=cats)
            off_machine = set(p.ladder) - {LOCAL, LOCAL_14B}
            assert not off_machine or p.needs_approval, (task, cats)
