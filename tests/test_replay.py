"""Replay recorded histories against the current workflow code.

A failure here means a change would break workflows already in flight. Either revert
the change or gate it with ``workflow.patched()`` and record a new history.
"""

from pathlib import Path

import pytest
from temporalio import workflow
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from arbiter.durable.client import data_converter
from arbiter.durable.codec import load_codec
from arbiter.durable.workflow import RouteSubtaskWorkflow


@workflow.defn(name="RouteSubtask", sandboxed=False)
class Drifted(RouteSubtaskWorkflow):
    """RouteSubtask with one extra timer: what a careless edit looks like."""

    @workflow.run
    async def run(self, req):
        await workflow.sleep(1)
        return await super().run(req)


HISTORIES = sorted((Path(__file__).parent / "histories").glob("*.json"))


def test_histories_are_recorded():
    assert {p.stem for p in HISTORIES} >= {
        "escalate_7b_to_14b",
        "escalate_to_host",
        "approval_redact",
        "approval_timeout",
    }


@pytest.mark.parametrize("path", HISTORIES, ids=lambda p: p.stem)
async def test_replay(path):
    history = WorkflowHistory.from_json(f"replay-{path.stem}", path.read_text())
    replayer = Replayer(
        workflows=[RouteSubtaskWorkflow], data_converter=data_converter(load_codec())
    )
    await replayer.replay_workflow(history)


def test_recorded_histories_hold_no_plaintext_secrets():
    for p in HISTORIES:
        text = p.read_text()
        assert "AKIAABCDEFGHIJKLMNOP" not in text and "jane.doe@example.com" not in text


async def test_replay_catches_a_nondeterministic_change():
    """The safety net works: a workflow that adds one timer no longer replays."""
    path = next(p for p in HISTORIES if p.stem == "escalate_7b_to_14b")
    history = WorkflowHistory.from_json("drift", path.read_text())
    replayer = Replayer(workflows=[Drifted], data_converter=data_converter(load_codec()))
    with pytest.raises(Exception, match="(?i)nondetermin"):
        await replayer.replay_workflow(history)
