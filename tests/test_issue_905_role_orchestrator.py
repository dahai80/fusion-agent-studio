import pytest

from agent_runtime.handoff_contracts import HandoffValidationError
from agent_runtime.role_orchestrator import (
    RoleOrchestrator,
)


class _FakeExecutor:
    def __init__(self, payloads):
        self._payloads = dict(payloads)
        self.calls = []

    async def execute(
        self, *, role, order_id, upstream, attempt_index, candidate_revision,
        execution_id, attempt_id,
    ):
        self.calls.append(
            {
                "role": role,
                "order_id": order_id,
                "upstream": upstream,
                "attempt_index": attempt_index,
                "candidate_revision": candidate_revision,
            }
        )
        return dict(self._payloads[role])


class _FakeTrajectory:
    def __init__(self):
        self.events = []

    def record_event(self, session_id, event):
        self.events.append((session_id, event))


def _payloads():
    return {
        "product": {
            "order_id": "o1",
            "title": "Add export",
            "requirements": [{"id": "R1", "title": "Export CSV"}],
            "acceptance_criteria": ["file written"],
        },
        "architect": {
            "order_id": "o1",
            "components": [{"name": "exporter", "kind": "module", "responsibility": "writes"}],
            "data_flow": "ui -> disk",
            "tech_stack": ["python"],
        },
        "dev": {
            "order_id": "o1",
            "files_changed": [{"path": "x.py", "change": "add"}],
            "test_files": ["t.py"],
            "diff_summary": "adds",
        },
        "qa": {
            "order_id": "o1",
            "results": [{"name": "t", "outcome": "passed"}],
            "pass_rate": 1.0,
        },
        "deploy": {"order_id": "o1", "status": "deployed"},
    }


@pytest.mark.asyncio
async def test_full_pipeline_seals_all_roles():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    for role in ("product", "architect", "dev"):
        await orch.run_role(
            executor=ex, role=role, order_id="o1", operation_key="k", execution_id="e1"
        )
    await orch.run_role(
        executor=ex, role="qa", order_id="o1", operation_key="k", execution_id="e1",
        gate_ids=["g1"],
    )
    await orch.run_role(
        executor=ex, role="deploy", order_id="o1", operation_key="k", execution_id="e1",
        gate_ids=["g1"],
    )
    assert orch.get_sealed("deploy") is not None
    snap = orch.snapshot()
    assert len(snap["sealed"]) == 5


@pytest.mark.asyncio
async def test_admit_called_before_next_role():
    traj = _FakeTrajectory()
    orch = RoleOrchestrator(trajectory=traj)
    ex = _FakeExecutor(_payloads())
    await orch.run_role(executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1")
    await orch.run_role(executor=ex, role="architect", order_id="o1", operation_key="k", execution_id="e1")
    kinds = [e[1]["type"] for e in traj.events]
    assert "handoff_sealed" in kinds
    assert "handoff_admitted" in kinds


@pytest.mark.asyncio
async def test_missing_upstream_rejected():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    with pytest.raises(HandoffValidationError) as exc:
        await orch.run_role(
            executor=ex, role="dev", order_id="o1", operation_key="k", execution_id="e1"
        )
    assert "missing upstream" in str(exc.value)


@pytest.mark.asyncio
async def test_deploy_requires_gate_evidence():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    for role in ("product", "architect", "dev"):
        await orch.run_role(
            executor=ex, role=role, order_id="o1", operation_key="k", execution_id="e1"
        )
    await orch.run_role(
        executor=ex, role="qa", order_id="o1", operation_key="k", execution_id="e1",
        gate_ids=["g1"],
    )
    with pytest.raises(HandoffValidationError) as exc:
        await orch.run_role(
            executor=ex, role="deploy", order_id="o1", operation_key="k", execution_id="e1",
            gate_ids=["g_other"],
        )
    assert "gate evidence mismatch" in str(exc.value)


@pytest.mark.asyncio
async def test_stale_candidate_revision_rejected():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1",
        candidate_revision=5,
    )
    with pytest.raises(HandoffValidationError) as exc:
        await orch.run_role(
            executor=ex, role="architect", order_id="o1", operation_key="k", execution_id="e1",
            candidate_revision=3,
        )
    assert "stale revision" in str(exc.value)


@pytest.mark.asyncio
async def test_duplicate_operation_key_different_payload_rejected():
    payloads = _payloads()
    orch = RoleOrchestrator()
    ex = _FakeExecutor(payloads)
    await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1"
    )
    # reset for fresh "first attempt" with same operation_key but different payload
    payloads["product"]["title"] = "DIFFERENT TITLE"
    orch2 = RoleOrchestrator()
    orch2._keyed_attempts = dict(orch._keyed_attempts)
    with pytest.raises(HandoffValidationError) as exc:
        await orch2.run_role(
            executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e2",
            attempt_index=1,
        )
    assert "duplicate operation_key" in str(exc.value)


@pytest.mark.asyncio
async def test_correction_creates_new_revision():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    first = await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1",
        candidate_revision=1,
    )
    corrected = await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1",
        attempt_index=2, candidate_revision=2,
    )
    assert corrected.candidate_revision == 2
    assert corrected.attempt_id != first.attempt_id
    assert corrected.candidate_hash != first.candidate_hash


@pytest.mark.asyncio
async def test_unknown_role_rejected():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    with pytest.raises(HandoffValidationError):
        await orch.run_role(
            executor=ex, role="intern", order_id="o1", operation_key="k", execution_id="e1"
        )


@pytest.mark.asyncio
async def test_snapshot_includes_envelope():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1"
    )
    snap = orch.snapshot()
    assert snap["schema_version"] == "handoff.v2"
    assert snap["contract_version"] == "five-role.v2"
    assert "product" in snap["sealed"]
    assert "candidate_hash" in snap["sealed"]["product"]


@pytest.mark.asyncio
async def test_sealed_artifact_immutable():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    first = await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1"
    )
    sealed_copy = dict(first.sealed)
    await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1",
        attempt_index=2,
    )
    assert first.sealed == sealed_copy


@pytest.mark.asyncio
async def test_non_dict_payload_rejected():
    class _BadExec:
        async def execute(self, **kwargs):
            return "not a dict"

    orch = RoleOrchestrator()
    with pytest.raises(HandoffValidationError):
        await orch.run_role(
            executor=_BadExec(), role="product", order_id="o1", operation_key="k", execution_id="e1"
        )


@pytest.mark.asyncio
async def test_persist_restore_round_trip(tmp_path):
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "store.db"))
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    for role in ("product", "architect", "dev"):
        await orch.run_role(
            executor=ex, role=role, order_id="o1", operation_key="k", execution_id="e1"
        )
    await orch.run_role(
        executor=ex, role="qa", order_id="o1", operation_key="k", execution_id="e1",
        gate_ids=["g1"],
    )
    await orch.run_role(
        executor=ex, role="deploy", order_id="o1", operation_key="k", execution_id="e1",
        gate_ids=["g1"],
    )
    row_id = orch.persist(store, session_id="sess1")
    assert row_id > 0

    restored = RoleOrchestrator.restore(store, session_id="sess1")
    assert restored.get_sealed("product") is not None
    assert restored.get_sealed("deploy") is not None
    assert restored.get_sealed("deploy").candidate_hash == orch.get_sealed("deploy").candidate_hash
    assert restored.get_sealed("product").sealed == orch.get_sealed("product").sealed


@pytest.mark.asyncio
async def test_restore_no_snapshot_yields_empty():
    from agent_runtime.persistence import AgentStore

    store = AgentStore(":memory:")
    restored = RoleOrchestrator.restore(store, session_id="nonexistent")
    assert restored.get_sealed("product") is None
    snap = restored.snapshot()
    assert snap["sealed"] == {}


@pytest.mark.asyncio
async def test_restore_schema_mismatch_rejected():
    from agent_runtime.persistence import AgentStore

    store = AgentStore(":memory:")
    store.save_checkpoint(
        graph_id="five-role",
        session_id="sess2",
        node_id="role_orchestrator",
        state={"schema_version": "old.v0", "sealed": {}},
    )
    with pytest.raises(HandoffValidationError):
        RoleOrchestrator.restore(store, session_id="sess2")


@pytest.mark.asyncio
async def test_restored_orchestrator_rejects_same_key_different_payload(tmp_path):
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "store.db"))
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1"
    )
    orch.persist(store, session_id="sess3")

    restored = RoleOrchestrator.restore(store, session_id="sess3")
    payloads = _payloads()
    payloads["product"]["title"] = "DIFFERENT"
    ex2 = _FakeExecutor(payloads)
    with pytest.raises(HandoffValidationError) as exc:
        await restored.run_role(
            executor=ex2, role="product", order_id="o1", operation_key="k", execution_id="e2",
            attempt_index=1,
        )
    assert "duplicate operation_key" in str(exc.value)
