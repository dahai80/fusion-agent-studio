# Durable admission and receipts for the Studio managed-team HTTP service.
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ACTIVE = ("pending", "running", "cancelling")
TERMINAL = ("completed", "failed", "cancelled", "awaiting_review", "outcome_unknown")


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class ExecutionConflict(ValueError):
    pass


class ExecutionStore:
    def __init__(self, path: Path):
        self.path = path
        with self._db() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS team_executions (
                    execution_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    team TEXT NOT NULL,
                    member TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    slot TEXT NOT NULL,
                    attempt TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    budget INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    snapshot TEXT NOT NULL,
                    UNIQUE(scope, idempotency_key),
                    UNIQUE(scope, slot, attempt),
                    UNIQUE(team, task_id)
                )
            """)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def get(self, execution_id: str) -> sqlite3.Row | None:
        with self._db() as db:
            return db.execute(
                "SELECT * FROM team_executions WHERE execution_id = ?", (execution_id,)
            ).fetchone()

    def by_key(self, scope: str, key: str) -> sqlite3.Row | None:
        with self._db() as db:
            return db.execute(
                "SELECT * FROM team_executions WHERE scope = ? AND idempotency_key = ?",
                (scope, key),
            ).fetchone()

    @staticmethod
    def match(row: sqlite3.Row, digest: str) -> dict:
        if row["digest"] != digest:
            raise ExecutionConflict("The idempotency key belongs to a different request")
        return json.loads(row["snapshot"])

    def claim(
        self,
        receipt: dict,
        scope: str,
        slot: str,
        digest: str,
        budget: int,
        remaining_budget: int,
        concurrency: int,
        live_ids: set[str],
    ) -> tuple[dict, bool]:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM team_executions WHERE scope = ? AND idempotency_key = ?",
                (scope, receipt["idempotency_key"]),
            ).fetchone()
            if existing:
                return self.match(existing, digest), False
            active = db.execute(
                "SELECT execution_id, slot, budget, status FROM team_executions WHERE team = ? AND member = ? "
                "AND status IN ('pending', 'running', 'cancelling', 'outcome_unknown', 'awaiting_review')",
                (receipt["team"], receipt["member"]),
            ).fetchall()
            if any(
                row["slot"] == slot
                or row["status"] == "outcome_unknown"
                or (row["status"] in ACTIVE and row["execution_id"] not in live_ids)
                for row in active
            ):
                raise ExecutionConflict(
                    "Reconcile the prior execution before dispatching this member slot"
                )
            in_flight = [row for row in active if row["status"] in ACTIVE]
            if len(in_flight) >= concurrency:
                raise ExecutionConflict("The managed member has reached its concurrency limit")
            if budget + sum(row["budget"] for row in in_flight) > remaining_budget:
                raise OverflowError("The managed member has insufficient unreserved budget")
            try:
                db.execute(
                    "INSERT INTO team_executions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        receipt["execution_id"],
                        scope,
                        receipt["team"],
                        receipt["member"],
                        receipt["idempotency_key"],
                        receipt["task_id"],
                        slot,
                        receipt["attempt_id"],
                        digest,
                        budget,
                        receipt["status"],
                        canonical(receipt),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ExecutionConflict(
                    "The team task ID or member attempt already has an execution"
                ) from exc
        return receipt, True

    def update(self, receipt: dict, status: str, **fields: Any) -> dict:
        updated = {
            **receipt,
            **fields,
            "status": status,
            "sequence": receipt["sequence"] + 1,
        }
        with self._db() as db:
            changed = db.execute(
                "UPDATE team_executions SET status = ?, snapshot = ? WHERE execution_id = ? AND snapshot = ?",
                (
                    status,
                    canonical(updated),
                    receipt["execution_id"],
                    canonical(receipt),
                ),
            )
            if changed.rowcount != 1:
                raise ExecutionConflict(
                    "The execution receipt changed unexpectedly; reconcile it before retrying"
                )
        return updated
