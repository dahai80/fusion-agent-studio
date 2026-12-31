"""#921: durable asynchronous role HTTP service.

Exposes researcher / editor / patch / visual-qa as authenticated 202-run
endpoints backed by pre-claimed TaskStore records and background execution.
Model work goes through the daemon-wired LLMGateway via GatewayStructuredClient
(no second MLX transport); visual inputs are validated bounded base64
PNG/JPEG only — caller filesystem paths are never read.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_runtime.errors import ErrorCode, ErrorResponse
from agent_runtime.role_adapters import (
    ArxivSearchTool,
    GatewayStructuredClient,
    RoleValidationError,
)
from agent_runtime.task_store import Task

logger = logging.getLogger(__name__)

# Public contract status spelling (issue #906/#907 consumers, e.g. the cowork
# deck pipeline, poll for "cancelled"); the TaskStore spells it "canceled".
_STATUS_PUBLIC_ALIASES = {"canceled": "cancelled"}


def _public_status(status: str) -> str:
    return _STATUS_PUBLIC_ALIASES.get(status, status)


MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_JSON_BYTES = 256 * 1024
MAX_SLIDES = 20
PNG_MAGIC = "iVBORw0KGgo"
JPEG_MAGIC = "/9j/"

Runner = Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]]
_ROLE_RUNNERS: dict[str, Runner] = {}
_background_tasks: set[asyncio.Task] = set()


@dataclass
class _RoleDeps:
    daemon_getter: Callable[[], Any]
    gateway_getter: Callable[[], Any]


_deps: _RoleDeps | None = None


class SlideImageIn(BaseModel):
    slide_id: str = Field(min_length=1, max_length=128)
    image_b64: str = Field(min_length=1)


class ResearcherRunRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    gap_queries: list[str] = Field(default_factory=list, max_length=20)
    tenant_id: str | None = Field(default=None, max_length=128)
    attachments: list[str] = Field(default_factory=list, max_length=20)


# `schema` is the canonical cowork contract field name; alias a pydantic-safe
# attribute name and dump by alias so the wire format keeps `schema`.
class EditorRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    prompt: str = Field(min_length=1, max_length=8000)
    deck_schema: dict[str, Any] = Field(default_factory=dict, alias="schema")
    dossier: dict[str, Any] = Field(default_factory=dict)


class PatchRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    patch_schema: dict[str, Any] = Field(default_factory=dict, alias="schema")
    current_ast: dict[str, Any]
    dirty_slide_ids: list[str] = Field(min_length=1, max_length=200)
    gate_findings: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    patch_instructions: dict[str, str] = Field(default_factory=dict)


class VisualQaRunRequest(BaseModel):
    slides: list[SlideImageIn] = Field(min_length=1, max_length=MAX_SLIDES)
    slide_layouts: dict[str, str] = Field(default_factory=dict)
    theme_id: str = Field(default="default", max_length=128)


def _model_name(model: Any) -> str:
    return str(getattr(model, "_default_model", "") or "")


def _annotate_offline_degradation(dossier: Any, search: Any) -> None:
    # Issue #934: cowork's privacy fence went offline — private-source
    # citations pass GATE_RESEARCH with the degraded-quality flag instead
    # of failing the gate on missing public hits.
    if getattr(search, "last_degraded_mode", "") != "offline" or not isinstance(dossier, dict):
        return
    dossier["degraded"] = True
    dossier["degraded_mode"] = "offline"


def _build_research_search(payload: dict[str, Any]) -> Any:
    # Issue #934: when FUSION_RETRIEVAL_MCP_URL points at cowork's MCP
    # server, route retrieval through `fusion_retrieval_search` (privacy
    # fence enforced cowork-side); otherwise fall back to bounded arXiv.
    from agent_runtime.role_adapters import McpRetrievalSearch

    mcp_url = os.environ.get("FUSION_RETRIEVAL_MCP_URL", "").strip()
    if not mcp_url:
        return ArxivSearchTool()
    from tools.mcp_tool import HTTPMCPTransport

    # issue #935: cowork MCP may require a Bearer token (config mcp.auth_token).
    token = os.environ.get("FUSION_RETRIEVAL_MCP_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    tenant_id = (payload.get("tenant_id") or "").strip() or None
    attachments = [str(a)[:8000] for a in (payload.get("attachments") or []) if a]
    # Issue #996: "default" is the placeholder tenant identity issues to
    # ordinary sessions — attribution, not an enterprise privacy scope. It
    # must select "both" legs; only a real tenant scope fences private-only.
    # Issue #1001: "community" is fusion-identity's registration_default_tenant
    # (the public tenant every self-serve account joins) — same placeholder
    # semantics, same "both" requirement.
    tenant_scoped = bool(tenant_id) and tenant_id not in {"default", "community"}
    return McpRetrievalSearch(
        HTTPMCPTransport(mcp_url, headers=headers),
        mode="private" if tenant_scoped else ("both" if tenant_id else "public"),
        tenant_id=tenant_id,
        attachments=attachments,
    )


async def _run_researcher(gateway: Any, payload: dict[str, Any]) -> dict[str, Any]:
    from agent_runtime.researcher import ResearcherAgent

    if gateway is None:
        raise RoleValidationError("ROLE_GATEWAY_UNAVAILABLE", "Model gateway is not wired")
    client = GatewayStructuredClient(gateway, _model_name(gateway))
    search = _build_research_search(payload)
    agent = ResearcherAgent(search_tool=search, llm=client)
    dossier, tokens = await agent.run_researcher(
        payload["job_id"], payload["prompt"], payload.get("gap_queries") or None
    )
    _annotate_offline_degradation(dossier, search)
    logger.info("role researcher run %s completed tokens=%d", payload["job_id"], tokens)
    return {"dossier": dossier, "total_tokens": tokens}


async def _run_editor(gateway: Any, payload: dict[str, Any]) -> dict[str, Any]:
    from agent_runtime.editor import EditorAgent

    if gateway is None:
        raise RoleValidationError("ROLE_GATEWAY_UNAVAILABLE", "Model gateway is not wired")
    client = GatewayStructuredClient(gateway, _model_name(gateway))
    agent = EditorAgent(client)
    deck, tokens = await agent.plan_ast_chunked(
        payload["job_id"], payload["prompt"], payload["schema"], payload.get("dossier") or {}
    )
    logger.info("role editor run %s completed tokens=%d", payload["job_id"], tokens)
    return {"deck": deck, "total_tokens": tokens}


async def _run_patch(gateway: Any, payload: dict[str, Any]) -> dict[str, Any]:
    from agent_runtime.editor import EditorAgent

    if gateway is None:
        raise RoleValidationError("ROLE_GATEWAY_UNAVAILABLE", "Model gateway is not wired")
    client = GatewayStructuredClient(gateway, _model_name(gateway))
    agent = EditorAgent(client)
    operations, tokens = await agent.generate_slide_patches(
        payload["job_id"],
        payload["schema"],
        payload["current_ast"],
        payload["dirty_slide_ids"],
        payload.get("gate_findings") or [],
        payload.get("visual_defects") or {},
        payload.get("patch_instructions") or {},
    )
    logger.info("role patch run %s completed tokens=%d", payload["job_id"], tokens)
    return {"operations": operations, "total_tokens": tokens}


async def _run_visual_qa(gateway: Any, payload: dict[str, Any]) -> dict[str, Any]:
    from agent_runtime.visual_qa import VisualQAAgent

    if gateway is None:
        raise RoleValidationError("ROLE_GATEWAY_UNAVAILABLE", "Model gateway is not wired")
    client = GatewayStructuredClient(gateway, _model_name(gateway))
    agent = VisualQAAgent(client)
    tmp_paths: list[str] = []
    renders: list[dict[str, Any]] = []
    try:
        for index, slide in enumerate(payload["slides"]):
            raw = base64.b64decode(slide["image_b64"], validate=True)
            suffix = ".jpg" if raw[:3] == b"\xff\xd8\xff" else ".png"
            with tempfile.NamedTemporaryFile(
                prefix="fusion-role-vqa-", suffix=suffix, delete=False
            ) as handle:
                handle.write(raw)
                tmp_paths.append(handle.name)
            renders.append(
                {
                    "slide_id": slide["slide_id"],
                    "image_uri": "file://" + handle.name,
                    "page_index": index,
                }
            )
        result, tokens = await agent.run_visual_qa(
            payload["job_id"],
            renders,
            slide_layouts=payload.get("slide_layouts") or {},
            theme_id=payload.get("theme_id") or "default",
            total_pages=len(renders),
        )
    finally:
        for path in tmp_paths:
            Path(path).unlink(missing_ok=True)
    assessments = result.get("slides", []) if isinstance(result, dict) else []
    keyed: dict[str, Any] = {}
    for assessment in assessments:
        slide_id = str(assessment.get("slide_id", ""))
        if slide_id:
            keyed[slide_id] = assessment
    logger.info("role visual-qa run %s completed tokens=%d", payload["job_id"], tokens)
    return {"slide_assessments": keyed, "total_tokens": tokens}


_ROLE_RUNNERS.update(
    {
        "researcher": _run_researcher,
        "editor": _run_editor,
        "patch": _run_patch,
        "visual-qa": _run_visual_qa,
    }
)


def _role_error(
    status_code: int,
    message: str,
    param: str = "",
    details: list[dict[str, Any]] | None = None,
    trace_id: str = "",
) -> HTTPException:
    err = ErrorResponse.from_error_code(ErrorCode.PARAM_FORMAT_ERROR, param=param or None)
    err.message = message
    error: dict[str, Any] = err.to_dict()
    if details:
        error["details"] = details
    detail: dict[str, Any] = {"error": error}
    if trace_id:
        detail["trace_id"] = trace_id
    return HTTPException(status_code=status_code, detail=detail)


async def _parse_body(
    request: Request, model_cls: type[BaseModel], trace_id: str
) -> dict[str, Any]:
    content_length = int(request.headers.get("content-length", 0) or 0)
    if content_length > MAX_JSON_BYTES + MAX_IMAGE_BYTES * MAX_SLIDES:
        raise _role_error(413, "request body exceeds size limit", trace_id=trace_id)
    try:
        raw = await request.json()
    except Exception as exc:
        logger.warning("role run body parse failed: %s", exc)
        raise _role_error(422, "body must be valid JSON", param="body", trace_id=trace_id) from exc
    if not isinstance(raw, dict):
        raise _role_error(422, "body must be a JSON object", param="body", trace_id=trace_id)
    try:
        model = model_cls(**raw)
    except ValidationError as exc:
        details = [
            {
                "param": ".".join(str(part) for part in err.get("loc", [])),
                "issue": err.get("msg", ""),
            }
            for err in exc.errors()
        ]
        logger.warning("role run validation failed: %s", details)
        raise _role_error(
            422, "request validation failed", param="body", details=details, trace_id=trace_id
        ) from exc
    payload = model.model_dump(by_alias=True)
    serialized = json.dumps(payload, ensure_ascii=False, default=str)
    if len(serialized.encode("utf-8")) > MAX_JSON_BYTES + MAX_IMAGE_BYTES * MAX_SLIDES:
        raise _role_error(413, "request payload exceeds size limit", trace_id=trace_id)
    return payload


def _validate_visual_payload(payload: dict[str, Any], trace_id: str) -> None:
    seen: set[str] = set()
    for slide in payload["slides"]:
        slide_id = slide["slide_id"]
        if slide_id in seen:
            raise _role_error(
                422,
                f"duplicate slide_id: {slide_id}",
                param="slides",
                trace_id=trace_id,
            )
        seen.add(slide_id)
        image_b64 = slide["image_b64"]
        if not (image_b64.startswith(PNG_MAGIC) or image_b64.startswith(JPEG_MAGIC)):
            raise _role_error(
                422,
                f"unsupported image format for slide {slide_id}: PNG or JPEG base64 required",
                param="slides.image_b64",
                trace_id=trace_id,
            )
        decoded_size = len(image_b64) * 3 // 4
        if decoded_size > MAX_IMAGE_BYTES:
            raise _role_error(
                413,
                f"slide {slide_id} image exceeds {MAX_IMAGE_BYTES} byte limit",
                param="slides.image_b64",
                trace_id=trace_id,
            )


def _build_run_gateway(base_gateway: Any, _role_model_override: str = "") -> Any:
    # Each role run executes on its own worker-thread event loop. A shared
    # FusionMLXClient caches one httpx.AsyncClient bound to the first loop;
    # reusing it from a later loop fails with "Event loop is closed" once the
    # upstream keep-alive connection is reused. Clone the gateway per run so
    # every run owns a fresh transport with the same endpoint/key/model.
    if base_gateway is None:
        return None
    from agent_runtime.llm_gateway import LLMGateway
    from server.fusion_mlx_client import FusionMLXClient

    default_model = _role_model_override or str(getattr(base_gateway, "_default_model", "") or "")
    gateway = LLMGateway(default_model=default_model)
    client = getattr(base_gateway, "_default_client", None)
    if client is not None:
        gateway.set_default_client(
            FusionMLXClient(
                base_url=getattr(client, "base_url", "") or "",
                api_key=getattr(client, "api_key", None),
                timeout=getattr(client, "timeout", None),
                default_model=getattr(client, "default_model", "") or "",
            )
        )
    return gateway


def _spawn_execution(store: Any, task_id: str, role: str, payload: dict[str, Any]) -> None:
    # Dedicated worker thread with its own loop: model runs are long and must
    # not tie up the request loop; also keeps runs alive across test-client
    # request cycles where per-request loops would cancel create_task jobs.
    def runner() -> None:
        try:
            override = ""
            if role == "visual-qa":
                override = os.environ.get("FUSION_ROLE_VQA_MODEL", "").strip()
            gateway = _build_run_gateway(
                _deps.gateway_getter() if _deps else None, _role_model_override=override
            )
            asyncio.run(_execute_role_task(store, task_id, role, payload, gateway))
        except Exception:
            logger.exception("role run %s (%s) executor crashed", task_id, role)

    threading.Thread(target=runner, name=f"role-http-{task_id}", daemon=True).start()


async def _execute_role_task(
    store: Any, task_id: str, role: str, payload: dict[str, Any], gateway: Any = None
) -> None:
    try:
        store.update_status(task_id, "running")
        runner = _ROLE_RUNNERS.get(role)
        if runner is None:
            raise RoleValidationError("ROLE_UNSUPPORTED", f"unsupported role: {role}")
        result = await runner(gateway, payload)
        store.update_status(task_id, "completed", last_result=result)
        logger.info("role run %s (%s) completed", task_id, role)
    except RoleValidationError as exc:
        error = exc.to_dict()
        store.update_status(
            task_id,
            "failed",
            last_result={"error": error},
            last_error=json.dumps(error, ensure_ascii=False),
        )
        logger.warning("role run %s (%s) failed: %s", task_id, role, error.get("code"))
    except Exception as exc:
        logger.exception("role run %s (%s) crashed", task_id, role)
        error = {"code": "ROLE_RUN_FAILED", "message": str(exc)}
        store.update_status(
            task_id,
            "failed",
            last_result={"error": error},
            last_error=str(exc),
        )


def register_role_http(
    app: FastAPI,
    daemon_getter: Callable[[], Any],
    require_auth: Callable[[Request], Any],
    gateway_getter: Callable[[], Any],
) -> None:
    global _deps
    _deps = _RoleDeps(daemon_getter=daemon_getter, gateway_getter=gateway_getter)

    async def _submit(role: str, request: Request, model_cls: type[BaseModel]) -> dict[str, Any]:
        trace_id = request.headers.get("x-trace-id", "")
        daemon = daemon_getter()
        if daemon is None:
            raise _role_error(
                503,
                "daemon not attached; role runs require daemon mode",
                trace_id=trace_id,
            )
        store = daemon._get_task_store()
        payload = await _parse_body(request, model_cls, trace_id)
        if role == "visual-qa":
            _validate_visual_payload(payload, trace_id)
        payload["role"] = role
        payload["trace_id"] = trace_id
        task = store.submit(
            Task(
                task_id="",
                title=f"role:{role}",
                description=f"#921 role run {role}",
                input=json.dumps(payload, ensure_ascii=False, default=str),
                status="pending",
                owner_agent="role-http",
            )
        )
        payload["job_id"] = task.task_id
        _spawn_execution(store, task.task_id, role, payload)
        logger.info("role run submitted role=%s run_id=%s trace=%s", role, task.task_id, trace_id)
        return {
            "run_id": task.task_id,
            "role": role,
            "status": task.status,
            "trace_id": trace_id,
        }

    def _load_task(store: Any, run_id: str, trace_id: str) -> Task:
        task = store.get(run_id)
        if task is None:
            raise _role_error(
                404, f"role run not found: {run_id}", param="run_id", trace_id=trace_id
            )
        return task

    @app.post("/v1/roles/researcher/runs", status_code=202, dependencies=[Depends(require_auth)])
    async def submit_researcher(request: Request):
        return await _submit("researcher", request, ResearcherRunRequest)

    @app.post("/v1/roles/editor/runs", status_code=202, dependencies=[Depends(require_auth)])
    async def submit_editor(request: Request):
        return await _submit("editor", request, EditorRunRequest)

    @app.post("/v1/roles/patch/runs", status_code=202, dependencies=[Depends(require_auth)])
    async def submit_patch(request: Request):
        return await _submit("patch", request, PatchRunRequest)

    @app.post("/v1/roles/visual-qa/runs", status_code=202, dependencies=[Depends(require_auth)])
    async def submit_visual_qa(request: Request):
        return await _submit("visual-qa", request, VisualQaRunRequest)

    @app.get("/v1/roles/runs/{run_id}", dependencies=[Depends(require_auth)])
    async def role_run_status(run_id: str, request: Request):
        trace_id = request.headers.get("x-trace-id", "")
        daemon = daemon_getter()
        if daemon is None:
            raise _role_error(503, "daemon not attached", trace_id=trace_id)
        store = daemon._get_task_store()
        task = _load_task(store, run_id, trace_id)
        try:
            stored = json.loads(task.input) if task.input else {}
        except (ValueError, TypeError):
            stored = {}
        return {
            "run_id": task.task_id,
            "role": stored.get("role", ""),
            "status": _public_status(task.status),
            "trace_id": stored.get("trace_id", ""),
            "created_at": task.created_at,
            "updated_at": task.updated_at,
        }

    @app.get("/v1/roles/runs/{run_id}/result", dependencies=[Depends(require_auth)])
    async def role_run_result(run_id: str, request: Request):
        trace_id = request.headers.get("x-trace-id", "")
        daemon = daemon_getter()
        if daemon is None:
            raise _role_error(503, "daemon not attached", trace_id=trace_id)
        store = daemon._get_task_store()
        task = _load_task(store, run_id, trace_id)
        try:
            stored = json.loads(task.input) if task.input else {}
        except (ValueError, TypeError):
            stored = {}
        body: dict[str, Any] = {
            "run_id": task.task_id,
            "role": stored.get("role", ""),
            "status": _public_status(task.status),
            "trace_id": stored.get("trace_id", ""),
        }
        if task.status == "failed":
            last = task.last_result if isinstance(task.last_result, dict) else {}
            body["error"] = last.get("error") or {
                "code": "ROLE_RUN_FAILED",
                "message": task.last_error,
            }
        elif task.status == "completed":
            body["result"] = task.last_result if isinstance(task.last_result, dict) else {}
        else:
            body["result"] = None
        return body

    @app.post("/v1/roles/runs/{run_id}/cancel", dependencies=[Depends(require_auth)])
    async def role_run_cancel(run_id: str, request: Request):
        # Issue #907: cascading cancellation — callers (cowork deck pipeline
        # wall-clock timeouts) need a real cancel; the TaskStore rejects late
        # status writes after cancellation, so the worker thread cannot
        # resurrect a cancelled run as completed.
        trace_id = request.headers.get("x-trace-id", "")
        daemon = daemon_getter()
        if daemon is None:
            raise _role_error(503, "daemon not attached", trace_id=trace_id)
        store = daemon._get_task_store()
        task = _load_task(store, run_id, trace_id)
        try:
            stored = json.loads(task.input) if task.input else {}
        except (ValueError, TypeError):
            stored = {}
        cancelled = store.cancel(run_id)
        status = _public_status(store.get(run_id).status if store.get(run_id) else task.status)
        logger.info(
            "role run cancel run_id=%s cancelled=%s status=%s trace=%s",
            run_id,
            cancelled,
            status,
            trace_id,
        )
        return {
            "run_id": task.task_id,
            "role": stored.get("role", ""),
            "status": status,
            "cancelled": cancelled,
            "trace_id": stored.get("trace_id", ""),
        }
