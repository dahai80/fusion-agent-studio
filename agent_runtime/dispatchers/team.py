"""Sub-dispatcher: TeamDispatcher."""

from __future__ import annotations

import logging
from typing import Callable

from .base import SubDispatcher

logger = logging.getLogger(__name__)


class TeamDispatcher(SubDispatcher):
    def get_handlers(self) -> dict[str, Callable]:
        return {
            "team.swarm_register": self._handle_team_swarm_register,
            "team.swarm_agents": self._handle_team_swarm_agents,
            "team.swarm_delegate": self._handle_team_swarm_delegate,
            "team.swarm_handoff": self._handle_team_swarm_handoff,
            "team.swarm_evaluate": self._handle_team_swarm_evaluate,
            "team.swarm_escalate": self._handle_team_swarm_escalate,
            "team.swarm_stats": self._handle_team_swarm_stats,
            "team.plaza_create": self._handle_team_plaza_create,
            "team.plaza_broadcast": self._handle_team_plaza_broadcast,
            "team.plaza_messages": self._handle_team_plaza_messages,
            "team.plaza_channels": self._handle_team_plaza_channels,
            "team.plaza_break_in": self._handle_team_plaza_break_in,
            "team.plaza_circuit": self._handle_team_plaza_circuit,
            "team.fmp_register": self._handle_team_fmp_register,
            "team.fmp_send": self._handle_team_fmp_send,
            "team.fmp_stats": self._handle_team_fmp_stats,
            "team.orchestrate": self._handle_team_orchestrate,
            "team.set_limits": self._handle_team_set_limits,
            "team.get_limits": self._handle_team_get_limits,
            "team.health": self._handle_team_health,
            # #389: durable roster + mailbox (survive restarts).
            "team.roster_register": self._handle_team_roster_register,
            "team.roster_list": self._handle_team_roster_list,
            "team.roster_status": self._handle_team_roster_status,
            "team.mailbox_send": self._handle_team_mailbox_send,
            "team.mailbox_broadcast": self._handle_team_mailbox_broadcast,
            "team.mailbox_inbox": self._handle_team_mailbox_inbox,
            "team.mailbox_ack": self._handle_team_mailbox_ack,
            "team.mailbox_stats": self._handle_team_mailbox_stats,
            # #457: autonomous inbox consumer observability.
            "team.inbox_metrics": self._handle_team_inbox_metrics,
        }

    async def _handle_team_inbox_metrics(self, params: dict) -> dict:
        consumer = getattr(self._daemon, "_inbox_consumer", None)
        if consumer is None:
            return {"active": False, "reason": "inbox consumer not started"}
        return {"active": True, **consumer.stats()}

    def _roster(self):
        if getattr(self, "_roster_store", None) is None:
            from ..durable_roster import DurableRoster

            self._roster_store = DurableRoster()
        return self._roster_store

    def _mailbox(self):
        if getattr(self, "_mailbox_store", None) is None:
            from ..durable_roster import Mailbox

            self._mailbox_store = Mailbox()
        return self._mailbox_store

    async def _handle_team_roster_register(self, params: dict) -> dict:
        result = self._roster().register(
            params.get("agent_id", ""),
            name=params.get("name", ""),
            team=params.get("team", ""),
            capabilities=params.get("capabilities") or [],
            status=params.get("status", "idle"),
            graph_id=params.get("graph_id", ""),
            autonomous_inbox=bool(params.get("autonomous_inbox", False)),
        )
        # #945: normalize envelope so callers can gate on status:ok.
        if isinstance(result, dict):
            result.setdefault("status", "ok")
            result.setdefault("ok", True)
        return result

    async def _handle_team_roster_list(self, params: dict) -> dict:
        agents = self._roster().list(params.get("team", ""))
        # #421: file-based agent definitions appear in the team roster even
        # when no durable roster row exists yet (spawnability preview).
        known = {a.get("agent_id") for a in agents}
        try:
            from ..subagent_defs import get_definition_registry

            for definition in get_definition_registry().list():
                agent_id = f"def:{definition['name']}"
                if agent_id in known:
                    continue
                agents.append(
                    {
                        "agent_id": agent_id,
                        "name": definition.get("name", ""),
                        "team": "",
                        "capabilities": list(definition.get("tools") or []),
                        "status": "defined",
                        "source": definition.get("source", ""),
                    }
                )
        except Exception as e:
            logger.warning("roster definition merge failed: %s", e)
        return {"agents": agents}

    async def _handle_team_roster_status(self, params: dict) -> dict:
        ok = self._roster().set_status(params.get("agent_id", ""), params.get("status", "idle"))
        return {"ok": ok}

    async def _handle_team_mailbox_send(self, params: dict) -> dict:
        msg = self._mailbox().send(
            sender=params.get("sender", ""),
            recipient=params.get("recipient", ""),
            body=params.get("body", ""),
            kind=params.get("kind", "message"),
            team=params.get("team", ""),
        )
        await self._fire_team_message(
            kind="mailbox",
            sender=params.get("sender", ""),
            recipient=params.get("recipient", ""),
            content=str(params.get("body", ""))[:500],
        )
        return {"message": msg}

    async def _handle_team_mailbox_broadcast(self, params: dict) -> dict:
        msgs = self._mailbox().broadcast(
            sender=params.get("sender", ""),
            team=params.get("team", ""),
            body=params.get("body", ""),
        )
        return {"messages": msgs, "count": len(msgs)}

    async def _handle_team_mailbox_inbox(self, params: dict) -> dict:
        msgs = self._mailbox().inbox(
            params.get("recipient", ""),
            unread_only=bool(params.get("unread_only", True)),
            limit=int(params.get("limit", 100)),
        )
        return {"messages": msgs, "count": len(msgs)}

    async def _handle_team_mailbox_ack(self, params: dict) -> dict:
        ok = self._mailbox().ack(params.get("recipient", ""), params.get("message_id", ""))
        return {"ok": ok}

    async def _handle_team_mailbox_stats(self, params: dict) -> dict:
        return self._mailbox().stats()

    async def _fire_team_message(
        self, kind: str, sender: str = "", content: str = "", **extra
    ) -> None:
        # N8 #391: TEAM_MESSAGE hook — observe inter-agent traffic without
        # blocking the dispatcher (hook failures are logged, never raised).
        get_hooks = getattr(self._daemon, "_get_hooks", None)
        if get_hooks is None:
            return
        try:
            hooks = get_hooks()
            await hooks.fire(
                "TEAM_MESSAGE",
                {"kind": kind, "sender": sender, "content": content, **extra},
            )
        except Exception as e:
            logger.warning("team message hook error kind=%s err=%s", kind, e)

    async def _handle_team_swarm_register(self, params: dict) -> dict:
        from ..swarm_router import SwarmAgent

        swarm = self._daemon._get_swarm()
        agent = SwarmAgent(
            id=params.get("id", ""),
            name=params.get("name", ""),
            capabilities=params.get("capabilities", []),
            handoff_targets=params.get("handoff_targets", []),
            max_hops=params.get("max_hops", 3),
        )
        swarm.register_agent(agent)
        return {"ok": True, "agent": self._daemon._serialize(agent)}

    async def _handle_team_swarm_agents(self, params: dict) -> dict:
        swarm = self._daemon._get_swarm()
        return {"agents": [self._daemon._serialize(a) for a in swarm._agents.values()]}

    async def _handle_team_swarm_delegate(self, params: dict) -> dict:
        swarm = self._daemon._get_swarm()
        delegation = swarm.delegate(
            params["delegator_id"],
            params.get("task", ""),
            capability=params.get("capability", ""),
            deliverable=params.get("deliverable", ""),
        )
        return {"delegation": self._daemon._serialize(delegation)}

    async def _handle_team_swarm_handoff(self, params: dict) -> dict:
        from ..swarm_router import HandoffContext

        swarm = self._daemon._get_swarm()
        ctx = HandoffContext(
            conversation=params.get("conversation", []),
            hop_count=params.get("hop_count", 0),
            task_id=params.get("task_id", ""),
        )
        new_ctx = swarm.handoff(params["from_id"], params["to_id"], ctx)
        return {"context": self._daemon._serialize(new_ctx)}

    async def _handle_team_swarm_evaluate(self, params: dict) -> dict:
        swarm = self._daemon._get_swarm()
        delegation = swarm.evaluate(params["delegation_id"], params.get("result", {}))
        return {"delegation": self._daemon._serialize(delegation)}

    async def _handle_team_swarm_escalate(self, params: dict) -> dict:
        swarm = self._daemon._get_swarm()
        delegation = swarm.escalate(params["delegation_id"], reason=params.get("reason", ""))
        return {"delegation": self._daemon._serialize(delegation)}

    async def _handle_team_swarm_stats(self, params: dict) -> dict:
        swarm = self._daemon._get_swarm()
        return {
            "agents": len(swarm._agents),
            "delegations": len(swarm._delegations),
            "handoff_log": len(swarm._handoff_log),
            "fmp_sent": swarm.fmp._stats["sent"],
        }

    async def _handle_team_plaza_create(self, params: dict) -> dict:
        plaza = self._daemon._get_plaza()
        ch = plaza.create_channel(params["name"], params.get("participants", []))
        return {"channel": ch.name, "participants": ch.participants}

    async def _handle_team_plaza_broadcast(self, params: dict) -> dict:
        plaza = self._daemon._get_plaza()
        msg = plaza.broadcast(
            params["channel"],
            params["sender"],
            params.get("content", ""),
            mentions=params.get("mentions"),
        )
        await self._fire_team_message(
            kind="broadcast",
            channel=params["channel"],
            sender=params["sender"],
            content=params.get("content", ""),
        )
        return {"message": self._daemon._serialize(msg)}

    async def _handle_team_plaza_messages(self, params: dict) -> dict:
        plaza = self._daemon._get_plaza()
        msgs = plaza._messages.get(params["channel"], [])
        return {"messages": [self._daemon._serialize(m) for m in msgs]}

    async def _handle_team_plaza_channels(self, params: dict) -> dict:
        plaza = self._daemon._get_plaza()
        return {"channels": [ch.name for ch in plaza.list_channels()]}

    async def _handle_team_plaza_break_in(self, params: dict) -> dict:
        plaza = self._daemon._get_plaza()
        msg = plaza.human_break_in(params["channel"], params.get("content", ""))
        return {"message": self._daemon._serialize(msg)}

    async def _handle_team_plaza_circuit(self, params: dict) -> dict:
        plaza = self._daemon._get_plaza()
        return {"tripped": plaza.check_circuit_breaker(params["channel"])}

    async def _handle_team_fmp_register(self, params: dict) -> dict:
        from ..fmp_router import AgentInfo

        fmp = self._daemon._get_fmp()
        fmp.register_agent(
            AgentInfo(
                id=params.get("id", ""),
                name=params.get("name", ""),
                capabilities=params.get("capabilities", []),
            )
        )
        return {"ok": True}

    async def _handle_team_fmp_send(self, params: dict) -> dict:
        fmp = self._daemon._get_fmp()
        msg = fmp.send(
            recipient=params.get("recipient", ""),
            message_type=params.get("message_type", "request"),
            payload=params.get("payload"),
            mention_targets=params.get("mention_targets"),
            priority=params.get("priority", 5),
            round_number=params.get("round_number", 0),
        )
        await self._fire_team_message(
            kind="fmp",
            sender="fmp",
            recipient=params.get("recipient", ""),
            content=str(params.get("payload", ""))[:500],
        )
        return {"message": self._daemon._serialize(msg)}

    async def _handle_team_fmp_stats(self, params: dict) -> dict:
        fmp = self._daemon._get_fmp()
        return {
            "stats": dict(fmp._stats),
            "agents": len(fmp._agents),
            "message_log": len(fmp._message_log),
        }

    async def _handle_team_orchestrate(self, params: dict) -> dict:
        from ..orchestrator import AgentConfig

        orch = self._daemon._get_orchestrator()
        pattern = params.get("pattern", "sequential")
        input_text = params.get("input", "")
        team = params.get("team", "default")

        # M1-3: launch phase tracking. active=executing, finished=completed normally.
        # Crashes leave active behind -> startup reconcile marks them reconciled.
        self._daemon.store.set_team_launch_phase(team, "active")

        def build(spec):
            graph = self._daemon.store.load_graph(spec["graph_id"])
            return AgentConfig(name=spec.get("name", spec["graph_id"]), graph=graph)

        agents = [build(s) for s in params.get("agents", [])]
        try:
            if pattern == "sequential":
                res = await orch.sequential(agents, input_text)
            elif pattern == "parallel":
                res = await orch.parallel(agents, input_text)
            elif pattern == "handoff":
                res = await orch.handoff(agents, input_text)
            elif pattern == "broadcast":
                res = await orch.broadcast(
                    agents,
                    input_text,
                    merge_strategy=params.get("merge_strategy", "concat"),
                )
            elif pattern == "master_worker":
                res = await orch.master_worker(build(params["supervisor"]), agents, input_text)
            elif pattern == "supervisor":
                res = await orch.supervisor(
                    build(params["supervisor"]),
                    agents,
                    input_text,
                    max_rounds=params.get("max_rounds", 5),
                )
            else:
                return {"error": f"unknown pattern: {pattern}"}
        finally:
            self._daemon.store.set_team_launch_phase(team, "finished")
        return {
            "results": res.results,
            "errors": res.errors,
            "summary": res.summary,
            "total_duration": res.total_duration,
        }

    async def _handle_team_set_limits(self, params: dict) -> dict:
        orch = self._daemon._get_orchestrator()
        result = orch.set_limits(
            max_concurrent=params.get("max_concurrent"),
            max_depth=params.get("max_depth"),
        )
        return result

    async def _handle_team_get_limits(self, params: dict) -> dict:
        orch = self._daemon._get_orchestrator()
        return orch.get_limits()

    async def _handle_team_health(self, params: dict) -> dict:
        # #318: per-team health aggregation for GUI BudgetView + EnvironmentHealthCard.
        # Aggregates from task store (filter by team) + resource_lease queue depth.
        import time as _time

        from ..task_store import (
            TASK_STATUS_FAILED,
            TASK_STATUS_PENDING,
            TASK_STATUS_RUNNING,
            _task_max_concurrency,
        )

        team = params.get("team", "default") or "default"
        store = self._daemon._get_task_store()
        tasks = store.list(team=team, limit=0)
        pending = sum(1 for t in tasks if t.get("status") == TASK_STATUS_PENDING)
        running = sum(1 for t in tasks if t.get("status") == TASK_STATUS_RUNNING)
        total = len(tasks)
        now = _time.time()
        # recent_failures = failed within last 24h.
        recent_failures = sum(
            1
            for t in tasks
            if t.get("status") == TASK_STATUS_FAILED
            and (now - float(t.get("updated_at", 0) or 0)) <= 86400
        )
        # lease_queue_depth = queued leases for this team.
        lease_queue_depth = 0
        try:
            rl = self._daemon._get_resource_lease()
            queued = rl.list_leases(status="queued", team=team)
            lease_queue_depth = len(queued)
        except Exception as exc:
            logger.warning("team.health lease queue depth failed: %s", exc)
        # budget_remaining from global token budget (not team-scoped yet).
        budget_remaining = 0
        tb = getattr(self._daemon, "_token_budget", None)
        if tb:
            try:
                st = tb.status()
                budget_remaining = max(0, st.get("max_tokens", 0) - st.get("spent_tokens", 0))
            except Exception:
                budget_remaining = 0
        max_concurrency = _task_max_concurrency()
        logger.info(
            "team.health: team=%s pending=%d running=%d total=%d failures=%d queue=%d",
            team,
            pending,
            running,
            total,
            recent_failures,
            lease_queue_depth,
        )
        return {
            "team": team,
            "pending_tasks": pending,
            "running_tasks": running,
            "total_tasks": total,
            "recent_failures": recent_failures,
            "lease_queue_depth": lease_queue_depth,
            "max_concurrency": max_concurrency,
            "budget_remaining": budget_remaining,
        }
