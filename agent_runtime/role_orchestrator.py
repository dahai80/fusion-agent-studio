from __future__ import annotations

import copy
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from fusion_core.parse import parse_llm_json

from .handoff_contracts import (
    ROLE_CHAIN,
    HandoffChain,
    HandoffValidationError,
    canonical_hash,
)

logger = logging.getLogger(__name__)

HANDOFF_SCHEMA_VERSION = "handoff.v2"
HANDOFF_CONTRACT_VERSION = "five-role.v2"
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


class AgentRuntimeRoleExecutor:
    def __init__(self, runtime: Any, graphs: dict[str, Any]) -> None:
        self.runtime = runtime
        self.graphs = graphs

    async def execute(
        self,
        *,
        role: str,
        order_id: str,
        upstream: dict[str, Any] | None,
        attempt_index: int,
        candidate_revision: int,
        execution_id: str,
        attempt_id: str,
    ) -> dict[str, Any]:
        graph = self.graphs.get(role)
        if graph is None:
            raise HandoffValidationError(
                role, [{"loc": ["graph"], "msg": f"no production graph for role {role}"}]
            )
        from .context import AgentContext, AgentEventType

        session_id = (
            f"{order_id}:{execution_id}:{role}:{attempt_index}:{candidate_revision}:{attempt_id}"
        )
        ctx = AgentContext(session_id=session_id, role=role)
        ctx.metadata.update(
            {
                "order_id": order_id,
                "execution_id": execution_id,
                "attempt_id": attempt_id,
                "attempt_index": attempt_index,
                "candidate_revision": candidate_revision,
            }
        )
        initial_input = json.dumps({"order_id": order_id, "upstream": upstream}, ensure_ascii=False)
        content = ""
        terminal = False
        async for event in self.runtime.execute_graph(graph, initial_input, context=ctx):
            if event.type == AgentEventType.ERROR:
                raise HandoffValidationError(
                    role, [{"loc": ["runtime"], "msg": event.content or "role execution failed"}]
                )
            if event.type == AgentEventType.RESULT and event.content and not content:
                content = event.content
            if event.type == AgentEventType.END:
                terminal = event.metadata.get("stop_reason") == "end_turn"
        if not terminal:
            raise HandoffValidationError(
                role,
                [{"loc": ["runtime"], "msg": "role graph lacked successful terminal completion"}],
            )
        if not content:
            for message in reversed(ctx.messages):
                if message.get("role") == "assistant" and message.get("content"):
                    content = str(message["content"])
                    break
        if not content:
            raise HandoffValidationError(
                role, [{"loc": ["payload"], "msg": "role graph produced no structured payload"}]
            )
        try:
            payload = parse_llm_json(content)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HandoffValidationError(
                role, [{"loc": ["payload"], "msg": f"invalid role JSON: {exc}"}]
            ) from exc
        if not isinstance(payload, dict):
            raise HandoffValidationError(
                role, [{"loc": ["payload"], "msg": "role graph JSON must be an object"}]
            )
        logger.info("role graph completed order=%s role=%s", order_id, role)
        return payload


@dataclass
class RoleAttempt:
    role: str
    order_id: str
    attempt_id: str
    attempt_index: int
    candidate_revision: int
    candidate_hash: str
    sealed: dict[str, Any]
    upstream_ref: str | None
    gate_execution_ids: list[str]

    @classmethod
    def from_dict(cls, role: str, data: dict[str, Any]) -> RoleAttempt:
        return cls(
            role=role,
            order_id=data["order_id"],
            attempt_id=data["attempt_id"],
            attempt_index=data["attempt_index"],
            candidate_revision=data["candidate_revision"],
            candidate_hash=data["candidate_hash"],
            sealed=data["sealed"],
            upstream_ref=data.get("upstream_ref"),
            gate_execution_ids=list(data.get("gate_execution_ids") or []),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "order_id": self.order_id,
            "attempt_id": self.attempt_id,
            "attempt_index": self.attempt_index,
            "candidate_revision": self.candidate_revision,
            "candidate_hash": self.candidate_hash,
            "sealed": copy.deepcopy(self.sealed),
            "upstream_ref": self.upstream_ref,
            "gate_execution_ids": list(self.gate_execution_ids),
        }


class RoleOrchestrator:
    def __init__(
        self,
        *,
        chain: HandoffChain | None = None,
        trajectory: Any = None,
        gate_provider: GateEvidenceProvider | None = None,
        store: Any = None,
        runtime: Any = None,
        role_graphs: dict[str, Any] | None = None,
        schema_version: str = HANDOFF_SCHEMA_VERSION,
        contract_version: str = HANDOFF_CONTRACT_VERSION,
        reward_recorder: Any | None = None,
    ) -> None:
        self._chain = chain or HandoffChain()
        self._trajectory = trajectory
        self._gate_provider = gate_provider
        self._store = store
        self._schema_version = schema_version
        self._contract_version = contract_version
        self._reward_recorder = reward_recorder
        self._reward_recorded: set[str] = set()
        self._order_id = ""
        self._sealed_by_role: dict[str, RoleAttempt] = {}
        self._attempts: dict[str, RoleAttempt] = {}
        self._keyed_attempts: dict[tuple[str, str, str], str] = {}
        self._transitions: list[dict[str, Any]] = []
        self._executor = (
            AgentRuntimeRoleExecutor(runtime, role_graphs or {}) if runtime is not None else None
        )
        logger.info("RoleOrchestrator init schema=%s contract=%s", schema_version, contract_version)

    def _record_reward(self, record: dict[str, Any]) -> None:
        # Per-role reward data for the night loop (Stronger-MAS borrow):
        # one record per role attempt with role/turn tags and role-local
        # outcome fields. Optional injected callable; absent recorder is a
        # no-op and changes no behavior.
        if self._reward_recorder is None:
            return
        try:
            self._reward_recorder(record)
        except Exception:
            logger.exception("reward recorder failed; continuing role execution")

    def _reward_context(
        self,
        *,
        role: str,
        order_id: str,
        execution_id: str,
        attempt_id: str,
        attempt_index: int,
        candidate_revision: int,
    ) -> dict[str, Any]:
        return {
            "role": role,
            "turn": ROLE_ORDER.index(role) if role in ROLE_ORDER else -1,
            "order_id": order_id,
            "execution_id": execution_id,
            "attempt_id": attempt_id,
            "attempt_index": attempt_index,
            "candidate_revision": candidate_revision,
        }

    def _record_seal_reward(self, attempt: RoleAttempt, execution_id: str) -> None:
        if self._reward_recorder is None or attempt.attempt_id in self._reward_recorded:
            return
        self._reward_recorded.add(attempt.attempt_id)
        ctx = self._reward_context(
            role=attempt.role,
            order_id=attempt.order_id,
            execution_id=execution_id,
            attempt_id=attempt.attempt_id,
            attempt_index=attempt.attempt_index,
            candidate_revision=attempt.candidate_revision,
        )
        role = attempt.role
        if role != "product":
            upstream_role = ROLE_CHAIN.get(role)
            ctx["upstream_role"] = upstream_role
            ctx["upstream_admit_ok"] = True
        sealed = attempt.sealed
        if role == "architect":
            ctx["component_count"] = len(sealed.get("components", []))
        elif role == "dev":
            ctx["files_changed"] = len(sealed.get("files_changed", []))
        elif role == "qa":
            ctx["pass_rate"] = sealed.get("pass_rate")
            ctx["gate_execution_ids"] = list(attempt.gate_execution_ids)
        elif role == "deploy":
            ctx["gate_evidence_complete"] = bool(attempt.gate_execution_ids)
        self._record_reward(
            {
                "component": "role_chain/%s" % role,
                "verdict": "seal",
                "eval_context": ctx,
                "provenance": "fusion-agent-studio/role_orchestrator",
            }
        )

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        event = {"type": kind, **payload}
        if kind.startswith("handoff_"):
            self._transitions.append(event)
            execution_id = str(
                payload.get("execution_id")
                or (payload.get("envelope") or {}).get("execution_id")
                or ""
            )
            if self._store is not None and execution_id:
                try:
                    self.persist(self._store, session_id=execution_id)
                except Exception as exc:
                    logger.exception(
                        "handoff checkpoint failed kind=%s execution=%s: %s",
                        kind,
                        execution_id,
                        exc,
                    )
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
        executor: RoleExecutor | None = None,
        role: str,
        order_id: str,
        operation_key: str,
        execution_id: str,
        attempt_index: int = 1,
        candidate_revision: int | None = None,
        previous_attempt: RoleAttempt | None = None,
        gate_ids: list[str] | None = None,
    ) -> RoleAttempt:
        attempt_id = str(uuid.uuid4())
        try:
            return await self._run_role(
                executor=executor,
                role=role,
                order_id=order_id,
                operation_key=operation_key,
                execution_id=execution_id,
                attempt_index=attempt_index,
                candidate_revision=candidate_revision,
                previous_attempt=previous_attempt,
                gate_ids=gate_ids,
                attempt_id=attempt_id,
            )
        except Exception as exc:
            errors = exc.errors if isinstance(exc, HandoffValidationError) else []
            is_admit_failure = (
                any((e.get("loc") or [""])[0] == "upstream" for e in errors) if errors else False
            )
            if self._reward_recorder is not None and attempt_id not in self._reward_recorded:
                self._reward_recorded.add(attempt_id)
                ctx = self._reward_context(
                    role=role,
                    order_id=order_id,
                    execution_id=execution_id,
                    attempt_id=attempt_id,
                    attempt_index=attempt_index,
                    candidate_revision=candidate_revision if candidate_revision is not None else 0,
                )
                if is_admit_failure:
                    ctx["upstream_role"] = ROLE_CHAIN.get(role)
                    ctx["upstream_admit_ok"] = False
                ctx["reject_reason"] = str(exc)[:500]
                self._record_reward(
                    {
                        "component": "role_chain/%s" % role,
                        "verdict": "admit_reject" if is_admit_failure else "reject",
                        "eval_context": ctx,
                        "provenance": "fusion-agent-studio/role_orchestrator",
                    }
                )
            self._emit(
                "handoff_rejected",
                {
                    "order_id": order_id,
                    "role": role,
                    "execution_id": execution_id,
                    "operation_key": operation_key,
                    "attempt_id": attempt_id,
                    "attempt_index": attempt_index,
                    "candidate_revision": candidate_revision,
                    "gate_execution_ids": list(gate_ids or []),
                    "errors": errors or [{"loc": ["runtime"], "msg": str(exc)}],
                },
            )
            logger.warning("role rejected order=%s role=%s error=%s", order_id, role, exc)
            raise

    @staticmethod
    def _validate_gate_ids(role: str, gate_ids: list[Any]) -> list[str]:
        if (
            not gate_ids
            or any(not isinstance(item, str) or not item.strip() for item in gate_ids)
            or len(set(gate_ids)) != len(gate_ids)
        ):
            raise HandoffValidationError(
                role,
                [
                    {
                        "loc": ["gate_execution_ids"],
                        "msg": "gate evidence requires nonblank unique string IDs",
                    }
                ],
            )
        return list(gate_ids)

    async def _run_role(
        self,
        *,
        executor: RoleExecutor | None = None,
        role: str,
        order_id: str,
        operation_key: str,
        execution_id: str,
        attempt_index: int = 1,
        candidate_revision: int | None = None,
        previous_attempt: RoleAttempt | None = None,
        gate_ids: list[str] | None = None,
        attempt_id: str = "",
    ) -> RoleAttempt:
        attempt_id = attempt_id or str(uuid.uuid4())
        if role not in ROLE_ORDER:
            raise HandoffValidationError(role, [{"loc": ["role"], "msg": f"unknown role {role}"}])
        if not self._order_id:
            self._order_id = order_id
        elif order_id != self._order_id:
            raise HandoffValidationError(
                role,
                [
                    {
                        "loc": ["order_id"],
                        "msg": f"different order {order_id!r}; orchestrator is bound to {self._order_id!r}",
                    }
                ],
            )
        executor = executor or self._executor
        if executor is None:
            raise HandoffValidationError(
                role, [{"loc": ["executor"], "msg": "no role executor configured"}]
            )
        if role == "qa" and not gate_ids and self._gate_provider is None:
            raise HandoffValidationError(
                role,
                [{"loc": ["gate_execution_ids"], "msg": f"{role} requires gate evidence"}],
            )
        upstream_attempt = previous_attempt or self._sealed_by_role.get(ROLE_CHAIN.get(role, ""))
        active_attempt = self._sealed_by_role.get(role)
        initial_key = (role, order_id, operation_key)
        initial_retry = attempt_index == 1 and initial_key in self._keyed_attempts
        if candidate_revision is None:
            candidate_revision = (
                max([0, *(a.candidate_revision for a in self._attempts.values())]) + 1
            )
        if attempt_index < 1:
            raise HandoffValidationError(
                role, [{"loc": ["attempt_index"], "msg": "attempt_index must be positive"}]
            )
        if (
            active_attempt is not None
            and not initial_retry
            and attempt_index <= active_attempt.attempt_index
        ):
            raise HandoffValidationError(
                role, [{"loc": ["attempt_index"], "msg": "stale role attempt index"}]
            )
        if any(a.candidate_revision == candidate_revision for a in self._attempts.values()):
            raise HandoffValidationError(
                role, [{"loc": ["candidate_revision"], "msg": "duplicate candidate revision"}]
            )
        if (
            active_attempt is not None
            and not initial_retry
            and candidate_revision <= active_attempt.candidate_revision
        ):
            raise HandoffValidationError(
                role, [{"loc": ["candidate_revision"], "msg": "stale role candidate revision"}]
            )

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

        upstream_payload = copy.deepcopy(upstream_attempt.sealed) if upstream_attempt else None

        payload = await executor.execute(
            role=role,
            order_id=order_id,
            upstream=copy.deepcopy(upstream_payload),
            attempt_index=attempt_index,
            candidate_revision=candidate_revision,
            execution_id=execution_id,
            attempt_id=attempt_id,
        )
        if not isinstance(payload, dict):
            raise HandoffValidationError(
                role, [{"loc": ["payload"], "msg": "executor returned non-dict payload"}]
            )
        if payload.get("order_id") != order_id:
            raise HandoffValidationError(
                role, [{"loc": ["order_id"], "msg": "payload order mismatch"}]
            )

        if upstream_attempt is not None:
            from .handoff_contracts import _UPSTREAM_HASH_FIELD, _UPSTREAM_HASH_SOURCE

            hash_field = _UPSTREAM_HASH_FIELD.get(role)
            upstream_role = ROLE_CHAIN.get(role)
            if hash_field and upstream_role and hash_field not in payload:
                source_field = _UPSTREAM_HASH_SOURCE[upstream_role]
                payload = {**payload, hash_field: upstream_attempt.sealed.get(source_field, "")}

        # Validate actual executor output against the defensive upstream copy.
        if role != "product" and upstream_payload is not None:
            try:
                self._chain.admit(role, payload, upstream_payload)
            except HandoffValidationError:
                if self._reward_recorder is not None and attempt_id not in self._reward_recorded:
                    self._reward_recorded.add(attempt_id)
                    ctx = self._reward_context(
                        role=role,
                        order_id=order_id,
                        execution_id=execution_id,
                        attempt_id=attempt_id,
                        attempt_index=attempt_index,
                        candidate_revision=candidate_revision,
                    )
                    ctx["upstream_role"] = ROLE_CHAIN.get(role)
                    ctx["upstream_admit_ok"] = False
                    self._record_reward(
                        {
                            "component": "role_chain/%s" % role,
                            "verdict": "admit_reject",
                            "eval_context": ctx,
                            "provenance": "fusion-agent-studio/role_orchestrator",
                        }
                    )
                raise
            self._emit(
                "handoff_admitted",
                {
                    "order_id": order_id,
                    "role": role,
                    "attempt_id": attempt_id,
                    "execution_id": execution_id,
                    "candidate_revision": candidate_revision,
                    "upstream_attempt_id": upstream_attempt.attempt_id,
                    "upstream_hash": upstream_attempt.candidate_hash,
                },
            )
        sealed = self._chain.seal(role, payload)
        candidate_hash = canonical_hash(
            {"role": role, "payload": sealed, "candidate_revision": candidate_revision}
        )
        if role == "qa":
            supplied_gate_ids = list(gate_ids or [])
            if self._gate_provider is not None:
                evidenced_gate_ids = list(
                    self._gate_provider.gate_execution_ids(
                        order_id=order_id,
                        role=role,
                        candidate_hash=candidate_hash,
                    )
                )
                if not evidenced_gate_ids or (
                    supplied_gate_ids and supplied_gate_ids != evidenced_gate_ids
                ):
                    raise HandoffValidationError(
                        role,
                        [
                            {
                                "loc": ["gate_execution_ids"],
                                "msg": "gate evidence mismatch for exact candidate hash",
                            }
                        ],
                    )
                gate_ids = self._validate_gate_ids(role, evidenced_gate_ids)
            else:
                gate_ids = self._validate_gate_ids(role, supplied_gate_ids)
        elif role == "deploy":
            required_gate_ids = self._validate_gate_ids(
                role, list(upstream_attempt.gate_execution_ids)
            )
            supplied_gate_ids = list(required_gate_ids if gate_ids is None else gate_ids)
            if not required_gate_ids or supplied_gate_ids != required_gate_ids:
                raise HandoffValidationError(
                    role,
                    [
                        {
                            "loc": ["gate_execution_ids"],
                            "msg": "gate evidence mismatch for upstream QA candidate hash",
                        }
                    ],
                )
            gate_ids = supplied_gate_ids

        # operation_key idempotency is role/order scoped.
        key = (role, order_id, operation_key)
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
            order_id=order_id,
            attempt_id=attempt_id,
            attempt_index=attempt_index,
            candidate_revision=candidate_revision,
            candidate_hash=candidate_hash,
            sealed=sealed,
            upstream_ref=upstream_attempt.attempt_id if upstream_attempt else None,
            gate_execution_ids=list(gate_ids or []),
        )
        self._attempts[attempt_id] = attempt
        self._sealed_by_role[role] = attempt
        if active_attempt is not None:
            descendants = []
            for active_role in ROLE_ORDER:
                descendant = self._sealed_by_role.get(active_role)
                if descendant is None:
                    continue
                lineage = {descendant.attempt_id}
                parent = descendant
                while parent.upstream_ref is not None:
                    parent = self._attempts[parent.upstream_ref]
                    lineage.add(parent.attempt_id)
                if active_attempt.attempt_id in lineage:
                    descendants.append(active_role)
            for descendant_role in descendants:
                del self._sealed_by_role[descendant_role]
                logger.info(
                    "role correction invalidated descendant order=%s role=%s parent=%s",
                    order_id,
                    descendant_role,
                    role,
                )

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
        self._record_seal_reward(attempt, execution_id)
        logger.info(
            "role sealed order=%s role=%s attempt=%d rev=%d hash=%s",
            order_id,
            role,
            attempt_index,
            candidate_revision,
            candidate_hash[:12],
        )
        return attempt

    def get_sealed(self, role: str) -> RoleAttempt | None:
        return self._sealed_by_role.get(role)

    def snapshot(self) -> dict[str, Any]:
        return {
            "schema_version": self._schema_version,
            "contract_version": self._contract_version,
            "order_id": self._order_id,
            "sealed": {role: attempt.to_dict() for role, attempt in self._sealed_by_role.items()},
            "attempts": [attempt.to_dict() for attempt in self._attempts.values()],
            "keyed_attempts": [
                {
                    "role": role,
                    "order_id": order_id,
                    "operation_key": operation_key,
                    "candidate_hash": candidate_hash,
                }
                for (role, order_id, operation_key), candidate_hash in self._keyed_attempts.items()
            ],
            "transitions": copy.deepcopy(self._transitions),
        }

    def persist(self, store, *, session_id: str, graph_id: str = "five-role") -> int:
        snapshot = self.snapshot()
        snapshot["session_id"] = session_id
        logger.info("persist role orchestrator session=%s", session_id)
        return store.save_checkpoint(
            graph_id=graph_id,
            session_id=session_id,
            node_id="role_orchestrator",
            state=snapshot,
        )

    @classmethod
    def restore(
        cls, store, *, session_id: str, graph_id: str = "five-role", **init_kwargs
    ) -> "RoleOrchestrator":
        cp = store.load_latest_checkpoint(session_id=session_id, graph_id=graph_id)
        orch = cls(**init_kwargs)
        if cp is None:
            logger.info("role orchestrator restore: no snapshot for session=%s", session_id)
            return orch
        state = cp.context_json if hasattr(cp, "context_json") else ""
        try:
            if isinstance(state, str):
                state = json.loads(state) if state else {}
            if not isinstance(state, dict):
                raise HandoffValidationError(
                    "restore", [{"loc": ["snapshot"], "msg": "snapshot must be an object"}]
                )
            if (
                state.get("schema_version") != orch._schema_version
                or state.get("contract_version") != orch._contract_version
            ):
                raise HandoffValidationError(
                    "restore",
                    [
                        {
                            "loc": ["schema_version"],
                            "msg": "unknown handoff schema or contract version",
                        }
                    ],
                )
            order_id = state.get("order_id")
            if not isinstance(order_id, str) or not order_id.strip():
                raise HandoffValidationError(
                    "restore", [{"loc": ["order_id"], "msg": "missing bound order"}]
                )
            raw_attempts = state.get("attempts")
            raw_sealed = state.get("sealed")
            raw_keys = state.get("keyed_attempts")
            raw_transitions = state.get("transitions")
            if (
                not isinstance(raw_attempts, list)
                or not isinstance(raw_sealed, dict)
                or not isinstance(raw_keys, list)
                or not isinstance(raw_transitions, list)
                or set(raw_sealed) - set(ROLE_ORDER)
            ):
                raise HandoffValidationError(
                    "restore", [{"loc": ["snapshot"], "msg": "invalid snapshot structure"}]
                )
            for raw_attempt in raw_attempts:
                if not isinstance(raw_attempt, dict):
                    raise HandoffValidationError(
                        "restore", [{"loc": ["attempts"], "msg": "invalid attempt record"}]
                    )
                role = raw_attempt.get("role")
                if role not in ROLE_ORDER:
                    raise HandoffValidationError(
                        "restore", [{"loc": ["role"], "msg": "unknown restored role"}]
                    )
                attempt = RoleAttempt.from_dict(role, raw_attempt)
                if attempt.order_id != order_id or attempt.sealed.get("order_id") != order_id:
                    raise HandoffValidationError(
                        role, [{"loc": ["order_id"], "msg": "restored payload order mismatch"}]
                    )
                if attempt.attempt_id in orch._attempts:
                    raise HandoffValidationError(
                        role, [{"loc": ["attempt_id"], "msg": "duplicate restored attempt"}]
                    )
                if any(
                    a.candidate_revision == attempt.candidate_revision
                    for a in orch._attempts.values()
                ):
                    raise HandoffValidationError(
                        role,
                        [{"loc": ["candidate_revision"], "msg": "duplicate restored revision"}],
                    )
                sealed = orch._chain.seal(role, attempt.sealed)
                candidate_hash = canonical_hash(
                    {
                        "role": role,
                        "payload": sealed,
                        "candidate_revision": attempt.candidate_revision,
                    }
                )
                if sealed != attempt.sealed or candidate_hash != attempt.candidate_hash:
                    raise HandoffValidationError(
                        role, [{"loc": ["candidate_hash"], "msg": "candidate hash mismatch"}]
                    )
                if attempt.upstream_ref is not None:
                    upstream = orch._attempts.get(attempt.upstream_ref)
                    if upstream is None or upstream.role != ROLE_CHAIN.get(role):
                        raise HandoffValidationError(
                            role, [{"loc": ["upstream_ref"], "msg": "missing restored upstream"}]
                        )
                    orch._chain.admit(role, sealed, upstream.sealed)
                    if attempt.candidate_revision <= upstream.candidate_revision:
                        raise HandoffValidationError(
                            role,
                            [{"loc": ["candidate_revision"], "msg": "stale restored revision"}],
                        )
                elif role != "product":
                    raise HandoffValidationError(
                        role, [{"loc": ["upstream_ref"], "msg": "missing restored upstream"}]
                    )
                if role == "qa":
                    attempt.gate_execution_ids = cls._validate_gate_ids(
                        role, attempt.gate_execution_ids
                    )
                if role == "deploy":
                    upstream = orch._attempts[attempt.upstream_ref]
                    if attempt.gate_execution_ids != upstream.gate_execution_ids:
                        raise HandoffValidationError(
                            role,
                            [{"loc": ["gate_execution_ids"], "msg": "restored gate mismatch"}],
                        )
                orch._attempts[attempt.attempt_id] = attempt
            for role, data in raw_sealed.items():
                if not isinstance(data, dict):
                    raise HandoffValidationError(
                        "restore", [{"loc": ["sealed"], "msg": "invalid active attempt"}]
                    )
                sealed = orch._chain.seal(role, data.get("sealed"))
                candidate_hash = canonical_hash(
                    {
                        "role": role,
                        "payload": sealed,
                        "candidate_revision": data.get("candidate_revision"),
                    }
                )
                if sealed != data.get("sealed") or candidate_hash != data.get("candidate_hash"):
                    raise HandoffValidationError(
                        role, [{"loc": ["sealed"], "msg": "sealed artifact hash mismatch"}]
                    )
                attempt = orch._attempts.get(data.get("attempt_id"))
                if attempt is None or attempt.role != role or attempt.to_dict() != data:
                    raise HandoffValidationError(
                        role, [{"loc": ["sealed"], "msg": "active attempt mismatch"}]
                    )
                upstream_role = ROLE_CHAIN.get(role)
                if upstream_role is not None:
                    upstream = orch._sealed_by_role.get(upstream_role)
                    if upstream is None or upstream.attempt_id != attempt.upstream_ref:
                        raise HandoffValidationError(
                            role, [{"loc": ["upstream_ref"], "msg": "inconsistent active chain"}]
                        )
                orch._sealed_by_role[role] = attempt
            for item in raw_keys:
                if not isinstance(item, dict):
                    raise HandoffValidationError(
                        "restore", [{"loc": ["keyed_attempts"], "msg": "invalid operation record"}]
                    )
                key = (item["role"], item["order_id"], item["operation_key"])
                if key[0] not in ROLE_ORDER or key[1] != order_id or not key[2]:
                    raise HandoffValidationError(
                        "restore", [{"loc": ["keyed_attempts"], "msg": "invalid operation key"}]
                    )
                if item["candidate_hash"] not in {
                    a.candidate_hash for a in orch._attempts.values()
                }:
                    raise HandoffValidationError(
                        "restore", [{"loc": ["keyed_attempts"], "msg": "unknown operation hash"}]
                    )
                orch._keyed_attempts[key] = item["candidate_hash"]
            orch._order_id = order_id
            orch._transitions = copy.deepcopy(raw_transitions)
        except HandoffValidationError:
            raise
        except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HandoffValidationError(
                "restore", [{"loc": ["snapshot"], "msg": f"invalid snapshot: {exc}"}]
            ) from exc
        logger.info(
            "role orchestrator restored session=%s roles=%d",
            session_id,
            len(orch._sealed_by_role),
        )
        return orch
