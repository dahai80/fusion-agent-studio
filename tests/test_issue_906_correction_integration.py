from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from agent_runtime.context import AgentContext, AgentEventType
from agent_runtime.correction_adapters import GraphCandidateAdapter, ToolGateAdapter
from agent_runtime.daemon_server import DaemonServer
from agent_runtime.evidence_correction import EvidenceCorrectionEngine, GateEvidence, hash_candidate
from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.persistence import AgentStore
from agent_runtime.runtime import AgentRuntime
from agent_runtime.safety import SafetyAction, SafetyVerdict
from agent_runtime.verifier import VerificationResult
from tools.base import BaseTool, ToolResult
from tools.registry import ToolRegistry


class NoInferenceClient:
    async def chat(self, **kwargs):
        raise AssertionError("correction adapter tests must not call a model")


class CorrectionGraphTool(BaseTool):
    name = "correction_graph"
    description = "Produce a deterministic correction payload"
    parameters = {"candidate": {"type": "string"}}

    def __init__(self):
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        candidate = kwargs["candidate"]
        payload = {
            "candidate": candidate,
            "tokens": 7,
            "turns": 2,
            "side_effects_reconciled": True,
        }
        return ToolResult(success=True, output=json.dumps(payload))


class ExactCandidateGate(BaseTool):
    name = "exact_gate"
    description = "Check exact candidate"
    parameters = {"candidate": {"type": "string"}}
    readonly = True

    def __init__(self):
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        return ToolResult(
            success=kwargs["candidate"] == "fixed",
            output="resolved" if kwargs["candidate"] == "fixed" else "still failing",
            error="" if kwargs["candidate"] == "fixed" else "still failing",
            metadata={"execution_id": "gate-run-1"},
        )


def correction_graph() -> AgentGraph:
    graph = AgentGraph(name="CorrectionGraph")
    graph.add_node("start", NodeConfig(type="start", label="start"))
    graph.add_node(
        "repair",
        NodeConfig(
            type="tool",
            label="repair",
            tool_name="correction_graph",
            tool_params={"candidate": "fixed", "result_var": "repair_result"},
        ),
    )
    graph.add_node("end", NodeConfig(type="end", label="end"))
    graph.add_edge("start", "repair")
    graph.add_edge("repair", "end")
    return graph


def original_failure(candidate="bad") -> GateEvidence:
    return GateEvidence(
        gate_id="exact_gate",
        candidate_hash=hash_candidate(candidate),
        execution_ref="before-1",
        passed=False,
        evidence_hash="before-evidence",
    )


async def test_graph_candidate_adapter_uses_runtime_and_preserves_checkpoint_path(tmp_path):
    store = AgentStore(str(tmp_path / "store.db"))
    registry = ToolRegistry()
    tool = CorrectionGraphTool()
    registry.register(tool)
    runtime = AgentRuntime(
        mlx_client=NoInferenceClient(),
        tool_registry=registry,
        store=store,
        auto_checkpoint=True,
    )
    adapter = GraphCandidateAdapter(runtime, correction_graph())
    produced = await adapter(
        task="repair",
        candidate="bad",
        evidence=[original_failure()],
        attempt_id="episode-1:attempt:1",
    )
    assert produced["candidate"] == "fixed"
    assert produced["tokens"] == 7
    assert produced["turns"] == 2
    assert produced["side_effects_reconciled"] is True
    assert tool.calls[0]["candidate"] == "fixed"
    session_id = produced["metadata"]["session_id"]
    assert session_id == "episode-1:attempt:1"
    checkpoints = store.list_checkpoints(session_id)
    assert checkpoints and checkpoints[0]["current_node_id"] == "repair"
    assert produced["metadata"]["checkpoint_count"] == len(checkpoints)


async def test_graph_candidate_adapter_does_not_declare_reconciliation_on_error():
    registry = ToolRegistry()
    registry.register(CorrectionGraphTool())
    runtime = AgentRuntime(NoInferenceClient(), registry)

    async def failed_execute(*args, **kwargs):
        yield SimpleNamespace(type=AgentEventType.ERROR, content="blocked repair", metadata={})

    runtime.execute_graph = failed_execute
    adapter = GraphCandidateAdapter(runtime, correction_graph())
    with pytest.raises(RuntimeError, match="blocked repair"):
        await adapter(
            task="repair",
            candidate="bad",
            evidence=[original_failure()],
            attempt_id="attempt-1",
        )


async def test_registered_gate_adapter_uses_funnel_and_binds_exact_candidate():
    registry = ToolRegistry()
    gate = ExactCandidateGate()
    registry.register(gate)
    runtime = AgentRuntime(NoInferenceClient(), registry)
    adapter = ToolGateAdapter(
        runtime,
        {"exact_gate": {"tool": "exact_gate", "required": True}},
        context=AgentContext(session_id="gate-session"),
    )
    evidence = await adapter(candidate="fixed", candidate_hash=hash_candidate("fixed"))
    assert len(evidence) == 1
    assert evidence[0].passed is True
    assert evidence[0].candidate_hash == hash_candidate("fixed")
    assert evidence[0].execution_ref == "gate-run-1"
    assert gate.calls[0]["candidate"] == "fixed"


async def test_gate_permission_denial_prevents_tool_execution():
    registry = ToolRegistry()
    gate = ExactCandidateGate()
    registry.register(gate)
    runtime = AgentRuntime(NoInferenceClient(), registry)
    runtime.tool_funnel.safety_gateway = SimpleNamespace(
        evaluate_action=lambda **kwargs: SafetyVerdict(
            action=SafetyAction.BLOCK,
            reason="unsafe correction gate",
            requires_approval=False,
        )
    )
    adapter = ToolGateAdapter(
        runtime,
        {"exact_gate": {"tool": "exact_gate", "required": True}},
        context=AgentContext(),
    )
    with pytest.raises(PermissionError, match="unsafe correction gate"):
        await adapter(candidate="fixed", candidate_hash=hash_candidate("fixed"))
    assert gate.calls == []


async def test_verify_correction_rpc_runs_graph_and_tool_episode(monkeypatch):
    monkeypatch.setenv("FUSION_AUTH_ENFORCE", "0")
    socket_path = f"/tmp/issue906-{uuid.uuid4().hex}.sock"
    server = DaemonServer(
        socket_path=socket_path,
        ws_port=0,
        cluster_port=0,
        http_port=0,
        store_path=socket_path + ".db",
    )
    await server.start()
    try:
        server._mlx_attach_enabled = False
        runtime = server._get_runtime()
        runtime.tools.register(CorrectionGraphTool())
        runtime.tools.register(ExactCandidateGate())
        dispatcher = next(
            item
            for item in server._sub_dispatchers
            if type(item).__name__ == "PlannerDispatcher"
        )
        reader, writer = await asyncio.open_unix_connection(socket_path)
        request = {
            "jsonrpc": "2.0",
            "id": "correction-1",
            "method": "verify.correct",
            "params": {
                "task": "repair exact gate failure",
                "original_candidate": "bad",
                "original_evidence": [original_failure().to_dict()],
                "graph": correction_graph().to_dict(),
                "gates": {"exact_gate": {"tool": "exact_gate", "required": True}},
                "decisive_gates": ["exact_gate"],
                "max_attempts": 1,
            },
        }
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        response = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        assert "error" not in response
        result = response["result"]
        assert result["outcome"] == "improved"
        assert result["first_pass_eligible"] is False
        assert result["deployment_authorized"] is False
        fetched = await dispatcher._handle_verify_episode({"episode_id": result["episode_id"]})
        assert fetched["episode"]["original"]["candidate"] == "bad"
        assert fetched["episode"]["attempts"][-1]["candidate"] == "fixed"
        revoked = await dispatcher._handle_verify_revoke({"episode_id": result["episode_id"]})
        assert revoked["revoked"] is True
    finally:
        await server.stop()


async def test_daemon_startup_reconciles_correction_without_replay(tmp_path, monkeypatch):
    db = str(tmp_path / "store.db")
    store = AgentStore(db)
    engine = EvidenceCorrectionEngine(store=store)
    started = engine.start(
        task="repair",
        original_candidate="bad",
        original_evidence=[original_failure()],
        required_gates=["exact_gate"],
        decisive_gates=["exact_gate"],
    )
    episode_id = started["episode_id"]
    server = DaemonServer(
        socket_path=f"/tmp/i906-{uuid.uuid4().hex}.sock",
        ws_port=0,
        cluster_port=0,
        http_port=0,
        store_path=db,
    )
    replay = []
    monkeypatch.setattr(server, "_reconcile_correction_episodes", lambda: replay.append(True) or 1)
    await server.start()
    assert replay == [True]
    await server.stop()
    reopened = AgentStore(db)
    persisted = reopened.get_correction_episode(episode_id)
    assert persisted["outcome"] == "inconclusive"


async def test_verify_node_correction_requires_explicit_deterministic_config():
    runtime = AgentRuntime(NoInferenceClient(), ToolRegistry())
    runtime.llm_gateway = SimpleNamespace(
        chat=lambda **kwargs: (_ for _ in ()).throw(AssertionError("no model expected"))
    )
    graph = AgentGraph(name="VerifyCorrection")
    graph.add_node("start", NodeConfig(type="start", label="start"))
    graph.add_node(
        "verify",
        NodeConfig(
            type="verify",
            label="verify",
            tool_params={
                "task": "repair",
                "output": "bad",
                "correction": {"enabled": True, "graph": correction_graph().to_dict()},
            },
        ),
    )
    graph.add_node("end", NodeConfig(type="end", label="end"))
    graph.add_edge("start", "verify")
    graph.add_edge("verify", "end")
    events = [event async for event in runtime.execute_graph(graph)]
    verify_event = next(event for event in events if event.type == AgentEventType.VERIFY)
    assert verify_event.metadata["correction"]["status"] == "error"
    assert "deterministic" in verify_event.metadata["correction"]["message"]


async def test_verify_node_runs_explicit_evidence_correction(tmp_path):
    store_path = str(tmp_path / "verify.db")
    registry = ToolRegistry()
    registry.register(CorrectionGraphTool())
    registry.register(ExactCandidateGate())
    runtime = AgentRuntime(NoInferenceClient(), registry, store=AgentStore(store_path))
    advisory = VerificationResult(
        passed=True,
        judgment="advisory_pass",
        confidence=0.9,
    )
    runtime.llm_gateway = SimpleNamespace()

    async def single_pass(self, **kwargs):
        calls.append(kwargs)
        return advisory

    calls = []

    from agent_runtime.verifier import VerificationEngine

    original_verify = VerificationEngine.verify
    VerificationEngine.verify = single_pass
    try:
        graph = AgentGraph(name="VerifyCorrection")
        graph.add_node("start", NodeConfig(type="start", label="start"))
        graph.add_node(
            "verify",
            NodeConfig(
                type="verify",
                label="verify",
                tool_params={
                    "task": "repair",
                    "output": "bad",
                    "correction": {
                        "enabled": True,
                        "graph": correction_graph().to_dict(),
                        "original_evidence": [original_failure().to_dict()],
                        "gates": {"exact_gate": {"tool": "exact_gate", "required": True}},
                        "decisive_gates": ["exact_gate"],
                        "max_attempts": 1,
                    },
                },
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="end"))
        graph.add_edge("start", "verify")
        graph.add_edge("verify", "end")
        events = [event async for event in runtime.execute_graph(graph)]
    finally:
        VerificationEngine.verify = original_verify
    verify_event = next(event for event in events if event.type == AgentEventType.VERIFY)
    correction = verify_event.metadata["correction"]
    assert correction["outcome"] == "improved"
    assert correction["deployment_authorized"] is False
    assert correction["first_pass_eligible"] is False
    assert len(calls) == 1
    persisted = AgentStore(store_path).get_correction_episode(correction["episode_id"])
    assert persisted["outcome"] == "improved"


async def test_daemon_correction_reconcile_stops_episode_without_candidate_adapter(tmp_path):
    db = str(tmp_path / "store.db")
    store = AgentStore(db)
    started = EvidenceCorrectionEngine(store=store).start(
        task="repair",
        original_candidate="bad",
        original_evidence=[original_failure()],
        required_gates=["exact_gate"],
        decisive_gates=["exact_gate"],
    )
    server = DaemonServer(
        socket_path=f"/tmp/i906-{uuid.uuid4().hex}.sock",
        ws_port=0,
        cluster_port=0,
        http_port=0,
        store_path=db,
    )
    assert server._reconcile_correction_episodes() == 1
    persisted = AgentStore(db).get_correction_episode(started["episode_id"])
    assert persisted["stop_reason"] == "restart_requires_side_effect_reconciliation"
    await server.stop()
