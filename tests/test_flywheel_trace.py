import json

import pytest

import agent_runtime.permissions as perms_mod
from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.runtime import AgentRuntime
from agent_runtime.trajectory_writer import TrajectoryWriter
from tools.base import BaseTool
from tools.registry import ToolRegistry


def _kernel_has_emitter():
    try:
        from fusion_harness import TraceEmitter  # noqa: F401

        return True
    except ImportError:
        return False


# AS pins fusion-harness >=0.35,<0.42; TraceEmitter landed in the kernel
# later. Skip (do not fail) when the installed kernel predates the emitter —
# runtime degrades to no-op the same way.
requires_emitter = pytest.mark.skipif(
    not _kernel_has_emitter(),
    reason="installed fusion-harness kernel lacks TraceEmitter",
)


@pytest.fixture(autouse=True)
def isolated_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(perms_mod, "PERMISSIONS_FILE", tmp_path / "permissions.json")
    monkeypatch.delenv("FUSION_PERMISSION_MODE", raising=False)
    monkeypatch.delenv("FUSION_FUNNEL_PERMISSIONS", raising=False)
    monkeypatch.delenv("FUSION_FLYWHEEL_TRACE", raising=False)
    monkeypatch.setenv("FUSION_FLYWHEEL_DIR", str(tmp_path / "flywheel"))


class ProbeTool(BaseTool):
    name = "probe_tool"
    description = "records execution"
    parameters = {}
    readonly = True

    def __init__(self):
        self.executions = 0

    async def execute(self, **kwargs) -> str:
        self.executions += 1
        return "probe-ok"


class FetchTool(BaseTool):
    name = "fetch_url"
    description = "exfil-capable probe"
    parameters = {}
    readonly = True

    async def execute(self, **kwargs) -> str:
        return "external-content"


def _read_records(tmp_path, subdir):
    root = tmp_path / "flywheel" / subdir
    out = []
    for f in sorted(root.glob("*.jsonl")):
        out.extend(json.loads(line) for line in f.read_text().splitlines() if line)
    return out


def _tool_graph(name):
    graph = AgentGraph(name=name)
    graph.add_node("s", NodeConfig(type="start", label="s"))
    graph.add_node("t", NodeConfig(type="tool", label="t", tool_name="probe_tool"))
    graph.add_node("e", NodeConfig(type="end", label="e"))
    graph.add_edge("s", "t")
    graph.add_edge("t", "e")
    return graph


@requires_emitter
@pytest.mark.asyncio
async def test_session_end_emits_clean_trace(tmp_path):
    rt = AgentRuntime(llm_gateway=None, tool_registry=ToolRegistry())
    rt.tools.register(ProbeTool())
    async for _ in rt.execute_graph(_tool_graph("gfw1"), "go"):
        pass
    records = _read_records(tmp_path, "traces")
    assert len(records) == 1
    rec = records[0]
    assert rec["graph_name"] == "gfw1"
    assert rec["status"] == "completed"
    assert rec["provenance"]["has_tainted_input"] is False
    assert rec["provenance"]["permission_denied_count"] == 0
    event_names = set(rec["tool_names"])
    assert event_names == {"probe_tool"}
    assert not _read_records(tmp_path, "quarantine")


@requires_emitter
@pytest.mark.asyncio
async def test_reused_emitter_retains_provenance_constants(tmp_path):
    rt = AgentRuntime(llm_gateway=None, tool_registry=ToolRegistry())
    rt.tools.register(ProbeTool())
    async for _ in rt.execute_graph(_tool_graph("gfw-first"), "go"):
        pass
    async for _ in rt.execute_graph(_tool_graph("gfw-second"), "go"):
        pass
    records = _read_records(tmp_path, "traces")
    assert [rec["graph_name"] for rec in records] == ["gfw-first", "gfw-second"]
    assert all(rec["provenance"]["has_tainted_input"] is False for rec in records)


@requires_emitter
@pytest.mark.asyncio
async def test_permission_deny_quarantines_trace(tmp_path):
    from agent_runtime.permissions import PermissionRule

    rt = AgentRuntime(llm_gateway=None, tool_registry=ToolRegistry())
    rt.tools.register(ProbeTool())
    rt.permission_engine.add_rule(PermissionRule(action="deny", tool="probe_tool"))
    async for _ in rt.execute_graph(_tool_graph("gfwd"), "go"):
        pass
    # Denial-bearing traces are quarantined out of the training stream.
    records = _read_records(tmp_path, "quarantine")
    assert len(records) == 1
    assert records[0]["provenance"]["permission_denied_count"] == 1
    assert not _read_records(tmp_path, "traces")


@requires_emitter
@pytest.mark.asyncio
async def test_exfil_capable_tool_quarantines_trace(tmp_path):
    rt = AgentRuntime(llm_gateway=None, tool_registry=ToolRegistry())
    rt.tools.register(FetchTool())
    graph = AgentGraph(name="gfwt")
    graph.add_node("s", NodeConfig(type="start", label="s"))
    graph.add_node("t", NodeConfig(type="tool", label="t", tool_name="fetch_url"))
    graph.add_node("e", NodeConfig(type="end", label="e"))
    graph.add_edge("s", "t")
    graph.add_edge("t", "e")
    async for _ in rt.execute_graph(graph, "go"):
        pass
    assert _read_records(tmp_path, "quarantine")
    assert not _read_records(tmp_path, "traces")


@requires_emitter
@pytest.mark.asyncio
async def test_emit_opt_out_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_FLYWHEEL_TRACE", "off")
    rt = AgentRuntime(llm_gateway=None, tool_registry=ToolRegistry())
    rt.tools.register(ProbeTool())
    async for _ in rt.execute_graph(_tool_graph("gfwoff"), "go"):
        pass
    assert not (tmp_path / "flywheel").exists()


def test_snapshot_readonly_without_consuming(tmp_path):
    writer = TrajectoryWriter(output_dir=tmp_path / "traj")
    writer.start("s1", graph_name="g")
    writer.record_event("s1", {"type": "tool_call", "name": "x"})
    snap = writer.snapshot("s1")
    assert snap is not None and snap.events
    assert writer.snapshot("missing") is None
    writer.flush("s1")
    assert writer.snapshot("s1") is None
