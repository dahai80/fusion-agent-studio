# Issue #712: lead orchestration loop — Magentic-One-style two-ledger driver
# over the teams.* surface. All judgment lives here (consumer-side); the
# kernel TeamRuntime stays zero-model by contract.
#
# Outer loop = TaskLedger (goal/facts/plan, rebuilt only on re-plan); inner
# loop = ProgressLedger verdict (exactly five fields, parsed strictly, one
# JSON object per round). Stall arithmetic, task picking, completion and
# budget accounting are deterministic; the ONLY model calls are: task
# ledger, progress verdict, completion synthesis (and re-plans).
#
# Spec deviations (visible, per issue §10):
# - The kernel task board has no "cancelled" status: completion closes
#   result-less tasks as done with metadata {"lead_close": "cancelled",
#   "reason": ...}; budget-stop blocks non-done tasks with a self-reference
#   blocked_by placeholder (kernel requires non-empty blocked_by) plus the
#   metadata reason.
import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

_MAX_JSON_RETRIES = 3
_RESULT_SUMMARY_CHARS = 200
_SPEC_CHARS = 4000

TASK_LEDGER_PROMPT = (
    "You are the lead of a small agent team. Produce a task ledger.\n"
    "Team goal:\n{goal}\n\n"
    "Team SPEC (shared conventions and role boundaries — consult it before "
    "dividing new tasks and respect the role/interface sections):\n{spec}\n\n"
    "Current task board:\n{board}\n\n"
    "{previous}"
    "Reply with EXACTLY one JSON object, no prose:\n"
    '{{"goal": "<verbatim goal>",\n'
    ' "facts": {{"given": [..], "to_look_up": [..], "to_derive": [..], "guesses": [..]}},\n'
    ' "plan": [{{"step": "<description>", "assignee_hint": "<member name or empty>", '
    '"depends_on": [<step indices>]}}],\n'
    ' "replan_count": <int>}}\n'
    "Plan steps must be concrete and ordered; depends_on refers to step indices "
    "(0-based) in this plan.\n"
    "When a step waits on an external condition (human approval, CI result, a "
    "scheduled retry), mark the task blocked and create a wakeup rule "
    "(teams.wakeup_create, kind at|every) instead of polling in a loop."
)

PROGRESS_LEDGER_PROMPT = (
    "You are the lead of a small agent team tracking progress.\n"
    "Team member names (next_speaker MUST be one of these EXACT names, "
    "never a role): {roster}\n\n"
    "Task ledger:\n{ledger}\n\n"
    "Current task board (with last results):\n{board}\n\n"
    "Last member result:\n{last_result}\n\n"
    "Stalls so far: {n_stalls}\n\n"
    "Reply with EXACTLY one JSON object, no prose:\n"
    '{{"is_request_satisfied": <bool>,\n'
    ' "is_in_loop": <bool>,\n'
    ' "is_progress_being_made": <bool>,\n'
    ' "next_speaker": "<member name>",\n'
    ' "instruction_or_question": "<the next member\'s brief objective>",\n'
    ' "reasons": {{"is_request_satisfied": "<line>", "is_in_loop": "<line>", '
    '"is_progress_being_made": "<line>", "next_speaker": "<line>", '
    '"instruction_or_question": "<line>"}}}}'
)

SYNTHESIS_PROMPT = (
    "You are the lead of a small agent team. The goal is complete.\n"
    "Goal:\n{goal}\n\n"
    "Final task board (with results):\n{board}\n\n"
    "Write a short synthesis (<= 10 sentences) of what the team produced "
    "and any open caveats. Plain prose, no JSON."
)


class LeadError(RuntimeError):
    pass


class LeadLedgerError(LeadError):
    pass


class LeadAlreadyRunningError(LeadError):
    pass


class LeadBudgetError(LeadError):
    pass


class LeadMaxRoundsError(LeadError):
    pass


class LeadStoppedError(LeadError):
    pass


def _estimate_tokens(text: str) -> int:
    # Repo-wide heuristic (artifact_tools/budget paths): chars // 4.
    return len(text or "") // 4


def _board_snapshot(team_rt) -> str:
    lines = []
    for tid in sorted(team_rt._tasks):
        t = team_rt._tasks[tid]
        results = (t.metadata or {}).get("results", [])
        last = ""
        if results:
            last = str(results[-1].get("summary", ""))[:_RESULT_SUMMARY_CHARS]
        lines.append(
            f"- {tid} | {t.title} | status={t.status} | assignee={t.assignee or '-'}"
            + (f" | last_result: {last}" if last else "")
        )
    return "\n".join(lines) or "(empty board)"


def _spec_block(team_rt) -> str:
    # #745: inject the team's SPEC.md so the lead consults shared conventions
    # before dividing new tasks. Read-only here — leader write-back
    # (spec_update verdict field) is phase 2. Missing file degrades to a
    # placeholder line so the ledger call never blocks on an absent spec.
    from .dispatchers.teams import team_spec_path

    try:
        with open(team_spec_path(team_rt), "r", encoding="utf-8") as fh:
            text = fh.read().strip()
    except OSError as e:
        logger.info("lead spec consult skipped: %s", e)
        return "(no SPEC.md yet)"
    if len(text) > _SPEC_CHARS:
        text = text[:_SPEC_CHARS] + "\n... (truncated)"
    return text


class VerdictLog:
    def __init__(self, state_dir: str):
        self.path = Path(state_dir) / "lead" / "verdicts.jsonl"

    def append(self, kind: str, round_: int, payload: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": time.time(), "kind": kind, "round": round_, "payload": payload}
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def tail(self, limit: int = 20) -> list[dict]:
        if not self.path.is_file():
            return []
        rows = []
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        rows.append(json.loads(line))
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("verdict log read failed: %s", e)
            return rows
        return rows[-limit:]


class TeamLead:
    def __init__(self, team_rt, client, agent_fn, playbook_store=None, on_round=None):
        self.team_rt = team_rt
        self.client = client
        self.agent_fn = agent_fn
        self.playbook_store = playbook_store
        # Issue #895: optional per-round checkpoint hook (used by the teams
        # dispatcher to flush persistence between lead rounds).
        self.on_round = on_round
        self.lead_id = "lead-" + uuid.uuid4().hex[:8]
        self.round = 0
        self.n_stalls = 0
        self.replan_count = 0
        # Issue #860: consecutive rounds where no member ran; "progress"
        # verdicts on an idle board used to mask these and spin to max_rounds.
        self.idle_rounds = 0
        # Issue #866 follow-up: consecutive non-completed member dispatches.
        # A member that fails/caps without progress used to be re-dispatched
        # immediately — a zero-progress attempt burned 410k tokens and the
        # lead re-dispatched within seconds. Three consecutive non-completed
        # dispatches = structural failure: stop the lead visibly instead of
        # burning a 4th. Completed dispatches reset the counter (an
        # interleaved completion proves the loop still makes progress).
        self.failed_dispatches = 0
        # Issue #866 follow-up: tasks the kernel refused to requeue (harness
        # <0.49 has no in_progress -> todo edge) stay dispatchable via this
        # lead-side set — _pick_task accepts them regardless of board status.
        self._requeue_pending: set = set()
        self.last_verdict: dict | None = None
        self.running = False
        self.stop_requested = False
        self.budget_remaining: int | None = None
        self.vlog = VerdictLog(team_rt.state_dir)
        # P2-8: dependency-aware parallel dispatch. Default OFF (opt-in via
        # FUSION_TEAM_PARALLEL=1): the verdict's primary dispatch stays the
        # schedule anchor, and ready tasks (all blocked_by done) for OTHER
        # budget-eligible members join the round as an asyncio.gather batch.
        # Member budget gates stay per-member (kernel-enforced); the batch
        # never exceeds FUSION_TEAM_PARALLEL_MAX (default 4) total dispatches.
        self._parallel_enabled = os.environ.get("FUSION_TEAM_PARALLEL", "0").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        try:
            self._parallel_max = max(1, int(os.environ.get("FUSION_TEAM_PARALLEL_MAX", "4")))
        except ValueError:
            self._parallel_max = 4

    # ---------- model plumbing ----------

    async def _call(self, prompt: str, kind: str, round_: int) -> str:
        if self.budget_remaining is not None and self.budget_remaining <= 0:
            raise LeadBudgetError("lead budget exhausted")
        resp = await self.client.chat(model="", messages=[{"role": "user", "content": prompt}])
        content = str(getattr(resp, "content", "") or "")
        tokens = self._tokens_of(resp, content)
        if self.budget_remaining is not None:
            self.budget_remaining -= tokens
            if self.budget_remaining < 0:
                self.budget_remaining = 0
        logger.info(
            "lead call team=%s kind=%s round=%d tokens=%s",
            self.team_rt.definition.name,
            kind,
            round_,
            tokens,
        )
        return content

    @staticmethod
    def _tokens_of(resp, content: str) -> int:
        usage = getattr(resp, "usage", None)
        if isinstance(usage, dict):
            total = (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
            if total:
                return int(total)
        return _estimate_tokens(content)

    @staticmethod
    def _extract_json(content: str) -> dict:
        # #771: kernel repair ladder (fences, prose, quotes, truncation);
        # raises JSONRepairError (a ValueError) when every rung fails.
        from .parse_repair import parse_model_json

        data = parse_model_json(str(content or ""), context="team_lead.ledger")
        if not isinstance(data, dict):
            raise ValueError("model reply is not a JSON object")
        return data

    # ---------- ledgers ----------

    async def task_ledger_call(self, goal: str, previous: dict | None = None) -> dict:
        prev = ""
        if previous is not None:
            prev = (
                "Previous ledger (re-plan — keep what still holds, fix what does not):\n"
                + json.dumps(previous, ensure_ascii=False)
                + "\n\n"
            )
        prompt = TASK_LEDGER_PROMPT.format(
            goal=goal,
            spec=_spec_block(self.team_rt),
            board=_board_snapshot(self.team_rt),
            previous=prev,
        )
        last_err = None
        for _ in range(_MAX_JSON_RETRIES):
            content = await self._call(prompt, "task_ledger", self.round)
            try:
                ledger = self._extract_json(content)
                self._validate_ledger(ledger)
                ledger["replan_count"] = self.replan_count + (1 if previous is not None else 0)
                return ledger
            except (ValueError, json.JSONDecodeError, KeyError, TypeError) as e:
                last_err = e
                logger.warning("task ledger parse retry: %s", e)
        raise LeadLedgerError(f"task ledger invalid after {_MAX_JSON_RETRIES} attempts: {last_err}")

    @staticmethod
    def _validate_ledger(ledger: dict) -> None:
        if not isinstance(ledger.get("goal"), str) or not ledger["goal"]:
            raise ValueError("ledger.goal required")
        facts = ledger.get("facts")
        if not isinstance(facts, dict) or any(
            not isinstance(facts.get(k), list)
            for k in ("given", "to_look_up", "to_derive", "guesses")
        ):
            raise ValueError("ledger.facts must hold the four lists")
        plan = ledger.get("plan")
        if not isinstance(plan, list) or not plan:
            raise ValueError("ledger.plan must be a non-empty list")
        for step in plan:
            if not isinstance(step, dict) or not str(step.get("step", "")).strip():
                raise ValueError("plan steps need a non-empty step string")
            if not isinstance(step.get("depends_on", []), list):
                raise ValueError("depends_on must be a list")

    def _budget_eligible_members(self) -> list:
        # Issue #887: a member whose cumulative spend already reached
        # budget_tokens is a guaranteed #859 gate rejection — dispatching it
        # burns a verdict round and feeds the circuit breaker. Exclude
        # at/over-budget members from the roster the verdict prompt sees;
        # the pick becomes knowably impossible before any dispatch.
        members = list(self.team_rt.definition.members)
        getter = getattr(self.team_rt, "member_spend", None)
        spend: dict = {}
        if getter is not None:
            try:
                spend = getter() or {}
            except Exception as e:
                logger.warning("lead member_spend probe failed: %s", e)
                return members
        eligible = []
        for m in members:
            cap = int(getattr(m, "budget_tokens", 0) or 0)
            spent = int(spend.get(m.name, 0) or 0)
            if cap > 0 and spent >= cap:
                logger.info(
                    "lead roster excludes capped member=%s spent=%d cap=%d",
                    m.name,
                    spent,
                    cap,
                )
                continue
            eligible.append(m)
        return eligible

    async def progress_verdict_call(self, ledger: dict, last_result: str) -> dict:
        # Issue #860: names alone made the lead funnel every dispatch to one
        # member; give the verdict LLM each member's role so next_speaker can
        # actually match the work to the right specialist. next_speaker stays
        # a bare name (validated against the roster below), so roles travel
        # in a separate line. Issue #887: capped members are not on the
        # roster at all — picking one fails validation before dispatch.
        members = self._budget_eligible_members()
        roster = ", ".join(m.name for m in members)
        roles = "\n".join(f"- {m.name}: {m.role}" for m in members)
        prompt = PROGRESS_LEDGER_PROMPT.format(
            roster=roster + "\n\nMember roles (pick next_speaker by role fit):\n" + roles,
            ledger=json.dumps(ledger, ensure_ascii=False),
            board=_board_snapshot(self.team_rt),
            last_result=last_result[:1000] or "(none yet)",
            n_stalls=self.n_stalls,
        )
        member_names = {m.name for m in members}
        last_err = None
        for _ in range(_MAX_JSON_RETRIES):
            content = await self._call(prompt, "progress_verdict", self.round)
            try:
                verdict = self._extract_json(content)
                missing = [
                    f
                    for f in (
                        "is_request_satisfied",
                        "is_in_loop",
                        "is_progress_being_made",
                        "next_speaker",
                        "instruction_or_question",
                    )
                    if f not in verdict
                ]
                if missing:
                    raise ValueError("verdict missing fields: " + ", ".join(missing))
                if verdict["next_speaker"] not in member_names:
                    raise ValueError(f"next_speaker not a member: {verdict['next_speaker']!r}")
                verdict.setdefault("reasons", {})
                return verdict
            except (ValueError, json.JSONDecodeError, TypeError) as e:
                last_err = e
                logger.warning("progress verdict parse retry: %s", e)
        raise LeadLedgerError(
            f"progress verdict invalid after {_MAX_JSON_RETRIES} attempts: {last_err}"
        )

    # ---------- board ops ----------

    @staticmethod
    def _step_fingerprint(step_text: str, assignee_hint: str) -> tuple[str, str]:
        # Issue #947: the verdict LLM re-states the remaining plan each
        # round; without a stable fingerprint every round inserts fresh
        # rows for the same work. Normalize whitespace + case so trivial
        # rewrites still match. Done tasks are excluded at lookup so a
        # genuinely-redoable step can be re-created.
        normalized = " ".join(step_text.lower().split())
        return (normalized, assignee_hint)

    def _create_tasks_from_plan(self, ledger: dict) -> list[str]:
        from fusion_harness.team_runtime import TeamTask

        valid_names = {m.name for m in self.team_rt.definition.members}
        # Build the dedupe index once per call: existing non-done tasks
        # keyed by fingerprint. First-seen (lowest insertion order) wins
        # so the canonical id stays stable across rounds.
        existing: dict[tuple[str, str], str] = {}
        for tid, t in self.team_rt._tasks.items():
            if t.status == "done":
                continue
            key = self._step_fingerprint(str(t.title or ""), str(t.assignee or ""))
            existing.setdefault(key, tid)
        ids: list[str] = []
        for step in ledger.get("plan", []):
            hint = str(step.get("assignee_hint", "") or "")
            step_text = str(step.get("step", ""))
            key = self._step_fingerprint(step_text, hint)
            reused = existing.get(key)
            if reused is not None:
                ids.append(reused)
                continue
            task = TeamTask(
                title=step_text[:200],
                detail="lead plan step",
                assignee=hint if hint in valid_names else None,
                episodes=[self.lead_id],
            )
            new_id = self.team_rt.add_task(task)
            existing[key] = new_id
            ids.append(new_id)
        for i, step in enumerate(ledger.get("plan", [])):
            deps = [
                ids[d]
                for d in step.get("depends_on", [])
                if isinstance(d, int) and 0 <= d < len(ids) and d != i
            ]
            if deps:
                self.team_rt._tasks[ids[i]].blocked_by = deps
        return ids

    def _pick_task(self, member_name: str, skip_ids: set | None = None):
        done = {tid for tid, t in self.team_rt._tasks.items() if t.status == "done"}
        for tid in sorted(self.team_rt._tasks):
            t = self.team_rt._tasks[tid]
            # Issue #866 follow-up: a task the kernel could not requeue
            # (no in_progress -> todo edge on harness <0.49) remains
            # dispatchable for this lead — the failure was recorded, not
            # the board state.
            if t.status != "todo" and tid not in self._requeue_pending:
                continue
            if t.assignee not in (member_name, None):
                continue
            if skip_ids and tid in skip_ids:
                continue
            if all(dep in done for dep in t.blocked_by):
                return t
        return None

    def _defer_if_precondition_failed(self, task, member_name: str) -> bool:
        # Issue #888: deterministic dispatch gate — see the run-loop comment.
        # Returns True when the dispatch was deferred (no run, no charge).
        if task is None:
            return False
        preconditions = (task.metadata or {}).get("preconditions")
        if not preconditions:
            return False
        from .task_preconditions import evaluate_preconditions

        failed, detail = evaluate_preconditions(preconditions)
        if failed is None:
            return False
        rule = dict(failed.get("wakeup") or {})
        if rule:
            try:
                stored = self.team_rt.add_wakeup(task.id, rule)
                logger.info(
                    "lead defer wakeup task=%s wake=%s kind=%s",
                    task.id,
                    stored.get("wake_id"),
                    stored.get("kind"),
                )
            except Exception as e:
                logger.warning("lead defer wakeup failed task=%s: %s", task.id, e)
        self.vlog.append(
            "dispatch_deferred",
            self.round,
            {"member": member_name, "task": task.id, "precondition": failed, "detail": detail},
        )
        logger.info(
            "dispatch deferred: precondition %s member=%s task=%s",
            detail,
            member_name,
            task.id,
        )
        return True

    def _force_done(self, tid: str) -> None:
        # Kernel whitelist has no todo -> done edge; route through in_progress.
        t = self.team_rt._tasks[tid]
        if t.status == "todo":
            self.team_rt.transition_task(tid, "in_progress")
        if t.status != "done":
            self.team_rt.transition_task(tid, "done")

    def _close_board(self, reason: str) -> None:
        # Deviation (see module header): no "cancelled" status in the kernel
        # board — result-less tasks close as done with lead_close metadata.
        for tid, t in list(self.team_rt._tasks.items()):
            if t.status == "done":
                continue
            results = (t.metadata or {}).get("results", [])
            if results:
                self._force_done(tid)
            else:
                meta = dict(t.metadata or {})
                meta["lead_close"] = "cancelled"
                meta["reason"] = reason
                t.metadata = meta
                self._force_done(tid)

    def _block_board(self, reason: str) -> None:
        # Deviation (see module header): kernel requires non-empty blocked_by
        # for the blocked transition — self-reference placeholder + reason.
        for tid, t in list(self.team_rt._tasks.items()):
            if t.status in ("todo", "in_progress"):
                meta = dict(t.metadata or {})
                meta["lead_block_reason"] = reason
                t.metadata = meta
                self.team_rt.transition_task(tid, "blocked", blocked_by=[tid])

    def _emit_bus(self, event: str, payload: dict) -> None:
        bus = self.team_rt.bus
        if bus is None:
            return
        try:
            bus.emit("team", event, payload, session_id=self.team_rt.definition.name)
        except Exception as e:
            logger.warning("team lead bus emit failed: %s", e)

    def _maybe_playbook(self, task_ids: list[str], summary: str) -> None:
        if self.playbook_store is None:
            return
        try:
            self.playbook_store.append_lesson(
                f"team-{self.team_rt.definition.name}",
                f"lead run {self.lead_id} completed: {summary[:200]}",
                episodes=task_ids or [self.lead_id],
            )
        except Exception as e:
            logger.warning("team lead playbook append failed: %s", e)

    # ---------- dispatch helpers (P2-8) ----------

    def _make_brief(self, member, objective: str):
        from fusion_harness.spawn_protocol import SpawnBrief

        return SpawnBrief(
            objective=objective,
            output_format="report",
            tool_guidance="allowlisted tools: " + ", ".join(member.tool_allowlist)
            if member.tool_allowlist
            else "no tools",
            boundaries="stay within the task and allowlisted tools",
            token_budget=member.budget_tokens,
            concurrency=1,
            depth=1,
        )

    def _collect_parallel_batch(self, primary_member, primary_task) -> list:
        """Ready (member, task, objective) pairs to dispatch alongside the
        verdict's primary dispatch. A task is ready when every blocked_by dep
        is done (the _pick_task filter); each member takes at most one task
        per round, each task is claimed at most once. Precondition-deferred
        pairs are skipped (same deterministic gate as the serial path)."""
        claimed = {primary_task.id}
        pairs: list = []
        for m in self._budget_eligible_members():
            if len(pairs) >= self._parallel_max - 1:
                break
            if m.name == primary_member.name:
                continue
            # skip_ids: the primary task is still board-"todo" at collection
            # time (transitions happen post-dispatch) — without the skip each
            # member would re-pick it and get dropped from the batch.
            t = self._pick_task(m.name, skip_ids=claimed)
            if t is None:
                continue
            claimed.add(t.id)
            if self._defer_if_precondition_failed(t, m.name):
                continue
            pairs.append((m, t, t.title or "lead plan step"))
        return pairs

    def _settle_dispatch(self, member, task, outcome) -> str:
        """Post-dispatch board transitions + failure accounting, shared by the
        serial and parallel paths. `outcome` is a run_member result or a
        BaseException (from an asyncio.gather batch). Returns the result
        summary string for the progress ledger. Raises LeadError on breaker
        trip (3 consecutive failed dispatches) — serial semantics, even when
        processing a batch."""
        if isinstance(outcome, BaseException):
            result_status = "error"
            result_summary = ""
            result_error = f"dispatch exception: {outcome}"
        else:
            result_status = str(outcome.status)
            result_summary = str(outcome.summary or "")
            result_error = str(outcome.error or "")
        # Kernel run_member appends results but never transitions the task —
        # closing a completed task is consumer-side judgment.
        self._requeue_pending.discard(task.id)
        if task.status == "todo":
            self.team_rt.transition_task(task.id, "in_progress")
        if result_status == "completed":
            self.team_rt.transition_task(task.id, "done")
            self.failed_dispatches = 0
            return result_summary
        # Issue #866 follow-up: fail visibly, stop structurally. Return the
        # task to the pick pool (in_progress -> todo, harness transition
        # added for this case). When the kernel refuses the edge
        # (harness <0.49), the lead-side _requeue_pending set keeps the task
        # pickable.
        self.failed_dispatches += 1
        try:
            self.team_rt.transition_task(
                task.id,
                "todo",
                reason="member dispatch %s: %s" % (result_status, result_error[:120]),
            )
        except Exception as e:
            self._requeue_pending.add(task.id)
            logger.warning("task requeue failed task=%s: %s", task.id, e)
        self.vlog.append(
            "dispatch_failed",
            self.round,
            {
                "member": member.name,
                "status": result_status,
                "consecutive": self.failed_dispatches,
            },
        )
        logger.warning(
            "lead dispatch failed team=%s member=%s status=%s consecutive=%d",
            getattr(self.team_rt.definition, "name", ""),
            member.name,
            result_status,
            self.failed_dispatches,
        )
        if self.failed_dispatches >= 3:
            self._block_board(
                "lead circuit breaker: %d consecutive failed dispatches"
                % self.failed_dispatches
            )
            raise LeadError(
                "lead circuit breaker: %d consecutive failed dispatches "
                "(last: member=%s status=%s error=%s)"
                % (self.failed_dispatches, member.name, result_status, result_error[:200])
            )
        return result_summary or result_error

    # ---------- main loop ----------

    async def run(
        self, goal: str, max_rounds: int = 30, max_stalls: int = 3, team_budget: int | None = None
    ) -> dict:
        self.team_rt._require_active()
        self.running = True
        self.budget_remaining = team_budget if (team_budget and team_budget > 0) else None
        ledger = await self.task_ledger_call(goal)
        self.vlog.append("task_ledger", self.round, ledger)
        self._create_tasks_from_plan(ledger)
        last_result = ""
        try:
            while self.round < max_rounds:
                if self.on_round is not None:
                    # Issue #895: checkpoint at each round boundary so a
                    # crash mid-lead loses at most the current round.
                    try:
                        self.on_round()
                    except Exception:
                        pass
                if self.stop_requested:
                    raise LeadStoppedError(f"lead stopped at round {self.round}")
                active = [
                    t
                    for t in self.team_rt._tasks.values()
                    if t.status in ("todo", "in_progress", "blocked")
                ]
                if not active:
                    return await self._complete(goal, "board drained", ledger)
                # Issue #887: every member at/over budget means every
                # dispatch is a guaranteed gate rejection — stop visibly
                # instead of burning three verdict rounds into the breaker.
                if not self._budget_eligible_members():
                    self._block_board(
                        "all members at/over token budget — raise member "
                        "budget_tokens or re-register the team to reset spend"
                    )
                    raise LeadError(
                        "lead stopped: all team members are at/over their "
                        "token budget; no dispatchable member remains"
                    )
                verdict = await self.progress_verdict_call(ledger, last_result)
                self.last_verdict = verdict
                self.vlog.append("verdict", self.round, verdict)
                if verdict["is_request_satisfied"]:
                    return await self._complete(
                        goal,
                        str(verdict.get("reasons", {}).get("is_request_satisfied", "satisfied")),
                        ledger,
                    )
                if (not verdict["is_progress_being_made"]) or verdict["is_in_loop"]:
                    self.n_stalls += 1
                else:
                    self.n_stalls = max(0, self.n_stalls - 1)
                self.vlog.append("stall", self.round, {"n_stalls": self.n_stalls})
                if self.n_stalls >= max_stalls:
                    ledger = await self.task_ledger_call(goal, previous=ledger)
                    self._create_tasks_from_plan(ledger)
                    self.replan_count = ledger["replan_count"]
                    self.vlog.append("replan", self.round, {"replan_count": self.replan_count})
                    self.n_stalls = 0
                    self.round += 1
                    continue
                member = self.team_rt.definition.member(verdict["next_speaker"])
                task = self._pick_task(member.name)
                if task is None:
                    # Issue #860: nothing dispatched this round. A "progress"
                    # verdict on an idle board must not mask the stall (it
                    # decrements n_stalls), so idle rounds count separately
                    # and force a replan after 3.
                    self.idle_rounds += 1
                    self.n_stalls += 1
                    self.vlog.append(
                        "stall",
                        self.round,
                        {
                            "n_stalls": self.n_stalls,
                            "idle_rounds": self.idle_rounds,
                            "reason": "no dispatchable task",
                        },
                    )
                    if self.idle_rounds >= 3:
                        self.idle_rounds = 0
                        self.n_stalls = 0
                        ledger = await self.task_ledger_call(goal, previous=ledger)
                        self._create_tasks_from_plan(ledger)
                        self.replan_count = ledger["replan_count"]
                        self.vlog.append(
                            "replan", self.round, {"replan_count": self.replan_count}
                        )
                    self.round += 1
                    continue
                # Issue #888: task-level preconditions are deterministic
                # probes ("host busy -> defer") — the member model treats
                # them as optional color, so the harness decides them here,
                # before the member ever sees the prompt. A failed
                # precondition defers the dispatch: no run, no charge, and
                # the failure does not feed the circuit breaker. The task
                # stays pickable; an optional wakeup rule is recorded on it.
                deferred = self._defer_if_precondition_failed(task, member.name)
                if deferred:
                    self.round += 1
                    continue
                # P2-8: dependency-aware parallel dispatch. The verdict's
                # primary dispatch stays first in the batch (its result feeds
                # the progress ledger); ready tasks for other eligible
                # members join via asyncio.gather when FUSION_TEAM_PARALLEL=1.
                batch = [(member, task, str(verdict["instruction_or_question"]))]
                if self._parallel_enabled:
                    batch.extend(self._collect_parallel_batch(member, task))
                if len(batch) > 1:
                    self.vlog.append(
                        "parallel_batch",
                        self.round,
                        {"size": len(batch), "tasks": [t.id for _, t, _ in batch]},
                    )
                outcomes = await asyncio.gather(
                    *[
                        self.team_rt.run_member(m, t.id, self._make_brief(m, obj), self.agent_fn)
                        for m, t, obj in batch
                    ],
                    return_exceptions=True,
                )
                self.idle_rounds = 0
                summaries = [
                    self._settle_dispatch(m, t, outcome)
                    for (m, t, _obj), outcome in zip(batch, outcomes)
                ]
                # The primary dispatch's result feeds the progress verdict —
                # extras only when the primary produced nothing.
                last_result = summaries[0] or next((s for s in summaries if s), "")
                self.round += 1
                # Issue #864: stop_requested is honored at the top of the loop,
                # but a member dispatch can run for ~100 minutes — without this
                # check the lead burned one more full member dispatch after the
                # operator's stop (observed on round 4, lead-4eb4cbef).
                if self.stop_requested:
                    raise LeadStoppedError(
                        f"lead stopped at round {self.round} after member {member.name} run"
                    )
            raise LeadMaxRoundsError(f"lead hit max_rounds={max_rounds} without completion")
        except LeadError as e:
            self.running = False
            self.vlog.append(
                "budget_stop" if isinstance(e, LeadBudgetError) else "stopped",
                self.round,
                {"error": str(e)},
            )
            if isinstance(e, LeadBudgetError):
                self._block_board("lead budget exhausted")
            raise
        except asyncio.CancelledError:
            # Issue #864: forced stop (teams.lead_stop force=True) cancels the
            # lead task — a wedged lead must clear its running flag so the
            # team does not need a daemon restart to become startable again.
            self.running = False
            self.vlog.append("stopped", self.round, {"error": "lead task cancelled"})
            raise
        except Exception as e:
            self.running = False
            self.vlog.append("stopped", self.round, {"error": str(e)})
            raise

    async def _complete(self, goal: str, reason: str, ledger: dict) -> dict:
        # Budget gate before the synthesis call.
        if self.budget_remaining is not None and self.budget_remaining <= 0:
            self.vlog.append("budget_stop", self.round, {"error": "lead budget exhausted"})
            self._block_board("lead budget exhausted")
            raise LeadBudgetError("lead budget exhausted")
        self._close_board(f"lead completion: {reason}")
        prompt = SYNTHESIS_PROMPT.format(goal=goal, board=_board_snapshot(self.team_rt))
        summary = (await self._call(prompt, "synthesis", self.round)).strip() or reason
        task_ids = sorted(self.team_rt._tasks)
        self._maybe_playbook(task_ids, summary)
        payload = {
            "summary": summary,
            "reason": reason,
            "replan_count": self.replan_count,
            "rounds": self.round,
        }
        self.vlog.append("completion", self.round, payload)
        self.running = False
        self._emit_bus(
            "team.lead.finished",
            {"team": self.team_rt.definition.name, "lead_id": self.lead_id, **payload},
        )
        logger.info(
            "lead finished team=%s lead=%s rounds=%d replans=%d",
            self.team_rt.definition.name,
            self.lead_id,
            self.round,
            self.replan_count,
        )
        return payload
