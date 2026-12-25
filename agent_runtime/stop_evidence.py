"""Contract 03 ST-04 stop evidence for agent-studio.

Every forced run stop records four evidence items — the stop request,
the kill receipt, the actual terminal state, and the final observed
cost — into ``<studio_home>/stop_evidence.jsonl`` so frozen-run budget
release can be reconciled against what actually happened.
"""

import json
import logging
import os
import time
from typing import Any, Dict, Optional

from fusion_harness import LifecycleBus
from fusion_harness.cas_gate import emit_stop_evidence

from .paths import studio_home

logger = logging.getLogger(__name__)

# P3 cutover (platform settlement): fusion-harness is the stop-evidence
# authority; studio reason vocabulary maps onto harness contract-03 reasons.
# Harness-native reasons pass through unchanged.
REASON_MAP = {
    "agent_cancel_task": "cancel_or_timeout",
    "operator_cancel": "cancel_or_timeout",
}
HARNESS_REASONS = {"cancel_or_timeout", "budget_cap", "natural"}


class StopEvidenceRecorder:
    def record(
        self,
        executor: str,
        run_id: str,
        reason: str,
        receipt: str,
        terminal: str,
        final_cost: Optional[float],
    ) -> Dict[str, Any]:
        if not reason:
            raise ValueError("stop evidence requires a request reason")
        if not terminal:
            raise ValueError("stop evidence requires the actual terminal state")
        harness_reason = REASON_MAP.get(reason, reason)
        if harness_reason not in HARNESS_REASONS:
            raise ValueError(
                "stop evidence reason must map to a harness stop reason "
                "(cancel_or_timeout|budget_cap|natural), got %r" % reason
            )
        cost = final_cost
        if not isinstance(cost, (int, float)) or isinstance(cost, bool):
            cost = 0.0
        # Authority record: harness journal under
        # <studio_home>/stop_evidence_runs/<run_id>.jsonl. Natural
        # completion emits nothing (harness contract).
        bus = LifecycleBus(jsonl_dir=str(studio_home() / "stop_evidence_runs"))
        emit_stop_evidence(
            bus,
            harness_reason,
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            receipt,
            terminal,
            cost,
            session_id=str(run_id),
        )
        # Local projection keeps executor/run_id, which the harness
        # payload does not carry.
        evidence = {
            "executor": executor,
            "run_id": run_id,
            "request": {"reason": reason, "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
            "receipt": receipt,
            "terminal": terminal,
            "final_cost": cost,
        }
        path = studio_home() / "stop_evidence.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(evidence, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        logger.info(
            "stop evidence recorded executor=%s run=%s reason=%s terminal=%s final_cost=%s",
            executor,
            run_id,
            reason,
            terminal,
            final_cost,
        )
        return evidence
