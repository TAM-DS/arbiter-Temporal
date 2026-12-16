import pytest

from arbiter.classify import HIGH, LOW, MEDIUM, classify, length_only_baseline


@pytest.mark.parametrize(
    "task,level",
    [
        ("Write pytest unit tests for this function", LOW),
        ("Add docstrings to these helpers", LOW),
        ("Convert this JSON to YAML", LOW),
        ("Find the root cause of this deadlock", HIGH),
        ("Design the authentication flow for the API", HIGH),
        ("Explain what this function returns", MEDIUM),
    ],
)
def test_keyword_levels(task, level):
    assert classify(task).level == level


def test_kind_sets_starting_level():
    assert classify("anything", kind="unit_tests").level == LOW
    assert classify("anything", kind="design").level == HIGH


def test_high_signal_overrides_low_kind():
    c = classify("unit tests for the race condition in the scheduler", kind="unit_tests")
    assert c.level == HIGH
    assert any("high-complexity" in r for r in c.reasons)


def test_large_payload_bumps_level():
    c = classify("write unit tests", payload="x" * 30_000)
    assert c.level == MEDIUM
    assert any("exceeds" in r for r in c.reasons)


def test_unknown_kind_rejected():
    with pytest.raises(ValueError):
        classify("x", kind="launch_missiles")


def test_every_decision_has_reasons():
    assert classify("hello").reasons


def test_baseline_is_size_only():
    assert length_only_baseline("short") == LOW
    assert length_only_baseline("x" * 10_000) == HIGH
