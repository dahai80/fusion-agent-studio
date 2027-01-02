# Studio-owned team.execution.v1 over the existing daemon HTTP server.
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from fusion_harness.spawn_protocol import SpawnBrief
from fusion_harness.team_runtime import TeamTask
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from .artifact_channel import StudioArtifactChannel
from .dispatchers.teams import TeamsDispatcher, _pin_model, member_model
from .team_execution_store import (
    ACTIVE,
    TERMINAL,
    ExecutionConflict,
    ExecutionStore,
    canonical,
)

logger = logging.getLogger(__name__)

BASE = "/v1/team-executions"
SCHEMA = "team.execution.v1"
MAX_BODY = 65536
_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
_REF_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}\Z")
_TRUSTED_FIELDS = {
    "organization_id",
    "tenant_id",
    "workspace_id",
    "project_id",
    "session_id",
    "agent_id",
}
_STATUS_FIELDS = (
    "schema",
    "execution_id",
    "status_ref",
    "task_id",
    "status",
    "sequence",
    "failure_category",
)

Identifier = Annotated[str, StringConstraints(strict=True, pattern=_ID_PATTERN)]
BriefText = Annotated[
    str,
    StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=8000),
]


class BriefIn(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    objective: BriefText
    output_format: BriefText
    tool_guidance: BriefText
    boundaries: BriefText
    token_budget: int = Field(gt=0, le=2**31 - 1)
    concurrency: int = Field(gt=0)
    depth: int = Field(gt=0, le=3)
    metadata: dict[str, Any] = Field(default_factory=dict)
    model_tier: Literal["", "cheap", "strong"] = ""


class SubmitIn(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_name: Literal["team.execution.v1"] = Field(alias="schema")
    work_item_id: Identifier
    workflow_run_id: Identifier
    stage_id: Identifier
    attempt_id: Identifier
    idempotency_key: Identifier
    team: Identifier
    member: Identifier
    task_id: Identifier
    title: BriefText
    detail: str = Field(default="", max_length=8000)
    description: str = Field(default="", max_length=8000, exclude=True)
    brief: BriefIn
    blocked_by: list[Identifier] = Field(default_factory=list, max_length=64)
    artifact_refs: list[str] = Field(default_factory=list, max_length=32)
    trace_context: dict[str, Any] = Field(default_factory=dict)
    requires_independent_review: bool = False
    tools: list[Identifier] | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def normalize(self):
        fields = self.model_fields_set
        if "description" in fields:
            if "detail" not in fields:
                self.detail = self.description
            elif self.detail != self.description:
                raise ValueError("detail and legacy description conflict")
        for metadata in (self.trace_context, self.brief.metadata):
            if _TRUSTED_FIELDS & metadata.keys() or len(canonical(metadata).encode()) > 8192:
                raise ValueError("metadata exceeds its size or trusted identity boundary")
        if any(
            not all(_REF_SEGMENT.fullmatch(part) for part in ref.split("/")) or len(ref) > 256
            for ref in self.artifact_refs
        ):
            raise ValueError("artifact_refs must be canonical relative artifact references")
        return self


class ReviewIn(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    verdict: Literal["approved", "needs_fix"]


def _error(status: int, category: str, message: str) -> HTTPException:
    logger.warning("Studio team execution rejected http=%s category=%s", status, category)
    return HTTPException(status, detail={"failure_category": category, "message": message})


async def _parse(request: Request, model=SubmitIn):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_BODY:
            raise _error(413, "invalid_input", "Team execution request exceeds the size limit")
    try:
        return model.model_validate(json.loads(raw))
    except (ValidationError, ValueError, RecursionError) as exc:
        raise _error(422, "invalid_input", "Invalid team.execution.v1 request") from exc


def _project(receipt: dict) -> dict:
    return {field: receipt.get(field) for field in _STATUS_FIELDS}


class TeamExecutions:
    def __init__(self, dispatcher: TeamsDispatcher):
        self.dispatcher = dispatcher
        self.store = ExecutionStore(dispatcher._persistence().root / "managed-executions.sqlite3")
        self.jobs: dict[str, asyncio.Task] = {}

    def binding(self, principal: dict, name: str, operation: str, member: str = ""):
        team = self.dispatcher._get(name)
        policy = (
            (team.definition.metadata or {}).get("managed_execution") if team is not None else None
        )
        if not isinstance(policy, dict) or not principal.get("valid"):
            raise _error(403, "denied", "No authorized managed team binding")
        identity = {
            field: policy.get(field) for field in ("organization_id", "workspace_id", "project_id")
        }
        if not all(
            isinstance(value, str) and re.fullmatch(_ID_PATTERN, value)
            for value in identity.values()
        ):
            raise _error(403, "denied", "No authorized managed team identity")
        grants = policy.get("grants")
        grant = grants.get(principal.get("key_id")) if isinstance(grants, dict) else None
        permissions = principal.get("permissions")
        if not (
            isinstance(permissions, list)
            and f"team:execute:{identity['organization_id']}" in permissions
            and isinstance(grant, dict)
            and isinstance(grant.get("operations"), list)
            and operation in grant["operations"]
            and isinstance(grant.get("members"), list)
            and (not member or member in grant["members"])
        ):
            raise _error(
                403,
                "denied",
                "Credential is not authorized for this team, member or operation",
            )
        return team, policy, identity, canonical([name, *identity.values()])

    def load(self, row: sqlite3.Row | None, principal: dict, operation: str) -> dict:
        if row is None:
            raise _error(404, "invalid_input", "Team execution not found")
        _, _, _, scope = self.binding(principal, row["team"], operation, row["member"])
        if scope != row["scope"]:
            raise _error(403, "denied", "Team execution belongs to a different binding")
        return self.current(row)

    def current(self, row: sqlite3.Row) -> dict:
        receipt = json.loads(row["snapshot"])
        status = receipt["status"]
        job = self.jobs.get(receipt["execution_id"])
        if status in ACTIVE and (job is None or job.done()):
            # A previous process may have run tools. Retain the claim; never restart from a snapshot.
            logger.warning("Studio team execution has no live owner id=%s", receipt["execution_id"])
            return self.store.update(
                receipt,
                "outcome_unknown",
                failure_category="outcome_unknown",
                next_action="reconcile",
            )
        if status not in ACTIVE + TERMINAL:
            logger.error(
                "Studio team execution has an unrecognized state id=%s",
                receipt["execution_id"],
            )
            return {
                **receipt,
                "status": "outcome_unknown",
                "failure_category": "outcome_unknown",
                "next_action": "reconcile",
            }
        return receipt

    def submit(self, principal: dict, payload: SubmitIn) -> dict:
        team, policy, identity, scope = self.binding(
            principal, payload.team, "submit", payload.member
        )
        digest = hashlib.sha256(canonical(payload.model_dump(by_alias=True)).encode()).hexdigest()
        previous = self.store.by_key(scope, payload.idempotency_key)
        if previous is not None:
            self.store.match(previous, digest)
            return self.current(previous)
        if team.lifecycle != "ACTIVE" or self.dispatcher._persistence().failed:
            raise _error(
                503,
                "dependency_unavailable",
                "The managed team is inactive or its state store is unavailable",
            )
        lead = self.dispatcher._lead_entry(payload.team)
        if lead and lead.get("task") is not None and not lead["task"].done():
            raise _error(409, "conflict", "An autonomous lead is still running on this team")
        try:
            member = team.definition.member(payload.member)
            brief = SpawnBrief(**payload.brief.model_dump())
        except (TypeError, ValueError) as exc:
            raise _error(422, "invalid_input", "Invalid member or Harness spawn brief") from exc
        if (
            brief.concurrency > member.max_concurrency
            or brief.depth + team.definition.max_depth > 3
        ):
            raise _error(
                422,
                "invalid_input",
                "Spawn brief exceeds the managed member concurrency or orchestration depth",
            )
        tools = list(member.tool_allowlist) if payload.tools is None else payload.tools
        if any(tool not in member.tool_allowlist for tool in tools):
            raise _error(403, "denied", "Requested tools exceed the registered member allowlist")
        if not _artifacts_allowed(policy, payload.artifact_refs):
            raise _error(
                403,
                "denied",
                "An artifact reference is not authorized for this managed team",
            )
        if payload.artifact_refs:
            channel = StudioArtifactChannel()
            for ref in payload.artifact_refs:
                if not Path(channel.store.artifact_path(ref)).is_file():
                    raise _error(
                        503,
                        "dependency_unavailable",
                        "An authorized artifact is unavailable",
                    )
        if payload.task_id in team._tasks or any(
            ref not in team._tasks or team._tasks[ref].status != "done"
            for ref in payload.blocked_by
        ):
            raise _error(
                409,
                "conflict",
                "The task ID is in use or its dependencies have not completed",
            )
        policy_review = policy.get("requires_independent_review", False)
        if type(policy_review) is not bool:
            raise _error(403, "denied", "The managed review policy is invalid")
        review = policy_review or payload.requires_independent_review
        if review and not any(
            candidate.name != member.name for candidate in team.definition.members
        ):
            raise _error(
                409,
                "conflict",
                "The team has no independent member to review this task",
            )
        remaining = member.budget_tokens - int(
            self.dispatcher._merged_spend().get((payload.team, payload.member), 0)
        )
        execution_id = "te-" + uuid4().hex
        receipt = {
            "schema": SCHEMA,
            "execution_id": execution_id,
            "status_ref": f"{BASE}/{execution_id}",
            "status": "pending",
            "sequence": 1,
            "submitter_key_id": principal["key_id"],
            **{
                key: getattr(payload, key)
                for key in (
                    "work_item_id",
                    "workflow_run_id",
                    "stage_id",
                    "attempt_id",
                    "idempotency_key",
                    "team",
                    "member",
                    "task_id",
                    "artifact_refs",
                    "trace_context",
                    "blocked_by",
                )
            },
            "requires_independent_review": review,
            "review_state": "needs_review" if review else "none",
            "summary": "",
            "evidence_refs": [],
            "usage": None,
            "failure_category": None,
            "next_action": None,
        }
        slot = canonical([payload.workflow_run_id, payload.stage_id, payload.member])
        receipt, claimed = self.store.claim(
            receipt,
            scope,
            slot,
            digest,
            brief.token_budget,
            remaining,
            member.max_concurrency,
            {execution_id for execution_id, job in self.jobs.items() if not job.done()},
        )
        if not claimed:
            return self.current(self.store.get(receipt["execution_id"]))
        controlled = {
            **identity,
            **{
                key: receipt[key]
                for key in (
                    "execution_id",
                    "work_item_id",
                    "workflow_run_id",
                    "stage_id",
                    "attempt_id",
                    "artifact_refs",
                    "trace_context",
                    "requires_independent_review",
                    "blocked_by",
                )
            },
        }
        task = TeamTask(
            id=payload.task_id,
            title=payload.title,
            detail=payload.detail,
            assignee=payload.member,
            blocked_by=payload.blocked_by,
            artifact_refs=payload.artifact_refs,
            requires_independent_review=review,
            metadata={"team_execution": controlled},
        )
        try:
            team.add_task(task)
            self.dispatcher._persist_team(payload.team)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error(
                "Studio managed team state unavailable id=%s type=%s",
                execution_id,
                type(exc).__name__,
            )
            return self.store.update(receipt, "failed", failure_category="dependency_unavailable")
        job = asyncio.create_task(
            self.run(receipt, team, task, member, brief, tools), name=execution_id
        )
        self.jobs[execution_id] = job
        job.add_done_callback(lambda completed: self._reap(execution_id, completed))
        logger.info("Studio team execution accepted id=%s", execution_id)
        return receipt

    def _reap(self, execution_id: str, job: asyncio.Task) -> None:
        self.jobs.pop(execution_id, None)
        if not job.cancelled() and (error := job.exception()) is not None:
            logger.error(
                "Studio team execution owner failed id=%s type=%s",
                execution_id,
                type(error).__name__,
            )

    async def run(
        self,
        receipt: dict,
        team,
        task: TeamTask,
        member,
        brief: SpawnBrief,
        tools: list[str],
    ) -> None:
        execution_id = receipt["execution_id"]
        receipt = json.loads(self.store.get(execution_id)["snapshot"])
        if receipt["status"] == "cancelling":
            self._close_board_task(team, task)
            self.dispatcher._persist_team(receipt["team"])
            self.store.update(receipt, "cancelled", failure_category="cancelled")
            logger.info("Studio team execution cancelled before dispatch id=%s", execution_id)
            return
        receipt = self.store.update(receipt, "running")
        state = "outcome_unknown"
        category: str | None = "outcome_unknown"
        summary = ""
        usage = None
        interrupted = False
        actually_started = False
        try:
            team.transition_task(task.id, "in_progress")
            self.dispatcher._persist_team(receipt["team"])
            runner = _pin_model(
                self.dispatcher._agent_fn(managed=True), member_model(team, member.name)
            )

            # Harness v1 carries the built-in prompt/role restrictions; this adapter adds only
            # verified request linkage and narrows the trusted tool list, never replacing identity.
            async def run_member(spec, session):
                nonlocal interrupted, actually_started
                spec.metadata["team_execution"] = task.metadata["team_execution"]
                spec.metadata["brief_metadata"] = brief.metadata
                spec.tool_allowlist = sorted(session.allowed_tools)
                spec.permission_mode = session.permission_mode
                actually_started = True
                try:
                    return await runner(spec, session)
                except asyncio.CancelledError:
                    interrupted = True
                    raise

            context = [
                brief.objective,
                f"Task detail: {task.detail}",
                f"Output format: {brief.output_format}",
                f"Tool guidance: {brief.tool_guidance}",
                f"Boundaries: {brief.boundaries}",
            ]
            if task.artifact_refs:
                context.append("Authorized artifact references: " + ", ".join(task.artifact_refs))
            prepared = SpawnBrief(**{**asdict(brief), "objective": "\n\n".join(context)})
            result = await team.run_member(
                member,
                task.id,
                prepared,
                run_member,
                depth=brief.depth,
                parent_tools=tools,
            )
            receipt = json.loads(self.store.get(execution_id)["snapshot"])
            tokens = result.tokens_spent
            measured_usage = getattr(result, "usage", None)
            usage = (
                measured_usage
                if measured_usage and (tokens or measured_usage.get("total_tokens"))
                else None
            )
            if receipt["status"] == "cancelling" and (interrupted or not actually_started):
                state, category = "cancelled", "cancelled"
            elif result.status == "completed":
                summary = (result.summary or "")[:1200]
                if task.requires_independent_review:
                    state, category = "awaiting_review", None
                else:
                    team.transition_task(task.id, "done")
                    state, category = "completed", None
            elif result.status in {"failed", "capped"}:
                state = "failed"
                if tokens >= brief.token_budget or (
                    not actually_started and "budget exhausted" in (result.error or "")
                ):
                    category = "budget_exhausted"
                else:
                    category = "engine_failed"
            if state in {"cancelled", "failed"}:
                self._close_board_task(team, task)
            self.dispatcher._persist_team(receipt["team"])
        except asyncio.CancelledError:
            receipt = json.loads(self.store.get(execution_id)["snapshot"])
            if receipt["status"] == "cancelling" and (interrupted or not actually_started):
                state, category = "cancelled", "cancelled"
            else:
                state, category = "outcome_unknown", "outcome_unknown"
        except Exception as exc:  # noqa: BLE001 -- Unknown worker errors must leave a reconciliation receipt.
            logger.error(
                "Studio team execution did not finish cleanly id=%s type=%s",
                execution_id,
                type(exc).__name__,
            )
            state, category = (
                ("outcome_unknown", "outcome_unknown")
                if actually_started
                else ("failed", "dependency_unavailable")
            )
        actions = {
            "outcome_unknown": "reconcile",
            "awaiting_review": "await_independent_review",
        }
        self.store.update(
            receipt,
            state,
            failure_category=category,
            summary=summary,
            usage=usage,
            review_state=task.review_state,
            next_action=actions.get(state),
        )
        logger.info(
            "Studio team execution finished id=%s status=%s category=%s",
            execution_id,
            state,
            category,
        )

    @staticmethod
    def _close_board_task(team, task: TeamTask) -> None:
        if task.status in {"todo", "in_progress"}:
            # Harness models cancellation through blocked -> cancelled. Restore original dependencies.
            original = list(task.blocked_by)
            team.transition_task(task.id, "blocked", blocked_by=original or [task.id])
            team.transition_task(task.id, "cancelled", blocked_by=original)

    def review(self, principal: dict, receipt: dict, decision: ReviewIn) -> dict:
        team, policy, _, _ = self.binding(principal, receipt["team"], "review", receipt["member"])
        key_id = principal["key_id"]
        reviewer = policy["grants"][key_id].get("reviewer")
        submitter = receipt.get("submitter_key_id")
        if (
            not submitter
            or submitter == key_id
            or reviewer == receipt["member"]
            or not any(candidate.name == reviewer for candidate in team.definition.members)
        ):
            raise _error(403, "denied", "An independently bound reviewer is required")
        verdict = decision.verdict
        if receipt.get("reviewer") == reviewer and receipt["review_state"] == verdict:
            return receipt
        if receipt["status"] != "awaiting_review" or team.lifecycle != "ACTIVE":
            raise _error(409, "conflict", "The managed execution is not ready for review")
        task = team._tasks.get(receipt["task_id"])
        if (
            task is None
            or task.status != "in_progress"
            or task.review_state != "needs_review"
            or task.assignee != receipt["member"]
            or not task.requires_independent_review
            or task.metadata.get("team_execution", {}).get("execution_id")
            != receipt["execution_id"]
        ):
            raise _error(
                409,
                "outcome_unknown",
                "The task board and review receipt disagree; reconcile the execution",
            )
        team.record_review(task.id, reviewer, verdict)
        if verdict == "approved":
            team.transition_task(task.id, "done")
        else:
            self._close_board_task(team, task)
        self.dispatcher._persist_team(receipt["team"])
        updated = self.store.update(
            receipt,
            "completed" if verdict == "approved" else "failed",
            review_state=verdict,
            reviewer=reviewer,
            failure_category=None if verdict == "approved" else "denied",
            next_action=None,
        )
        logger.info(
            "Studio team execution reviewed id=%s verdict=%s",
            receipt["execution_id"],
            verdict,
        )
        return updated

    def cancel(self, receipt: dict) -> dict:
        if receipt["status"] not in {"pending", "running"}:
            return receipt
        entry = self.jobs.get(receipt["execution_id"])
        if entry is None or entry.done():
            raise _error(
                409,
                "outcome_unknown",
                "No live execution owner can confirm cancellation",
            )
        updated = self.store.update(receipt, "cancelling")
        if receipt["status"] == "running":
            entry.cancel()
        logger.info(
            "Studio team execution cancellation requested id=%s",
            receipt["execution_id"],
        )
        return updated


def _artifacts_allowed(policy: dict, refs: list[str]) -> bool:
    allowed = policy.get("artifact_refs", [])
    return isinstance(allowed, list) and all(ref in allowed for ref in refs)


def register_team_execution_http(
    app: FastAPI, daemon_getter: Callable, require_auth: Callable
) -> None:
    async def authorize(request: Request) -> dict:
        try:
            return await require_auth(request)
        except HTTPException as exc:
            if exc.status_code not in {401, 403}:
                raise
            raise _error(
                exc.status_code,
                "denied",
                "Studio team execution requires authentication",
            ) from exc

    auth_dependency = Depends(authorize)

    async def service() -> TeamExecutions:
        daemon = daemon_getter()
        handler = daemon._get_handler("teams.status") if daemon is not None else None
        dispatcher = getattr(handler, "__self__", None)
        if not isinstance(dispatcher, TeamsDispatcher):
            raise _error(503, "dependency_unavailable", "Studio team runtime is not attached")
        await dispatcher._ensure_restored()
        if dispatcher._persistence().failed:
            raise _error(
                503,
                "dependency_unavailable",
                "Studio managed execution state is unavailable",
            )
        if not hasattr(dispatcher, "_team_executions"):
            dispatcher._team_executions = TeamExecutions(dispatcher)
        return dispatcher._team_executions

    @app.post(BASE, status_code=202)
    async def submit(request: Request, principal: dict = auth_dependency):
        try:
            payload = await _parse(request)
            return _project((await service()).submit(principal, payload))
        except ExecutionConflict as exc:
            raise _error(409, "conflict", str(exc)) from exc
        except OverflowError as exc:
            raise _error(409, "budget_exhausted", str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            raise _error(
                503,
                "outcome_unknown",
                "Unable to confirm admission; reconcile using the original key",
            ) from exc

    @app.get(BASE + "/by-key")
    async def find(
        team: Identifier,
        idempotency_key: Identifier,
        principal: dict = auth_dependency,
    ):
        try:
            runtime = await service()
            _, _, _, scope = runtime.binding(principal, team, "query")
            return _project(
                runtime.load(runtime.store.by_key(scope, idempotency_key), principal, "query")
            )
        except (OSError, sqlite3.Error, ExecutionConflict) as exc:
            raise _error(503, "outcome_unknown", "Cannot confirm execution state") from exc

    async def lookup(
        execution_id: str, principal: dict, operation: str
    ) -> tuple[TeamExecutions, dict]:
        runtime = await service()
        return runtime, runtime.load(runtime.store.get(execution_id), principal, operation)

    @app.get(BASE + "/{execution_id}")
    async def query(execution_id: Identifier, principal: dict = auth_dependency):
        try:
            _, receipt = await lookup(execution_id, principal, "query")
            return _project(receipt)
        except (OSError, sqlite3.Error, ExecutionConflict) as exc:
            raise _error(503, "outcome_unknown", "Cannot confirm execution state") from exc

    @app.get(BASE + "/{execution_id}/result")
    async def result(execution_id: Identifier, principal: dict = auth_dependency):
        try:
            runtime, receipt = await lookup(execution_id, principal, "result")
            _, policy, _, _ = runtime.binding(
                principal, receipt["team"], "result", receipt["member"]
            )
            if not _artifacts_allowed(policy, receipt["artifact_refs"]):
                raise _error(
                    403,
                    "denied",
                    "Permission to read an artifact in the execution result was revoked",
                )
            return {key: value for key, value in receipt.items() if key != "submitter_key_id"}
        except (OSError, sqlite3.Error, ExecutionConflict) as exc:
            raise _error(503, "outcome_unknown", "Cannot confirm execution result") from exc

    @app.post(BASE + "/{execution_id}/review")
    async def review(request: Request, execution_id: Identifier, principal: dict = auth_dependency):
        try:
            decision = await _parse(request, ReviewIn)
            runtime, receipt = await lookup(execution_id, principal, "review")
            return _project(runtime.review(principal, receipt, decision))
        except (OSError, sqlite3.Error, RuntimeError, ExecutionConflict) as exc:
            raise _error(503, "outcome_unknown", "Cannot confirm independent review") from exc

    @app.post(BASE + "/{execution_id}/cancel")
    async def cancel(execution_id: Identifier, principal: dict = auth_dependency):
        try:
            runtime, receipt = await lookup(execution_id, principal, "cancel")
            return _project(runtime.cancel(receipt))
        except (OSError, sqlite3.Error, ExecutionConflict) as exc:
            raise _error(503, "outcome_unknown", "Cannot confirm cancellation") from exc
