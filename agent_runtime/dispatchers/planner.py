"""Sub-dispatcher: PlannerDispatcher."""

from __future__ import annotations

import logging
from typing import Callable

from .base import SubDispatcher

logger = logging.getLogger(__name__)


class PlannerDispatcher(SubDispatcher):
    def get_handlers(self) -> dict[str, Callable]:
        return {
            "planner.create_plan": self._handle_planner_create_plan,
            "planner.get_plan": self._handle_planner_get_plan,
            "planner.approve_plan": self._handle_planner_approve_plan,
            "planner.reject_plan": self._handle_planner_reject_plan,
            # Plan-exit HiTL: resolve the exit_plan_mode approval future
            # (LLM can no longer self-approve the plan->execution flip).
            "planner.approve_plan_exit": self._handle_planner_approve_plan_exit,
            "planner.reject_plan_exit": self._handle_planner_reject_plan_exit,
            "planner.execute_step": self._handle_planner_execute_step,
            "planner.execute_plan": self._handle_planner_execute_plan,
            "planner.list_plans": self._handle_planner_list_plans,
            "planner.cancel_plan": self._handle_planner_cancel_plan,
            "verify.verify": self._handle_verify_verify,
            "verify.correct": self._handle_verify_correct,
            "verify.episode": self._handle_verify_episode,
            "verify.revoke": self._handle_verify_revoke,
            "verify.adversarial_verify": self._handle_verify_adversarial_verify,
            "review.triage": self._handle_review_triage,
        }

    async def _handle_review_triage(self, params: dict) -> dict:
        # #730: guided triage — one LLM call sorts the pending artifact set
        # into ordered chapters; deterministic fallback when LLM is absent
        # or fails. Pure read surface: no plan/run state is mutated.
        items = params.get("items")
        if not isinstance(items, list) or not items:
            return {"status": "error", "message": "items must be a non-empty list"}
        from agent_runtime.review_triage import ReviewTriageEngine

        engine = ReviewTriageEngine(gateway=self._daemon._gateway)
        try:
            manifest = await engine.triage(items)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        logger.info(
            "review.triage: items=%d sorted=%s chapters=%d",
            manifest["item_count"],
            manifest["sorted"],
            len(manifest["chapters"]),
        )
        return {"manifest": manifest}

    async def _handle_planner_create_plan(self, params: dict) -> dict:
        task = params.get("task", "")
        if not task:
            return {"status": "error", "message": "task parameter required"}
        planner = self._daemon._get_planner()
        plan = await planner.create_plan(
            task=task,
            context=params.get("context", ""),
            files=params.get("files"),
        )
        logger.info(
            "planner.create_plan: plan_id=%s steps=%d risk=%s",
            plan.id,
            len(plan.steps),
            plan.overall_risk,
        )
        return {"plan": plan.to_dict()}

    async def _handle_planner_get_plan(self, params: dict) -> dict:
        plan_id = params.get("plan_id", "")
        planner = self._daemon._get_planner()
        plan = planner.get_plan(plan_id)
        if plan is None:
            return {"status": "error", "message": f"Plan not found: {plan_id}"}
        return {"plan": plan.to_dict()}

    async def _handle_planner_approve_plan(self, params: dict) -> dict:
        plan_id = params.get("plan_id", "")
        planner = self._daemon._get_planner()
        # #731: comments-aware web review round-trip. review (optional) is
        # {comments: [{anchor?, comment, verdict?}], verdict, source} — the
        # web review module's structured feedback shape. Non-approve verdicts
        # persist the review and leave the plan pending so the revising agent
        # reads the anchored comments via planner.get_plan on its next turn.
        review = params.get("review")
        if review is not None:
            if not isinstance(review, dict):
                return {"status": "error", "message": "review must be an object"}
            comments = review.get("comments", [])
            if not isinstance(comments, list) or not all(
                isinstance(c, dict) and isinstance(c.get("comment", ""), str) for c in comments
            ):
                return {
                    "status": "error",
                    "message": "review.comments must be a list of objects with a comment field",
                }
            verdict = str(review.get("verdict", "approve"))
            if verdict not in ("approve", "request_changes", "question"):
                return {
                    "status": "error",
                    "message": "review.verdict must be approve|request_changes|question",
                }
            review = dict(review, verdict=verdict)
        if review is not None and review["verdict"] != "approve":
            attached = planner.attach_review(plan_id, review)
            logger.info(
                "planner.approve_plan: plan_id=%s verdict=%s attached=%s",
                plan_id,
                review["verdict"],
                attached,
            )
            return {
                "approved": False,
                "review_attached": attached,
                "status": "changes_requested" if attached else "error",
            }
        ok = planner.approve_plan(plan_id)
        if ok and review is not None:
            planner.attach_review(plan_id, review)
        # C6: also resolve any in-graph approval future (planner node blocking).
        rt = self._daemon._get_runtime()
        if hasattr(rt, "approve_plan_in_graph"):
            rt.approve_plan_in_graph(plan_id)
        logger.info("planner.approve_plan: plan_id=%s ok=%s", plan_id, ok)
        return {"approved": ok}

    async def _handle_planner_reject_plan(self, params: dict) -> dict:
        plan_id = params.get("plan_id", "")
        reason = params.get("reason", "")
        planner = self._daemon._get_planner()
        ok = planner.reject_plan(plan_id, reason=reason)
        # C6: also resolve any in-graph approval future (planner node blocking).
        rt = self._daemon._get_runtime()
        if hasattr(rt, "reject_plan_in_graph"):
            rt.reject_plan_in_graph(plan_id)
        logger.info("planner.reject_plan: plan_id=%s ok=%s", plan_id, ok)
        return {"rejected": ok}

    async def _handle_planner_approve_plan_exit(self, params: dict) -> dict:
        # Plan-exit HiTL: approve the exit_plan_mode transition. Resolves the
        # runtime future; the sentinel handler then flips plan_mode off and
        # the run proceeds to execution.
        exit_id = params.get("exit_id", "")
        rt = self._daemon._get_runtime()
        if not hasattr(rt, "approve_plan_exit"):
            return {"status": "error", "message": "runtime does not support plan-exit approval"}
        ok = rt.approve_plan_exit(exit_id)
        logger.info("planner.approve_plan_exit: exit_id=%s ok=%s", exit_id, ok)
        return {"approved": ok}

    async def _handle_planner_reject_plan_exit(self, params: dict) -> dict:
        # Plan-exit HiTL: reject the exit_plan_mode transition. The run stays
        # in plan_mode; the LLM sees the rejection as its tool result and can
        # refine the plan (reason, optional, rides the runtime log).
        exit_id = params.get("exit_id", "")
        reason = params.get("reason", "")
        rt = self._daemon._get_runtime()
        if not hasattr(rt, "reject_plan_exit"):
            return {"status": "error", "message": "runtime does not support plan-exit approval"}
        ok = rt.reject_plan_exit(exit_id)
        if ok and reason:
            logger.info("planner.reject_plan_exit: exit_id=%s reason=%s", exit_id, reason)
        logger.info("planner.reject_plan_exit: exit_id=%s ok=%s", exit_id, ok)
        return {"rejected": ok}

    async def _handle_planner_execute_step(self, params: dict) -> dict:
        plan_id = params.get("plan_id", "")
        step_id = params.get("step_id", "")
        planner = self._daemon._get_planner()
        try:
            step = planner.execute_step(plan_id, step_id)
            return {"step": step.to_dict()}
        except ValueError as e:
            return {"status": "error", "message": str(e)}

    async def _handle_planner_execute_plan(self, params: dict) -> dict:
        plan_id = params.get("plan_id", "")
        planner = self._daemon._get_planner()
        try:
            plan = planner.execute_plan(plan_id)
            return {"plan": plan.to_dict()}
        except ValueError as e:
            return {"status": "error", "message": str(e)}

    async def _handle_planner_list_plans(self, params: dict) -> dict:
        status = params.get("status", "")
        planner = self._daemon._get_planner()
        plans = planner.list_plans(status=status)
        return {"plans": [p.to_dict() for p in plans]}

    async def _handle_planner_cancel_plan(self, params: dict) -> dict:
        plan_id = params.get("plan_id", "")
        planner = self._daemon._get_planner()
        ok = planner.cancel_plan(plan_id)
        return {"cancelled": ok}

    # ── Verify handlers ──

    async def _handle_verify_verify(self, params: dict) -> dict:
        from ..verifier import VerificationEngine

        task = params.get("task", "")
        output = params.get("output", "")
        criteria = params.get("criteria", "")
        context = params.get("context", "")
        gateway = self._daemon._gateway
        engine = VerificationEngine(gateway=gateway, max_attempts=1)
        result = await engine.verify(
            task=task,
            output=output,
            criteria=criteria,
            context=context,
            max_attempts=1,
        )
        return result.to_dict()

    async def _handle_verify_correct(self, params: dict) -> dict:
        from ..correction_adapters import GraphCandidateAdapter, ToolGateAdapter
        from ..evidence_correction import EvidenceCorrectionEngine, GateEvidence
        from ..graph import AgentGraph
        from ..verifier import VerificationEngine

        try:
            graph_data = params.get("graph")
            if not isinstance(graph_data, dict):
                raise ValueError("graph object required")
            graph = AgentGraph.from_dict(graph_data)
            raw_evidence = params.get("original_evidence")
            if not isinstance(raw_evidence, list) or not raw_evidence:
                raise ValueError("original_evidence must be a non-empty list")
            original_evidence = [GateEvidence(**item) for item in raw_evidence]
            gates = params.get("gates")
            if not isinstance(gates, dict) or not gates:
                raise ValueError("gates object required")
            runtime = self._daemon._get_runtime()
            engine = EvidenceCorrectionEngine(store=self._daemon.store)
            result = await engine.run(
                task=str(params.get("task", "")),
                original_candidate=str(params.get("original_candidate", "")),
                original_evidence=original_evidence,
                candidate_adapter=GraphCandidateAdapter(runtime, graph),
                gate_adapter=ToolGateAdapter(runtime, gates),
                judge=(
                    VerificationEngine(gateway=self._daemon._gateway, max_attempts=1)
                    if params.get("advisory_judge") is True
                    else None
                ),
                required_gates=list(params.get("required_gates") or gates.keys()),
                decisive_gates=list(params.get("decisive_gates") or []),
                max_attempts=int(params.get("max_attempts", 2)),
                max_tokens=int(params.get("max_tokens", 8000)),
                max_turns=int(params.get("max_turns", 8)),
                max_seconds=float(params.get("max_seconds", 120.0)),
                versions=dict(params.get("versions") or {}),
                trigger=dict(params["trigger"]) if params.get("trigger") is not None else None,
                original_usage=dict(params.get("original_usage") or {}),
            )
            logger.info(
                "verify.correct episode=%s outcome=%s reason=%s",
                result.episode_id,
                result.outcome,
                result.stop_reason,
            )
            return result.to_dict()
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("verify.correct rejected request: %s", exc)
            return {"status": "error", "message": str(exc), "deployment_authorized": False}

    async def _handle_verify_episode(self, params: dict) -> dict:
        episode_id = str(params.get("episode_id", ""))
        episode = self._daemon.store.get_correction_episode(episode_id)
        if episode is None:
            return {"status": "error", "message": f"Correction episode not found: {episode_id}"}
        return {"episode": episode}

    async def _handle_verify_revoke(self, params: dict) -> dict:
        episode_id = str(params.get("episode_id", ""))
        if not episode_id:
            return {"status": "error", "message": "episode_id required"}
        revoked = self._daemon.store.revoke_correction_episode(episode_id)
        logger.warning("verify.revoke episode=%s revoked=%s", episode_id, revoked)
        return {"episode_id": episode_id, "revoked": revoked}

    # ── RAG handlers ──

    async def _handle_verify_adversarial_verify(self, params: dict) -> dict:
        from ..verifier import VerificationEngine

        gateway = self._daemon._gateway
        engine = VerificationEngine(gateway=gateway)
        claim = params.get("claim", "")
        context = params.get("context", "")
        voter_count = params.get("voter_count", 3)
        threshold = params.get("threshold", 0.6)
        result = await engine.adversarial_verify(claim, context, voter_count, threshold)
        return result
