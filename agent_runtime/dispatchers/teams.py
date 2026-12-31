# Issue #707 (T3): teams.* dispatcher — kernel TeamRuntime facade.
#
# agent-studio is the roster holder (design doc
# fusion-insight/fusion-team-architecture-2026-11-14.md §5.1): this module
# translates RPC params into kernel TeamDefinition/TeamTask/TeamMessage and
# delegates ALL mechanisms to fusion_harness.team_runtime (lifecycle state
# machine, task board, mailbox, persistence). Judgment (assignment, lead
# decisions) stays consumer-side — the kernel never assigns.
#
# Negative cases are rejected here BEFORE any worker starts: incomplete
# briefs, brief tools outside the member allowlist, brief budget above the
# member cap, and operations in the wrong lifecycle state (kernel raises
# TeamStateError; the member-cap/tool checks are pre-flight here so no
# SubagentRunner session is ever created for a doomed run).
#
# Auth: teams.* handlers are NOT in rpc_auth.PRE_AUTH_ALLOWLIST, so they sit
# at the same protection level as subagent.run (#326 deny-by-default flow).
import inspect
import json
import logging
import os

from .base import SubDispatcher

logger = logging.getLogger(__name__)


def member_environment_facts() -> str:
    """Issue #866 follow-up: deterministic per-dispatch environment block.
    Members alternate between sandboxed dispatches (session workdir mounted
    at /workspace) and local dispatches (no /workspace on the host); after
    compaction the working convention is lost and the member burns its
    budget re-probing the environment (measured: a 410k-token attempt died
    on exactly that loop). No model involvement — resolved at dispatch.
    """
    try:
        from tools.file_tools import workspace_root

        root = str(workspace_root())
    except Exception:
        from pathlib import Path

        root = str(Path.home() / ".fusion-agent-studio" / "workspaces")
    return (
        "[environment facts] Terminal and file tools run either in a sandbox "
        "(the session workdir is mounted at /workspace) or directly on the "
        f"host, where /workspace does not exist — the same content is at "
        f"{root}. If a /workspace path fails, switch to the absolute host "
        "path above; never probe the environment (uname/ip/route/sysctl are "
        "forbidden — every failed probe burns budget). Use absolute paths "
        "from NOTES.md verbatim; re-read narrowly, do not re-derive."
    )


# #781: kernel message types that surface as actionable inbox cards
# (web-shell#177 R3). shutdown_response is a reply type, not a card.
TYPED_INBOX_TYPES = ("plan_approval", "shutdown_request", "destructive_gate")


class MemberBudgetExhausted(Exception):
    # Issue #859: cumulative per-member spend crossed the declared cap.
    # budget_tokens is a per-member dispatch ceiling across ALL runs, not a
    # per-run cap — the lead must see budget_exhausted instead of silently
    # overspending (observed 1.4M tokens against a 400k cap).
    pass


def validate_member_constraints(definition, member_name: str, brief_raw: dict):
    # Pre-flight (before any worker): brief completeness is enforced by
    # brief_from_event; budget can only TIGHTEN (brief above the member cap
    # is rejected, never silently clamped). Shared by the dispatcher and the
    # lead tools (#707).
    from fusion_harness.spawn_protocol import SpawnBriefError, brief_from_event

    brief = brief_from_event(dict(brief_raw or {}))
    member = definition.member(str(member_name or ""))
    if brief.token_budget > member.budget_tokens:
        raise SpawnBriefError(
            f"brief token_budget {brief.token_budget} exceeds member cap "
            f"{member.budget_tokens} ({member.name})"
        )
    return brief, member


def reject_tools_outside_allowlist(member, requested: list) -> None:
    if not member.tool_allowlist:
        return
    outside = [t for t in requested if t not in member.tool_allowlist]
    if outside:
        raise ValueError(f"tools outside member allowlist ({member.name}): {', '.join(outside)}")


def member_persona_gate(member):
    # Persona bridge (#707): TeamMember.skills IS the #482 persona skills
    # allowlist — the same list shape PersonaGate.skill_allowed enforces, so
    # consumers can gate a member's skill usage with the existing mechanism.
    from ..persona_gate import PersonaGate

    return PersonaGate({"skills": list(member.skills)})


_MODEL_NAME_MAX = 200


def _member_models(members) -> dict:
    """Collect {member name: model} pins from raw member specs."""
    out: dict[str, str] = {}
    for m in members:
        if not isinstance(m, dict):
            continue
        model = str(m.get("model", "") or "").strip()
        if not model:
            continue
        if len(model) > _MODEL_NAME_MAX or any(c.isspace() for c in model):
            raise ValueError("invalid model %r for member %s" % (model[:40], m.get("name")))
        out[str(m.get("name", "") or "")] = model
    return out


def member_model(team_rt, name: str) -> str:
    """The model pinned for a member at registration, or "" (gateway default)."""
    pins = (getattr(team_rt.definition, "metadata", None) or {}).get("member_models") or {}
    return str(pins.get(name, "") or "") if isinstance(pins, dict) else ""


def _pin_model(agent_fn, model: str):
    """Wrap agent_fn so the spawned subagent runs on the pinned model."""
    if not model:
        return agent_fn

    async def _fn(spec, session):
        md = getattr(spec, "metadata", None)
        if isinstance(md, dict) and not md.get("model"):
            md["model"] = model
        return await agent_fn(spec, session)

    return _fn


def teams_state_root() -> str:
    from ..paths import studio_home

    return str(studio_home() / "teams")


SPEC_FILENAME = "SPEC.md"

_SPEC_SKELETON = """# SPEC — {name}

Single source of truth for team conventions and role boundaries. The lead
consults this file before dividing new tasks; members receive the relevant
sections through their brief injection (harness side).

## Roles

## Conventions

## Interfaces

## Current split
"""


def team_spec_path(team_rt) -> str:
    return str(team_rt.state_dir) + "/" + SPEC_FILENAME


def _normalized_definition(raw: dict) -> dict:
    # Issue #989: register comparison normalizes the raw params so a caller
    # re-declaring the same team (member order, spec reseed text) is treated
    # as idempotent; spec is excluded because SPEC.md is seeded exactly once
    # by design (#745) and edited via teams.spec_write.
    norm = {k: v for k, v in (raw or {}).items() if k not in ("spec", "spec_text")}
    members = norm.get("members")
    if isinstance(members, list):
        norm["members"] = sorted(
            (m for m in members if isinstance(m, dict)),
            key=lambda m: str(m.get("name", "")),
        )
    return norm


def _definition_diff(saved: dict, raw: dict) -> list:
    # Issue #989: field-level diff between the registered definition params
    # and an incoming re-register, so definition drift surfaces instead of
    # silently keeping (or clobbering) the live team.
    a = _normalized_definition(saved)
    b = _normalized_definition(raw)
    diff = []
    for key in sorted(set(a) | set(b)):
        va = json.dumps(a.get(key), sort_keys=True, default=str)
        vb = json.dumps(b.get(key), sort_keys=True, default=str)
        if va != vb:
            diff.append("%s: %s -> %s" % (key, va[:120], vb[:120]))
    return diff


def _init_spec_file(state_dir: str, team_name: str, initial_text: str):
    # #745: teams.register seeds SPEC.md exactly once — a pre-existing file
    # (e.g. from a re-register or manual edit) is never clobbered.
    path = state_dir + "/" + SPEC_FILENAME
    if os.path.exists(path):
        logger.info("teams.register spec exists, leaving untouched path=%s", path)
        return None
    try:
        text = initial_text.strip() or _SPEC_SKELETON.format(name=team_name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text if text.endswith("\n") else text + "\n")
    except OSError as e:
        logger.warning("teams.register spec init failed path=%s err=%s", path, e)
        return e
    logger.info("teams.register spec seeded path=%s", path)
    return None


class TeamsDispatcher(SubDispatcher):
    # Issue #895: team state must survive daemon restarts. Every handler
    # entry restores persisted teams once; handlers whose success mutates
    # durable state also flush a persistence snapshot after they return.
    _PERSIST_AFTER = frozenset(
        {
            "teams.register",
            "teams.add_task",
            "teams.transition",
            "teams.claim_task",
            "teams.run_member",
            "teams.send",
            "teams.broadcast",
            "teams.inbox_respond",
            "teams.memory_write",
            "teams.pause",
            "teams.resume",
            "teams.supplement",
            "teams.wakeup_create",
            "teams.lead_start",
            "teams.lead_stop",
        }
    )

    def get_handlers(self) -> dict:
        handlers = {
            "teams.register": self._handle_register,
            "teams.add_task": self._handle_add_task,
            "teams.transition": self._handle_transition,
            "teams.claim_task": self._handle_claim_task,
            "teams.run_member": self._handle_run_member,
            "teams.send": self._handle_send,
            "teams.broadcast": self._handle_broadcast,
            "teams.inbox": self._handle_inbox,
            "teams.inbox_typed": self._handle_inbox_typed,
            "teams.inbox_respond": self._handle_inbox_respond,
            "teams.status": self._handle_status,
            "teams.pause": self._handle_pause,
            "teams.resume": self._handle_resume,
            "teams.disband": self._handle_disband,
            "teams.memory_write": self._handle_memory_write,
            "teams.memory_read": self._handle_memory_read,
            "teams.list": self._handle_list,
            "teams.lead_start": self._handle_lead_start,
            "teams.lead_stop": self._handle_lead_stop,
            "teams.lead_status": self._handle_lead_status,
            "teams.playbook_render": self._handle_teams_playbook_render,
            "teams.playbook_trace": self._handle_teams_playbook_trace,
            "teams.spec_read": self._handle_spec_read,
            "teams.spec_write": self._handle_spec_write,
            "teams.runs_list": self._handle_runs_list,
            "teams.run_messages": self._handle_run_messages,
            "teams.run_usage": self._handle_run_usage,
            "teams.spend": self._handle_spend,
            "teams.supplement": self._handle_supplement,
            "teams.wakeup_create": self._handle_wakeup_create,
        }
        wrapped = {}
        for name, handler in handlers.items():
            handler = self._restore_wrapper(handler)
            if name in self._PERSIST_AFTER:
                handler = self._persist_wrapper(handler)
            wrapped[name] = handler
        return wrapped

    # ---------- teams persistence (#895) ----------

    def _persistence(self):
        p = getattr(self, "_teams_persistence", None)
        if p is None:
            from ..teams_persistence import TeamsPersistence

            p = TeamsPersistence()
            self._teams_persistence = p
        return p

    def _definition_params(self) -> dict:
        params = getattr(self, "_teams_definition_params", None)
        if params is None:
            params = {}
            self._teams_definition_params = params
        return params

    def _restore_wrapper(self, handler):
        async def wrapped(params):
            await self._ensure_restored()
            return await handler(params)

        # Keep the handler-access contract: callers use
        # daemon._get_handler(method).__self__ to reach the dispatcher.
        wrapped.__self__ = self
        return wrapped

    def _persist_wrapper(self, handler):
        async def wrapped(params):
            await self._ensure_restored()
            persistence = self._persistence()
            if persistence.failed:
                return {
                    "status": "error",
                    "reason_code": "teams_persistence_failed",
                    "message": (
                        "team state persistence is unavailable; refusing "
                        "mutation instead of silently running memory-only "
                        "(issue #895 fail-visible policy)"
                    ),
                }
            res = await handler(params)
            errored = isinstance(res, dict) and (res.get("status") == "error" or res.get("error"))
            if not errored:
                team = str(params.get("team", "") or "")
                if not team and isinstance(params.get("definition"), dict):
                    team = str(params["definition"].get("name", "") or "")
                if team:
                    try:
                        self._persist_team(team)
                    except Exception as e:
                        logger.error("teams persistence flush failed team=%s err=%s", team, e)
                        persistence.failed = True
            return res

        wrapped.__self__ = self
        return wrapped

    def _persist_team(self, name: str) -> None:
        persistence = self._persistence()
        if persistence.failed:
            raise RuntimeError(
                "teams persistence unavailable; refusing team mutations (issue #895)"
            )
        team_rt = self._get(name)
        if team_rt is None:
            return
        harness = dict(getattr(team_rt, "_member_spent", {}) or {})
        dispatcher = {
            key[1]: value
            for key, value in self._spend_ledger().items()
            if isinstance(key, tuple) and len(key) == 2 and key[0] == name
        }
        persistence.save(
            name,
            self._definition_params().get(name) or {},
            team_rt,
            harness,
            dispatcher,
        )

    def _flush_lead_checkpoint(self, team: str) -> None:
        # Issue #895: lead-round persistence flush; failures log but never
        # kill the lead — the fail-visible gate refuses future mutations.
        try:
            self._persist_team(team)
        except Exception as e:
            logger.error("teams persistence lead checkpoint failed team=%s err=%s", team, e)

    async def _ensure_restored(self) -> None:
        if getattr(self, "_teams_restored", False):
            return
        self._teams_restored = True
        persistence = self._persistence()
        if persistence.failed:
            logger.error(
                "teams persistence unavailable dir=%s — teams.* mutations will "
                "be refused until the operator fixes the state directory",
                persistence.root,
            )
            return

        async def _register(params):
            res = await self._handle_register(params)
            team_rt = self._registry().get(str(res.get("name", "") or ""))
            if team_rt is None:
                raise RuntimeError("register did not add the team: %s" % res)
            return team_rt

        restored = await persistence.restore_into(_register)
        for name, info in restored.items():
            spend_path = info.get("spend")
            if spend_path is None or not spend_path.exists():
                continue
            try:
                saved = (json.loads(spend_path.read_text()) or {}).get("dispatcher") or {}
                ledger = self._spend_ledger()
                for member, tokens in saved.items():
                    key = (name, member)
                    ledger[key] = max(int(tokens), ledger.get(key, 0))
            except Exception as e:
                logger.error(
                    "teams persistence dispatcher-ledger restore failed team=%s err=%s",
                    name,
                    e,
                )
        if restored:
            logger.info(
                "teams persistence restored %d team(s): %s", len(restored), sorted(restored)
            )

    def _registry(self) -> dict:
        rt = self._daemon._get_runtime() if hasattr(self._daemon, "_get_runtime") else None
        reg = getattr(rt, "teams_registry", None)
        if reg is None:
            reg = {}
            try:
                rt.teams_registry = reg
            except Exception:
                pass
        return reg

    def _get(self, name: str):
        return self._registry().get(str(name or ""))

    def _require_team(self, params: dict):
        name = str(params.get("team", "") or "")
        team_rt = self._get(name)
        if team_rt is None:
            raise KeyError(f"team not registered: {name}")
        return team_rt

    # ---------- operator identity overlay (#945) ----------

    def _roster_store(self):
        store = getattr(self, "_operator_roster", None)
        if store is None:
            from ..durable_roster import DurableRoster

            store = DurableRoster()
            self._operator_roster = store
        return store

    def _is_operator_identity(self, team_name: str, name: str) -> bool:
        # Issue #945: roster identities carrying the "operator" capability
        # become addressable through teams.* without being definition
        # members. The kernel validates members only; the repo-side
        # overlay extends addressing while preserving the same mailbox
        # storage (kernel _inboxes + per-inbox disk files + state.json).
        if not name:
            return False
        try:
            row = self._roster_store().get(name)
        except Exception as exc:
            logger.warning("teams operator lookup failed name=%s err=%s", name, exc)
            return False
        if not row:
            return False
        caps = row.get("capabilities") or []
        if "operator" not in caps:
            return False
        row_team = str(row.get("team", "") or "")
        return not row_team or row_team == str(team_name or "")

    @staticmethod
    def _kernel_member(team_rt, name: str) -> bool:
        if not name:
            return False
        try:
            team_rt.definition.member(name)
            return True
        except Exception:
            return False

    def _addressable(self, team_rt, name: str) -> bool:
        # Member OR operator-roster identity. Centralizes the resolution so
        # every operator-aware path agrees on what counts as addressable.
        if not name:
            return False
        try:
            team_rt.definition.member(name)
            return True
        except Exception:
            pass
        return self._is_operator_identity(team_rt.definition.name, name)

    def _require_addressable(self, team_rt, name: str) -> None:
        # Mirror the kernel's member_unknown TeamStateError shape so the
        # dispatcher's _error classifier keeps emitting reason_code
        # member_unknown for unknown/non-operator identities.
        from fusion_harness.team import TeamDefError
        from fusion_harness.team_runtime import TeamStateError

        if self._addressable(team_rt, name):
            return
        try:
            team_rt.definition.member(name)
        except TeamDefError as exc:
            raise TeamStateError(str(exc))
        raise TeamStateError("unknown member: %s" % name)

    def _operator_send(self, team_rt, msg) -> dict:
        # Issue #945: deliver through the kernel mailbox storage without the
        # kernel's member-only validation. Same TeamMessage shape, same
        # _persist_inbox durability, same msg_id generation as the kernel.
        # Caller has already validated sender/recipient/mentions via
        # _require_addressable.
        import json as _json
        import uuid as _uuid
        from dataclasses import asdict as _asdict

        if not msg.msg_id:
            msg.msg_id = "msg_%s" % _uuid.uuid4().hex[:8]
        record = _json.loads(_json.dumps(_asdict(msg), ensure_ascii=False))
        team_rt._inboxes.setdefault(msg.recipient, []).append(record)
        if not team_rt._persist_inbox(msg.recipient):
            team_rt._inboxes[msg.recipient].pop()
            logger.error(
                "operator mailbox delivery failed recipient=%s team=%s",
                msg.recipient,
                team_rt.definition.name,
            )
            return {"delivered": False, "msg_id": msg.msg_id}
        emit = getattr(team_rt, "_emit", None)
        if callable(emit):
            try:
                emit(
                    "team.msg.sent",
                    {
                        "from": msg.sender,
                        "to": msg.recipient,
                        "type": msg.type,
                        "msg_id": msg.msg_id,
                        "via": "operator_overlay",
                    },
                )
            except Exception:
                pass
        logger.info(
            "teams.send operator overlay team=%s from=%s to=%s type=%s msg_id=%s",
            team_rt.definition.name,
            msg.sender,
            msg.recipient,
            msg.type,
            msg.msg_id,
        )
        return {"delivered": True, "msg_id": msg.msg_id}

    def _operator_inbox(self, team_rt, member: str) -> list:
        # Kernel inbox() validates definition.member; operator identities
        # skip that check but read the same _inboxes dict.
        return list(team_rt._inboxes.get(member, []))

    # ---------- member budget ledger (#859) ----------

    def _spend_ledger(self) -> dict:
        ledger = getattr(self, "_member_spend", None)
        if ledger is None:
            ledger = {}
            self._member_spend = ledger
        return ledger

    def _merged_spend(self) -> dict:
        # Issue #878 (dual-ledger split): lead-path dispatches (team_lead ->
        # TeamRuntime.run_member) charge only the harness ledger
        # (TeamRuntime.member_spend()); the teams.run_member handler charges
        # this dispatcher's ledger. teams.spend and the #859 pre-dispatch
        # gate must see both. Per (team, member) take the max — both sides
        # track lifetime cumulative spend for the same member, so the larger
        # value is at-least-as-accurate; summing would double-count a
        # dispatch that charged both ledgers.
        merged = dict(self._spend_ledger())
        for team_rt in self._registry().values():
            name = getattr(getattr(team_rt, "definition", None), "name", "")
            getter = getattr(team_rt, "member_spend", None)
            if not name or getter is None:
                continue
            try:
                harness = getter()
            except Exception:
                continue
            for member, spent in harness.items():
                key = self._spend_key(name, member)
                merged[key] = max(int(merged.get(key, 0) or 0), int(spent or 0))
        return merged

    @staticmethod
    def _spend_key(team_name: str, member_name: str) -> tuple:
        return (str(team_name), str(member_name))

    def _reset_spend(self, team_name: str) -> None:
        ledger = self._spend_ledger()
        for k in [k for k in ledger if k[0] == str(team_name)]:
            ledger.pop(k, None)

    @staticmethod
    def _error(e: Exception) -> dict:
        # #747: structured dispatch errors — stable reason_code + operator
        # hint. Studio-home paths are operator-owned (local-first daemon) and
        # get shortened to ~; any other machine path collapses to
        # invocation_not_allowed with the full detail kept server-side only.
        from ..paths import studio_home
        from ..reason_codes import classify_error, error_payload, leaks_machine_detail

        detail = f"{type(e).__name__}: {e}"
        message = str(e or "").replace(str(studio_home()), "~")
        if leaks_machine_detail(message):
            logger.warning("teams.* rejected (detail withheld): %s", detail)
            return error_payload(
                "invocation_not_allowed", "operation rejected: internal detail withheld"
            )
        code = classify_error(e)
        logger.warning("teams.* rejected (%s): %s", code, detail)
        return error_payload(code, message)

    # ---------- registration ----------

    async def _handle_register(self, params: dict) -> dict:
        from fusion_harness.spawn_protocol import (
            FANOUT_COMPLEX_MAX,
            FANOUT_HARD_MAX,
            FANOUT_SIMPLE_MAX,
            TOKEN_MULTIPLIER_WARNING,
        )
        from fusion_harness.team import (
            VALID_MODEL_TIERS,
            VALID_PRIVACY_MODES,
            TeamDefinition,
            TeamMember,
        )
        from fusion_harness.team_runtime import TeamRuntime

        raw = dict(params.get("definition") or params)
        try:
            # #810 request #3: role templates — reusable {name, prompt_contract,
            # output_artifact} rows referenced by members via role_template, so
            # pipelines like req/prd/rnd/valid/launch register in one call.
            templates: dict[str, dict[str, str]] = {}
            for t in raw.get("role_templates") or []:
                if not isinstance(t, dict):
                    raise ValueError("role_templates entries must be objects")
                t_name = str(t.get("name", "") or "")
                if not t_name:
                    raise ValueError("role_templates entry missing name")
                if t_name in templates:
                    raise ValueError("duplicate role template: %s" % t_name)
                templates[t_name] = {
                    "prompt_contract": str(t.get("prompt_contract", "") or ""),
                    "output_artifact": str(t.get("output_artifact", "") or ""),
                }

            def _member_context(m: dict) -> str:
                # #810 request #3: role_template reference resolves against the
                # team's role_templates; contract + artifact path ride the
                # member context brief deterministically (no model involvement).
                ctx = str(m.get("context", "") or "")
                ref = str(m.get("role_template", "") or "")
                if not ref:
                    # Issue #866 follow-up: environment facts ride every
                    # member context, template or not.
                    return ctx + (
                        "\n" + member_environment_facts() if ctx else member_environment_facts()
                    )
                tpl = templates.get(ref)
                if tpl is None:
                    raise ValueError(
                        "member %s references unknown role_template %r" % (m.get("name"), ref)
                    )
                parts = [ctx] if ctx else []
                if tpl["prompt_contract"]:
                    parts.append("[role contract] " + tpl["prompt_contract"])
                if tpl["output_artifact"]:
                    parts.append("[output artifact] " + tpl["output_artifact"])
                parts.append(member_environment_facts())
                return "\n".join(parts)

            # Issue #858/#862: kernel TeamMember carries max_turns and
            # auto_compact_window only on kernel releases newer than the
            # 0.41 PyPI pin. Feature-detect the fields so older pinned
            # kernels build members unchanged (kernel defaults apply).
            member_fields = set(inspect.signature(TeamMember).parameters)

            def _member_kwargs(m_spec: dict) -> dict:
                kwargs = {
                    "name": str(m_spec.get("name", "") or ""),
                    "role": str(m_spec.get("role", "") or ""),
                    "skills": [str(s) for s in (m_spec.get("skills") or [])],
                    "tool_allowlist": [str(t) for t in (m_spec.get("tool_allowlist") or [])],
                    "permission_mode": str(m_spec.get("permission_mode", "") or "default"),
                    "budget_tokens": int(m_spec.get("budget_tokens", 0) or 50000),
                    "max_concurrency": int(m_spec.get("max_concurrency", 0) or 1),
                    # #778: optional per-member tier hint, validated against
                    # the kernel vocabulary before any kernel call. Empty
                    # string = no hint; TeamRuntime falls back to the
                    # deterministic recommend_tier policy — AS never guesses.
                    "model_tier": str(m_spec.get("model_tier", "") or ""),
                    # per-worker privacy routing: carried verbatim into
                    # spec.metadata["privacy"] by TeamRuntime.run_member;
                    # enforcement happens fail-closed at kernel model resolve
                    # (subagent._enforce_privacy), never at the gateway
                    "privacy": str(m_spec.get("privacy", "") or ""),
                    # #760: resident per-member brief — pass through verbatim
                    # so TeamRuntime.run_member can inject [member context].
                    "context": _member_context(m_spec),
                }
                if "max_turns" in member_fields:
                    # Issue #858: per-member LLM turn cap; omitted = kernel
                    # default of 20.
                    kwargs["max_turns"] = int(m_spec.get("max_turns", 0) or 0) or 20
                if "auto_compact_window" in member_fields:
                    # Issue #862: per-member context-compaction window; absent
                    # key = kernel default (24000), explicit 0 opts out.
                    kwargs["auto_compact_window"] = int(
                        m_spec.get("auto_compact_window", 24000) or 0
                    )
                return kwargs

            members = [
                TeamMember(**_member_kwargs(m_spec)) for m_spec in (raw.get("members") or [])
            ]
            for m in members:
                if m.model_tier not in VALID_MODEL_TIERS:
                    raise ValueError(
                        "unknown model tier %r for member %s (valid: cheap, strong, or empty)"
                        % (m.model_tier, m.name)
                    )
                if m.privacy not in VALID_PRIVACY_MODES:
                    raise ValueError(
                        "unknown privacy mode %r for member %s (valid: local-only, or empty)"
                        % (m.privacy, m.name)
                    )
            # #778: fan-out ladder pre-validation (#124 constants). The
            # kernel hard-errors above the hard max inside TeamDefinition
            # validation; anticipating it here gives the studio UI a typed
            # reason code with the ladder band instead of a raw kernel error.
            count = len(members)
            if count > FANOUT_HARD_MAX:
                raise ValueError(
                    "fanout hard max exceeded: %d members exceeds FANOUT_HARD_MAX=%d"
                    % (count, FANOUT_HARD_MAX)
                )
            # Optional per-member model pin (e.g. a factory-ai role bound to
            # one of the operator's gateway models). The kernel TeamMember has
            # no model field, so pins ride definition.metadata["member_models"]
            # and _handle_run_member injects them as spec.metadata["model"],
            # which the studio agent_fn already honours. Empty = gateway default.
            metadata = dict(raw.get("metadata") or {})
            member_models = _member_models(raw.get("members") or [])
            if member_models:
                metadata["member_models"] = member_models
            definition = TeamDefinition(
                name=str(raw.get("name", "") or ""),
                namespace_key=str(raw.get("namespace_key", "") or raw.get("name", "") or ""),
                members=members,
                lead_budget_tokens=int(raw.get("lead_budget_tokens", 0) or 200000),
                playbook=bool(raw.get("playbook", False)),
                max_depth=int(raw.get("max_depth", 0) or 1),
                metadata=metadata,
            )
        except (TypeError, ValueError) as e:
            return self._error(e)
        if definition.name in self._registry():
            # Issue #989: declare-once semantics. An identical re-register is
            # idempotent (ok, live team and its spend ledger untouched — the
            # #859 ledger reset only applies to a genuinely new registration);
            # a drifted definition surfaces a field-level diff and keeps the
            # live team instead of silently resurrecting either version.
            saved = self._definition_params().get(definition.name) or {}
            diff = _definition_diff(saved, raw)
            if not diff:
                team_rt = self._registry()[definition.name]
                band = (
                    "simple"
                    if count <= FANOUT_SIMPLE_MAX
                    else "complex"
                    if count <= FANOUT_COMPLEX_MAX
                    else "hard"
                )
                logger.info("teams.register idempotent re-register name=%s", definition.name)
                return {
                    "status": "ok",
                    "name": definition.name,
                    "namespace_key": definition.namespace_key,
                    "memory_anchor": definition.memory_anchor,
                    "members": [m.name for m in definition.members],
                    "state_dir": team_rt.state_dir,
                    "fanout_band": band,
                    "warning": TOKEN_MULTIPLIER_WARNING if band == "hard" else "",
                    "role_templates": sorted(templates),
                    "reregistered": True,
                }
            logger.warning(
                "teams.register definition drift name=%s fields=%s",
                definition.name,
                [entry.split(":", 1)[0] for entry in diff],
            )
            return {
                "status": "error",
                "reason_code": "teams_definition_changed",
                "message": (
                    f"team {definition.name} is already registered with a different "
                    "definition; align the definition or disband the team first"
                ),
                "diff": diff,
            }
        # Managed runs must not publish prompts or task details to the generic lifecycle feed.
        managed = "managed_execution" in metadata
        team_rt = TeamRuntime(
            definition,
            runner=None if managed else self._kernel_runner(),
            bus=getattr(self._daemon._get_runtime(), "lifecycle_bus", None)
            if not managed and hasattr(self._daemon, "_get_runtime")
            else None,
            state_dir=str(params.get("state_dir", "") or "")
            or teams_state_root() + "/" + definition.name,
        )
        try:
            os.makedirs(team_rt.state_dir, exist_ok=True)
        except OSError as e:
            return self._error(e)
        spec_error = _init_spec_file(
            team_rt.state_dir,
            definition.name,
            str(params.get("spec", "") or params.get("spec_text", "") or ""),
        )
        if spec_error is not None:
            return self._error(spec_error)
        try:
            team_rt.activate()
        except Exception as e:
            return self._error(e)
        self._registry()[definition.name] = team_rt
        # Issue #895: keep the raw register params so persistence can restore
        # the team verbatim after a daemon restart.
        self._definition_params()[definition.name] = raw
        # Issue #859: re-registering a team resets its per-member spend ledger —
        # the error text in _handle_run_member promises exactly this.
        self._reset_spend(definition.name)
        logger.info(
            "teams.register name=%s members=%d namespace_key=%s",
            definition.name,
            len(definition.members),
            definition.namespace_key,
        )
        # #778: ladder band always surfaced; TOKEN_MULTIPLIER_WARNING rides
        # the reason payload for teams above the complex band (16-20) so the
        # studio UI can show the ~15x token cost before any member runs.
        fanout_band = (
            "simple"
            if count <= FANOUT_SIMPLE_MAX
            else "complex"
            if count <= FANOUT_COMPLEX_MAX
            else "hard"
        )
        return {
            "status": "ok",
            "name": definition.name,
            "namespace_key": definition.namespace_key,
            "memory_anchor": definition.memory_anchor,
            "members": [m.name for m in definition.members],
            "state_dir": team_rt.state_dir,
            "fanout_band": fanout_band,
            "warning": TOKEN_MULTIPLIER_WARNING if fanout_band == "hard" else "",
            "role_templates": sorted(templates),
        }

    def _kernel_runner(self):
        # Reuse the kernel orchestrator's SubagentRunner when wired (#675) so
        # team runs share the same runner/bus; TeamRuntime builds its own
        # otherwise.
        rt = self._daemon._get_runtime() if hasattr(self._daemon, "_get_runtime") else None
        orch = (getattr(rt, "kernel", None) or {}).get("orchestrator")
        if isinstance(orch, dict) and orch.get("runner") is not None:
            return orch["runner"]
        return None

    def _agent_fn(self, *, managed: bool = False):
        rt = self._daemon._get_runtime() if hasattr(self._daemon, "_get_runtime") else None
        orch = (getattr(rt, "kernel", None) or {}).get("orchestrator")
        bridge = "managed_agent_fn" if managed else "agent_fn"
        if isinstance(orch, dict) and orch.get(bridge) is not None:
            return orch[bridge]
        from ..kernel_wiring import make_studio_agent_fn

        return make_studio_agent_fn(rt, managed=managed)

    # ---------- task board ----------

    async def _handle_add_task(self, params: dict) -> dict:
        from fusion_harness.team_runtime import TeamTask

        try:
            team_rt = self._require_team(params)
            task = TeamTask(
                title=str(params.get("title", "") or ""),
                detail=str(params.get("detail", "") or ""),
                id=str(params.get("task_id", "") or ""),
                assignee=params.get("assignee") or None,
                status=str(params.get("status", "") or "todo"),
                blocked_by=[str(t) for t in (params.get("blocked_by") or [])],
                episodes=[str(t) for t in (params.get("episodes") or [])],
                metadata=dict(params.get("metadata") or {}),
            )
            task_id = team_rt.add_task(task)
        except Exception as e:
            return self._error(e)
        logger.info("teams.add_task team=%s task=%s", team_rt.definition.name, task_id)
        return {"status": "ok", "task_id": task_id}

    async def _handle_transition(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            task_id = str(params.get("task_id", "") or "")
            self._require_generic_task(team_rt, task_id)
            team_rt.transition_task(
                task_id,
                str(params.get("to", "") or params.get("status", "") or ""),
                blocked_by=params.get("blocked_by"),
            )
        except Exception as e:
            return self._error(e)
        return {"status": "ok"}

    async def _handle_claim_task(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            task_id = str(params.get("task_id", "") or "")
            self._require_generic_task(team_rt, task_id)
            won = team_rt.claim_task(task_id, str(params.get("member", "") or ""))
        except Exception as e:
            return self._error(e)
        return {"status": "ok", "won": won}

    # ---------- member execution ----------

    def _deferred_run_member(self, team_rt, params: dict, failed: dict, detail: str) -> dict:
        # Issue #888: fail-visible defer — the dispatch is skipped, the
        # member ledger is not charged, and an optional wakeup rule (from
        # the precondition spec or the top-level params) is recorded on the
        # task so the run can be rescheduled for the next window.
        task_id = str(params.get("task_id", "") or "")
        wakeup = None
        rule = dict(failed.get("wakeup") or params.get("wakeup") or {})
        if rule:
            if not task_id:
                return self._error(ValueError("defer wakeup rule requires task_id"))
            try:
                wakeup = team_rt.add_wakeup(task_id, rule)
            except Exception as e:
                return self._error(e)
        logger.info(
            "dispatch deferred: precondition %s team=%s member=%s task=%s",
            detail,
            team_rt.definition.name,
            params.get("member"),
            task_id or "-",
        )
        return {
            "status": "deferred",
            "reason_code": "precondition_failed",
            "precondition": failed,
            "detail": detail,
            "task_id": task_id,
            "team": team_rt.definition.name,
            "member": str(params.get("member", "") or ""),
            "wakeup": wakeup,
        }

    async def _handle_run_member(self, params: dict) -> dict:
        from fusion_harness.spawn_protocol import SpawnBrief, validate_brief

        try:
            team_rt = self._require_team(params)
            if "managed_execution" in (team_rt.definition.metadata or {}):
                raise ValueError(
                    "managed teams accept member dispatch only through team.execution.v1"
                )
            # Issue #888: deterministic preconditions run BEFORE the member
            # ever sees the prompt — "is the quiet window open" is a port
            # probe, not a model judgment. A failed precondition defers the
            # dispatch (no run, no member charge, optional wakeup rule).
            preconditions = params.get("preconditions")
            if preconditions:
                from ..task_preconditions import evaluate_preconditions

                failed, detail = evaluate_preconditions(preconditions)
                if failed is not None:
                    return self._deferred_run_member(team_rt, params, failed, detail)
            brief, member = validate_member_constraints(
                team_rt.definition,
                str(params.get("member", "") or ""),
                dict(params.get("brief") or {}),
            )
            # Issue #859: enforce the cumulative per-member budget BEFORE the
            # dispatch — a member at/over its declared budget_tokens gets a
            # typed budget_exhausted rejection instead of another silent run.
            # Issue #878: read the merged view — lead-path dispatches charge
            # only the harness ledger; the gate must see that spend too.
            _ledger = self._merged_spend()
            _key = self._spend_key(team_rt.definition.name, member.name)
            _spent = int(_ledger.get(_key, 0))
            if member.budget_tokens > 0 and _spent >= member.budget_tokens:
                raise MemberBudgetExhausted(
                    f"member {member.name} cumulative spend {_spent} tokens has "
                    f"reached budget_tokens {member.budget_tokens}; raise the "
                    f"member budget or re-register the team to reset spend"
                )
            reject_tools_outside_allowlist(member, [str(t) for t in (params.get("tools") or [])])
            errors = validate_brief(brief)
            if errors:
                raise ValueError("invalid spawn brief: " + "; ".join(errors))
            if not isinstance(brief, SpawnBrief):
                raise ValueError("brief must be a SpawnBrief contract dict")
            # #791: optional handoff verification (FUSION_HANDOFF_VERIFY=1).
            # Replay the brief's permission ledger against its handoff claims
            # before dispatch (harness handoff_verify, arXiv 2611.06545) — a
            # hallucinated or unauthorized claim blocks the spawn with the
            # typed handoff_verification_failed reason. Default off: brief
            # flow unchanged when the flag is unset.
            if os.environ.get("FUSION_HANDOFF_VERIFY", "0").strip() == "1":
                from fusion_harness.handoff_verify import verify_spawn_brief

                hv = verify_spawn_brief(brief)
                if not hv.ok:
                    detail = "; ".join(
                        str(f.get("reason", "unverified")) + ": " + str(f.get("tool", ""))
                        if f.get("tool")
                        else str(f.get("reason", "unverified"))
                        for f in hv.failures
                    )
                    raise ValueError("handoff verification failed: " + detail)
            model = member_model(team_rt, member.name)
            result = await team_rt.run_member(
                member,
                str(params.get("task_id", "") or ""),
                brief,
                _pin_model(self._agent_fn(), model),
            )
        except Exception as e:
            return self._error(e)
        # #714 part 2: full worker output lands in the kernel artifact channel
        # (ref-only boundary) — the RPC payload and the task-board metadata
        # carry the ref + the kernel-truncated summary, never the full text.
        artifact_ref = ""
        try:
            from ..artifact_channel import studio_artifact_channel

            channel = studio_artifact_channel()
            full_text = str(result.summary or result.error or "")
            if full_text:
                artifact_ref = channel.tools.capture(
                    member.name,
                    full_text,
                    kind="text",
                    run_id=str(params.get("task_id", "") or team_rt.definition.name),
                )
        except Exception as capture_err:
            logger.warning("artifact channel capture failed: %s", capture_err)
        logger.info(
            "teams.run_member team=%s member=%s task=%s status=%s tokens=%s",
            team_rt.definition.name,
            member.name,
            params.get("task_id"),
            result.status,
            result.tokens_spent,
        )
        # Issue #859: charge the run's tokens to the cumulative member ledger
        # so the pre-flight check above binds across dispatches. Issue #878:
        # _ledger is the merged VIEW (a copy) — the charge must land on the
        # dispatcher's own ledger, seeded with the merged baseline (_spent =
        # max of both ledgers) so it stays monotonic against the harness.
        self._spend_ledger()[_key] = _spent + int(getattr(result, "tokens_spent", 0) or 0)
        _budget_spent = _spent + int(getattr(result, "tokens_spent", 0) or 0)
        _budget_remaining = (
            max(0, member.budget_tokens - _budget_spent) if member.budget_tokens > 0 else None
        )
        # #778: tier provenance surfaced in the dispatch payload so the
        # studio UI can show why a member ran cheap/strong. Mirrors the
        # kernel resolution order for AS-shaped briefs (brief_from_event
        # carries no model_tier, so the "brief" source is unreachable here):
        # explicit member hint wins, else the deterministic policy default.
        if member.model_tier:
            tier, tier_source = member.model_tier, "explicit"
        else:
            from fusion_harness.tier_policy import recommend_tier

            tier, tier_source = recommend_tier("member_execution"), "policy"
        logger.info("teams.run_member tier=%s source=%s member=%s", tier, tier_source, member.name)
        return {
            "status": "ok",
            "result": {
                "subagent_id": result.subagent_id,
                "member": result.name,
                "status": result.status,
                "summary": result.summary,
                "artifact_ref": artifact_ref,
                "turns": result.turns,
                "tokens_spent": result.tokens_spent,
                "error": result.error,
                "via": "kernel-team-runtime",
                "partial": result.status == "capped",
                "tier": tier,
                "tier_source": tier_source,
                "model": model,
                "budget_spent": _budget_spent,
                "budget_remaining": _budget_remaining,
            },
        }

    # ---------- mailbox ----------

    async def _handle_send(self, params: dict) -> dict:
        from fusion_harness.team_runtime import TeamMessage

        try:
            team_rt = self._require_team(params)
            # #716 (C2): full TeamMessage passthrough — msg_id/reply_to/
            # mentions/attachments/audio_ref/transcript ride params straight
            # into the kernel contract (reply_to must be msg_..., mentions/
            # attachments validated against the member list / artifact refs).
            msg = TeamMessage(
                type=str(params.get("type", "") or "text"),
                sender=str(params.get("from", "") or ""),
                recipient=str(params.get("to", "") or ""),
                body=str(params.get("body", "") or ""),
                msg_id=str(params.get("msg_id", "") or ""),
                reply_to=str(params.get("reply_to", "") or ""),
                mentions=tuple(str(m) for m in (params.get("mentions") or [])),
                attachments=tuple(str(a) for a in (params.get("attachments") or [])),
                audio_ref=str(params.get("audio_ref", "") or ""),
                transcript=str(params.get("transcript", "") or ""),
            )
            # #945: if either endpoint is an operator-roster identity (or a
            # mention names one), the kernel's member-only send() would
            # reject the message. Route through the overlay which writes
            # the same mailbox storage. Pure member↔member traffic keeps
            # using the kernel path unchanged.
            needs_overlay = not (
                self._kernel_member(team_rt, msg.sender)
                and self._kernel_member(team_rt, msg.recipient)
                and all(self._kernel_member(team_rt, m) for m in msg.mentions)
            )
            if needs_overlay:
                self._require_addressable(team_rt, msg.sender)
                self._require_addressable(team_rt, msg.recipient)
                for m in msg.mentions:
                    self._require_addressable(team_rt, m)
                outcome = self._operator_send(team_rt, msg)
            else:
                outcome = team_rt.send(msg)
            delivered = (
                bool(outcome.get("delivered")) if isinstance(outcome, dict) else bool(outcome)
            )
            msg_id = outcome.get("msg_id", "") if isinstance(outcome, dict) else ""
        except Exception as e:
            err = self._error(e)
            # #943: name the valid members so callers can self-correct when
            # they address a non-member sender/recipient (e.g. the lead id).
            rt = locals().get("team_rt")
            if err.get("reason_code") == "member_unknown" and rt is not None:
                err["valid_members"] = [m.name for m in rt.definition.members]
            return err
        if not delivered:
            return {"status": "error", "message": "mailbox delivery failed (disk write)"}
        logger.info(
            "teams.send team=%s from=%s to=%s type=%s msg_id=%s",
            team_rt.definition.name,
            msg.sender,
            msg.recipient,
            msg.type,
            msg_id,
        )
        return {"status": "ok", "delivered": True, "msg_id": msg_id}

    async def _handle_broadcast(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            # #716 (C2): mentions passthrough — kernel validates each against
            # the member list before anything is queued.
            delivered = team_rt.broadcast(
                str(params.get("from", "") or ""),
                str(params.get("body", "") or ""),
                type_=str(params.get("type", "") or "text"),
                mentions=tuple(str(m) for m in (params.get("mentions") or [])),
            )
        except Exception as e:
            return self._error(e)
        logger.info("teams.broadcast team=%s delivered=%d", team_rt.definition.name, delivered)
        return {"status": "ok", "delivered": delivered}

    async def _handle_inbox(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            member = str(params.get("member", "") or "")
            self._require_addressable(team_rt, member)
            msgs = self._operator_inbox(team_rt, member)
        except Exception as e:
            return self._error(e)
        return {"status": "ok", "messages": msgs}

    # ---------- typed kernel inbox (#781) ----------

    def _typed_inbox_entries(self, team_rt, member: str, include_answered: bool) -> list:
        # #781: kernel-typed messages (plan_approval / shutdown_request)
        # surfaced as actionable inbox cards. A card is "answered" once a
        # reply with reply_to == msg_id sits in the ORIGINAL SENDER's inbox
        # (inbox_respond delivers the decision there — the kernel mailbox is
        # per-recipient, so the member's own inbox never shows the reply).
        # #945: operator identities read through the same _inboxes dict.
        out = []
        for m in self._operator_inbox(team_rt, member):
            mtype = str(m.get("type", ""))
            if mtype not in TYPED_INBOX_TYPES:
                continue
            msg_id = str(m.get("msg_id", ""))
            sender = str(m.get("sender", ""))
            answered = False
            if msg_id and sender:
                try:
                    answered = any(
                        str(r.get("reply_to", "")) == msg_id
                        for r in self._operator_inbox(team_rt, sender)
                    )
                except Exception:
                    answered = False
            if answered and not include_answered:
                continue
            entry = dict(m)
            entry["answered"] = answered
            entry["kind"] = mtype
            out.append(entry)
        return out

    async def _handle_inbox_typed(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            member = str(params.get("member", "") or "")
            self._require_addressable(team_rt, member)
            include_answered = bool(params.get("answered", False))
            entries = self._typed_inbox_entries(team_rt, member, include_answered)
        except Exception as e:
            return self._error(e)
        logger.info(
            "teams.inbox_typed team=%s member=%s pending=%d",
            team_rt.definition.name,
            member,
            len(entries),
        )
        return {"status": "ok", "messages": entries}

    def _resolve_destructive_gate(self, card: dict, decision: str) -> str:
        # #785: a destructive_gate card body carries the host approval call
        # id as a "gate_call_id=<id>" line. Resolve the pending
        # ApprovalGate question over the shared HumanGate queue — the same
        # queue the funnel's gate stage parks on (#770) and the
        # human_input.resolve surface answers (#557). Missing or unknown
        # call ids fail loudly: an approval that resolves nothing is worse
        # than an error.
        body = str(card.get("body", ""))
        call_id = ""
        for line in body.splitlines():
            s = line.strip()
            if s.startswith("gate_call_id="):
                call_id = s.split("=", 1)[1].strip()
                break
        if not call_id:
            raise ValueError(
                "destructive_gate card %s missing gate_call_id line" % card.get("msg_id", "")
            )
        runtime = None
        get_runtime = getattr(self._daemon, "_get_runtime", None)
        if callable(get_runtime):
            runtime = get_runtime()
        if runtime is None:
            runtime = getattr(self._daemon, "_runtime", None)
        if runtime is None or not hasattr(runtime, "_get_human_gate"):
            raise RuntimeError("no runtime with human gate support for destructive_gate response")
        gate = runtime._get_human_gate()
        question = None
        try:
            for q in gate.list_questions(status="pending"):
                if str((q.payload or {}).get("call_id", "")) == call_id:
                    question = q
                    break
        except Exception as exc:
            raise RuntimeError("destructive gate queue lookup failed: %s" % exc)
        if question is None:
            raise ValueError("no pending destructive gate for call %s" % call_id)
        outcome = gate.resolve(question.id, {"approved": decision == "approved"})
        if not outcome.get("resolved"):
            raise RuntimeError(
                "destructive gate resolve failed for %s: %s"
                % (question.id, outcome.get("reason", ""))
            )
        logger.info(
            "destructive gate resolved via inbox card call=%s question=%s decision=%s",
            call_id,
            question.id,
            decision,
        )
        return question.id

    async def _handle_inbox_respond(self, params: dict) -> dict:
        from fusion_harness.team_runtime import TeamMessage

        try:
            team_rt = self._require_team(params)
            member = str(params.get("member", "") or "")
            self._require_addressable(team_rt, member)
            message_id = str(params.get("message_id", "") or "")
            decision_raw = str(params.get("decision", "") or "").strip().lower()
            decision = {
                "approve": "approved",
                "accept": "approved",
                "reject": "rejected",
                "decline": "rejected",
            }.get(decision_raw, "")
            if not decision:
                raise ValueError(
                    "invalid decision %r (valid: approve/reject or accept/decline)" % decision_raw
                )
            if not message_id.startswith("msg_"):
                raise ValueError("message_id must be a msg_id (msg_...): %r" % message_id)
            inbox = self._operator_inbox(team_rt, member)
            target = next((m for m in inbox if str(m.get("msg_id", "")) == message_id), None)
            if target is None:
                raise ValueError("message not in member inbox: %s" % message_id)
            mtype = str(target.get("type", ""))
            if mtype not in TYPED_INBOX_TYPES:
                raise ValueError(
                    "message %s is type %r, not an actionable typed message (%s)"
                    % (message_id, mtype, "/".join(sorted(TYPED_INBOX_TYPES)))
                )
            sender = str(target.get("sender", ""))
            try:
                already = any(
                    str(m.get("reply_to", "")) == message_id
                    for m in self._operator_inbox(team_rt, sender)
                )
            except Exception:
                already = False  # sender inbox unreadable; respond still idempotent-guarded by the card scan
            if already:
                raise ValueError("message already answered: %s" % message_id)
            gate_question_id = ""
            if mtype == "destructive_gate":
                gate_question_id = self._resolve_destructive_gate(target, decision)
            # Kernel reply-type mapping: shutdown_request answers with the
            # typed shutdown_response; plan_approval has no typed response
            # in kernel MSG_TYPES, so the decision rides a text reply with
            # reply_to anchoring it to the original message. Body is the
            # bare decision word — deterministic, machine-parseable.
            reply_type = "shutdown_response" if mtype == "shutdown_request" else "text"
            reply = TeamMessage(
                type=reply_type,
                sender=member,
                recipient=str(target.get("sender", "")),
                body=decision,
                reply_to=message_id,
            )
            # #945: replies involving an operator identity route through the
            # overlay so the kernel's member-only send() does not reject.
            needs_overlay = not (
                self._kernel_member(team_rt, reply.sender)
                and self._kernel_member(team_rt, reply.recipient)
            )
            if needs_overlay:
                self._require_addressable(team_rt, reply.sender)
                self._require_addressable(team_rt, reply.recipient)
                outcome = self._operator_send(team_rt, reply)
            else:
                outcome = team_rt.send(reply)
            delivered = (
                bool(outcome.get("delivered")) if isinstance(outcome, dict) else bool(outcome)
            )
            reply_id = outcome.get("msg_id", "") if isinstance(outcome, dict) else ""
            if not delivered:
                raise RuntimeError("mailbox delivery failed for reply to %s" % message_id)
        except Exception as e:
            return self._error(e)
        logger.info(
            "teams.inbox_respond team=%s member=%s message=%s type=%s decision=%s reply=%s",
            team_rt.definition.name,
            member,
            message_id,
            mtype,
            decision,
            reply_id,
        )
        return {
            "status": "ok",
            "message_id": message_id,
            "decision": decision,
            "reply_type": reply_type,
            "reply_msg_id": reply_id,
            "gate_question_id": gate_question_id,
        }

    # ---------- lifecycle + status ----------

    def _durable_team_status(self, params: dict) -> dict | None:
        # Issue #925: durable TaskStore view for a team the teams.* registry
        # does not know. Returns None when no durable work exists so the
        # typed team_not_registered error is preserved.
        import time as _time

        from ..task_store import TASK_STATUS_FAILED, TASK_STATUS_PENDING, TASK_STATUS_RUNNING

        name = str(params.get("team", "default") or "default")
        try:
            store = self._daemon._get_task_store()
            tasks = store.list(team=name, limit=0)
        except Exception as exc:
            logger.warning("teams.status durable fallback failed team=%s err=%s", name, exc)
            return None
        if not tasks:
            return None
        now = _time.time()
        recent_failures = sum(
            1
            for t in tasks
            if t.get("status") == TASK_STATUS_FAILED
            and (now - float(t.get("updated_at", 0) or 0)) <= 86400
        )
        return {
            "status": "ok",
            "team": name,
            "registered": False,
            "lifecycle": "UNREGISTERED",
            "members": {},
            "durable_tasks": {
                "pending": sum(1 for t in tasks if t.get("status") == TASK_STATUS_PENDING),
                "running": sum(1 for t in tasks if t.get("status") == TASK_STATUS_RUNNING),
                "total": len(tasks),
                "recent_failures": recent_failures,
            },
            "message": (
                "team has durable task-store work but no teams.* registration; "
                "register it via teams.register to manage members and board"
            ),
        }

    async def _handle_status(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
        except Exception as e:
            # Issue #925: a team with durable TaskStore work (e.g. the default
            # queue) but no teams.* registration is not an error — the GUI
            # health poller hits this every cycle and the repeated
            # team_not_registered warnings are noise. Report the durable work
            # honestly with registered=false; truly unknown teams keep the
            # typed error below.
            durable = self._durable_team_status(params)
            if durable is not None:
                return durable
            return self._error(e)
        d = team_rt.definition
        tasks = {
            tid: {
                "title": t.title,
                "detail": t.detail,
                "assignee": t.assignee,
                "status": t.status,
                "blocked_by": list(t.blocked_by),
                "artifact_refs": list(t.artifact_refs),
                "episodes": list(t.episodes),
                "results": list((t.metadata or {}).get("results", [])),
                # #761: read-only console metadata. Armed (not-yet-fired)
                # wakeup rules mirror the kernel's _armed_wakeups filter;
                # expired rules are pruned by the kernel itself, so nothing
                # extra to filter here. Steer counter is derived from the
                # durable supplement receipts for the current run attempt —
                # same number _steer_counts tracks in memory, but it survives
                # daemon restarts and stays consistent across operators.
                "wakeups": self._armed_wakeup_views(t),
                "steers_used": sum(
                    1
                    for r in (t.metadata or {}).get("supplements", [])
                    if r.get("attempt") == self._current_attempt(team_rt, tid)
                ),
                "steer_cap": self.STEER_CAP_PER_RUN,
            }
            for tid, t in team_rt._tasks.items()
            if not (params.get("_web_projection") and "team_execution" in (t.metadata or {}))
        }
        # #726 (C3-enable): the kernel TeamRuntime has no per-member presence
        # state (members are configuration; execution is per run_member), so
        # presence is DERIVED deterministically from the team lifecycle —
        # ACTIVE members render as available, PAUSED as paused, everything
        # else (DEFINED/DISBANDED) as offline. The @fusion/chat adapter
        # should gray out non-available members.
        lifecycle_presence = {
            "ACTIVE": "available",
            "PAUSED": "paused",
        }
        presence = lifecycle_presence.get(team_rt.lifecycle, "offline")
        return {
            "status": "ok",
            "team": d.name,
            "lifecycle": team_rt.lifecycle,
            "namespace_key": d.namespace_key,
            "memory_anchor": d.memory_anchor,
            "members": [
                {
                    "name": m.name,
                    "role": m.role,
                    "skills": list(m.skills),
                    "tool_allowlist": list(m.tool_allowlist),
                    "permission_mode": m.permission_mode,
                    "budget_tokens": m.budget_tokens,
                    "presence": presence,
                }
                for m in d.members
            ],
            "tasks": tasks,
            "inbox_counts": {name: len(v) for name, v in team_rt._inboxes.items()},
        }

    @staticmethod
    def _armed_wakeup_views(task) -> list:
        # #761: console-facing projection of a task's armed wakeup rules
        # (kind at|every + their scheduling fields). Fired rules are excluded
        # — they mirror the kernel's _armed_wakeups semantics.
        views = []
        for rule in (task.metadata or {}).get("wakeups", []):
            if rule.get("fired"):
                continue
            view = {"wake_id": rule.get("wake_id"), "kind": rule.get("kind")}
            for key in ("at", "every", "on_timeout", "expires_at"):
                if rule.get(key) is not None:
                    view[key] = rule[key]
            views.append(view)
        return views

    async def _handle_pause(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            team_rt.pause()
        except Exception as e:
            return self._error(e)
        return {"status": "ok", "lifecycle": team_rt.lifecycle}

    async def _handle_resume(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            team_rt.resume()
        except Exception as e:
            return self._error(e)
        return {"status": "ok", "lifecycle": team_rt.lifecycle}

    async def _handle_disband(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            team_rt.disband(cleanup_inboxes=bool(params.get("cleanup_inboxes", True)))
            self._registry().pop(team_rt.definition.name, None)
            # Issue #859: disband drops the spend ledger with the team.
            self._reset_spend(team_rt.definition.name)
            # Issue #895: a disbanded team must not come back on restart.
            try:
                self._persistence().remove(team_rt.definition.name)
            except Exception as e:
                logger.error(
                    "teams persistence remove failed team=%s err=%s",
                    team_rt.definition.name,
                    e,
                )
        except Exception as e:
            return self._error(e)
        logger.info("teams.disband team=%s", team_rt.definition.name)
        return {"status": "ok", "lifecycle": team_rt.lifecycle}

    async def _handle_list(self, params: dict) -> dict:
        return {
            "status": "ok",
            "teams": [
                {
                    "name": k,
                    "lifecycle": v.lifecycle,
                    "members": [m.name for m in v.definition.members],
                }
                # issue #855: registry also holds lead entries under tuple
                # keys ("lead", name); filter them out before sorting so the
                # two key shapes never get compared (and dict entries never
                # reach the .lifecycle read below).
                for k, v in sorted((i for i in self._registry().items() if isinstance(i[0], str)))
            ],
        }

    # ---------- team SPEC.md (#745) ----------

    def _require_writable_team(self, team_rt):
        # #745: SPEC writes are console/human-driven in v1 and are refused on
        # teams that are not actively running — paused/disbanded teams must
        # not have their source of truth mutated underneath a frozen state.
        lifecycle = str(getattr(team_rt, "lifecycle", "") or "")
        if lifecycle != "ACTIVE":
            raise ValueError(
                f"team {team_rt.definition.name} is {lifecycle or 'in an unknown lifecycle state'}; "
                "spec_write is only allowed on ACTIVE teams"
            )

    async def _handle_spec_read(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
        except Exception as e:
            return self._error(e)
        path = team_spec_path(team_rt)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
        except FileNotFoundError:
            # #747: route through _error so the payload carries
            # reason_code=spec_unavailable (message text unchanged for #745
            # clients).
            logger.warning(
                "teams.spec_read team=%s missing spec path=%s", team_rt.definition.name, path
            )
            return self._error(
                FileNotFoundError(f"no SPEC.md exists yet for team {team_rt.definition.name}")
            )
        except OSError as e:
            return self._error(e)
        logger.info("teams.spec_read team=%s bytes=%d", team_rt.definition.name, len(text))
        return {"status": "ok", "team": team_rt.definition.name, "path": path, "spec": text}

    async def _handle_spec_write(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            text = str(params.get("text", "") or "")
            if not text.strip():
                raise ValueError("text required (non-empty SPEC.md body)")
            self._require_writable_team(team_rt)
            path = team_spec_path(team_rt)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text if text.endswith("\n") else text + "\n")
        except Exception as e:
            return self._error(e)
        logger.info("teams.spec_write team=%s bytes=%d", team_rt.definition.name, len(text))
        return {"status": "ok", "team": team_rt.definition.name, "path": path, "bytes": len(text)}

    # ---------- playbook read surface (#733) ----------

    def _require_playbook_store(self, team_rt):
        # #733: read-only over the kernel — the store layout is the shared
        # ops.jsonl the lead loop writes (#712); team gating is the
        # TeamDefinition.playbook flag. fusion_harness/ diff stays empty.
        from ..playbook_store import PlaybookStore

        if not getattr(team_rt.definition, "playbook", False):
            raise LookupError(
                f"playbook disabled on team {team_rt.definition.name} (definition.playbook=false)"
            )
        store = PlaybookStore()
        if not store.ops_path.is_file():
            raise FileNotFoundError(
                f"no playbook store exists yet (ops log missing under {store.dir})"
            )
        return store

    async def _handle_teams_playbook_render(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            store = self._require_playbook_store(team_rt)
        except (KeyError, LookupError, FileNotFoundError) as e:
            return self._error(e)
        entries = store.entries()
        logger.info(
            "teams.playbook_render team=%s entries=%d", team_rt.definition.name, len(entries)
        )
        return {
            "status": "ok",
            "team": team_rt.definition.name,
            "rendered": store.book.render(),
            "entries": entries,
        }

    async def _handle_teams_playbook_trace(self, params: dict) -> dict:
        entry_id = str(params.get("entry_id", "") or "")
        try:
            team_rt = self._require_team(params)
            if not entry_id:
                raise ValueError("entry_id required")
            store = self._require_playbook_store(team_rt)
        except (KeyError, LookupError, FileNotFoundError, ValueError) as e:
            return self._error(e)
        episodes = store.book.trace(entry_id)
        if not episodes:
            return self._error(
                LookupError(f"playbook entry not found or has no provenance: {entry_id}")
            )
        logger.info(
            "teams.playbook_trace team=%s entry=%s episodes=%d",
            team_rt.definition.name,
            entry_id,
            len(episodes),
        )
        return {
            "status": "ok",
            "team": team_rt.definition.name,
            "entry_id": entry_id,
            "episodes": episodes,
        }

    # ---------- lead orchestration loop (#712) ----------

    def _lead_entry(self, name: str):
        return self._registry().get(("lead", str(name or "")))

    def _lead_client(self):
        daemon = self._daemon
        client = getattr(daemon, "mlx_client", None)
        if client is None:
            raise RuntimeError("no LLM client wired on the daemon (mlx_client missing)")
        return client

    async def _handle_lead_start(self, params: dict) -> dict:
        import asyncio

        from ..team_lead import LeadAlreadyRunningError, LeadStoppedError, TeamLead

        try:
            team_rt = self._require_team(params)
            if "managed_execution" in (team_rt.definition.metadata or {}):
                raise ValueError("managed teams cannot start an autonomous lead")
            entry = self._lead_entry(team_rt.definition.name)
            if entry is not None and entry.get("task") is not None and not entry["task"].done():
                # Issue #864: a lead wedged on an in-flight member dispatch (or
                # fully wedged with no live activity) blocked lead_start until a
                # daemon restart — which also wipes the team. force=True
                # cancels the stuck lead task and starts fresh.
                if bool(params.get("force", False)):
                    entry["task"].cancel()
                    logger.warning(
                        "teams.lead_start force-cancelled prior lead team=%s lead=%s",
                        team_rt.definition.name,
                        entry.get("lead_id"),
                    )
                    entry["running"] = False
                else:
                    raise LeadAlreadyRunningError(
                        f"lead already running on team {team_rt.definition.name}: "
                        f"{entry.get('lead_id')} (pass force=true to cancel it)"
                    )
            from ..playbook_store import PlaybookStore, playbook_enabled

            lead = TeamLead(
                team_rt,
                self._lead_client(),
                self._agent_fn(),
                playbook_store=PlaybookStore() if playbook_enabled() else None,
                on_round=lambda: self._flush_lead_checkpoint(team_rt.definition.name),
            )
            goal = str(params.get("goal", "") or "")
            if not goal:
                raise ValueError("goal required")

            async def _run():
                try:
                    payload = await lead.run(
                        goal,
                        max_rounds=int(params.get("max_rounds", 0) or 30),
                        max_stalls=int(params.get("max_stalls", 0) or 3),
                        team_budget=params.get("team_budget"),
                    )
                    logger.info(
                        "teams.lead finished team=%s lead=%s", team_rt.definition.name, lead.lead_id
                    )
                    return payload
                except LeadStoppedError as e:
                    # Cooperative stop (teams.lead_stop) is a normal exit: log
                    # it so the record shows a clean stop, then re-raise — the
                    # awaited task contract (tests) surfaces LeadStoppedError.
                    logger.info(
                        "teams.lead stopped team=%s lead=%s: %s",
                        team_rt.definition.name,
                        lead.lead_id,
                        e,
                    )
                    raise
                finally:
                    entry["running"] = False
                    lead.running = False
                    # Issue #895: final checkpoint when the lead leaves the
                    # loop (completed, stopped, or failed) so the last task
                    # transitions land on disk.
                    self._flush_lead_checkpoint(team_rt.definition.name)

            entry = {"lead": lead, "lead_id": lead.lead_id, "running": True, "task": None}
            self._registry()[("lead", team_rt.definition.name)] = entry
            entry["task"] = asyncio.create_task(_run())
        except Exception as e:
            return self._error(e)
        logger.info("teams.lead_start team=%s lead=%s", team_rt.definition.name, lead.lead_id)
        return {"status": "ok", "lead_id": lead.lead_id}

    async def _handle_lead_stop(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            entry = self._lead_entry(team_rt.definition.name)
            if entry is None or entry.get("lead") is None:
                raise KeyError(f"no lead for team: {team_rt.definition.name}")
            entry["lead"].stop_requested = True
            round_ = entry["lead"].round
            # Issue #864: cooperative stop waits for the in-flight member
            # dispatch; force=True cancels the lead task outright — the escape
            # hatch for a lead wedged with no live LLM/subprocess activity.
            task = entry.get("task")
            if bool(params.get("force", False)) and task is not None and not task.done():
                task.cancel()
                logger.warning(
                    "teams.lead_stop force-cancelled lead team=%s lead=%s",
                    team_rt.definition.name,
                    entry["lead"].lead_id,
                )
        except Exception as e:
            return self._error(e)
        logger.info("teams.lead_stop team=%s round=%d", team_rt.definition.name, round_)
        return {"status": "ok", "stopped": True, "round": round_}

    async def _handle_lead_status(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            entry = self._lead_entry(team_rt.definition.name)
        except Exception as e:
            return self._error(e)
        if entry is None or entry.get("lead") is None:
            return {"status": "ok", "running": False}
        lead = entry["lead"]
        running = entry.get("running", False) and not (
            entry.get("task") is not None and entry["task"].done()
        )
        return {
            "status": "ok",
            "running": bool(running),
            "lead_id": lead.lead_id,
            "round": lead.round,
            "n_stalls": lead.n_stalls,
            "replan_count": lead.replan_count,
            "last_verdict": lead.last_verdict,
            "verdict_log": lead.vlog.tail(20),
            "tasks": {
                tid: {"status": t.status, "assignee": t.assignee}
                for tid, t in team_rt._tasks.items()
            },
        }

    # ---------- team memory (namespace-scoped) ----------

    async def _handle_memory_write(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            from ..memory_engine import MemoryEngine

            engine = getattr(self._daemon._get_runtime(), "memory_engine", None) or MemoryEngine()
            entry_id = engine.store(
                content=str(params.get("content", "") or ""),
                scope="team:" + team_rt.definition.namespace_key,
                tags=str(params.get("tags", "") or ""),
                importance=int(params.get("importance", 0) or 5),
                metadata=dict(params.get("metadata") or {}),
                team_id=team_rt.definition.namespace_key,
            )
        except Exception as e:
            return self._error(e)
        logger.info(
            "teams.memory_write team=%s entry=%s", team_rt.definition.namespace_key, entry_id
        )
        return {"status": "ok", "entry_id": entry_id}

    async def _handle_memory_read(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            from ..memory_engine import MemoryEngine

            engine = getattr(self._daemon._get_runtime(), "memory_engine", None) or MemoryEngine()
            entries = engine.recall(
                query=str(params.get("query", "") or ""),
                scope="team:" + team_rt.definition.namespace_key,
                limit=int(params.get("limit", 0) or 10),
                team_id=team_rt.definition.namespace_key,
            )
        except Exception as e:
            return self._error(e)
        return {
            "status": "ok",
            "entries": [
                {
                    "id": e.id,
                    "content": e.content,
                    "importance": e.importance,
                    "created_at": e.created_at,
                }
                for e in entries
            ],
        }

    # ---------- run replay surface (#750, harness #63 streams) ----------

    @staticmethod
    def _runs_dir(team_rt) -> str:
        # One JSONL per run at <state_dir>/runs/<task_id>/<attempt>.jsonl
        # (fusion-harness #63 convention); read-only here.
        import os

        return os.path.join(team_rt.state_dir, "runs")

    def _load_run_stream(self, team_rt, task_id: str, attempt: int):
        import os

        from fusion_harness.session_log import SessionEventLog

        path = os.path.join(self._runs_dir(team_rt), str(task_id), f"{attempt}.jsonl")
        if not os.path.isfile(path):
            raise ValueError(f"no run attempt {attempt} for task {task_id}")
        return SessionEventLog.load(path)

    @staticmethod
    def _require_generic_task(team_rt, task_id: str):
        task = team_rt.task(task_id)
        if "team_execution" in (task.metadata or {}):
            raise ValueError("managed tasks require team.execution.v1")
        return task

    async def _handle_runs_list(self, params: dict) -> dict:
        import os

        try:
            team_rt = self._require_team(params)
            task_id = str(params.get("task_id", "") or "")
            self._require_generic_task(team_rt, task_id)
            runs_dir = os.path.join(self._runs_dir(team_rt), task_id)
            attempts = []
            if os.path.isdir(runs_dir):
                for name in sorted(os.listdir(runs_dir)):
                    if not (name.endswith(".jsonl") and name[:-6].isdigit()):
                        continue
                    attempt = int(name[:-6])
                    log = self._load_run_stream(team_rt, task_id, attempt)
                    events = log.events()
                    member = ""
                    last_status = ""
                    finished = {}
                    for ev in events:
                        payload = ev.to_dict().get("payload") or {}
                        member = member or str(payload.get("member", "") or "")
                        if ev.type == "run_finished":
                            finished = payload.get("usage") or {}
                            last_status = str(payload.get("status", "") or "")
                    attempts.append(
                        {
                            "attempt": attempt,
                            "member": member,
                            "events": len(events),
                            "status": last_status,
                            "usage": finished,
                        }
                    )
        except Exception as e:
            return self._error(e)
        logger.info(
            "teams.runs_list team=%s task=%s runs=%d",
            team_rt.definition.name,
            task_id,
            len(attempts),
        )
        return {
            "status": "ok",
            "team": team_rt.definition.name,
            "task_id": task_id,
            "runs": attempts,
        }

    async def _handle_run_messages(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            task_id = str(params.get("task_id", "") or "")
            self._require_generic_task(team_rt, task_id)
            attempt = int(params.get("attempt", 0) or 0)
            if attempt <= 0:
                raise ValueError("attempt required (positive integer)")
            log = self._load_run_stream(team_rt, task_id, attempt)
            messages = [
                {
                    "seq": ev.seq,
                    "ts": ev.ts,
                    "type": ev.type,
                    "payload": ev.to_dict().get("payload") or {},
                }
                for ev in log.events()
            ]
        except Exception as e:
            return self._error(e)
        logger.info(
            "teams.run_messages team=%s task=%s attempt=%d events=%d",
            team_rt.definition.name,
            task_id,
            attempt,
            len(messages),
        )
        return {
            "status": "ok",
            "team": team_rt.definition.name,
            "task_id": task_id,
            "attempt": attempt,
            "messages": messages,
        }

    async def _handle_run_usage(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            task_id = str(params.get("task_id", "") or "")
            self._require_generic_task(team_rt, task_id)
            import os

            runs_dir = os.path.join(self._runs_dir(team_rt), task_id)
            rows = []
            if os.path.isdir(runs_dir):
                for name in sorted(os.listdir(runs_dir)):
                    if not (name.endswith(".jsonl") and name[:-6].isdigit()):
                        continue
                    attempt = int(name[:-6])
                    log = self._load_run_stream(team_rt, task_id, attempt)
                    usage = {}
                    status = ""
                    for ev in log.events():
                        if ev.type != "run_finished":
                            continue
                        payload = ev.to_dict().get("payload") or {}
                        usage = payload.get("usage") or {}
                        status = str(payload.get("status", "") or "")
                    rows.append({"attempt": attempt, "status": status, "usage": usage})
        except Exception as e:
            return self._error(e)
        logger.info(
            "teams.run_usage team=%s task=%s rows=%d", team_rt.definition.name, task_id, len(rows)
        )
        return {"status": "ok", "team": team_rt.definition.name, "task_id": task_id, "usage": rows}

    async def _handle_spend(self, params: dict) -> dict:
        # Issue #872: read-only exposure of the per-member cumulative spend
        # ledger (#859). Straight from _spend_ledger() — no recomputation,
        # no mutation; clients render spent/budget bars from this as-is.
        try:
            team_rt = self._require_team(params)
            name = str(team_rt.definition.name)
            # Issue #878: merged view — harness ledger (lead-path charges)
            # and dispatcher ledger (teams.run_member charges) take the max.
            ledger = self._merged_spend()
            spend = {
                member: int(ledger.get((team, member), 0) or 0)
                for (team, member) in ledger
                if team == name
            }
        except Exception as e:
            return self._error(e)
        logger.info("teams.spend team=%s members=%d", name, len(spend))
        return {"status": "ok", "team": name, "spend": spend}

    # ---------- mid-run steering (#748, harness #64 queue) ----------

    STEER_CAP_PER_RUN = 3

    def _current_attempt(self, team_rt, task_id: str) -> int:
        import os

        runs_dir = os.path.join(self._runs_dir(team_rt), task_id)
        try:
            names = os.listdir(runs_dir)
        except OSError:
            return 0
        attempts = [int(n[:-6]) for n in names if n.endswith(".jsonl") and n[:-6].isdigit()]
        return max(attempts) if attempts else 0

    async def _handle_supplement(self, params: dict) -> dict:
        import time

        from fusion_harness.team_runtime import TeamMessage

        try:
            team_rt = self._require_team(params)
            task_id = str(params.get("task_id", "") or "")
            task = self._require_generic_task(team_rt, task_id)
            content = str(params.get("content", "") or "")
            if not content.strip():
                raise ValueError("content required (non-empty supplement body)")
            origin = str(params.get("origin", "") or "operator")
            if origin not in ("operator", "lead"):
                raise ValueError("origin must be 'operator' or 'lead'")
            attempt = self._current_attempt(team_rt, task_id)
            if not hasattr(self, "_steer_counts"):
                self._steer_counts = {}
            key = (team_rt.definition.namespace_key, task_id, attempt)
            used = self._steer_counts.get(key, 0)
            if used >= self.STEER_CAP_PER_RUN:
                raise ValueError(
                    f"supplement cap reached: {self.STEER_CAP_PER_RUN} steers per run "
                    f"(task={task_id} attempt={attempt})"
                )
            seq = int(task.metadata.get("supplement_seq", 0) or 0) + 1
            task.metadata["supplement_seq"] = seq
            supplement_id = f"sp_{seq}"
            queued = team_rt.steer_member(task_id, content, origin=origin)
            if queued:
                status = "delivered"
            else:
                # No active run: degrade to the assignee's inbox (visible
                # next round) instead of dropping the note on the floor.
                recipient = str(task.assignee or "")
                if not recipient:
                    raise ValueError(
                        f"no active run for task {task_id} and task has no assignee for inbox downgrade"
                    )
                outcome = team_rt.send(
                    TeamMessage(
                        type="text",
                        # Mailbox contract (#31) requires a member sender;
                        # the assignee self-notes with the origin preserved
                        # in the body.
                        sender=recipient,
                        recipient=recipient,
                        body=f"[steer-late] {origin} note: {content.strip()}",
                    )
                )
                delivered = (
                    bool(outcome.get("delivered")) if isinstance(outcome, dict) else bool(outcome)
                )
                if not delivered:
                    raise ValueError("mailbox delivery failed for supplement downgrade")
                status = "delivered_as_inbox"
            self._steer_counts[key] = used + 1
            task.metadata.setdefault("supplements", []).append(
                {
                    "supplement_id": supplement_id,
                    "origin": origin,
                    "content": content.strip(),
                    "status": status,
                    "attempt": attempt,
                    "created": time.time(),
                }
            )
        except Exception as e:
            return self._error(e)
        logger.info(
            "teams.supplement team=%s task=%s id=%s status=%s attempt=%d used=%d",
            team_rt.definition.name,
            task_id,
            supplement_id,
            status,
            attempt,
            self._steer_counts[key],
        )
        return {
            "status": "ok",
            "team": team_rt.definition.name,
            "task_id": task_id,
            "supplement_id": supplement_id,
            "receipt": status,
            "attempt": attempt,
            "steers_used": self._steer_counts[key],
            "steer_cap": self.STEER_CAP_PER_RUN,
        }

    # ---------- task wakeup rules (#749, harness #65 storage) ----------

    async def _handle_wakeup_create(self, params: dict) -> dict:
        try:
            team_rt = self._require_team(params)
            task_id = str(params.get("task_id", "") or "")
            self._require_generic_task(team_rt, task_id)
            rule = dict(params.get("rule") or {})
            for key in ("kind", "at", "every", "on_timeout", "expires_at", "on_event"):
                if key in params and key not in rule:
                    rule[key] = params[key]
            stored = team_rt.add_wakeup(task_id, rule)
        except Exception as e:
            return self._error(e)
        logger.info(
            "teams.wakeup_create team=%s task=%s wake=%s kind=%s",
            team_rt.definition.name,
            task_id,
            stored.get("wake_id"),
            stored.get("kind"),
        )
        return {
            "status": "ok",
            "team": team_rt.definition.name,
            "task_id": task_id,
            "wakeup": stored,
        }
