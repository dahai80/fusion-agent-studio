"""Sub-dispatcher: AgentDispatcher."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Callable

from ..daemon_server import MLX_PORT
from ..graph import AgentGraph, NodeConfig
from ..paths import studio_home
from .base import SubDispatcher

logger = logging.getLogger(__name__)

# P3 capability-tool loop: bridge-backed tools registered per agent
from ..capability_tools import bridge_tool_name, sync_agent_tools


def _manifest_model_id(manifest) -> str:
    """Normalize manifest.model (authored dict or string) to the model-id
    STRING the runtime/llm gateway expect. A dict here crashes with
    "unhashable type: 'dict'" when the gateway probes model membership."""
    m = getattr(manifest, "model", "")
    if isinstance(m, dict):
        return str(m.get("name") or "")
    return str(m or "")


def _manifest_tool_names(manifest) -> list:
    """Tool NAMES from manifest.tools — entries may be full tool-definition
    dicts ({name, type, endpoint, ...}); feeding a dict into
    NodeConfig(label=...) crashes downstream (ResidentReviewer collects
    labels into a set → unhashable dict)."""
    names = []
    for t in getattr(manifest, "tools", None) or []:
        if isinstance(t, dict):
            n = str(t.get("name") or "").strip()
        else:
            n = str(t).strip()
        if n:
            names.append(n)
    return names


async def build_agent_adhoc_graph(daemon, agent_id: str, input_text: str):
    """Build the start→llm→tools ad-hoc graph an agent executes as.

    Shared by agent.execute_stream (RPC, aggregated events) and the #330
    agent SSE route (true per-token streaming). Returns (graph, manifest) or
    (None, None) when the agent does not exist.
    """
    from ..agent_package import AgentPackage

    agent_dir = daemon._agent_dir(agent_id)
    pkg = AgentPackage(agent_dir)
    if not pkg.exists:
        return None, None

    graph_config = pkg.to_graph_config()
    manifest = pkg.load_manifest()

    effective_prompt = graph_config.get("system_prompt", manifest.system_prompt)

    if manifest.knowledge_base_ids:
        kb_context = await daemon._inject_knowledge_context(
            manifest.knowledge_base_ids, input_text, manifest.rag_strategy
        )
        if kb_context:
            effective_prompt = f"{effective_prompt}\n\n{kb_context}"

    if manifest.style:
        style_mgr = daemon._get_style_manager()
        style_result = style_mgr.apply(effective_prompt, manifest.style)
        if "system_prompt" in style_result:
            effective_prompt = style_result["system_prompt"]

    graph = AgentGraph(name=manifest.name or agent_id)
    graph.description = manifest.description

    model_id = _manifest_model_id(manifest)

    start_id = "start"
    llm_id = "llm-1"
    start_node = NodeConfig(type="start", label="Start")
    llm_node = NodeConfig(
        type="llm",
        label="Agent LLM",
        model=model_id,
        system_prompt=effective_prompt,
        tool_params={
            "tools_allowlist": [
                bridge_tool_name(agent_id, t) for t in _manifest_tool_names(manifest)
            ]
        },
        # Native agent loop: after tool results the runtime feeds them back
        # to the LLM (runtime.py loop_mode=="agent") — without this the
        # graph ended at TOOL_RESULT and the user never got the answer.
        loop_mode="agent",
        max_loop_iterations=8,
    )
    graph.add_node(start_id, start_node)
    graph.add_node(llm_id, llm_node)
    graph.add_edge(start_id, llm_id)

    # NOTE: capability tools are NOT chained as standalone graph nodes.
    # A static tool node executes unconditionally with EMPTY params (the
    # LLM's tool_call arguments are only known at loop time), which made
    # every agent tool call fail with "missing required param". The LLM
    # node instead gets the tools via its schema (rt.tools registry — the
    # bridge tools are registered per-agent at dispatch) and calls them
    # natively with real arguments inside the engine's LLM loop.

    return graph, manifest


class AgentDispatcher(SubDispatcher):
    def get_handlers(self) -> dict[str, Callable]:
        return {
            "agent.create": self._handle_agent_create,
            "agent.get": self._handle_agent_get,
            "agent.list": self._handle_agent_list,
            "agent.update": self._handle_agent_update,
            "agent.delete": self._handle_agent_delete,
            "agent.purge_test": self._handle_agent_purge_test,
            "agent.configure": self._handle_agent_configure,
            "agent.execute": self._handle_agent_execute,
            "agent.test": self._handle_agent_execute,
            "agent.list_skills": self._handle_agent_list_skills,
            "agent.add_skill": self._handle_agent_add_skill,
            "agent.delete_skill": self._handle_agent_delete_skill,
            "skill.execute": self._handle_skill_execute,
            "research.adaptive": self._handle_research_adaptive,
            "agent.get_soul": self._handle_agent_get_soul,
            "agent.resolve_persona": self._handle_agent_resolve_persona,
            "agent.get_persona_layer": self._handle_agent_get_persona_layer,
            "agent.set_persona_layer": self._handle_agent_set_persona_layer,
            "agent.list_persona_files": self._handle_agent_list_persona_files,
            "agent.get_persona_file": self._handle_agent_get_persona_file,
            "agent.set_persona_file": self._handle_agent_set_persona_file,
            "agent.import_agents_md": self._handle_agent_import_agents_md,
            "agent.export_agents_md": self._handle_agent_export_agents_md,
            "agent.update_soul": self._handle_agent_update_soul,
            "agent.submit_code_task": self._handle_agent_submit_code_task,
            "agent.task_status": self._handle_agent_task_status,
            "agent.cancel_task": self._handle_agent_cancel_task,
            "agent.tasks": self._handle_agent_tasks,
            "agent.publish": self._handle_agent_publish,
            "agent.archive": self._handle_agent_archive,
            "agent.unpublish": self._handle_agent_unpublish,
            "agent.code_languages": self._handle_agent_code_languages,
            "agent.clone": self._handle_agent_clone,
            "agent.get_api_endpoint": self._handle_agent_get_api_endpoint,
            "agent.execute_stream": self._handle_agent_execute_stream,
            "agent.preview": self._handle_agent_preview,
            "agent.test_with_project": self._handle_agent_test_with_project,
            "agent.published_list": self._handle_agent_published_list,
            "agent.get_definition": self._handle_agent_get_definition,
            "agent.status": self._handle_agent_status,
            "agent.history": self._handle_agent_history,
            "agent.cowork.list": self._handle_agent_cowork_list,
            "agent.cowork.add": self._handle_agent_cowork_add,
            "agent.cowork.remove": self._handle_agent_cowork_remove,
            "agent.cowork.call": self._handle_agent_cowork_call,
            "agent.cowork.status": self._handle_agent_cowork_status,
            "agent.context_inject": self._handle_agent_context_inject,
            "agent.diff_review": self._handle_agent_diff_review,
            "permission.list": self._handle_permission_list,
            "permission.update": self._handle_permission_update,
            # #289: agent version snapshot/versions/restore (agent_studio.* namespace
            # used by Fusion Studio client, plus plain aliases).
            "agent_studio.agent.snapshot": self._handle_agent_snapshot,
            "agent_studio.agent.versions": self._handle_agent_versions,
            "agent_studio.agent.restore_version": self._handle_agent_restore_version,
            "agent.snapshot": self._handle_agent_snapshot,
            "agent.versions": self._handle_agent_versions,
            "agent.restore_version": self._handle_agent_restore_version,
            # #290: agent-scoped audit trail + session logs (agent_studio.* namespace).
            "agent_studio.audit.trail": self._handle_audit_trail,
            "agent_studio.session.logs": self._handle_session_logs,
        }

    async def _handle_agent_create(self, params: dict) -> dict:
        import uuid

        name = params.get("name", "")
        if not name:
            return {"status": "error", "message": "name parameter required"}

        # Issue #960: create-time intake must enforce the documented agent
        # lifecycle (same rule as AgentDefinition.validate). Callers used to
        # slip in arbitrary statuses like "active", which then surfaced on
        # /v1/agents as entries outside draft/published/archived and broke
        # registry-contract consumers (nightly-eval agent-studio-s26).
        status = params.get("status", "draft")
        if status not in ("draft", "published", "archived"):
            return {
                "status": "error",
                "message": (
                    f"invalid status: {status!r} "
                    "(allowed: draft, published, archived; "
                    "use agent.publish / agent.unpublish to transition)"
                ),
            }

        self._daemon._load_agents_index()
        agent_id = params.get("id", uuid.uuid4().hex[:12])

        from ..agent_package import AgentManifest, AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        manifest = AgentManifest(
            name=name,
            model=params.get("model", ""),
            system_prompt=params.get("system_prompt", f"You are {name}."),
            temperature=params.get("temperature", 0.7),
            max_tokens=params.get("max_tokens", 4096),
            tools=params.get("tools", []),
            capabilities=params.get("capabilities", []),
            safety_level=params.get("safety_level", "L1"),
            tags=params.get("tags", []),
            author=params.get("author", ""),
            description=params.get("description", ""),
            status=status,
            version_int=params.get("version_int", 1),
            published_at=params.get("published_at"),
            knowledge_base_ids=params.get("knowledge_base_ids", []),
            visibility=params.get("visibility", "private"),
            rag_strategy=params.get("rag_strategy", "hybrid"),
            web_search_enabled=params.get("web_search_enabled", False),
            deep_research_enabled=params.get("deep_research_enabled", False),
            connector_ids=params.get("connector_ids", []),
            style=params.get("style", ""),
            top_p=params.get("top_p", 1.0),
            context_window=params.get("context_window", 32768),
            rate_limit_qps=params.get("rate_limit_qps", 0),
        )
        pkg = AgentPackage(agent_dir)
        pkg.init(
            manifest=manifest,
            soul=params.get("soul", ""),
            memory=params.get("memory", ""),
            agents_md=params.get("agents_md", ""),
        )

        self._daemon._agents[agent_id] = manifest.to_dict()
        self._daemon._agents[agent_id]["id"] = agent_id
        self._daemon._agents[agent_id]["created_at"] = time.time()
        self._daemon._persist_agents_index()

        logger.info("agent.create: id=%s name=%s", agent_id, name)
        return {"agent_id": agent_id, "manifest": manifest.to_dict()}

    async def _handle_agent_get(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        manifest = pkg.load_manifest()
        result = manifest.to_dict()
        result["id"] = agent_id
        result["skills"] = pkg.list_skills()
        result["has_soul"] = bool(pkg.load_soul().strip())
        return {"agent": result}

    async def _handle_agent_list(self, params: dict) -> dict:
        self._daemon._load_agents_index()
        tag_filter = params.get("tags", [])
        capability_filter = params.get("capabilities", [])
        usable_in_project = params.get("usableInProject", False)
        has_rag_support = params.get("hasRagSupport", False)

        results = []
        for aid, meta in self._daemon._agents.items():
            if tag_filter:
                agent_tags = meta.get("tags", [])
                if not any(t in agent_tags for t in tag_filter):
                    continue
            if capability_filter:
                agent_caps = meta.get("capabilities", [])
                if not any(c in agent_caps for c in capability_filter):
                    continue
            if usable_in_project:
                status = meta.get("status", "")
                visibility = meta.get("visibility", "private")
                if status not in ("published", "active") and visibility != "public":
                    continue
            if has_rag_support:
                kb_ids = meta.get("knowledge_base_ids", [])
                rag_strategy = meta.get("rag_strategy", "")
                if not kb_ids and rag_strategy in ("none", ""):
                    continue
            entry = dict(meta)
            entry["id"] = aid
            results.append(entry)

        # #335: display dedupe by agent name — test residue duplicates otherwise
        # flood the GUI. Pass dedupe=false for the raw inventory.
        if bool(params.get("dedupe", True)):
            best: dict[str, dict] = {}
            counts: dict[str, int] = {}
            for entry in results:
                name = str(entry.get("name", ""))
                counts[name] = counts.get(name, 0) + 1
                current = best.get(name)
                if current is None or self._agent_recency(entry) > self._agent_recency(current):
                    best[name] = entry
            results = [e for e in results if best.get(str(e.get("name", ""))) is e]
            for entry in results:
                entry["duplicate_count"] = counts[str(entry.get("name", ""))] - 1
            logger.info(
                "agent.list dedupe: %d unique names, %d duplicates hidden",
                len(results),
                sum(e["duplicate_count"] for e in results),
            )

        return {"agents": results}

    @staticmethod
    def _agent_recency(entry: dict) -> tuple:
        try:
            version = int(entry.get("version_int", 0) or 0)
        except (TypeError, ValueError):
            version = 0
        return (version, str(entry.get("created_at", "")), str(entry.get("id", "")))

    async def _handle_agent_purge_test(self, params: dict) -> dict:
        # #335: batch cleanup of test-residue agents, mirroring graph.purge_test.
        names = params.get("names") or []
        prefixes = params.get("prefixes") or []
        dry_run = bool(params.get("dry_run", False))
        self._daemon._load_agents_index()
        index = self._daemon._agents
        targets = []
        for aid, meta in index.items():
            name = str(meta.get("name", ""))
            if name in names or any(name.startswith(p) for p in prefixes):
                targets.append(aid)
        if dry_run:
            logger.info(
                "agent.purge_test dry_run: would delete %d/%d agents", len(targets), len(index)
            )
            return {"dry_run": True, "would_delete": len(targets), "total": len(index)}

        from ..agent_package import AgentPackage

        deleted = 0
        for aid in targets:
            pkg = AgentPackage(self._daemon._agent_dir(aid))
            try:
                if pkg.exists:
                    pkg.destroy()
                index.pop(aid, None)
                deleted += 1
            except OSError as e:
                logger.warning("agent.purge_test failed id=%s: %s", aid, e)
        if deleted:
            self._daemon._persist_agents_index()
        logger.info(
            "agent.purge_test: deleted %d/%d agents (names=%d, prefixes=%d)",
            deleted,
            len(index) + deleted,
            len(names),
            len(prefixes),
        )
        return {
            "deleted": deleted,
            "before": len(index) + deleted,
            "after": len(index),
        }

    async def _handle_agent_update(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        manifest = pkg.load_manifest()
        for key in (
            "name",
            "model",
            "system_prompt",
            "temperature",
            "max_tokens",
            "safety_level",
            "description",
            "author",
            "version",
            "status",
            "version_int",
            "published_at",
            "knowledge_base_ids",
            "visibility",
            "rag_strategy",
            "web_search_enabled",
            "deep_research_enabled",
            "connector_ids",
            "style",
            "top_p",
            "context_window",
            "rate_limit_qps",
        ):
            if key in params:
                setattr(manifest, key, params[key])
        if "tools" in params:
            manifest.tools = params["tools"]
        if "capabilities" in params:
            manifest.capabilities = params["capabilities"]
        if "tags" in params:
            manifest.tags = params["tags"]

        pkg.save_manifest(manifest)

        self._daemon._load_agents_index()
        if agent_id in self._daemon._agents:
            self._daemon._agents[agent_id].update(manifest.to_dict())
            self._daemon._persist_agents_index()

        logger.info("agent.update: id=%s", agent_id)
        return {"updated": True, "manifest": manifest.to_dict()}

    async def _handle_agent_delete(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if pkg.exists:
            pkg.destroy()

        self._daemon._load_agents_index()
        removed = self._daemon._agents.pop(agent_id, None)
        if removed is not None:
            self._daemon._persist_agents_index()

        logger.info(
            "agent.delete: id=%s existed=%s",
            agent_id,
            pkg.exists or removed is not None,
        )
        return {"deleted": True}

    async def _handle_agent_configure(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        config = params.get("config", {})
        if not config:
            return {"status": "error", "message": "config parameter required"}

        manifest = pkg.load_manifest()
        if "model" in config:
            manifest.model = config["model"]
        if "temperature" in config:
            manifest.temperature = config["temperature"]
        if "max_tokens" in config:
            manifest.max_tokens = config["max_tokens"]
        if "system_prompt" in config:
            manifest.system_prompt = config["system_prompt"]
        if "tools" in config:
            manifest.tools = config["tools"]
        if "capabilities" in config:
            manifest.capabilities = config["capabilities"]
        if "safety_level" in config:
            manifest.safety_level = config["safety_level"]
        # C12: SDK programmatic config extension fields. context_window goes into
        # the manifest; Audit P1-18: max_iterations persisted in the manifest (the
        # old comment claimed the runtime layer read it, but it was never persisted
        # nor read - dead config). agent.execute passes it through to execute_graph.
        if "context_window" in config:
            manifest.context_window = int(config["context_window"])
        if "max_iterations" in config:
            manifest.max_iterations = int(config["max_iterations"])

        pkg.save_manifest(manifest)

        self._daemon._load_agents_index()
        if agent_id in self._daemon._agents:
            self._daemon._agents[agent_id].update(manifest.to_dict())
            self._daemon._persist_agents_index()

        logger.info("agent.configure: id=%s keys=%s", agent_id, list(config.keys()))
        return {"configured": True, "manifest": manifest.to_dict()}

    async def _handle_agent_execute(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        input_text = params.get("input", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        graph_config = pkg.to_graph_config()
        manifest = pkg.load_manifest()

        effective_prompt = graph_config.get("system_prompt", manifest.system_prompt)

        if manifest.knowledge_base_ids:
            kb_context = await self._daemon._inject_knowledge_context(
                manifest.knowledge_base_ids, input_text, manifest.rag_strategy
            )
            if kb_context:
                effective_prompt = f"{effective_prompt}\n\n{kb_context}"

        if manifest.style:
            style_mgr = self._daemon._get_style_manager()
            style_result = style_mgr.apply(effective_prompt, manifest.style)
            if "system_prompt" in style_result:
                effective_prompt = style_result["system_prompt"]

        graph = AgentGraph(name=manifest.name or agent_id)
        graph.description = manifest.description

        start_id = "start"
        llm_id = "llm-1"
        start_node = NodeConfig(type="start", label="Start")
        llm_node = NodeConfig(
            type="llm",
            label="Agent LLM",
            model=_manifest_model_id(manifest),
            system_prompt=effective_prompt,
            tool_params={
                "tools_allowlist": [
                    bridge_tool_name(agent_id, t) for t in _manifest_tool_names(manifest)
                ]
            },
            # Native agent loop (see module-level builder note).
            loop_mode="agent",
            max_loop_iterations=8,
        )
        graph.add_node(start_id, start_node)
        graph.add_node(llm_id, llm_node)
        graph.add_edge(start_id, llm_id)

        # Same rationale as the module-level builder: no static tool-node
        # chaining — the LLM loop calls the registered bridge tools with
        # real arguments (empty static params produced 422s at the door).

        self._daemon.store.save_graph(graph)
        rt = self._daemon._get_runtime()

        # P3: register this agent's capability tools into the runtime
        # registry (idempotent) so graph tool nodes and LLM tool_calls
        # resolve; they execute through the console's audited bridge door.
        try:
            sync_result = sync_agent_tools(rt, agent_id, manifest)
            if sync_result.get("registered") or sync_result.get("skipped"):
                logger.info(
                    "capability tools synced agent=%s registered=%s skipped=%s",
                    agent_id,
                    sync_result.get("registered"),
                    sync_result.get("skipped"),
                )
        except Exception:
            logger.exception("capability tool sync failed agent=%s", agent_id)

        # Audit P1-18: pass through per-agent max_iterations (manifest-persisted value).
        # 0=use runtime default (25), positive overrides.
        agent_max_iter = manifest.max_iterations if manifest.max_iterations else None
        # Audit P2-5/P2-6/P0-3: agent.execute calls rt directly, bypassing
        # registration/throttle/budget - mirror WS/SSE handling here.
        _unreg = None
        try:
            _, _unreg = self._daemon.register_execution("agent", agent_id)
        except Exception:
            pass
        sem = self._daemon.graph_semaphore
        budget = self._daemon.token_budget_ref

        # Audit P2-18/E-17: build a per-exec ctx (same as the graph.execute RPC),
        # passing context= so the checkpoint/resume chain aligns with the real
        # session_id. The old version passed no ctx and returned a fabricated
        # sess-{timestamp} -> the checkpoint's session_id mismatched the return
        # value and resume broke.
        from ..context import AgentContext

        session_id = f"agent-{agent_id}-{int(time.time() * 1000)}"
        exec_ctx = AgentContext(session_id=session_id)
        exec_ctx.agent_id = agent_id

        events = []
        try:

            async def _agent_run():
                async for event in rt.execute_graph(
                    graph,
                    input_text,
                    context=exec_ctx,
                    max_iterations=agent_max_iter,
                    token_budget=budget,
                ):
                    ev_dict = event.to_dict() if hasattr(event, "to_dict") else {"type": str(event)}
                    events.append(ev_dict)

            if sem is not None:
                async with sem:
                    logger.info("agent.execute %s acquired concurrency slot", agent_id)
                    await _agent_run()
            else:
                await _agent_run()
        except Exception as e:
            logger.exception("agent.execute runtime error")  # full traceback
            return {
                "agent_id": agent_id,
                "events": events,
                "status": "error",
                "message": str(e),
                "session_id": session_id,
            }
        finally:
            if _unreg is not None:
                _unreg()

        logger.info(
            "agent.execute: id=%s graph=%s events=%d session=%s",
            agent_id,
            graph.id,
            len(events),
            session_id,
        )
        return {
            "agent_id": agent_id,
            "graph_id": graph.id,
            "events": events,
            "status": "completed",
            "session_id": session_id,
        }

    async def _handle_agent_list_skills(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        skills = pkg.list_skills()
        return {"skills": skills}

    async def _handle_agent_add_skill(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        skill_name = params.get("skill_name", "")
        if not agent_id or not skill_name:
            return {"status": "error", "message": "agent_id and skill_name required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        skill_def = params.get("skill_def", {})
        pkg.save_skill(skill_name, skill_def)
        logger.info("agent.add_skill: agent=%s skill=%s", agent_id, skill_name)
        return {"added": True, "skill_name": skill_name}

    async def _handle_agent_delete_skill(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        skill_name = params.get("skill_name", "")
        if not agent_id or not skill_name:
            return {"status": "error", "message": "agent_id and skill_name required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        deleted = pkg.delete_skill(skill_name)
        return {"deleted": deleted}

    async def _handle_skill_execute(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        skill_name = params.get("skill_name", "")
        user_input = params.get("input", "")
        _tool_names = params.get("tools", [])
        if not agent_id or not skill_name:
            return {"status": "error", "message": "agent_id and skill_name required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        if skill_name not in pkg.list_skills():
            return {"status": "error", "message": f"Skill not found: {skill_name}"}
        skill_def = pkg.load_skill(skill_name)
        if not skill_def:
            return {"status": "error", "message": f"Skill not found: {skill_name}"}

        # N17 #390: agent-package skills are protocol artifacts too; strict
        # mode refuses execution unless the skill is registered.
        plane_getter = getattr(self._daemon, "_get_protocol_plane", None)
        if plane_getter is not None:
            try:
                plane_getter().ensure("skill", skill_name, origin=f"agent:{agent_id}")
            except ValueError as e:
                return {"status": "error", "message": str(e)}

        system_prompt = skill_def.get("system_prompt", skill_def.get("systemPrompt", ""))
        steps = skill_def.get("steps", [])
        results = []
        chat_engine = self._daemon._get_chat_engine()
        session = chat_engine.create_session(
            mode="simple",
            title=f"skill-{skill_name}",
            metadata={"agent_id": agent_id, "skill_name": skill_name},
        )
        session_id = session.id

        if steps:
            step_results = []
            captures = {}
            for i, step in enumerate(steps):
                step_prompt = step.get("prompt", "")
                action = step.get("action", "generate")
                if action == "terminal":
                    command = step.get("command", "")
                    for cname, cval in captures.items():
                        command = command.replace("{" + cname + "}", cval)
                    if not command:
                        results.append(
                            {
                                "step": i + 1,
                                "name": step.get("name", f"Step {i + 1}"),
                                "action": action,
                                "status": "error",
                                "error": "terminal step missing command",
                            }
                        )
                        step_results.append("Error: terminal step missing command")
                        break
                    try:
                        registry = self._daemon._get_tool_registry()
                        tool = registry.get("terminal")
                        tool_out = await tool.execute(
                            command=command,
                            timeout=int(step.get("timeout", 30)),
                            workdir=step.get("cwd", step.get("workdir", "")),
                        )
                        capture = step.get("capture_to", "")
                        if capture:
                            captures[capture] = str(tool_out)
                        step_results.append(str(tool_out)[:4000])
                        results.append(
                            {
                                "step": i + 1,
                                "name": step.get("name", f"Step {i + 1}"),
                                "action": action,
                                "status": "completed",
                                "output": tool_out,
                                "output_length": len(str(tool_out)),
                                "capture_to": capture,
                            }
                        )
                        logger.info(
                            "skill.execute: terminal step %d/%d completed, %d chars",
                            i + 1,
                            len(steps),
                            len(str(tool_out)),
                        )
                    except Exception as e:
                        step_results.append(f"Error: {e}")
                        results.append(
                            {
                                "step": i + 1,
                                "name": step.get("name", f"Step {i + 1}"),
                                "action": action,
                                "status": "error",
                                "error": str(e),
                            }
                        )
                        break
                    continue
                step_input = (
                    step_prompt.replace("{input}", user_input) if step_prompt else user_input
                )
                for cname, cval in captures.items():
                    step_input = step_input.replace("{" + cname + "}", cval)
                if step_results:
                    step_input += "\n\nPrevious step results:\n" + "\n".join(
                        f"[Step {j + 1}]: {r}" for j, r in enumerate(step_results)
                    )

                messages = []
                if system_prompt:
                    messages.append({"role": "system", "content": system_prompt})
                messages.append({"role": "user", "content": step_input})

                try:
                    response_text = ""
                    async for ev in chat_engine.send(session_id, step_input, mode="skill"):
                        if ev.type.value == "token":
                            response_text += ev.content
                    step_results.append(response_text[:4000])
                    gen_capture = step.get("capture_to", "")
                    if gen_capture:
                        captures[gen_capture] = response_text
                    results.append(
                        {
                            "step": i + 1,
                            "name": step.get("name", f"Step {i + 1}"),
                            "action": action,
                            "status": "completed",
                            "output": response_text,
                            "output_length": len(response_text),
                            "capture_to": gen_capture,
                        }
                    )
                    logger.info(
                        "skill.execute: step %d/%d completed, %d chars",
                        i + 1,
                        len(steps),
                        len(response_text),
                    )
                except Exception as e:
                    step_results.append(f"Error: {e}")
                    results.append(
                        {
                            "step": i + 1,
                            "name": step.get("name", f"Step {i + 1}"),
                            "action": action,
                            "status": "error",
                            "error": str(e),
                        }
                    )
                    break

            final_result = step_results[-1] if step_results else ""
        else:
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": user_input})

            try:
                final_result = ""
                async for ev in chat_engine.send(session_id, user_input, mode="skill"):
                    if ev.type.value == "token":
                        final_result += ev.content
                results.append(
                    {
                        "step": 1,
                        "name": skill_name,
                        "action": "generate",
                        "status": "completed",
                        "output": final_result,
                        "output_length": len(final_result),
                    }
                )
            except Exception as e:
                final_result = f"Error: {e}"
                results.append(
                    {
                        "step": 1,
                        "name": skill_name,
                        "action": "generate",
                        "status": "error",
                        "error": str(e),
                    }
                )

        logger.info(
            "skill.execute: agent=%s skill=%s steps=%d",
            agent_id,
            skill_name,
            len(results),
        )
        return {"steps": results, "result": final_result, "skill_name": skill_name}

    async def _handle_research_adaptive(self, params: dict) -> dict:
        question = params.get("question", "")
        max_steps = min(params.get("max_steps", 10), 20)
        _web_search = params.get("web_search", True)
        if not question:
            return {"status": "error", "message": "question parameter required"}

        chat_engine = self._daemon._get_chat_engine()
        session_id = f"research-adaptive-{id(params):012x}"
        findings = []
        citations = []
        steps_taken = 0

        decompose_prompt = (
            f"Break down the following question into 2-4 key sub-questions that need to be researched. "
            f"Output each sub-question on a separate line, prefixed with '## Sub-question N:'.\n\n"
            f"Question: {question}"
        )
        try:
            decomp_text = ""
            async for ev in chat_engine.send(session_id, decompose_prompt, mode="research"):
                if ev.type.value == "token":
                    decomp_text += ev.content
            steps_taken += 1
            import re

            sub_questions = re.findall(r"## Sub-question \d+:\s*(.+)", decomp_text)
            if not sub_questions:
                sub_questions = [
                    line.strip()
                    for line in decomp_text.split("\n")
                    if line.strip() and not line.startswith("#")
                ][:4]
            if not sub_questions:
                sub_questions = [question]
            findings.append(
                {
                    "step": "decompose",
                    "sub_questions": sub_questions,
                    "raw": decomp_text[:2000],
                }
            )
            logger.info(
                "research.adaptive: decomposed into %d sub-questions",
                len(sub_questions),
            )
        except Exception as e:
            findings.append({"step": "decompose", "error": str(e)})
            sub_questions = [question]

        for sq in sub_questions:
            if steps_taken >= max_steps:
                break
            search_prompt = (
                f"Research this sub-question thoroughly. Provide specific facts, data, and cite sources.\n\n"
                f"Sub-question: {sq}\n\n"
                f"Original question: {question}"
            )
            try:
                search_text = ""
                async for ev in chat_engine.send(session_id, search_prompt, mode="research"):
                    if ev.type.value == "token":
                        search_text += ev.content
                steps_taken += 1
                findings.append(
                    {"step": "search", "sub_question": sq, "result": search_text[:4000]}
                )
                url_pattern = re.findall(r'https?://[^\s)\]<>"]+', search_text)
                for url in url_pattern[:3]:
                    citations.append({"url": url, "context": sq})
            except Exception as e:
                findings.append({"step": "search", "sub_question": sq, "error": str(e)})

        sufficient = False
        sufficiency_prompt = (
            f"Given the following research findings, determine if they sufficiently answer the original question. "
            f"Respond with ONLY 'SUFFICIENT' or 'INSUFFICIENT' followed by a brief reason.\n\n"
            f"Original question: {question}\n\n"
            f"Findings so far:\n"
            + "\n".join(
                f"- {f.get('sub_question', f.get('step', ''))}: {f.get('result', f.get('raw', ''))[:500]}"
                for f in findings
                if "error" not in f
            )
        )
        try:
            suff_text = ""
            async for ev in chat_engine.send(session_id, sufficiency_prompt, mode="research"):
                if ev.type.value == "token":
                    suff_text += ev.content
            sufficient = "SUFFICIENT" in suff_text.upper()
            steps_taken += 1
        except Exception:
            sufficient = True

        if not sufficient and steps_taken < max_steps:
            extra_prompt = (
                f"The previous research was deemed insufficient. Provide additional information "
                f"to fully answer the question.\n\n"
                f"Original question: {question}\n\n"
                f"What's missing or needs more depth?"
            )
            try:
                extra_text = ""
                async for ev in chat_engine.send(session_id, extra_prompt, mode="research"):
                    if ev.type.value == "token":
                        extra_text += ev.content
                steps_taken += 1
                findings.append({"step": "supplement", "result": extra_text[:4000]})
            except Exception as e:
                findings.append({"step": "supplement", "error": str(e)})

        synthesize_prompt = (
            f"Synthesize all the research findings into a comprehensive, well-structured response. "
            f"Include specific facts and cite sources where possible.\n\n"
            f"Original question: {question}\n\n"
            f"Research findings:\n"
            + "\n\n".join(
                f"[{f.get('step', 'step')}] {f.get('sub_question', '')}\n{f.get('result', f.get('raw', ''))[:2000]}"
                for f in findings
                if "error" not in f
            )
        )
        try:
            final_answer = ""
            async for ev in chat_engine.send(session_id, synthesize_prompt, mode="research"):
                if ev.type.value == "token":
                    final_answer += ev.content
            steps_taken += 1
        except Exception as e:
            final_answer = f"Synthesis error: {e}"

        logger.info(
            "research.adaptive: question=%s steps=%d sufficient=%s citations=%d",
            question[:50],
            steps_taken,
            sufficient,
            len(citations),
        )
        return {
            "answer": final_answer,
            "citations": citations,
            "steps_taken": steps_taken,
            "sufficient": sufficient,
            "findings": findings,
        }

    async def _handle_agent_resolve_persona(self, params: dict) -> dict:
        from agent_runtime.persona import resolve_persona

        result = resolve_persona(
            agent_id=str(params.get("agent_id", "") or ""),
            tenant_id=str(params.get("tenant_id", "") or ""),
            team_id=str(params.get("team_id", "") or ""),
            run_override=str(params.get("run_override", "") or ""),
            fallback=str(params.get("fallback", "") or ""),
        )
        logger.info(
            "agent.resolve_persona agent=%s layers=%s conflicts=%d",
            params.get("agent_id", ""),
            result["layers_applied"],
            len(result["conflicts"]),
        )
        return result

    async def _handle_agent_get_persona_layer(self, params: dict) -> dict:
        from agent_runtime.persona import load_layer

        layer = str(params.get("layer", "") or "")
        try:
            content = load_layer(layer, name=str(params.get("name", "") or ""))
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        return {"layer": layer, "content": content}

    async def _handle_agent_set_persona_layer(self, params: dict) -> dict:
        from agent_runtime.persona import save_layer

        layer = str(params.get("layer", "") or "")
        content = str(params.get("content", "") or "")
        try:
            path = save_layer(layer, content, name=str(params.get("name", "") or ""))
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        logger.info("agent.set_persona_layer layer=%s path=%s", layer, path)
        return {"layer": layer, "path": str(path)}

    async def _handle_agent_list_persona_files(self, params: dict) -> dict:
        from agent_runtime.persona import list_layer_files

        layer = str(params.get("layer", "") or "")
        files = list_layer_files(layer, name=str(params.get("name", "") or ""))
        return {"layer": layer, "files": files}

    async def _handle_agent_get_persona_file(self, params: dict) -> dict:
        from agent_runtime.persona import read_layer_file

        layer = str(params.get("layer", "") or "")
        path = str(params.get("path", "") or "")
        try:
            content = read_layer_file(layer, str(params.get("name", "") or ""), path)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        return {"layer": layer, "path": path, "content": content}

    async def _handle_agent_set_persona_file(self, params: dict) -> dict:
        from agent_runtime.persona import write_layer_file

        layer = str(params.get("layer", "") or "")
        path = str(params.get("path", "") or "")
        content = str(params.get("content", "") or "")
        try:
            written = write_layer_file(layer, str(params.get("name", "") or ""), path, content)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        logger.info("agent.set_persona_file layer=%s path=%s", layer, written)
        return {"layer": layer, "path": path, "status": "ok"}

    async def _handle_agent_import_agents_md(self, params: dict) -> dict:
        from agent_runtime.persona import import_agents_md

        src_dir = str(params.get("src_dir", "") or "")
        if not src_dir:
            return {"status": "error", "message": "src_dir parameter required"}
        result = import_agents_md(src_dir)
        logger.info(
            "agent.import_agents_md src=%s imported=%d errors=%d",
            src_dir,
            len(result["imported"]),
            len(result["errors"]),
        )
        return result

    async def _handle_agent_export_agents_md(self, params: dict) -> dict:
        from agent_runtime.persona import export_agents_md

        agent_id = str(params.get("agent_id", "") or "")
        dest_dir = str(params.get("dest_dir", "") or "")
        if not agent_id or not dest_dir:
            return {"status": "error", "message": "agent_id and dest_dir required"}
        return export_agents_md(agent_id, dest_dir)

    async def _handle_agent_get_soul(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        return {"soul": pkg.load_soul()}

    async def _handle_agent_update_soul(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        soul = params.get("soul", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        pkg.save_soul(soul)
        logger.info("agent.update_soul: agent=%s len=%d", agent_id, len(soul))
        return {"updated": True}

    # ── Agent task routing handlers ──

    async def _handle_agent_submit_code_task(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        code = params.get("code", "")
        language = params.get("language", "python")
        timeout = params.get("timeout", 60)
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        if not code:
            return {"status": "error", "message": "code parameter required"}

        import uuid

        task_id = params.get("task_id") or str(uuid.uuid4())
        task = {
            "task_id": task_id,
            "agent_id": agent_id,
            "code": code,
            "language": language,
            "timeout": timeout,
            "status": "pending",
            "result": None,
            "error": None,
            "created_at": __import__("time").time(),
        }
        self._daemon._reap_code_tasks()  # E-13: reap expired/over-capacity before submit
        self._daemon._code_tasks[task_id] = task
        logger.info("agent.submit_code_task: task=%s agent=%s", task_id, agent_id)

        try:
            task["status"] = "running"
            import asyncio

            async def _run():
                try:
                    result = await self._daemon._execute_code_task(task)
                    task["status"] = "completed"
                    task["result"] = result
                except asyncio.CancelledError:
                    task["status"] = "cancelled"
                except Exception as exc:
                    task["status"] = "failed"
                    task["error"] = str(exc)
                    logger.error("agent task %s failed: %s", task_id, exc)

            handle = asyncio.ensure_future(_run())
            task["_handle"] = handle
            await asyncio.sleep(0)
        except Exception as exc:
            task["status"] = "failed"
            task["error"] = str(exc)
            logger.error("agent.submit_code_task: task=%s error=%s", task_id, exc)

        return {
            "task_id": task_id,
            "status": task["status"],
        }

    async def _execute_code_task(self, task: dict):
        _agent_id = task["agent_id"]
        code = task["code"]
        language = task["language"]
        timeout = task.get("timeout", 60)
        logger.info(
            "_execute_code_task: task=%s lang=%s timeout=%s",
            task["task_id"],
            language,
            timeout,
        )
        try:
            from ..code_sandbox import CodeSandbox

            sandbox = CodeSandbox(timeout=timeout, use_sandbox=True)
            result = await asyncio.to_thread(sandbox.execute, code, language)
            output = result.stdout
            if result.stderr:
                output = (output + "\n" + result.stderr) if output else result.stderr
            if result.timed_out:
                output = (output + "\nExecution timed out") if output else "Execution timed out"
            logger.info(
                "_execute_code_task done: task=%s exit=%s success=%s exec_id=%s",
                task["task_id"],
                result.exit_code,
                result.success,
                result.execution_id,
            )
            return {"output": output, "exit_code": result.exit_code}
        except Exception as exc:
            logger.error("_execute_code_task error: task=%s error=%s", task["task_id"], exc)
            return {"output": str(exc), "exit_code": 1}

    async def _handle_agent_task_status(self, params: dict) -> dict:
        task_id = params.get("task_id", "")
        if not task_id:
            return {"status": "error", "message": "task_id parameter required"}
        task = self._daemon._code_tasks.get(task_id)
        if not task:
            return {"status": "error", "message": f"Task not found: {task_id}"}
        return {
            "task_id": task_id,
            "status": task["status"],
            "result": task.get("result"),
            "error": task.get("error"),
        }

    async def _handle_agent_cancel_task(self, params: dict) -> dict:
        task_id = params.get("task_id", "")
        if not task_id:
            return {"status": "error", "message": "task_id parameter required"}
        task = self._daemon._code_tasks.get(task_id)
        if not task:
            return {"status": "error", "message": f"Task not found: {task_id}"}
        handle = task.get("_handle")
        evidence = None
        if handle and not handle.done():
            handle.cancel()
            task["status"] = "cancelled"
            logger.info("agent.cancel_task: task=%s cancelled", task_id)
            # Contract 03 ST-04: record the four stop-evidence items —
            # observe the actual terminal state instead of trusting the
            # status flip.
            try:
                await asyncio.wait([handle], timeout=5)
            except (asyncio.CancelledError, Exception) as err:  # noqa: BLE001 - evidence must survive
                logger.warning("agent.cancel_task: terminal wait failed task=%s: %s", task_id, err)
            terminal = "cancelled" if handle.cancelled() else ("done" if handle.done() and not handle.exception() else "error")
            try:
                from ..stop_evidence import StopEvidenceRecorder

                evidence = StopEvidenceRecorder().record(
                    executor="agent-studio",
                    run_id=task_id,
                    reason="agent_cancel_task",
                    receipt="asyncio_task_cancelled",
                    terminal=terminal,
                    final_cost=task.get("cost_usd"),
                )
            except Exception as err:  # noqa: BLE001 - fail visible, never block the cancel
                logger.error("agent.cancel_task: stop evidence recording failed task=%s: %s", task_id, err)
                evidence = {"error": str(err)}
        return {"task_id": task_id, "status": task["status"], "stop_evidence": evidence}

    async def _handle_agent_tasks(self, params: dict) -> dict:
        agent_id = params.get("agent_id")
        status_filter = params.get("status")
        self._daemon._reap_code_tasks()  # E-13: reap expired/over-capacity on read
        tasks = list(self._daemon._code_tasks.values())
        if agent_id:
            tasks = [t for t in tasks if t["agent_id"] == agent_id]
        if status_filter:
            tasks = [t for t in tasks if t["status"] == status_filter]
        items = []
        for t in tasks:
            items.append(
                {
                    "task_id": t["task_id"],
                    "agent_id": t["agent_id"],
                    "status": t["status"],
                    "language": t["language"],
                    "created_at": t["created_at"],
                    "error": t.get("error"),
                }
            )
        return {"tasks": items}

    async def _inject_knowledge_context(
        self, knowledge_base_ids: list[str], query: str, strategy: str = "hybrid"
    ) -> str:
        if not knowledge_base_ids or not query:
            return ""
        try:
            from ..knowledge_engine import KnowledgeEngine

            ke = KnowledgeEngine()
            all_contexts = []
            for kb_id in knowledge_base_ids:
                results = ke.search(query, mode=strategy, scope=kb_id)
                for r in results[:5]:
                    content = r.get("content", "") if isinstance(r, dict) else str(r)
                    if content:
                        all_contexts.append(content)
            if all_contexts:
                return f"[Knowledge Base Context]\n{'—'.join(all_contexts[:10])}\n[/Knowledge Base Context]"
        except Exception as exc:
            logger.warning("Knowledge injection failed: %s", exc)
        return ""

    async def _handle_agent_publish(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        manifest = pkg.load_manifest()
        if manifest.status == "published":
            return {"status": "error", "message": "Agent already published"}
        manifest.status = "published"
        manifest.version_int = manifest.version_int + 1
        manifest.published_at = time.time()
        pkg.save_manifest(manifest)
        self._daemon._load_agents_index()
        if agent_id in self._daemon._agents:
            self._daemon._agents[agent_id].update(manifest.to_dict())
            self._daemon._persist_agents_index()
        endpoint = f"http://localhost:{MLX_PORT}/v1/agents/{agent_id}/chat"
        logger.info("agent.publish: id=%s version=%d", agent_id, manifest.version_int)
        return {
            "agent_id": agent_id,
            "status": "published",
            "version": manifest.version_int,
            "published_at": manifest.published_at,
            "api_endpoint": endpoint,
        }

    async def _handle_agent_archive(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        manifest = pkg.load_manifest()
        manifest.status = "archived"
        pkg.save_manifest(manifest)
        self._daemon._load_agents_index()
        if agent_id in self._daemon._agents:
            self._daemon._agents[agent_id].update(manifest.to_dict())
            self._daemon._persist_agents_index()
        logger.info("agent.archive: id=%s", agent_id)
        return {"agent_id": agent_id, "status": "archived"}

    async def _handle_agent_unpublish(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        manifest = pkg.load_manifest()
        previous_status = manifest.status
        if previous_status not in ("published", "archived"):
            return {
                "status": "error",
                "message": f"Agent not published/archived (current: {previous_status})",
            }
        manifest.status = "draft"
        manifest.published_at = None
        pkg.save_manifest(manifest)
        self._daemon._load_agents_index()
        if agent_id in self._daemon._agents:
            self._daemon._agents[agent_id].update(manifest.to_dict())
            self._daemon._persist_agents_index()
        logger.info("agent.unpublish: id=%s prev=%s", agent_id, previous_status)
        return {
            "agent_id": agent_id,
            "status": "draft",
            "previous_status": previous_status,
        }

    async def _handle_agent_code_languages(self, params: dict) -> dict:
        from ..code_sandbox import is_language_available, supported_languages

        available = [
            lang for lang in supported_languages() if is_language_available(lang["language"])
        ]
        logger.info("agent.code_languages: available=%s", available)
        return {"languages": available}

    async def _handle_agent_clone(self, params: dict) -> dict:
        import uuid

        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        from ..agent_package import AgentPackage

        src_dir = self._daemon._agent_dir(agent_id)
        src_pkg = AgentPackage(src_dir)
        if not src_pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        manifest = src_pkg.load_manifest()
        cloned_id = uuid.uuid4().hex[:12]
        cloned_name = params.get("name", f"{manifest.name} (copy)")
        manifest.name = cloned_name
        manifest.status = "draft"
        manifest.version_int = 1
        manifest.published_at = None
        dest_dir = self._daemon._agent_dir(cloned_id)
        dest_pkg = AgentPackage(dest_dir)
        dest_pkg.init(
            manifest=manifest,
            soul=src_pkg.load_soul(),
            memory=src_pkg.load_memory(),
            agents_md=src_pkg.load_agents(),
        )
        self._daemon._load_agents_index()
        self._daemon._agents[cloned_id] = manifest.to_dict()
        self._daemon._agents[cloned_id]["id"] = cloned_id
        self._daemon._agents[cloned_id]["created_at"] = time.time()
        self._daemon._persist_agents_index()
        logger.info("agent.clone: src=%s cloned=%s", agent_id, cloned_id)
        return {"agent_id": cloned_id, "manifest": manifest.to_dict()}

    async def _handle_agent_get_api_endpoint(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        manifest = pkg.load_manifest()
        endpoint = f"http://localhost:{MLX_PORT}/v1/agents/{agent_id}/chat"
        logger.info("agent.get_api_endpoint: id=%s endpoint=%s", agent_id, endpoint)
        return {"agent_id": agent_id, "endpoint": endpoint, "status": manifest.status}

    async def _handle_agent_execute_stream(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        input_text = params.get("input", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}

        graph, manifest = await build_agent_adhoc_graph(self._daemon, agent_id, input_text)
        if graph is None:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}

        self._daemon.store.save_graph(graph)
        rt = self._daemon._get_runtime()

        # P3: same capability-tool sync as agent.execute (stream path).
        try:
            sync_agent_tools(rt, agent_id, manifest)
        except Exception:
            logger.exception("capability tool sync failed agent=%s", agent_id)

        # Audit P1-18: pass through per-agent max_iterations (same as agent.execute).
        agent_max_iter = manifest.max_iterations if manifest.max_iterations else None
        # Audit P2-5/P2-6/P0-3: agent.execute_stream also needs
        # registration/throttle/budget.
        _unreg = None
        try:
            _, _unreg = self._daemon.register_execution("agent_stream", agent_id)
        except Exception:
            pass
        sem = self._daemon.graph_semaphore
        budget = self._daemon.token_budget_ref

        events = []
        execution_id = f"exec-{int(time.time())}-{agent_id}"
        tool_calls_log = []
        knowledge_retrieved = []
        total_input_tokens = 0
        total_output_tokens = 0
        try:

            async def _agent_stream_run():
                nonlocal total_input_tokens, total_output_tokens
                async for event in rt.execute_graph_stream(
                    graph, input_text, max_iterations=agent_max_iter, token_budget=budget
                ):
                    ev_dict = event.to_dict() if hasattr(event, "to_dict") else {"type": str(event)}
                    events.append(ev_dict)
                    ev_type = ev_dict.get("type", "")
                    if ev_type == "TOOL_CALL":
                        tool_calls_log.append(ev_dict)
                    if ev_type == "TOOL_RESULT":
                        tool_calls_log.append(ev_dict)
                    if "token" in str(ev_type).lower():
                        total_input_tokens += ev_dict.get("input_tokens", 0)
                        total_output_tokens += ev_dict.get("output_tokens", 0)

            if sem is not None:
                async with sem:
                    logger.info("agent.execute_stream %s acquired concurrency slot", agent_id)
                    await _agent_stream_run()
            else:
                await _agent_stream_run()
        except Exception as e:
            logger.warning("agent.execute_stream runtime error: %s", e)
            return {
                "execution_id": execution_id,
                "agent_id": agent_id,
                "events": events,
                "status": "error",
                "streaming": False,
                "message": str(e),
                "tool_calls": tool_calls_log,
                "knowledge_retrieved": knowledge_retrieved,
                "input_tokens": total_input_tokens,
                "output_tokens": total_output_tokens,
            }
        finally:
            if _unreg is not None:
                _unreg()

        logger.info(
            "agent.execute_stream: id=%s events=%d tools=%d",
            agent_id,
            len(events),
            len(tool_calls_log),
        )
        # Audit P2-3: a single JSON-RPC response cannot truly stream (needs a WS
        # channel). Keep the batch return as fallback, explicitly mark
        # streaming=false, and point true-streaming callers at WS /ws/execute/{id}.
        return {
            "execution_id": execution_id,
            "agent_id": agent_id,
            "graph_id": graph.id,
            "events": events,
            "status": "completed",
            "streaming": False,
            "stream_channel": f"WS /ws/execute/{graph.id} (true per-token streaming)",
            "tool_calls": tool_calls_log,
            "knowledge_retrieved": knowledge_retrieved,
            "input_tokens": total_input_tokens,
            "output_tokens": total_output_tokens,
            "duration_ms": int(
                (events[-1].get("timestamp", 0) - events[0].get("timestamp", 0)) * 1000
            )
            if len(events) > 1
            else 0,
        }

    # ── Connector handlers ──

    async def _handle_agent_preview(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        manifest = pkg.load_manifest()
        rag_enabled = bool(manifest.knowledge_base_ids) or manifest.rag_strategy != "none"
        permissions = self._daemon._get_agent_permissions(agent_id, manifest)
        preview = {
            "agentId": agent_id,
            "name": manifest.name,
            "description": manifest.description,
            "avatar": manifest.style if manifest.style else "🤖",
            "tools": manifest.tools,
            "ragEnabled": rag_enabled,
            "permissions": permissions,
        }
        logger.info("agent.preview: agent_id=%s", agent_id)
        return {"preview": preview}

    async def _handle_agent_test_with_project(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        project_id = params.get("project_id", "")
        kb_id = params.get("kb_id", "")
        message = params.get("message", "")
        if not agent_id or not message:
            return {"status": "error", "message": "agent_id and message are required"}
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        manifest = pkg.load_manifest()
        override_kb = (
            kb_id
            if kb_id
            else (manifest.knowledge_base_ids[0] if manifest.knowledge_base_ids else "")
        )
        execute_params = {
            "agent_id": agent_id,
            "message": message,
            "knowledge_base_ids": [override_kb] if override_kb else manifest.knowledge_base_ids,
            "project_context": {
                "project_id": project_id,
                "kb_id": override_kb,
            },
        }
        result = await self._handle_agent_execute(execute_params)
        result["project_id"] = project_id
        result["kb_id"] = override_kb
        logger.info(
            "agent.test_with_project: agent=%s project=%s kb=%s",
            agent_id,
            project_id,
            override_kb,
        )
        return result

    def _get_agent_permissions(self, agent_id: str, manifest=None) -> dict:
        if manifest is None:
            from ..agent_package import AgentPackage

            pkg = AgentPackage(self._daemon._agent_dir(agent_id))
            if not pkg.exists:
                return {}
            manifest = pkg.load_manifest()
        agent_dir = self._daemon._agent_dir(agent_id)
        defn_path = os.path.join(agent_dir, "definition.json")
        if os.path.exists(defn_path):
            try:
                import json

                with open(defn_path) as f:
                    defn_data = json.load(f)
                perms = defn_data.get("permissions", {})
                if perms:
                    return perms
            except Exception:
                pass
        return {
            "readKnowledge": bool(manifest.knowledge_base_ids),
            "writeKnowledge": False,
            "deleteKnowledge": False,
            "executeCode": "code_execution" in manifest.tools,
            "accessNetwork": manifest.web_search_enabled,
        }

    async def _handle_agent_published_list(self, params: dict) -> dict:
        tracker = self._daemon._get_status_tracker()
        agents = tracker.list_published(self._daemon._agents)
        return {"agents": agents}

    async def _handle_agent_get_definition(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        tracker = self._daemon._get_status_tracker()
        manifest_data = self._daemon._agents.get(agent_id)
        if not manifest_data:
            self._daemon._load_agents_index()
            manifest_data = self._daemon._agents.get(agent_id)
        if not manifest_data:
            return {"status": "error", "message": f"Agent {agent_id} not found"}
        result = tracker.get_definition(manifest_data)
        return result

    async def _handle_agent_status(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        tracker = self._daemon._get_status_tracker()
        status = tracker.get_status(agent_id)
        return {
            "agent_id": agent_id,
            "status": status.to_dict() if hasattr(status, "to_dict") else status,
        }

    async def _handle_agent_history(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        limit = params.get("limit", 20)
        tracker = self._daemon._get_status_tracker()
        history = tracker.get_history(agent_id, limit=limit)
        return {
            "agent_id": agent_id,
            "history": [h.to_dict() if hasattr(h, "to_dict") else h for h in history],
        }

    # ── Agent Cowork handlers (#36, #37) ──

    async def _handle_agent_cowork_list(self, params: dict) -> dict:
        space_id = params.get("space_id", "")
        mgr = self._daemon._get_cowork_manager()
        agents = mgr.list_agents(space_id)
        return {"agents": agents}

    async def _handle_agent_cowork_add(self, params: dict) -> dict:
        space_id = params.get("space_id", "")
        agent_id = params.get("agent_id", "")
        role = params.get("role", "member")
        permission = params.get("permission", "all_member")
        mgr = self._daemon._get_cowork_manager()
        result = mgr.add_agent(space_id, agent_id, role=role, permission=permission)
        logger.info("agent.cowork.add: space=%s agent=%s", space_id, agent_id)
        return result

    async def _handle_agent_cowork_remove(self, params: dict) -> dict:
        space_id = params.get("space_id", "")
        agent_id = params.get("agent_id", "")
        mgr = self._daemon._get_cowork_manager()
        result = mgr.remove_agent(space_id, agent_id)
        logger.info("agent.cowork.remove: space=%s agent=%s", space_id, agent_id)
        return result

    async def _handle_agent_cowork_call(self, params: dict) -> dict:
        space_id = params.get("space_id", "")
        agent_id = params.get("agent_id", "")
        caller_id = params.get("caller_id", "")
        message = params.get("message", "")
        mgr = self._daemon._get_cowork_manager()
        result = await mgr.call_agent(space_id, agent_id, caller_id=caller_id, message=message)
        logger.info(
            "agent.cowork.call: space=%s agent=%s caller=%s",
            space_id,
            agent_id,
            caller_id,
        )
        return result

    async def _handle_agent_cowork_status(self, params: dict) -> dict:
        space_id = params.get("space_id", "")
        agent_id = params.get("agent_id", "")
        mgr = self._daemon._get_cowork_manager()
        status = mgr.get_agent_status(space_id, agent_id)
        return {"status": status}

    async def _handle_agent_context_inject(self, params: dict) -> dict:
        space_id = params.get("space_id", "")
        agent_id = params.get("agent_id", "")
        mode = params.get("mode", "recent_n")
        recent_n = params.get("recent_n", 10)
        mgr = self._daemon._get_cowork_manager()
        context = mgr.inject_context(space_id, agent_id, mode=mode, recent_n=recent_n)
        return {"context": context}

    async def _handle_agent_diff_review(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        fmt = params.get("format", "markdown")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        version_store = self._daemon._get_version_store()
        versions = version_store.list_versions(agent_id)
        entries = []
        for v in versions:
            v_dict = v.to_dict() if hasattr(v, "to_dict") else v
            entries.append(v_dict)
        markdown = ""
        if fmt == "markdown" and entries:
            lines = [f"# Diff Review: {agent_id}", ""]
            for e in entries:
                label = e.get("label", e.get("version_id", "unknown"))
                ts = e.get("created_at", "")
                lines.append(f"## {label} ({ts})")
                lines.append("")
                snapshot = e.get("snapshot_data", {})
                if isinstance(snapshot, dict):
                    for k, val in snapshot.items():
                        lines.append(f"- **{k}**: {val}")
                lines.append("")
            markdown = "\n".join(lines)
        return {"entries": entries, "markdown": markdown}

    async def _handle_permission_list(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if agent_id:
            perms = self._daemon._get_agent_permissions(agent_id)
            from ..agent_package import AgentPackage

            agent_dir = self._daemon._agent_dir(agent_id)
            pkg = AgentPackage(agent_dir)
            manifest = pkg.load_manifest() if pkg.exists else None
            tools_list = manifest.tools if manifest else []
            denied = []
            definition_path = os.path.join(agent_dir, "definition.json")
            if os.path.exists(definition_path):
                try:
                    import json

                    with open(definition_path) as f:
                        defn = json.load(f)
                    denied = defn.get("denied_tools", [])
                except Exception:
                    pass
            return {"permissions": perms, "denied_tools": denied, "tools": tools_list}
        import os as _os

        agents_dir = str(studio_home() / "agents")
        all_perms = []
        if _os.path.isdir(agents_dir):
            for name in _os.listdir(agents_dir):
                adir = _os.path.join(agents_dir, name)
                if os.path.isdir(adir):
                    p = self._daemon._get_agent_permissions(name)
                    p["agent_id"] = name
                    all_perms.append(p)
        return {"permissions": all_perms, "denied_tools": []}

    async def _handle_permission_update(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        tool = params.get("tool", "")
        level = params.get("level", "allow")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        import json

        definition_path = os.path.join(agent_dir, "definition.json")
        defn = {}
        if os.path.exists(definition_path):
            with open(definition_path) as f:
                defn = json.load(f)
        denied = defn.get("denied_tools", [])
        if level == "deny":
            if tool and tool not in denied:
                denied.append(tool)
        elif level == "allow":
            if tool in denied:
                denied.remove(tool)
        defn["denied_tools"] = denied
        with open(definition_path, "w") as f:
            json.dump(defn, f, indent=2, ensure_ascii=False)
        logger.info(
            "permission.update: agent=%s tool=%s level=%s denied=%s",
            agent_id,
            tool,
            level,
            denied,
        )
        return {"ok": True, "denied_tools": denied}

    # ── #289: agent snapshot / versions / restore_version ──

    def _agent_snapshot_data(self, agent_id: str) -> dict | None:
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return None
        manifest = pkg.load_manifest()
        data = manifest.to_dict()
        data["skills"] = pkg.list_skills()
        data["has_soul"] = bool(pkg.load_soul().strip())
        return data

    async def _handle_agent_snapshot(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        snapshot = self._agent_snapshot_data(agent_id)
        if snapshot is None:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        label = params.get("label", "")
        version_store = self._daemon._get_version_store()
        record = version_store.save_snapshot(agent_id, snapshot, label=label)
        logger.info("agent.snapshot: agent=%s version=%s", agent_id, record.version_id)
        return {"version_id": record.version_id, "snapshot": record.to_dict()}

    async def _handle_agent_versions(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return {"status": "error", "message": "agent_id parameter required"}
        version_store = self._daemon._get_version_store()
        records = version_store.list_versions(agent_id)
        entries = [r.to_dict() for r in records]
        logger.info("agent.versions: agent=%s count=%d", agent_id, len(entries))
        return {"versions": entries, "total": len(entries)}

    async def _handle_agent_restore_version(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        version_id = params.get("version_id", "")
        if not agent_id or not version_id:
            return {
                "status": "error",
                "message": "agent_id and version_id parameters required",
            }
        version_store = self._daemon._get_version_store()
        snapshot = version_store.restore_version(agent_id, version_id)
        if snapshot is None:
            return {
                "status": "error",
                "message": f"Version not found: {version_id} for agent {agent_id}",
            }
        from ..agent_package import AgentPackage

        agent_dir = self._daemon._agent_dir(agent_id)
        pkg = AgentPackage(agent_dir)
        if not pkg.exists:
            return {"status": "error", "message": f"Agent not found: {agent_id}"}
        manifest = pkg.load_manifest()
        if isinstance(snapshot, dict):
            for key in (
                "name",
                "model",
                "system_prompt",
                "temperature",
                "max_tokens",
                "safety_level",
                "description",
                "author",
                "version",
                "status",
                "version_int",
                "published_at",
                "knowledge_base_ids",
                "visibility",
                "rag_strategy",
                "web_search_enabled",
                "deep_research_enabled",
                "connector_ids",
                "style",
                "top_p",
                "context_window",
                "rate_limit_qps",
            ):
                if key in snapshot:
                    setattr(manifest, key, snapshot[key])
            if "tools" in snapshot:
                manifest.tools = snapshot["tools"]
            if "capabilities" in snapshot:
                manifest.capabilities = snapshot["capabilities"]
            if "tags" in snapshot:
                manifest.tags = snapshot["tags"]
        pkg.save_manifest(manifest)

        self._daemon._load_agents_index()
        if agent_id in self._daemon._agents:
            self._daemon._agents[agent_id].update(manifest.to_dict())
            self._daemon._persist_agents_index()

        logger.info("agent.restore_version: agent=%s version=%s", agent_id, version_id)
        result = manifest.to_dict()
        result["id"] = agent_id
        result["skills"] = pkg.list_skills()
        result["has_soul"] = bool(pkg.load_soul().strip())
        return {"restored": True, "agent": result}

    # ── #290: agent-scoped audit trail + session logs ──

    @staticmethod
    def _parse_date_bound(value: str, default: float) -> float:
        if not value:
            return default
        for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
            try:
                import datetime

                return datetime.datetime.strptime(value, fmt).timestamp()
            except (ValueError, TypeError):
                continue
        return default

    async def _handle_audit_trail(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        start_date = params.get("start_date", "")
        end_date = params.get("end_date", "")
        limit = int(params.get("limit", 100) or 100)
        audit = self._daemon._get_audit_logger()
        kwargs: dict = {"limit": limit}
        if agent_id:
            kwargs["resource_id"] = agent_id
        if start_date:
            kwargs["since"] = self._parse_date_bound(start_date, 0.0)
        if end_date:
            kwargs["until"] = self._parse_date_bound(end_date, time.time())
        result = audit.query_logs(**kwargs)
        entries = result.get("data", []) if isinstance(result, dict) else []
        logger.info("audit.trail: agent=%s entries=%d", agent_id, len(entries))
        return {"entries": entries, "total": len(entries)}

    async def _handle_session_logs(self, params: dict) -> dict:
        agent_id = params.get("agent_id", "")
        start_date = params.get("start_date", "")
        end_date = params.get("end_date", "")
        limit = int(params.get("limit", 100) or 100)
        tracker = self._daemon._get_status_tracker()
        history = tracker.get_history(agent_id, limit=limit) if agent_id else []
        entries = []
        since = self._parse_date_bound(start_date, 0.0)
        until = self._parse_date_bound(end_date, time.time())
        for h in history:
            hd = h.to_dict() if hasattr(h, "to_dict") else h
            started = hd.get("started_at", 0.0)
            if started and (started < since or started > until):
                continue
            entries.append(hd)
        logger.info("session.logs: agent=%s entries=%d", agent_id, len(entries))
        return {"sessions": entries, "total": len(entries)}
