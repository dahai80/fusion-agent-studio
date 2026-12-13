"""Approval memory — "don't ask again" materializes a narrow allow rule.

Previously every approval was one-shot: the future resolved once and the next
identical tool call asked again. approve_action(remember="session"|"forever")
now materializes a PermissionRule from the pending record — exact tool name +
exact scalar param values, deny-first semantics untouched. session = graph
layer (engine lifetime); forever = global layer persisted to
~/.fusion-agent-studio/permissions.json.
"""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from agent_runtime._runtime_safety import _REMEMBER_SCOPES
from agent_runtime.runtime import AgentRuntime
from agent_runtime.safety import SafetyGateway


def _has_param_patterns() -> bool:
    # fusion-harness <0.42 (the declared dependency range) predates
    # PermissionRule.param_patterns (#238) — the materialized rule then
    # narrows by tool only. Capability-gate the param-dimension assertions.
    from agent_runtime.permissions import PermissionRule

    return "param_patterns" in {f.name for f in dataclasses.fields(PermissionRule)}


requires_param_patterns = pytest.mark.skipif(
    not _has_param_patterns(),
    reason="fusion-harness <0.42 lacks PermissionRule.param_patterns (#238)",
)


class _FutureGateway(SafetyGateway):
    """SafetyGateway pre-loaded with a pending approval record, as
    _await_safety_approval registers it."""

    def __init__(self, action_id, tool_name, params):
        super().__init__(level=__import__(
            "agent_runtime.safety", fromlist=["SafetyLevel"]
        ).SafetyLevel.L2)
        # Bypass the guard delegation: without fusion_guard installed the
        # backend confirms fail-closed and approve_action never reaches the
        # local record. The approval-memory path under test is the local one.
        self._guard_backend = None
        self._pending_action_approvals[action_id] = {
            "category": "code_edit",
            "content": "needs approval",
            "level": "L2",
            "status": "pending",
            "tool_name": tool_name,
            "params": params,
        }
        loop = asyncio.get_running_loop()
        self._pending_approvals[action_id] = loop.create_future()


def _runtime_with_pending(action_id, tool_name="file_write", params=None):
    gw = _FutureGateway(action_id, tool_name, params or {})
    rt = AgentRuntime(safety_gateway=gw)
    return rt, gw


class TestApprovalMemory:
    @pytest.mark.asyncio
    @requires_param_patterns
    async def test_session_remember_adds_graph_rule_and_resolves(self):
        rt, gw = _runtime_with_pending(
            "act-1", tool_name="file_write", params={"path": "/tmp/a.txt", "content": "hi"}
        )
        fut = gw._pending_approvals["act-1"]
        ok = rt.approve_action("act-1", remember="session")
        assert ok is True
        assert fut.done() and fut.result() is True
        engine = rt.permission_engine
        # Rule exists at graph layer, allows exactly this tool.
        rules = list(engine._rules_by_layer.get("graph", []))
        allow = [r for r in rules if r.action == "allow" and r.tool == "file_write"]
        assert allow, "no allow rule materialized"
        rule = allow[0]
        # Narrow: exact escaped param values, per-key.
        assert rule.param_patterns["path"] == [r"/tmp/a\.txt"]
        assert rule.param_patterns["content"] == ["hi"]

    @pytest.mark.asyncio
    async def test_remembered_rule_passes_identical_call_without_ask(self):
        rt, gw = _runtime_with_pending(
            "act-2", tool_name="file_write", params={"path": "/tmp/a.txt"}
        )
        assert rt.approve_action("act-2", remember="session") is True
        decision = rt.permission_engine.evaluate("file_write", {"path": "/tmp/a.txt"})
        assert decision.decision == "allow", decision.decision

    @pytest.mark.asyncio
    @requires_param_patterns
    async def test_remembered_rule_does_not_broaden_to_other_params(self):
        rt, gw = _runtime_with_pending(
            "act-3", tool_name="file_write", params={"path": "/tmp/a.txt"}
        )
        assert rt.approve_action("act-3", remember="session") is True
        # Different path value -> the remembered rule must not match -> ask.
        decision = rt.permission_engine.evaluate("file_write", {"path": "/etc/passwd"})
        assert decision.decision != "allow", decision.decision

    @pytest.mark.asyncio
    async def test_forever_persists_to_file(self, monkeypatch):
        rt, gw = _runtime_with_pending("act-4", tool_name="git_push", params={"remote": "origin"})
        saved = {}
        orig_save = rt.permission_engine.save_to_file

        def spy_save(path=None):
            saved["called"] = True
            return orig_save(path)

        monkeypatch.setattr(rt.permission_engine, "save_to_file", spy_save)
        assert rt.approve_action("act-4", remember="forever") is True
        assert saved.get("called") is True
        rules = list(rt.permission_engine._rules_by_layer.get("global", []))
        assert any(r.action == "allow" and r.tool == "git_push" for r in rules)

    @pytest.mark.asyncio
    async def test_plain_approve_still_one_shot(self):
        rt, gw = _runtime_with_pending("act-5", tool_name="file_write", params={})
        assert rt.approve_action("act-5") is True
        rules = list(rt.permission_engine._rules_by_layer.get("graph", []))
        assert not [r for r in rules if r.action == "allow"], "no rule without remember"

    @pytest.mark.asyncio
    async def test_invalid_scope_is_ignored_but_approve_proceeds(self):
        rt, gw = _runtime_with_pending("act-6", tool_name="file_write", params={})
        assert rt.approve_action("act-6", remember="always_all") is True
        for layer in ("graph", "global"):
            rules = list(rt.permission_engine._rules_by_layer.get(layer, []))
            # Filter by tool: other tests in this session may have persisted
            # forever-rules that later engines legitimately load back.
            assert not [r for r in rules if r.action == "allow" and r.tool == "file_write"]

    @pytest.mark.asyncio
    async def test_record_without_tool_name_degrades_gracefully(self):
        # L3 gateway-registered actions carry no tool_name — remember must
        # degrade to a plain approval, never invent a broad rule.
        gw = _FutureGateway("act-7", tool_name="", params={})
        del gw._pending_action_approvals["act-7"]["tool_name"]
        rt = AgentRuntime(safety_gateway=gw)
        assert rt.approve_action("act-7", remember="forever") is True
        rules = list(rt.permission_engine._rules_by_layer.get("global", []))
        assert not [r for r in rules if r.action == "allow" and "act-7" in r.description]

    @pytest.mark.asyncio
    async def test_deny_first_untouched(self):
        # A remembered allow must never override an explicit deny rule.
        from agent_runtime.permissions import PermissionRule

        rt, gw = _runtime_with_pending("act-8", tool_name="terminal", params={"command": "ls"})
        rt.permission_engine.add_rule(
            PermissionRule(action="deny", tool="terminal"), layer="graph"
        )
        assert rt.approve_action("act-8", remember="session") is True
        decision = rt.permission_engine.evaluate("terminal", {"command": "ls"})
        assert decision.decision == "deny", decision.decision


class TestApprovalMemorySurface:
    def test_scopes_constant(self):
        assert _REMEMBER_SCOPES == ("session", "forever")

    def test_pending_card_advertises_remember_options(self):
        from agent_runtime.permission_cards import build_card

        card = build_card(
            {"action_id": "a1", "category": "code_edit", "status": "pending", "content": "x"}
        )
        assert card["remember_options"] == ["session", "forever"]
        resolved = build_card(
            {"action_id": "a2", "category": "code_edit", "status": "approved", "content": "x"}
        )
        assert "remember_options" not in resolved

    def test_dispatcher_validates_remember_scope(self):
        from agent_runtime.dispatchers.safety import SafetyDispatcher

        class _FakeDaemon:
            _runtime = None

            def _get_safety(self):
                raise AssertionError("fallback must not be reached for invalid scope")

        dispatcher = SafetyDispatcher(_FakeDaemon())
        result = asyncio.run(
            dispatcher._handle_safety_approve({"action_id": "a", "remember": "always"})
        )
        assert result["status"] == "error"
        assert "session" in result["message"] and "forever" in result["message"]
