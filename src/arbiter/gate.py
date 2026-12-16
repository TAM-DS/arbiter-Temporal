"""Policy gate: find secrets and personal data before a subtask is routed.

The gate never returns or stores the matched text. A finding carries the rule name,
the line number and a short masked preview, so audit logs stay safe to share.

Two engines run the same rules:
  * ``python``: the reference implementation below, always available.
  * ``rust``: the optional ``arbiter_gate`` extension (``pip install ./gate-rs``). Its
    regex engine guarantees linear time on any pattern and input; Python's ``re`` does
    not. ``tests/test_gate_parity.py`` checks the two return identical findings.

``ARBITER_GATE`` picks one: ``auto`` (default: Rust if installed), ``rust`` or ``python``.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass

try:  # optional native engine
    import arbiter_gate as _native
except ImportError:  # pragma: no cover - depends on the environment
    _native = None

# (rule, category, pattern). Order matters only for readability; every rule runs.
RULES: list[tuple[str, str, re.Pattern[str]]] = [
    ("aws_access_key", "secret", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", "secret", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("anthropic_key", "secret", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_key", "secret", re.compile(r"\bsk-(?!ant-)(?:proj-)?[A-Za-z0-9_\-]{20,}")),
    ("slack_token", "secret", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("private_key", "secret", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "jwt",
        "secret",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
    (
        "secret_assignment",
        "secret",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret|password|passwd|access[_-]?token)\b['\"]?"
            r"\s*[:=]\s*['\"][^'\"\s]{8,}['\"]"
        ),
    ),
    ("email", "pii", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("us_ssn", "pii", re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")),
]

_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")


@dataclass(frozen=True)
class Finding:
    rule: str
    category: str
    line: int
    preview: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _mask(text: str) -> str:
    """Keep the first 4 characters so a person can find the line; hide the rest."""
    head = text[:4]
    return f"{head}{'*' * 8}"


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def native_available() -> bool:
    return _native is not None


def engine() -> str:
    """The engine ``scan`` will use, honoring ``ARBITER_GATE``."""
    choice = os.environ.get("ARBITER_GATE", "auto").lower()
    if choice == "python":
        return "python"
    if choice == "rust":
        if _native is None:
            raise RuntimeError("ARBITER_GATE=rust but arbiter_gate is not installed")
        return "rust"
    return "rust" if _native is not None else "python"


def scan(text: str) -> list[Finding]:
    """Return every finding in ``text``. An empty list means the gate saw nothing."""
    if engine() == "rust":
        assert _native is not None
        return [Finding(*f) for f in _native.scan(text)]
    return scan_python(text)


def scan_python(text: str) -> list[Finding]:
    """The reference engine."""
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule, category, pattern in RULES:
            for m in pattern.finditer(line):
                findings.append(Finding(rule, category, lineno, _mask(m.group(0))))
        for m in _CARD.finditer(line):
            digits = re.sub(r"\D", "", m.group(0))
            if 13 <= len(digits) <= 19 and _luhn_ok(digits):
                findings.append(Finding("payment_card", "pii", lineno, _mask(digits)))
    return findings


def sensitivity(findings: list[Finding]) -> str:
    """``restricted`` if anything was found, else ``open``."""
    return "restricted" if findings else "open"
