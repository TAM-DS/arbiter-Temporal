"""Hold the control plane to its contract."""

import ast
import asyncio
import inspect
from pathlib import Path

from arbiter import server
from arbiter.durable import models, workflow

SRC = Path(server.__file__).parent
PY_FILES = sorted(SRC.rglob("*.py"))


def test_exactly_four_tools():
    tools = asyncio.run(server.mcp.list_tools())
    assert sorted(t.name for t in tools) == sorted(server.TOOL_NAMES)


def test_read_only_tools_are_marked():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for name in ("route_status", "classify_subtask", "savings_report"):
        assert tools[name].annotations.read_only_hint is True


def test_no_tool_can_approve_its_own_escalation():
    # Separation of duties: the agent that asks never answers the approval signal.
    src = inspect.getsource(server)
    for forbidden in ("send_review", "REVIEW_SIGNAL", ".signal(", "Review("):
        assert forbidden not in src, forbidden
    tools = asyncio.run(server.mcp.list_tools())
    for t in tools:
        assert not {"approve", "redact", "deny", "review"} & set(t.name.split("_"))


def test_workflow_rejects_self_review():
    assert "the requester cannot review their own request" in inspect.getsource(workflow)


def test_no_source_executes_code_or_spawns_processes():
    banned_calls = {"eval", "exec", "compile", "__import__"}
    banned_modules = {"subprocess", "os.system", "pty"}
    for path in PY_FILES:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in banned_calls, f"{path.name} calls {node.func.id}"
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = {a.name for a in node.names} | {getattr(node, "module", None) or ""}
                assert not names & banned_modules, f"{path.name} imports {names & banned_modules}"


def test_no_paid_api_sdk_clients():
    text = " ".join(p.read_text() for p in PY_FILES)
    for client in (
        "import anthropic",
        "import openai",
        "from anthropic",
        "from openai",
        "import boto3",
        "from google.cloud",
    ):
        assert client not in text


def test_workflow_does_no_io():
    """The workflow module may not touch the network, files, clock or randomness
    directly: every effect is an activity, so replay is deterministic."""
    tree = ast.parse(Path(workflow.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "asyncio", "hashlib", "datetime", "temporalio"}, imported


def test_models_import_nothing_from_arbiter():
    tree = ast.parse(Path(models.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("arbiter")
