import base64
import dataclasses

import pytest
from temporalio.api.common.v1 import Payload

from arbiter.config import ENTERPRISE, FRONTIER, LOCAL, load_settings
from arbiter.durable.activities import build_executor
from arbiter.durable.codec import EncryptionCodec
from arbiter.executor import check_endpoint
from arbiter.ledger import Ledger


def test_toml_enables_tiers(tmp_path):
    cfg = tmp_path / "arbiter.toml"
    cfg.write_text(
        '[tiers.enterprise-vpc]\nendpoint = "http://10.20.0.7:8000"\nmax_concurrent = 4\n'
        '[approval]\nreviewers = ["security-lead"]\ntimeout_hours = 1\n'
    )
    s = load_settings(cfg)
    assert ENTERPRISE in s.enabled_queues() and FRONTIER not in s.enabled_queues()
    assert s.tiers[ENTERPRISE].max_concurrent == 4
    assert s.approval.reviewers == ("security-lead",) and s.approval.timeout_s == 3600


def test_loopback_tiers_cannot_be_moved_off_machine(tmp_path):
    cfg = tmp_path / "arbiter.toml"
    cfg.write_text('[tiers.local-ollama]\nnetwork = "private"\n')
    with pytest.raises(ValueError, match="loopback"):
        load_settings(cfg)


def test_unknown_tier_or_key_is_an_error(tmp_path):
    cfg = tmp_path / "arbiter.toml"
    cfg.write_text('[tiers.gpt-anything]\nendpoint = "x"\n')
    with pytest.raises(ValueError, match="unknown tier"):
        load_settings(cfg)
    cfg.write_text('[tiers.local-ollama]\nendpont = "x"\n')
    with pytest.raises(ValueError, match="unknown keys"):
        load_settings(cfg)


@pytest.mark.parametrize(
    "url,network,ok",
    [
        ("http://localhost:11434", "loopback", True),
        ("http://192.168.1.5:11434", "loopback", False),
        ("http://10.0.0.5:8000", "private", True),
        ("http://172.16.4.2:8000", "private", True),
        ("http://127.0.0.1:8000", "private", True),
        ("http://8.8.8.8:8000", "private", False),
        ("http://169.254.169.254/latest", "private", False),  # cloud metadata endpoint
        ("https://gateway.corp.example", "allowlist", True),
        ("http://gateway.corp.example", "allowlist", False),
        ("https://api.elsewhere.example", "allowlist", False),
        ("file:///etc/passwd", "private", False),
    ],
)
def test_network_classes(url, network, ok):
    if ok:
        check_endpoint(url, network, ("gateway.corp.example",))
    else:
        with pytest.raises(ValueError):
            check_endpoint(url, network, ("gateway.corp.example",))


def test_build_executor_enforces_tier_network():
    s = load_settings()
    assert build_executor(s.tiers[LOCAL]).model == "qwen2.5-coder:7b"
    bad = dataclasses.replace(s.tiers[ENTERPRISE], endpoint="http://8.8.8.8:8000")
    with pytest.raises(ValueError, match="private"):
        build_executor(bad)
    with pytest.raises(ValueError, match="no endpoint"):
        build_executor(s.tiers[FRONTIER])


async def test_codec_round_trip_and_tamper_detection():
    key = b"k" * 32
    codec = EncryptionCodec(key)
    p = Payload(metadata={"encoding": b"json/plain"}, data=b'{"secret": "AKIA..."}')
    [enc] = await codec.encode([p])
    assert b"AKIA" not in enc.data and enc.metadata["encoding"] == b"binary/encrypted"
    assert (await codec.decode([enc]))[0] == p
    tampered = Payload(metadata=dict(enc.metadata), data=enc.data[:-1] + b"\x00")
    with pytest.raises(Exception):  # noqa: B017 - AES-GCM InvalidTag
        await codec.decode([tampered])


async def test_codec_key_rotation():
    old, new = b"o" * 32, b"n" * 32
    [enc] = await EncryptionCodec(old).encode([Payload(data=b"x")])
    assert (await EncryptionCodec(new, [old]).decode([enc]))[0].data == b"x"
    with pytest.raises(ValueError, match="no codec key"):
        await EncryptionCodec(new).decode([enc])


def test_codec_key_must_be_256_bit():
    with pytest.raises(ValueError):
        EncryptionCodec(base64.b64decode("c2hvcnQ="))


def test_receipt_append_is_idempotent(ledger: Ledger):
    a = ledger.append({"decision": "local"}, idempotency_key="wf-1/run-1")
    b = ledger.append({"decision": "local"}, idempotency_key="wf-1/run-1")
    ledger.append({"decision": "host"}, idempotency_key="wf-2/run-1")
    assert a["seq"] == b["seq"] == 1 and len(ledger.entries()) == 2
    assert ledger.verify() == (True, "ok")


def test_concurrent_appends_keep_one_chain(ledger: Ledger):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: ledger.append({"decision": "local", "i": i}), range(64)))
    assert len(ledger.entries()) == 64 and ledger.verify() == (True, "ok")


def test_ollama_executor_stops_at_its_budget(monkeypatch):
    """A stream that keeps going past budget_s raises GenerationOverBudget."""
    import io
    import json as _json

    import arbiter.executor as ex

    lines = [_json.dumps({"response": "x", "done": False}).encode() + b"\n"] * 50

    class Resp(io.BytesIO):
        def __enter__(self):
            return iter(lines)

        def __exit__(self, *a):
            return False

    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(ex, "_open", lambda req, timeout: Resp())
    monkeypatch.setattr(ex.time, "monotonic", lambda: next(clock))
    e = ex.OllamaExecutor()
    with pytest.raises(ex.GenerationOverBudget, match="still generating after 30s"):
        e.generate("p", budget_s=30)
