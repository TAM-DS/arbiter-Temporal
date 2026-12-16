"""Benchmark the two gate engines. Needs the Rust extension: pip install ./gate-rs

Two separate questions, two separate measurements:
  1. Speed on realistic payloads (same rules, both engines).
  2. Worst case: a pattern with nested repetition on a hostile input. Python's
     backtracking `re` slows exponentially; Rust's `regex` stays linear by design.
     None of Arbiter's built-in rules has this shape. It matters once rules become
     configurable, because then someone else writes the pattern.

Numbers depend on the machine. Read them as ratios, not absolutes.
"""

from __future__ import annotations

import json
import re
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import arbiter_gate  # noqa: E402

from arbiter import gate  # noqa: E402

LINE = "    total = sum(item.price * item.qty for item in order.items)  # line\n"
SECRETS = 'API_KEY = "AKIAABCDEFGHIJKLMNOP"\ncontact = "jane@corp.example.com"\n'


def payload(kb: int) -> str:
    body = LINE * (kb * 1024 // len(LINE))
    mid = len(body) // 2
    return body[:mid] + SECRETS + body[mid:]


def median_ms(fn, text: str, runs: int) -> float:
    times = []
    for _ in range(runs):
        t = time.perf_counter()
        fn(text)
        times.append((time.perf_counter() - t) * 1000)
    return round(statistics.median(times), 3)


def main() -> int:
    speed = []
    for kb, runs in [(4, 200), (100, 30), (1024, 5)]:
        text = payload(kb)
        assert [tuple(f) for f in arbiter_gate.scan(text)] == [
            (f.rule, f.category, f.line, f.preview) for f in gate.scan_python(text)
        ]
        py = median_ms(gate.scan_python, text, runs)
        rs = median_ms(arbiter_gate.scan, text, runs)
        speed.append(
            {
                "payload_kb": kb,
                "python_ms": py,
                "rust_ms": rs,
                "speedup": round(py / rs, 1) if rs else None,
            }
        )

    evil = r"^(a+)+$"
    worst = []
    for n in (18, 20, 22, 24):
        text = "a" * n + "!"
        t = time.perf_counter()
        re.search(evil, text)
        py = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        arbiter_gate.search(evil, text)
        rs = (time.perf_counter() - t) * 1000
        worst.append({"input_chars": n + 1, "python_ms": round(py, 3), "rust_ms": round(rs, 3)})

    result = {"pattern_for_worst_case": evil, "speed": speed, "worst_case": worst}
    (ROOT / "results" / "bench_gate.json").write_text(json.dumps(result, indent=2) + "\n")
    print("Speed (median ms, same rules, same findings):")
    for s in speed:
        print(
            f"  {s['payload_kb']:>5} KB  python {s['python_ms']:>9}  rust {s['rust_ms']:>8}  "
            f"x{s['speedup']}"
        )
    print(f"Worst case, pattern {evil} on 'aaa...a!':")
    for w in worst:
        print(
            f"  {w['input_chars']:>3} chars  python {w['python_ms']:>10} ms  "
            f"rust {w['rust_ms']:>7} ms"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
