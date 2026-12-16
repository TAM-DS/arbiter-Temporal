"""The checks added after live run 1, each pinned to the failure it was built for."""

from conftest import FakeExecutor

from arbiter.classify import classify, infer_kind
from arbiter.router import route
from arbiter.validate import validate

SRC = "def total(items):\n    return sum(i.price * i.qty for i in items)\n"


def fence(code: str) -> str:
    return f"```python\n{code}\n```"


def test_kind_is_inferred_from_wording():
    assert infer_kind("Write pytest unit tests for total()") == "unit_tests"
    assert infer_kind("Add docstrings to the Cache class") == "docstring"
    assert infer_kind("Reformat this file to PEP 8") == "format"
    assert infer_kind("Explain this") is None


def test_inferred_kind_never_changes_level():
    c = classify("Write pytest unit tests for total()")
    assert c.level == "LOW" and c.kind is None and c.effective_kind == "unit_tests"


def test_explicit_kind_wins_over_inference():
    assert classify("add docstrings", kind="format").effective_kind == "format"


def test_tests_that_copy_the_code_fail():
    out = fence(SRC + "\ndef test_total():\n    assert total([]) == 0\n")
    v = validate("unit_tests", out, SRC)
    assert not v.ok and v.check == "tests_import_code" and "total" in v.detail


def test_tests_that_import_the_code_pass():
    out = fence("from shop import total\n\ndef test_total():\n    assert total([]) == 0\n")
    assert validate("unit_tests", out, SRC).ok


def test_docstring_added_preserves_behavior():
    out = fence(
        'def total(items):\n    """Sum price times qty."""\n'
        "    return sum(i.price * i.qty for i in items)\n"
    )
    v = validate("docstring", out, SRC)
    assert v.ok and "behavior_preserved" in v.check


def test_type_hints_added_preserve_behavior():
    out = fence(
        "from typing import Any\n\ndef total(items: list[Any]) -> float:\n"
        "    return sum(i.price * i.qty for i in items)\n"
    )
    assert validate("type_hints", out, SRC).ok


def test_changed_signature_fails():
    src = "def notify():\n    send('a@b.co')\n"
    out = fence("def notify(emails: list[str]) -> None:\n    for e in emails:\n        send(e)\n")
    v = validate("type_hints", out, src)
    assert not v.ok and v.check == "behavior_preserved"


def test_dropped_code_fails():
    src = "def a():\n    pass\n\ndef b():\n    pass\n"
    out = fence('def a():\n    """A."""\n    pass\n')
    assert not validate("docstring", out, src).ok


def test_non_python_input_skips_comparison():
    assert validate("format", fence("x = 1"), "not python at all ::").ok


def test_output_with_secret_goes_back_to_host(ledger):
    leaky = "```\nUser 123-45-6789 failed login\n```"
    r = route(
        "Summarize this log",
        "user 123-45-6789 failed",
        executor=FakeExecutor(text=leaky),
        ledger=ledger,
    )
    assert r["decision"] == "host"
    assert "sensitive content" in r["reason"] and "us_ssn" in r["reason"]
    assert "123-45-6789" not in ledger.path.read_text()


def test_router_uses_inferred_kind(ledger):
    copied = fence(SRC + "\ndef test_total():\n    assert total([]) == 0\n")
    r = route(
        "Write pytest unit tests for total()",
        SRC,
        executor=FakeExecutor(text=copied),
        ledger=ledger,
    )
    assert r["decision"] == "host"
    assert "tests_import_code" in r["reason"]


# --- v2: refactor checks --------------------------------------------------------

SRC2 = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"


def test_refactor_must_keep_every_function():
    out = "```python\ndef add(a, b):\n    return a + b\n```"
    v = validate("refactor", out, SRC2)
    assert not v.ok and v.check == "api_preserved" and "sub" in v.detail


def test_refactor_must_keep_parameters():
    out = "```python\ndef add(x, y):\n    return x + y\n\n\ndef sub(a, b):\n    return a - b\n```"
    v = validate("refactor", out, SRC2)
    assert not v.ok and "parameters of add" in v.detail


def test_refactor_rejects_imports_that_do_not_exist():
    out = "```python\nimport fastmathz\n\n\n" + SRC2 + "```"
    v = validate("refactor", out, SRC2)
    assert not v.ok and v.check == "imports_resolve" and "fastmathz" in v.detail


def test_refactor_allows_stdlib_and_existing_imports():
    out = (
        "```python\nimport operator\n\n\ndef add(a, b):\n    return operator.add(a, b)\n\n\n"
        "def sub(a, b):\n    return operator.sub(a, b)\n```"
    )
    assert validate("refactor", out, SRC2).ok


def test_import_check_does_not_import_the_module(tmp_path, monkeypatch):
    pkg = tmp_path / "sideeffect_mod_xyz.py"
    marker = tmp_path / "imported"
    pkg.write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    out = "```python\nimport sideeffect_mod_xyz\n\n\n" + SRC2 + "```"
    assert validate("refactor", out, SRC2).ok
    assert not marker.exists()


# --- v2: behavior_preserved says what changed (from live escalation run 1) -----------

TOTAL = "def total(items):\n    return sum(i.price * i.qty for i in items)\n"


def test_behavior_preserved_names_the_added_class():
    # What both qwen2.5-coder 7B and 14B returned for t03 in live run 1.
    out = (
        "```python\nfrom typing import List\n\nclass Item:\n    def __init__(self, price: float,"
        " qty: int):\n        self.price = price\n        self.qty = qty\n\n"
        "def total(items: List[Item]) -> float:\n"
        "    return sum(i.price * i.qty for i in items)\n```"
    )
    v = validate("type_hints", out, TOTAL)
    assert not v.ok and v.detail.endswith(": adds class Item")


def test_behavior_preserved_names_added_functions_and_imports():
    src = "def notify():\n    send('x')\n"
    out = (
        "```python\nfrom collections import abc\n\ndef send(email: str) -> None:\n    pass\n\n"
        "def notify() -> None:\n    send('x')\n```"
    )
    v = validate("type_hints", out, src)
    assert "adds import collections.abc" in v.detail and "adds function send" in v.detail


def test_behavior_preserved_names_changed_and_removed_code():
    src = TOTAL + "\n\ndef discount(a, p):\n    return a * (1 - p / 100)\n"
    out = "```python\ndef total(items):\n    return 0\n```"
    v = validate("docstring", out, src)
    assert "removes function discount" in v.detail
    assert "changes the code inside function total" in v.detail


def test_typing_imports_and_annotations_still_pass():
    out = (
        "```python\nfrom typing import Iterable, Any\n\n"
        "def total(items: Iterable[Any]) -> float:\n"
        "    return sum(i.price * i.qty for i in items)\n```"
    )
    assert validate("type_hints", out, TOTAL).ok
