from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "active-run.v1"
EVENT_TYPES = frozenset(
    {
        "accepted",
        "running",
        "usage",
        "cancel_requested",
        "paused",
        "completed",
        "failed",
        "canceled",
        "outcome_unknown",
    }
)
TERMINAL_EVENTS = frozenset({"completed", "failed", "canceled", "outcome_unknown"})
TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "outcome_unknown", "cancel_timeout"})
ACTIVE_STATES = frozenset({"accepted", "running", "cancel_requested"})


class RunControlValidationError(ValueError):
    pass


class ActiveRunControl:
    def __init__(self, db_path: str | Path):
        self.path = Path(db_path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = None
        self._open()
        logger.info("active run control opened path=%s", self.path)

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def _open(self) -> None:
        with self._lock:
            self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS run_control (
                    execution_id TEXT PRIMARY KEY,
                    contract_version TEXT NOT NULL,
                    order_id TEXT NOT NULL DEFAULT '',
                    operation_key TEXT NOT NULL DEFAULT '',
                    attempt_id TEXT NOT NULL DEFAULT '',
                    fencing_token INTEGER NOT NULL,
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    spec_hash TEXT NOT NULL DEFAULT '',
                    handoff_hash TEXT NOT NULL DEFAULT '',
                    sequence INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    cancel_reason TEXT NOT NULL DEFAULT '',
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    terminal_usage_ref TEXT NOT NULL DEFAULT '',
                    outstanding_resources_json TEXT NOT NULL DEFAULT '[]',
                    unresolved_operations_json TEXT NOT NULL DEFAULT '[]',
                    external_effects_json TEXT NOT NULL DEFAULT '[]',
                    checkpoint_ref TEXT NOT NULL DEFAULT '',
                    node_id TEXT NOT NULL DEFAULT '',
                    worktree_hash TEXT NOT NULL DEFAULT '',
                    artifact_hashes_json TEXT NOT NULL DEFAULT '{}',
                    model_version TEXT NOT NULL DEFAULT '',
                    handoff_version TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS run_control_events (
                    event_id TEXT PRIMARY KEY,
                    execution_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    fencing_token INTEGER NOT NULL,
                    attempt_id TEXT NOT NULL DEFAULT '',
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    accepted INTEGER NOT NULL,
                    stale INTEGER NOT NULL DEFAULT 0,
                    duplicate INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def reopen(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self._open()
            logger.info("active run control reopened path=%s", self.path)

    @staticmethod
    def _usage(value: dict[str, Any] | None, previous: dict[str, Any] | None = None) -> dict[str, Any]:
        if value is None:
            return dict(previous or {"prompt_tokens": None, "completion_tokens": None, "completeness": "unknown"})
        completeness = value.get("completeness", "unknown")
        if completeness not in {"exact", "partial", "unknown"}:
            raise RunControlValidationError("usage completeness must be exact, partial, or unknown")
        if completeness == "unknown":
            return {"prompt_tokens": None, "completion_tokens": None, "completeness": "unknown"}
        usage = {}
        for key in ("prompt_tokens", "completion_tokens"):
            count = value.get(key)
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise RunControlValidationError(f"usage {key} must be a nonnegative integer or null")
            if count is None and completeness == "exact":
                raise RunControlValidationError("exact usage requires prompt and completion counts")
            usage[key] = count
        usage["completeness"] = completeness
        return usage

    @staticmethod
    def _row_state(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "contract_version": row["contract_version"],
            "execution_id": row["execution_id"],
            "order_id": row["order_id"],
            "operation_key": row["operation_key"],
            "attempt_id": row["attempt_id"],
            "fencing_token": row["fencing_token"],
            "idempotency_key": row["idempotency_key"],
            "spec_hash": row["spec_hash"],
            "handoff_hash": row["handoff_hash"],
            "sequence": row["sequence"],
            "status": row["status"],
            "cancel_reason": row["cancel_reason"],
            "cancel_requested": bool(row["cancel_requested"]),
            "usage": json.loads(row["usage_json"]),
            "terminal_usage_ref": row["terminal_usage_ref"],
            "outstanding_resources": json.loads(row["outstanding_resources_json"]),
            "unresolved_operations": json.loads(row["unresolved_operations_json"]),
            "external_effects": json.loads(row["external_effects_json"]),
            "checkpoint_ref": row["checkpoint_ref"],
            "node_id": row["node_id"],
            "worktree_hash": row["worktree_hash"],
            "artifact_hashes": json.loads(row["artifact_hashes_json"]),
            "model_version": row["model_version"],
            "handoff_version": row["handoff_version"],
            "updated_at": row["updated_at"],
        }

    def state(self, execution_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM run_control WHERE execution_id = ?", (execution_id,)
            ).fetchone()
        return self._row_state(row) if row is not None else None

    def _event(
        self,
        execution_id: str,
        sequence: int,
        event_type: str,
        fencing_token: int,
        attempt_id: str,
        idempotency_key: str,
        accepted: bool,
        stale: bool,
        duplicate: bool,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        event = {
            "contract_version": CONTRACT_VERSION,
            "execution_id": execution_id,
            "sequence": sequence,
            "event_type": event_type,
            "fencing_token": fencing_token,
            "attempt_id": attempt_id,
            "idempotency_key": idempotency_key,
            "accepted": accepted,
            "stale": stale,
            "duplicate": duplicate,
            **payload,
        }
        self._conn.execute(
            "INSERT INTO run_control_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                execution_id,
                sequence,
                event_type,
                fencing_token,
                attempt_id,
                idempotency_key,
                int(accepted),
                int(stale),
                int(duplicate),
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                time.time(),
            ),
        )
        return event

    def append(
        self,
        execution_id: str,
        event_type: str,
        *,
        sequence: int | None = None,
        fencing_token: int = 0,
        attempt_id: str = "",
        order_id: str = "",
        operation_key: str = "",
        idempotency_key: str = "",
        spec_hash: str = "",
        handoff_hash: str = "",
        reason: str = "",
        usage: dict[str, Any] | None = None,
        terminal_usage_ref: str = "",
        outstanding_resources: list[str] | None = None,
        unresolved_operations: list[dict[str, Any]] | None = None,
        _allow_drain_reconciliation: bool = False,
        checkpoint_ref: str = "",
        node_id: str = "",
        worktree_hash: str = "",
        artifact_hashes: dict[str, str] | None = None,
        model_version: str = "",
        handoff_version: str = "",
    ) -> dict[str, Any]:
        if not execution_id.strip():
            raise RunControlValidationError("execution_id is required")
        if event_type not in EVENT_TYPES:
            raise RunControlValidationError(f"unsupported active-run event: {event_type}")
        if isinstance(fencing_token, bool) or not isinstance(fencing_token, int) or fencing_token < 0:
            raise RunControlValidationError("fencing_token must be a nonnegative integer")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM run_control WHERE execution_id = ?", (execution_id,)
                ).fetchone()
                state = self._row_state(row) if row is not None else None
                created = state is None
                if created and event_type != "accepted":
                    raise RunControlValidationError("accepted event must create an active run")
                if created and fencing_token < 1:
                    raise RunControlValidationError("initial fencing_token must be positive")
                if created:
                    self._conn.execute(
                        """
                        INSERT INTO run_control (
                            execution_id, contract_version, order_id, operation_key, attempt_id,
                            fencing_token, idempotency_key, spec_hash, handoff_hash, sequence,
                            status, usage_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'accepted', ?)
                        """,
                        (
                            execution_id,
                            CONTRACT_VERSION,
                            order_id,
                            operation_key,
                            attempt_id,
                            fencing_token,
                            idempotency_key,
                            spec_hash,
                            handoff_hash,
                            json.dumps(self._usage(None), sort_keys=True),
                        ),
                    )
                    row = self._conn.execute(
                        "SELECT * FROM run_control WHERE execution_id = ?", (execution_id,)
                    ).fetchone()
                    state = self._row_state(row)
                next_sequence = state["sequence"] + 1
                supplied_sequence = sequence if sequence is not None else next_sequence
                duplicate = not created and (
                    (
                        event_type != "accepted"
                        and sequence is not None
                        and supplied_sequence <= state["sequence"]
                    )
                    or (
                        state["status"] == event_type
                        and fencing_token == state["fencing_token"]
                        and attempt_id == state["attempt_id"]
                        and (not idempotency_key or idempotency_key == state["idempotency_key"])
                    )
                )
                if duplicate and event_type != "accepted":
                    supplied_sequence = state["sequence"]
                stale = fencing_token < state["fencing_token"] or (
                    bool(attempt_id) and attempt_id != state["attempt_id"]
                )
                if state["status"] in TERMINAL_STATES:
                    unresolved = unresolved_operations or state["unresolved_operations"]
                    resources = (
                        outstanding_resources
                        if outstanding_resources is not None
                        else state["outstanding_resources"]
                    )
                    evidence_correction = (
                        state["status"] == "canceled"
                        and event_type == "outcome_unknown"
                        and not stale
                        and bool(unresolved or resources)
                    )
                    drain_reconciliation = (
                        _allow_drain_reconciliation
                        and state["status"] == "outcome_unknown"
                        and event_type == "canceled"
                        and not stale
                        and not unresolved
                        and set(resources) <= {"async_execution"}
                    )
                    stale = not (evidence_correction or drain_reconciliation)
                accepted = not stale and not duplicate
                if accepted and fencing_token != state["fencing_token"] and event_type != "accepted":
                    raise RunControlValidationError("new fencing generation requires accepted event")
                if created or (
                    accepted and event_type == "accepted" and fencing_token == state["fencing_token"]
                ):
                    if not created:
                        next_sequence = state["sequence"] + 1
                        supplied_sequence = next_sequence
                    updates = {
                        "order_id": order_id or state["order_id"],
                        "operation_key": operation_key or state["operation_key"],
                        "attempt_id": attempt_id,
                        "fencing_token": fencing_token,
                        "idempotency_key": idempotency_key,
                        "spec_hash": spec_hash or state["spec_hash"],
                        "handoff_hash": handoff_hash or state["handoff_hash"],
                        "status": "accepted",
                        "cancel_requested": 0,
                        "cancel_reason": "",
                        "terminal_usage_ref": "",
                        "outstanding_resources_json": json.dumps(outstanding_resources or []),
                        "unresolved_operations_json": json.dumps(unresolved_operations or []),
                        "checkpoint_ref": checkpoint_ref,
                        "updated_at": time.time(),
                    }
                    if node_id:
                        updates["node_id"] = node_id
                    if worktree_hash:
                        updates["worktree_hash"] = worktree_hash
                    if artifact_hashes is not None:
                        updates["artifact_hashes_json"] = json.dumps(artifact_hashes)
                    if model_version:
                        updates["model_version"] = model_version
                    if handoff_version:
                        updates["handoff_version"] = handoff_version
                    self._conn.execute(
                        "UPDATE run_control SET "
                        + ", ".join(f"{key}=?" for key in updates)
                        + " WHERE execution_id=?",
                        (*updates.values(), execution_id),
                    )
                elif accepted and event_type == "accepted" and fencing_token > state["fencing_token"]:
                    if state["status"] in ACTIVE_STATES:
                        raise RunControlValidationError("previous fencing generation is still active")
                    next_sequence = state["sequence"] + 1
                    supplied_sequence = next_sequence
                    self._conn.execute(
                        """
                        UPDATE run_control SET order_id=?, operation_key=?, attempt_id=?,
                            fencing_token=?, idempotency_key=?, spec_hash=?, handoff_hash=?,
                            status='accepted', cancel_requested=0, cancel_reason='',
                            terminal_usage_ref='', outstanding_resources_json='[]',
                            unresolved_operations_json='[]', checkpoint_ref=''
                        WHERE execution_id=?
                        """,
                        (
                            order_id or state["order_id"],
                            operation_key or state["operation_key"],
                            attempt_id,
                            fencing_token,
                            idempotency_key,
                            spec_hash or state["spec_hash"],
                            handoff_hash or state["handoff_hash"],
                            execution_id,
                        ),
                    )
                elif accepted:
                    supplied_sequence = next_sequence
                    updates: dict[str, Any] = {"status": event_type, "updated_at": time.time()}
                    if order_id:
                        updates["order_id"] = order_id
                    if operation_key:
                        updates["operation_key"] = operation_key
                    if event_type == "cancel_requested":
                        updates["cancel_requested"] = 1
                        updates["cancel_reason"] = reason
                    if usage is not None:
                        updates["usage_json"] = json.dumps(
                            self._usage(usage, state["usage"]), sort_keys=True
                        )
                    if terminal_usage_ref:
                        updates["terminal_usage_ref"] = terminal_usage_ref
                    if outstanding_resources is not None:
                        updates["outstanding_resources_json"] = json.dumps(outstanding_resources)
                    if unresolved_operations is not None:
                        updates["unresolved_operations_json"] = json.dumps(unresolved_operations)
                    if checkpoint_ref:
                        updates["checkpoint_ref"] = checkpoint_ref
                    if node_id:
                        updates["node_id"] = node_id
                    if worktree_hash:
                        updates["worktree_hash"] = worktree_hash
                    if artifact_hashes is not None:
                        updates["artifact_hashes_json"] = json.dumps(artifact_hashes)
                    if model_version:
                        updates["model_version"] = model_version
                    if handoff_version:
                        updates["handoff_version"] = handoff_version
                    if event_type in TERMINAL_EVENTS:
                        updates["terminal_usage_ref"] = terminal_usage_ref or (
                            f"active-run://{execution_id}/events/{next_sequence}"
                        )
                    self._conn.execute(
                        "UPDATE run_control SET "
                        + ", ".join(f"{key}=?" for key in updates)
                        + " WHERE execution_id=?",
                        (*updates.values(), execution_id),
                    )
                event = self._event(
                    execution_id,
                    supplied_sequence,
                    event_type,
                    fencing_token,
                    attempt_id or state["attempt_id"],
                    idempotency_key or state["idempotency_key"],
                    accepted,
                    stale,
                    duplicate,
                    {
                        "reason": reason,
                        "usage": usage,
                        "outstanding_resources": outstanding_resources or [],
                        "unresolved_operations": unresolved_operations or [],
                    },
                )
                if accepted:
                    self._conn.execute(
                        "UPDATE run_control SET sequence=? WHERE execution_id=?",
                        (supplied_sequence, execution_id),
                    )
                self._conn.commit()
                event["state"] = self.state(execution_id)
                logger.info(
                    "active-run event execution=%s type=%s seq=%d accepted=%s stale=%s duplicate=%s",
                    execution_id,
                    event_type,
                    supplied_sequence,
                    accepted,
                    stale,
                    duplicate,
                )
                return event
            except Exception:
                self._conn.rollback()
                raise

    def reconcile_canceled_after_drain(self, execution_id: str) -> dict[str, Any] | None:
        state = self.state(execution_id)
        if state is None:
            return None
        if (
            state["status"] != "outcome_unknown"
            or state["unresolved_operations"]
            or set(state["outstanding_resources"]) - {"async_execution"}
        ):
            logger.warning(
                "cancel drain reconciliation rejected execution=%s status=%s unresolved=%d resources=%s",
                execution_id,
                state["status"],
                len(state["unresolved_operations"]),
                state["outstanding_resources"],
            )
            return state
        return self.append(
            execution_id,
            "canceled",
            fencing_token=state["fencing_token"],
            attempt_id=state["attempt_id"],
            outstanding_resources=[],
            unresolved_operations=[],
            reason="cancel drain reconciled",
            _allow_drain_reconciliation=True,
        )["state"]

    def begin_external_effect(
        self,
        execution_id: str,
        *,
        operation_key: str,
        effect_hash: str,
        fencing_token: int,
        attempt_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM run_control WHERE execution_id=?", (execution_id,)
                ).fetchone()
                state = self._row_state(row) if row is not None else None
                if state is None or state["fencing_token"] != fencing_token:
                    raise RunControlValidationError("effect requires the current fencing generation")
                if attempt_id != state["attempt_id"]:
                    raise RunControlValidationError("effect requires the current attempt")
                existing = next(
                    (
                        effect
                        for effect in state["external_effects"]
                        if effect["operation_key"] == operation_key
                    ),
                    None,
                )
                if existing is not None:
                    if existing["effect_hash"] != effect_hash:
                        raise RunControlValidationError("effect idempotency key has a different hash")
                    self._conn.commit()
                    return {"status": "receipt", "result": existing["result"], "operation_key": operation_key}
                unresolved = next(
                    (
                        operation
                        for operation in state["unresolved_operations"]
                        if operation["operation_key"] == operation_key
                    ),
                    None,
                )
                if unresolved is not None:
                    if unresolved["effect_hash"] != effect_hash:
                        raise RunControlValidationError("effect idempotency key has a different hash")
                    self._conn.commit()
                    return {"status": "unresolved", "operation_key": operation_key}
                operation = {
                    "operation_key": operation_key,
                    "effect_hash": effect_hash,
                    "attempt_id": attempt_id,
                    "fencing_token": fencing_token,
                    "started_at": time.time(),
                }
                unresolved_operations = [*state["unresolved_operations"], operation]
                self._conn.execute(
                    "UPDATE run_control SET unresolved_operations_json=?, updated_at=? WHERE execution_id=?",
                    (json.dumps(unresolved_operations), time.time(), execution_id),
                )
                self._conn.commit()
                logger.info(
                    "external effect intent persisted execution=%s operation=%s",
                    execution_id,
                    operation_key,
                )
                return {"status": "execute", "operation_key": operation_key}
            except Exception:
                self._conn.rollback()
                raise

    def settle_external_effect(
        self,
        execution_id: str,
        *,
        operation_key: str,
        result: Any,
        fencing_token: int,
        attempt_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM run_control WHERE execution_id=?", (execution_id,)
                ).fetchone()
                state = self._row_state(row) if row is not None else None
                if state is None or state["fencing_token"] != fencing_token:
                    raise RunControlValidationError("effect receipt requires current fencing generation")
                if attempt_id != state["attempt_id"]:
                    raise RunControlValidationError("effect receipt requires current attempt")
                operation = next(
                    (
                        item
                        for item in state["unresolved_operations"]
                        if item["operation_key"] == operation_key
                    ),
                    None,
                )
                if operation is None:
                    existing = next(
                        (
                            item
                            for item in state["external_effects"]
                            if item["operation_key"] == operation_key
                        ),
                        None,
                    )
                    if existing is None:
                        raise RunControlValidationError("effect receipt has no persisted intent")
                    self._conn.commit()
                    return {"duplicate": True, "result": existing["result"]}
                effect = {
                    **operation,
                    "result": result,
                    "receipt_count": 1,
                    "settled_at": time.time(),
                }
                effects = [*state["external_effects"], effect]
                unresolved = [
                    item
                    for item in state["unresolved_operations"]
                    if item["operation_key"] != operation_key
                ]
                self._conn.execute(
                    "UPDATE run_control SET external_effects_json=?, unresolved_operations_json=?, updated_at=? WHERE execution_id=?",
                    (json.dumps(effects), json.dumps(unresolved), time.time(), execution_id),
                )
                self._conn.commit()
                logger.info(
                    "external effect receipt persisted execution=%s operation=%s",
                    execution_id,
                    operation_key,
                )
                return {"duplicate": False, "result": result}
            except Exception:
                self._conn.rollback()
                raise

    def operation_receipts(self, execution_id: str) -> dict[str, Any]:
        state = self.state(execution_id)
        if state is None:
            return {}
        return {effect["operation_key"]: effect["result"] for effect in state["external_effects"]}

    def restore_effect_receipt(
        self,
        execution_id: str,
        *,
        operation_key: str,
        effect_hash: str,
        result: Any,
        fencing_token: int,
        attempt_id: str,
    ) -> None:
        state = self.state(execution_id)
        if state is None or state["fencing_token"] != fencing_token or state["attempt_id"] != attempt_id:
            raise RunControlValidationError("receipt restore requires current execution identity")
        existing = next(
            (effect for effect in state["external_effects"] if effect["operation_key"] == operation_key),
            None,
        )
        if existing is not None:
            if existing["effect_hash"] != effect_hash:
                raise RunControlValidationError("effect receipt conflicts with stored hash")
            return
        effect = {
            "operation_key": operation_key,
            "effect_hash": effect_hash,
            "result": result,
            "attempt_id": attempt_id,
            "fencing_token": fencing_token,
            "receipt_count": 1,
            "restored_at": time.time(),
        }
        unresolved = [
            operation
            for operation in state["unresolved_operations"]
            if operation["operation_key"] != operation_key
        ]
        with self._lock:
            self._conn.execute(
                "UPDATE run_control SET external_effects_json=?, unresolved_operations_json=?, updated_at=? WHERE execution_id=?",
                (
                    json.dumps([*state["external_effects"], effect]),
                    json.dumps(unresolved),
                    time.time(),
                    execution_id,
                ),
            )
            self._conn.commit()
        logger.info("effect receipt restored execution=%s operation=%s", execution_id, operation_key)

    def record_external_effect(
        self, execution_id: str, *, operation_key: str, effect_hash: str, fencing_token: int
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            state = self.state(execution_id)
            if state is None or fencing_token != state["fencing_token"]:
                self._conn.rollback()
                raise RunControlValidationError("effect requires the current fencing generation")
            effects = state["external_effects"]
            existing = next((e for e in effects if e["operation_key"] == operation_key), None)
            duplicate = existing is not None
            if existing is not None:
                if existing["effect_hash"] != effect_hash:
                    self._conn.rollback()
                    raise RunControlValidationError("effect idempotency key has a different hash")
                existing["receipt_count"] += 1
            else:
                effects.append(
                    {"operation_key": operation_key, "effect_hash": effect_hash, "receipt_count": 1}
                )
            unresolved = [
                operation
                for operation in state["unresolved_operations"]
                if operation.get("operation_key") != operation_key
            ]
            self._conn.execute(
                "UPDATE run_control SET external_effects_json=?, unresolved_operations_json=?, updated_at=? WHERE execution_id=?",
                (json.dumps(effects), json.dumps(unresolved), time.time(), execution_id),
            )
            self._conn.commit()
            return {"duplicate": duplicate, "state": self.state(execution_id)}

    def events(self, execution_id: str, *, include_stale: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM run_control_events WHERE execution_id=? ORDER BY sequence, created_at",
                (execution_id,),
            ).fetchall()
        result = []
        for row in rows:
            if row["stale"] and not include_stale:
                continue
            result.append(
                {
                    "execution_id": row["execution_id"],
                    "sequence": row["sequence"],
                    "event_type": row["event_type"],
                    "fencing_token": row["fencing_token"],
                    "attempt_id": row["attempt_id"],
                    "idempotency_key": row["idempotency_key"],
                    "accepted": bool(row["accepted"]),
                    "stale": bool(row["stale"]),
                    "duplicate": bool(row["duplicate"]),
                    **json.loads(row["payload_json"]),
                    "created_at": row["created_at"],
                }
            )
        return result

    def recover(self, execution_id: str) -> dict[str, Any] | None:
        state = self.state(execution_id)
        if state is None:
            return None
        if state["status"] not in {"accepted", "running", "cancel_requested", "paused"}:
            logger.info("active-run recovery execution=%s status=%s", execution_id, state["status"])
            return state
        unresolved = state["unresolved_operations"]
        outstanding = list(state["outstanding_resources"])
        resource = (
            "restart_before_cancel_drain"
            if state["status"] in {"cancel_requested", "paused"}
            else "restart_before_terminal_outcome"
        )
        if resource not in outstanding:
            outstanding.append(resource)
        return self.append(
            execution_id,
            "outcome_unknown",
            fencing_token=state["fencing_token"],
            attempt_id=state["attempt_id"],
            outstanding_resources=outstanding,
            unresolved_operations=unresolved,
            reason=resource,
        )["state"]

    def recover_all(self) -> int:
        with self._lock:
            rows = self._conn.execute(
                "SELECT execution_id FROM run_control WHERE status IN (?, ?, ?, ?)",
                ("accepted", "running", "cancel_requested", "paused"),
            ).fetchall()
        for row in rows:
            self.recover(row["execution_id"])
        logger.info("active-run startup recovery completed count=%d", len(rows))
        return len(rows)
