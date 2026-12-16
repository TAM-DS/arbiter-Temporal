from arbiter.savings import Rates, estimate_tokens, handoff_tokens, net_frontier_cost

RATES = Rates("frontier", input_per_mtok=10.0, output_per_mtok=50.0)


def test_handoff_counts_task_and_payload():
    assert handoff_tokens("abcd", "x" * 400) == estimate_tokens("abcd") + 100


def test_short_payload_long_output_saves():
    assert net_frontier_cost(output_tokens=500, handoff=50, rates=RATES) > 0


def test_long_payload_short_output_costs():
    # Docstrings on a large file: the host re-sends the file and gets a little back.
    assert net_frontier_cost(output_tokens=160, handoff=5_000, rates=RATES) < 0


def test_unpriced_is_null():
    assert net_frontier_cost(100, 10, None) is None
