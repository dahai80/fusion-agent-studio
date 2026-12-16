from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


def hash_candidate(candidate: str) -> str:
    return hashlib.sha256(candidate.encode("utf-8")).hexdigest()


@dataclass
class GateEvidence:
    gate_id: str
    candidate_hash: str
    execution_ref: str
    passed: bool
    required: bool = True
    evidence_hash: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.evidence_hash:
            raw = f"{self.gate_id}:{self.candidate_hash}:{self.passed}:{self.execution_ref}"
            self.evidence_hash = hashlib.sha256(raw.encode()).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CorrectionAttempt:
    attempt_id: str
    candidate: str
    candidate_hash: str
    evidence: list[GateEvidence]
    tokens: int = 0
    turns: int = 1
    side_effects_reconciled: bool = True
    outcome: str = "inconclusive"
    stop_reason: str = ""
    attribution: dict[str, Any] = field(default_factory=dict)
    prompt_version: str = "correction.v1"
    policy_version: str = "deterministic-gates.v1"
    model_version: str = "unavailable"
    adapter_version: str = "adapter.v1"
    budget: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    started_at: float = 0.0
    finished_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["evidence"] = [item.to_dict() for item in self.evidence]
        return data


@dataclass
class EpisodeResult:
    outcome: str
    stop_reason: str
    original: CorrectionAttempt
    attempts: list[CorrectionAttempt]
    first_pass_eligible: bool = False
    evidence_delta: dict[str, Any] = field(default_factory=dict)
    episode_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "outcome": self.outcome,
            "stop_reason": self.stop_reason,
            "original": self.original.to_dict(),
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "first_pass_eligible": False,
            "evidence_delta": self.evidence_delta,
            "deployment_authorized": False,
        }


class EvidenceCorrectionEngine:
    def __init__(self, store: Any = None, clock: Any = time.monotonic) -> None:
        self.store = store
        self.clock = clock
        self.active_episode_id = ""
        self._original: CorrectionAttempt | None = None
        self._attempts: list[CorrectionAttempt] = []
        self._delta: dict[str, Any] = {}
        logger.info("EvidenceCorrectionEngine initialized persistent=%s", store is not None)

    def start(
        self,
        *,
        task: str,
        original_candidate: str,
        original_evidence: list[GateEvidence],
        required_gates: list[str],
        decisive_gates: list[str],
        max_attempts: int = 2,
        max_tokens: int = 8000,
        max_turns: int = 8,
        max_seconds: float = 120.0,
        versions: dict[str, str] | None = None,
        trigger: dict[str, Any] | None = None,
        original_usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        budget = {
            "max_attempts": max(1, max_attempts),
            "max_tokens": max_tokens,
            "max_turns": max_turns,
            "max_seconds": max_seconds,
        }
        self._validate_original(
            original_candidate, original_evidence, required_gates, decisive_gates, trigger
        )
        advisory_trigger = bool(
            trigger
            and trigger.get("source") == "advisory_review"
            and trigger.get("calibrated") is True
            and all(item.passed for item in original_evidence)
        )
        start = self.clock()
        self.active_episode_id = f"correction_{uuid.uuid4().hex}"
        self._original = self._attempt(
            episode_id=self.active_episode_id,
            index=0,
            candidate=original_candidate,
            evidence=original_evidence,
            outcome="regressed",
            stop_reason=(
                "advisory_calibrated_failure"
                if advisory_trigger
                else "original_deterministic_failure"
            ),
            attribution=self._attribution(original_evidence, decisive_gates, trigger),
            budget=budget,
            usage={
                "tokens": self._validated_count((original_usage or {}).get("tokens", 0)),
                "turns": self._validated_count((original_usage or {}).get("turns", 0)),
                "elapsed_ms": self._validated_count((original_usage or {}).get("elapsed_ms", 0)),
            },
            versions=versions or {},
            start=start,
        )
        self._attempts = []
        self._delta = {}
        if self.store is not None:
            self.store.create_correction_episode(
                self.active_episode_id,
                task,
                self._original.to_dict(),
                {
                    "required_gates": list(required_gates),
                    "decisive_gates": list(decisive_gates),
                    "budget": budget,
                    "versions": versions or {},
                },
                self._original.usage,
            )
        return {
            "episode_id": self.active_episode_id,
            "original": self._original.to_dict(),
            "budget": budget,
        }

    async def run(
        self,
        *,
        task: str,
        original_candidate: str,
        original_evidence: list[GateEvidence],
        candidate_adapter: Any,
        gate_adapter: Any,
        judge: Any = None,
        required_gates: list[str] | None = None,
        decisive_gates: list[str] | None = None,
        max_attempts: int = 2,
        max_tokens: int = 8000,
        max_turns: int = 8,
        max_seconds: float = 120.0,
        versions: dict[str, str] | None = None,
        trigger: dict[str, Any] | None = None,
        original_usage: dict[str, Any] | None = None,
        **kwargs,
    ) -> EpisodeResult:
        required = tuple(required_gates or [])
        decisive = tuple(decisive_gates or required)
        started = self.start(
            task=task,
            original_candidate=original_candidate,
            original_evidence=original_evidence,
            required_gates=list(required),
            decisive_gates=list(decisive),
            max_attempts=max_attempts,
            max_tokens=max_tokens,
            max_turns=max_turns,
            max_seconds=max_seconds,
            versions=versions,
            trigger=trigger,
            original_usage=original_usage,
        )
        original = self._original
        budget = started["budget"]
        start = self.clock()
        attempts = self._attempts
        seen = {original.candidate_hash}
        total_tokens = 0
        total_turns = 0
        try:
            for index in range(1, budget["max_attempts"] + 1):
                stop = self._lease_stop() or self._budget_stop(
                    total_tokens, total_turns, start, budget
                )
                if stop:
                    return self._finish("stopped", stop)
                attempt_start = self.clock()
                attempt_id = f"{self.active_episode_id}:attempt:{index}"
                current = self._attempt(
                    episode_id=self.active_episode_id,
                    index=index,
                    candidate="",
                    evidence=[],
                    attribution=self._attribution(original.evidence, decisive),
                    budget=budget,
                    versions=versions or {},
                    start=attempt_start,
                )
                current.attempt_id = attempt_id
                current.candidate_hash = ""
                current.side_effects_reconciled = False
                self._append(current)
                try:
                    produced = await asyncio.wait_for(
                        candidate_adapter(
                            task=task,
                            candidate=attempts[-1].candidate if attempts else original_candidate,
                            evidence=attempts[-1].evidence if attempts else original_evidence,
                            attempt_id=attempt_id,
                        ),
                        timeout=max(0.000001, max_seconds - (self.clock() - start)),
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    return self._stop_current(current, "timeout")
                except PermissionError as exc:
                    logger.warning("correction permission denied: %s", exc)
                    return self._stop_current(current, "permission_denied")
                except RuntimeError as exc:
                    if "unsafe" in str(exc).lower() or "blocked" in str(exc).lower():
                        return self._stop_current(current, "unsafe_action")
                    raise
                stop = self._lease_stop()
                if stop:
                    return self._stop_current(current, stop)
                if isinstance(produced, dict):
                    current.candidate = str(produced.get("candidate", ""))
                    current.candidate_hash = hash_candidate(current.candidate)
                    try:
                        current.tokens = self._validated_count(produced.get("tokens", 0))
                        current.turns = max(
                            1, self._validated_count(produced.get("turns", 1))
                        )
                    except (TypeError, ValueError) as exc:
                        logger.warning("correction adapter usage invalid: %s", exc)
                        return self._stop_current(current, "invalid_usage")
                    current.side_effects_reconciled = bool(
                        produced.get("side_effects_reconciled", False)
                    )
                    if not current.side_effects_reconciled:
                        return self._stop_current(current, "side_effects_unreconciled")
                else:
                    current.candidate = str(produced)
                    current.candidate_hash = hash_candidate(current.candidate)
                    current.side_effects_reconciled = False
                    return self._stop_current(current, "side_effects_unreconciled")
                current.usage = self._usage(current, start)
                self._update(current)
                if current.candidate_hash in seen:
                    reason = (
                        "unchanged_candidate"
                        if current.candidate_hash == original.candidate_hash
                        else "repeated_candidate"
                    )
                    return self._stop_current(current, reason, "unchanged")
                seen.add(current.candidate_hash)
                try:
                    after = await asyncio.wait_for(
                        gate_adapter(candidate=current.candidate, candidate_hash=current.candidate_hash),
                        timeout=max(0.000001, max_seconds - (self.clock() - start)),
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    return self._stop_current(current, "timeout")
                except PermissionError:
                    return self._stop_current(current, "permission_denied")
                except RuntimeError as exc:
                    logger.warning("correction gate execution failed: %s", exc)
                    return self._stop_current(current, "gate_execution_error")
                current.evidence = list(after)
                stop = self._lease_stop()
                if stop:
                    return self._stop_current(current, stop)
                judgment = "inconclusive"
                if judge is not None:
                    review = await judge.verify(
                        task=task,
                        output=current.candidate,
                        context=self._evidence_context(current.evidence),
                        max_attempts=1,
                    )
                    judgment = review.judgment
                    current.attribution["advisory_judgment"] = {
                        "judgment": review.judgment,
                        "confidence": float(getattr(review, "confidence", 0.0)),
                        "verification_id": str(getattr(review, "id", "")),
                    }
                current.outcome, current.stop_reason = self._classify(
                    candidate_hash=current.candidate_hash,
                    before=original.evidence,
                    after=current.evidence,
                    required=required,
                    decisive=decisive,
                    judgment=judgment,
                )
                current.finished_at = self.clock()
                current.usage = self._usage(current, start)
                total_tokens += current.tokens
                total_turns += current.turns
                current.usage["cumulative_tokens"] = total_tokens
                current.usage["cumulative_turns"] = total_turns
                self._update(current)
                if current.outcome == "improved":
                    self._delta = self._delta_for(original.evidence, current.evidence)
                    return self._finish("improved", current.stop_reason)
                if current.stop_reason != "decisive_failure_persists":
                    return self._finish(current.outcome, current.stop_reason)
                stop = self._lease_stop() or self._budget_stop(
                    total_tokens, total_turns, start, budget
                )
                if stop:
                    return self._stop_current(current, stop, "stopped")
            return self._finish("stopped", "attempt_budget_exhausted")
        finally:
            self.active_episode_id = ""

    @staticmethod
    def _validate_original(candidate, evidence, required, decisive, trigger) -> None:
        if trigger is not None:
            if not isinstance(trigger, dict) or trigger.get("source") not in (
                "deterministic_gate",
                "advisory_review",
            ):
                raise ValueError("correction trigger source is invalid")
            if trigger.get("source") == "advisory_review" and not (
                trigger.get("calibrated") is True and trigger.get("review_ref")
            ):
                raise ValueError("advisory correction requires calibrated review provenance")
        candidate_hash = hash_candidate(candidate)
        if any(item.candidate_hash != candidate_hash for item in evidence):
            raise ValueError("original evidence must bind to original candidate hash")
        by_id = {item.gate_id: item for item in evidence}
        if any(gate not in by_id for gate in required):
            raise ValueError("original evidence is missing required gates")
        calibrated_advisory = bool(
            trigger
            and trigger.get("source") == "advisory_review"
            and trigger.get("calibrated") is True
            and trigger.get("review_ref")
        )
        if not calibrated_advisory and not any(
            not by_id[gate].passed for gate in decisive if gate in by_id
        ):
            raise ValueError("correction requires a decisive deterministic failure")

    def _budget_stop(self, tokens, turns, start, budget) -> str:
        if tokens >= budget["max_tokens"]:
            return "token_budget_exhausted"
        if turns >= budget["max_turns"]:
            return "turn_budget_exhausted"
        if self.clock() - start >= budget["max_seconds"]:
            return "timeout"
        return ""

    def _lease_stop(self) -> str:
        if self.store is not None and not self.store.correction_lease_active(
            self.active_episode_id
        ):
            return "lease_revoked"
        return ""

    def _attempt(self, **kwargs) -> CorrectionAttempt:
        episode_id = kwargs.pop("episode_id")
        index = kwargs.pop("index")
        versions = kwargs.pop("versions")
        start = kwargs.pop("start")
        kwargs.setdefault("candidate_hash", hash_candidate(kwargs["candidate"]))
        return CorrectionAttempt(
            attempt_id=f"{episode_id}:attempt:{index}",
            prompt_version=versions.get("prompt", "correction.v1"),
            policy_version=versions.get("policy", "deterministic-gates.v1"),
            model_version=versions.get("model", "unavailable"),
            adapter_version=versions.get("adapter", "adapter.v1"),
            started_at=start,
            finished_at=self.clock(),
            **kwargs,
        )

    @staticmethod
    def _validated_count(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("usage counters must be finite non-negative numbers")
        if value < 0 or value != value or value in (float("inf"), float("-inf")):
            raise ValueError("usage counters must be finite non-negative numbers")
        return int(value)

    @staticmethod
    def _usage(attempt: CorrectionAttempt, episode_start: float) -> dict[str, Any]:
        return {
            "tokens": attempt.tokens,
            "turns": attempt.turns,
            "elapsed_ms": max(0, int((attempt.finished_at - attempt.started_at) * 1000)),
            "cumulative_tokens": 0,
            "cumulative_turns": 0,
            "episode_started_at": episode_start,
        }

    @staticmethod
    def _attribution(evidence, decisive, trigger=None) -> dict[str, Any]:
        failures = [item for item in evidence if item.gate_id in decisive and not item.passed]
        if not failures:
            if trigger and trigger.get("source") == "advisory_review":
                return {
                    "event": "advisory_calibrated_failure",
                    "gate_ids": [],
                    "confidence": float(trigger.get("confidence", 0.0)),
                    "review_ref": str(trigger["review_ref"]),
                    "calibration_version": str(trigger.get("calibration_version", "unversioned")),
                }
            return {"event": "none", "gate_ids": [], "confidence": 0.0}
        return {
            "event": "deterministic_gate_failure",
            "gate_ids": [item.gate_id for item in failures],
            "execution_refs": [item.execution_ref for item in failures],
            "confidence": 1.0,
        }

    @staticmethod
    def _evidence_context(evidence) -> str:
        import json

        return json.dumps([item.to_dict() for item in evidence], sort_keys=True)

    @staticmethod
    def _classify(**kwargs) -> tuple[str, str]:
        candidate_hash = kwargs["candidate_hash"]
        before = kwargs["before"]
        after = kwargs["after"]
        required = kwargs["required"]
        decisive = kwargs["decisive"]
        judgment = kwargs["judgment"]
        after_by_id = {item.gate_id: item for item in after}
        before_by_id = {item.gate_id: item for item in before}
        if any(
            gate not in after_by_id
            or after_by_id[gate].candidate_hash != candidate_hash
            or not after_by_id[gate].execution_ref
            for gate in required
        ):
            return "inconclusive", "missing_required_evidence"
        if any(not after_by_id[gate].passed for gate in decisive):
            outcome = "inconclusive" if judgment == "advisory_pass" else "unchanged"
            reason = (
                "judge_gate_disagreement"
                if judgment == "advisory_pass"
                else "decisive_failure_persists"
            )
            return outcome, reason
        if any(not after_by_id[gate].passed for gate in required):
            return "regressed", "required_gate_regressed"
        if judgment == "advisory_fail":
            return "inconclusive", "judge_gate_disagreement"
        if all(after_by_id[gate].evidence_hash == before_by_id[gate].evidence_hash for gate in required):
            return "inconclusive", "no_new_evidence"
        return "improved", "previous_failure_resolved"

    @staticmethod
    def _delta_for(before, after) -> dict[str, Any]:
        before_by_id = {item.gate_id: item for item in before}
        return {
            item.gate_id: {
                "before": before_by_id[item.gate_id].passed,
                "after": item.passed,
                "before_ref": before_by_id[item.gate_id].execution_ref,
                "after_ref": item.execution_ref,
                "before_hash": before_by_id[item.gate_id].evidence_hash,
                "after_hash": item.evidence_hash,
            }
            for item in after
            if item.gate_id in before_by_id
        }

    def _append(self, attempt: CorrectionAttempt) -> None:
        self._attempts.append(attempt)
        if self.store is not None:
            self.store.append_correction_attempt(self.active_episode_id, attempt.to_dict())

    def _update(self, attempt: CorrectionAttempt) -> None:
        if self.store is not None:
            self.store.update_correction_attempt(
                self.active_episode_id, attempt.attempt_id, attempt.to_dict()
            )

    def _stop_current(
        self, current: CorrectionAttempt, reason: str, outcome: str = "stopped"
    ) -> EpisodeResult:
        current.outcome = outcome
        current.stop_reason = reason
        current.finished_at = self.clock()
        self._update(current)
        return self._finish(outcome, reason)

    def _finish(self, outcome: str, reason: str) -> EpisodeResult:
        if self.store is not None and self.active_episode_id:
            usage = {
                "tokens": sum(item.tokens for item in self._attempts),
                "turns": sum(item.turns for item in self._attempts),
                "elapsed_ms": int(
                    max(0.0, self.clock() - self._original.started_at) * 1000
                ),
            }
            self.store.finish_correction_episode(
                self.active_episode_id, outcome, reason, self._delta, usage
            )
        logger.info(
            "correction episode finished id=%s outcome=%s reason=%s attempts=%d",
            self.active_episode_id,
            outcome,
            reason,
            len(self._attempts),
        )
        return EpisodeResult(
            episode_id=self.active_episode_id,
            outcome=outcome,
            stop_reason=reason,
            original=self._original,
            attempts=[self._original, *self._attempts],
            evidence_delta=self._delta,
        )
