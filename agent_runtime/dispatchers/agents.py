from __future__ import annotations

import logging
from typing import Callable

from .base import SubDispatcher

logger = logging.getLogger(__name__)


class AgentsDispatcher(SubDispatcher):
    def get_handlers(self) -> dict[str, Callable]:
        return {
            "agents.list": self._handle_list,
            "agents.get": self._handle_get,
            "agents.register": self._handle_register,
            "agents.unregister": self._handle_unregister,
            "agents.memory.list": self._handle_memory_list,
            "agents.memory.append": self._handle_memory_append,
            "agents.skills.list": self._handle_skills_list,
            "agents.skills.register": self._handle_skills_register,
        }

    def _store(self):
        cached = getattr(self._daemon, "_persistent_agent_store", None)
        if cached is None:
            from ..persistent_agents import PersistentAgentStore

            cached = PersistentAgentStore()
            self._daemon._persistent_agent_store = cached
        return cached

    def _global_skill_store(self):
        from .skills import SkillsDispatcher

        return SkillsDispatcher(self._daemon)._store()

    @staticmethod
    def _error(code: str, message: str) -> dict:
        logger.warning("agents RPC error code=%s message=%s", code, message)
        return {"status": "error", "code": code, "message": message}

    @classmethod
    def _failure(cls, exc: Exception, action: str) -> dict:
        if isinstance(exc, ValueError):
            return cls._error("agents_invalid_params", str(exc))
        if isinstance(exc, KeyError):
            return cls._error("agents_not_found", str(exc.args[0]) if exc.args else action)
        logger.exception("agents %s failed", action)
        return cls._error("agents_persistence_failed", f"{action}: {exc}")

    async def _handle_list(self, params: dict) -> dict:
        try:
            agents = self._store().list()
            return {"status": "ok", "agents": agents, "count": len(agents)}
        except Exception as exc:
            return self._failure(exc, "agents.list")

    async def _handle_get(self, params: dict) -> dict:
        try:
            return {"status": "ok", "agent": self._store().get(params.get("id"))}
        except Exception as exc:
            return self._failure(exc, "agents.get")

    async def _handle_register(self, params: dict) -> dict:
        try:
            agent = self._store().register(params.get("definition"))
            return {"status": "ok", "agent": agent}
        except Exception as exc:
            return self._failure(exc, "agents.register")

    async def _handle_unregister(self, params: dict) -> dict:
        try:
            self._store().unregister(params.get("id"), index_store=self._global_skill_store())
            return {"status": "ok", "id": params.get("id"), "removed": True}
        except Exception as exc:
            return self._failure(exc, "agents.unregister")

    async def _handle_memory_list(self, params: dict) -> dict:
        try:
            entries = self._store().list_memories(
                params.get("id"), params.get("query", ""), params.get("top_k", 5)
            )
            return {"status": "ok", "entries": entries, "count": len(entries)}
        except Exception as exc:
            return self._failure(exc, "agents.memory.list")

    async def _handle_memory_append(self, params: dict) -> dict:
        try:
            entry = self._store().append_memory(params.get("id"), params.get("lesson"))
            return {"status": "ok", "entry": entry}
        except Exception as exc:
            return self._failure(exc, "agents.memory.append")

    async def _handle_skills_list(self, params: dict) -> dict:
        try:
            skills = self._store().skill_store(params.get("id")).list_skills()
            return {"status": "ok", "skills": skills, "count": len(skills)}
        except Exception as exc:
            return self._failure(exc, "agents.skills.list")

    async def _handle_skills_register(self, params: dict) -> dict:
        try:
            skill = self._store().register_skill(
                params.get("id"), params.get("skill_md"), index_store=self._global_skill_store()
            )
            return {"status": "ok", "skill": skill}
        except Exception as exc:
            from ..skills_store import SkillValidationError

            if isinstance(exc, SkillValidationError):
                return self._error("agents_invalid_params", str(exc))
            return self._failure(exc, "agents.skills.register")
