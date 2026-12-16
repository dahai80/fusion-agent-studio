"""Agent state persistence — save and restore agent execution state using SQLite."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .chat_engine import ChatSession
from .context import AgentContext
from .graph import AgentGraph
from .paths import studio_home

logger = logging.getLogger(__name__)


@dataclass
class Checkpoint:
    """A checkpoint of agent execution state for resume capability."""

    session_id: str
    graph_id: str
    context_json: str
    current_node_id: str
    iteration_count: int
    created_at: float = 0.0

    def __post_init__(self):
        if not self.created_at:
            self.created_at = time.time()

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "graph_id": self.graph_id,
            "context_json": self.context_json,
            "current_node_id": self.current_node_id,
            "iteration_count": self.iteration_count,
            "created_at": self.created_at,
        }


class AgentStore:
    """SQLite-backed persistence for agent graphs, sessions, and checkpoints."""

    def __init__(self, db_path: str | Path = ""):
        if not db_path:
            db_path = studio_home() / "store.db"
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        # Audit A-6/R-7/3M-3: store/trigger/task writes share a single connection
        # across threads via asyncio.to_thread; no lock and no WAL meant write
        # races corrupted data. RLock serializes all connection operations, WAL
        # keeps reads from blocking writes, busy_timeout waits for the lock
        # instead of failing immediately with SQLITE_BUSY.
        self._write_lock = threading.RLock()
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
        return self._conn

    @contextmanager
    def _cursor(self):
        """Context manager for safe SQLite operations with auto-commit. Lock-serialized."""
        conn = self._get_conn()
        with self._write_lock:
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _init_db(self) -> None:
        conn = self._get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS graphs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                data TEXT NOT NULL,
                version TEXT DEFAULT '1.0',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS graph_versions (
                graph_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                name TEXT DEFAULT '',
                description TEXT DEFAULT '',
                data TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (graph_id, version)
            );

            CREATE INDEX IF NOT EXISTS idx_graph_versions_graph
                ON graph_versions(graph_id, version DESC);

            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                graph_id TEXT NOT NULL,
                name TEXT DEFAULT '',
                status TEXT DEFAULT 'created',
                created_at REAL NOT NULL,
                finished_at REAL,
                FOREIGN KEY (graph_id) REFERENCES graphs(id)
            );

            CREATE TABLE IF NOT EXISTS checkpoints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                context_json TEXT NOT NULL,
                current_node_id TEXT NOT NULL,
                iteration_count INTEGER DEFAULT 0,
                created_at REAL NOT NULL,
                FOREIGN KEY (session_id) REFERENCES sessions(session_id)
            );

            CREATE INDEX IF NOT EXISTS idx_checkpoints_session
                ON checkpoints(session_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS chat_sessions (
                id TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                mode TEXT DEFAULT 'simple',
                messages_json TEXT DEFAULT '[]',
                active_branch TEXT DEFAULT '',
                graph_id TEXT DEFAULT '',
                metadata_json TEXT DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS workflows (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                data TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS workflow_runs (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                data TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_workflow_runs_wf
                ON workflow_runs(workflow_id, created_at DESC);
        """)
        conn.commit()
        # Audit 3M-6: schema version management. PRAGMA user_version gates ordered
        # migrations, no more raw ALTER. Each migration function probes columns
        # idempotently, so old databases at any version land correctly and reruns are safe.
        self._run_schema_migrations(conn)

    def _run_schema_migrations(self, conn) -> None:
        migrations = [
            self._migration_v1_checkpoint_columns,
            self._migration_v2_team_state,
            self._migration_v3_resource_leases,
            self._migration_v4_graph_versions,
            self._migration_v5_tool_interventions,
            self._migration_v6_correction_episodes,
        ]
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        for idx, migrate in enumerate(migrations, start=1):
            if current >= idx:
                continue
            logger.info("persistence schema migration v%d (from v%d)", idx, current)
            try:
                migrate(conn)
                conn.execute(f"PRAGMA user_version = {idx}")
                conn.commit()
            except Exception:
                # Audit P2-20: failed migration must roll back uncommitted ALTERs,
                # never leave a half-migrated corrupted db, version must not advance.
                conn.rollback()
                logger.exception("schema migration v%d failed, rolled back", idx)
                raise
            current = idx

    def _migration_v1_checkpoint_columns(self, conn) -> None:
        # Audit E-20: checkpoints lacked graph_id/state_json columns; save/load
        # signature mismatch caused silent write failures + resume reporting
        # "No checkpoint found". Add the columns (IF NOT EXISTS-style creation
        # does not touch old tables, so ALTER is required). Idempotent: probe
        # the column, ALTER only if missing.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(checkpoints)")}
        if "graph_id" not in cols:
            conn.execute("ALTER TABLE checkpoints ADD COLUMN graph_id TEXT DEFAULT ''")
        if "state_json" not in cols:
            conn.execute("ALTER TABLE checkpoints ADD COLUMN state_json TEXT DEFAULT '{}'")

    def _migration_v5_tool_interventions(self, conn) -> None:
        # #685: tool-call approval state survives reloads — intervention
        # records persisted alongside the in-memory pending map.
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tool_interventions (
                action_id TEXT PRIMARY KEY,
                intervention_type TEXT NOT NULL,
                category TEXT DEFAULT '',
                session_id TEXT DEFAULT '',
                graph_id TEXT DEFAULT '',
                request_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                approver TEXT DEFAULT '',
                created_at REAL NOT NULL,
                resolved_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_interventions_status
                ON tool_interventions(status, created_at DESC);
        """)

    def _migration_v6_correction_episodes(self, conn) -> None:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS correction_episodes (
                episode_id TEXT PRIMARY KEY,
                task TEXT NOT NULL,
                original_hash TEXT NOT NULL,
                original_json TEXT NOT NULL,
                config_json TEXT NOT NULL,
                lease_status TEXT NOT NULL DEFAULT 'active',
                outcome TEXT NOT NULL DEFAULT 'inconclusive',
                stop_reason TEXT NOT NULL DEFAULT '',
                evidence_delta_json TEXT NOT NULL DEFAULT '{}',
                first_pass_usage_json TEXT NOT NULL,
                cumulative_usage_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS correction_attempts (
                episode_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                candidate_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                attempt_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (episode_id, attempt_id),
                UNIQUE (episode_id, ordinal)
            );
            CREATE INDEX IF NOT EXISTS idx_correction_attempts_episode
                ON correction_attempts(episode_id, ordinal);
        """)

    def create_correction_episode(
        self,
        episode_id: str,
        task: str,
        original: dict,
        config: dict,
        first_pass_usage: dict,
    ) -> None:
        now = time.time()
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO correction_episodes
                       (episode_id, task, original_hash, original_json, config_json,
                        first_pass_usage_json, cumulative_usage_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    episode_id,
                    task,
                    original["candidate_hash"],
                    json.dumps(original, sort_keys=True),
                    json.dumps(config, sort_keys=True),
                    json.dumps(first_pass_usage, sort_keys=True),
                    json.dumps(first_pass_usage, sort_keys=True),
                    now,
                    now,
                ),
            )
        logger.info("correction episode created id=%s original=%s", episode_id, original["candidate_hash"])

    def append_correction_attempt(self, episode_id: str, attempt: dict) -> None:
        attempt_id = attempt.get("attempt_id") or f"{episode_id}:attempt:{uuid.uuid4().hex}"
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(ordinal), -1) + 1 FROM correction_attempts WHERE episode_id=?",
                (episode_id,),
            ).fetchone()
            ordinal = row[0]
            now = time.time()
            conn.execute(
                """INSERT INTO correction_attempts
                       (episode_id, attempt_id, ordinal, candidate_hash, status,
                        attempt_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    episode_id,
                    attempt_id,
                    ordinal,
                    attempt.get("candidate_hash", ""),
                    attempt.get("status", "in_flight"),
                    json.dumps(attempt, sort_keys=True),
                    now,
                    now,
                ),
            )
        logger.info("correction attempt appended episode=%s attempt=%s", episode_id, attempt_id)

    def update_correction_attempt(self, episode_id: str, attempt_id: str, attempt: dict) -> None:
        with self._cursor() as conn:
            current = conn.execute(
                """SELECT candidate_hash, attempt_json FROM correction_attempts
                   WHERE episode_id=? AND attempt_id=?""",
                (episode_id, attempt_id),
            ).fetchone()
            if current is None:
                raise KeyError(attempt_id)
            previous = json.loads(current[1])
            new_hash = attempt.get("candidate_hash", current[0])
            if attempt.get("attempt_id") != attempt_id or (
                current[0] and new_hash != current[0]
            ):
                raise ValueError("correction attempt identity is immutable")
            if new_hash and new_hash != current[0] and previous.get("outcome") != "inconclusive":
                raise ValueError("correction attempt candidate is immutable after completion")
            if attempt.get("outcome") == "improved" and not attempt.get("evidence"):
                raise ValueError("improved attempt requires evidence")
            previous_outcome = previous.get("outcome", "inconclusive")
            new_outcome = attempt.get("outcome", previous_outcome)
            if previous_outcome != "inconclusive" and (
                new_outcome != previous_outcome
                or attempt.get("stop_reason") != previous.get("stop_reason")
            ):
                raise ValueError("terminal correction attempt outcome is immutable")
            conn.execute(
                """UPDATE correction_attempts SET candidate_hash=?, status=?, attempt_json=?, updated_at=?
                   WHERE episode_id=? AND attempt_id=?""",
                (
                    new_hash,
                    attempt.get("status", attempt.get("outcome", "completed")),
                    json.dumps(attempt, sort_keys=True),
                    time.time(),
                    episode_id,
                    attempt_id,
                ),
            )

    def finish_correction_episode(
        self,
        episode_id: str,
        outcome: str,
        stop_reason: str,
        evidence_delta: dict,
        cumulative_usage: dict,
    ) -> None:
        with self._cursor() as conn:
            current = conn.execute(
                """SELECT lease_status, cumulative_usage_json, outcome
                   FROM correction_episodes WHERE episode_id=?""",
                (episode_id,),
            ).fetchone()
            if current is None:
                raise KeyError(episode_id)
            if current[2] != "inconclusive":
                logger.warning(
                    "correction terminal rewrite rejected episode=%s outcome=%s",
                    episode_id,
                    current[2],
                )
                return
            if current[0] == "revoked":
                outcome = "stopped"
                stop_reason = "lease_revoked"
            previous = json.loads(current[1])
            usage = dict(previous)
            usage["tokens"] = previous.get("tokens", 0) + cumulative_usage.get("tokens", 0)
            usage["turns"] = previous.get("turns", 0) + cumulative_usage.get("turns", 0)
            usage["elapsed_ms"] = max(
                previous.get("elapsed_ms", 0),
                cumulative_usage.get("elapsed_ms", 0),
            )
            conn.execute(
                """UPDATE correction_episodes SET outcome=?, stop_reason=?, evidence_delta_json=?,
                       cumulative_usage_json=?, updated_at=? WHERE episode_id=?""",
                (
                    outcome,
                    stop_reason,
                    json.dumps(evidence_delta, sort_keys=True),
                    json.dumps(usage, sort_keys=True),
                    time.time(),
                    episode_id,
                ),
            )

    def get_correction_episode(self, episode_id: str) -> dict | None:
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT * FROM correction_episodes WHERE episode_id=?", (episode_id,)
            ).fetchone()
            if row is None:
                return None
            attempts = conn.execute(
                "SELECT attempt_json FROM correction_attempts WHERE episode_id=? ORDER BY ordinal",
                (episode_id,),
            ).fetchall()
        result = dict(row)
        for key in (
            "original_json",
            "config_json",
            "evidence_delta_json",
            "first_pass_usage_json",
            "cumulative_usage_json",
        ):
            result[key.removesuffix("_json")] = json.loads(result.pop(key))
        result["original"] = result.pop("original")
        result["attempts"] = [json.loads(item[0]) for item in attempts]
        result["first_pass_eligible"] = False
        result["deployment_authorized"] = False
        return result

    def revoke_correction_episode(self, episode_id: str) -> bool:
        with self._cursor() as conn:
            changed = conn.execute(
                """UPDATE correction_episodes SET lease_status='revoked',
                       outcome=CASE WHEN outcome='inconclusive' THEN 'stopped' ELSE outcome END,
                       stop_reason=CASE WHEN outcome='inconclusive' THEN 'lease_revoked'
                                        ELSE stop_reason END,
                       updated_at=? WHERE episode_id=? AND lease_status='active'""",
                (time.time(), episode_id),
            ).rowcount
        logger.warning("correction lease revoked episode=%s", episode_id)
        return bool(changed)

    def correction_lease_active(self, episode_id: str) -> bool:
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT lease_status FROM correction_episodes WHERE episode_id=?", (episode_id,)
            ).fetchone()
        return row is not None and row[0] == "active"

    def reconcile_correction_episodes(self) -> int:
        with self._cursor() as conn:
            rows = conn.execute(
                "SELECT episode_id FROM correction_episodes WHERE outcome='inconclusive'"
            ).fetchall()
            for row in rows:
                now = time.time()
                stop_reason = "restart_requires_side_effect_reconciliation"
                conn.execute(
                    """UPDATE correction_episodes SET outcome='stopped',
                           stop_reason=?, updated_at=? WHERE episode_id=?""",
                    (stop_reason, now, row[0]),
                )
                attempts = conn.execute(
                    """SELECT attempt_id, attempt_json FROM correction_attempts
                       WHERE episode_id=? AND status='in_flight'""",
                    (row[0],),
                ).fetchall()
                for attempt in attempts:
                    payload = json.loads(attempt[1])
                    payload.update(
                        status="stopped",
                        outcome="stopped",
                        stop_reason=stop_reason,
                        finished_at=payload.get("finished_at") or now,
                    )
                    conn.execute(
                        """UPDATE correction_attempts SET status='stopped', attempt_json=?,
                               updated_at=? WHERE episode_id=? AND attempt_id=?""",
                        (json.dumps(payload, sort_keys=True), now, row[0], attempt[0]),
                    )
        logger.info("correction episodes reconciled after restart count=%d", len(rows))
        return len(rows)

    # ── #685 ToolIntervention persistence ──

    def record_intervention(
        self,
        action_id: str,
        intervention_type: str,
        category: str = "",
        session_id: str = "",
        graph_id: str = "",
        request: dict | None = None,
        created_at: float | None = None,
    ) -> None:
        now = created_at if created_at is not None else time.time()
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO tool_interventions
                       (action_id, intervention_type, category, session_id, graph_id,
                        request_json, status, approver, created_at, resolved_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', '', ?, NULL)
                   ON CONFLICT(action_id) DO UPDATE SET
                       request_json=excluded.request_json""",
                (
                    action_id,
                    intervention_type,
                    category,
                    session_id,
                    graph_id,
                    json.dumps(request or {}, ensure_ascii=False),
                    now,
                ),
            )
        logger.info(
            "intervention recorded: action_id=%s type=%s category=%s",
            action_id,
            intervention_type,
            category,
        )

    def resolve_intervention(self, action_id: str, status: str, approver: str = "") -> bool:
        if status not in ("approved", "rejected"):
            raise ValueError(f"invalid intervention status: {status}")
        with self._cursor() as conn:
            cur = conn.execute(
                """UPDATE tool_interventions
                   SET status=?, approver=?, resolved_at=?
                   WHERE action_id=? AND status='pending'""",
                (status, approver, time.time(), action_id),
            )
        if cur.rowcount > 0:
            logger.info(
                "intervention resolved: action_id=%s status=%s approver=%s",
                action_id,
                status,
                approver,
            )
        return cur.rowcount > 0

    def get_intervention(self, action_id: str) -> dict | None:
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT * FROM tool_interventions WHERE action_id=?",
                (action_id,),
            ).fetchone()
        if row is None:
            return None
        return self._intervention_row_to_dict(row)

    def list_interventions(self, status: str = "", limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM tool_interventions"
        params: tuple = ()
        if status:
            sql += " WHERE status=?"
            params = (status,)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params = params + (int(limit),)
        with self._cursor() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._intervention_row_to_dict(r) for r in rows]

    @staticmethod
    def _intervention_row_to_dict(row) -> dict:
        try:
            request = json.loads(row["request_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            request = {}
        return {
            "action_id": row["action_id"],
            "intervention_type": row["intervention_type"],
            "category": row["category"],
            "session_id": row["session_id"],
            "graph_id": row["graph_id"],
            "request": request,
            "status": row["status"],
            "approver": row["approver"],
            "created_at": row["created_at"],
            "resolved_at": row["resolved_at"],
        }

    # ── Graph CRUD ──

    def save_graph(self, graph: AgentGraph) -> None:
        """Save or update an agent graph."""
        now = time.time()
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO graphs (id, name, description, data, version, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       name=excluded.name,
                       description=excluded.description,
                       data=excluded.data,
                       version=excluded.version,
                       updated_at=excluded.updated_at""",
                (
                    graph.id,
                    graph.name,
                    graph.description,
                    graph.to_json(),
                    graph.version,
                    now,
                    now,
                ),
            )
            # #484: every save produces an immutable version record; save and
            # version record share one transaction.
            try:
                self._record_graph_version(conn, graph, now)
            except Exception:
                logger.exception("graph version record failed for %s", graph.id)

    GRAPH_VERSION_HISTORY_CAP = 50

    def _record_graph_version(self, conn, graph: AgentGraph, now: float) -> None:
        data = graph.to_json()
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM graph_versions WHERE graph_id = ?",
            (graph.id,),
        ).fetchone()
        next_version = (row[0] or 0) + 1
        conn.execute(
            """INSERT INTO graph_versions (graph_id, version, name, description, data, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (graph.id, next_version, graph.name, graph.description, data, now),
        )
        conn.execute(
            """DELETE FROM graph_versions
               WHERE graph_id = ? AND version <= ? - ?""",
            (graph.id, next_version, self.GRAPH_VERSION_HISTORY_CAP),
        )
        logger.debug(
            "graph %s version %d recorded (cap %d)",
            graph.id,
            next_version,
            self.GRAPH_VERSION_HISTORY_CAP,
        )

    def list_graph_versions(self, graph_id: str) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            rows = conn.execute(
                """SELECT version, name, description, created_at FROM graph_versions
                   WHERE graph_id = ? ORDER BY version DESC""",
                (graph_id,),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["graph_id"] = graph_id
            results.append(d)
        return results

    def load_graph_version(self, graph_id: str, version: int) -> AgentGraph | None:
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT data FROM graph_versions WHERE graph_id = ? AND version = ?",
                (graph_id, version),
            ).fetchone()
        if row is None:
            return None
        return AgentGraph.from_json(row["data"])

    def load_graph(self, graph_id: str) -> AgentGraph | None:
        """Load an agent graph by ID."""
        with self._cursor() as conn:
            row = conn.execute("SELECT data FROM graphs WHERE id = ?", (graph_id,)).fetchone()
        if row is None:
            return None
        return AgentGraph.from_json(row["data"])

    def list_graphs(self, dedupe_names: bool = False) -> list[dict[str, Any]]:
        """List all saved graphs with metadata + node_count.

        dedupe_names: keep only the newest row per graph name for display;
        each kept entry gains duplicate_count (rows hidden behind it).
        """
        with self._cursor() as conn:
            rows = conn.execute(
                "SELECT id, name, description, data, version, created_at, updated_at FROM graphs ORDER BY updated_at DESC"
            ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                graph_data = json.loads(d.pop("data", "{}"))
                d["node_count"] = len(graph_data.get("nodes", {}))
                d["edge_count"] = len(graph_data.get("edges", []))
                # #417: surface the graph→agent binding so usage aggregation
                # can attribute graph-scoped task runs to their agent.
                d["agent_id"] = str(graph_data.get("agent_id") or "")
            except (json.JSONDecodeError, TypeError):
                d["node_count"] = 0
                d["edge_count"] = 0
                d["agent_id"] = ""
            results.append(d)
        if not dedupe_names:
            return results
        kept: dict[str, dict[str, Any]] = {}
        counts: dict[str, int] = {}
        for entry in results:
            name = entry.get("name", "")
            counts[name] = counts.get(name, 0) + 1
            if name not in kept:
                kept[name] = entry
        for name, entry in kept.items():
            entry["duplicate_count"] = counts[name] - 1
        deduped = [e for e in results if kept.get(e.get("name", "")) is e]
        logger.debug("list_graphs dedupe: %d -> %d entries", len(results), len(deduped))
        return deduped

    def delete_graph(self, graph_id: str) -> bool:
        """Delete a graph by ID. Returns True if deleted."""
        with self._cursor() as conn:
            cursor = conn.execute("DELETE FROM graphs WHERE id = ?", (graph_id,))
        return cursor.rowcount > 0

    def delete_graphs_by_names(self, names: list[str]) -> int:
        # Bulk delete graphs by exact name (used to clean up test leftovers).
        # names: list of graph names to delete (exact match); returns the
        # number of rows actually deleted.
        if not names:
            return 0
        placeholders = ",".join("?" for _ in names)
        with self._cursor() as conn:
            cursor = conn.execute(
                f"DELETE FROM graphs WHERE name IN ({placeholders})",
                names,
            )
        deleted = cursor.rowcount
        logger.info("delete_graphs_by_names: deleted %d graphs (names=%s)", deleted, names)
        return deleted

    def delete_graphs_by_name_prefix(self, prefix: str) -> int:
        # Delete graphs whose name starts with the given prefix (e.g. the
        # 'e2e-' prefix cleans up e2e test leftovers).
        # prefix: name prefix; returns the number of rows actually deleted.
        if not prefix:
            return 0
        pattern = f"{prefix}%"
        with self._cursor() as conn:
            cursor = conn.execute(
                "DELETE FROM graphs WHERE name LIKE ?",
                (pattern,),
            )
        deleted = cursor.rowcount
        logger.info("delete_graphs_by_name_prefix: deleted %d graphs (prefix=%s)", deleted, prefix)
        return deleted

    # ── Session Management ──

    def create_session(self, session_id: str, graph_id: str, name: str = "") -> None:
        """Create a new execution session."""
        with self._cursor() as conn:
            conn.execute(
                "INSERT INTO sessions (session_id, graph_id, name, status, created_at) VALUES (?, ?, ?, 'created', ?)",
                (session_id, graph_id, name, time.time()),
            )

    def update_session_status(self, session_id: str, status: str) -> None:
        """Update session status ('running', 'completed', 'failed')."""
        now = time.time()
        finished_at = now if status in ("completed", "failed") else None
        with self._cursor() as conn:
            conn.execute(
                "UPDATE sessions SET status = ?, finished_at = ? WHERE session_id = ?",
                (status, finished_at, session_id),
            )

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        """Get session metadata."""
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        """List recent sessions."""
        with self._cursor() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Checkpoint Management ──

    def save_checkpoint(
        self,
        graph_id: str = "",
        session_id: str = "",
        node_id: str = "",
        state: dict | None = None,
    ) -> int:
        # Audit E-20: signature aligned with the runtime._save_checkpoint call
        # (graph_id/session_id/node_id/state). state holds messages,
        # iteration_count, variables, and tool-chain counters. context_json is
        # kept for the legacy read path; state_json is written as the source of
        # truth for resume. Back-compat with the old signature
        # save_checkpoint(session_id, context, current_node_id): ctx lands in
        # the session_id parameter slot and is back-filled after detection.
        # state comes from ctx.to_dict() so from_dict round-trips fully
        # (session_id/agent_id/metadata, etc.).
        if isinstance(session_id, AgentContext):
            ctx = session_id
            session_id = ctx.session_id
            state = ctx.to_dict()
            node_id = node_id or ctx.current_node_id or ""
            graph_id = graph_id or ""
        state = state or {}
        iteration = int(state.get("iteration_count", 0))
        with self._cursor() as conn:
            cursor = conn.execute(
                """INSERT INTO checkpoints
                   (session_id, graph_id, context_json, state_json,
                    current_node_id, iteration_count, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    graph_id,
                    json.dumps(state),
                    json.dumps(state),
                    node_id,
                    iteration,
                    time.time(),
                ),
            )
        return cursor.lastrowid or 0

    def load_latest_checkpoint(self, session_id: str = "", graph_id: str = "") -> Checkpoint | None:
        # Audit E-20: supports graph_id filtering; falls back to session-only
        # when the old table lacks a graph_id column.
        with self._cursor() as conn:
            if graph_id:
                row = conn.execute(
                    """SELECT * FROM checkpoints
                       WHERE session_id = ? AND graph_id = ?
                       ORDER BY created_at DESC LIMIT 1""",
                    (session_id, graph_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT * FROM checkpoints
                       WHERE session_id = ?
                       ORDER BY created_at DESC LIMIT 1""",
                    (session_id,),
                ).fetchone()
        if row is None:
            return None
        return Checkpoint(
            session_id=row["session_id"],
            graph_id=row["graph_id"] if "graph_id" in row.keys() else "",
            context_json=row["context_json"],
            current_node_id=row["current_node_id"],
            iteration_count=row["iteration_count"],
            created_at=row["created_at"],
        )

    def list_checkpoints(self, session_id: str) -> list[dict[str, Any]]:
        """List all checkpoints for a session."""
        with self._cursor() as conn:
            rows = conn.execute(
                """SELECT * FROM checkpoints
                   WHERE session_id = ?
                   ORDER BY created_at DESC""",
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Chat Session CRUD ──

    def save_chat_session(self, session: ChatSession) -> None:
        now = time.time()
        session.updated_at = now
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO chat_sessions (id, title, mode, messages_json, active_branch, graph_id, metadata_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       title=excluded.title,
                       mode=excluded.mode,
                       messages_json=excluded.messages_json,
                       active_branch=excluded.active_branch,
                       graph_id=excluded.graph_id,
                       metadata_json=excluded.metadata_json,
                       updated_at=excluded.updated_at""",
                (
                    session.id,
                    session.title,
                    session.mode,
                    json.dumps([m.to_dict() for m in session.messages]),
                    session.active_branch,
                    session.graph_id,
                    json.dumps(session.metadata),
                    session.created_at,
                    session.updated_at,
                ),
            )

    def load_chat_session(self, session_id: str) -> ChatSession | None:
        with self._cursor() as conn:
            row = conn.execute("SELECT * FROM chat_sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        data = {
            "id": row["id"],
            "title": row["title"],
            "mode": row["mode"],
            "messages": json.loads(row["messages_json"]),
            "active_branch": row["active_branch"],
            "graph_id": row["graph_id"],
            "metadata": json.loads(row["metadata_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        return ChatSession.from_dict(data)

    def list_chat_sessions(self, limit: int = 50) -> list[ChatSession]:
        with self._cursor() as conn:
            rows = conn.execute(
                "SELECT id, title, mode, active_branch, graph_id, "
                "metadata_json, created_at, updated_at "
                "FROM chat_sessions ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        sessions = []
        for row in rows:
            data = {
                "id": row["id"],
                "title": row["title"],
                "mode": row["mode"],
                "messages": [],
                "active_branch": row["active_branch"],
                "graph_id": row["graph_id"],
                "metadata": json.loads(row["metadata_json"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            sessions.append(ChatSession.from_dict(data))
        return sessions

    def delete_chat_session(self, session_id: str) -> bool:
        with self._cursor() as conn:
            cursor = conn.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))
        return cursor.rowcount > 0

    # ── Workflow CRUD (C5: workflow persistence) ──

    def save_workflow(self, workflow_id: str, name: str, data: dict) -> None:
        now = time.time()
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO workflows (id, name, data, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       name=excluded.name,
                       data=excluded.data""",
                (workflow_id, name, json.dumps(data, ensure_ascii=False), now),
            )

    def load_workflow(self, workflow_id: str) -> dict[str, Any] | None:
        with self._cursor() as conn:
            row = conn.execute("SELECT data FROM workflows WHERE id = ?", (workflow_id,)).fetchone()
        if row is None:
            return None
        return json.loads(row["data"])

    def list_workflows(self) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            rows = conn.execute(
                "SELECT id, name, created_at FROM workflows ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_workflow(self, workflow_id: str) -> bool:
        with self._cursor() as conn:
            cursor = conn.execute("DELETE FROM workflows WHERE id = ?", (workflow_id,))
        return cursor.rowcount > 0

    def save_workflow_run(self, run_id: str, workflow_id: str, data: dict) -> None:
        now = time.time()
        status = data.get("status", "pending")
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO workflow_runs (id, workflow_id, data, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       data=excluded.data,
                       status=excluded.status,
                       updated_at=excluded.updated_at""",
                (
                    run_id,
                    workflow_id,
                    json.dumps(data, ensure_ascii=False),
                    status,
                    now,
                    now,
                ),
            )

    def load_workflow_run(self, run_id: str) -> dict[str, Any] | None:
        with self._cursor() as conn:
            row = conn.execute("SELECT data FROM workflow_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return json.loads(row["data"])

    def list_workflow_runs(self, workflow_id: str | None = None) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            if workflow_id:
                rows = conn.execute(
                    "SELECT id, workflow_id, status, created_at, updated_at "
                    "FROM workflow_runs WHERE workflow_id = ? ORDER BY created_at DESC",
                    (workflow_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, workflow_id, status, created_at, updated_at "
                    "FROM workflow_runs ORDER BY created_at DESC"
                ).fetchall()
        return [dict(r) for r in rows]

    def delete_workflow_run(self, run_id: str) -> bool:
        with self._cursor() as conn:
            cursor = conn.execute("DELETE FROM workflow_runs WHERE id = ?", (run_id,))
        return cursor.rowcount > 0

    def _migration_v2_team_state(self, conn) -> None:
        # M1-3: swarm/plaza persistence + launch phase reconcile. 5 new tables
        # go into store.db.
        # plaza_messages: message persistence, hash dedupe (INSERT OR IGNORE),
        # message_id unique.
        # plaza_channels: channel state, name unique.
        # swarm_agents: agent registry, agent_id unique.
        # swarm_delegations: delegation chain, id unique.
        # team_launch_phases: launch tri-state (active/finished/reconciled),
        # crash recovery relies on this.
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS plaza_messages (
                message_id TEXT PRIMARY KEY,
                channel TEXT NOT NULL,
                sender TEXT NOT NULL,
                role TEXT DEFAULT '',
                task_ref TEXT DEFAULT '',
                ts REAL NOT NULL,
                payload_json TEXT DEFAULT '{}',
                hash TEXT NOT NULL UNIQUE
            );
            CREATE INDEX IF NOT EXISTS idx_plaza_msg_channel_ts
                ON plaza_messages(channel, ts);
            CREATE INDEX IF NOT EXISTS idx_plaza_msg_hash
                ON plaza_messages(hash);

            CREATE TABLE IF NOT EXISTS plaza_channels (
                name TEXT PRIMARY KEY,
                participants_json TEXT DEFAULT '[]',
                max_rounds INTEGER DEFAULT 0,
                current_round INTEGER DEFAULT 0,
                suspended INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS swarm_agents (
                agent_id TEXT PRIMARY KEY,
                name TEXT DEFAULT '',
                capabilities_json TEXT DEFAULT '[]',
                handoff_targets_json TEXT DEFAULT '[]',
                max_hops INTEGER DEFAULT 3,
                status TEXT DEFAULT 'online',
                metadata_json TEXT DEFAULT '{}',
                team TEXT DEFAULT 'default'
            );

            CREATE TABLE IF NOT EXISTS swarm_delegations (
                id TEXT PRIMARY KEY,
                delegator TEXT NOT NULL,
                delegatee TEXT NOT NULL,
                task TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                hop_count INTEGER DEFAULT 0,
                created_at REAL NOT NULL,
                completed_at REAL DEFAULT 0,
                result_json TEXT DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_swarm_del_status
                ON swarm_delegations(status);

            CREATE TABLE IF NOT EXISTS team_launch_phases (
                team TEXT PRIMARY KEY,
                phase TEXT DEFAULT 'active',
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_team_launch_phase
                ON team_launch_phases(phase);
        """)

    def _migration_v3_resource_leases(self, conn) -> None:
        # M1-4: resource registry + lease tables (§5.3). Three resource kinds:
        # exclusive/shared-slot/advisory. lease_apply → granted or queued
        # (queued, never killed). ttl expiry → expired + evidence + alert.
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS resource_registry (
                resource_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                slots INTEGER NOT NULL DEFAULT 1,
                description TEXT DEFAULT '',
                team TEXT DEFAULT 'default'
            );
            CREATE TABLE IF NOT EXISTS resource_leases (
                lease_id TEXT PRIMARY KEY,
                resource_id TEXT NOT NULL,
                task_id TEXT DEFAULT '',
                owner_role TEXT DEFAULT '',
                owner_agent TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'granted',
                position INTEGER DEFAULT 0,
                ttl REAL DEFAULT 0,
                granted_at REAL NOT NULL,
                expires_at REAL DEFAULT 0,
                released_at REAL DEFAULT 0,
                reason TEXT DEFAULT '',
                team TEXT DEFAULT 'default'
            );
            CREATE INDEX IF NOT EXISTS idx_rlease_resource_status
                ON resource_leases(resource_id, status);
            CREATE INDEX IF NOT EXISTS idx_rlease_task
                ON resource_leases(task_id);
            CREATE INDEX IF NOT EXISTS idx_rlease_expires
                ON resource_leases(expires_at);
        """)

    def _migration_v4_graph_versions(self, conn) -> None:
        # #484: graph version history — every save produces an immutable
        # version record, listing/rollback supported. CREATE IF NOT EXISTS is
        # idempotent, safe to rerun on old databases.
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS graph_versions (
                graph_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                name TEXT DEFAULT '',
                description TEXT DEFAULT '',
                data TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (graph_id, version)
            );
            CREATE INDEX IF NOT EXISTS idx_graph_versions_graph
                ON graph_versions(graph_id, version DESC);
        """)

    # ── M1-4 Resource Registry + Lease CRUD ──

    def register_resource(
        self,
        resource_id: str,
        kind: str,
        slots: int = 1,
        description: str = "",
        team: str = "default",
    ) -> None:
        # Resource registry upsert. kind: exclusive/shared_slot/advisory.
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO resource_registry
                       (resource_id, kind, slots, description, team)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(resource_id) DO UPDATE SET
                       kind=excluded.kind, slots=excluded.slots,
                       description=excluded.description, team=excluded.team""",
                (resource_id, kind, slots, description, team),
            )
            conn.commit()
        logger.info(
            "resource registered: %s kind=%s slots=%d team=%s",
            resource_id,
            kind,
            slots,
            team,
        )

    def unregister_resource(self, resource_id: str) -> bool:
        with self._cursor() as conn:
            cursor = conn.execute(
                "DELETE FROM resource_registry WHERE resource_id=?",
                (resource_id,),
            )
            conn.commit()
        return cursor.rowcount > 0

    def get_resource(self, resource_id: str) -> dict | None:
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT resource_id, kind, slots, description, team FROM resource_registry WHERE resource_id=?",
                (resource_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "resource_id": row[0],
            "kind": row[1],
            "slots": row[2],
            "description": row[3],
            "team": row[4],
        }

    def list_resources(self, team: str = "") -> list[dict]:
        with self._cursor() as conn:
            if team:
                rows = conn.execute(
                    "SELECT resource_id, kind, slots, description, team FROM resource_registry WHERE team=?",
                    (team,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT resource_id, kind, slots, description, team FROM resource_registry"
                ).fetchall()
        return [
            {
                "resource_id": r[0],
                "kind": r[1],
                "slots": r[2],
                "description": r[3],
                "team": r[4],
            }
            for r in rows
        ]

    def save_lease(self, lease: dict) -> None:
        # Lease upsert (granted/queued/released/expired).
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO resource_leases
                       (lease_id, resource_id, task_id, owner_role, owner_agent,
                        status, position, ttl, granted_at, expires_at,
                        released_at, reason, team)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(lease_id) DO UPDATE SET
                       status=excluded.status, position=excluded.position,
                       expires_at=excluded.expires_at,
                       released_at=excluded.released_at, reason=excluded.reason""",
                (
                    lease["lease_id"],
                    lease["resource_id"],
                    lease.get("task_id", ""),
                    lease.get("owner_role", ""),
                    lease.get("owner_agent", ""),
                    lease.get("status", "granted"),
                    lease.get("position", 0),
                    lease.get("ttl", 0),
                    lease.get("granted_at", time.time()),
                    lease.get("expires_at", 0),
                    lease.get("released_at", 0),
                    lease.get("reason", ""),
                    lease.get("team", "default"),
                ),
            )
            conn.commit()

    def get_lease(self, lease_id: str) -> dict | None:
        with self._cursor() as conn:
            row = conn.execute(
                """SELECT lease_id, resource_id, task_id, owner_role, owner_agent,
                          status, position, ttl, granted_at, expires_at,
                          released_at, reason, team
                   FROM resource_leases WHERE lease_id=?""",
                (lease_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "lease_id": row[0],
            "resource_id": row[1],
            "task_id": row[2],
            "owner_role": row[3],
            "owner_agent": row[4],
            "status": row[5],
            "position": row[6],
            "ttl": row[7],
            "granted_at": row[8],
            "expires_at": row[9],
            "released_at": row[10],
            "reason": row[11],
            "team": row[12],
        }

    def list_leases(self, resource_id: str = "", status: str = "", team: str = "") -> list[dict]:
        # Query leases. Filterable by resource/status/team.
        with self._cursor() as conn:
            sql = """SELECT lease_id, resource_id, task_id, owner_role, owner_agent,
                            status, position, ttl, granted_at, expires_at,
                            released_at, reason, team
                     FROM resource_leases WHERE 1=1"""
            params: list = []
            if resource_id:
                sql += " AND resource_id=?"
                params.append(resource_id)
            if status:
                sql += " AND status=?"
                params.append(status)
            if team:
                sql += " AND team=?"
                params.append(team)
            sql += " ORDER BY granted_at"
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "lease_id": r[0],
                "resource_id": r[1],
                "task_id": r[2],
                "owner_role": r[3],
                "owner_agent": r[4],
                "status": r[5],
                "position": r[6],
                "ttl": r[7],
                "granted_at": r[8],
                "expires_at": r[9],
                "released_at": r[10],
                "reason": r[11],
                "team": r[12],
            }
            for r in rows
        ]

    def count_active_leases(self, resource_id: str) -> int:
        # Count of granted leases (used for shared_slot slot decisions).
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM resource_leases WHERE resource_id=? AND status='granted'",
                (resource_id,),
            ).fetchone()
        return row[0] if row else 0

    def max_queued_position(self, resource_id: str) -> int:
        # Current max queued position (a new queued lease takes position+1).
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(position), 0) FROM resource_leases WHERE resource_id=? AND status='queued'",
                (resource_id,),
            ).fetchone()
        return row[0] if row else 0

    def list_expired_leases(self, now: float) -> list[dict]:
        # granted with expires_at>0 and already expired. (used by expiry sweep)
        with self._cursor() as conn:
            rows = conn.execute(
                """SELECT lease_id, resource_id, task_id, owner_role, owner_agent,
                          status, position, ttl, granted_at, expires_at,
                          released_at, reason, team
                   FROM resource_leases
                   WHERE status='granted' AND expires_at>0 AND expires_at<=?""",
                (now,),
            ).fetchall()
        return [
            {
                "lease_id": r[0],
                "resource_id": r[1],
                "task_id": r[2],
                "owner_role": r[3],
                "owner_agent": r[4],
                "status": r[5],
                "position": r[6],
                "ttl": r[7],
                "granted_at": r[8],
                "expires_at": r[9],
                "released_at": r[10],
                "reason": r[11],
                "team": r[12],
            }
            for r in rows
        ]

    def delete_lease(self, lease_id: str) -> bool:
        with self._cursor() as conn:
            cursor = conn.execute("DELETE FROM resource_leases WHERE lease_id=?", (lease_id,))
            conn.commit()
        return cursor.rowcount > 0

    # ── M1-3 Plaza Message CRUD ──

    def save_plaza_message(
        self,
        message_id: str,
        channel: str,
        sender: str,
        ts: float,
        payload: dict[str, Any],
        hash_val: str,
        role: str = "",
        task_ref: str = "",
    ) -> bool:
        # INSERT OR IGNORE on hash UNIQUE — sha256 dedupe. Returns True for a
        # new write, False when a duplicate is skipped.
        with self._cursor() as conn:
            cursor = conn.execute(
                """INSERT OR IGNORE INTO plaza_messages
                   (message_id, channel, sender, role, task_ref, ts, payload_json, hash)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    message_id,
                    channel,
                    sender,
                    role,
                    task_ref,
                    ts,
                    json.dumps(payload, ensure_ascii=False),
                    hash_val,
                ),
            )
        return cursor.rowcount > 0

    def verify_plaza_message(self, message_id: str) -> bool:
        # Read-back verification: SELECT immediately after write to confirm
        # durability. Missing = alert, never silent (source plan §5.5).
        with self._cursor() as conn:
            row = conn.execute(
                "SELECT 1 FROM plaza_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        return row is not None

    def load_plaza_messages(
        self, channel: str = "", since_id: str = "", limit: int = 500
    ) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            if channel and since_id:
                rows = conn.execute(
                    """SELECT * FROM plaza_messages
                       WHERE channel = ? AND message_id > ?
                       ORDER BY ts ASC LIMIT ?""",
                    (channel, since_id, limit),
                ).fetchall()
            elif channel:
                rows = conn.execute(
                    """SELECT * FROM plaza_messages
                       WHERE channel = ?
                       ORDER BY ts ASC LIMIT ?""",
                    (channel, limit),
                ).fetchall()
            elif since_id:
                rows = conn.execute(
                    """SELECT * FROM plaza_messages
                       WHERE message_id > ?
                       ORDER BY ts ASC LIMIT ?""",
                    (since_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM plaza_messages ORDER BY ts ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("payload_json", "{}"))
            except (json.JSONDecodeError, TypeError):
                d["payload"] = {}
            results.append(d)
        return results

    def load_all_plaza_messages(self) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            rows = conn.execute("SELECT * FROM plaza_messages ORDER BY ts ASC").fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("payload_json", "{}"))
            except (json.JSONDecodeError, TypeError):
                d["payload"] = {}
            results.append(d)
        return results

    # ── M1-3 Plaza Channel CRUD ──

    def save_plaza_channel(
        self,
        name: str,
        participants: list[str],
        max_rounds: int,
        current_round: int,
        suspended: bool,
    ) -> None:
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO plaza_channels
                   (name, participants_json, max_rounds, current_round, suspended)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(name) DO UPDATE SET
                       participants_json=excluded.participants_json,
                       max_rounds=excluded.max_rounds,
                       current_round=excluded.current_round,
                       suspended=excluded.suspended""",
                (
                    name,
                    json.dumps(participants),
                    max_rounds,
                    current_round,
                    1 if suspended else 0,
                ),
            )

    def delete_plaza_channel(self, name: str) -> bool:
        with self._cursor() as conn:
            cursor = conn.execute("DELETE FROM plaza_channels WHERE name = ?", (name,))
        return cursor.rowcount > 0

    def load_plaza_channels(self) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            rows = conn.execute("SELECT * FROM plaza_channels").fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                d["participants"] = json.loads(d.pop("participants_json", "[]"))
            except (json.JSONDecodeError, TypeError):
                d["participants"] = []
            d["suspended"] = bool(d.get("suspended", 0))
            results.append(d)
        return results

    # ── M1-3 Swarm Agent CRUD ──

    def save_swarm_agent(
        self,
        agent_id: str,
        name: str,
        capabilities: list[str],
        handoff_targets: list[str],
        max_hops: int,
        status: str,
        metadata: dict[str, Any],
        team: str = "default",
    ) -> None:
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO swarm_agents
                   (agent_id, name, capabilities_json, handoff_targets_json,
                    max_hops, status, metadata_json, team)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(agent_id) DO UPDATE SET
                       name=excluded.name,
                       capabilities_json=excluded.capabilities_json,
                       handoff_targets_json=excluded.handoff_targets_json,
                       max_hops=excluded.max_hops,
                       status=excluded.status,
                       metadata_json=excluded.metadata_json""",
                (
                    agent_id,
                    name,
                    json.dumps(capabilities),
                    json.dumps(handoff_targets),
                    max_hops,
                    status,
                    json.dumps(metadata, ensure_ascii=False),
                    team,
                ),
            )

    def delete_swarm_agent(self, agent_id: str) -> bool:
        with self._cursor() as conn:
            cursor = conn.execute("DELETE FROM swarm_agents WHERE agent_id = ?", (agent_id,))
        return cursor.rowcount > 0

    def load_swarm_agents(self) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            rows = conn.execute("SELECT * FROM swarm_agents").fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                d["capabilities"] = json.loads(d.pop("capabilities_json", "[]"))
            except (json.JSONDecodeError, TypeError):
                d["capabilities"] = []
            try:
                d["handoff_targets"] = json.loads(d.pop("handoff_targets_json", "[]"))
            except (json.JSONDecodeError, TypeError):
                d["handoff_targets"] = []
            try:
                d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
            except (json.JSONDecodeError, TypeError):
                d["metadata"] = {}
            results.append(d)
        return results

    # ── M1-3 Swarm Delegation CRUD ──

    def save_swarm_delegation(
        self,
        delegation_id: str,
        delegator: str,
        delegatee: str,
        task: str,
        status: str,
        hop_count: int,
        created_at: float,
        completed_at: float = 0.0,
        result: dict[str, Any] | None = None,
    ) -> None:
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO swarm_delegations
                   (id, delegator, delegatee, task, status, hop_count,
                    created_at, completed_at, result_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       status=excluded.status,
                       hop_count=excluded.hop_count,
                       completed_at=excluded.completed_at,
                       result_json=excluded.result_json""",
                (
                    delegation_id,
                    delegator,
                    delegatee,
                    task,
                    status,
                    hop_count,
                    created_at,
                    completed_at,
                    json.dumps(result or {}, ensure_ascii=False),
                ),
            )

    def load_swarm_delegations(self) -> list[dict[str, Any]]:
        with self._cursor() as conn:
            rows = conn.execute("SELECT * FROM swarm_delegations").fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                d["result"] = json.loads(d.pop("result_json", "{}"))
            except (json.JSONDecodeError, TypeError):
                d["result"] = {}
            results.append(d)
        return results

    # ── M1-3 Team Launch Phase CRUD ──

    def set_team_launch_phase(self, team: str, phase: str) -> None:
        # phase: active / finished / reconciled. Crash recovery scans active.
        with self._cursor() as conn:
            conn.execute(
                """INSERT INTO team_launch_phases (team, phase, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(team) DO UPDATE SET
                       phase=excluded.phase,
                       updated_at=excluded.updated_at""",
                (team, phase, time.time()),
            )

    def get_team_launch_phases(self, phase: str = "") -> list[dict[str, Any]]:
        with self._cursor() as conn:
            if phase:
                rows = conn.execute(
                    "SELECT * FROM team_launch_phases WHERE phase = ?",
                    (phase,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM team_launch_phases").fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        """Close the database connection."""
        if self._conn:
            self._conn.close()
            self._conn = None
