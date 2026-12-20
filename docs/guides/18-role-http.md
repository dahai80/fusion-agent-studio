---
doc_id: fusion-agent-studio/guide/18-role-http
product: fusion-agent-studio
class: platform
entry: service
doc_type: guide
title: {zh: Role HTTP service, en: Role HTTP service}
audience: engineer
status: draft
version: 0.19.24
updated: 2026-12-16
owner: "@dahai"
source_of_truth:
  - agent_runtime/role_http.py
  - agent_runtime/role_adapters.py
  - tests/proof/prove_role_http.py
---

# Role HTTP service

Researcher, editor, patch editor, and visual QA are exposed as authenticated
asynchronous HTTP runs. Each submission pre-claims a durable `TaskStore`
record, executes the role's real model work in a background worker through
the daemon-wired `LLMGateway` (the only MLX transport), and returns `202`
before any model call finishes. Callers poll for the result.

Base URL: `http://127.0.0.1:11442` (the HTTP surface of the daemon).

## Authentication

Every role route uses mandatory API-key auth — there is no local trusted
mode. Send `x-api-key: <key>` (or `Authorization: Bearer <key>`). Missing or
invalid keys return the structured error envelope and create no task:

```json
{"detail": {"error": {"code": "API_KEY_MISSING", "type": "auth_error", "message": "...", "user_message": "..."}}, "trace_id": "..."}
```

## Trace propagation

Send `x-trace-id: <id>` on submission. The id is echoed on the `202` body,
on status/result polls, and on structured validation errors; it is stored
with the task so later polls return it even without the header.

## Submit a run

`POST /v1/roles/{role}/runs` with `role` in `researcher`, `editor`, `patch`,
`visual-qa`. Response is `202`:

```json
{"run_id": "task_1734..._1", "role": "researcher", "status": "pending", "trace_id": "..."}
```

### Researcher

```json
{"prompt": "survey MLX kernels", "gap_queries": ["quantization"]}
```

- `prompt` (string, 1..8000) — required.
- `gap_queries` (string list, max 20) — optional follow-up queries.

Academic/web retrieval uses bounded arXiv Atom API requests (max 10 results,
1 MB response cap, canonical `https://arxiv.org/` source URLs).

### Editor

```json
{"prompt": "build deck", "schema": {"layout_budgets": {}}, "dossier": {}}
```

- `schema` (object) — deck layout schema, required.
- `dossier` (object) — research dossier from a researcher run.

### Patch editor

```json
{
  "schema": {"layout_budgets": {}},
  "current_ast": {"slides": [{"slide_id": "s1"}]},
  "dirty_slide_ids": ["s1"],
  "gate_findings": [{"slide_id": "s1", "issues": ["overflow"]}],
  "patch_instructions": {"s1": "shrink body"}
}
```

- `gate_findings` maps to static diagnostics; `patch_instructions` to forced
  L1 downgrade instructions. `visual_defects` (object of slide id to defect
  list) is also accepted.

### Visual QA

```json
{"slides": [{"slide_id": "s1", "image_b64": "<base64 PNG or JPEG>"}],
 "slide_layouts": {"s1": "title"}, "theme_id": "default"}
```

- 1..20 slides; each image must be base64 PNG (magic `iVBORw0KGgo`) or JPEG
  (magic `/9j/`), decoded size at most 8 MB.
- Arbitrary caller filesystem URIs are never read — images arrive as
  validated base64 and are written to service-owned temporary files only.

### Limits

Non-image JSON payloads are capped at 256 KB; total request bodies at
256 KB + 8 MB x 20 slides. Oversized requests return `413` with the
structured envelope.

## Poll status and result

- `GET /v1/roles/runs/{run_id}` — `{run_id, role, status, trace_id,
  created_at, updated_at}`; `status` is `pending`, `running`, `completed`,
  or `failed`.
- `GET /v1/roles/runs/{run_id}/result` — while pending/running,
  `result` is `null`. On completion, `result` carries the role-specific
  fields plus `total_tokens`. On failure, `error` carries the structured
  model/transport error (`code`, `message`, optional `details`).

Canonical result shapes:

| Role | `result` |
|------|----------|
| researcher | `{"dossier": {...}, "total_tokens": N}` |
| editor | `{"deck": {...}, "total_tokens": N}` |
| patch | `{"operations": [...], "total_tokens": N}` |
| visual-qa | `{"slide_assessments": {"<slide_id>": {...}}, "total_tokens": N}` |

Unknown run ids return a structured `404`. A model returning malformed JSON
(or a transport error) fails the run with `MODEL_OUTPUT_INVALID` /
`MODEL_TRANSPORT_ERROR` details — it never hangs the poller.

Error semantics:

- `MODEL_OUTPUT_INVALID` — after one automatic resample, the model still
  produced no parseable JSON object. Structured runs never send
  `response_format` (complex grammar compilation on some engines can
  return zero tokens or hang); the JSON Schema is injected into the
  prompt instead.
- `MODEL_UNSUPPORTED_MODALITY` — the configured role model rejected image
  input. Point `visual-qa` at a vision-capable model via
  `FUSION_ROLE_VQA_MODEL` (the run gateway is cloned with that
  `default_model`; text roles keep the pinned default).

## Executable proof

```bash
python tests/proof/prove_role_http.py
```
