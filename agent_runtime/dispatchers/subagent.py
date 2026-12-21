"""Sub-dispatcher: SubAgentDispatcher (PRD N4, issue #341, #421-#424, #434)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Callable

from .base import SubDispatcher

logger = logging.getLogger(__name__)


class SubAgentDispatcher(SubDispatcher):
    def get_handlers(self) -> dict[str, Callable]:
        return {
            "subagent.run": self._handle_subagent_run,
            "subagent.run_task": self._handle_subagent_run_task,
            "subagent.register": self._handle_subagent_register,
            "subagent.list": self._handle_subagent_list,
            "subagent.spawn": self._handle_subagent_spawn,
            "subagent.wait": self._handle_subagent_wait,
            "subagent.cancel": self._handle_subagent_cancel,
            "subagent.tree": self._handle_subagent_tree,
            "subagent.transcript": self._handle_subagent_transcript,
            "subagent.resume": self._handle_subagent_resume,
            "subagent.definition_list": self._handle_definition_list,
            "subagent.definition_get": self._handle_definition_get,
            "subagent.definition_register": self._handle_definition_register,
            "subagent.definition_reload": self._handle_definition_reload,
            "subagent.toolset": self._handle_toolset,
        }

    def _get_runner(self):
        daemon = self._daemon
        rt = daemon._get_runtime() if hasattr(daemon, "_get_runtime") else None
        if rt is None:
            return None
        runner = getattr(rt, "subagent_runner", None)
        if runner is None:
            from ..subagent import SubAgentRunner

            runner = SubAgentRunner(rt)
            rt.subagent_runner = runner
        return runner

    def _kernel_orchestrator(self) -> dict | None:
        # #701: prefer the fusion-harness kernel orchestrator when wired
        # (#675); in-tree runner stays as fail-open fallback.
        rt = self._daemon._get_runtime() if hasattr(self._daemon, "_get_runtime") else None
        orch = (getattr(rt, "kernel", None) or {}).get("orchestrator")
        return orch if isinstance(orch, dict) and orch.get("runner") is not None else None

    @staticmethod
    def _spawn_brief(spec, brief_raw: dict | None):
        # #701: SpawnBrief contract (fusion-harness #26). Caller-supplied
        # brief must be complete (brief_from_event raises SpawnBriefError on
        # missing fields); otherwise derive defaults from the spec, then
        # validate — malformed briefs never reach a worker.
        from fusion_harness.spawn_protocol import (
            SpawnBrief,
            SpawnBriefError,
            brief_from_event,
            validate_brief,
        )

        if brief_raw:
            brief = brief_from_event(dict(brief_raw))
        else:
            brief = SpawnBrief(
                objective=str(spec.task or ""),
                output_format="report",
                tool_guidance=(
                    "allowlisted tools: " + ", ".join(spec.tools) if spec.tools else "no tools"
                ),
                boundaries="stay within the allowlisted tools and the stated task scope; no destructive actions",
                token_budget=int(spec.budget_tokens or 20000),
                concurrency=1,
                depth=1,
                metadata={"name": spec.name, "permission_mode": spec.permission_mode or ""},
            )
        errors = validate_brief(brief)
        if errors:
            raise SpawnBriefError("invalid spawn brief: " + "; ".join(errors))
        return brief

    async def _run_via_kernel(self, orch: dict, spec, params: dict) -> dict:
        from fusion_harness.spawn_protocol import SpawnBriefError
        from fusion_harness.subagent import SubagentSpec as KernelSubagentSpec

        try:
            brief = self._spawn_brief(spec, params.get("brief"))
        except SpawnBriefError as e:
            logger.warning("subagent.run brief rejected name=%s: %s", spec.name, e)
            return {"status": "error", "message": str(e)}
        hspec = KernelSubagentSpec(
            name=spec.name,
            prompt=str(spec.task or ""),
            tool_allowlist=list(spec.tools),
            permission_mode=str(spec.permission_mode or "default"),
            budget_tokens=int(spec.budget_tokens or 20000),
            max_turns=int(spec.max_turns or 8),
            metadata={
                "brief": {
                    "objective": brief.objective,
                    "output_format": brief.output_format,
                    "tool_guidance": brief.tool_guidance,
                    "boundaries": brief.boundaries,
                    "token_budget": brief.token_budget,
                    "concurrency": brief.concurrency,
                    "depth": brief.depth,
                }
            },
        )
        result = await orch["runner"].run(
            hspec,
            orch["agent_fn"],
            parent_tools=list(spec.tools),
            parent_mode=str(spec.permission_mode or "default"),
        )
        logger.info(
            "subagent.run via kernel orchestrator name=%s status=%s turns=%s tokens=%s",
            spec.name,
            result.status,
            result.turns,
            result.tokens_spent,
        )
        return {
            "status": "ok",
            "report": {
                "ok": result.status != "failed",
                "agent_id": result.subagent_id,
                "name": result.name,
                "report": result.summary,
                "turns": result.turns,
                "tokens_used": result.tokens_spent,
                "partial": result.status == "capped",
                "error": result.error,
                "via": "kernel-orchestrator",
            },
        }

    def _get_registry(self):
        rt = self._daemon._get_runtime() if hasattr(self._daemon, "_get_runtime") else None
        return getattr(rt, "subagent_registry", None)

    def _definitions(self):
        from ..subagent_defs import get_definition_registry

        return get_definition_registry()

    async def _handle_subagent_run(self, params: dict) -> dict:
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        from ..subagent import SubAgentSpec

        try:
            spec = SubAgentSpec.from_dict(params.get("spec") or params)
        except (TypeError, ValueError) as e:
            return {"status": "error", "message": f"invalid spec: {e}"}
        # #701: route through the kernel orchestrator when wired (SpawnBrief
        # contract enforced at the spawn site); fail-open to in-tree runner.
        orch = self._kernel_orchestrator()
        if orch is not None:
            return await self._run_via_kernel(orch, spec, params)
        report = await runner.run(spec)
        logger.info(
            "subagent.run name=%s ok=%s turns=%s tokens=%s",
            spec.name,
            report.ok,
            report.turns,
            report.tokens_used,
        )
        return {"status": "ok", "report": report.to_dict()}

    async def _handle_subagent_run_task(self, params: dict) -> dict:
        # #460: task-linked background subagent run. HTTP /v1/runs per-run
        # overrides (tools/model/max_turns/budget_tokens) ride the same
        # SubAgentRunner path as subagent.run; TaskStore writeback makes
        # /v1/runs/{id} + /v1/runs/{id}/result polling work unchanged.
        task_id = str(params.get("task_id", "") or "")
        if not task_id:
            return {"status": "error", "message": "task_id required"}
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        goal = str(params.get("goal", "") or "")
        agent_id = str(params.get("agent_id", "") or "")
        spec_raw = dict(params.get("spec") or {})
        spec_raw.setdefault("name", agent_id or f"run-{task_id[-12:]}")
        if goal:
            spec_raw["task"] = goal
        from ..subagent import SubAgentSpec

        try:
            spec = SubAgentSpec.from_dict(spec_raw)
        except (TypeError, ValueError) as e:
            return {"status": "error", "message": f"invalid spec: {e}"}
        ts = self._daemon._get_task_store()
        task = ts.get(task_id)
        if task is None:
            return {"status": "error", "message": f"task not found: {task_id}"}
        mapped_id = self._daemon._execution_tasks.get(task_id, "")
        active = self._daemon._active_executions.get(mapped_id)
        if active is not None and not active.done():
            logger.warning(
                "subagent.run_task duplicate rejected task=%s execution=%s",
                task_id,
                mapped_id,
            )
            return {
                "status": "error",
                "message": f"task already running: {task_id}",
                "execution_id": mapped_id,
            }
        if not ts.update_status(task_id, "running"):
            return {
                "status": "error",
                "message": f"task cannot start: {task_id} status={task.status}",
            }
        effective_overrides = dict(params.get("effective_overrides") or {})
        if not hasattr(self, "_run_task_bg_tasks"):
            self._run_task_bg_tasks = set()
        execution_id = f"{task_id}:subagent:{uuid.uuid4().hex}"
        bg = asyncio.create_task(
            self._run_task_bg(
                runner,
                spec,
                task_id,
                effective_overrides,
                execution_id=execution_id,
            )
        )
        self._run_task_bg_tasks.add(bg)
        bg.add_done_callback(self._run_task_bg_tasks.discard)
        self._daemon._active_executions[execution_id] = bg
        self._daemon._execution_tasks[task_id] = execution_id
        self._daemon._ensure_run_control(
            execution_id,
            task_id=task_id,
            order_id=task_id,
            operation_key=f"subagent:{execution_id}",
            idempotency_key=f"subagent:{execution_id}",
            attempt_id=execution_id,
        )
        logger.info(
            "subagent.run_task started task=%s execution=%s name=%s tools=%d model=%r max_turns=%s budget_tokens=%s",
            task_id,
            execution_id,
            spec.name,
            len(spec.tools),
            spec.model,
            spec.max_turns,
            spec.budget_tokens,
        )
        return {"status": "ok", "task_id": task_id, "name": spec.name}

    async def _run_task_bg(
        self,
        runner,
        spec,
        task_id: str,
        effective_overrides: dict | None = None,
        execution_id: str = "",
    ) -> None:
        ts = self._daemon._get_task_store()
        status = "failed"
        error = ""
        canceled = False
        try:
            report = await runner.run(spec)
        except asyncio.CancelledError:
            # Cancellation owner records the terminal outcome after cleanup;
            # treating CancelledError as failure would poison the ledger.
            canceled = True
            logger.info(
                "subagent.run_task runner stopped task=%s execution=%s",
                task_id,
                execution_id,
            )
            raise
        except Exception as e:
            error = str(e)
            logger.exception("subagent.run_task %s crashed", task_id)
            ts.update_status(task_id, status, last_error=error)
        else:
            last_result = {
                "session_id": report.agent_id,
                "events": report.turns,
                "report": report.report,
                "ok": report.ok,
                "turns": report.turns,
                "tokens_used": report.tokens_used,
                "agent_id": report.agent_id,
                "partial": report.partial,
                # #643: report-only completion warning (empty on clean runs).
                "warning": getattr(report, "warning", "") or "",
                "duration_ms": report.duration_ms,
                # #461: what actually constrained this run (post intersection).
                "effective_overrides": effective_overrides or {},
            }
            if not report.ok and report.partial and not report.report:
                # #640: budget exhausted with an empty report — surface the
                # workspace root so orchestrators can recover from disk state
                # without guessing where deliverables landed.
                try:
                    from tools.file_tools import workspace_root

                    last_result["workspace_root"] = str(workspace_root())
                    last_result["recoverable"] = "workspace_state"
                except Exception as e:
                    logger.warning("workspace_root unavailable for recovery hint: %s", e)
            if report.ok:
                status = "completed"
                final = self._daemon._record_control_terminal(
                    execution_id, status, error=error
                ) if execution_id else None
                effective_status = final["status"] if final is not None else status
                if effective_status == "outcome_unknown":
                    last_result.update(
                        status="outcome_unknown",
                        control_status="outcome_unknown",
                        cleanup_complete=False,
                        outstanding_resources=final["outstanding_resources"],
                        unresolved_operations=final["unresolved_operations"],
                    )
                    ts.update_status(task_id, "running", last_result=last_result)
                else:
                    ts.update_status(task_id, status, last_result=last_result)
            else:
                error = report.error or "subagent run did not succeed"
                ts.update_status(
                    task_id,
                    status,
                    last_result=last_result,
                    last_error=error,
                )
            logger.info(
                "subagent.run_task done task=%s ok=%s turns=%s tokens=%s partial=%s",
                task_id,
                report.ok,
                report.turns,
                report.tokens_used,
                report.partial,
            )
        finally:
            if execution_id and not canceled:
                self._daemon._record_control_terminal(
                    execution_id, status, error=error
                )

    async def _handle_subagent_register(self, params: dict) -> dict:
        reg = self._get_registry()
        if reg is None:
            return {"status": "error", "message": "runtime unavailable"}
        from ..subagent import SubAgentSpec

        try:
            spec = SubAgentSpec.from_dict(params.get("spec") or params)
        except (TypeError, ValueError) as e:
            return {"status": "error", "message": f"invalid spec: {e}"}
        reg.register(spec)
        logger.info("subagent.register name=%s", spec.name)
        return {"status": "ok", "name": spec.name}

    async def _handle_subagent_list(self, params: dict) -> dict:
        reg = self._get_registry()
        if reg is None:
            return {"status": "error", "message": "runtime unavailable"}
        return {"status": "ok", "specs": reg.list()}

    async def _handle_subagent_spawn(self, params: dict) -> dict:
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        from ..subagent import SubAgentSpec

        raw = dict(params.get("spec") or params)
        definition_name = str(raw.pop("definition", "") or "")
        spec = None
        if definition_name:
            definition = self._definitions().get(definition_name)
            if definition is None:
                return {"status": "error", "message": f"definition not found: {definition_name}"}
            spec = definition.to_spec(task=str(raw.get("task", "") or ""))
            spec = SubAgentSpec.from_dict({**spec.to_dict(), **raw, "task": spec.task})
        try:
            spec = spec or SubAgentSpec.from_dict(raw)
        except (TypeError, ValueError) as e:
            return {"status": "error", "message": f"invalid spec: {e}"}
        out = runner.spawn(spec)
        logger.info("subagent.spawn name=%s agent_id=%s", spec.name, out.get("agent_id"))
        return {"status": "ok", **out}

    async def _handle_subagent_wait(self, params: dict) -> dict:
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        agent_id = str(params.get("agent_id", ""))
        if not agent_id:
            return {"status": "error", "message": "agent_id required"}
        report = await runner.task_manager().wait(agent_id, float(params.get("timeout", 0) or 0))
        if report is None:
            return {"status": "error", "message": f"no report for agent_id: {agent_id}"}
        logger.info("subagent.wait agent_id=%s ok=%s", agent_id, report.get("ok"))
        return {"status": "ok", "report": report}

    async def _handle_subagent_cancel(self, params: dict) -> dict:
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        agent_id = str(params.get("agent_id", ""))
        cancelled = runner.task_manager().cancel(agent_id)
        logger.info("subagent.cancel agent_id=%s cancelled=%s", agent_id, cancelled)
        return {"status": "ok", "cancelled": cancelled}

    async def _handle_subagent_tree(self, params: dict) -> dict:
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        tree = runner.task_manager().tree(
            parent_session=str(params.get("parent_session", "")),
            limit=int(params.get("limit", 100) or 100),
        )
        return {"status": "ok", **tree}

    async def _handle_subagent_transcript(self, params: dict) -> dict:
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        agent_id = str(params.get("agent_id", ""))
        record = runner.transcripts().get(agent_id)
        if record is None:
            return {"status": "error", "message": f"transcript not found: {agent_id}"}
        if not params.get("include_messages", True):
            record.pop("messages", None)
        return {"status": "ok", "transcript": record}

    async def _handle_subagent_resume(self, params: dict) -> dict:
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        agent_id = str(params.get("agent_id", ""))
        report = await runner.resume(
            agent_id,
            task=str(params.get("task", "")),
            max_turns=int(params.get("max_turns", 0) or 0),
        )
        if report is None:
            return {"status": "error", "message": f"cannot resume: {agent_id}"}
        logger.info(
            "subagent.resume agent_id=%s ok=%s partial=%s", agent_id, report.ok, report.partial
        )
        return {"status": "ok", "report": report.to_dict()}

    async def _handle_definition_list(self, params: dict) -> dict:
        registry = self._definitions()
        return {"status": "ok", "definitions": registry.list()}

    async def _handle_definition_get(self, params: dict) -> dict:
        name = str(params.get("name", ""))
        definition = self._definitions().get(name)
        if definition is None:
            return {"status": "error", "message": f"definition not found: {name}"}
        return {"status": "ok", "definition": definition.to_dict()}

    async def _handle_definition_register(self, params: dict) -> dict:
        from ..subagent_defs import AgentDefinition

        payload = dict(params.get("definition") or params)
        payload.pop("status", None)
        try:
            definition = AgentDefinition.from_dict(payload)
            self._definitions().register(definition)
        except (TypeError, ValueError) as e:
            return {"status": "error", "message": f"invalid definition: {e}"}
        logger.info("subagent.definition_register name=%s", definition.name)
        return {"status": "ok", "name": definition.name}

    async def _handle_definition_reload(self, params: dict) -> dict:
        registry = self._definitions()
        registry.clear()
        count = registry.discover(project_dir=str(params.get("project_dir", "")))
        logger.info("subagent.definition_reload count=%d", count)
        return {"status": "ok", "count": count, "definitions": registry.list()}

    async def _handle_toolset(self, params: dict) -> dict:
        runner = self._get_runner()
        if runner is None:
            return {"status": "error", "message": "runtime unavailable"}
        parent_tools = getattr(runner.parent_runtime, "tools", None)
        available = [t["name"] for t in parent_tools.list_tools()] if parent_tools else []
        allowed = [str(t) for t in params.get("tools") or []]
        denied = [str(t) for t in params.get("disallowed_tools") or []]
        mcp_servers = [str(s) for s in params.get("mcp_servers") or []]
        effective: list[str] = []
        for name in allowed or available:
            if not parent_tools or not parent_tools.has(name):
                continue
            tool = parent_tools.get(name)
            if runner._denied_by_patterns(name, tool, denied):
                continue
            if mcp_servers and not runner._server_allowed(tool, mcp_servers):
                continue
            effective.append(name)
        logger.info(
            "subagent.toolset allowed=%d denied=%d effective=%d",
            len(allowed),
            len(denied),
            len(effective),
        )
        return {"status": "ok", "tools": effective, "available": available}
