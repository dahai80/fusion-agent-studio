import json

import pytest

from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.handoff_contracts import HandoffValidationError
from agent_runtime.llm_gateway import GatewayResponse
from agent_runtime.role_orchestrator import RoleOrchestrator
from agent_runtime.runtime import AgentRuntime
from tools.registry import ToolRegistry


class _RecordingTrajectory:
    def __init__(self):
        self.events = []

    def record_event(self, session_id, event):
        self.events.append({"session": session_id, **event})


class _ProductionExecutor:
    # Returns real role payloads while retaining upstream for assertions.

    def __init__(self, payload_fn, expected_upstream=None):
        self._payload_fn = payload_fn
        self.expected_upstream = expected_upstream
        self.seen_upstream = None

    async def execute(
        self, *, role, order_id, upstream, attempt_index, candidate_revision,
        execution_id, attempt_id,
    ):
        self.seen_upstream = upstream
        if self.expected_upstream is not None:
            assert upstream == self.expected_upstream, (
                f"upstream mismatch: expected {self.expected_upstream}, got {upstream}"
            )
        return self._payload_fn(role, order_id, candidate_revision)


def _prd_payload(role, order_id, _rev):
    return {
        "order_id": order_id,
        "title": "Add export feature",
        "requirements": [
            {"id": "R1", "title": "Export CSV"},
            {"id": "R2", "title": "Export JSON"},
        ],
        "acceptance_criteria": ["file written"],
    }


def _arch_payload(role, order_id, _rev):
    return {
        "order_id": order_id,
        "components": [
            {"name": "exporter", "kind": "module", "responsibility": "writes files"}
        ],
        "data_flow": "ui -> exporter -> disk",
        "tech_stack": ["python"],
    }


def _dev_payload(role, order_id, _rev):
    return {
        "order_id": order_id,
        "files_changed": [{"path": "exporter.py", "change": "add"}],
        "test_files": ["tests/test_exporter.py"],
        "diff_summary": "adds exporter module",
    }


def _qa_payload(role, order_id, _rev):
    return {
        "order_id": order_id,
        "results": [{"name": "test_export", "outcome": "passed", "duration_ms": 5}],
        "pass_rate": 1.0,
    }


def _deploy_payload(role, order_id, _rev):
    return {"order_id": order_id, "status": "deployed", "endpoint": "/export"}


@pytest.mark.asyncio
async def test_e2e_five_role_pipeline_through_orchestrator():
    # End-to-end: every role transition invokes HandoffChain seal/admit.
    traj = _RecordingTrajectory()
    orch = RoleOrchestrator(trajectory=traj)

    ex_product = _ProductionExecutor(_prd_payload)
    await orch.run_role(
        executor=ex_product, role="product", order_id="o1", operation_key="op1",
        execution_id="exec1", candidate_revision=1,
    )

    ex_arch = _ProductionExecutor(_arch_payload)
    await orch.run_role(
        executor=ex_arch, role="architect", order_id="o1", operation_key="op1",
        execution_id="exec1", candidate_revision=2,
    )

    ex_dev = _ProductionExecutor(_dev_payload)
    await orch.run_role(
        executor=ex_dev, role="dev", order_id="o1", operation_key="op1",
        execution_id="exec1", candidate_revision=3,
    )

    ex_qa = _ProductionExecutor(_qa_payload)
    await orch.run_role(
        executor=ex_qa, role="qa", order_id="o1", operation_key="op1",
        execution_id="exec1", candidate_revision=4, gate_ids=["gate_qa"],
    )

    ex_deploy = _ProductionExecutor(_deploy_payload)
    await orch.run_role(
        executor=ex_deploy, role="deploy", order_id="o1", operation_key="op1",
        execution_id="exec1", candidate_revision=5, gate_ids=["gate_qa"],
    )

    # every transition emitted sealed events
    sealed_events = [e for e in traj.events if e["type"] == "handoff_sealed"]
    admitted_events = [e for e in traj.events if e["type"] == "handoff_admitted"]
    assert len(sealed_events) == 5
    assert len(admitted_events) == 4  # product has no upstream admit

    # each sealed event carries the envelope
    for ev in sealed_events:
        assert "envelope" in ev
        env = ev["envelope"]
        assert env["schema_version"] == "handoff.v2"
        assert env["contract_version"] == "five-role.v2"
        assert env["execution_id"] == "exec1"
        assert env["order_id"] == "o1"
        assert env["operation_key"] == "op1"

    # final snapshot has all 5 sealed artifacts
    snap = orch.snapshot()
    assert set(snap["sealed"].keys()) == {"product", "architect", "dev", "qa", "deploy"}
    # deploy carries gate_execution_ids in its sealed envelope
    assert "gate_execution_ids" in sealed_events[-1]["envelope"]
    assert sealed_events[-1]["envelope"]["gate_execution_ids"] == ["gate_qa"]


@pytest.mark.asyncio
async def test_negative_wrong_upstream_hash_via_tampered_prd():
    # Architect payload with mismatched prd_hash must be rejected at admit.
    orch = RoleOrchestrator()
    await orch.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product", order_id="o1", operation_key="op1", execution_id="e1",
        candidate_revision=1,
    )

    def _tampered_arch_payload(role, order_id, rev):
        payload = _arch_payload(role, order_id, rev)
        payload["prd_hash"] = "0" * 64
        return payload

    with pytest.raises(HandoffValidationError) as exc:
        await orch.run_role(
            executor=_ProductionExecutor(_tampered_arch_payload),
            role="architect", order_id="o1", operation_key="op1", execution_id="e1",
            candidate_revision=2,
        )
    assert "hash mismatch" in str(exc.value)


@pytest.mark.asyncio
async def test_negative_stale_candidate_revision():
    # Candidate revision must be strictly greater than upstream.
    orch = RoleOrchestrator()
    await orch.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product", order_id="o1", operation_key="op1", execution_id="e1",
        candidate_revision=10,
    )
    with pytest.raises(HandoffValidationError) as exc:
        await orch.run_role(
            executor=_ProductionExecutor(_arch_payload),
            role="architect", order_id="o1", operation_key="op1", execution_id="e1",
            candidate_revision=5,
        )
    assert "stale revision" in str(exc.value)


@pytest.mark.asyncio
async def test_negative_missing_gate_evidence():
    # QA and deploy require exact deterministic gate execution IDs.
    orch = RoleOrchestrator()
    for role, fn in (
        ("product", _prd_payload),
        ("architect", _arch_payload),
        ("dev", _dev_payload),
    ):
        await orch.run_role(
            executor=_ProductionExecutor(fn), role=role, order_id="o1",
            operation_key="op1", execution_id="e1",
        )
    with pytest.raises(HandoffValidationError) as exc:
        await orch.run_role(
            executor=_ProductionExecutor(_qa_payload),
            role="qa", order_id="o1", operation_key="op1", execution_id="e1",
        )
    assert "gate evidence" in str(exc.value)

    await orch.run_role(
        executor=_ProductionExecutor(_qa_payload),
        role="qa", order_id="o1", operation_key="op1", execution_id="e1",
        gate_ids=["gate_qa"],
    )
    with pytest.raises(HandoffValidationError) as exc:
        await orch.run_role(
            executor=_ProductionExecutor(_deploy_payload),
            role="deploy", order_id="o1", operation_key="op1", execution_id="e1",
            gate_ids=["gate_unmatched"],
        )
    assert "gate evidence mismatch" in str(exc.value)


@pytest.mark.asyncio
async def test_negative_schema_version_mismatch_on_restore(tmp_path):
    # Restore rejects an unknown schema version.
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "s.db"))
    store.save_checkpoint(
        graph_id="five-role", session_id="s1",
        node_id="role_orchestrator",
        state={"schema_version": "future.v99", "sealed": {"product": {"attempt_id": "x"}}},
    )
    with pytest.raises(HandoffValidationError) as exc:
        RoleOrchestrator.restore(store, session_id="s1")
    assert "schema_version" in str(exc.value)


@pytest.mark.asyncio
async def test_correction_creates_new_chain():
    # Correction creates a new attempt, revision, and hash.
    orch = RoleOrchestrator()
    first = await orch.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product", order_id="o1", operation_key="op1", execution_id="e1",
        candidate_revision=1,
    )
    first_hash = first.candidate_hash
    first_attempt = first.attempt_id
    first_sealed = dict(first.sealed)

    corrected = await orch.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product", order_id="o1", operation_key="op1", execution_id="e1",
        attempt_index=2, candidate_revision=2,
    )
    assert corrected.attempt_id != first_attempt
    assert corrected.candidate_revision == 2
    assert corrected.candidate_hash != first_hash
    assert first.sealed == first_sealed


@pytest.mark.asyncio
async def test_restart_replay_produces_identical_decisions(tmp_path):
    # Restored upstream artifacts still pass admission without drift.
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "s.db"))
    orch = RoleOrchestrator()
    await orch.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product", order_id="o1", operation_key="op1", execution_id="e1",
        candidate_revision=1,
    )
    await orch.run_role(
        executor=_ProductionExecutor(_arch_payload),
        role="architect", order_id="o1", operation_key="op1", execution_id="e1",
        candidate_revision=2,
    )
    orch.persist(store, session_id="sess")

    # new orchestrator instance, restored from disk
    restored = RoleOrchestrator.restore(store, session_id="sess")
    await restored.run_role(
        executor=_ProductionExecutor(_dev_payload),
        role="dev", order_id="o1", operation_key="op1", execution_id="e2",
        candidate_revision=3,
    )
    assert restored.get_sealed("dev") is not None
    assert restored.get_sealed("architect").sealed == orch.get_sealed("architect").sealed


class _RuntimeGateway:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        return GatewayResponse(
            content=json.dumps(self.payloads.pop(0)),
            finish_reason="stop",
            model="deterministic-test-model",
        )


def _role_graph(role):
    graph = AgentGraph(name=f"production-{role}")
    graph.add_node("start", NodeConfig(type="start", label="start"))
    graph.add_node(
        "role",
        NodeConfig(
            type="llm",
            label=role,
            model="deterministic-test-model",
            disable_tools=True,
            system_prompt="Return only the role handoff JSON object.",
        ),
    )
    graph.add_node("end", NodeConfig(type="end", label="end"))
    graph.add_edge("start", "role")
    graph.add_edge("role", "end")
    return graph


@pytest.mark.asyncio
async def test_production_agent_runtime_pipeline_funnels_permissions_and_recovery(
    tmp_path, monkeypatch
):
    # Real AgentRuntime path with no injected role executor.
    from agent_runtime.persistence import AgentStore

    monkeypatch.setenv("FUSION_SESSION_EVENT_LOG", "off")
    payloads = [
        _prd_payload("product", "o-prod", 1),
        _arch_payload("architect", "o-prod", 2),
        _dev_payload("dev", "o-prod", 3),
        _qa_payload("qa", "o-prod", 4),
        _deploy_payload("deploy", "o-prod", 5),
    ]
    gateway = _RuntimeGateway(payloads)
    store = AgentStore(str(tmp_path / "production.db"))
    runtime = AgentRuntime(
        llm_gateway=gateway,
        tool_registry=ToolRegistry(),
        store=store,
        auto_checkpoint=True,
    )
    trajectory = _RecordingTrajectory()
    provider = _GateProvider()
    roles = ("product", "architect", "dev", "qa", "deploy")
    orchestrator = runtime.create_role_orchestrator(
        {role: _role_graph(role) for role in roles},
        trajectory=trajectory,
        gate_provider=provider,
    )

    for revision, role in enumerate(roles, start=1):
        await orchestrator.run_role(
            role=role,
            order_id="o-prod",
            operation_key="delivery-1",
            execution_id="exec-prod",
            candidate_revision=revision,
        )

    assert len(gateway.calls) == 5
    assert len(provider.calls) == 1
    assert provider.calls[0]["candidate_hash"] == orchestrator.get_sealed("qa").candidate_hash
    assert all(call.get("model") == "deterministic-test-model" for call in gateway.calls)
    assert runtime.permission_engine is not None
    assert runtime.tool_funnel is not None
    assert runtime.llm_funnel is not None
    assert [e["type"] for e in trajectory.events].count("handoff_sealed") == 5
    assert [e["type"] for e in trajectory.events].count("handoff_admitted") == 4
    qa_sealed = next(
        e for e in trajectory.events
        if e["type"] == "handoff_sealed" and e["role"] == "qa"
    )
    assert qa_sealed["envelope"]["gate_execution_ids"] == [
        f"verify_{orchestrator.get_sealed('qa').candidate_hash[:12]}"
    ]
    deploy_sealed = next(
        e for e in trajectory.events
        if e["type"] == "handoff_sealed" and e["role"] == "deploy"
    )
    assert deploy_sealed["envelope"]["gate_execution_ids"] == qa_sealed["envelope"][
        "gate_execution_ids"
    ]
    assert deploy_sealed["envelope"]["upstream_hash"] == qa_sealed["candidate_hash"]

    recovery_gateway = _RuntimeGateway([_deploy_payload("deploy", "o-prod", 6)])
    recovery_runtime = AgentRuntime(
        llm_gateway=recovery_gateway,
        tool_registry=ToolRegistry(),
        store=store,
        auto_checkpoint=True,
    )
    restored = recovery_runtime.restore_role_orchestrator(
        {role: _role_graph(role) for role in roles},
        execution_id="exec-prod",
        trajectory=trajectory,
        gate_provider=provider,
    )
    assert set(restored.snapshot()["sealed"]) == set(roles)
    assert restored.get_sealed("deploy").sealed == orchestrator.get_sealed("deploy").sealed
    assert restored.snapshot()["transitions"] == orchestrator.snapshot()["transitions"]
    correction = await restored.run_role(
        role="deploy",
        order_id="o-prod",
        operation_key="delivery-1",
        execution_id="exec-prod",
        attempt_index=2,
        candidate_revision=6,
    )
    assert correction.attempt_index == 2
    assert len(recovery_gateway.calls) == 1
    replayed = RoleOrchestrator.restore(store, session_id="exec-prod")
    assert replayed.get_sealed("deploy").candidate_hash == correction.candidate_hash
    assert replayed.snapshot()["transitions"] == restored.snapshot()["transitions"]


@pytest.mark.asyncio
async def test_rejected_transition_is_persisted_and_replayed(tmp_path):
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "rejected.db"))
    trajectory = _RecordingTrajectory()
    orchestrator = RoleOrchestrator(store=store, trajectory=trajectory)
    await orchestrator.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product", order_id="o1", operation_key="op1", execution_id="e1",
    )
    with pytest.raises(HandoffValidationError):
        await orchestrator.run_role(
            executor=_ProductionExecutor(_arch_payload),
            role="architect", order_id="o1", operation_key="op1", execution_id="e1",
            candidate_revision=0,
        )
    restored = RoleOrchestrator.restore(store, session_id="e1")
    rejected = [e for e in restored.snapshot()["transitions"] if e["type"] == "handoff_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["role"] == "architect"
    assert rejected[0]["errors"][0]["loc"] == ["candidate_revision"]
    assert any(e["type"] == "handoff_rejected" for e in trajectory.events)


class _GateProvider:
    def __init__(self):
        self.calls = []
        self.gates_by_hash = {}

    def gate_execution_ids(self, *, order_id, role, candidate_hash):
        self.calls.append(
            {"order_id": order_id, "role": role, "candidate_hash": candidate_hash}
        )
        return list(
            self.gates_by_hash.get(
                candidate_hash, [f"verify_{candidate_hash[:12]}"]
            )
        )


@pytest.mark.asyncio
async def test_executor_receives_defensive_upstream_copy(tmp_path):
    from agent_runtime.persistence import AgentStore

    class _MutatingExecutor:
        async def execute(self, *, upstream, **kwargs):
            upstream["title"] = "tampered in role graph"
            upstream["spec_hash"] = "0" * 64
            return _arch_payload("architect", "o1", 2)

    store = AgentStore(str(tmp_path / "immutable.db"))
    orchestrator = RoleOrchestrator(store=store)
    product = await orchestrator.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product",
        order_id="o1",
        operation_key="op1",
        execution_id="e1",
    )
    original = dict(product.sealed)
    architect = await orchestrator.run_role(
        executor=_MutatingExecutor(),
        role="architect",
        order_id="o1",
        operation_key="op1",
        execution_id="e1",
    )
    assert architect.sealed["prd_hash"] == original["spec_hash"]
    assert product.sealed == original
    restored = RoleOrchestrator.restore(store, session_id="e1")
    assert restored.get_sealed("product").sealed == original
    assert restored.get_sealed("architect") is not None


@pytest.mark.asyncio
async def test_gate_provider_binds_exact_candidate_and_deploy_reuses_qa_evidence():
    provider = _GateProvider()
    trajectory = _RecordingTrajectory()
    orchestrator = RoleOrchestrator(gate_provider=provider, trajectory=trajectory)
    for role, payload_fn in (
        ("product", _prd_payload),
        ("architect", _arch_payload),
        ("dev", _dev_payload),
        ("qa", _qa_payload),
        ("deploy", _deploy_payload),
    ):
        if role == "qa":
            from agent_runtime.handoff_contracts import HandoffChain, canonical_hash

            sealed = HandoffChain().seal(
                "qa",
                {
                    **_qa_payload("qa", "o1", 4),
                    "code_hash": orchestrator.get_sealed("dev").sealed["diff_hash"],
                },
            )
            candidate_hash = canonical_hash(
                {"role": "qa", "payload": sealed, "candidate_revision": 4}
            )
            provider.gates_by_hash[candidate_hash] = ["gate_qa_exact"]
        attempt = await orchestrator.run_role(
            executor=_ProductionExecutor(payload_fn),
            role=role,
            order_id="o1",
            operation_key="op1",
            execution_id="e1",
        )
        if role == "qa":
            assert [call["candidate_hash"] for call in provider.calls] == [
                attempt.candidate_hash
            ]

    sealed_events = [e for e in trajectory.events if e["type"] == "handoff_sealed"]
    assert sealed_events[-2]["envelope"]["gate_execution_ids"] == ["gate_qa_exact"]
    assert sealed_events[-1]["envelope"]["gate_execution_ids"] == ["gate_qa_exact"]
    assert sealed_events[-1]["envelope"]["upstream_hash"] == sealed_events[-2][
        "candidate_hash"
    ]


@pytest.mark.asyncio
async def test_deploy_rejects_unmatched_gate_ids():
    orchestrator = RoleOrchestrator()
    for role, payload_fn in (
        ("product", _prd_payload),
        ("architect", _arch_payload),
        ("dev", _dev_payload),
        ("qa", _qa_payload),
    ):
        await orchestrator.run_role(
            executor=_ProductionExecutor(payload_fn),
            role=role,
            order_id="o1",
            operation_key="op1",
            execution_id="e1",
            gate_ids=["gate_qa"] if role == "qa" else None,
        )
    with pytest.raises(HandoffValidationError) as exc:
        await orchestrator.run_role(
            executor=_ProductionExecutor(_deploy_payload),
            role="deploy",
            order_id="o1",
            operation_key="op1",
            execution_id="e1",
            gate_ids=["gate_other"],
        )
    assert "gate evidence mismatch" in str(exc.value)


@pytest.mark.asyncio
async def test_restore_rejects_tampered_sealed_artifact(tmp_path):
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "tampered.db"))
    orchestrator = RoleOrchestrator(store=store)
    attempt = await orchestrator.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product",
        order_id="o1",
        operation_key="op1",
        execution_id="e1",
    )
    checkpoint = store.load_latest_checkpoint(session_id="e1", graph_id="five-role")
    state = json.loads(checkpoint.context_json)
    state["sealed"]["product"]["sealed"]["title"] = "tampered"
    assert attempt.candidate_hash
    store.save_checkpoint(
        graph_id="five-role",
        session_id="e1",
        node_id="role_orchestrator",
        state=state,
    )
    with pytest.raises(HandoffValidationError) as exc:
        RoleOrchestrator.restore(store, session_id="e1")
    assert "hash mismatch" in str(exc.value)
