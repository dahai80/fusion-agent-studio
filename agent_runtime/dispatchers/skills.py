"""Sub-dispatcher: SkillsDispatcher (PRD N5, issue #342)."""

from __future__ import annotations

import logging
from typing import Callable

from .base import SubDispatcher

logger = logging.getLogger(__name__)


class SkillsDispatcher(SubDispatcher):
    def get_handlers(self) -> dict[str, Callable]:
        return {
            "skills.list": self._handle_market_list,
            "skills.get": self._handle_get,
            "skills.register": self._handle_register,
            "skills.deprecate": self._handle_deprecate,
            "skills.load": self._handle_load,
            "skills.install": self._handle_install,
            "skills.delete": self._handle_delete,
            "skills.commands": self._handle_commands,
            "skills.invoke": self._handle_invoke,
            "skills.match": self._handle_match,
            "skills.sync_memory": self._handle_sync_memory,
            # Issue #696: trajectory-mined skill drafts (review-gated).
            "skills.mine_drafts": self._handle_mine_drafts,
            "skills.list_drafts": self._handle_list_drafts,
            "skills.review_draft": self._handle_review_draft,
        }

    def _draft_store(self):
        from ..skill_drafter import SkillDraftStore

        cached = getattr(self._daemon, "_skill_draft_store", None)
        if cached is None:
            cached = SkillDraftStore()
            self._daemon._skill_draft_store = cached
        return cached

    async def _handle_mine_drafts(self, params: dict) -> dict:
        # Issue #696: mining pass over recorded failure trajectories.
        from ..skill_drafter import TrajectoryMiner, draft_skill_md

        try:
            min_count = int(params.get("min_count", 2))
            limit = int(params.get("limit", 200))
        except (TypeError, ValueError):
            return {"status": "error", "message": "min_count and limit must be integers"}
        store = self._draft_store()
        miner = TrajectoryMiner(min_count=max(2, min_count), limit=max(1, limit))
        saved = []
        for candidate in miner.mine():
            content = draft_skill_md(candidate)
            saved.append(store.save(candidate, content))
        logger.info("skills.mine_drafts drafts=%d", len(saved))
        return {"status": "ok", "drafts": saved, "count": len(saved)}

    async def _handle_list_drafts(self, params: dict) -> dict:
        status = str(params.get("status", "") or "")
        drafts = self._draft_store().list_drafts(status=status)
        logger.info("skills.list_drafts status=%s count=%d", status or "all", len(drafts))
        return {"status": "ok", "drafts": drafts, "count": len(drafts)}

    async def _handle_review_draft(self, params: dict) -> dict:
        # Issue #696: approve validates the agentskills.io structure and
        # installs into the skills store; reject archives. Drafts stay
        # untrusted until a reviewer acts.
        name = str(params.get("name", "") or "")
        action = str(params.get("action", "") or "")
        reviewer = str(params.get("reviewer", "") or "")
        if not name or not action:
            return {"status": "error", "message": "name and action required"}
        out = self._draft_store().review(name, action, reviewer=reviewer)
        if out.get("status") == "published":
            self._plane().ensure("skill", name, origin="skill-drafter")
        if out.get("status") in ("not_found", "error"):
            return {
                "status": "error",
                "message": out.get("message", out.get("status")),
                "name": name,
            }
        logger.info("skills.review_draft name=%s action=%s out=%s", name, action, out.get("status"))
        return {"status": "ok", **out}

    def _store(self):
        from ..skills_store import SkillsStore

        cached = getattr(self._daemon, "_skills_store", None)
        if cached is None:
            cached = SkillsStore.with_project_dirs()
            self._daemon._skills_store = cached
        return cached

    async def _handle_commands(self, params: dict) -> dict:
        commands = self._store().commands()
        logger.info("skills.commands count=%d", len(commands))
        return {"status": "ok", "commands": commands}

    async def _admit_skill_invoke(self, name: str, values: dict) -> dict | None:
        # #476: skills.invoke runs arbitrary skill prompt content — must pass
        # the ToolFunnel admission chain (hooks -> permission -> budget),
        # same contract as MCP RPCs (N6 pattern in dispatchers/mcp.py).
        daemon = self._daemon
        get_runtime = getattr(daemon, "_get_runtime", None)
        if not callable(get_runtime):
            logger.warning("skills.invoke %s: daemon has no runtime, funnel skipped", name)
            return None
        runtime = get_runtime()
        funnel = getattr(runtime, "tool_funnel", None)
        if funnel is None:
            logger.warning("skills.invoke %s: runtime has no tool_funnel, funnel skipped", name)
            return None
        from ..context import AgentContext

        outcome = await funnel.admit(
            ctx=AgentContext(),
            tool_name="skill.invoke",
            args={"name": name, "params": values},
            node_label=f"skill:{name}",
        )
        if outcome.needs_approval:
            logger.warning("skill.invoke %s requires approval, RPC path has no approver", name)
            return {
                "status": "error",
                "message": f"skill.invoke requires approval ({outcome.reason})",
            }
        if not outcome.allowed:
            logger.warning(
                "skill.invoke %s blocked gate=%s reason=%s",
                name,
                outcome.blocked_by,
                outcome.reason,
            )
            return {
                "status": "error",
                "message": f"Blocked by {outcome.blocked_by}: {outcome.reason}",
            }
        return None

    def _persona_skill_check(self, params: dict, name: str) -> dict | None:
        # #482: when the caller passes agent_id, the persona skills declaration is
        # the whitelist - an agent declaring a skills list can only invoke skills
        # within that list.
        agent_id = str(params.get("agent_id", "") or "")
        if not agent_id:
            return None
        try:
            from ..persona import resolve_persona

            result = resolve_persona(
                agent_id=agent_id,
                tenant_id=str(params.get("tenant_id", "") or ""),
                team_id=str(params.get("team_id", "") or ""),
            )
            declared = (result.get("declarations") or {}).get("skills") or []
        except Exception as e:
            logger.warning("skills.invoke persona resolve failed agent=%s: %s", agent_id, e)
            return None
        if declared and name not in declared:
            logger.warning(
                "skills.invoke %s blocked by persona allowlist agent=%s allowed=%s",
                name,
                agent_id,
                declared,
            )
            return {
                "status": "error",
                "message": f"skill not in persona skills allowlist: {name}",
            }
        return None

    async def _handle_match(self, params: dict) -> dict:
        # #498: AgentSkills trigger matching — keyword substring on text +
        # fnmatch globs on path. Matched skills get their allowed-tools mapped
        # onto the runtime permission engine (role-scoped allow rules) so a
        # role="skill:<name>" execution is enforced there.
        text = str(params.get("text", "") or "")
        path = str(params.get("path", "") or "")
        engine = None
        get_runtime = getattr(self._daemon, "_get_runtime", None)
        if callable(get_runtime):
            engine = getattr(get_runtime(), "permission_engine", None)
        from ..skill_permissions import register_matched_skill_rules

        matched = register_matched_skill_rules(engine, self._store(), text=text, path=path)
        return {"status": "ok", "matched": matched, "count": len(matched)}

    async def _handle_invoke(self, params: dict) -> dict:
        name = str(params.get("name", "") or "")
        if not name:
            return {"status": "error", "message": "name required"}
        values = params.get("params") or params.get("arguments") or {}
        if not isinstance(values, dict):
            return {"status": "error", "message": "params must be an object"}
        blocked = self._persona_skill_check(params, name)
        if blocked is not None:
            return blocked
        blocked = await self._admit_skill_invoke(name, values)
        if blocked is not None:
            return blocked
        result = self._store().invoke_skill(name, values)
        if not result.get("ok"):
            return {"status": "error", **{k: v for k, v in result.items() if k != "ok"}}
        logger.info("skills.invoke name=%s prompt_len=%d", name, len(result.get("prompt", "")))
        return {"status": "ok", **{k: v for k, v in result.items() if k != "ok"}}

    def _plane(self):
        getter = getattr(self._daemon, "_get_protocol_plane", None)
        if getter is not None:
            return getter()
        from ..protocol_plane import ProtocolPlane

        plane = getattr(self._daemon, "_protocol_plane", None)
        if plane is None:
            plane = ProtocolPlane()
            self._daemon._protocol_plane = plane
        return plane

    async def _handle_list(self, params: dict) -> dict:
        skills = self._store().list_skills()
        # N17 #390: discovery syncs the skill layer onto the protocol plane.
        for skill in skills:
            self._plane().ensure("skill", skill["name"], origin="skills-store")
        logger.info("skills.list count=%d", len(skills))
        return {"status": "ok", "skills": skills}

    async def _handle_market_list(self, params: dict) -> dict:
        try:
            skills = self._store().search_skills(params.get("query", ""), params.get("tags"))
            for skill in skills:
                self._plane().ensure("skill", skill["name"], origin="skills-store")
            logger.info("skills.list query=%s count=%d", params.get("query", ""), len(skills))
            return {"status": "ok", "skills": skills, "count": len(skills)}
        except Exception as exc:
            logger.exception("skills.list failed")
            return {"status": "error", "code": "skills_persistence_failed", "message": str(exc)}

    async def _handle_get(self, params: dict) -> dict:
        try:
            skill = self._store().get_skill(params.get("skill_id"))
            if skill is None:
                return {
                    "status": "error",
                    "code": "skills_not_found",
                    "message": f"skill not found: {params.get('skill_id')}",
                }
            return {"status": "ok", "skill": skill}
        except ValueError as exc:
            return {"status": "error", "code": "skills_invalid_params", "message": str(exc)}
        except Exception as exc:
            logger.exception("skills.get failed")
            return {"status": "error", "code": "skills_persistence_failed", "message": str(exc)}

    async def _handle_register(self, params: dict) -> dict:
        try:
            skill = self._store().register_skill(
                params.get("skill_md"), str(params.get("source_agent", "") or "")
            )
            self._plane().ensure("skill", skill["name"], origin="skills-store")
            return {"status": "ok", "skill": skill}
        except ValueError as exc:
            return {"status": "error", "code": "skills_invalid_params", "message": str(exc)}
        except Exception as exc:
            logger.exception("skills.register failed")
            return {"status": "error", "code": "skills_persistence_failed", "message": str(exc)}

    async def _handle_deprecate(self, params: dict) -> dict:
        try:
            skill = self._store().deprecate_skill(params.get("skill_id"), params.get("reason"))
            return {"status": "ok", "skill": skill}
        except KeyError as exc:
            return {
                "status": "error",
                "code": "skills_not_found",
                "message": str(exc.args[0]) if exc.args else "skill not found",
            }
        except ValueError as exc:
            return {"status": "error", "code": "skills_invalid_params", "message": str(exc)}
        except Exception as exc:
            logger.exception("skills.deprecate failed")
            return {"status": "error", "code": "skills_persistence_failed", "message": str(exc)}

    async def _handle_load(self, params: dict) -> dict:
        name = str(params.get("name", ""))
        if not name:
            return {"status": "error", "message": "name required"}
        skill = self._store().load_skill(name)
        if skill is None:
            return {"status": "error", "message": f"skill not found: {name}"}
        logger.info("skills.load name=%s body_len=%d", name, len(skill["body"]))
        return {"status": "ok", "skill": skill}

    async def _handle_install(self, params: dict) -> dict:
        name = str(params.get("name", ""))
        content = params.get("content", "")
        if not name or not content:
            return {"status": "error", "message": "name and content required"}
        try:
            out = self._store().install_skill(name, str(content))
        except (ValueError, OSError) as e:
            return {"status": "error", "message": str(e)}
        self._plane().ensure("skill", out["name"], origin="skills-store")
        logger.info("skills.install name=%s", out["name"])
        return {"status": "ok", **out}

    async def _handle_delete(self, params: dict) -> dict:
        name = str(params.get("name", ""))
        if not name:
            return {"status": "error", "message": "name required"}
        try:
            ok = self._store().uninstall_skill(name)
        except ValueError as exc:
            return {"status": "error", "code": "skills_invalid_params", "message": str(exc)}
        except Exception as exc:
            logger.exception("skills.delete failed name=%s", name)
            return {"status": "error", "code": "skills_persistence_failed", "message": str(exc)}
        if not ok:
            return {"status": "error", "message": f"skill not found: {name}"}
        self._plane().unregister("skill", name)
        logger.info("skills.delete name=%s", name)
        return {"status": "ok", "name": name}

    async def _handle_sync_memory(self, params: dict) -> dict:
        # Issue #681: pull fusion-memory v1.8.0 export_skills and install each
        # SKILL.md into the skills store. target=project writes the project
        # skills dir; the producer's redact gate already sanitized content.
        from ..memory_skill_sync import sync_memory_skills

        res = await sync_memory_skills(
            limit=params.get("limit", 20),
            namespace=str(params.get("namespace", "") or ""),
            namespace_key=str(params.get("namespace_key", "") or ""),
            target=str(params.get("target", "user") or "user"),
            project_root=str(params.get("project_root", "") or ""),
            base_url=str(params.get("base_url", "") or ""),
            token=str(params.get("token", "") or ""),
        )
        if res.get("status") == "ok":
            for row in res.get("synced", []):
                self._plane().ensure("skill", row["name"], origin="fusion-memory")
        logger.info("skills.sync_memory status=%s count=%s", res.get("status"), res.get("count"))
        return res
