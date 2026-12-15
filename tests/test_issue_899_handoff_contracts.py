import pytest
from pydantic import ValidationError

from agent_runtime.handoff_contracts import (
    ArchHandoff,
    DeployResultHandoff,
    HandoffChain,
    HandoffValidationError,
    PRDHandoff,
    canonical_hash,
)


def _prd(order_id="o1"):
    return {
        "order_id": order_id,
        "title": "Add export button",
        "requirements": [
            {"id": "R1", "title": "Export CSV", "priority": "must"},
            {"id": "R2", "title": "Export JSON", "priority": "should"},
        ],
        "acceptance_criteria": ["clicking export writes a file"],
    }


def _arch(prd_hash):
    return {
        "order_id": "o1",
        "prd_hash": prd_hash,
        "components": [{"name": "exporter", "kind": "module", "responsibility": "write files"}],
        "data_flow": "ui -> exporter -> disk",
        "tech_stack": ["python"],
    }


def _codediff(arch_hash):
    return {
        "order_id": "o1",
        "arch_hash": arch_hash,
        "files_changed": [{"path": "src/export.py", "change": "add"}],
        "test_files": ["tests/test_export.py"],
        "diff_summary": "adds exporter module",
    }


def _testreport(code_hash):
    return {
        "order_id": "o1",
        "code_hash": code_hash,
        "results": [{"name": "test_export", "outcome": "passed", "duration_ms": 5}],
        "pass_rate": 1.0,
    }


def _deploy(test_hash):
    return {"order_id": "o1", "test_hash": test_hash, "status": "deployed", "endpoint": "/export"}


def test_prd_handoff_valid_and_hash_sealed():
    chain = HandoffChain()
    sealed = chain.seal("product", _prd())
    assert len(sealed["spec_hash"]) == 64
    PRDHandoff.model_validate(sealed)


def test_prd_handoff_rejects_unknown_fields():
    bad = _prd()
    bad["surprise"] = 1
    with pytest.raises(ValidationError):
        PRDHandoff.model_validate(bad)


def test_arch_handoff_rejects_missing_prd_hash():
    with pytest.raises(ValidationError):
        ArchHandoff.model_validate(_arch(""))


def test_chain_full_pipeline_happy_path():
    chain = HandoffChain()
    prd = chain.seal("product", _prd())
    arch = chain.seal("architect", _arch(prd["spec_hash"]))
    diff = chain.seal("dev", _codediff(arch["spec_hash"]))
    report = chain.seal("qa", _testreport(diff["diff_hash"]))
    deployed = chain.seal("deploy", _deploy(report["report_hash"]))

    chain.admit("product", prd, None)
    chain.admit("architect", arch, prd)
    chain.admit("dev", diff, arch)
    chain.admit("qa", report, diff)
    chain.admit("deploy", deployed, report)


def test_chain_rejects_tampered_upstream_hash():
    chain = HandoffChain()
    prd = chain.seal("product", _prd())
    arch = chain.seal("architect", _arch(prd["spec_hash"]))
    tampered = dict(arch)
    tampered["prd_hash"] = "0" * 64
    with pytest.raises(HandoffValidationError) as exc:
        chain.admit("architect", tampered, prd)
    assert exc.value.errors[0]["loc"] == ["prd_hash"]
    assert "hash mismatch" in exc.value.errors[0]["msg"]


def test_chain_rejects_missing_upstream():
    chain = HandoffChain()
    with pytest.raises(HandoffValidationError) as exc:
        chain.admit("architect", _arch("a" * 64), None)
    assert exc.value.errors[0]["loc"] == ["prd_hash"]


def test_chain_structured_error_on_schema_violation():
    chain = HandoffChain()
    bad = _prd()
    bad["requirements"] = []
    with pytest.raises(HandoffValidationError) as exc:
        chain.seal("product", bad)
    assert exc.value.role == "product"
    assert any(e["loc"] == ["requirements"] for e in exc.value.errors)


def test_seal_recomputes_hash_ignoring_existing_field():
    chain = HandoffChain()
    payload = _prd()
    payload["spec_hash"] = "garbage"
    sealed = chain.seal("product", payload)
    expected = canonical_hash({k: v for k, v in sealed.items() if k != "spec_hash"})
    assert sealed["spec_hash"] == expected


def test_unknown_role_rejected():
    chain = HandoffChain()
    with pytest.raises(HandoffValidationError):
        chain.seal("intern", {})


def test_deploy_requires_valid_status():
    with pytest.raises(ValidationError):
        DeployResultHandoff.model_validate({"order_id": "o1", "test_hash": "a" * 64, "status": "shipped"})


def test_canonical_hash_order_independent():
    a = canonical_hash({"x": 1, "y": [1, 2]})
    b = canonical_hash({"y": [1, 2], "x": 1})
    assert a == b
