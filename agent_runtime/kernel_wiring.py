# Issue #675: wire fusion-harness 0.10 kernel surfaces into AgentRuntime.
#
# Five wirings, each env-gated with fail-open behavior (a wiring failure
# logs and degrades — it never breaks runtime init):
#   1. token counter      -> CompactionConfig.token_counter (CJK-aware)
#   2. sandbox policy     -> kernel SandboxPolicy gate on the tool funnel
#                            (optional sandbox-exec runner on darwin)
#   3. skill registry     -> SkillsStore skills -> kernel SkillRegistry +
#                            derive_permissions rules -> PermissionEngine
#   4. kernel checkpoints -> CheckpointStore mirror at tool-call boundaries
#   5. orchestrator       -> kernel SubagentRunner/BackgroundPool/ParallelTeam
#                            delegating to the in-tree SubAgentRunner
import asyncio
import logging
import os
import shutil
import sys

from fusion_harness.checkpoint import CheckpointState, CheckpointStore
from fusion_harness.compactor import CompactionConfig
from fusion_harness.orchestrator import BackgroundPool, ParallelTeam, SubagentRunner
from fusion_harness.sandbox import ExecutionTier, SandboxPolicy
from fusion_harness.skills import (
    Skill,
    SkillError,
    SkillGrant,
    SkillRegistry,
    derive_permissions,
    parse_skill,
)
from fusion_harness.tokens import CJKAwareHeuristicTokenCounter

logger = logging.getLogger(__name__)

_TRUTHY = ("1", "true", "yes", "on")
_FALSY = ("0", "false", "no", "off")


def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in _TRUTHY


# ---------------- 1. token counter ----------------


def build_compaction_validator():
    # Issue #775/#131: post-compaction context-rot guard. Checks the
    # compacted state still carries the system prompt and any live task
    # checklist / key-decision markers. Observational only — the kernel
    # logs the verdict and emits compaction_validated; it never gates or
    # reverts the compaction. Deterministic, zero model calls.
    def validate(msgs, before_tokens):
        if not msgs:
            return False, "compacted to empty message list"
        roles = [str(m.get("role", "")) for m in msgs]
        if "system" not in roles:
            return False, "system prompt lost in compaction"
        joined = " ".join(str(m.get("content", "")) for m in msgs)
        if not joined.strip():
            return False, "compacted content empty"
        for marker in ("Task:", "Goal:", "Active tasks:"):
            if marker in joined:
                return True, "task checklist marker present (%s)" % marker
        return True, "no checklist marker (informational)"

    return validate


def build_compaction_config() -> CompactionConfig | None:
    # Issue #775/#122/#131: P-series compaction knobs. trigger_ratio makes
    # compaction threshold-triggered (default 0.85 of the context window;
    # "0"/"off" keeps the legacy consumer-invoked behavior). The validator
    # is observational and on by default (FUSION_COMPACTION_VALIDATOR=0
    # disables). Config is built when any knob is active; None = the
    # runtime keeps its default kernel config untouched.
    # Issue #831: FUSION_COMPACTION_SUMMARY_INSTRUCTIONS installs an
    # evolution-kept compaction prompt (harness 0.34
    # CompactionConfig.summary_instructions, harness issues #190/#191).
    # Unset or empty = unset knob. The kept prompt is installed explicitly
    # by the operator — EvolutionRecord never carries prompt text (privacy
    # rule), so there is no auto-load from evolution memory.
    summary_instructions = (
        os.environ.get("FUSION_COMPACTION_SUMMARY_INSTRUCTIONS", "").strip() or None
    )
    token_counter = None
    if _flag("FUSION_TOKEN_COUNTER", "0"):
        token_counter = CJKAwareHeuristicTokenCounter()
        logger.info("kernel token counter wired: CJKAwareHeuristicTokenCounter")

    trigger_ratio = None
    raw_ratio = os.environ.get("FUSION_COMPACTION_TRIGGER_RATIO", "0.85").strip()
    if raw_ratio.lower() in ("", "0", "off", "none"):
        logger.info("compaction trigger_ratio disabled (consumer-invoked only)")
    else:
        try:
            trigger_ratio = float(raw_ratio)
            if not 0.0 < trigger_ratio <= 1.0:
                logger.warning(
                    "FUSION_COMPACTION_TRIGGER_RATIO out of range %r — disabled", raw_ratio
                )
                trigger_ratio = None
        except ValueError:
            logger.warning("FUSION_COMPACTION_TRIGGER_RATIO invalid %r — disabled", raw_ratio)
            trigger_ratio = None

    validator = None
    if _flag("FUSION_COMPACTION_VALIDATOR", "1"):
        validator = build_compaction_validator()
        logger.info("post-compaction validator wired (observational)")

    if (
        token_counter is None
        and trigger_ratio is None
        and validator is None
        and summary_instructions is None
    ):
        logger.info("kernel compaction config: no knobs active")
        return None
    cfg = CompactionConfig(
        token_counter=token_counter,
        trigger_ratio=trigger_ratio,
        validator=validator,
        summary_instructions=summary_instructions,
    )
    logger.info(
        "kernel compaction config built: trigger_ratio=%s validator=%s counter=%s summary_instructions=%s",
        trigger_ratio,
        validator is not None,
        token_counter is not None,
        bool(summary_instructions),
    )
    return cfg


# ---------------- 2. sandbox policy ----------------


class SandboxExecRunner:
    # macOS sandbox-exec runner (kernel SandboxRunner protocol). Executes
    # shell-command tools under /usr/bin/sandbox-exec with a profile that
    # denies network + system-path writes. Non-command tools are rejected.
    _PROFILE = (
        "(version 1)(allow default)"
        "(deny network*)"
        '(deny file-write* (subpath "/usr") (subpath "/bin")'
        ' (subpath "/sbin") (subpath "/etc") (subpath "/private/etc"))'
    )

    def __init__(self):
        self.bin = shutil.which("sandbox-exec") or "/usr/bin/sandbox-exec"

    async def run_sandboxed(self, tool_name: str, args: dict | None) -> str:
        command = str((args or {}).get("command", "") or "")
        if not command:
            raise ValueError(
                f"sandbox-exec runner supports shell-command tools only, got {tool_name}"
            )
        logger.info("sandbox-exec running tool=%s command=%r", tool_name, command[:120])
        proc = await asyncio.create_subprocess_exec(
            self.bin,
            "-p",
            self._PROFILE,
            "/bin/sh",
            "-c",
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        text = out.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            err_text = err.decode("utf-8", errors="replace").strip()
            text = (text + ("\n" + err_text if err_text else "")).strip()
            logger.warning(
                "sandbox-exec exit=%d tool=%s err=%s", proc.returncode, tool_name, err_text[:200]
            )
        return text


def build_sandbox_policy() -> SandboxPolicy | None:
    if not _flag("FUSION_SANDBOX_POLICY", "0"):
        logger.info("kernel sandbox policy disabled (FUSION_SANDBOX_POLICY)")
        return None
    runner = None
    if _flag("FUSION_SANDBOX_EXEC", "0"):
        if sys.platform != "darwin":
            logger.warning("FUSION_SANDBOX_EXEC set but platform is not darwin — no runner")
        elif not (shutil.which("sandbox-exec") or os.path.exists("/usr/bin/sandbox-exec")):
            logger.warning("FUSION_SANDBOX_EXEC set but sandbox-exec binary missing")
        else:
            runner = SandboxExecRunner()
            logger.info("sandbox-exec runner wired")
    # #790: route runner selection through the harness resolver
    # (fusion-harness#151). "default" (FUSION_SANDBOX_BACKEND unset) returns
    # the hand-built SandboxExecRunner above unchanged — behavior is
    # byte-identical to the pre-#790 wiring. "fusion_executor" opts into the
    # fusion-executor adapter (native sandbox + PTY + git rollback); a typed
    # construction failure falls back to the default runner with a warning.
    from fusion_harness.executor_backend import select_sandbox_runner

    preferred = os.environ.get("FUSION_SANDBOX_BACKEND", "").strip() or "default"
    runner, backend_name = select_sandbox_runner(preferred=preferred, default_runner=runner)
    blocked = [
        t.strip()
        for t in os.environ.get("FUSION_SANDBOX_BLOCKED_TOOLS", "").split(",")
        if t.strip()
    ]
    policy = SandboxPolicy(runner=runner, tool_tiers={t: ExecutionTier.BLOCKED for t in blocked})
    logger.info(
        "kernel sandbox policy wired: backend=%s runner=%s blocked_tools=%d threshold=%s",
        backend_name,
        "sandbox-exec" if runner else "none",
        len(blocked),
        policy.risk_threshold,
    )
    return policy


# ---------------- 3. skill registry + derived permissions ----------------


def build_skill_registry(runtime) -> tuple[SkillRegistry, int] | None:
    engine = getattr(runtime, "permission_engine", None)
    try:
        from .paths import studio_home
        from .skills_store import SkillsStore

        skills_dir = os.environ.get("FUSION_SKILLS_DIR", "").strip() or str(studio_home() / "skills")
        store = SkillsStore(skills_dir=skills_dir)
        metas = store.list_skills()
    except Exception as e:
        logger.warning("kernel skill registry skipped: skills store unavailable: %s", e)
        return None
    registry = SkillRegistry()
    applied = 0
    for meta in metas:
        name = str(meta.get("name", ""))
        if not name:
            continue
        try:
            skill = _build_skill(store, meta)
            registry.register(skill)
            rules = derive_permissions(skill)
            if engine is not None:
                from .permissions import PermissionRule

                for r in rules:
                    engine.add_rule(PermissionRule(**r), layer="node")
            applied += len(rules)
            logger.info("kernel skill registered: %s rules=%d", name, len(rules))
        except (SkillError, ValueError, OSError) as e:
            logger.warning("kernel skill skipped name=%s: %s", name, e)
    logger.info("kernel skill registry wired: skills=%d derived_rules=%d", len(metas), applied)
    return registry, applied


def _build_skill(store, meta: dict) -> Skill:
    # Prefer harness parse_skill on the raw SKILL.md (fail-closed on
    # malformed permission clauses); fall back to studio meta mapping.
    path = str(meta.get("path", ""))
    raw = ""
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read()
        except OSError:
            raw = ""
    frontmatter = raw.split("---", 2)[1] if raw.startswith("---") else ""
    if "permissions:" in frontmatter:
        return parse_skill(raw, source=path)
    loaded = store.load_skill(str(meta.get("name", "")))
    body = str(loaded.get("body", "")) if loaded else ""
    return Skill(
        name=str(meta.get("name", "")),
        description=str(meta.get("description", "")),
        body=body,
        grant=SkillGrant(allow_tools=list(meta.get("allowed_tools") or [])),
        source=str(meta.get("source", "studio")),
    )


# ---------------- 4. kernel checkpoints ----------------


class KernelCheckpointer:
    def __init__(self, path: str):
        self.path = path
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.store = CheckpointStore(path=path)
        logger.info("kernel checkpoint store wired: %s", path)

    def save(
        self,
        session_id: str,
        messages: list,
        budget_spent_tokens: int = 0,
        permission_mode: str = "",
        metadata: dict | None = None,
    ) -> int | None:
        try:
            seq = self.store.save(
                session_id,
                CheckpointState(
                    messages=list(messages),
                    budget_spent_tokens=int(budget_spent_tokens),
                    permission_mode=str(permission_mode),
                    outbox_offset=0,
                    metadata=dict(metadata or {}),
                ),
            )
            logger.info(
                "kernel checkpoint saved session=%s seq=%s messages=%d",
                session_id,
                seq,
                len(messages),
            )
            return seq
        except Exception as e:
            logger.warning("kernel checkpoint save failed session=%s: %s", session_id, e)
            return None

    def latest(self, session_id: str) -> CheckpointState | None:
        try:
            return self.store.latest(session_id)
        except Exception as e:
            logger.warning("kernel checkpoint load failed session=%s: %s", session_id, e)
            return None


def attach_kernel_checkpointer(runtime) -> KernelCheckpointer | None:
    if not _flag("FUSION_KERNEL_CHECKPOINTS", "1"):
        logger.info("kernel checkpoints disabled (FUSION_KERNEL_CHECKPOINTS)")
        return None
    try:
        from .paths import studio_home

        cp = KernelCheckpointer(str(studio_home() / "kernel_checkpoints.db"))
    except Exception as e:
        logger.warning("kernel checkpoint store unavailable: %s", e)
        return None
    runtime.kernel_checkpoints = cp
    return cp


# ---------------- 5. orchestrator ----------------


def make_studio_agent_fn(runtime, *, managed: bool = False):
    # Only the managed HTTP adapter selects the isolated worker path.
    from .subagent import SubAgentRunner as StudioSubAgentRunner
    from .subagent import SubAgentSpec as StudioSubAgentSpec

    async def agent_fn(spec, session) -> str:
        if managed:
            if getattr(runtime, "llm_gateway", None) is None:
                raise RuntimeError("Managed Studio worker gateway is unavailable")
            runner = StudioSubAgentRunner(runtime)
        else:
            runner = getattr(runtime, "subagent_runner", None)
            if runner is None:
                runner = StudioSubAgentRunner(runtime)
                runtime.subagent_runner = runner
        sspec = StudioSubAgentSpec(
            name=spec.name,
            task=spec.prompt,
            tools=list(spec.tool_allowlist),
            permission_mode=str(spec.permission_mode or ""),
            max_turns=int(spec.max_turns or 8),
            budget_tokens=int(spec.budget_tokens or 0),
            # Issue #862: member compaction window rides the spec so long
            # member runs compact accumulated tool results instead of
            # re-sending the full history on every turn. 0 = no compaction.
            auto_compact_window=int(getattr(spec, "auto_compact_window", 0) or 0),
            # Kernel-carried routing hints: explicit model override and the
            # privacy constraint (biz pipeline). Empty metadata keys = no
            # hint; _resolve_model/_enforce_privacy own the decision.
            model=str((spec.metadata or {}).get("model", "") or ""),
            privacy=str((spec.metadata or {}).get("privacy", "") or ""),
        )
        if managed:
            report = await runner.run_managed(sspec, spec.metadata["team_execution"]["execution_id"])
        else:
            report = await runner.run(sspec)
        # Issue #826/#878: charge the harness session BEFORE any early raise so
        # SubagentResult.tokens_spent (and every budget cap keyed on it, plus
        # the teams.spend ledger) reflects real token spend on every exit path.
        # Previously only the success path charged: turn-cap partial runs and
        # failed runs reported 0 tokens, so the issue-#859 per-member budget
        # gate never tripped for members whose spend was all failed runs.
        charged = getattr(report, "tokens_used", 0) or 0
        if charged > 0 and session is not None:
            state = session.record_turn(int(charged))
            if state != "ok":
                logger.warning(
                    "kernel agent_fn token charge state=%s name=%s tokens=%d",
                    state,
                    spec.name,
                    int(charged),
                )
        # Issue #858: a turn-cap partial run is not a completed task. Surface
        # it as a raised error (kernel contract: exception → status="failed")
        # so the lead re-dispatches instead of marking the task done.
        if getattr(report, "partial", False) and getattr(report, "ok", True):
            raise RuntimeError(
                "subagent %s hit its turn cap mid-work (partial report, %s tokens): "
                "raise the member max_turns or re-dispatch with a continuation brief"
                % (spec.name, getattr(report, "tokens_used", 0))
            )
        # Issue #835: a failed subagent run must surface as a raised error,
        # not as a returned summary string. The kernel contract marks an
        # agent_fn exception as status="failed" (error preserved on the
        # SubagentResult); returning the failure text made every downstream
        # consumer (teams.run_member, bizplane dispatch) record a dead run
        # as completed and write the error prose as the stage artifact.
        if not getattr(report, "ok", True):
            error = str(getattr(report, "error", "") or "subagent run failed")
            logger.warning("kernel agent_fn subagent failed name=%s error=%s", spec.name, error)
            raise RuntimeError(f"subagent {spec.name} failed: {error}")
        text = str(getattr(report, "report", "") or "")
        logger.info(
            "kernel agent_fn subagent done name=%s ok=%s turns=%s tokens=%s",
            spec.name,
            getattr(report, "ok", None),
            getattr(report, "turns", None),
            charged,
        )
        return text

    return agent_fn


def build_kernel_orchestrator(runtime) -> dict:
    runner = SubagentRunner(bus=getattr(runtime, "lifecycle_bus", None))
    pool = BackgroundPool(runner)
    team = ParallelTeam(runner)
    logger.info("kernel orchestrator wired: subagent_runner+background_pool+parallel_team")
    return {
        "runner": runner,
        "pool": pool,
        "team": team,
        "agent_fn": make_studio_agent_fn(runtime),
        "managed_agent_fn": make_studio_agent_fn(runtime, managed=True),
    }


# ---------------- entry point ----------------


def wire_kernel_surfaces(runtime) -> dict:
    wired: dict = {}
    try:
        cfg = build_compaction_config()
        if cfg is not None:
            if getattr(runtime, "compactor", None) is not None:
                runtime.compactor.config = cfg
            wired["compaction"] = True
    except Exception as e:
        logger.warning("kernel compaction wiring failed: %s", e)
    try:
        policy = build_sandbox_policy()
        if policy is not None:
            funnel = getattr(runtime, "tool_funnel", None)
            if funnel is not None:
                funnel.sandbox_policy = policy
            wired["sandbox_policy"] = policy
    except Exception as e:
        logger.warning("kernel sandbox policy wiring failed: %s", e)
    try:
        result = build_skill_registry(runtime)
        if result is not None:
            wired["skill_registry"], wired["derived_rules"] = result
    except Exception as e:
        logger.warning("kernel skill registry wiring failed: %s", e)
    try:
        cp = attach_kernel_checkpointer(runtime)
        if cp is not None:
            wired["checkpointer"] = cp
    except Exception as e:
        logger.warning("kernel checkpoint wiring failed: %s", e)
    try:
        wired["orchestrator"] = build_kernel_orchestrator(runtime)
    except Exception as e:
        logger.warning("kernel orchestrator wiring failed: %s", e)
    logger.info("kernel surfaces wired: %s", sorted(k for k in wired))
    return wired
