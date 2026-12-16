import json

import pytest

from agent_runtime.context import AgentEvent, AgentEventType
from agent_runtime.handoff_contracts import HandoffValidationError
from agent_runtime.persistence import AgentStore
from agent_runtime.role_orchestrator import AgentRuntimeRoleExecutor, RoleOrchestrator
from agent_runtime.runtime import AgentRuntime
from tests.test_issue_905_integration import (
    _arch_payload,
    _deploy_payload,
    _dev_payload,
    _GateProvider,
    _prd_payload,
    _ProductionExecutor,
    _qa_payload,
    _role_graph,
    _RuntimeGateway,
)
from tools.registry import ToolRegistry


@pytest.mark.asyncio
async def test_orchestrator_rejects_cross_order_transition():
    orch = RoleOrchestrator()
    await orch.run_role(
        executor=_ProductionExecutor(_prd_payload),
        role="product", order_id="o1", operation_key="op", execution_id="e1",
    )
    with pytest.raises(HandoffValidationError, match="different order"):
        await orch.run_role(
            executor=_ProductionExecutor(_arch_payload),
            role="architect", order_id="o2", operation_key="op", execution_id="e1",
        )


@pytest.mark.asyncio
async def test_payload_order_must_match_bound_order():
    orch = RoleOrchestrator()
    with pytest.raises(HandoffValidationError, match="payload order mismatch"):
        await orch.run_role(
            executor=_ProductionExecutor(lambda role, order, rev: _prd_payload(role, "other", rev)),
            role="product", order_id="o1", operation_key="op", execution_id="e1",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("gate_ids", [[" "], ["g1", "g1"], ["g1", None]])
async def test_qa_rejects_blank_duplicate_or_invalid_gate_ids(gate_ids):
    orch = RoleOrchestrator(gate_provider=_GateProvider())
    for role, fn in (("product", _prd_payload), ("architect", _arch_payload), ("dev", _dev_payload)):
        await orch.run_role(
            executor=_ProductionExecutor(fn), role=role, order_id="o1",
            operation_key="op", execution_id="e1",
        )
    orch._gate_provider.gate_execution_ids = lambda **kwargs: gate_ids
    with pytest.raises(HandoffValidationError, match="gate evidence"):
        await orch.run_role(
            executor=_ProductionExecutor(_qa_payload), role="qa", order_id="o1",
            operation_key="op", execution_id="e1",
        )


def test_production_factory_requires_authoritative_gate_provider():
    runtime = AgentRuntime(llm_gateway=_RuntimeGateway([]), tool_registry=ToolRegistry())
    with pytest.raises(ValueError, match="gate_provider"):
        runtime.create_role_orchestrator({})


@pytest.mark.asyncio
async def test_runtime_executor_uses_result_and_requires_successful_end():
    payload = _prd_payload("product", "o1", 1)
    runtime = AgentRuntime(llm_gateway=_RuntimeGateway([payload]), tool_registry=ToolRegistry())
    graph = _role_graph("product")
    captured = []
    original_execute = runtime.execute_graph

    async def capture_execute(graph, initial_input, context):
        captured.append(context)
        async for event in original_execute(graph, initial_input, context=context):
            yield event

    runtime.execute_graph = capture_execute
    executor = AgentRuntimeRoleExecutor(runtime, {"product": graph})
    result = await executor.execute(
        role="product", order_id="o1", upstream=None, attempt_index=1, candidate_revision=1,
        execution_id="e1", attempt_id="attempt-unique-1",
    )
    assert result == payload
    session_id = captured[0].session_id
    assert "o1" in session_id and "product" in session_id and ":1:1:" in session_id

    class _LateThinkRuntime:
        async def execute_graph(self, graph, initial_input, context):
            yield AgentEvent(type=AgentEventType.RESULT, content=json.dumps(payload))
            yield AgentEvent(type=AgentEventType.THINK, content="late reasoning")
            yield AgentEvent(type=AgentEventType.RESULT, content="late unrelated result")
            yield AgentEvent(type=AgentEventType.END, metadata={"stop_reason": "end_turn"})

    assert await AgentRuntimeRoleExecutor(
        _LateThinkRuntime(), {"product": graph}
    ).execute(
        role="product", order_id="o1", upstream=None, attempt_index=1, candidate_revision=1,
        execution_id="e1", attempt_id="attempt-unique-1",
    ) == payload

    class _NoEndRuntime:
        async def execute_graph(self, graph, initial_input, context):
            yield AgentEvent(type=AgentEventType.RESULT, content=json.dumps(payload))

    with pytest.raises(HandoffValidationError, match="successful terminal"):
        await AgentRuntimeRoleExecutor(_NoEndRuntime(), {"product": graph}).execute(
            role="product", order_id="o1", upstream=None, attempt_index=1, candidate_revision=1,
            execution_id="e1", attempt_id="attempt-unique-1",
        )


@pytest.mark.asyncio
async def test_production_role_graph_cannot_bypass_gate_provider():
    store = AgentStore(":memory:")
    runtime = AgentRuntime(
        llm_gateway=_RuntimeGateway(
            [
                _prd_payload("product", "o1", 1),
                _arch_payload("architect", "o1", 2),
                _dev_payload("dev", "o1", 3),
                _qa_payload("qa", "o1", 4),
            ]
        ),
        tool_registry=ToolRegistry(),
        store=store,
    )
    orch = runtime.create_role_orchestrator(
        {role: _role_graph(role) for role in ("product", "architect", "dev", "qa")},
        gate_provider=_GateProvider(),
    )
    for role in ("product", "architect", "dev"):
        await orch.run_role(
            role=role, order_id="o1", operation_key="op", execution_id="e1",
        )
    with pytest.raises(HandoffValidationError, match="gate evidence mismatch"):
        await orch.run_role(
            role="qa", order_id="o1", operation_key="op", execution_id="e1",
            gate_ids=["self_reported_gate"],
        )


@pytest.mark.asyncio
async def test_checkpoint_failure_does_not_mask_primary_outcome(tmp_path):
    class _FailingStore:
        def save_checkpoint(self, **kwargs):
            raise OSError("disk full")

    orch = RoleOrchestrator(store=_FailingStore())
    attempt = await orch.run_role(
        executor=_ProductionExecutor(_prd_payload), role="product", order_id="o1",
        operation_key="op", execution_id="e1",
    )
    assert attempt.candidate_hash
    with pytest.raises(HandoffValidationError, match="stale revision"):
        await orch.run_role(
            executor=_ProductionExecutor(_arch_payload), role="architect", order_id="o1",
            operation_key="op", execution_id="e1", candidate_revision=0,
        )


@pytest.mark.asyncio
async def test_operation_keys_with_colons_survive_restore(tmp_path):
    store = AgentStore(str(tmp_path / "keys.db"))
    orch = RoleOrchestrator(store=store)
    await orch.run_role(
        executor=_ProductionExecutor(_prd_payload), role="product", order_id="order:west",
        operation_key="op:part:1", execution_id="e1",
    )
    restored = RoleOrchestrator.restore(store, session_id="e1")
    snapshot = restored.snapshot()
    assert snapshot["keyed_attempts"][0]["order_id"] == "order:west"
    assert snapshot["keyed_attempts"][0]["operation_key"] == "op:part:1"
    with pytest.raises(HandoffValidationError, match="duplicate operation_key"):
        await restored.run_role(
            executor=_ProductionExecutor(
                lambda role, order, rev: {**_prd_payload(role, order, rev), "title": "changed"}
            ),
            role="product", order_id="order:west", operation_key="op:part:1", execution_id="e1",
        )


@pytest.mark.asyncio
async def test_upstream_correction_keeps_history_and_invalidates_descendants(tmp_path):
    store = AgentStore(str(tmp_path / "history.db"))
    orch = RoleOrchestrator(store=store, gate_provider=_GateProvider())
    for role, fn in (
        ("product", _prd_payload), ("architect", _arch_payload), ("dev", _dev_payload),
        ("qa", _qa_payload), ("deploy", _deploy_payload),
    ):
        await orch.run_role(
            executor=_ProductionExecutor(fn), role=role, order_id="o1",
            operation_key="op", execution_id="e1",
        )
    old_product = orch.get_sealed("product")
    old_architect = orch.get_sealed("architect")
    corrected = await orch.run_role(
        executor=_ProductionExecutor(
            lambda role, order, rev: {**_prd_payload(role, order, rev), "title": "Corrected export"}
        ),
        role="product", order_id="o1", operation_key="op", execution_id="e1", attempt_index=2,
    )
    assert corrected.candidate_revision > old_product.candidate_revision
    assert orch.get_sealed("architect") is None
    assert orch.get_sealed("deploy") is None
    assert len(orch.snapshot()["attempts"]) == 6
    restored = RoleOrchestrator.restore(store, session_id="e1")
    assert len(restored.snapshot()["attempts"]) == 6
    assert restored.get_sealed("architect") is None
    assert restored.get_sealed("product").candidate_hash == corrected.candidate_hash
    assert old_architect.attempt_id != corrected.attempt_id


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["{bad json", "[]", "null"])
async def test_malformed_restore_raises_handoff_validation_error(tmp_path, state):
    store = AgentStore(str(tmp_path / "bad.db"))
    cp = store.save_checkpoint(
        graph_id="five-role", session_id="e1", node_id="role_orchestrator", state={},
    )
    store._conn.execute("UPDATE checkpoints SET context_json=? WHERE id=?", (state, cp))
    store._conn.commit()
    with pytest.raises(HandoffValidationError, match="snapshot"):
        RoleOrchestrator.restore(store, session_id="e1")
