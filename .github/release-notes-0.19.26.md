## v0.19.26

Supersedes v0.19.25. v0.19.25 was published from a pre-merge release branch and is missing the teams hardening fixes #943/#945/#946/#947; v0.19.26 contains every fix on main at the time of release.

Ships the role-HTTP surface (#921), cowork retrieval routing (#934), researcher ablation harness (#913), team-session chat forwarding (#933), tool-chain completeness hint (#939), apikey migration key_hash preservation (#936), gateway auth health remediation hint (#928), `FUSION_STUDIO_SOCKET` env override (#937), fusion-harness 0.55+ pin (#929), durable-task reporting for unregistered teams (#927), process-group cancel test stabilization (#930), and the teams runtime hardening batch #943/#945/#946/#947.

### Highlights

- **Role HTTP surface** (#921, `agent_runtime/api_server.py`): mandatory-auth POST `/v1/roles/{researcher,editor,patch,visual-qa}/runs` endpoints returning 202 + `run_id`, paired GET status/result routes, `x-trace-id` propagation. Real production adapters through `LLMGateway`/`FusionMLXClient`; bounded validated arXiv retrieval; base64 PNG/JPEG visual inputs with no arbitrary filesystem reads. Canonical role validation and structured error envelopes preserved.
- **Researcher retrieval routing** (#934): researcher role now calls cowork `fusion_retrieval_search` for the retrieval phase instead of ad-hoc fetching, with bounded result validation and structured error envelopes.
- **Researcher ablation harness** (#913): query-decomposition citation-pool ablation harness for reproducible researcher quality evaluation.
- **Team-session chat forwarding** (#933): `chat.send` on a team-session thread forwards the turn to the cowork messages endpoint instead of routing through the team kernel, preserving cross-runtime transcript continuity.
- **Tool-chain completeness hint** (#939): runtime now injects a system-head completeness hint when an LLM turn ends without tool calls but the tool chain is non-empty, prompting the model to finish the chain.
- **apikey migration key_hash preservation** (#936): legacy apikey index migration preserves `key_hash` instead of re-deriving, eliminating key-rotation false positives on upgrade.
- **Gateway auth health remediation hint** (#928): health check now distinguishes gateway auth rejection (401/403) from connectivity failure and emits a remediation hint pointing to `FUSION_MLX_API_KEY`.
- **`FUSION_STUDIO_SOCKET` env override** (#937): daemon honors `FUSION_STUDIO_SOCKET` as an explicit full-path UDS override, enabling co-located multi-instance test setups.
- **fusion-harness 0.55+ pin** (#929): admits fusion-harness 0.55+ gates for the release line.
- **Durable-task reporting for unregistered teams** (#927): `teams.status` now reports durable task work for unregistered teams instead of returning empty.
- **Operator identity addressing** (#945): roster identities carrying the `operator` capability can now be addressed through `teams.inbox`, `teams.inbox_typed`, `teams.inbox_respond`, and `teams.send` even though they are not `definition.members`. Repo-side overlay in `TeamsDispatcher`; the kernel path is untouched for pure member↔member traffic. Mailbox durability and `state.json` round-trip preserved.
- **Harness spend restore** (#946): `TeamsPersistence.restore_into()` previously gated harness-spend restoration behind `hasattr(type(team_rt), "_member_spent")`, which is always false because `_member_spent` is an instance attribute. Lead-path budget enforcement silently reset on every daemon restart. Now uses `getattr(team_rt, "_member_spent", None)` on the instance.
- **Verdict plan dedupe** (#947): observed a team grow 16 → 43 → 65 tasks across three lead runs because every verdict's re-stated plan inserted fresh rows for the same steps. `_create_tasks_from_plan()` now fingerprints each step as `(lowercased-whitespace-collapsed text, assignee_hint)` and reuses existing non-done lead-plan task ids; `depends_on` edges stay stable and done tasks do not block redo.
- **`teams.send` member hint** (#943): unknown sender/recipient errors now include `valid_members` so operators can self-correct without listing the team.

### Behavior changes this release

| Area | Before | After |
|---|---|---|
| Role HTTP surface | Roles (researcher/editor/patch/visual-qa) only callable in-process | Mandatory-auth POST `/v1/roles/{role}/runs` returning 202 + `run_id`; paired GET status/result; `x-trace-id` propagated; durable TaskStore records. |
| Researcher retrieval | Ad-hoc arXiv fetching | Bounded cowork `fusion_retrieval_search` with structured validation |
| Team-session chat | Routed through team kernel | Forwarded to cowork messages endpoint for transcript continuity |
| Tool-chain completeness | LLM turn could end with non-empty tool chain and no further calls | System-head completeness hint prompts model to finish the chain |
| apikey migration | `key_hash` re-derived on legacy index migration | Preserved through migration, eliminating rotation false positives |
| Gateway health | Auth failure indistinguishable from connectivity failure | 401/403 distinguished; remediation hint names `FUSION_MLX_API_KEY` |
| Daemon UDS path | Fixed | `FUSION_STUDIO_SOCKET` env accepted as full-path override |
| Harness pin | fusion-harness <0.55 | fusion-harness 0.55+ admitted |
| `teams.status` for unregistered teams | Empty | Reports durable task work |
| Operator addressing via teams.* | Roster identities with the `operator` capability could not be addressed (kernel rejected as `member_unknown`) | `teams.inbox`, `teams.inbox_typed`, `teams.inbox_respond`, `teams.send` accept operator-roster identities; pure member↔member traffic uses the kernel path unchanged. |
| Lead-path budget enforcement on restart | Harness-spend ledger silently reset to zero after daemon restart | `TeamsPersistence.restore_into()` correctly restores `_member_spent`; budget enforcement continuity preserved across restarts. |
| Lead verdict loop plan application | Each verdict re-stated plan inserted duplicate task rows; observed 16 → 65 task explosion | Plan steps are fingerprinted `(text, assignee_hint)`; non-done existing tasks are reused so ids and `depends_on` edges stay stable; done tasks do not block redo. |
| `teams.send` unknown-identity errors | Generic `member_unknown` error | Error payload includes `valid_members` listing the team's known member names for self-correction. |
| `team.roster_register` response | Bare record dict | Returns `{status:ok, ok:true}` envelope alongside the record for uniform caller gating. |

**Claim registry**: CL-064..073 (`insight/claims-registry.md`).
