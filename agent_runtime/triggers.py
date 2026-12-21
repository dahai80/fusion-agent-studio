"""Webhook and Cron trigger system for agent execution."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .paths import studio_home

logger = logging.getLogger(__name__)


def _cron_job_timeout() -> float:
    raw = os.environ.get("FUSION_CRON_JOB_TIMEOUT", "300").strip()
    try:
        val = float(raw)
    except ValueError:
        logger.warning("FUSION_CRON_JOB_TIMEOUT invalid '%s', fallback 300", raw)
        return 300.0
    return val


def _cron_poll_interval() -> float:
    # #477: poll tick override (tests drive continuous/interval loops fast).
    raw = os.environ.get("FUSION_CRON_POLL_INTERVAL", "15").strip()
    try:
        val = float(raw)
    except ValueError:
        return 15.0
    return max(0.05, val)


LOOP_MODES = ("cron", "continuous", "interval", "event_driven")


def _normalize_loop_mode(raw: str) -> str:
    mode = (raw or "cron").strip().lower().replace("-", "_")
    if mode not in LOOP_MODES:
        logger.warning("invalid loop_mode %r, fallback 'cron'", raw)
        return "cron"
    return mode


def _extract_loop_tokens(result) -> int:
    # #477: handler result -> per-iteration token spend. Accepts
    # {"usage": {"total_tokens": N}} / {"total_tokens": N} shapes.
    if not isinstance(result, dict):
        return 0
    usage = result.get("usage")
    if isinstance(usage, dict):
        for key in ("total_tokens", "completion_tokens", "prompt_tokens"):
            try:
                val = int(usage.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if val > 0:
                return val
    try:
        return int(result.get("total_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _detect_local_tz():
    # #270: resolve the system local timezone, do not hardcode UTC. Prefer the
    # tzinfo from datetime.now().astimezone() (includes IANA name); fall back to
    # building a fixed offset from time.localtime().tm_gmtoff.
    try:
        local = datetime.now().astimezone()
        tzinfo = local.tzinfo
        if tzinfo is not None:
            return tzinfo, _tz_name(tzinfo)
    except Exception as e:
        logger.warning("detect local tz failed (%s), fallback fixed-offset", e)
    offset = time.localtime().tm_gmtoff
    return timezone(timedelta(seconds=offset)), f"UTC{offset / 3600:+.0f}"


def _tz_name(tzinfo):
    name = getattr(tzinfo, "key", None) or getattr(tzinfo, "tzname", None)
    if callable(name):
        try:
            name = name(datetime.now())
        except Exception:
            name = None
    return name or "local"


def _cron_tz():
    # #270: when FUSION_CRON_TZ is unset default to the system local timezone
    # (not UTC), matching systemd/launchd/cron conventions. An explicit "UTC" still
    # uses UTC. Warn once if the system is non-UTC and the env is unset.
    raw = os.environ.get("FUSION_CRON_TZ")
    if raw is not None:
        tz_name = raw.strip()
        if not tz_name or tz_name.upper() == "UTC":
            return timezone.utc
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(tz_name)
        except Exception as e:
            logger.warning("FUSION_CRON_TZ '%s' invalid (%s), fallback local", tz_name, e)
    local_tz, local_name = _detect_local_tz()
    if local_name and local_name.upper() != "UTC":
        logger.warning(
            "FUSION_CRON_TZ unset; cron jobs fire in system local tz '%s' "
            "(set FUSION_CRON_TZ to override). #270",
            local_name,
        )
    return local_tz


@dataclass
class Webhook:
    """A webhook trigger configuration."""

    id: str
    name: str
    secret: str = ""
    graph_id: str = ""
    enabled: bool = True
    created_at: float = 0.0
    # #455: per-hook token-bucket rate limit (requests/min) + audit fields
    rate_limit_per_min: int = 30
    invoke_count: int = 0
    last_invoked_at: float = 0.0

    def to_dict(self, include_secret: bool = False) -> dict[str, Any]:
        data = {
            "id": self.id,
            "name": self.name,
            "graph_id": self.graph_id,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "rate_limit_per_min": self.rate_limit_per_min,
            "invoke_count": self.invoke_count,
            "last_invoked_at": self.last_invoked_at,
        }
        if include_secret:
            data["secret"] = self.secret
        return data


@dataclass
class CronJob:
    """A scheduled cron job configuration."""

    id: str
    name: str
    expression: str  # cron expression: "*/5 * * * *"
    graph_id: str = ""
    enabled: bool = True
    last_run: float = 0.0
    next_run: float = 0.0
    created_at: float = 0.0
    input_data: str = ""
    max_retries: int = 0
    retry_count: int = 0
    one_shot: bool = False  # #141 priority-3: one-shot run_at, auto-unregistered after firing
    # #477: loop modes. cron = expression-driven (existing semantics);
    # continuous = back-to-back; interval = fixed interval_seconds;
    # event_driven = armed only by CronManager.trigger_event().
    loop_mode: str = "cron"
    interval_seconds: int = 60
    max_iterations: int = 0  # 0 = unbounded
    iteration_count: int = 0
    token_budget: int = 0  # cumulative across iterations, 0 = none
    tokens_used: int = 0
    permission_mode: str = ""  # per-iteration permission mode ("" = inherit)
    loop_stop_reason: str = ""  # "" | budget_exceeded | max_iterations | cancelled

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "expression": self.expression,
            "graph_id": self.graph_id,
            "enabled": self.enabled,
            "last_run": self.last_run,
            "next_run": self.next_run,
            "created_at": self.created_at,
            "input_data": self.input_data,
            "max_retries": self.max_retries,
            "retry_count": self.retry_count,
            "one_shot": self.one_shot,
            "loop_mode": self.loop_mode,
            "interval_seconds": self.interval_seconds,
            "max_iterations": self.max_iterations,
            "iteration_count": self.iteration_count,
            "token_budget": self.token_budget,
            "tokens_used": self.tokens_used,
            "permission_mode": self.permission_mode,
            "loop_stop_reason": self.loop_stop_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CronJob:
        return cls(
            id=data["id"],
            name=data["name"],
            expression=data["expression"],
            graph_id=data.get("graph_id", ""),
            enabled=data.get("enabled", True),
            last_run=data.get("last_run", 0.0),
            next_run=data.get("next_run", 0.0),
            created_at=data.get("created_at", 0.0),
            input_data=data.get("input_data", ""),
            max_retries=data.get("max_retries", 0),
            retry_count=data.get("retry_count", 0),
            one_shot=data.get("one_shot", False),
            loop_mode=_normalize_loop_mode(str(data.get("loop_mode", "cron"))),
            interval_seconds=int(data.get("interval_seconds", 60) or 0),
            max_iterations=int(data.get("max_iterations", 0) or 0),
            iteration_count=int(data.get("iteration_count", 0) or 0),
            token_budget=int(data.get("token_budget", 0) or 0),
            tokens_used=int(data.get("tokens_used", 0) or 0),
            permission_mode=str(data.get("permission_mode", "") or ""),
            loop_stop_reason=str(data.get("loop_stop_reason", "") or ""),
        )


@dataclass
class CronExecution:
    """Record of a single cron job execution."""

    id: str = ""
    job_id: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    status: str = ""
    error: str = ""
    result_preview: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "job_id": self.job_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "status": self.status,
            "error": self.error,
            "result_preview": self.result_preview,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CronExecution:
        return cls(
            id=data.get("id", ""),
            job_id=data.get("job_id", ""),
            started_at=data.get("started_at", 0.0),
            finished_at=data.get("finished_at", 0.0),
            status=data.get("status", ""),
            error=data.get("error", ""),
            result_preview=data.get("result_preview", ""),
        )


class WebhookManager:
    """Manages webhook triggers for agent execution.

    #455: inbound trigger surface — JSON-file persistence, CRUD, per-hook
    token-bucket rate limit, idempotency-key window, and HMAC-SHA256
    verification over the raw request body (never a re-serialization)."""

    IDEMPOTENCY_WINDOW_S = 600.0

    def __init__(self, store_path: str | None = None):
        # store_path=None → transient in-memory manager (legacy test/programmatic
        # use). The REST singleton (get_webhook_manager) passes the real path so
        # hooks survive daemon restarts.
        import secrets as _secrets

        self._secrets_mod = _secrets
        self._webhooks: dict[str, Webhook] = {}
        self._handlers: dict[str, Callable] = {}
        self._buckets: dict[str, list] = {}
        self._idempotency: dict[str, tuple] = {}
        self._store_path = store_path
        if self._store_path:
            self._load()

    def _load(self) -> None:
        try:
            with open(self._store_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for wid, rec in data.items():
            try:
                self._webhooks[wid] = Webhook(
                    id=rec.get("id", wid),
                    name=rec.get("name", ""),
                    secret=rec.get("secret", ""),
                    graph_id=rec.get("graph_id", ""),
                    enabled=bool(rec.get("enabled", True)),
                    created_at=float(rec.get("created_at", 0.0)),
                    rate_limit_per_min=int(rec.get("rate_limit_per_min", 30)),
                    invoke_count=int(rec.get("invoke_count", 0)),
                    last_invoked_at=float(rec.get("last_invoked_at", 0.0)),
                )
            except (TypeError, ValueError) as e:
                logger.warning("webhook load skip id=%s: %s", wid, e)
        logger.info(
            "webhook manager loaded %d hooks from %s", len(self._webhooks), self._store_path
        )

    def _save(self) -> None:
        if not self._store_path:
            return
        try:
            import tempfile
            from pathlib import Path

            path = Path(self._store_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {w.id: w.to_dict(include_secret=True) for w in self._webhooks.values()}
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".webhooks-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._store_path)
        except OSError as e:
            logger.error("webhook save failed: %s", e)

    def create(
        self,
        name: str,
        graph_id: str,
        secret: str = "",
        enabled: bool = True,
        rate_limit_per_min: int = 30,
    ) -> Webhook:
        webhook_id = f"wh-{self._secrets_mod.token_hex(6)}"
        if not secret:
            secret = self._secrets_mod.token_hex(24)
        webhook = Webhook(
            id=webhook_id,
            name=name,
            secret=secret,
            graph_id=graph_id,
            enabled=enabled,
            created_at=time.time(),
            rate_limit_per_min=max(1, int(rate_limit_per_min)),
        )
        self._webhooks[webhook_id] = webhook
        self._save()
        logger.info("webhook created id=%s name=%s graph=%s", webhook_id, name, graph_id)
        return webhook

    def delete(self, webhook_id: str) -> bool:
        if webhook_id not in self._webhooks:
            return False
        del self._webhooks[webhook_id]
        self._handlers.pop(webhook_id, None)
        self._buckets.pop(webhook_id, None)
        self._save()
        logger.info("webhook deleted id=%s", webhook_id)
        return True

    def set_enabled(self, webhook_id: str, enabled: bool) -> Webhook | None:
        webhook = self._webhooks.get(webhook_id)
        if webhook is None:
            return None
        webhook.enabled = enabled
        self._save()
        return webhook

    def register(self, webhook: Webhook, handler: Callable | None = None) -> None:
        self._webhooks[webhook.id] = webhook
        if handler:
            self._handlers[webhook.id] = handler
        self._save()

    def unregister(self, webhook_id: str) -> None:
        self._webhooks.pop(webhook_id, None)
        self._handlers.pop(webhook_id, None)
        self._save()

    def get(self, webhook_id: str) -> Webhook | None:
        return self._webhooks.get(webhook_id)

    def list(self) -> list[dict]:
        return [w.to_dict() for w in self._webhooks.values()]

    def verify_signature(self, webhook: Webhook, raw_body: bytes, signature: str) -> bool:
        if not webhook.secret or not signature:
            return False
        expected = hmac.new(webhook.secret.encode(), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature.strip().lower())

    def check_rate_limit(self, webhook: Webhook) -> bool:
        now = time.time()
        rate = max(1, webhook.rate_limit_per_min)
        bucket = self._buckets.get(webhook.id)
        if bucket is None:
            # First call consumes its own token: effective burst = rate, not
            # rate+1 (the AC test fires N+1 calls and expects the last to 429).
            self._buckets[webhook.id] = [float(rate) - 1.0, now]
            return True
        tokens, last = bucket
        tokens = min(float(rate), tokens + (now - last) * (rate / 60.0))
        if tokens < 1.0:
            bucket[0], bucket[1] = tokens, now
            logger.warning("webhook rate limited id=%s rate=%d/min", webhook.id, rate)
            return False
        bucket[0], bucket[1] = tokens - 1.0, now
        return True

    def idempotent_run_id(self, key: str) -> str:
        rec = self._idempotency.get(key)
        if rec is None:
            return ""
        run_id, ts = rec
        if time.time() - ts > self.IDEMPOTENCY_WINDOW_S:
            self._idempotency.pop(key, None)
            return ""
        return run_id

    def record_idempotency(self, key: str, run_id: str) -> None:
        now = time.time()
        stale = [
            k for k, (_, ts) in self._idempotency.items() if now - ts > self.IDEMPOTENCY_WINDOW_S
        ]
        for k in stale:
            self._idempotency.pop(k, None)
        self._idempotency[key] = (run_id, now)

    def record_invoke(self, webhook: Webhook) -> None:
        webhook.invoke_count += 1
        webhook.last_invoked_at = time.time()
        self._save()

    async def handle(self, webhook_id: str, payload: dict, headers: dict | None = None) -> dict:
        webhook = self._webhooks.get(webhook_id)
        if not webhook or not webhook.enabled:
            return {"error": "Webhook not found or disabled"}
        # Verify signature if secret is set
        if webhook.secret and headers:
            signature = self._compute_signature(payload, webhook.secret)
            received = headers.get("x-webhook-signature", "")
            if signature != received:
                return {"error": "Invalid signature"}
        handler = self._handlers.get(webhook_id)
        if handler:
            return await handler(webhook, payload)
        logger.info("Webhook %s triggered (no handler)", webhook_id)
        return {"status": "received", "webhook_id": webhook_id}

    @staticmethod
    def _compute_signature(payload: dict, secret: str) -> str:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    @property
    def count(self) -> int:
        return len(self._webhooks)


_webhook_manager_instance: "WebhookManager | None" = None


def get_webhook_manager() -> WebhookManager:
    # #455: process-wide singleton backing the /v1/webhooks REST surface.
    # Persistent store survives daemon restarts.
    global _webhook_manager_instance
    if _webhook_manager_instance is None:
        store_path = os.path.join(str(studio_home()), "inbound_webhooks.json")
        _webhook_manager_instance = WebhookManager(store_path=store_path)
    return _webhook_manager_instance


class CronManager:
    """Manages scheduled cron jobs with SQLite persistence and full 5-field cron parsing."""

    def __init__(
        self,
        db_path: str = "",
        default_handler: Callable | None = None,
        failure_callback: Callable | None = None,
    ):
        self._jobs: dict[str, CronJob] = {}
        self._handlers: dict[str, Callable] = {}
        self._running = False
        self._task: asyncio.Task | None = None
        self._db_path = db_path
        self._conn = None
        # Audit A-6/R-7/3M-3: cron _save_job/_save_execution/_delete_job run across
        # threads (to_thread) plus the event-loop thread sharing one connection with
        # no lock and no WAL. RLock serializes all DB ops; WAL keeps reads from
        # blocking writes; busy_timeout waits on locks.
        import threading

        self._write_lock = threading.RLock()
        self._default_handler: Callable | None = default_handler
        # #501: failure alert callback - invoked with (job, execution) on timeout or
        # exception; the callback itself must not raise.
        self._failure_callback: Callable | None = failure_callback
        if db_path:
            self._init_db(db_path)
            self._load_jobs()

    def _init_db(self, db_path: str) -> None:
        import sqlite3

        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS cron_jobs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                expression TEXT NOT NULL,
                graph_id TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1,
                last_run REAL DEFAULT 0,
                next_run REAL DEFAULT 0,
                created_at REAL DEFAULT 0,
                input_data TEXT DEFAULT '',
                max_retries INTEGER DEFAULT 0,
                retry_count INTEGER DEFAULT 0,
                one_shot INTEGER DEFAULT 0,
                loop_mode TEXT DEFAULT 'cron',
                interval_seconds INTEGER DEFAULT 60,
                max_iterations INTEGER DEFAULT 0,
                iteration_count INTEGER DEFAULT 0,
                token_budget INTEGER DEFAULT 0,
                tokens_used INTEGER DEFAULT 0,
                permission_mode TEXT DEFAULT '',
                loop_stop_reason TEXT DEFAULT ''
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS cron_executions (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                started_at REAL DEFAULT 0,
                finished_at REAL DEFAULT 0,
                status TEXT DEFAULT '',
                error TEXT DEFAULT '',
                result_preview TEXT DEFAULT ''
            )
        """)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cron_exec_job ON cron_executions(job_id)"
        )
        self._conn.commit()
        # Audit 3M-6: schema version management. PRAGMA user_version gates ordered migrations.
        self._run_schema_migrations(self._conn)
        logger.info("CronManager DB initialized: %s", db_path)

    def _run_schema_migrations(self, conn) -> None:
        migrations = [
            self._migration_v1_one_shot,
            self._migration_v2_loop_modes,
        ]
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        for idx, migrate in enumerate(migrations, start=1):
            if current >= idx:
                continue
            logger.info("triggers schema migration v%d (from v%d)", idx, current)
            migrate(conn)
            conn.execute(f"PRAGMA user_version = {idx}")
            conn.commit()
            current = idx

    def _migration_v1_one_shot(self, conn) -> None:
        # #141 priority-3: older DBs lack the one_shot column; ALTER as a fallback
        # migration (CREATE IF NOT EXISTS does not add columns).
        # Idempotent: probe for the column before ALTER.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(cron_jobs)").fetchall()}
        if "one_shot" not in cols:
            conn.execute("ALTER TABLE cron_jobs ADD COLUMN one_shot INTEGER DEFAULT 0")
            logger.info("CronManager migrated cron_jobs: added one_shot column")

    def _migration_v2_loop_modes(self, conn) -> None:
        # #477: loop-mode columns for old DBs (CREATE IF NOT EXISTS adds none).
        cols = {row[1] for row in conn.execute("PRAGMA table_info(cron_jobs)").fetchall()}
        additions = {
            "loop_mode": "TEXT DEFAULT 'cron'",
            "interval_seconds": "INTEGER DEFAULT 60",
            "max_iterations": "INTEGER DEFAULT 0",
            "iteration_count": "INTEGER DEFAULT 0",
            "token_budget": "INTEGER DEFAULT 0",
            "tokens_used": "INTEGER DEFAULT 0",
            "permission_mode": "TEXT DEFAULT ''",
            "loop_stop_reason": "TEXT DEFAULT ''",
        }
        for col, decl in additions.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE cron_jobs ADD COLUMN {col} {decl}")
        logger.info("CronManager migrated cron_jobs: loop-mode columns (#477)")

    def _load_jobs(self) -> None:
        if not self._conn:
            return
        with self._write_lock:
            rows = self._conn.execute("SELECT * FROM cron_jobs").fetchall()
            for row in rows:
                job = CronJob(
                    id=row[0],
                    name=row[1],
                    expression=row[2],
                    graph_id=row[3],
                    enabled=bool(row[4]),
                    last_run=row[5],
                    next_run=row[6],
                    created_at=row[7],
                    input_data=row[8],
                    max_retries=row[9],
                    retry_count=row[10],
                    one_shot=bool(row[11]) if len(row) > 11 else False,
                    loop_mode=_normalize_loop_mode(str(row[12]) if len(row) > 12 else "cron"),
                    interval_seconds=int(row[13]) if len(row) > 13 else 60,
                    max_iterations=int(row[14]) if len(row) > 14 else 0,
                    iteration_count=int(row[15]) if len(row) > 15 else 0,
                    token_budget=int(row[16]) if len(row) > 16 else 0,
                    tokens_used=int(row[17]) if len(row) > 17 else 0,
                    permission_mode=str(row[18]) if len(row) > 18 else "",
                    loop_stop_reason=str(row[19]) if len(row) > 19 else "",
                )
                self._jobs[job.id] = job
        logger.info("Loaded %d cron jobs from DB", len(self._jobs))

    def _save_job(self, job: CronJob) -> None:
        if not self._conn:
            return
        with self._write_lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO cron_jobs
                   (id, name, expression, graph_id, enabled, last_run, next_run, created_at, input_data, max_retries, retry_count, one_shot,
                    loop_mode, interval_seconds, max_iterations, iteration_count, token_budget, tokens_used, permission_mode, loop_stop_reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job.id,
                    job.name,
                    job.expression,
                    job.graph_id,
                    int(job.enabled),
                    job.last_run,
                    job.next_run,
                    job.created_at,
                    job.input_data,
                    job.max_retries,
                    job.retry_count,
                    int(job.one_shot),
                    job.loop_mode,
                    job.interval_seconds,
                    job.max_iterations,
                    job.iteration_count,
                    job.token_budget,
                    job.tokens_used,
                    job.permission_mode,
                    job.loop_stop_reason,
                ),
            )
            self._conn.commit()

    def _delete_job(self, job_id: str) -> None:
        if not self._conn:
            return
        with self._write_lock:
            self._conn.execute("DELETE FROM cron_jobs WHERE id = ?", (job_id,))
            self._conn.commit()

    EXECUTION_TTL_SECONDS = 7 * 24 * 3600

    def _save_execution(self, exe: CronExecution) -> None:
        if not self._conn:
            return
        with self._write_lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO cron_executions
                   (id, job_id, started_at, finished_at, status, error, result_preview)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    exe.id,
                    exe.job_id,
                    exe.started_at,
                    exe.finished_at,
                    exe.status,
                    exe.error,
                    exe.result_preview,
                ),
            )
            cutoff = time.time() - self.EXECUTION_TTL_SECONDS
            result = self._conn.execute(
                "DELETE FROM cron_executions WHERE started_at < ?", (cutoff,)
            )
            if result.rowcount:
                logger.info("Cleaned up %d expired cron execution records", result.rowcount)
            self._conn.commit()

    def _next_run_for(self, job: CronJob) -> float:
        # #477: mode-aware scheduling. cron/one_shot = expression; interval =
        # fixed offset; continuous = back-to-back (next tick); event_driven =
        # dormant (0) until trigger_event() arms it.
        if job.one_shot or job.loop_mode == "cron":
            return self._compute_next_run(job.expression)
        if job.loop_mode == "interval":
            interval = int(job.interval_seconds or 0)
            if interval < 1:
                logger.warning("job %s interval_seconds<1, fallback 60", job.id)
                interval = 60
            return time.time() + interval
        if job.loop_mode == "continuous":
            return time.time()
        return 0.0

    def trigger_event(self, job_id: str) -> bool:
        # #477: arm an event_driven job for one run on the next tick.
        job = self._jobs.get(job_id)
        if job is None or not job.enabled:
            logger.warning("trigger_event: job %s missing or disabled", job_id)
            return False
        if job.loop_mode != "event_driven":
            logger.warning(
                "trigger_event: job %s loop_mode=%s, not event_driven", job_id, job.loop_mode
            )
            return False
        job.next_run = time.time()
        self._save_job(job)
        logger.info("event_driven job %s armed for next tick", job_id)
        return True

    def register(self, job: CronJob, handler: Callable | None = None) -> None:
        job.loop_mode = _normalize_loop_mode(job.loop_mode)
        job.loop_stop_reason = ""
        job.next_run = self._next_run_for(job)
        if not job.created_at:
            job.created_at = time.time()
        self._jobs[job.id] = job
        if handler:
            self._handlers[job.id] = handler
        self._save_job(job)
        logger.info("Cron job registered: %s (%s, mode=%s)", job.id, job.expression, job.loop_mode)

    async def aregister(self, job: CronJob, handler: Callable | None = None) -> None:
        job.loop_mode = _normalize_loop_mode(job.loop_mode)
        job.loop_stop_reason = ""
        job.next_run = self._next_run_for(job)
        if not job.created_at:
            job.created_at = time.time()
        self._jobs[job.id] = job
        if handler:
            self._handlers[job.id] = handler
        await asyncio.to_thread(self._save_job, job)
        logger.info(
            "Cron job registered (async): %s (%s, mode=%s)", job.id, job.expression, job.loop_mode
        )

    def _build_once_job(
        self,
        run_at: float,
        graph_id: str,
        input_data: str,
        job_id: str,
        name: str,
        handler: Callable | None,
    ) -> CronJob:
        # Audit P2-13: extract the construction logic so register_once/aregister_once
        # each persist exactly once (the old aregister_once called register_once,
        # saving synchronously and then again async = double write).
        if not job_id:
            job_id = f"once_{int(time.time() * 1000)}_{id(self) % 100000}"
        job = CronJob(
            id=job_id,
            name=name or job_id,
            expression="@once",
            graph_id=graph_id,
            input_data=input_data,
            next_run=float(run_at) if run_at > 0 else time.time(),
            created_at=time.time(),
            one_shot=True,
        )
        self._jobs[job_id] = job
        if handler:
            self._handlers[job_id] = handler
        return job

    def register_once(
        self,
        run_at: float,
        graph_id: str,
        input_data: str = "",
        job_id: str = "",
        name: str = "",
        handler: Callable | None = None,
    ) -> CronJob:
        # #141 priority-3: one-shot timer (run_at). No cron expression; next_run=run_at,
        # one_shot=True auto-unregisters in _run_loop after firing. If run_at already
        # elapsed, it queues immediately on the next tick.
        job = self._build_once_job(run_at, graph_id, input_data, job_id, name, handler)
        self._save_job(job)
        logger.info("One-shot cron job registered: %s run_at=%.0f", job.id, job.next_run)
        return job

    async def aregister_once(
        self,
        run_at: float,
        graph_id: str,
        input_data: str = "",
        job_id: str = "",
        name: str = "",
        handler: Callable | None = None,
    ) -> CronJob:
        # Audit P2-13: single async persist (no longer delegates to register_once
        # for a synchronous save).
        job = self._build_once_job(run_at, graph_id, input_data, job_id, name, handler)
        await asyncio.to_thread(self._save_job, job)
        logger.info("One-shot cron job registered (async): %s run_at=%.0f", job.id, job.next_run)
        return job

    def unregister(self, job_id: str) -> None:
        self._jobs.pop(job_id, None)
        self._handlers.pop(job_id, None)
        self._delete_job(job_id)
        logger.info("Cron job unregistered: %s", job_id)

    async def aunregister(self, job_id: str) -> None:
        self._jobs.pop(job_id, None)
        self._handlers.pop(job_id, None)
        await asyncio.to_thread(self._delete_job, job_id)
        logger.info("Cron job unregistered (async): %s", job_id)

    def get(self, job_id: str) -> CronJob | None:
        return self._jobs.get(job_id)

    def list(self) -> list[dict]:
        return [j.to_dict() for j in self._jobs.values()]

    def list_executions(self, job_id: str = "", limit: int = 20) -> list[dict]:
        if not self._conn:
            return []
        with self._write_lock:
            if job_id:
                rows = self._conn.execute(
                    "SELECT * FROM cron_executions WHERE job_id = ? ORDER BY started_at DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM cron_executions ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        results = []
        for row in rows:
            results.append(
                CronExecution(
                    id=row[0],
                    job_id=row[1],
                    started_at=row[2],
                    finished_at=row[3],
                    status=row[4],
                    error=row[5],
                    result_preview=row[6],
                ).to_dict()
            )
        return results

    async def alist_executions(self, job_id: str = "", limit: int = 20) -> list[dict]:
        return await asyncio.to_thread(self.list_executions, job_id, limit)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("CronManager started")

    def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None
        # #477: supervisor stop terminates every still-enabled recurring job —
        # record the cancellation so the stop reason is queryable, not silent.
        stopped = 0
        for job in self._jobs.values():
            if job.enabled and not job.one_shot:
                job.loop_stop_reason = "cancelled"
                self._save_job(job)
                stopped += 1
        if stopped:
            logger.info("CronManager stopped: %d recurring jobs marked cancelled", stopped)
        logger.info("CronManager stopped")

    async def _run_loop(self) -> None:
        poll = _cron_poll_interval()
        while self._running:
            now = time.time()
            due_jobs = []
            for job in list(self._jobs.values()):
                if not job.enabled:
                    continue
                if job.next_run > 0 and now >= job.next_run:
                    due_jobs.append(job)
            if due_jobs:
                tasks = [self._run_single_job(job) for job in due_jobs]
                await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(poll)

    async def _run_single_job(self, job: CronJob) -> None:
        now = time.time()
        if job.loop_stop_reason == "cancelled":
            # stale supervisor-stop marker from a previous daemon lifetime
            job.loop_stop_reason = ""
        exe = CronExecution(
            id=f"exe_{job.id}_{int(now)}",
            job_id=job.id,
            started_at=now,
        )
        handler = self._handlers.get(job.id) or self._default_handler
        timeout = _cron_job_timeout()
        result = None
        if handler:
            try:
                result = await asyncio.wait_for(handler(job), timeout=timeout or None)
                if isinstance(result, dict) and result.get("status") == "failed":
                    exe.status = "failed"
                    exe.error = str(result.get("error") or "cron handler reported failure")[:500]
                    logger.error("Cron job %s handler returned failure: %s", job.id, exe.error)
                    self._handle_retry(job)
                    self._notify_failure(job, exe)
                else:
                    exe.status = "success"
                    exe.result_preview = str(result)[:200] if result else ""
                    job.retry_count = 0
            except asyncio.TimeoutError:
                logger.warning("Cron job %s timed out after %.0fs", job.id, timeout)
                exe.status = "failed"
                exe.error = f"job timed out after {timeout:.0f}s"
                self._handle_retry(job)
                self._notify_failure(job, exe)
            except Exception as e:
                logger.error("Cron job %s failed: %s", job.id, e)
                exe.status = "failed"
                exe.error = str(e)[:500]
                self._handle_retry(job)
                self._notify_failure(job, exe)
        else:
            exe.status = "no_handler"
        exe.finished_at = time.time()
        commit = asyncio.create_task(self._finish_iteration(job, exe, result))
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError:
            logger.info("Draining cron persistence for job %s", job.id)
            await commit
            raise

    async def _finish_iteration(self, job: CronJob, exe: CronExecution, result: Any) -> None:
        await asyncio.to_thread(self._save_execution, exe)
        job.last_run = exe.started_at
        if job.one_shot:
            logger.info("One-shot cron job %s fired and auto-unregistered", job.id)
            self._jobs.pop(job.id, None)
            self._handlers.pop(job.id, None)
            await asyncio.to_thread(self._delete_job, job.id)
        else:
            # #477: iteration-boundary accounting — budget/iteration caps stop
            # the loop between iterations, never mid-run.
            stop_reason = self._post_iteration_accounting(job, result)
            if stop_reason:
                job.enabled = False
                job.loop_stop_reason = stop_reason
                logger.info(
                    "loop job %s stopped: %s (iters=%d/%s tokens=%d/%s)",
                    job.id,
                    stop_reason,
                    job.iteration_count,
                    job.max_iterations or "unbounded",
                    job.tokens_used,
                    job.token_budget or "none",
                )
            elif job.loop_mode == "event_driven":
                # one run per event: go dormant until the next trigger_event
                job.next_run = 0.0
            else:
                job.next_run = self._next_run_for(job)
            await asyncio.to_thread(self._save_job, job)

    def _post_iteration_accounting(self, job: CronJob, result) -> str:
        # #477: returns loop_stop_reason when the loop must terminate at this
        # iteration boundary, "" to continue.
        job.iteration_count += 1
        tokens = _extract_loop_tokens(result)
        if tokens:
            job.tokens_used += tokens
        if job.token_budget > 0 and job.tokens_used >= job.token_budget:
            return "budget_exceeded"
        if job.max_iterations > 0 and job.iteration_count >= job.max_iterations:
            return "max_iterations"
        return ""

    def _handle_retry(self, job: CronJob) -> None:
        if job.retry_count < job.max_retries:
            job.retry_count += 1
            logger.info("Cron job %s retry %d/%d", job.id, job.retry_count, job.max_retries)
        else:
            job.enabled = False
            logger.warning(
                "Cron job %s disabled after exhausting %d retries", job.id, job.max_retries
            )

    def _notify_failure(self, job: CronJob, exe: CronExecution) -> None:
        # #501: failure alert - single callback, invoked in sync context; callback
        # exceptions are logged only, never propagated.
        cb = self._failure_callback
        if cb is None:
            return
        try:
            cb(job, exe)
        except Exception as e:
            logger.error("cron failure callback error for job %s: %s", job.id, e)

    def _compute_next_run(self, expression: str) -> float:
        parts = expression.strip().split()
        if len(parts) != 5:
            logger.warning("Invalid cron expression (need 5 fields): %r", expression)
            return time.time() + 3600

        try:
            minute_spec, hour_spec, dom_spec, month_spec, dow_spec = parts
            now = time.time()
            tz = _cron_tz()
            current = datetime.fromtimestamp(now, tz=tz)
            candidate = current.replace(second=0, microsecond=0) + timedelta(minutes=1)

            max_iterations = 525600
            iterations = 0
            while iterations < max_iterations:
                iterations += 1

                if not self._matches_field(month_spec, candidate.month, 1, 12):
                    candidate = candidate.replace(day=1, hour=0, minute=0) + timedelta(days=32)
                    candidate = candidate.replace(day=1, hour=0, minute=0)
                    continue

                dom_match = self._matches_field(dom_spec, candidate.day, 1, 31)
                dow_match = self._matches_field(dow_spec, candidate.isoweekday() % 7, 0, 6)
                if dom_spec != "*" and dow_spec != "*":
                    day_ok = dom_match or dow_match
                else:
                    day_ok = dom_match and dow_match

                if not day_ok:
                    candidate += timedelta(days=1)
                    candidate = candidate.replace(hour=0, minute=0)
                    continue
                if not self._matches_field(hour_spec, candidate.hour, 0, 23):
                    candidate += timedelta(hours=1)
                    candidate = candidate.replace(minute=0)
                    continue
                if not self._matches_field(minute_spec, candidate.minute, 0, 59):
                    candidate += timedelta(minutes=1)
                    continue
                return candidate.timestamp()

            logger.warning(
                "Cron expression %r: no match within %d iterations",
                expression,
                max_iterations,
            )
            return time.time() + 3600
        except Exception as e:
            logger.error("Cron parse error for %r: %s", expression, e)
            return time.time() + 3600

    @staticmethod
    def _matches_field(spec: str, value: int, min_val: int, max_val: int) -> bool:
        if spec == "*":
            return True
        try:
            for part in spec.split(","):
                if "/" in part:
                    range_part, step_str = part.split("/", 1)
                    step = int(step_str)
                    if range_part == "*":
                        start = min_val
                    else:
                        start = int(range_part)
                    if value >= start and (value - start) % step == 0:
                        return True
                elif "-" in part:
                    low, high = part.split("-", 1)
                    if int(low) <= value <= int(high):
                        return True
                else:
                    if int(part) == value:
                        return True
        except (ValueError, ZeroDivisionError):
            logger.warning("Invalid cron field spec: %r", spec)
            return False
        return False

    @property
    def count(self) -> int:
        return len(self._jobs)

    def close(self) -> None:
        self.stop()
        if self._conn:
            self._conn.close()
            self._conn = None

    async def aclose(self) -> None:
        self._running = False
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._task = None
        self.close()
        logger.info("CronManager async close complete")
