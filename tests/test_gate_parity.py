"""The Rust and Python gates must return identical findings.

Skipped when the extension is not installed, unless ARBITER_REQUIRE_NATIVE=1 (CI sets
it in the Rust job so a broken build fails instead of silently skipping).
"""

import json
import os
import random
from pathlib import Path

import pytest

from arbiter import gate

if not gate.native_available():
    if os.environ.get("ARBITER_REQUIRE_NATIVE") == "1":
        pytest.fail("ARBITER_REQUIRE_NATIVE=1 but arbiter_gate is not installed")
    pytest.skip("arbiter_gate not installed", allow_module_level=True)

import arbiter_gate  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

PIECES = [
    "AKIAABCDEFGHIJKLMNOP",
    "ASIA1234567890ABCDEF",
    "ghp_" + "Z" * 36,
    "sk-ant-" + "k" * 24,
    "sk-proj-" + "p" * 24,
    "sk-" + "q" * 22,
    "xoxb-12345-abcdefghij",
    "-----BEGIN PRIVATE KEY-----",
    "eyJabcdefghijk.eyJlmnopqrstu.signature12",
    'password = "hunter2hunter2"',
    '{"api_key": "abcdefgh12345"}',
    "jane@corp.example.com",
    "123-45-6789",
    "000-12-3456",
    "666-12-3456",
    "912-34-5678",
    "4111 1111 1111 1111",
    "4111-1111-1111-1112",
    "def f(x):",
    "return x",
    "café",
    "日本語",
    "   ",
    "\t",
    "secret: 'short'",
]
SEPARATORS = ["\n", "\r\n", "\r", " ", " ", "\x0c", ""]


def _python(text):
    return [(f.rule, f.category, f.line, f.preview) for f in gate.scan_python(text)]


def _rust(text):
    return [tuple(f) for f in arbiter_gate.scan(text)]


def corpus():
    rows = [json.loads(line) for line in (ROOT / "eval" / "subtasks.jsonl").open()]
    texts = [f"{r['task']}\n{r['payload']}" for r in rows]
    rng = random.Random(42)
    for _ in range(500):
        parts = [rng.choice(PIECES) + rng.choice(SEPARATORS) for _ in range(rng.randint(1, 12))]
        texts.append("".join(parts))
    return texts


def test_identical_findings_on_eval_set_and_fuzz():
    mismatches = [t for t in corpus() if _python(t) != _rust(t)]
    assert not mismatches, f"{len(mismatches)} mismatches, first: {mismatches[0]!r}"


def test_engine_selection(monkeypatch):
    monkeypatch.setenv("ARBITER_GATE", "python")
    assert gate.engine() == "python"
    monkeypatch.setenv("ARBITER_GATE", "rust")
    assert gate.engine() == "rust"
    monkeypatch.setenv("ARBITER_GATE", "auto")
    assert gate.engine() == "rust"


def test_rust_search_rejects_bad_pattern():
    with pytest.raises(ValueError):
        arbiter_gate.search("(", "x")
