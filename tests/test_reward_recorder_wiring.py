import json


class _StubGateProvider:
    def get_gate(self, role, candidate_hash):
        return None


class _StubGateway:
    def call(self, *args, **kwargs):
        raise AssertionError("not used in wiring test")


def _make_runtime(tmp_path):
    from agent_runtime.persistence import AgentStore
    from agent_runtime.runtime import AgentRuntime

    return AgentRuntime(
        llm_gateway=_StubGateway(),
        tool_registry=None,
        store=AgentStore(str(tmp_path / "wiring.db")),
        auto_checkpoint=False,
    )


def _role_graphs():
    from agent_runtime.graph import AgentGraph, NodeConfig

    graphs = {}
    for role in ("product", "architect", "dev", "qa", "deploy"):
        graph = AgentGraph(name=f"production-{role}")
        graph.add_node("start", NodeConfig(type="start", label="start"))
        graph.add_node("end", NodeConfig(type="end", label="end"))
        graph.add_edge("start", "end")
        graphs[role] = graph
    return graphs


def test_env_unset_no_recorder(tmp_path, monkeypatch):
    monkeypatch.delenv("FUSION_AS_REWARD_LOG", raising=False)
    runtime = _make_runtime(tmp_path)
    orchestrator = runtime.create_role_orchestrator(
        _role_graphs(), gate_provider=_StubGateProvider()
    )
    assert orchestrator._reward_recorder is None


def test_env_set_recorder_appends_jsonl(tmp_path, monkeypatch):
    reward_log = tmp_path / "rewards.jsonl"
    monkeypatch.setenv("FUSION_AS_REWARD_LOG", str(reward_log))
    runtime = _make_runtime(tmp_path)
    orchestrator = runtime.create_role_orchestrator(
        _role_graphs(), gate_provider=_StubGateProvider()
    )
    assert orchestrator._reward_recorder is not None
    record = {
        "component": "role_chain/qa",
        "verdict": "seal",
        "eval_context": {"role": "qa", "attempt_id": "a1"},
    }
    orchestrator._reward_recorder(record)
    orchestrator._reward_recorder(
        {"component": "role_chain/dev", "verdict": "reject", "eval_context": {}}
    )
    lines = reward_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["component"] == "role_chain/qa"


def test_recorder_survives_write_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AS_REWARD_LOG", str(tmp_path / "no-such-dir" / "r.jsonl"))
    runtime = _make_runtime(tmp_path)
    orchestrator = runtime.create_role_orchestrator(
        _role_graphs(), gate_provider=_StubGateProvider()
    )
    orchestrator._reward_recorder({"component": "role_chain/dev", "verdict": "seal"})


def test_restore_wires_recorder(tmp_path, monkeypatch):
    reward_log = tmp_path / "rewards.jsonl"
    monkeypatch.setenv("FUSION_AS_REWARD_LOG", str(reward_log))
    runtime = _make_runtime(tmp_path)
    orchestrator = runtime.restore_role_orchestrator(
        _role_graphs(), "exec-restore", gate_provider=_StubGateProvider()
    )
    assert orchestrator._reward_recorder is not None
