from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock, MagicMock

from agent_runtime.evidence_correction import EvidenceCorrectionEngine, GateEvidence


def candidate_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def evidence(
    candidate: str,
    gate_id: str,
    passed: bool,
    ref: str,
    required: bool = True,
    observed: str | None = None,
) -> GateEvidence:
    observed = candidate if observed is None else observed
    return GateEvidence(
        gate_id=gate_id,
        candidate_hash=candidate_hash(candidate),
        execution_ref=ref,
        passed=passed,
        required=required,
        evidence_hash=hashlib.sha256(f"{observed}:{passed}".encode()).hexdigest(),
    )


def advisory(state: str) -> MagicMock:
    judge = MagicMock()
    judge.verify = AsyncMock(
        return_value=MagicMock(
            judgment=state,
            passed=state == "advisory_pass",
            confidence=0.9,
            issues=[],
        )
    )
    return judge


def gate_set(candidate: str, ref: str, tests: bool, schema: bool = True) -> list[GateEvidence]:
    return [
        evidence(candidate, "tests", tests, f"{ref}-tests"),
        evidence(candidate, "schema", schema, f"{ref}-schema"),
    ]


async def run_episode(
    candidates: list[str],
    before: list[GateEvidence],
    after: list[list[GateEvidence]],
    judge_states: list[str] | None = None,
    **kwargs,
):
    before = gate_set("bad", "before", tests=False, schema=False) if len(before) == 1 else before
    after = [gate_set(candidates[index], f"after-{index + 1}", items[0].passed) if len(items) == 1 and len(before) == 2 and not kwargs.get("preserve_after") else items for index, items in enumerate(after)]
    engine = EvidenceCorrectionEngine(store=None)
    candidate_adapter = kwargs.pop(
        "candidate_adapter",
        AsyncMock(
            side_effect=[
                {"candidate": candidate, "side_effects_reconciled": True}
                for candidate in candidates
            ]
        ),
    )
    gate_adapter = kwargs.pop("gate_adapter", AsyncMock(side_effect=after))
    return await engine.run(
        task="repair deterministic failure",
        original_candidate="bad",
        original_evidence=before,
        candidate_adapter=candidate_adapter,
        gate_adapter=gate_adapter,
        judge=advisory((judge_states or ["advisory_fail"])[0]),
        required_gates=["tests", "schema"],
        decisive_gates=kwargs.pop("decisive_gates", ["tests"]),
        max_attempts=kwargs.pop("max_attempts", max(2, len(candidates) + 1)),
        **kwargs,
    )


async def test_unchanged_candidate_judge_flip_is_rejected():
    result = await run_episode(
        ["bad"],
        [evidence("bad", "tests", False, "before-tests")],
        [[evidence("bad", "tests", True, "after-tests")]],
        ["advisory_pass"],
    )
    assert result.outcome == "unchanged"
    assert result.stop_reason == "unchanged_candidate"
    assert result.first_pass_eligible is False


async def test_judge_pass_does_not_accept_persistent_gate_failure():
    result = await run_episode(
        ["fixed"],
        [evidence("bad", "tests", False, "before-tests")],
        [[evidence("fixed", "tests", False, "after-tests")]],
        ["advisory_pass"],
    )
    assert result.outcome == "inconclusive"
    assert result.stop_reason == "judge_gate_disagreement"


async def test_judge_fail_does_not_override_resolved_gates():
    result = await run_episode(
        ["fixed"],
        [evidence("bad", "tests", False, "before-tests")],
        [[evidence("fixed", "tests", True, "after-tests")]],
        ["advisory_fail"],
    )
    assert result.outcome == "inconclusive"
    assert result.stop_reason == "judge_gate_disagreement"


async def test_regression_in_required_gate_rejects_otherwise_fixed_candidate():
    result = await run_episode(
        ["fixed"],
        [
            evidence("bad", "tests", False, "before-tests"),
            evidence("bad", "schema", True, "before-schema"),
        ],
        [[
            evidence("fixed", "tests", True, "after-tests"),
            evidence("fixed", "schema", False, "after-schema"),
        ]],
    )
    assert result.outcome == "regressed"
    assert result.stop_reason == "required_gate_regressed"


async def test_repeated_candidate_is_rejected():
    result = await run_episode(
        ["fixed", "fixed"],
        [evidence("bad", "tests", False, "before-tests")],
        [
            [evidence("fixed", "tests", False, "after-1")],
            [evidence("fixed", "tests", True, "after-2")],
        ],
    )
    assert result.outcome == "unchanged"
    assert result.stop_reason == "repeated_candidate"


async def test_missing_required_gate_is_inconclusive_even_with_judge_pass():
    result = await run_episode(
        ["fixed"],
        [
            evidence("bad", "tests", False, "before-tests"),
            evidence("bad", "schema", True, "before-schema"),
        ],
        [[evidence("fixed", "tests", True, "after-tests")]],
        ["advisory_pass"],
        preserve_after=True,
    )
    assert result.outcome == "inconclusive"
    assert result.stop_reason == "missing_required_evidence"


async def test_exact_new_candidate_with_changed_evidence_is_improved():
    result = await run_episode(
        ["fixed"],
        [
            evidence("bad", "tests", False, "before-tests"),
            evidence("bad", "schema", True, "before-schema"),
        ],
        [[
            evidence("fixed", "tests", True, "after-tests"),
            evidence("fixed", "schema", True, "after-schema"),
        ]],
        ["advisory_pass"],
    )
    assert result.outcome == "improved"
    assert result.stop_reason == "previous_failure_resolved"
    assert result.first_pass_eligible is False
    assert len(result.attempts) == 2
    assert result.evidence_delta["tests"]["before"] is False
    assert result.evidence_delta["tests"]["after"] is True
    assert result.attempts[-1].prompt_version == "correction.v1"
    assert result.attempts[-1].policy_version
    assert result.attempts[-1].model_version
    assert result.attempts[-1].adapter_version
    assert result.attempts[-1].budget["max_attempts"] == 2
    assert result.attempts[-1].usage["tokens"] == 0
    assert result.attempts[-1].usage["turns"] == 1
    assert result.attempts[-1].usage["elapsed_ms"] >= 0
    assert result.attempts[-1].attribution["advisory_judgment"]["judgment"] == "advisory_pass"
    assert result.attempts[-1].attribution["advisory_judgment"]["confidence"] == 0.9


async def test_token_budget_stops_before_next_candidate():
    result = await run_episode(
        ["fixed"],
        gate_set("bad", "before", tests=False),
        [gate_set("fixed", "after", tests=False)],
        max_tokens=0,
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "token_budget_exhausted"


async def test_turn_budget_stops_before_next_candidate():
    result = await run_episode(
        ["fixed"],
        gate_set("bad", "before", tests=False),
        [gate_set("fixed", "after", tests=False)],
        max_turns=0,
    )
    assert result.stop_reason == "turn_budget_exhausted"


async def test_timeout_preserves_attempt_and_stops():
    import asyncio

    async def stalled(**kwargs):
        await asyncio.sleep(0.02)
        return "fixed"

    result = await run_episode(
        [],
        gate_set("bad", "before", tests=False),
        [],
        candidate_adapter=stalled,
        max_seconds=0.001,
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "timeout"
    assert len(result.attempts) == 2
    assert result.attempts[-1].outcome == "stopped"


async def test_permission_denial_stops_without_gate_execution():
    gate = AsyncMock()
    result = await run_episode(
        [],
        gate_set("bad", "before", tests=False),
        [],
        candidate_adapter=AsyncMock(side_effect=PermissionError("denied")),
        gate_adapter=gate,
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "permission_denied"
    gate.assert_not_awaited()


async def test_unsafe_action_stops_without_gate_execution():
    result = await run_episode(
        [],
        gate_set("bad", "before", tests=False),
        [],
        candidate_adapter=AsyncMock(side_effect=RuntimeError("unsafe action blocked")),
    )
    assert result.stop_reason == "unsafe_action"


async def test_unknown_side_effects_require_reconciliation_before_retry():
    result = await run_episode(
        [],
        gate_set("bad", "before", tests=False),
        [],
        candidate_adapter=AsyncMock(
            return_value={"candidate": "fixed", "side_effects_reconciled": False}
        ),
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "side_effects_unreconciled"


async def test_revoke_during_candidate_action_rejects_late_evidence(tmp_path):
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "episodes.db"))
    engine = EvidenceCorrectionEngine(store=store)

    async def candidate(**kwargs):
        store.revoke_correction_episode(engine.active_episode_id)
        return {"candidate": "fixed", "side_effects_reconciled": True}

    result = await engine.run(
        task="repair",
        original_candidate="bad",
        original_evidence=gate_set("bad", "before", tests=False),
        candidate_adapter=candidate,
        gate_adapter=AsyncMock(return_value=gate_set("fixed", "after", tests=True)),
        required_gates=["tests", "schema"],
        decisive_gates=["tests"],
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "lease_revoked"
    persisted = store.get_correction_episode(result.episode_id)
    assert persisted["outcome"] == "stopped"
    assert persisted["stop_reason"] == "lease_revoked"
    store.close()


async def test_restart_reconciles_in_flight_without_replaying_candidate(tmp_path):
    from agent_runtime.persistence import AgentStore

    path = str(tmp_path / "episodes.db")
    store = AgentStore(path)
    engine = EvidenceCorrectionEngine(store=store)
    task = engine.start(
        task="repair",
        original_candidate="bad",
        original_evidence=gate_set("bad", "before", tests=False),
        required_gates=["tests", "schema"],
        decisive_gates=["tests"],
        max_attempts=2,
        max_tokens=8000,
        max_turns=8,
        max_seconds=120.0,
    )
    store.append_correction_attempt(
        task["episode_id"], {"candidate": "partial", "status": "in_flight"}
    )
    episode_id = task["episode_id"]
    store.close()

    reopened = AgentStore(path)
    recovered = reopened.reconcile_correction_episodes()
    restored = reopened.get_correction_episode(episode_id)
    assert recovered == 1
    assert restored["outcome"] == "stopped"
    assert restored["stop_reason"] == "restart_requires_side_effect_reconciliation"
    assert len(restored["attempts"]) == 1
    assert restored["attempts"][0]["status"] == "stopped"
    assert restored["attempts"][0]["outcome"] == "stopped"
    assert restored["attempts"][0]["stop_reason"] == (
        "restart_requires_side_effect_reconciliation"
    )
    assert restored["attempts"][0]["finished_at"] > 0
    assert restored["first_pass_eligible"] is False
    reopened.close()


async def test_durable_attempts_usage_and_original_failure_survive_restart(tmp_path):
    from agent_runtime.persistence import AgentStore

    path = str(tmp_path / "episodes.db")
    store = AgentStore(path)
    engine = EvidenceCorrectionEngine(store=store)
    result = await engine.run(
        task="repair",
        original_candidate="bad",
        original_evidence=gate_set("bad", "before", tests=False),
        candidate_adapter=AsyncMock(
            return_value={
                "candidate": "fixed",
                "tokens": 17,
                "turns": 2,
                "side_effects_reconciled": True,
            }
        ),
        gate_adapter=AsyncMock(return_value=gate_set("fixed", "after", tests=True)),
        required_gates=["tests", "schema"],
        decisive_gates=["tests"],
    )
    store.close()
    reopened = AgentStore(path)
    persisted = reopened.get_correction_episode(result.episode_id)
    assert persisted["original"]["stop_reason"] == "original_deterministic_failure"
    assert len(persisted["attempts"]) == 1
    assert persisted["attempts"][0]["attempt_id"] != persisted["original"]["attempt_id"]
    assert persisted["attempts"][0]["candidate_hash"] != persisted["original_hash"]
    assert persisted["first_pass_usage"]["tokens"] == 0
    assert persisted["cumulative_usage"]["tokens"] == 17
    assert persisted["cumulative_usage"]["turns"] == 2
    reopened.finish_correction_episode(
        result.episode_id, "unchanged", "rewrite_attempt", {}, {"tokens": 0}
    )
    unchanged = reopened.get_correction_episode(result.episode_id)
    assert unchanged["outcome"] == "improved"
    reopened.close()


def test_attempt_identity_cannot_be_rewritten_or_terminal_result_changed(tmp_path):
    import pytest

    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "append-only.db"))
    original = {
        "attempt_id": "episode-1:attempt:0",
        "candidate": "bad",
        "candidate_hash": candidate_hash("bad"),
    }
    store.create_correction_episode(
        "episode-1",
        "repair",
        original,
        {"required_gates": ["tests"]},
        {"tokens": 5, "turns": 1},
    )
    store.append_correction_attempt(
        "episode-1",
        {
            "attempt_id": "episode-1:attempt:1",
            "candidate": "fixed",
            "candidate_hash": candidate_hash("fixed"),
            "status": "in_flight",
        },
    )
    tampered = {
        "attempt_id": "another-attempt",
        "candidate": "different",
        "candidate_hash": candidate_hash("different"),
        "evidence": [evidence("different", "tests", True, "forged").to_dict()],
        "outcome": "improved",
    }
    with pytest.raises(ValueError, match="immutable"):
        store.update_correction_attempt("episode-1", "episode-1:attempt:1", tampered)
    persisted = store.get_correction_episode("episode-1")
    assert persisted["attempts"][0]["candidate_hash"] == candidate_hash("fixed")
    assert persisted["attempts"][0]["status"] == "in_flight"
    assert persisted["first_pass_usage"]["tokens"] == 5
    store.close()


async def test_calibrated_advisory_failure_can_trigger_correction_without_gate_failure():
    result = await run_episode(
        ["fixed"],
        gate_set("bad", "before", tests=True),
        [gate_set("fixed", "after", tests=True)],
        ["advisory_pass"],
        trigger={
            "source": "advisory_review",
            "calibrated": True,
            "review_ref": "review-17",
        },
    )
    assert result.outcome == "improved"
    assert result.original.stop_reason == "advisory_calibrated_failure"
    assert result.original.attribution["review_ref"] == "review-17"


async def test_uncalibrated_advisory_review_cannot_trigger_correction():
    import pytest

    with pytest.raises(ValueError, match="calibrated"):
        await run_episode(
            ["fixed"],
            gate_set("bad", "before", tests=True),
            [gate_set("fixed", "after", tests=True)],
            trigger={"source": "advisory_review", "calibrated": False},
        )


def test_revoke_terminal_episode_preserves_outcome_and_usage(tmp_path):
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "terminal.db"))
    store.create_correction_episode(
        "episode-1",
        "repair",
        {"attempt_id": "episode-1:attempt:0", "candidate_hash": candidate_hash("bad")},
        {},
        {"tokens": 5, "turns": 1},
    )
    store.finish_correction_episode(
        "episode-1", "improved", "previous_failure_resolved", {}, {"tokens": 7, "turns": 2}
    )
    assert store.revoke_correction_episode("episode-1") is True
    persisted = store.get_correction_episode("episode-1")
    assert persisted["outcome"] == "improved"
    assert persisted["stop_reason"] == "previous_failure_resolved"
    assert persisted["cumulative_usage"]["tokens"] == 12
    store.close()


async def test_malformed_adapter_usage_stops_without_executing_gates():
    gate = AsyncMock()
    result = await run_episode(
        [],
        gate_set("bad", "before", tests=False),
        [],
        candidate_adapter=AsyncMock(
            return_value={
                "candidate": "fixed",
                "tokens": "unbounded",
                "side_effects_reconciled": True,
            }
        ),
        gate_adapter=gate,
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "invalid_usage"
    gate.assert_not_awaited()


async def test_budget_exhausted_after_failed_attempt_is_terminal():
    result = await run_episode(
        ["fixed", "different"],
        gate_set("bad", "before", tests=False),
        [gate_set("fixed", "after", tests=False)],
        candidate_adapter=AsyncMock(
            return_value={
                "candidate": "fixed",
                "tokens": 10,
                "turns": 2,
                "side_effects_reconciled": True,
            }
        ),
        max_tokens=10,
        max_attempts=2,
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "token_budget_exhausted"


async def test_original_first_pass_usage_is_persisted_separately(tmp_path):
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "first-pass.db"))
    result = await EvidenceCorrectionEngine(store=store).run(
        task="repair",
        original_candidate="bad",
        original_evidence=gate_set("bad", "before", tests=False),
        candidate_adapter=AsyncMock(
            return_value={
                "candidate": "fixed",
                "tokens": 7,
                "turns": 2,
                "side_effects_reconciled": True,
            }
        ),
        gate_adapter=AsyncMock(return_value=gate_set("fixed", "after", tests=True)),
        required_gates=["tests", "schema"],
        decisive_gates=["tests"],
        original_usage={"tokens": 11, "turns": 3},
    )
    persisted = store.get_correction_episode(result.episode_id)
    assert persisted["original"]["usage"]["tokens"] == 11
    assert persisted["first_pass_usage"]["tokens"] == 11
    assert persisted["first_pass_usage"]["turns"] == 3
    assert persisted["cumulative_usage"]["tokens"] == 18
    assert persisted["attempts"][0]["usage"]["tokens"] == 7
    assert persisted["attempts"][0]["usage"]["turns"] == 2
    assert persisted["attempts"][0]["usage"]["cumulative_tokens"] == 7
    assert persisted["attempts"][0]["usage"]["cumulative_turns"] == 2
    assert persisted["cumulative_usage"]["elapsed_ms"] >= (
        persisted["attempts"][0]["usage"]["elapsed_ms"]
    )
    store.close()


async def test_new_required_gate_failure_is_regression_not_improvement():
    result = await run_episode(
        ["fixed"],
        [
            evidence("bad", "tests", False, "before-tests"),
            evidence("bad", "schema", False, "before-schema"),
        ],
        [[
            evidence("fixed", "tests", True, "after-tests"),
            evidence("fixed", "schema", False, "after-schema"),
        ]],
        ["advisory_pass"],
        decisive_gates=["tests"],
    )
    assert result.outcome == "regressed"
    assert result.stop_reason == "required_gate_regressed"


async def test_unstructured_candidate_cannot_skip_side_effect_reconciliation():
    result = await run_episode(
        ["fixed"],
        gate_set("bad", "before", tests=False),
        [gate_set("fixed", "after", tests=True)],
        candidate_adapter=AsyncMock(return_value="fixed"),
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "side_effects_unreconciled"


async def test_revoke_during_gate_execution_rejects_late_improvement(tmp_path):
    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "gate-revoke.db"))
    engine = EvidenceCorrectionEngine(store=store)

    async def gate(**kwargs):
        store.revoke_correction_episode(engine.active_episode_id)
        return gate_set("fixed", "after", tests=True)

    result = await engine.run(
        task="repair",
        original_candidate="bad",
        original_evidence=gate_set("bad", "before", tests=False),
        candidate_adapter=AsyncMock(
            return_value={"candidate": "fixed", "side_effects_reconciled": True}
        ),
        gate_adapter=gate,
        required_gates=["tests", "schema"],
        decisive_gates=["tests"],
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "lease_revoked"
    assert store.get_correction_episode(result.episode_id)["outcome"] == "stopped"
    store.close()


async def test_timeout_during_gate_execution_stops_without_improvement():
    import asyncio

    async def gate(**kwargs):
        await asyncio.sleep(0.02)
        return gate_set("fixed", "after", tests=True)

    result = await run_episode(
        [],
        gate_set("bad", "before", tests=False),
        [],
        candidate_adapter=AsyncMock(
            return_value={"candidate": "fixed", "side_effects_reconciled": True}
        ),
        gate_adapter=gate,
        max_seconds=0.001,
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "timeout"


async def test_gate_execution_error_stops_with_attribution():
    result = await run_episode(
        [],
        gate_set("bad", "before", tests=False),
        [],
        candidate_adapter=AsyncMock(
            return_value={"candidate": "fixed", "side_effects_reconciled": True}
        ),
        gate_adapter=AsyncMock(side_effect=RuntimeError("gate tool crashed")),
    )
    assert result.outcome == "stopped"
    assert result.stop_reason == "gate_execution_error"
    assert result.attempts[-1].stop_reason == "gate_execution_error"


def test_terminal_attempt_outcome_is_immutable(tmp_path):
    import pytest

    from agent_runtime.persistence import AgentStore

    store = AgentStore(str(tmp_path / "terminal-attempt.db"))
    store.create_correction_episode(
        "episode-1",
        "repair",
        {"attempt_id": "episode-1:attempt:0", "candidate_hash": candidate_hash("bad")},
        {},
        {},
    )
    attempt = {
        "attempt_id": "episode-1:attempt:1",
        "candidate": "fixed",
        "candidate_hash": candidate_hash("fixed"),
        "outcome": "stopped",
        "stop_reason": "permission_denied",
        "evidence": [],
    }
    store.append_correction_attempt("episode-1", attempt)
    with pytest.raises(ValueError, match="terminal"):
        store.update_correction_attempt(
            "episode-1",
            "episode-1:attempt:1",
            {**attempt, "outcome": "inconclusive", "stop_reason": "rewritten"},
        )
    store.close()
