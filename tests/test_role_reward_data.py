import pytest

from agent_runtime.role_orchestrator import ROLE_ORDER, RoleOrchestrator
from tests.test_issue_905_role_orchestrator import _FakeExecutor, _payloads


class _Recorder:
    def __init__(self):
        self.records = []

    def __call__(self, record):
        self.records.append(record)


@pytest.mark.asyncio
async def test_recorder_absent_keeps_events_unchanged():
    orch = RoleOrchestrator()
    ex = _FakeExecutor(_payloads())
    await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1"
    )
    assert orch.get_sealed("product") is not None


@pytest.mark.asyncio
async def test_seal_records_one_reward_per_role():
    rec = _Recorder()
    orch = RoleOrchestrator(reward_recorder=rec)
    ex = _FakeExecutor(_payloads())
    for role in ("product", "architect", "dev"):
        await orch.run_role(
            executor=ex, role=role, order_id="o1", operation_key="k", execution_id="e1"
        )
    await orch.run_role(
        executor=ex, role="qa", order_id="o1", operation_key="k", execution_id="e1", gate_ids=["g1"]
    )
    await orch.run_role(
        executor=ex,
        role="deploy",
        order_id="o1",
        operation_key="k",
        execution_id="e1",
        gate_ids=["g1"],
    )
    assert [r["component"] for r in rec.records] == ["role_chain/%s" % r for r in ROLE_ORDER]
    for i, r in enumerate(rec.records):
        assert r["verdict"] == "seal"
        assert r["eval_context"]["role"] == ROLE_ORDER[i]
        assert r["eval_context"]["turn"] == i
        assert r["eval_context"]["order_id"] == "o1"
        assert r["eval_context"]["execution_id"] == "e1"
        assert r["eval_context"]["candidate_revision"] >= 0
    arch = rec.records[1]["eval_context"]
    assert arch["upstream_role"] == "product" and arch["upstream_admit_ok"] is True
    assert arch["component_count"] == 1
    dev = rec.records[2]["eval_context"]
    assert dev["files_changed"] == 1
    qa = rec.records[3]["eval_context"]
    assert qa["pass_rate"] == 1.0
    assert qa["gate_execution_ids"] == ["g1"]
    dep = rec.records[4]["eval_context"]
    assert dep["gate_evidence_complete"] is True
    prod = rec.records[0]["eval_context"]
    assert "component_count" not in prod and "pass_rate" not in prod
    assert rec.records[0]["provenance"] == "fusion-agent-studio/role_orchestrator"


@pytest.mark.asyncio
async def test_reject_records_verdict_and_reason():
    rec = _Recorder()
    orch = RoleOrchestrator(reward_recorder=rec)
    ex = _FakeExecutor(_payloads())
    with pytest.raises(Exception):
        await orch.run_role(
            executor=ex,
            role="deploy",
            order_id="o1",
            operation_key="k",
            execution_id="e1",
            gate_ids=["g1"],
        )
    assert len(rec.records) == 1
    r = rec.records[0]
    assert r["verdict"] in ("reject", "admit_reject")
    assert r["eval_context"]["role"] == "deploy"
    assert r["eval_context"]["reject_reason"]


@pytest.mark.asyncio
async def test_admit_failure_records_admit_reject():
    rec = _Recorder()
    orch = RoleOrchestrator(reward_recorder=rec)
    ex = _FakeExecutor(_payloads())
    with pytest.raises(Exception):
        await orch.run_role(
            executor=ex, role="dev", order_id="o1", operation_key="k", execution_id="e1"
        )
    assert len(rec.records) == 1
    r = rec.records[0]
    assert r["verdict"] == "admit_reject"
    assert r["eval_context"]["upstream_admit_ok"] is False


@pytest.mark.asyncio
async def test_replay_after_restart_records_once(tmp_path):
    from agent_runtime.persistence import AgentStore

    rec = _Recorder()
    store = AgentStore(str(tmp_path / "store.db"))
    orch = RoleOrchestrator(reward_recorder=rec)
    ex = _FakeExecutor(_payloads())
    await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1"
    )
    orch.persist(store, session_id="sess1")
    orch2 = RoleOrchestrator.restore(store, session_id="sess1", reward_recorder=rec)
    await orch2.run_role(
        executor=ex, role="architect", order_id="o1", operation_key="k", execution_id="e1"
    )
    seals = [r for r in rec.records if r["verdict"] == "seal"]
    assert [r["eval_context"]["role"] for r in seals] == ["product", "architect"]


@pytest.mark.asyncio
async def test_hash_mismatch_admission_records_admit_reject():
    rec = _Recorder()
    orch = RoleOrchestrator(reward_recorder=rec)
    ex = _FakeExecutor(_payloads())
    await orch.run_role(
        executor=ex, role="product", order_id="o1", operation_key="k", execution_id="e1"
    )
    # architect output carrying a wrong upstream hash -> admission fails
    payloads = _payloads()
    payloads["architect"]["prd_hash"] = "deadbeef"
    ex2 = _FakeExecutor(payloads)
    with pytest.raises(Exception):
        await orch.run_role(
            executor=ex2, role="architect", order_id="o1", operation_key="k", execution_id="e1"
        )
    assert len(rec.records) == 2
    r = rec.records[-1]
    assert r["verdict"] == "admit_reject"
    assert r["eval_context"]["upstream_admit_ok"] is False
    assert r["eval_context"]["upstream_role"] == "product"
