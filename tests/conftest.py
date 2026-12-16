from __future__ import annotations

import base64
import os
import shutil
from dataclasses import dataclass, field

import pytest

from arbiter.executor import ExecutorUnavailable, Generation
from arbiter.ledger import Ledger

# A fixed key so recorded histories in tests/histories/ stay decodable.
TEST_CODEC_KEY = base64.b64encode(b"arbiter-temporal-test-key-32byte").decode()


@dataclass
class FakeExecutor:
    """Stands in for Ollama in v1's inline router tests. Never touches the network."""

    text: str = "```python\ndef test_add():\n    assert 1 + 1 == 2\n```"
    fail: bool = False
    model: str = "fake-local:7b"
    calls: int = 0

    def generate(self, prompt: str, on_progress=None, budget_s=None) -> Generation:
        self.calls += 1
        if self.fail:
            raise ExecutorUnavailable("local model unavailable: connection refused")
        return Generation(text=self.text, model=self.model, output_tokens=20, seconds=0.01)


@dataclass
class ScriptedExecutor:
    """A tier's model, scripted: each call pops the next reply (or raises it).

    Records every prompt so tests can check what the workflow sent, e.g. that the
    14B retry carried the 7B attempt's AST error.
    """

    replies: list[str | Exception]
    model: str = "scripted:7b"
    prompts: list[str] = field(default_factory=list)

    def generate(self, prompt: str, on_progress=None, budget_s=None) -> Generation:
        self.prompts.append(prompt)
        if on_progress:
            on_progress(1)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return Generation(text=reply, model=self.model, output_tokens=25, seconds=0.01)


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "ledger.jsonl")


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("ARBITER_LEDGER", str(tmp_path / "default-ledger.jsonl"))
    monkeypatch.setenv("ARBITER_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("ARBITER_CODEC_KEY", TEST_CODEC_KEY)


def temporal_binary() -> str | None:
    return os.environ.get("ARBITER_TEMPORAL_BIN") or shutil.which("temporal")


@pytest.fixture(scope="session")
async def temporal_env():
    """One Temporal dev server for the whole session: the same single binary as
    ``temporal server start-dev``, with Arbiter's search attributes registered."""
    from temporalio.testing import WorkflowEnvironment

    from arbiter.durable.client import data_converter
    from arbiter.durable.codec import EncryptionCodec
    from arbiter.durable.workflow import SEARCH_ATTRIBUTES

    binary = temporal_binary()
    if binary is None and os.environ.get("ARBITER_REQUIRE_TEMPORAL") != "1":
        pytest.skip("Temporal CLI not found; install it or set ARBITER_TEMPORAL_BIN")
    codec = EncryptionCodec(base64.b64decode(TEST_CODEC_KEY))
    env = await WorkflowEnvironment.start_local(
        data_converter=data_converter(codec),
        search_attributes=list(SEARCH_ATTRIBUTES),
        dev_server_existing_path=binary,
    )
    try:
        yield env
    finally:
        await env.shutdown()
