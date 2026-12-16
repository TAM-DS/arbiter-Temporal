from conftest import FakeExecutor

from arbiter.router import route
from arbiter.savings import Rates

CODE = "def add(a, b):\n    return a + b\n"


def test_low_task_runs_locally(ledger):
    ex = FakeExecutor()
    r = route("write unit tests", CODE, "unit_tests", executor=ex, ledger=ledger)
    assert r["decision"] == "local"
    assert "def test_add" in r["output"]
    assert r["actual_api_spend"] == 0.0
    assert ex.calls == 1


def test_high_task_never_calls_local_model(ledger):
    ex = FakeExecutor()
    r = route("design the auth architecture", CODE, executor=ex, ledger=ledger)
    assert r["decision"] == "host"
    assert ex.calls == 0


def test_invalid_output_escalates_to_host(ledger):
    ex = FakeExecutor(text="```python\ndef broken(:\n```")
    r = route("write unit tests", CODE, "unit_tests", executor=ex, ledger=ledger)
    assert r["decision"] == "host"
    assert r["output"] is None
    assert "python_syntax" in r["reason"]


def test_output_without_tests_escalates(ledger):
    ex = FakeExecutor(text="```python\nx = 1\n```")
    r = route("write unit tests", CODE, "unit_tests", executor=ex, ledger=ledger)
    assert r["decision"] == "host"


def test_unavailable_model_falls_back_to_host(ledger):
    r = route(
        "write unit tests", CODE, "unit_tests", executor=FakeExecutor(fail=True), ledger=ledger
    )
    assert r["decision"] == "host"
    assert "unavailable" in r["reason"]


def test_restricted_payload_is_flagged_and_receipt_holds_no_secret(ledger):
    secret = "AKIAABCDEFGHIJKLMNOP"
    r = route(
        "write unit tests",
        f"KEY='{secret}'\n{CODE}",
        "unit_tests",
        executor=FakeExecutor(),
        ledger=ledger,
    )
    assert r["sensitivity"] == "restricted"
    assert "advisory" in r
    raw = ledger.path.read_text()
    assert secret not in raw
    assert "aws_access_key" in raw


def test_receipt_never_stores_payload(ledger):
    route("write unit tests", CODE, "unit_tests", executor=FakeExecutor(), ledger=ledger)
    assert "return a + b" not in ledger.path.read_text()


def test_savings_are_null_without_rates(ledger):
    r = route("write unit tests", CODE, "unit_tests", executor=FakeExecutor(), ledger=ledger)
    assert r["est_frontier_cost"] is None


def test_savings_with_rates(ledger):
    rates = Rates("frontier", input_per_mtok=10.0, output_per_mtok=50.0)
    r = route(
        "write unit tests", CODE, "unit_tests", executor=FakeExecutor(), ledger=ledger, rates=rates
    )
    expected = r["input_tokens"] / 1e6 * 10 + 20 / 1e6 * 50
    assert abs(r["est_frontier_cost"] - expected) < 1e-9


def test_handoff_tokens_recorded_on_every_call(ledger):
    local = route("write unit tests", CODE, "unit_tests", executor=FakeExecutor(), ledger=ledger)
    host = route("design the auth architecture", CODE, executor=FakeExecutor(), ledger=ledger)
    assert local["handoff_tokens"] > 0 and host["handoff_tokens"] > 0
    assert all("handoff_tokens" in e for e in ledger.entries())


def test_net_cost_charges_the_handoff(ledger):
    rates = Rates("frontier", input_per_mtok=10.0, output_per_mtok=50.0)
    local = route(
        "write unit tests", CODE, "unit_tests", executor=FakeExecutor(), ledger=ledger, rates=rates
    )
    h = local["handoff_tokens"]
    expected = (20 - h) / 1e6 * 50 - 20 / 1e6 * 10
    assert abs(local["est_net_frontier_cost"] - expected) < 1e-9
    assert local["est_net_frontier_cost"] < local["est_frontier_cost"]

    host = route(
        "design the auth architecture", CODE, executor=FakeExecutor(), ledger=ledger, rates=rates
    )
    assert host["est_net_frontier_cost"] < 0


def test_net_cost_is_null_without_rates(ledger):
    r = route("write unit tests", CODE, "unit_tests", executor=FakeExecutor(), ledger=ledger)
    assert r["est_net_frontier_cost"] is None
