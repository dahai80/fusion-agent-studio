from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from .handoff_contracts import (
    ROLE_CHAIN,
    HandoffChain,
    HandoffValidationError,
    canonical_hash,
)

logger = logging.getLogger(__name__)

HANDOFF_SCHEMA_VERSION = "handoff.v1"
HANDOFF_CONTRACT_VERSION = "five-role.v1"
ROLE_ORDER: tuple[str, ...] = ("product", "architect", "dev", "qa", "deploy")


class RoleExecutor(Protocol):
    async def execute(
        self,
        *,
        role: str,
        order_id: str,
        upstream: dict[str, Any] | None,
        attempt_index: int,
        candidate_revision: int,
    ) -> dict[str, Any]: ...


class GateEvidenceProvider(Protocol):
    def gate_execution_ids(self, *, order_id: str, role: str, candidate_hash: str) -> list[str]: ...


@dataclass
class RoleAttempt:
    role: str
    attempt_id: str
    attempt_index: int
    candidate_revision: int
    candidate_hash: str
    sealed: dict[str, Any]
    upstream_ref: str | None


@dataclass
class TransitionLog:
    events: list[dict[str, Any]] = field(default_factory=list)

    def append(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append({"kind": kind, **payload})


class RoleOrchestrator:
    def __init__(
        self,
        *,
        chain: HandoffChain | None = None,
        trajectory: Any = None,
        gate_provider: GateEvidenceProvider | None = None,
        schema_version: str = HANDOFF_SCHEMA_VERSION,
        contract_version: str = HANDOFF_CONTRACT_VERSION,
    ) -> None:
        self._chain = chain or HandoffChain()
        self._trajectory = trajectory
        self._gate_provider = gate_provider
        self._schema_version = schema_version
        self._contract_version = contract_version
        self._sealed_by_role: dict[str, RoleAttempt] = {}
        self._keyed_attempts: dict[tuple[str, str], str] = {}
        logger.info("RoleOrchestrator init schema=%s contract=%s", schema_version, contract_version)

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self._trajectory is None:
            return
        try:
            if hasattr(self._trajectory, "record_event"):
                self._trajectory.record_event(
                    payload.get("order_id", "role-orchestrator"),
                    {"type": kind, **payload},
                )
        except Exception as exc:
            logger.warning("trajectory emit failed kind=%s: %s", kind, exc)

    def _make_envelope(
        self,
        *,
        role: str,
        order_id: str,
        operation_key: str,
        execution_id: str,
        attempt_id: str,
        attempt_index: int,
        candidate_revision: int,
        upstream_attempt: RoleAttempt | None,
        gate_ids: list[str],
    ) -> dict[str, Any]:
        return {
            "schema_version": self._schema_version,
            "contract_version": self._contract_version,
            "role": role,
            "order_id": order_id,
            "operation_key": operation_key,
            "execution_id": execution_id,
            "attempt_id": attempt_id,
            "attempt_index": attempt_index,
            "candidate_revision": candidate_revision,
            "upstream_attempt_id": upstream_attempt.attempt_id if upstream_attempt else None,
            "upstream_hash": upstream_attempt.candidate_hash if upstream_attempt else None,
            "gate_execution_ids": list(gate_ids),
        }

    async def run_role(
        self,
        *,
        executor: RoleExecutor,
        role: str,
        order_id: str,
        operation_key: str,
        execution_id: str,
        attempt_index: int = 1,
        candidate_revision: int | None = None,
        previous_attempt: RoleAttempt | None = None,
        gate_ids: list[str] | None = None,
    ) -> RoleAttempt:
        if role not in ROLE_ORDER:
            raise HandoffValidationError(role, [{"loc": ["role"], "msg": f"unknown role {role}"}])
        if role == "deploy" and not gate_ids:
            raise HandoffValidationError(
                role,
                [{"loc": ["gate_execution_ids"], "msg": "deploy requires gate evidence"}],
            )
        if role == "qa" and self._gate_provider is None and not gate_ids:
            logger.warning("qa handoff without gate provider or explicit gate_ids")

        attempt_id = str(uuid.uuid4())
        upstream_attempt = previous_attempt or self._sealed_by_role.get(ROLE_CHAIN.get(role, ""))
        if candidate_revision is None:
            candidate_revision = 1 if upstream_attempt is None else upstream_attempt.candidate_revision + 1

        if role != "product" and upstream_attempt is None:
            raise HandoffValidationError(
                role,
                [{"loc": ["upstream"], "msg": f"missing upstream attempt for role {role}"}],
            )
        if (
            upstream_attempt is not None
            and candidate_revision <= upstream_attempt.candidate_revision
        ):
            raise HandoffValidationError(
                role,
                [
                    {
                        "loc": ["candidate_revision"],
                        "msg": (
                            f"stale revision: {candidate_revision} <= upstream "
                            f"{upstream_attempt.candidate_revision}"
                        ),
                    }
                ],
            )

        upstream_payload = upstream_attempt.sealed if upstream_attempt else None

        if role != "product" and upstream_payload is not None:
            self._chain.admit(role, self._skeleton_for(role, order_id, upstream_attempt), upstream_payload)
            self._emit(
                "handoff_admitted",
                {
                    "order_id": order_id,
                    "role": role,
                    "attempt_id": attempt_id,
                    "upstream_attempt_id": upstream_attempt.attempt_id,
                    "upstream_hash": upstream_attempt.candidate_hash,
                },
            )

        payload = await executor.execute(
            role=role,
            order_id=order_id,
            upstream=upstream_payload,
            attempt_index=attempt_index,
            candidate_revision=candidate_revision,
        )
        if not isinstance(payload, dict):
            raise HandoffValidationError(
                role, [{"loc": ["payload"], "msg": "executor returned non-dict payload"}]
            )

        # Inject upstream hash so the contract's cross-reference is satisfied
        # without forcing every executor to re-derive it. Only adds the field
        # if the executor did not supply its own (lets executors override for
        # tests/special cases).
        if upstream_attempt is not None:
            from .handoff_contracts import _UPSTREAM_HASH_FIELD, _UPSTREAM_HASH_SOURCE

            hash_field = _UPSTREAM_HASH_FIELD.get(role)
            upstream_role = ROLE_CHAIN.get(role)
            if hash_field and upstream_role and hash_field not in payload:
                source_field = _UPSTREAM_HASH_SOURCE[upstream_role]
                payload = {**payload, hash_field: upstream_attempt.sealed.get(source_field, "")}

        sealed = self._chain.seal(role, payload)
        candidate_hash = canonical_hash(
            {"role": role, "payload": sealed, "candidate_revision": candidate_revision}
        )

        # operation_key idempotency is role-scoped: the same logical operation
        # key legitimately carries different payloads across role transitions
        # (product PRD vs architect spec vs dev diff).
        key = (f"{role}:{order_id}", operation_key)
        existing = self._keyed_attempts.get(key)
        if existing is not None and existing != candidate_hash and attempt_index == 1:
            raise HandoffValidationError(
                role,
                [
                    {
                        "loc": ["operation_key"],
                        "msg": "duplicate operation_key with different payload at attempt_index=1",
                    }
                ],
            )
        self._keyed_attempts[key] = candidate_hash

        attempt = RoleAttempt(
            role=role,
            attempt_id=attempt_id,
            attempt_index=attempt_index,
            candidate_revision=candidate_revision,
            candidate_hash=candidate_hash,
            sealed=sealed,
            upstream_ref=upstream_attempt.attempt_id if upstream_attempt else None,
        )
        self._sealed_by_role[role] = attempt

        envelope = self._make_envelope(
            role=role,
            order_id=order_id,
            operation_key=operation_key,
            execution_id=execution_id,
            attempt_id=attempt_id,
            attempt_index=attempt_index,
            candidate_revision=candidate_revision,
            upstream_attempt=upstream_attempt,
            gate_ids=gate_ids or [],
        )
        self._emit(
            "handoff_sealed",
            {
                "order_id": order_id,
                "role": role,
                "attempt_id": attempt_id,
                "candidate_hash": candidate_hash,
                "envelope": envelope,
            },
        )
        logger.info(
            "role sealed order=%s role=%s attempt=%d rev=%d hash=%s",
            order_id,
            role,
            attempt_index,
            candidate_revision,
            candidate_hash[:12],
        )
        return attempt

    @staticmethod
    def _skeleton_for(
        role: str, order_id: str, upstream_attempt: RoleAttempt | None
    ) -> dict[str, Any]:
        # admission only validates the upstream hash linkage; the role-specific
        # payload is produced by the executor and validated by seal().
        if role == "architect":
            return {
                "order_id": order_id,
                "prd_hash": upstream_attempt.sealed["spec_hash"] if upstream_attempt else "",
                "components": [{"name": "x", "kind": "module", "responsibility": "y"}],
                "data_flow": "x",
                "tech_stack": ["x"],
            }
        if role == "dev":
            return {
                "order_id": order_id,
                "arch_hash": upstream_attempt.sealed["spec_hash"] if upstream_attempt else "",
                "files_changed": [{"path": "x", "change": "add"}],
                "test_files": ["x"],
                "diff_summary": "x",
            }
        if role == "qa":
            return {
                "order_id": order_id,
                "code_hash": upstream_attempt.sealed["diff_hash"] if upstream_attempt else "",
                "results": [{"name": "x", "outcome": "passed"}],
                "pass_rate": 1.0,
            }
        if role == "deploy":
            return {
                "order_id": order_id,
                "test_hash": upstream_attempt.sealed["report_hash"] if upstream_attempt else "",
                "status": "deployed",
            }
        return {"order_id": order_id}

    def get_sealed(self, role: str) -> RoleAttempt | None:
        return self._sealed_by_role.get(role)

    def snapshot(self) -> dict[str, Any]:
        return {
            "schema_version": self._schema_version,
            "contract_version": self._contract_version,
            "sealed": {
                role: {
                    "attempt_id": a.attempt_id,
                    "attempt_index": a.attempt_index,
                    "candidate_revision": a.candidate_revision,
                    "candidate_hash": a.candidate_hash,
                    "sealed": a.sealed,
                    "upstream_ref": a.upstream_ref,
                }
                for role, a in self._sealed_by_role.items()
            },
            "keyed_attempts": {f"{k[0]}:{k[1]}": v for k, v in self._keyed_attempts.items()},
        }

    def persist(self, store, *, session_id: str, graph_id: str = "five-role") -> int:
        """Write snapshot into AgentStore checkpoint table. PR-B (#905):
        restart replay must produce identical decisions; the persisted
        snapshot is the source of truth for restore()."""
        snapshot = self.snapshot()
        snapshot["session_id"] = session_id
        return store.save_checkpoint(
            graph_id=graph_id,
            session_id=session_id,
            node_id="role_orchestrator",
            state=snapshot,
        )

    @classmethod
    def restore(cls, store, *, session_id: str, graph_id: str = "five-role", **init_kwargs) -> "RoleOrchestrator":
        """Restore from latest persisted snapshot. Decisions replay
        identically because sealed artifacts and keyed_attempts are
        rehydrated; candidate_revision stays monotonic."""
        cp = store.load_latest_checkpoint(session_id=session_id, graph_id=graph_id)
        orch = cls(**init_kwargs)
        if cp is None:
            logger.info("role orchestrator restore: no snapshot for session=%s", session_id)
            return orch
        state = cp.context_json if hasattr(cp, "context_json") else ""
        if isinstance(state, str):
            import json

            state = json.loads(state) if state else {}
        if state.get("schema_version") != HANDOFF_SCHEMA_VERSION:
            logger.warning(
                "role orchestrator restore: schema mismatch %s vs %s",
                state.get("schema_version"),
                HANDOFF_SCHEMA_VERSION,
            )
            return orch
        for role, a in (state.get("sealed") or {}).items():
            orch._sealed_by_role[role] = RoleAttempt(
                role=role,
                attempt_id=a["attempt_id"],
                attempt_index=a["attempt_index"],
                candidate_revision=a["candidate_revision"],
                candidate_hash=a["candidate_hash"],
                sealed=a["sealed"],
                upstream_ref=a.get("upstream_ref"),
            )
        for k, v in (state.get("keyed_attempts") or {}).items():
            # stored format "role:order_id:operation_key" — split at last ":"
            role_order, _, op_key = k.rpartition(":")
            if role_order and op_key:
                orch._keyed_attempts[(role_order, op_key)] = v
        logger.info(
            "role orchestrator restored session=%s roles=%d",
            session_id,
            len(orch._sealed_by_role),
        )
        return orch
