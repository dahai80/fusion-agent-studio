"""Sub-dispatcher: InfraDispatcher."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Callable

from ..daemon_server import MLX_PORT
from .agent import AgentDispatcher
from .base import SubDispatcher

logger = logging.getLogger(__name__)


class InfraDispatcher(SubDispatcher):
    # Audit P2/dim1: alert.acknowledge was a no-op that just returned
    # {acknowledged:True} without really marking anything. Now lazily holds the
    # set of acknowledged alert_ids; alert.list uses it to mark acknowledged.
    _acknowledged_alerts: set[str] = set()

    def get_handlers(self) -> dict[str, Callable]:
        return {
            "telemetry.configure": self._handle_telemetry_configure,
            "telemetry.get_trace": self._handle_telemetry_get_trace,
            "telemetry.export": self._handle_telemetry_export,
            "telemetry.list_spans": self._handle_telemetry_list_spans,
            "telemetry.metrics": self._handle_telemetry_metrics,
            "telemetry.session_slo": self._handle_telemetry_session_slo,
            "telemetry.session_slo_export": self._handle_telemetry_session_slo_export,
            "connector.list": self._handle_connector_list,
            "connector.create": self._handle_connector_create,
            "connector.get": self._handle_connector_get,
            "connector.update": self._handle_connector_update,
            "connector.delete": self._handle_connector_delete,
            "connector.connect": self._handle_connector_connect,
            "connector.disconnect": self._handle_connector_disconnect,
            "connector.test": self._handle_connector_test,
            "apikey.create": self._handle_apikey_create,
            "apikey.list": self._handle_apikey_list,
            "apikey.revoke": self._handle_apikey_revoke,
            "apikey.rotate": self._handle_apikey_rotate,
            "apikey.update": self._handle_apikey_update,
            "apikey.loopback_create": self._handle_apikey_loopback_create,
            "apikey.loopback_rotate": self._handle_apikey_loopback_rotate,
            "cron.register": self._handle_cron_register,
            "cron.unregister": self._handle_cron_unregister,
            "cron.list": self._handle_cron_list,
            "cron.list_executions": self._handle_cron_list_executions,
            "cron.trigger": self._handle_cron_trigger,
            "task.submit": self._handle_task_submit,
            "task.list": self._handle_task_list,
            "task.get": self._handle_task_get,
            "task.events": self._handle_task_events,
            "task.status": self._handle_task_status,
            "task.cancel": self._handle_task_cancel,
            "task.rerun": self._handle_task_rerun,
            "task.delete": self._handle_task_delete,
            "task.add_artifacts": self._handle_task_add_artifacts,
            "task.health": self._handle_task_health,
            "task.set_review_state": self._handle_task_set_review_state,
            "task.reject": self._handle_task_reject,
            "task.run_chain": self._handle_task_run_chain,
            "evidence.list": self._handle_evidence_list,
            "evidence.failure": self._handle_evidence_failure,
            "project.list": self._handle_project_list,
            "project.tasks": self._handle_project_tasks,
            "hooks.list": self._handle_hooks_list,
            "hooks.register": self._handle_hooks_register,
            "hooks.test": self._handle_hooks_test,
            "sdk.list_types": self._handle_sdk_list_types,
            "sdk.verify": self._handle_sdk_verify,
            "sdk.scaffold": self._handle_sdk_scaffold,
            "alert.list": self._handle_alert_list,
            "alert.acknowledge": self._handle_alert_acknowledge,
            "dashboard.overview": self._handle_dashboard_overview,
            "analytics.agent_usage": self._handle_analytics_agent_usage,
            "model.status": self._handle_model_status,
            "audit.list": self._handle_audit_list,
            "system.offline_status": self._handle_system_offline_status,
            "system.set_offline": self._handle_system_set_offline,
            "run_artifact.list": self._handle_run_artifact_list,
            "run_artifact.get": self._handle_run_artifact_get,
            "run_artifact.versions": self._handle_run_artifact_versions,
        }

    async def _handle_telemetry_configure(self, params: dict) -> dict:
        engine = self._daemon._get_telemetry_engine()
        engine.configure(params)
        logger.info("telemetry.configure: enabled=%s", params.get("enabled", True))
        return {"configured": True}

    async def _handle_telemetry_get_trace(self, params: dict) -> dict:
        engine = self._daemon._get_telemetry_engine()
        trace_id = params.get("trace_id", "")
        trace = engine.get_trace(trace_id)
        if not trace:
            raise ValueError(f"Trace not found: {trace_id}")
        return trace

    async def _handle_telemetry_export(self, params: dict) -> dict:
        engine = self._daemon._get_telemetry_engine()
        fmt = params.get("format", "json")
        push = bool(params.get("push", False))
        data = engine.export(fmt, push=push)
        logger.info("telemetry.export: format=%s push=%s size=%d", fmt, push, len(data))
        return {"format": fmt, "push": push, "data": data}

    async def _handle_telemetry_list_spans(self, params: dict) -> dict:
        engine = self._daemon._get_telemetry_engine()
        trace_id = params.get("trace_id")
        limit = params.get("limit", 100)
        spans = engine.list_spans(trace_id=trace_id, limit=limit)
        return {"spans": spans}

    async def _handle_telemetry_metrics(self, params: dict) -> dict:
        engine = self._daemon._get_telemetry_engine()
        # #486: refresh the approval-noise gauge from the live permission
        # engine so asks/100-calls is reproducible from telemetry.metrics.
        try:
            rt = self._daemon._get_runtime()
            engine.record_permission_noise(rt.permission_engine.stats())
        except Exception as e:
            logger.warning("permission noise gauge refresh failed: %s", e)
        return engine.metrics()

    async def _handle_telemetry_session_slo(self, params: dict) -> dict:
        # N11 #350: long-session SLO baselines (fusion-bench feed).
        engine = self._daemon._get_telemetry_engine()
        return engine.slo_summary()

    async def _handle_telemetry_session_slo_export(self, params: dict) -> dict:
        # #387: durable JSONL baseline for fusion-bench pull/ingest.
        engine = self._daemon._get_telemetry_engine()
        return engine.export_slo(params.get("path") or None)

    async def _handle_connector_list(self, params: dict) -> dict:
        mgr = self._daemon._get_connector_manager()
        return {"connectors": mgr.list_connectors()}

    async def _handle_connector_create(self, params: dict) -> dict:
        mgr = self._daemon._get_connector_manager()
        name = params.get("name", "")
        if not name:
            return {"status": "error", "message": "name parameter required"}
        return mgr.create(
            name,
            params.get("type", "api_key"),
            params.get("auth_config", {}),
            connector_id=params.get("connector_id", ""),
            sensitive_scopes=params.get("sensitive_scopes") or [],
        )

    async def _handle_connector_get(self, params: dict) -> dict:
        mgr = self._daemon._get_connector_manager()
        connector_id = params.get("connector_id", "")
        result = mgr.get(connector_id)
        if result is None:
            return {
                "status": "error",
                "message": f"Connector not found: {connector_id}",
            }
        return {"connector": result}

    async def _handle_connector_update(self, params: dict) -> dict:
        mgr = self._daemon._get_connector_manager()
        connector_id = params.get("connector_id", "")
        return mgr.update(connector_id, params.get("updates", {}))

    async def _handle_connector_delete(self, params: dict) -> dict:
        mgr = self._daemon._get_connector_manager()
        connector_id = params.get("connector_id", "")
        return mgr.delete(connector_id)

    async def _handle_connector_connect(self, params: dict) -> dict:
        mgr = self._daemon._get_connector_manager()
        connector_id = params.get("connector_id", "")
        # #539: sensitive-scope connectors require an approval reference
        return mgr.connect(connector_id, approval_ref=params.get("approval_ref", ""))

    async def _handle_connector_disconnect(self, params: dict) -> dict:
        mgr = self._daemon._get_connector_manager()
        connector_id = params.get("connector_id", "")
        return mgr.disconnect(connector_id)

    async def _handle_connector_test(self, params: dict) -> dict:
        mgr = self._daemon._get_connector_manager()
        connector_id = params.get("connector_id", "")
        return mgr.test(connector_id)

    # ── Dashboard handler ──

    async def _handle_apikey_create(self, params: dict) -> dict:
        mgr = self._daemon._get_apikey_manager()
        name = params.get("name", "")
        if not name:
            return {"status": "error", "message": "name parameter required"}
        return mgr.create(
            name=name,
            permissions=params.get("permissions"),
            allowed_agent_ids=params.get("allowed_agent_ids"),
            ip_whitelist=params.get("ip_whitelist"),
            expires_at=params.get("expires_at"),
        )

    async def _handle_apikey_list(self, params: dict) -> dict:
        mgr = self._daemon._get_apikey_manager()
        return {"keys": mgr.list_keys()}

    async def _handle_apikey_revoke(self, params: dict) -> dict:
        mgr = self._daemon._get_apikey_manager()
        key_id = params.get("key_id", "")
        return mgr.revoke(key_id)

    async def _handle_apikey_rotate(self, params: dict) -> dict:
        mgr = self._daemon._get_apikey_manager()
        key_id = params.get("key_id", "")
        return mgr.rotate(key_id)

    async def _handle_apikey_update(self, params: dict) -> dict:
        mgr = self._daemon._get_apikey_manager()
        key_id = params.get("key_id", "")
        return mgr.update(key_id, params.get("updates", {}))

    # ── #579: loopback credential recovery (UDS-only, peer-uid verified) ──

    def _loopback_guard(self) -> dict | None:
        from ..loopback import is_loopback_trusted

        if is_loopback_trusted():
            return None
        logger.warning(
            "#579 loopback issuance rejected: method only callable over the "
            "peer-uid-verified UDS control plane, current transport is not trusted"
        )
        return {
            "status": "error",
            "message": "loopback issuance requires the trusted UDS control plane "
            "(unix socket /tmp/fusion-studio.sock, same-uid peer verified)",
        }

    def _loopback_audit(self, action: str, key_id: str, ok: bool) -> None:
        try:
            self._daemon._get_audit_logger().log_action(
                actor_id="loopback-cli",
                action=action,
                resource_type="api_key",
                resource_id=key_id,
                result="success" if ok else "failed",
            )
        except Exception as e:
            logger.error("#579 loopback audit write failed for %s: %s", action, e)

    async def _handle_apikey_loopback_create(self, params: dict) -> dict:
        blocked = self._loopback_guard()
        if blocked:
            return blocked
        name = params.get("name", "")
        if not name:
            return {"status": "error", "message": "name parameter required"}
        mgr = self._daemon._get_apikey_manager()
        result = mgr.create(
            name=name,
            permissions=params.get("permissions"),
            allowed_agent_ids=params.get("allowed_agent_ids"),
            ip_whitelist=params.get("ip_whitelist"),
            expires_at=params.get("expires_at"),
        )
        ok = bool(result.get("key_secret"))
        self._loopback_audit("apikey.create", str(result.get("key_id", "")), ok)
        logger.info("#579 loopback key issued: key_id=%s name=%s", result.get("key_id"), name)
        return result

    async def _handle_apikey_loopback_rotate(self, params: dict) -> dict:
        blocked = self._loopback_guard()
        if blocked:
            return blocked
        key_id = params.get("key_id", "")
        if not key_id:
            return {"status": "error", "message": "key_id parameter required"}
        mgr = self._daemon._get_apikey_manager()
        result = mgr.rotate(key_id)
        ok = bool(result.get("key_secret"))
        self._loopback_audit("apikey.rotate", key_id, ok)
        logger.info("#579 loopback key rotated: key_id=%s", key_id)
        return result

    # ── Analytics handler ──

    async def _handle_cron_register(self, params: dict) -> dict:
        from ..triggers import CronJob

        cm = self._daemon._get_cron_manager()
        job_id = params.get("id", f"cron_{int(time.time())}")
        job = CronJob(
            id=job_id,
            name=params.get("name", ""),
            expression=params.get("expression", "* * * * *"),
            graph_id=params.get("graph_id", ""),
            enabled=params.get("enabled", True),
            input_data=params.get("input_data", ""),
            max_retries=params.get("max_retries", 0),
            # #477: loop modes — continuous / interval / event_driven.
            loop_mode=str(params.get("loop_mode", "cron") or "cron"),
            interval_seconds=int(params.get("interval_seconds", 60) or 0),
            max_iterations=int(params.get("max_iterations", 0) or 0),
            token_budget=int(params.get("token_budget", 0) or 0),
            permission_mode=str(params.get("permission_mode", "") or ""),
        )
        await cm.aregister(job)
        return {"status": "ok", "job": job.to_dict()}

    async def _handle_cron_unregister(self, params: dict) -> dict:
        job_id = params.get("id", "")
        if not job_id:
            return {"status": "error", "message": "id parameter required"}
        cm = self._daemon._get_cron_manager()
        await cm.aunregister(job_id)
        return {"status": "ok", "unregistered": job_id}

    async def _handle_cron_list(self, params: dict) -> dict:
        cm = self._daemon._get_cron_manager()
        return {"jobs": cm.list()}

    async def _handle_cron_list_executions(self, params: dict) -> dict:
        cm = self._daemon._get_cron_manager()
        job_id = params.get("job_id", "")
        limit = params.get("limit", 20)
        return {"executions": await cm.alist_executions(job_id=job_id, limit=limit)}

    async def _handle_cron_trigger(self, params: dict) -> dict:
        # #477: arm an event_driven loop job for one run on the next tick.
        job_id = params.get("id", "")
        if not job_id:
            return {"status": "error", "message": "id parameter required"}
        cm = self._daemon._get_cron_manager()
        if not cm.trigger_event(job_id):
            return {
                "status": "error",
                "message": "job not found, disabled, or not event_driven",
            }
        return {"status": "ok", "triggered": job_id}

    # ── Task handlers (#141 priority 1: task.* persistence) ──

    async def _handle_task_submit(self, params: dict) -> dict:
        # Submit a generic Task. trigger=immediate/cron/run_at; cron also
        # registers the linked cron job.
        from ..task_store import TRIGGER_CRON, Task

        store = self._daemon._get_task_store()
        trigger = params.get("trigger", "immediate")
        task = Task(
            task_id=params.get("task_id", ""),
            title=params.get("title", ""),
            description=params.get("description", ""),
            agent_id=params.get("agent_id", ""),
            graph_id=params.get("graph_id", ""),
            trigger=trigger,
            cron_expression=params.get("cron_expression", ""),
            run_at=float(params.get("run_at", 0) or 0),
            input=params.get("input", ""),
            status=params.get("status", "pending"),
            priority=int(params.get("priority", 0) or 0),
            project_id=params.get("project_id", ""),
            max_retries=int(params.get("max_retries", 0) or 0),
            idempotency_key=params.get("idempotency_key", ""),
            team=params.get("team", "default"),
            depends_on=params.get("depends_on", []) or [],
            sandbox=str(params.get("sandbox", "local") or "local"),
            dep_gate=str(params.get("dep_gate", "completed") or "completed"),
            owner_agent=str(params.get("owner_agent", "") or ""),
        )
        task = store.submit(task)
        # #238: idempotent dedup hit -> write back deduped=True so the caller
        # knows this is the old task, not a new one.
        deduped = getattr(store, "last_submit_deduped", False)
        # cron trigger: register the cron job, write back cron_job_id linkage.
        # #238: dedup hits (old task) skip cron re-registration to avoid dup jobs.
        if trigger == TRIGGER_CRON and task.cron_expression and task.graph_id and not deduped:
            try:
                from ..triggers import CronJob

                cm = self._daemon._get_cron_manager()
                job = CronJob(
                    id=f"{task.task_id}_cron",
                    name=task.title or task.task_id,
                    expression=task.cron_expression,
                    graph_id=task.graph_id,
                    input_data=task.input,
                    max_retries=task.max_retries,
                )
                await cm.aregister(job)
                task.cron_job_id = job.id
                task.updated_at = time.time()
                store.submit(task)
                logger.info("task %s linked cron job %s", task.task_id, job.id)
            except Exception as exc:
                logger.warning("task %s cron register failed: %s", task.task_id, exc)
        # run_at trigger (#141 priority-3): one-shot timer, registers a one-shot
        # cron job and writes back cron_job_id.
        elif trigger == "run_at" and task.run_at > 0 and task.graph_id and not deduped:
            try:
                cm = self._daemon._get_cron_manager()
                job = await cm.aregister_once(
                    run_at=task.run_at,
                    graph_id=task.graph_id,
                    input_data=task.input,
                    job_id=f"{task.task_id}_once",
                    name=task.title or task.task_id,
                )
                task.cron_job_id = job.id
                task.updated_at = time.time()
                store.submit(task)
                logger.info(
                    "task %s linked one-shot job %s run_at=%.0f", task.task_id, job.id, task.run_at
                )
            except Exception as exc:
                logger.warning("task %s run_at register failed: %s", task.task_id, exc)
        # #238: pass the deduped flag through to the task dict to tell new
        # submits from idempotent hits.
        task_dict = task.to_dict()
        task_dict["deduped"] = deduped
        # #319: broadcast task.created on manual submit (cron path already does).
        # Skip deduped hits — idempotent re-submit is not a new task creation.
        if not deduped:
            try:
                await self._daemon._broadcast_event(
                    "task.created",
                    {
                        "task_id": task.task_id,
                        "graph_id": task.graph_id,
                        "trigger": task.trigger,
                        "team": task.team,
                    },
                    team=task.team,
                )
            except Exception as exc:
                logger.warning("task.created broadcast failed: %s", exc)
        return {"status": "ok", "task": task_dict}

    async def _handle_task_list(self, params: dict) -> dict:
        store = self._daemon._get_task_store()
        tasks = store.list(
            status=params.get("status", ""),
            agent_id=params.get("agent_id", ""),
            project_id=params.get("project_id", ""),
            limit=int(params.get("limit", 100) or 100),
            team=params.get("team", ""),
        )
        return {"tasks": tasks, "total": len(tasks)}

    async def _handle_task_get(self, params: dict) -> dict:
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        task = store.get(task_id)
        if not task:
            return {"status": "error", "message": f"Task not found: {task_id}"}
        return {"task": task.to_dict()}

    async def _handle_task_events(self, params: dict) -> dict:
        # #406: run event waterfall data — per-node spans aggregated from the
        # per-run structural event log written during graph.execute_async.
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        task = store.get(task_id)
        if not task:
            return {"status": "error", "message": f"Task not found: {task_id}"}
        execution_id = str((task.last_result or {}).get("execution_id") or "")
        team = str(getattr(task, "team", "") or "default")
        if not execution_id:
            return {
                "status": "ok",
                "task_id": task_id,
                "execution_id": "",
                "spans": {
                    "nodes": [],
                    "run_status": str(task.status),
                    "stop_reason": "",
                    "run_start": 0,
                    "run_end": 0,
                },
            }
        spans = self._daemon._aggregate_run_spans(self._daemon._read_run_spans(execution_id, team))
        spans["execution_id"] = execution_id
        logger.info(
            "task.events task=%s execution=%s nodes=%d",
            task_id,
            execution_id,
            len(spans.get("nodes", [])),
        )
        return {"status": "ok", "task_id": task_id, **spans}

    async def _handle_task_status(self, params: dict) -> dict:
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        status = params.get("status", "")
        ok = store.update_status(
            task_id,
            status,
            last_result=params.get("last_result"),
            last_error=params.get("last_error", ""),
        )
        if not ok:
            return {
                "status": "error",
                "message": f"Task not found or invalid status: {task_id}/{status}",
            }
        task = store.get(task_id)
        return {"status": "ok", "task": task.to_dict() if task else None}

    async def _handle_task_health(self, params: dict) -> dict:
        # #239: queue depth aggregation for fusion-event backpressure (D-10).
        # pending_tasks = triggered but not picked up by a worker; running_tasks = executing.
        from ..task_store import (
            TASK_STATUS_PENDING,
            TASK_STATUS_RUNNING,
            _task_max_concurrency,
        )

        store = self._daemon._get_task_store()
        pending = store.count_by_status(TASK_STATUS_PENDING)
        running = store.count_by_status(TASK_STATUS_RUNNING)
        total = store.total_count()
        max_concurrency = _task_max_concurrency()
        logger.info(
            "task.health: pending=%d running=%d total=%d max_concurrency=%d",
            pending,
            running,
            total,
            max_concurrency,
        )
        return {
            "ok": True,
            "pending_tasks": pending,
            "running_tasks": running,
            "total_tasks": total,
            "max_concurrency": max_concurrency,
        }

    async def _handle_task_set_review_state(self, params: dict) -> dict:
        # #317: expose TaskStore.set_review_state as RPC for GUI ReviewQueue.
        # #319: broadcast review.requested when transitioning to "review".
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        review_state = params.get("review_state", "")
        if not task_id:
            return {"status": "error", "message": "task_id is required"}
        ok = store.set_review_state(task_id, review_state)
        if not ok:
            return {
                "status": "error",
                "message": f"Task not found or invalid review_state: {task_id}/{review_state}",
            }
        task = store.get(task_id)
        updated_at = task.updated_at if task else 0.0
        team = task.team if task else "default"
        # #319: review.requested fires only on transition into "review".
        if review_state == "review":
            try:
                await self._daemon._broadcast_event(
                    "review.requested",
                    {"task_id": task_id, "team": team},
                    team=team,
                )
            except Exception as exc:
                logger.warning("review.requested broadcast failed: %s", exc)
        logger.info("task %s review_state=%s (team=%s)", task_id, review_state, team)
        return {
            "task_id": task_id,
            "review_state": review_state,
            "updated_at": updated_at,
        }

    async def _handle_task_reject(self, params: dict) -> dict:
        # #810 request #2: reject path — task.reject marks the task needs_fix
        # and re-opens the previous (or a named) task with the reason attached.
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        if not task_id:
            return {"status": "error", "message": "task_id is required"}
        reason = str(params.get("reason", "") or "")
        reopen_task_id = str(params.get("reopen_task_id", "") or "")
        result = store.reject_task(task_id, reason=reason, reopen_task_id=reopen_task_id)
        if result.get("status") == "error":
            return result
        team = ""
        task = store.get(task_id)
        if task:
            team = task.team
        try:
            await self._daemon._broadcast_event(
                "task.reopened",
                {
                    "task_id": task_id,
                    "reopened_task_id": result.get("reopened_task_id", ""),
                    "reopened": result.get("reopened", False),
                    "team": team or "default",
                },
                team=team or "default",
            )
        except Exception as exc:
            logger.warning("task.reopened broadcast failed: %s", exc)
        logger.info(
            "task.reject: task_id=%s reopened=%s reason=%d chars",
            task_id,
            result.get("reopened_task_id", ""),
            len(reason),
        )
        return result

    async def _handle_task_run_chain(self, params: dict) -> dict:
        # M3-2 issue#324: orchestrator-driven task chain. Creates N dependent
        # tasks, executes sequentially (dep order), merges upstream artifacts,
        # step-level retry. Returns chain_id immediately; execution in background.
        chain_id = f"chain_{uuid.uuid4().hex[:12]}"
        team = params.get("team", "default")
        steps = params.get("steps", [])
        if not isinstance(steps, list) or not steps:
            logger.warning("task.run_chain: empty/invalid steps, skip")
            return {"chain_id": "", "status": "rejected", "reason": "empty steps"}
        bg_task = asyncio.create_task(self._daemon._run_chain_async(chain_id, steps, team, params))
        self._daemon._active_chains[chain_id] = bg_task
        logger.info("task.run_chain %s started: %d steps team=%s", chain_id, len(steps), team)
        return {"chain_id": chain_id, "steps": len(steps), "status": "started", "team": team}

    async def _handle_evidence_list(self, params: dict) -> dict:
        # #316: list tasks carrying evidence (evidence_ref non-empty).
        # Derives from task store — evidence JSONL path is in evidence_ref.
        store = self._daemon._get_task_store()
        team = params.get("team", "")
        limit = int(params.get("limit", 100) or 100)
        tasks = store.list(team=team, limit=limit if limit > 0 else 0)
        evidence = [
            {
                "task_id": t["task_id"],
                "team": t.get("team", "default"),
                "evidence_ref": t.get("evidence_ref", ""),
                "status": t.get("status", ""),
                "review_state": t.get("review_state", "none"),
                "updated_at": t.get("updated_at", 0.0),
            }
            for t in tasks
            if t.get("evidence_ref")
        ]
        return {"evidence": evidence, "total": len(evidence)}

    async def _handle_evidence_failure(self, params: dict) -> dict:
        # #316: failed/terminal executions = evidence with status in (failed, canceled).
        from ..task_store import TASK_STATUS_CANCELED, TASK_STATUS_FAILED

        store = self._daemon._get_task_store()
        team = params.get("team", "")
        limit = int(params.get("limit", 50) or 50)
        tasks = store.list(team=team, limit=limit if limit > 0 else 0)
        terminal = {TASK_STATUS_FAILED, TASK_STATUS_CANCELED}
        evidence = [
            {
                "task_id": t["task_id"],
                "team": t.get("team", "default"),
                "evidence_ref": t.get("evidence_ref", ""),
                "status": t.get("status", ""),
                "review_state": t.get("review_state", "none"),
                "updated_at": t.get("updated_at", 0.0),
            }
            for t in tasks
            if t.get("evidence_ref") and t.get("status") in terminal
        ]
        return {"evidence": evidence, "total": len(evidence)}

    async def _handle_task_cancel(self, params: dict) -> dict:
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        cancellation = None
        execution_id = self._daemon._active_execution_id("", task_id)
        if execution_id:
            cancellation = await self._daemon._cancel_task_execution(
                task_id,
                execution_id=execution_id,
                attempt_id=str(params.get("attempt_id", "") or ""),
                fencing_token=params.get("fencing_token"),
                reason=str(params.get("reason", "") or ""),
            )
            if cancellation["status"] == "stale":
                return {"status": "error", "message": "stale task cancellation", "cancellation": cancellation}
            if cancellation["status"] == "cancel_timeout":
                return {
                    "status": "cancel_timeout",
                    "message": "task cancellation is awaiting resource cleanup",
                    "cancellation": cancellation,
                    "task": store.get(task_id).to_dict() if store.get(task_id) else None,
                }
            if cancellation["status"] in (
                "completed",
                "failed",
                "outcome_unknown",
                "not_found",
                "invalid",
            ):
                return {
                    "status": "error",
                    "message": f"task cannot transition to canceled: {task_id} outcome={cancellation['status']}",
                    "cancellation": cancellation,
                    "task": store.get(task_id).to_dict() if store.get(task_id) else None,
                }
        ok = store.cancel(task_id)
        if not ok and cancellation is None:
            return {"status": "error", "message": f"Task not cancelable: {task_id}"}
        task = store.get(task_id)
        # Unregister the linked cron job too.
        if task and task.cron_job_id:
            try:
                cm = self._daemon._get_cron_manager()
                await cm.aunregister(task.cron_job_id)
                logger.info("task %s canceled, unregistered cron job %s", task_id, task.cron_job_id)
            except Exception as exc:
                logger.warning("task %s cron unregister failed: %s", task_id, exc)
        result = {"status": "ok", "task": task.to_dict() if task else None}
        if cancellation is not None:
            result["cancellation"] = cancellation
        return result

    async def _handle_task_rerun(self, params: dict) -> dict:
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        task = store.rerun(task_id)
        if not task:
            return {"status": "error", "message": f"Task not found: {task_id}"}
        return {"status": "ok", "task": task.to_dict()}

    async def _handle_task_delete(self, params: dict) -> dict:
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        task = store.get(task_id)
        # Unregister the linked cron job too.
        if task and task.cron_job_id:
            try:
                cm = self._daemon._get_cron_manager()
                await cm.aunregister(task.cron_job_id)
                logger.info("task %s deleted, unregistered cron job %s", task_id, task.cron_job_id)
            except Exception as exc:
                logger.warning("task %s cron unregister failed: %s", task_id, exc)
        ok = store.delete(task_id)
        if not ok:
            return {"status": "error", "message": f"Task not found: {task_id}"}
        logger.info("task %s deleted", task_id)
        return {"status": "ok", "deleted": True}

    async def _handle_task_add_artifacts(self, params: dict) -> dict:
        store = self._daemon._get_task_store()
        task_id = params.get("task_id", "")
        artifact_ids = params.get("artifact_ids", []) or []
        if not isinstance(artifact_ids, list):
            return {"status": "error", "message": "artifact_ids must be a list"}
        ok = store.add_artifacts(task_id, [str(a) for a in artifact_ids])
        if not ok:
            return {"status": "error", "message": f"Task not found: {task_id}"}
        task = store.get(task_id)
        logger.info(
            "task %s add_artifacts %d -> %s",
            task_id,
            len(artifact_ids),
            task.artifact_ids if task else [],
        )
        return {"status": "ok", "added": True, "artifact_ids": task.artifact_ids if task else []}

    # ── Project handlers (#141 priority 2: multi-task aggregation containers / boards) ──

    async def _handle_project_list(self, params: dict) -> dict:
        # Aggregate all project_ids with their task counts/status distribution;
        # a project is just the task.project_id label grouping.
        store = self._daemon._get_task_store()
        projects = store.projects()
        logger.info("project.list -> %d projects", len(projects))
        return {"projects": projects, "total": len(projects)}

    async def _handle_project_tasks(self, params: dict) -> dict:
        # Task list under one project (optional status filter) for the frontend
        # TaskBoardView board rendering.
        store = self._daemon._get_task_store()
        project_id = params.get("project_id", "")
        if not project_id:
            return {"status": "error", "message": "project_id required"}
        tasks = store.list(
            project_id=project_id,
            status=params.get("status", ""),
            limit=int(params.get("limit", 500) or 500),
        )
        logger.info("project.tasks %s -> %d tasks", project_id, len(tasks))
        return {"project_id": project_id, "tasks": tasks, "total": len(tasks)}

    # ── Dynamic tool handlers ──

    _SAFE_TOOL_NAME_RE = __import__("re").compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")

    async def _handle_hooks_list(self, params: dict) -> dict:
        engine = self._daemon._get_hooks()
        return {"hooks": engine.list_hooks()}

    async def _handle_hooks_register(self, params: dict) -> dict:
        from ..hooks import HookConfig

        engine = self._daemon._get_hooks()
        hook = HookConfig.from_dict(params)
        engine.register(hook)
        logger.info("hooks.register event=%s matcher=%s", hook.event, hook.matcher)
        return {"ok": True, "hook": hook.to_dict()}

    async def _handle_hooks_test(self, params: dict) -> dict:
        engine = self._daemon._get_hooks()
        event = params.get("event", "")
        payload = params.get("payload", {})
        result = await engine.fire(event, payload, tool_name=params.get("tool_name", ""))
        return {"result": self._daemon._serialize(result)}

    async def _handle_sdk_list_types(self, params: dict) -> dict:
        from ..sdk import list_available_types

        types = list_available_types()
        return {"types": types}

    async def _handle_sdk_verify(self, params: dict) -> dict:
        from ..sdk import verify_agent

        agent_def = params.get("agent", {})
        result = verify_agent(agent_def)
        return result

    async def _handle_sdk_scaffold(self, params: dict) -> dict:
        from ..sdk import scaffold_agent

        result = scaffold_agent(
            name=params.get("name", "my_agent"),
            template=params.get("template", "basic"),
            output_dir=params.get("output_dir", ""),
        )
        return result

    async def _handle_alert_list(self, params: dict) -> dict:
        alerts = []
        # Audit P2/dim1: mark acknowledged status from _acknowledged_alerts.
        ack = self._acknowledged_alerts
        try:
            budget_data = await self._daemon._handle_budget_status({})
            max_tokens = budget_data.get("max_tokens", 0)
            spent_tokens = budget_data.get("spent_tokens", 0)
            warn_pct = round(spent_tokens * 100 / max_tokens, 1) if max_tokens > 0 else 0
            if warn_pct > 80:
                alerts.append(
                    {
                        "id": "budget-warning",
                        "level": "warning",
                        "message": f"Token budget usage at {warn_pct:g}%",
                        "type": "budget",
                        "acknowledged": "budget-warning" in ack,
                    }
                )
            if warn_pct > 95:
                alerts.append(
                    {
                        "id": "budget-critical",
                        "level": "critical",
                        "message": f"Token budget nearly exhausted ({warn_pct:g}%)",
                        "type": "budget",
                        "acknowledged": "budget-critical" in ack,
                    }
                )
        except Exception as exc:
            logger.warning("alert.list budget query failed: %s", exc)
        try:
            sessions = self._daemon.store.list_sessions()
            _now = time.time()
            for s in sessions[-20:]:
                if isinstance(s, dict) and s.get("status") == "error":
                    aid = f"session-error-{s.get('session_id', '')}"
                    alerts.append(
                        {
                            "id": aid,
                            "level": "error",
                            "message": f"Session error: {s.get('error', 'unknown')}",
                            "type": "session",
                            "acknowledged": aid in ack,
                        }
                    )
        except Exception as exc:
            logger.warning("alert.list session query failed: %s", exc)
        return {"alerts": alerts}

    async def _handle_alert_acknowledge(self, params: dict) -> dict:
        alert_id = params.get("alert_id", "")
        # Audit P2/dim1: actually persist the acknowledged state (was a no-op);
        # alert.list uses it to mark acknowledged.
        if alert_id:
            self._acknowledged_alerts.add(alert_id)
        logger.info(
            "alert.acknowledge: id=%s total_ack=%d", alert_id, len(self._acknowledged_alerts)
        )
        return {"acknowledged": True, "alert_id": alert_id}

    # ── Marketplace handlers ──

    async def _handle_dashboard_overview(self, params: dict) -> dict:
        self._daemon._load_agents_index()
        # #419: the raw index carries historical/test duplicates (258 rows /
        # 15 unique names), which made Total agents 258 / Active 257 while
        # agent.list showed 15. Count the same name-deduped view agent.list
        # renders (best entry per name by recency, identical tie-break).
        best: dict[str, dict] = {}
        for aid, meta in self._daemon._agents.items():
            name = str(meta.get("name", ""))
            current = best.get(name)
            if current is None or AgentDispatcher._agent_recency(
                meta
            ) > AgentDispatcher._agent_recency(current):
                meta = dict(meta)
                meta["id"] = aid
                best[name] = meta
        agents_view = list(best.values())
        total_agents = len(agents_view)
        published_agents = sum(1 for m in agents_view if m.get("status") == "published")
        active_agents = sum(1 for m in agents_view if m.get("status") in ("draft", "published"))

        today_requests = 0
        total_tokens = 0
        error_count = 0
        day_ago = time.time() - 86400
        try:
            sessions = self._daemon.store.list_sessions()
            for s in sessions:
                ts = s.get("timestamp", 0) if isinstance(s, dict) else 0
                if ts > day_ago:
                    today_requests += 1
                if isinstance(s, dict) and s.get("status") == "error":
                    error_count += 1
        except Exception as exc:
            logger.warning("dashboard.overview session query failed: %s", exc)

        # #419: sessions undercount (legacy path, mostly empty) — runs live in
        # TaskStore. Each task touched in the last 24h is a request; its token
        # consumption comes from the run-span aggregate so the tiles match
        # what the waterfall shows for the same run.
        try:
            store = self._daemon._get_task_store()
            for t in store.list(limit=500):
                updated = float(t.get("updated_at") or t.get("created_at") or 0)
                if updated <= day_ago:
                    continue
                today_requests += 1
                if t.get("status") == "failed":
                    error_count += 1
                last = t.get("last_result") or {}
                exec_id = last.get("execution_id") if isinstance(last, dict) else ""
                if not exec_id:
                    continue
                team = str(t.get("team") or "default")
                spans = self._daemon._read_run_spans(exec_id, team)
                if not spans:
                    continue
                agg = self._daemon._aggregate_run_spans(spans)
                total_tokens += sum(n.get("tokens", 0) for n in agg.get("nodes", []))
        except Exception as exc:
            logger.warning("dashboard.overview task query failed: %s", exc)

        alerts = []
        try:
            budget_data = await self._daemon._handle_budget_status({})
            max_tokens = budget_data.get("max_tokens", 0)
            spent_tokens = budget_data.get("spent_tokens", 0)
            warn_pct = round(spent_tokens * 100 / max_tokens, 1) if max_tokens > 0 else 0
            if warn_pct > 80:
                alerts.append(
                    {
                        "level": "warning",
                        "message": f"Token budget usage at {warn_pct:g}%",
                        "type": "budget",
                    }
                )
        except Exception as exc:
            logger.warning("dashboard.overview budget query failed: %s", exc)

        recent_agents = []
        sorted_agents = sorted(
            agents_view,
            key=lambda m: str(m.get("created_at", "")),
            reverse=True,
        )[:5]
        for meta in sorted_agents:
            recent_agents.append(
                {
                    "id": meta.get("id", ""),
                    "name": meta.get("name", ""),
                    "status": meta.get("status", "draft"),
                }
            )

        logger.info(
            "dashboard.overview: agents=%d requests=%d tokens=%d errors=%d",
            total_agents,
            today_requests,
            total_tokens,
            error_count,
        )
        return {
            "total_agents": total_agents,
            "published_agents": published_agents,
            "active_agents": active_agents,
            "today_requests": today_requests,
            "total_tokens": total_tokens,
            "error_count": error_count,
            "alerts": alerts,
            "recent_agents": recent_agents,
        }

    # ── API Key handlers ──

    async def _handle_analytics_agent_usage(self, params: dict) -> dict:
        # #417: per-agent usage must reflect real runs — TaskStore tasks are
        # the source of truth (the legacy MetricsEngine sessions path stayed
        # empty in production). Tokens come from each task's run-span
        # aggregate, identical to the dashboard.overview tiles.
        agent_id = params.get("agent_id")
        time_range = params.get("time_range", "day")
        now = time.time()
        range_seconds = {"day": 86400, "week": 604800, "month": 2592000}.get(time_range, 86400)
        cutoff = now - range_seconds

        buckets: dict[str, dict] = {}
        try:
            self._daemon._load_agents_index()
            # Tasks created via the GUI often carry only graph_id — attribute
            # them through the graph's bound agent_id (graph data field).
            graph_owner: dict[str, str] = {}
            try:
                for g in self._daemon.store.list_graphs():
                    gid = str(g.get("id") or "")
                    owner = str(g.get("agent_id") or "")
                    if gid and owner:
                        graph_owner[gid] = owner
            except Exception as exc:
                logger.warning("analytics.agent_usage graph map failed: %s", exc)
            store = self._daemon._get_task_store()
            for t in store.list(limit=500):
                updated = float(t.get("updated_at") or t.get("created_at") or 0)
                if updated < cutoff:
                    continue
                aid = str(t.get("agent_id") or "")
                if not aid:
                    aid = graph_owner.get(str(t.get("graph_id") or ""), "unknown")
                if agent_id and aid != agent_id:
                    continue
                bucket = buckets.setdefault(
                    aid,
                    {
                        "agent_id": aid,
                        "requests": 0,
                        "runs": 0,
                        "tokens": 0,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "errors": 0,
                        "last_run": 0,
                    },
                )
                bucket["requests"] += 1
                bucket["runs"] += 1
                bucket["last_run"] = max(bucket["last_run"], updated)
                if t.get("status") == "failed":
                    bucket["errors"] += 1
                last = t.get("last_result") or {}
                exec_id = last.get("execution_id") if isinstance(last, dict) else ""
                if not exec_id:
                    continue
                team = str(t.get("team") or "default")
                spans = self._daemon._read_run_spans(exec_id, team)
                if not spans:
                    continue
                agg = self._daemon._aggregate_run_spans(spans)
                tokens = sum(n.get("tokens", 0) for n in agg.get("nodes", []))
                bucket["tokens"] += tokens
                bucket["output_tokens"] += tokens
        except Exception as exc:
            logger.warning("analytics.agent_usage task query failed: %s", exc)

        for bucket in buckets.values():
            meta = self._daemon._agents.get(bucket["agent_id"]) or {}
            bucket["agent_name"] = meta.get("name", "")
        agents_usage = sorted(buckets.values(), key=lambda b: -b["runs"])

        logger.info("analytics.agent_usage: range=%s agents=%d", time_range, len(agents_usage))
        return {"agents": agents_usage, "time_range": time_range}

    # ── Style handlers ──

    async def _handle_model_status(self, params: dict) -> dict:
        running = self._daemon._mlx_process is not None and self._daemon._mlx_process.poll() is None
        connected = False
        models = []
        loaded = []
        url = f"http://localhost:{MLX_PORT}"
        if running:
            connected = await self._daemon._check_mlx_health()
            models = await self._daemon._list_mlx_models()
            loaded = [m for m in models if m.get("loaded", False)]
        return {
            "connected": connected,
            "models": models,
            "loaded": loaded,
            "url": url,
        }

    async def _handle_audit_list(self, params: dict) -> dict:
        tool = params.get("tool", "")
        target_type = params.get("target_type", "")
        since = params.get("since", "")
        limit = params.get("limit", 50)
        logger_instance = self._daemon._get_audit_logger()
        kwargs = {"limit": limit}
        if tool:
            kwargs["tool"] = tool
        if target_type:
            kwargs["target_type"] = target_type
        if since:
            kwargs["since"] = since
        result = logger_instance.query_logs(**kwargs)
        if isinstance(result, dict):
            return result
        entries = [e.to_dict() if hasattr(e, "to_dict") else e for e in (result or [])]
        return {"data": entries, "total": len(entries)}

    async def _handle_system_offline_status(self, params: dict) -> dict:
        import os

        env_offline = os.environ.get("FUSION_CODE_OFFLINE", "").lower() in (
            "1",
            "true",
            "yes",
        )
        offline = self._daemon._offline_mode or env_offline
        reason = None
        if env_offline:
            reason = "FUSION_CODE_OFFLINE environment variable set"
        elif self._daemon._offline_mode:
            reason = "Manually enabled via system.set_offline"
        return {"offline": offline, "reason": reason}

    async def _handle_system_set_offline(self, params: dict) -> dict:
        enabled = params.get("enabled", False)
        self._daemon._offline_mode = bool(enabled)
        logger.info("system.set_offline: offline=%s", self._daemon._offline_mode)
        return {"offline": self._daemon._offline_mode}

    async def _handle_run_artifact_list(self, params: dict) -> dict:
        from ..run_artifacts import get_run_artifact_store

        limit = int(params.get("limit", 50) or 50)
        name = str(params.get("name", "") or "")
        store = get_run_artifact_store()
        records = store.list(limit=0)
        if name:
            records = [r for r in records if r.get("name") == name]
        total = len(records)
        records = records[:limit]
        # List view: drop full conversation/graph bodies to keep payload small.
        summaries = []
        for rec in records:
            summaries.append(
                {
                    "artifact_id": rec.get("artifact_id", ""),
                    "name": rec.get("name", ""),
                    "run_id": rec.get("run_id", ""),
                    "version": rec.get("version", 0),
                    "created_at": rec.get("created_at", 0),
                    "message_count": (rec.get("conversation") or {}).get("count", 0),
                    "graph_nodes": len((rec.get("graph") or {}).get("nodes") or {}),
                    "graph_edges": len((rec.get("graph") or {}).get("edges") or []),
                    "metadata": rec.get("metadata", {}),
                }
            )
        logger.info("run_artifact.list name=%s total=%d returned=%d", name, total, len(summaries))
        return {"artifacts": summaries, "total": total}

    async def _handle_run_artifact_get(self, params: dict) -> dict:
        from ..run_artifacts import get_run_artifact_store

        artifact_id = str(params.get("artifact_id", "") or "")
        if not artifact_id:
            raise ValueError("artifact_id required")
        record = get_run_artifact_store().get(artifact_id)
        if record is None:
            raise ValueError(f"artifact not found: {artifact_id}")
        return record

    async def _handle_run_artifact_versions(self, params: dict) -> dict:
        from ..run_artifacts import get_run_artifact_store

        name = str(params.get("name", "") or "")
        if not name:
            raise ValueError("name required")
        records = get_run_artifact_store().versions(name)
        summaries = [
            {
                "artifact_id": r.get("artifact_id", ""),
                "name": r.get("name", ""),
                "version": r.get("version", 0),
                "run_id": r.get("run_id", ""),
                "created_at": r.get("created_at", 0),
            }
            for r in records
        ]
        return {"name": name, "versions": summaries, "total": len(summaries)}
