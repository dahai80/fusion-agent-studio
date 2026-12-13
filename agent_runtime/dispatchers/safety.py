"""Sub-dispatcher: SafetyDispatcher."""

from __future__ import annotations

import logging
from typing import Callable

from .base import SubDispatcher

logger = logging.getLogger(__name__)


class SafetyDispatcher(SubDispatcher):
    def get_handlers(self) -> dict[str, Callable]:
        return {
            "safety.check": self._handle_safety_check,
            "safety.evaluate_action": self._handle_safety_evaluate_action,
            "safety.approve_action": self._handle_safety_approve_action,
            "safety.reject_action": self._handle_safety_reject_action,
            "safety.get_pending_actions": self._handle_safety_get_pending_actions,
            "safety.add_policy": self._handle_safety_add_policy,
            "safety.approve": self._handle_safety_approve,
            "safety.reject": self._handle_safety_reject,
            "safety.classify_action": self._handle_safety_classify_action,
            "safety.set_auto_mode": self._handle_safety_set_auto_mode,
            "safety.set_network_policy": self._handle_safety_set_network_policy,
            "safety.get_network_policy": self._handle_safety_get_network_policy,
            # #557 HiTL: answer a pending human_input node on the runtime
            "human_input.respond": self._handle_human_input_respond,
            "human_input.list_pending": self._handle_human_input_list_pending,
        }

    async def _handle_human_input_respond(self, params: dict) -> dict:
        """#557: resolve a pending human_input future (approve/reject/edit-input)."""
        input_id = params.get("input_id", "")
        if not input_id:
            return {"status": "error", "message": "input_id required"}
        runtime = self._daemon._runtime
        if not runtime or not hasattr(runtime, "resolve_human_input"):
            return {"status": "error", "message": "no runtime with human_input support"}
        decision = {
            "approved": bool(params.get("approved", True)),
            "value": params.get("value", ""),
            "reason": params.get("reason", ""),
        }
        ok = runtime.resolve_human_input(input_id, decision)
        logger.info("human_input.respond input_id=%s ok=%s", input_id, ok)
        return {"status": "ok" if ok else "not_found", "input_id": input_id}

    async def _handle_human_input_list_pending(self, params: dict) -> dict:
        """#557: list human_input nodes awaiting a decision."""
        runtime = self._daemon._runtime
        if not runtime or not hasattr(runtime, "pending_human_inputs"):
            return {"inputs": []}
        return {"inputs": runtime.pending_human_inputs()}

    async def _handle_safety_check(self, params: dict) -> dict:
        content = params.get("content", "")
        if not content:
            return {"status": "error", "message": "content parameter required"}
        guard = self._daemon._get_safety()
        verdict = guard.check(content, context=params.get("context", ""))
        return {"verdict": verdict.to_dict()}

    async def _handle_safety_evaluate_action(self, params: dict) -> dict:
        category = params.get("category", "")
        if not category:
            return {"status": "error", "message": "category parameter required"}
        guard = self._daemon._get_safety()
        verdict = guard.evaluate_action(
            category=category,
            content=params.get("content", ""),
            context=params.get("context", ""),
        )
        return {"verdict": verdict.to_dict()}

    async def _handle_safety_approve_action(self, params: dict) -> dict:
        action_id = params.get("action_id", "")
        if not action_id:
            return {"status": "error", "message": "action_id parameter required"}
        guard = self._daemon._get_safety()
        # #685: approver recorded on the persisted intervention record.
        ok = guard.approve_action(action_id, approver=str(params.get("approver", "") or ""))
        return {"approved": ok}

    async def _handle_safety_reject_action(self, params: dict) -> dict:
        action_id = params.get("action_id", "")
        if not action_id:
            return {"status": "error", "message": "action_id parameter required"}
        guard = self._daemon._get_safety()
        ok = guard.reject_action(action_id, approver=str(params.get("approver", "") or ""))
        return {"rejected": ok}

    async def _handle_safety_get_pending_actions(self, params: dict) -> dict:
        guard = self._daemon._get_safety()
        actions = guard.get_pending_actions()
        return {"actions": actions}

    async def _handle_safety_add_policy(self, params: dict) -> dict:
        from ..safety import SafetyLevel, SafetyPolicy

        category = params.get("category", "")
        if not category:
            return {"status": "error", "message": "category parameter required"}
        level_str = params.get("default_level", "L2")
        try:
            level = SafetyLevel(level_str)
        except ValueError:
            level = SafetyLevel.L2
        policy = SafetyPolicy(
            category=category,
            description=params.get("description", ""),
            default_level=level,
            requires_diff=params.get("requires_diff", False),
        )
        guard = self._daemon._get_safety()
        guard.add_policy(policy)
        logger.info("safety.add_policy: category=%s level=%s", category, level_str)
        return {"added": True, "category": category}

    # ── Template handlers ──
    # Audit P2/dim1: safety.approve/reject cold start. After P0-1, futures register
    # via the shared safety_gateway._pending_approvals (including parallel-branch
    # sub-runtimes, which share the parent's gateway). Prefer resolving via the
    # runtime (resolve + reap); fall back to direct gateway resolution on failure.

    async def _handle_safety_approve(self, params: dict) -> dict:
        action_id = params.get("action_id", "")
        if not action_id:
            return {"status": "error", "message": "action_id required"}
        # Approval memory ("don't ask again"): optional remember scope. The
        # runtime materializes a narrow allow rule (exact tool + exact scalar
        # params) before resolving — session = graph layer, forever = global
        # layer persisted to permissions.json.
        remember = str(params.get("remember", "") or "").strip().lower() or None
        if remember is not None and remember not in ("session", "forever"):
            return {"status": "error", "message": "remember must be 'session' or 'forever'"}
        ok = False
        if self._daemon._runtime and hasattr(self._daemon._runtime, "approve_action"):
            ok = self._daemon._runtime.approve_action(action_id, remember=remember)
        if not ok:
            guard = self._daemon._get_safety()
            ok = guard.approve_action(action_id)
            logger.info("safety.approve gateway fallback: action_id=%s ok=%s", action_id, ok)
        return {"status": "ok" if ok else "not_found", "action_id": action_id}

    async def _handle_safety_reject(self, params: dict) -> dict:
        action_id = params.get("action_id", "")
        if not action_id:
            return {"status": "error", "message": "action_id required"}
        ok = False
        if self._daemon._runtime and hasattr(self._daemon._runtime, "reject_action"):
            ok = self._daemon._runtime.reject_action(action_id)
        if not ok:
            guard = self._daemon._get_safety()
            ok = guard.reject_action(action_id)
            logger.info("safety.reject gateway fallback: action_id=%s ok=%s", action_id, ok)
        return {"status": "ok" if ok else "not_found", "action_id": action_id}

    # ── WebSocket Streaming ──

    async def _handle_safety_classify_action(self, params: dict) -> dict:
        gateway = (
            self._daemon._safety if self._daemon._safety else self._daemon._get_runtime()._safety
        )
        action = params.get("action", "")
        context = params.get("context", "")
        result = gateway.classify_action(action, context)
        return result

    async def _handle_safety_set_auto_mode(self, params: dict) -> dict:
        gateway = (
            self._daemon._safety if self._daemon._safety else self._daemon._get_runtime()._safety
        )
        enabled = params.get("enabled", True)
        threshold = params.get("threshold", 0.2)
        gateway.set_auto_mode(enabled, threshold)
        return {"auto_mode": enabled, "threshold": threshold}

    async def _handle_safety_set_network_policy(self, params: dict) -> dict:
        gateway = (
            self._daemon._safety if self._daemon._safety else self._daemon._get_runtime()._safety
        )
        gateway.set_network_policy(params)
        return {"set": True}

    async def _handle_safety_get_network_policy(self, params: dict) -> dict:
        gateway = (
            self._daemon._safety if self._daemon._safety else self._daemon._get_runtime()._safety
        )
        return gateway.get_network_policy()
