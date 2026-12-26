"""Contract 03 ST-04: agent-studio verifies the stop interface and records
the four evidence items — stop request, receipt, actual terminal state,
final cost — for every forced run stop."""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from agent_runtime.stop_evidence import StopEvidenceRecorder


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path))
    return tmp_path


def test_record_writes_four_evidence_items(home):
    rec = StopEvidenceRecorder()
    evidence = rec.record(
        executor="agent-studio",
        run_id="task-1",
        reason="operator_cancel",
        receipt="asyncio_task_cancelled",
        terminal="cancelled",
        final_cost=0.42,
    )
    assert evidence["request"]["reason"] == "operator_cancel"
    assert evidence["request"]["requested_at"]
    assert evidence["receipt"] == "asyncio_task_cancelled"
    assert evidence["terminal"] == "cancelled"
    assert evidence["final_cost"] == 0.42
    path = home / "stop_evidence.jsonl"
    assert path.exists()
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    assert rows[-1]["run_id"] == "task-1"
    assert rows[-1]["executor"] == "agent-studio"


def test_record_requires_reason_and_terminal(home):
    rec = StopEvidenceRecorder()
    with pytest.raises(ValueError):
        rec.record(
            executor="agent-studio",
            run_id="t",
            reason="",
            receipt="r",
            terminal="cancelled",
            final_cost=0.0,
        )
    with pytest.raises(ValueError):
        rec.record(
            executor="agent-studio",
            run_id="t",
            reason="x",
            receipt="r",
            terminal="",
            final_cost=0.0,
        )


@pytest.mark.asyncio
async def test_cancel_task_records_stop_evidence(home):
    """agent.cancel_task must record evidence, not just flip a status."""
    from agent_runtime.dispatchers.agent import AgentDispatcher

    class FakeDaemon:
        _code_tasks = {}

    class Disp(AgentDispatcher):
        def __init__(self):
            self._daemon = FakeDaemon()

    disp = Disp()
    loop = asyncio.get_running_loop()

    async def runner():
        await asyncio.sleep(30)

    handle = loop.create_task(runner())
    task = {
        "task_id": "t-9",
        "agent_id": "a-1",
        "status": "running",
        "language": "py",
        "created_at": "now",
        "_handle": handle,
        "cost_usd": 0.15,
    }
    FakeDaemon._code_tasks["t-9"] = task
    res = await disp._handle_agent_cancel_task({"task_id": "t-9"})
    assert res["status"] == "cancelled"
    ev = res.get("stop_evidence")
    assert ev, "cancel response must carry the four-item stop evidence"
    assert ev["request"]["reason"] == "agent_cancel_task"
    assert ev["receipt"] == "asyncio_task_cancelled"
    assert ev["terminal"] == "cancelled"
    assert ev["final_cost"] == 0.15
    assert handle.cancelled()


class TestHarnessRecorderDelegation:
    """P3 cutover: harness is the stop-evidence recorder (fusion-harness#474,
    #477); the studio keeps its enriched JSONL as a local projection."""

    def test_record_also_journals_via_harness(self, home):
        from fusion_harness import LifecycleBus  # noqa: F401  (availability guard)

        import agent_runtime.stop_evidence as se

        rec = StopEvidenceRecorder()
        rec.record(
            executor="agent-studio",
            run_id="task-9",
            reason="agent_cancel_task",
            receipt="asyncio_task_cancelled",
            terminal="cancelled",
            final_cost=1.25,
        )
        journal = home / "stop_evidence_runs" / "task-9.jsonl"
        if se.emit_stop_evidence is None:
            # Degraded mode (fusion-harness#490): cas_gate unavailable, the
            # harness journal is not written; local projection only.
            assert not journal.exists()
            return
        assert journal.exists()
        events = [json.loads(l) for l in journal.read_text().splitlines() if l.strip()]
        stop = [e for e in events if e.get("event") == "stop_evidence"]
        assert stop, events
        payload = stop[-1]["payload"]
        assert payload["request"]["reason"] == "cancel_or_timeout"
        assert payload["receipt"] == "asyncio_task_cancelled"
        assert payload["terminal"] == "cancelled"
        assert payload["final_cost"] == 1.25

    def test_record_still_writes_enriched_projection(self, home):
        rec = StopEvidenceRecorder()
        rec.record(
            executor="agent-studio",
            run_id="task-10",
            reason="agent_cancel_task",
            receipt="asyncio_task_cancelled",
            terminal="error",
            final_cost=0.0,
        )
        rows = [
            json.loads(l)
            for l in (home / "stop_evidence.jsonl").read_text().splitlines()
            if l.strip()
        ]
        assert rows[-1]["run_id"] == "task-10"
        assert rows[-1]["executor"] == "agent-studio"
        assert rows[-1]["terminal"] == "error"

    def test_unknown_reason_fails_visible(self, home):
        rec = StopEvidenceRecorder()
        with pytest.raises(ValueError):
            rec.record(
                executor="agent-studio",
                run_id="t",
                reason="mystery_stop",
                receipt="r",
                terminal="cancelled",
                final_cost=0.0,
            )

    def test_none_final_cost_coerced_to_zero(self, home):
        rec = StopEvidenceRecorder()
        rec.record(
            executor="agent-studio",
            run_id="task-11",
            reason="agent_cancel_task",
            receipt="asyncio_task_cancelled",
            terminal="cancelled",
            final_cost=None,
        )
        rows = [
            json.loads(l)
            for l in (home / "stop_evidence.jsonl").read_text().splitlines()
            if l.strip()
        ]
        assert rows[-1]["final_cost"] == 0.0
