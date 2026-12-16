import pytest

from arbiter.executor import ExecutorUnavailable, OllamaExecutor
from arbiter.validate import extract_code, validate


def test_extracts_largest_fence():
    text = "intro\n```python\nx = 1\n```\nmore\n```python\ndef f():\n    return 2\n```"
    assert extract_code(text).startswith("def f")


def test_unit_tests_need_test_functions():
    assert validate("unit_tests", "```python\ndef test_x():\n    assert True\n```").ok
    assert not validate("unit_tests", "```python\ndef helper():\n    pass\n```").ok


def test_empty_output_fails():
    assert not validate("commit_message", "   ").ok


def test_validation_never_executes_code(tmp_path):
    marker = tmp_path / "ran"
    code = f"```python\nopen({str(marker)!r}, 'w').write('x')\ndef test_a():\n    pass\n```"
    assert validate("unit_tests", code).ok
    assert not marker.exists()


@pytest.mark.parametrize(
    "host", ["http://localhost:11434", "http://127.0.0.1:11434", "http://[::1]:11434"]
)
def test_loopback_hosts_allowed(host):
    OllamaExecutor(host=host)


@pytest.mark.parametrize(
    "host", ["http://10.0.0.5:11434", "https://api.example.com", "http://ollama.internal"]
)
def test_remote_hosts_refused(host):
    with pytest.raises(ValueError):
        OllamaExecutor(host=host)


def test_unreachable_local_model_raises_unavailable():
    ex = OllamaExecutor(host="http://127.0.0.1:9", timeout=1)
    with pytest.raises(ExecutorUnavailable):
        ex.generate("hi")
