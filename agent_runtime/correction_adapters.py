from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from .context import AgentContext, AgentEventType
from .evidence_correction import GateEvidence
from .graph import AgentGraph
from .parse_repair import parse_model_json

logger = logging.getLogger(__name__)


class GraphCandidateAdapter:
    def __init__(self, runtime: Any, graph: Any) -> None:
        self.runtime = runtime
        self.graph = graph

    async def __call__(
        self,
        *,
        task: str,
        candidate: str,
        evidence: list[GateEvidence],
        attempt_id: str,
    ) -> dict[str, Any]:
        ctx = AgentContext(session_id=attempt_id)
        ctx.metadata.update(
            {
                "correction_attempt_id": attempt_id,
                "correction_candidate_hash": hashlib.sha256(candidate.encode()).hexdigest(),
            }
        )
        initial_input = json.dumps(
            {
                "task": task,
                "candidate": candidate,
                "evidence": [item.to_dict() for item in evidence],
                "attempt_id": attempt_id,
            },
            ensure_ascii=False,
        )
        payload_text = ""
        terminal = False
        async for event in self.runtime.execute_graph(self.graph, initial_input, context=ctx):
            if event.type == AgentEventType.ERROR:
                raise RuntimeError(event.content or "correction graph failed")
            if event.type == AgentEventType.TOOL_RESULT and event.content and not payload_text:
                payload_text = event.content
            if event.type == AgentEventType.END:
                terminal = event.metadata.get("stop_reason") == "end_turn"
        if not terminal:
            raise RuntimeError("correction graph lacked successful terminal completion")
        if not payload_text:
            for message in reversed(ctx.messages):
                if message.get("role") == "assistant" and message.get("content"):
                    payload_text = str(message["content"])
                    break
        try:
            payload = parse_model_json(payload_text, context="correction.candidate")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"correction graph produced invalid JSON: {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("candidate"), str):
            raise RuntimeError("correction graph payload requires a candidate string")
        usage = ctx.token_usage_cumulative()
        measured_tokens = int(usage.get("total_tokens", 0) or 0)
        tokens = max(measured_tokens, int(payload.get("tokens", 0) or 0))
        turns = max(1, ctx.tool_call_chain_count, int(payload.get("turns", 1) or 1))
        graph_nodes = self.graph.nodes if isinstance(self.graph, AgentGraph) else {}
        if graph_nodes:
            turns = max(
                1,
                sum(node.type in ("llm", "tool") for node in graph_nodes.values()),
                int(payload.get("turns", 1) or 1),
            )
        store = getattr(self.runtime, "store", None)
        checkpoints = store.list_checkpoints(attempt_id) if store is not None else []
        logger.info(
            "correction graph completed attempt=%s tokens=%d turns=%d checkpoints=%d",
            attempt_id,
            tokens,
            turns,
            len(checkpoints),
        )
        return {
            "candidate": payload["candidate"],
            "tokens": tokens,
            "turns": turns,
            "side_effects_reconciled": payload.get("side_effects_reconciled") is True,
            "metadata": {
                **dict(payload.get("metadata") or {}),
                "session_id": attempt_id,
                "checkpoint_count": len(checkpoints),
            },
        }


class ToolGateAdapter:
    def __init__(
        self,
        runtime: Any,
        gates: dict[str, dict[str, Any]],
        *,
        context: AgentContext | None = None,
        attempt_id: str = "",
    ) -> None:
        self.runtime = runtime
        self.gates = gates
        self.context = context or AgentContext()
        self.attempt_id = attempt_id

    async def __call__(self, *, candidate: str, candidate_hash: str) -> list[GateEvidence]:
        evidence = []
        for gate_id, config in self.gates.items():
            tool_name = str(config.get("tool", ""))
            if not tool_name:
                raise ValueError(f"gate {gate_id} requires a registered tool")
            args = {**dict(config.get("args") or {}), "candidate": candidate}
            outcome = await self.runtime.tool_funnel.admit(
                ctx=self.context,
                tool_name=tool_name,
                args=args,
                node_label=f"correction_gate:{gate_id}",
                interactive=False,
            )
            if not outcome.allowed or outcome.needs_approval:
                reason = outcome.reason or "gate admission denied"
                logger.warning(
                    "correction gate denied gate=%s tool=%s reason=%s",
                    gate_id,
                    tool_name,
                    reason,
                )
                raise PermissionError(reason)
            args = outcome.args if outcome.args is not None else args
            tool = self.runtime.tools.get(tool_name)
            result = await tool.execute(**args)
            success = getattr(result, "success", None)
            if success is None:
                text = str(result)
                success = not text.startswith("Error:")
            metadata = dict(getattr(result, "metadata", {}) or {})
            raw_output = getattr(result, "output", None)
            output = raw_output if raw_output is not None else str(result)
            execution_ref = str(metadata.get("execution_id") or metadata.get("execution_ref") or "")
            if not execution_ref:
                execution_ref = hashlib.sha256(
                    json.dumps(
                        {
                            "attempt": self.attempt_id,
                            "gate": gate_id,
                            "candidate_hash": candidate_hash,
                            "output": output,
                            "success": success,
                        },
                        sort_keys=True,
                        default=str,
                    ).encode()
                ).hexdigest()
            evidence_hash = hashlib.sha256(
                json.dumps(
                    {
                        "gate": gate_id,
                        "candidate_hash": candidate_hash,
                        "output": output,
                        "success": success,
                        "execution_ref": execution_ref,
                    },
                    sort_keys=True,
                    default=str,
                ).encode()
            ).hexdigest()
            evidence.append(
                GateEvidence(
                    gate_id=gate_id,
                    candidate_hash=candidate_hash,
                    execution_ref=execution_ref,
                    passed=bool(success),
                    required=config.get("required", True) is True,
                    evidence_hash=evidence_hash,
                    details={
                        "tool": tool_name,
                        "output": output,
                        "error": getattr(result, "error", ""),
                        "metadata": metadata,
                    },
                )
            )
            logger.info(
                "correction gate executed gate=%s tool=%s passed=%s ref=%s",
                gate_id,
                tool_name,
                success,
                execution_ref,
            )
        return evidence
