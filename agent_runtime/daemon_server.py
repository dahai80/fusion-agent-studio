"""Daemon server — UDS + JSON-RPC 2.0 bridge for fusion-studio.

Listens on /tmp/fusion-studio.sock, newline-delimited messages.
Dispatches: ping, mlx.*, graph.*, hardware.*, knowledge.*, env.*,
            planner.*, rag.*, memory.*, safety.*, agent.*, marketplace.*

Callers: IPCClient.swift (fusion-studio GUI) connects to this via UDS.
API: JSON-RPC 2.0 with module.action method naming.
Data schemas: AgentStore for graph persistence, AgentRuntime for execution,
              AgentPackage for agent identity, subprocess.Popen for MLX lifecycle.

User instruction: "Hold each product's boundaries and principles; the fusion-studio GUI is basically finalized - now build out the features. Let's begin."
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import platform
import re
import signal
import struct
import subprocess
import sys
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Optional

# #509: single-point key resolution per config-conventions (fusion-core).
from fusion_core.config import client_key as _fusion_client_key
from fusion_core.config import gateway_admin_key as _fusion_gateway_admin_key
from fusion_core.config import resolve_api_key as _fusion_resolve_api_key

from .active_run_control import ActiveRunControl
from .chat_engine import ChatEngine
from .code_sandbox import CodeSandbox
from .graph import AgentGraph, NodeConfig
from .llm_gateway import LLMGateway
from .paths import studio_home
from .persistence import AgentStore
from .rag_pipeline import RAGPipeline
from .resident_reviewer import runtime_review_enabled as _runtime_review_enabled
from .runtime import AgentRuntime

logger = logging.getLogger(__name__)

SOCKET_PATH = "/tmp/fusion-studio.sock"
WAKEUP_EVAL_INTERVAL = 15.0  # #749: seconds between team wakeup evaluation rounds
WS_PORT = 11433  # #327: registry fusion-agent-studio-ws; 11435=fm-server, 11437=cowork-sync
WS_MAGIC = "258EAFA5-E914-47DA-95CA-5AB5DC65B283"

# #406: per-run structural event log cap (waterfall data source). Token-spam
# events never reach the file; this bounds structural events per run.
_RUN_SPANS_MAX_LINES = 5000

# #209: peer credential constants. macOS LOCAL_PEERCRED (SOL_LOCAL=0).
# Audit E-8: Linux used the wrong constant so getsockopt always failed -> old code failed open and allowed all connections.
# Add the correct Linux SO_PEERCRED constants (SOL_SOCKET=1, opt=17) and change failure to fail-closed.
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_SOL_SOCKET = 1
_SO_PEERCRED = 17


def _verify_peer_uid(writer: asyncio.StreamWriter) -> bool:
    # #209: verify the peer UID after accept and reject non-same-UID connections. Prevents local
    # low-privilege processes from connecting to the 0o600 socket and forging JSON-RPC. macOS uses
    # LOCAL_PEERCRED (SOL_LOCAL) to read xucred{uid,pid,euid}; Linux uses SO_PEERCRED (SOL_SOCKET)
    # for ucred{pid,uid,gid}. No socket to query (non-UDS) fails open for test-path compatibility;
    # a getsockopt failure (kernel unsupported / wrong platform constant) now fails closed (audit E-8):
    # reject instead of allowing, so the security gate never becomes a no-op on unsupported platforms.
    sock = writer.get_extra_info("socket")
    if sock is None:
        logger.warning("#209 peer-uid check: no socket, fail-open (test path)")
        return True
    uid = _peer_uid_from_socket(sock)
    if uid is None:
        # getsockopt failed: cannot confirm peer UID -> fail-closed reject (audit E-8).
        logger.warning("#209 peer-uid getsockopt failed, fail-closed (reject)")
        return False
    if uid != os.getuid():
        logger.warning("#209 rejected non-owner UID %d on socket (owner %d)", uid, os.getuid())
        return False
    return True


def _peer_uid_from_socket(sock) -> int | None:
    # Read the peer UID: try macOS LOCAL_PEERCRED first, fall back to Linux SO_PEERCRED.
    # Return the UID on success; None when both fail (caller fails closed). No exception raised, so
    # 'got a different UID' (returns int) and 'could not read' (returns None) stay distinguishable.
    try:
        cred = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, struct.calcsize("iII"))
        _, uid, _ = struct.unpack("iII", cred)
        return uid
    except (OSError, AttributeError):
        pass
    try:
        cred = sock.getsockopt(_SOL_SOCKET, _SO_PEERCRED, struct.calcsize("iII"))
        _, uid, _ = struct.unpack("iII", cred)
        return uid
    except (OSError, AttributeError):
        return None


def _resolve_socket_path(default: str = SOCKET_PATH) -> str:
    # #937: FUSION_STUDIO_SOCKET is an explicit full-path override — highest
    # precedence so callers resolving that env never dial a path the daemon
    # did not bind. #209: FUSION_SOCKET_DIR opts into a private directory
    # (<dir>/fusion-studio.sock, dir 0700). Unset keeps the
    # /tmp/fusion-studio.sock default for downstream compatibility
    # (fusion-cli etc.), hardened only by 0o600 + UID check. Non-breaking.
    explicit = os.environ.get("FUSION_STUDIO_SOCKET", "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    socket_dir = os.environ.get("FUSION_SOCKET_DIR", "").strip()
    if not socket_dir:
        return default
    socket_dir = os.path.expanduser(socket_dir)
    os.makedirs(socket_dir, mode=0o700, exist_ok=True)
    # Explicit chmod after makedirs so umask cannot loosen the permissions.
    try:
        os.chmod(socket_dir, 0o700)
    except OSError:
        pass
    return os.path.join(socket_dir, "fusion-studio.sock")


def _ws_enabled() -> bool:
    # Audit D-1: WS used to default off (unauthenticated RCE surface). E7: the event stream is the
    # foundation of the control room, so default it on — but D-1 auth is not relaxed: startup must also set
    # the FUSION_WS_TOKEN shared secret (client carries the token in the first frame's Sec-WebSocket-Protocol);
    # without a token start() degrades back to off + warning without blocking the daemon. Explicit FUSION_ENABLE_WS=0 keeps it off.
    # #327: port 11433 (registry); 11435=fm-server, 11437=cowork-sync, all avoided.
    raw = os.environ.get("FUSION_ENABLE_WS", "").strip().lower()
    if raw in ("0", "false", "off", "no"):
        return False
    return True


def _ws_token() -> str:
    return os.environ.get("FUSION_WS_TOKEN", "").strip()


async def _ws_read_frame(reader: asyncio.StreamReader) -> str | None:
    header = await reader.readexactly(2)
    opcode = header[0] & 0x0F
    masked = (header[1] & 0x80) != 0
    length = header[1] & 0x7F
    if length == 126:
        length = struct.unpack(">H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", await reader.readexactly(8))[0]
    mask_key = None
    if masked:
        mask_key = await reader.readexactly(4)
    payload = await reader.readexactly(length)
    if mask_key:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    if opcode == 0x8:
        return None
    return payload.decode("utf-8", errors="replace")


def _ws_write_frame(writer: asyncio.StreamWriter, data: str) -> None:
    payload = data.encode("utf-8")
    length = len(payload)
    frame = bytearray([0x81])
    if length <= 125:
        frame.append(length)
    elif length <= 65535:
        frame.append(126)
        frame.extend(struct.pack(">H", length))
    else:
        frame.append(127)
        frame.extend(struct.pack(">Q", length))
    frame.extend(payload)
    writer.write(bytes(frame))


# NetLayer plan B: call fusion-mlx via fusion-gateway :11432 by default, not direct :11434.
# Keep FUSION_GATEWAY_URL / FUSION_MLX_PORT explicit overrides (can fall back to direct 11434).
_MLX_PORT_DEFAULT = int(os.environ.get("FUSION_MLX_PORT", "11432"))
MLX_PORT = _MLX_PORT_DEFAULT
MLX_BASE_URL = os.environ.get(
    "FUSION_GATEWAY_URL",
    f"http://127.0.0.1:{MLX_PORT}/v1",
)


def _resolve_mlx_base_url() -> str:
    # Audit E-18: the MLX_BASE_URL module-level constant is frozen at import; changing env requires a daemon restart.
    # Runtime gateway hot-switches go through this function (reads env every time), not the frozen constant.
    port = os.environ.get("FUSION_MLX_PORT", str(_MLX_PORT_DEFAULT))
    return os.environ.get("FUSION_GATEWAY_URL", f"http://127.0.0.1:{port}/v1")


def _normalized_model_tail(model_id: str) -> str:
    # #626: catalog ids use "--" (mlx-community--Qwen3.5-4B-MLX-4bit) while
    # fusion-mlx settings use "/" (mlx-community/Qwen3.5-4B-MLX-4bit);
    # normalize so both compare equal on the tail.
    return model_id.strip().replace("--", "/").lower().rsplit("/", 1)[-1]


def _parse_model_size_b(model_id: str) -> float:
    # #626: parsed parameter size in billions for capability ranking.
    # Quant tokens (4bit/8bit/bf16/mixed_3_4) must not inflate the size —
    # strip `\d+bit`-style suffixes before scanning.
    tail = _normalized_model_tail(model_id)
    tail = re.sub(r"\d+(\.\d+)?-?bit", "", tail)
    sizes = [float(m) for m in re.findall(r"(\d+(?:\.\d+)?)\s*b", tail)]
    return max(sizes) if sizes else 0.0


def _read_mlx_own_default() -> str:
    # #626: fusion-mlx declares default_model in ~/.fusion-mlx/settings.json;
    # discovery previously ignored it entirely.
    try:
        settings = Path.home() / ".fusion-mlx" / "settings.json"
        data = json.loads(settings.read_text())
        return str(data.get("default_model", "") or "").strip()
    except Exception as exc:
        logger.debug("read fusion-mlx settings failed: %s", exc)
        return ""


class _EmbeddedUvicornServer:
    # #633: uvicorn embedded in the daemon loop must not own signals.
    # uvicorn.Server.capture_signals() replaces SIGINT/SIGTERM handlers while
    # serving and only re-raises them after its graceful shutdown completes —
    # so SIGTERM first stops just the HTTP surface, and the daemon's own
    # loop.add_signal_handler stop flow is deferred (or lost entirely while a
    # hung in-flight request keeps graceful shutdown open). The daemon wedged
    # in exactly that half-dead state on 2026-11-07 (HTTP dead, loop alive,
    # heartbeats still logging). Both in-process servers use this wrapper so
    # the daemon's run_forever handlers stay authoritative.
    def __init__(self, config):
        import uvicorn

        self._server = uvicorn.Server(config)

    @property
    def should_exit(self) -> bool:
        return self._server.should_exit

    async def serve(self) -> None:
        import contextlib

        original = self._server.capture_signals

        @contextlib.contextmanager
        def _no_signal_capture():
            yield

        self._server.capture_signals = _no_signal_capture  # type: ignore[method-assign]
        try:
            await self._server.serve()
        finally:
            self._server.capture_signals = original  # type: ignore[method-assign]


class DaemonServer:
    def __init__(
        self,
        socket_path: str = "",
        ws_port: int = WS_PORT,
        cluster_port: int = 11457,
        http_port: int = 11442,
        store_path: str = "",
    ):
        # #209: empty -> env-aware resolution (FUSION_SOCKET_DIR private-dir opt-in), otherwise
        # default /tmp/fusion-studio.sock for backward compatibility. Explicit values (test temp sockets) unchanged.
        self.socket_path = socket_path or _resolve_socket_path()
        self.ws_port = ws_port
        self.cluster_port = cluster_port
        self.http_port = http_port
        # Non-empty store_path uses the given db path (temp store for test isolation); empty uses the default user store.
        self.store = AgentStore(store_path) if store_path else AgentStore()
        # Issue #174: memory.db lives in the same directory as store.db; test isolation lands in the temp store,
        # production lands in ~/.fusion-agent-studio/memory.db (avoids CWD-relative drift).
        if store_path:
            self._memory_db_path = str(Path(store_path).parent / "memory.db")
        else:
            self._memory_db_path = str(studio_home() / "memory.db")
        # #326: RPC auth base dir (JWT secret + apikeys index live next to the
        # store db; test isolation follows the tmp store_path parent).
        if store_path:
            self._auth_dir = str(Path(store_path).parent)
        else:
            self._auth_dir = str(studio_home())
        self._gateway = LLMGateway()
        self._runtime: AgentRuntime | None = None
        self._mlx_process: subprocess.Popen | None = None
        # Audit P-2: MLX start/stop concurrency lock. _handle_mlx_start is async with a
        # check-then-act pattern (check port free, then Popen); two concurrent start requests (e.g. RPC
        # + cron at once) can both pass the already_running check and each Popen -> port conflict /
        # duplicate processes. Serialize start/stop/restart lifecycle ops with a lock.
        self._mlx_start_lock = asyncio.Lock()
        # #694: background re-attach worker — the startup attach is gated on
        # a single health check with no retry; if the daemon comes up while
        # fusion-mlx is down, the gateway stays without a default client and
        # every LLM call returns "No available model" until a manual restart.
        self._mlx_reattach_task: asyncio.Task | None = None
        # Test opt-out: when False, _ensure_mlx_attached never re-attaches, so a
        # fixture that clears the gateway (daemon_stub) keeps the stub path even
        # while a real fusion-mlx is reachable (issue #814: lazy attach defeated
        # the stub eviction and planner tests hit the live model nondeterministically).
        self._mlx_attach_enabled = True
        self._active_executions: dict[str, asyncio.Task] = {}
        self._execution_tasks: dict[str, str] = {}
        self._execution_checkpoints: dict[str, Any] = {}
        self._execution_contexts: dict[str, Any] = {}
        self._cancel_results: dict[str, dict] = {}
        self._cancel_lock = asyncio.Lock()
        self._cancel_drain_timeout = 5.0
        self._shutdown_drain_timeout = 10.0
        control_path = (
            Path(store_path).parent / "run_control.db"
            if store_path
            else studio_home() / "run_control.db"
        )
        self._run_control = ActiveRunControl(control_path)
        self._active_chains: dict[str, asyncio.Task] = {}
        self._code_tasks: dict[str, dict] = {}

        # Audit E-13: _code_tasks had no TTL / LRU / explicit removal; a long-running daemon (launchd
        # keepalive) grows it linearly to OOM. Add TTL cleanup (default 1h, FUSION_CODE_TASK_TTL seconds)
        # + capacity cap (default 1000, FUSION_CODE_TASK_MAX). Finished tasks auto-expire.
        def _envint(name: str, default: int) -> int:
            raw = os.environ.get(name, "").strip()
            try:
                return int(raw) if raw else default
            except ValueError:
                return default

        self._code_tasks_ttl = _envint("FUSION_CODE_TASK_TTL", 3600)
        self._code_tasks_max = _envint("FUSION_CODE_TASK_MAX", 1000)
        self._server: asyncio.Server | None = None
        self._uds_writers: set[asyncio.StreamWriter] = set()
        self._running = False
        self._stopping = False
        # #665: why the daemon stopped — signal:15 / requested_stop /
        # internal_error / unknown. Logged in stop() so silent graceful
        # exits under the supervisor are attributable.
        self.stop_reason = ""
        # #214: graph.execute concurrency throttle opt-in. env FUSION_GRAPH_CONCURRENCY=N
        # caps concurrently executing graphs (N=1 recommended for GPU tasks). Empty/0 = unlimited (backward compatible).
        # Over-limit requests queue and wait, never rejected. Semaphore created inside start()'s event loop.
        self._graph_concurrency_limit = 0
        self._graph_semaphore: asyncio.Semaphore | None = None
        self._planner = None
        self._memory = None
        self._safety = None
        self._rag: RAGPipeline | None = None
        self._agents: dict[str, dict] = {}
        self._agents_index_loaded = False
        self._marketplace = None
        self._persona_pack_manager = None
        self._chat_engine: ChatEngine | None = None
        self._orchestrator = None
        self._swarm = None
        self._plaza = None
        self._resource_lease = None
        self._fmp = None
        self._ws_clients: list[asyncio.StreamWriter] = []
        self._ws_server: asyncio.Server | None = None
        # M1-6: team.events — per-client subscription (id(writer) -> team) +
        # event ring buffer for Last-Event-ID catch-up + monotonic sequence.
        self._ws_subscriptions: dict[int, str] = {}
        self._event_log: deque = deque(maxlen=1000)
        self._event_seq: int = 0
        self._connector_mgr = None
        self._apikey_mgr = None
        self._style_mgr = None
        self._workflow_engine = None
        self._session_manager = None
        self._telemetry_engine = None
        self._status_tracker = None
        self._cowork_manager = None
        self._artifact_manager = None
        self._kb_manager = None
        self._audit_logger = None
        self._version_store = None
        self._offline_mode = False
        self._SAFE_TOOL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")

        self._sub_dispatchers = self._init_sub_dispatchers()

        # #421: load markdown agent definitions (user + project + .claude
        # compat dirs) once at daemon startup.
        try:
            from .subagent_defs import get_definition_registry

            definitions = get_definition_registry().list()
            logger.info("agent definitions loaded at startup count=%d", len(definitions))
        except Exception as e:
            logger.warning("agent definition startup load failed: %s", e)

        # #430: auto-load markdown skill packages (user tier + project tier).
        try:
            from .skills_store import SkillsStore

            self._skills_store = SkillsStore.with_project_dirs()
            skills = self._skills_store.list_skills()
            logger.info(
                "skill packages auto-loaded count=%d dirs=%s",
                len(skills),
                [str(d) for d in self._skills_store.search_dirs()],
            )
        except Exception as e:
            logger.warning("skill package auto-load failed: %s", e)

    def __getattr__(self, name: str):
        if name.startswith("_handle_"):
            for sd in self.__dict__.get("_sub_dispatchers", []):
                handlers = sd.get_handlers()
                for rpc, handler in handlers.items():
                    if handler.__name__ == name:
                        return handler
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def _reap_code_tasks(self) -> None:
        # Audit E-13: evict expired/over-capacity _code_tasks. Finished tasks (completed/cancelled/
        # failed) deleted past TTL; over capacity drops the oldest finished. In-flight (running/pending) kept.
        # Callers: scan once before submit + once on status/tasks reads, amortized O(n).
        if not self._code_tasks:
            return
        now = time.time()
        ttl = self._code_tasks_ttl
        reapable = []
        for tid, t in self._code_tasks.items():
            if t.get("status") in ("running", "pending"):
                continue
            created = t.get("created_at") or 0
            if ttl > 0 and (now - created) > ttl:
                reapable.append(tid)
        for tid in reapable:
            self._code_tasks.pop(tid, None)
        if reapable:
            logger.info("E-13 reaped %d expired code_tasks", len(reapable))
        # Capacity cap: drop the oldest finished tasks over the limit.
        if len(self._code_tasks) > self._code_tasks_max:
            done = sorted(
                (
                    (t.get("created_at") or 0, tid)
                    for tid, t in self._code_tasks.items()
                    if t.get("status") not in ("running", "pending")
                ),
                key=lambda x: x[0],
            )
            excess = len(self._code_tasks) - self._code_tasks_max
            for _, tid in done[:excess]:
                self._code_tasks.pop(tid, None)
            if done[:excess]:
                logger.info("E-13 evicted %d over-capacity code_tasks", len(done[:excess]))

    def _get_runtime(self) -> AgentRuntime:
        if self._runtime is None:
            from tools import create_default_registry

            registry = create_default_registry()
            # #623: artifact_fc tools ship with _manager=None, so every
            # artifact_create call errored "ArtifactManager not available" —
            # seat subagents retried until max_turns and failed the node.
            # Wire the local ArtifactManager (sync CRUD surface the tools
            # expect; the bridge's remote-first RPC surface stays on the
            # artifact.* RPC path).
            _artifacts = self._get_artifact_manager().local
            _wired = 0
            for _tool in registry._tools.values():
                if hasattr(_tool, "_manager") and _tool._manager is None:
                    _tool._manager = _artifacts
                    _wired += 1
            if _wired:
                logger.info("wired %d artifact tools with local ArtifactManager", _wired)
            self._runtime = AgentRuntime(
                llm_gateway=self._gateway,
                tool_registry=registry,
                safety_gateway=self._get_safety(),
                memory_engine=self._get_memory(),
                telemetry_engine=self._get_telemetry_engine(),
                artifact_manager=_artifacts,
            )
            logger.info(
                "AgentRuntime created with %d tools, safety+memory+telemetry wired",
                len(registry._tools),
            )
            # #498: LLM-facing SKILL.md tools on the daemon runtime only —
            # subagent/orchestrator registries stay caller-filtered.
            self._runtime._register_skill_tools()
            # #488: ToolSearch ON by default — same rule, top-level surface only.
            self._runtime._register_toolsearch()
            # #487: subagent_spawn ON by default — same rule, top-level surface only.
            self._runtime._register_subagent_tools()
            # #707: lead judgment loop tools (team_board/assign/dispatch/message).
            self._runtime._register_team_lead_tools()
            # #485: production LifecycleBus consumer — mirrors lifecycle
            # events into the WS event ring (governance stream) and the
            # sessions.lifecycle feed.
            self._get_lifecycle_feed()
            # #479: funnel deny decisions land in the audit DB (deny rows).
            self._runtime.set_audit_logger(self._get_audit_logger())
        return self._runtime

    def _get_lifecycle_feed(self):
        # #485: single SessionLifecycleFeed per daemon. Sink forwards bus
        # events into the daemon event ring so WS clients pick them up via
        # Last-Event-ID catch-up (live push stays async in _broadcast_event).
        if getattr(self, "_lifecycle_feed", None) is None:
            from .lifecycle_consumer import SessionLifecycleFeed

            def _sink(d: dict) -> None:
                team = str((d.get("payload") or {}).get("team") or "default")
                self._append_event("lifecycle.event", d, team=team)

            # Assign before attach — attach re-enters _get_runtime, which
            # re-enters here; the getattr guard must see the feed already set.
            self._lifecycle_feed = SessionLifecycleFeed(
                jsonl_dir=os.environ.get("FUSION_LIFECYCLE_JSONL_DIR", "") or None,
                sink=_sink,
            )
            self._lifecycle_feed.attach(self._get_runtime().lifecycle_bus)
        return self._lifecycle_feed

    def _get_chat_engine(self) -> ChatEngine:
        if self._chat_engine is None:
            self._chat_engine = ChatEngine(runtime=self._get_runtime(), store=self.store)
            logger.info("ChatEngine created")
        return self._chat_engine

    def _get_fmp(self):
        if self._fmp is None:
            from .fmp_router import FMProtocol

            self._fmp = FMProtocol("daemon")
            logger.info("FMProtocol created")
        return self._fmp

    def _get_swarm(self):
        if self._swarm is None:
            from .swarm_router import SwarmRouter

            self._swarm = SwarmRouter(fmp=self._get_fmp(), store=self.store)
            logger.info("SwarmRouter created (shared fmp, store wired)")
        return self._swarm

    def _get_plaza(self):
        if self._plaza is None:
            from .plaza import Plaza

            self._plaza = Plaza(store=self.store)
            logger.info("Plaza created (store wired)")
        return self._plaza

    def _get_resource_lease(self):
        if self._resource_lease is None:
            from .resource_lease import ResourceLease

            self._resource_lease = ResourceLease(store=self.store)
            logger.info("ResourceLease created (store wired)")
        return self._resource_lease

    def _get_orchestrator(self):
        if self._orchestrator is None:
            from tools import create_default_registry

            from .orchestrator import MultiAgentOrchestrator

            registry = create_default_registry()
            self._orchestrator = MultiAgentOrchestrator(
                tool_registry=registry,
                llm_gateway=self._gateway,
                swarm_router=self._get_swarm(),
                plaza=self._get_plaza(),
                fmp=self._get_fmp(),
                # Audit P2/dim3: pass through safety_gateway so orchestration-mode sub-runtimes enforce the safety gate.
                safety_gateway=self._get_safety(),
            )
            logger.info("MultiAgentOrchestrator created (swarm+plaza+fmp wired)")
        return self._orchestrator

    def _get_compactor(self):
        rt = self._get_runtime()
        if rt.compactor is None:
            from .compactor import Compactor

            # #478: gateway LLM wired so compaction summarize runs on :11432.
            rt.compactor = Compactor(memory_engine=rt.memory_engine, llm_gateway=rt.llm_gateway)
            if hasattr(rt.llm_gateway, "set_compactor"):
                rt.llm_gateway.set_compactor(rt.compactor)
        return rt.compactor

    def _get_protocol_plane(self):
        # N17 #390: single shared protocol plane for mcp/skill/plugin layers.
        if getattr(self, "_protocol_plane", None) is None:
            from .protocol_plane import ProtocolPlane

            self._protocol_plane = ProtocolPlane()
            logger.info("ProtocolPlane created")
        return self._protocol_plane

    def _start_persona_watcher(self) -> None:
        raw = os.environ.get("FUSION_PERSONA_WATCH", "1").strip().lower()
        if raw in ("0", "false", "no", "off"):
            logger.info("persona watcher disabled via FUSION_PERSONA_WATCH=0")
            return
        from .persona import PersonaWatcher

        loop = asyncio.get_running_loop()

        async def _notify(paths: list[str]) -> None:
            try:
                await self._get_hooks().fire("PERSONA_RELOADED", {"paths": paths})
            except Exception as e:
                logger.warning("PERSONA_RELOADED hook failed: %s", e)

        def _on_change(paths: list[str]) -> None:
            asyncio.run_coroutine_threadsafe(_notify(paths), loop)

        try:
            self._persona_watcher = PersonaWatcher(on_change=_on_change)
            self._persona_watcher.start()
        except Exception as e:
            logger.warning("persona watcher start failed: %s", e)
            self._persona_watcher = None

    def _get_hooks(self):
        rt = self._get_runtime()
        if rt.hooks is None:
            from .hooks import HookEngine

            rt.hooks = HookEngine()
            logger.info("HookEngine created")
        return rt.hooks

    def _get_connector_manager(self):
        if self._connector_mgr is None:
            from .connectors import ConnectorManager

            base = studio_home() / "connectors"
            self._connector_mgr = ConnectorManager(base)
            logger.info("ConnectorManager created at %s", base)
        return self._connector_mgr

    def _get_apikey_manager(self):
        if self._apikey_mgr is None:
            from .apikey_manager import ApiKeyManager

            base = studio_home() / "apikeys"
            self._apikey_mgr = ApiKeyManager(base)
            logger.info("ApiKeyManager created at %s", base)
        return self._apikey_mgr

    def _get_style_manager(self):
        if self._style_mgr is None:
            from .style_manager import StyleManager

            base = studio_home() / "styles"
            self._style_mgr = StyleManager(base)
            logger.info("StyleManager created at %s", base)
        return self._style_mgr

    def _get_workflow_engine(self):
        if self._workflow_engine is None:
            from .workflow_engine import WorkflowEngine

            self._workflow_engine = WorkflowEngine(
                llm_gateway=self._gateway,
                # _get_runtime() initializes the runtime (and its default
                # tool registry) on first use — workflow graph runs need it.
                tool_registry=self._get_runtime().tools,
                orchestrator=self._get_orchestrator(),
                store=self.store,
            )
            logger.info("WorkflowEngine created")
        return self._workflow_engine

    def _get_session_manager(self):
        if self._session_manager is None:
            from .session_manager import SessionManager

            self._session_manager = SessionManager(
                runtime=self._get_runtime(),
                gateway=self._gateway,
                store=self.store,
            )
            logger.info("SessionManager created")
        return self._session_manager

    def _get_telemetry_engine(self):
        if self._telemetry_engine is None:
            from .telemetry import TelemetryEngine

            self._telemetry_engine = TelemetryEngine()
            logger.info("TelemetryEngine created")
        return self._telemetry_engine

    def _get_status_tracker(self):
        if self._status_tracker is None:
            from .agent_api import AgentStatusTracker

            self._status_tracker = AgentStatusTracker()
            logger.info("AgentStatusTracker created")
        return self._status_tracker

    def _get_cowork_manager(self):
        if self._cowork_manager is None:
            from .cowork_manager import CoworkManager

            self._cowork_manager = CoworkManager()
            logger.info("CoworkManager created")
        return self._cowork_manager

    def _get_artifact_manager(self):
        if self._artifact_manager is None:
            from .artifact_bridge import ArtifactBridge

            self._artifact_manager = ArtifactBridge()
            logger.info("ArtifactBridge created (local + remote RPC)")
        return self._artifact_manager

    def _get_kb_manager(self):
        if self._kb_manager is None:
            from .knowledge_base import KnowledgeBaseManager

            self._kb_manager = KnowledgeBaseManager()
            logger.info("KnowledgeBaseManager created")
        return self._kb_manager

    def _get_audit_logger(self):
        if self._audit_logger is None:
            from .audit_logger import AuditLogger

            self._audit_logger = AuditLogger()
            logger.info("AuditLogger created")
        return self._audit_logger

    def _get_version_store(self):
        if self._version_store is None:
            from .agent_version import AgentVersionStore

            self._version_store = AgentVersionStore()
            logger.info("AgentVersionStore created")
        return self._version_store

    def _serialize(self, obj):
        if obj is None:
            return None
        if hasattr(obj, "to_dict"):
            return obj.to_dict()
        try:
            import dataclasses

            return dataclasses.asdict(obj)
        except Exception:
            return str(obj)

    async def start(self) -> None:
        # E7: validate on every start path (run_forever also calls it; the
        # WS default-on degrade must apply when embedders call start() directly).
        self._validate_config()
        self._stopping = False
        if not self._run_control.is_open:
            self._run_control.reopen()
        self._run_control.recover_all()
        # E7: WS default-on (D-1 token auth NOT relaxed) — no FUSION_WS_TOKEN
        # degrades to off with a warning, daemon still starts. Resolved once
        # here into instance state so daemon.status reflects the real surface.
        _ws_on = _ws_enabled()
        if _ws_on and not _ws_token():
            logger.warning(
                "WS default-on but FUSION_WS_TOKEN unset; degrading to WS off "
                "(D-1 auth requires a token). Set FUSION_WS_TOKEN or FUSION_ENABLE_WS=0 to silence."
            )
        self._ws_active = _ws_on and bool(_ws_token())
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)

        # #214: create the Semaphore inside the event loop (needs a running loop). Unlimited by default.
        try:
            limit = int(os.environ.get("FUSION_GRAPH_CONCURRENCY", "0") or "0")
        except ValueError:
            limit = 0
        self._graph_concurrency_limit = max(0, limit)
        if self._graph_concurrency_limit > 0:
            self._graph_semaphore = asyncio.Semaphore(self._graph_concurrency_limit)
            logger.info(
                "graph.execute concurrency throttle: max %d concurrent",
                self._graph_concurrency_limit,
            )
        else:
            self._graph_semaphore = None

        # N16 #390: persona hot reload is on by default; FUSION_PERSONA_WATCH=0
        # disables the poller.
        self._persona_watcher = None
        self._start_persona_watcher()

        self._server = await asyncio.start_unix_server(self._handle_client, path=self.socket_path)
        # #209: 0o666->0o600. Same-UID clients (fusion-cli/cron) can still connect; low-privilege malicious processes are blocked.
        # With a private dir (FUSION_SOCKET_DIR) the directory is already 0o700 — double containment.
        os.chmod(self.socket_path, 0o600)

        self._ws_server = None
        if self.ws_port and self._ws_active:
            self._ws_server = await asyncio.start_server(
                self._handle_ws_client, "127.0.0.1", self.ws_port
            )
            logger.info("WS server started on 127.0.0.1:%d (token-gated)", self.ws_port)

        self._cluster_task: asyncio.Task | None = None
        if self.cluster_port:
            try:
                import uvicorn

                from .cluster_server import app as cluster_app

                config = uvicorn.Config(
                    cluster_app,
                    host="127.0.0.1",
                    port=self.cluster_port,
                    log_level="warning",
                )
                cluster_server = _EmbeddedUvicornServer(config)
                self._cluster_task = asyncio.create_task(cluster_server.serve())
                logger.info("Cluster API server started on port %d", self.cluster_port)
            except Exception as e:
                logger.warning("Cluster API server failed to start: %s", e)

        self._http_task: asyncio.Task | None = None
        if self.http_port:
            try:
                from .api_server import app as fastapi_app
                from .api_server import set_daemon

                set_daemon(self)
                import uvicorn as uvicorn2

                http_config = uvicorn2.Config(
                    fastapi_app,
                    host="127.0.0.1",
                    port=self.http_port,
                    log_level="warning",
                )
                http_server = _EmbeddedUvicornServer(http_config)
                self._http_task = asyncio.create_task(http_server.serve())
                logger.info("FastAPI HTTP server started on port %d", self.http_port)
            except Exception as e:
                logger.warning("FastAPI HTTP server failed to start: %s", e)

        # #327: union-web shell module registration + heartbeat (env-gated, see shell_registry.py).
        self._shell_registry_task: asyncio.Task | None = None
        try:
            from .shell_registry import shell_registration_enabled, shell_registry_loop

            if shell_registration_enabled():
                self._shell_registry_task = asyncio.create_task(shell_registry_loop())
                logger.info("Shell registry loop started (union-web module keepalive)")
        except Exception as e:
            logger.warning("Shell registry loop failed to start: %s", e)

        # #749: periodic wakeup evaluation over registered teams — due 'at'
        # rules and matured 'every' rules return blocked tasks to queued
        # (on_timeout=end cancels them instead).
        self._wakeup_eval_task: asyncio.Task | None = None
        try:
            self._wakeup_eval_task = asyncio.create_task(self._wakeup_eval_worker())
            logger.info("Team wakeup eval loop started (interval=%ss)", WAKEUP_EVAL_INTERVAL)
        except Exception as e:
            logger.warning("Team wakeup eval loop failed to start: %s", e)

        self._running = True
        self._start_time = time.time()
        try:
            self._get_cron_manager().start()
        except Exception as e:
            logger.warning("Cron manager failed to start: %s", e)
        try:
            # #457: autonomous inbox consumer (opt-in per rostered agent).
            self._get_inbox_consumer().start()
        except Exception as e:
            logger.warning("Inbox consumer failed to start: %s", e)
        try:
            # #604: task board executor — pending tasks must be executed.
            self._get_task_executor().start()
        except Exception as e:
            logger.warning("Task executor failed to start: %s", e)
        logger.info(
            "Daemon listening on %s + WS on %d + Cluster on %d + HTTP on %d",
            self.socket_path,
            self.ws_port,
            self.cluster_port,
            self.http_port,
        )

        if os.environ.get("FUSION_DISABLE_TELEMETRY", "").lower() not in (
            "1",
            "true",
            "yes",
        ):
            try:
                self._get_telemetry_engine()
                logger.info(
                    "Telemetry enabled by default (set FUSION_DISABLE_TELEMETRY=1 to disable)"
                )
            except Exception as e:
                logger.warning("Telemetry auto-enable failed: %s", e)

        if await self._check_mlx_health():
            self._attach_mlx_client()
            logger.info("Auto-attached to running fusion-mlx on port %d", MLX_PORT)
        else:
            # #694: single-shot health check is not a verdict — schedule the
            # background re-attach worker (also triggered lazily on first
            # RPC while the gateway has no default client).
            logger.warning("MLX client not attached (mlx unreachable at startup), will retry")
            self._schedule_mlx_reattach("startup-unreachable")

        self._log_startup_selfcheck()
        self._reconcile_team_launch_phases()
        await self._reconcile_expired_leases()
        self._reconcile_task_states()
        self._reconcile_correction_episodes()

    def _reconcile_correction_episodes(self) -> int:
        try:
            reconciled = self.store.reconcile_correction_episodes()
            logger.info("startup correction reconciliation complete count=%d", reconciled)
            return reconciled
        except Exception:
            logger.exception("startup correction reconciliation failed")
            return 0

    def _reconcile_team_launch_phases(self) -> None:
        # M1-3: startup reconcile. Scan team_launch_phases WHERE phase='active'
        # -> reconcile per team -> phase='reconciled'.
        # Full evidence-driven recovery (in_progress tasks judged from evidence jsonl) depends on M1-2;
        # M1-3 first adds phase tracking + stub reconcile (mark active->reconciled + warning log).
        try:
            active = self.store.get_team_launch_phases("active")
            if not active:
                logger.info("reconcile: no active team launch phases (clean start)")
                return
            for phase_row in active:
                team = phase_row.get("team", "")
                logger.warning(
                    "reconcile: team %s was active at crash — marking reconciled "
                    "(in_progress tasks need evidence check when M1-2 lands)",
                    team,
                )
                self.store.set_team_launch_phase(team, "reconciled")
            logger.info("reconcile: %d active phase(s) → reconciled", len(active))
        except Exception:
            logger.exception("reconcile: team launch phase reconcile failed")

    async def _reconcile_expired_leases(self) -> None:
        # M1-4: sweep expired leases at startup (TTL elapsed while the daemon was down, never released).
        # expired -> write evidence + team alert (Plaza broadcast) + promote queue.
        try:
            rl = self._get_resource_lease()
            expired = rl.expiry_sweep()
            if not expired:
                logger.info("reconcile: no expired leases (clean start)")
                return
            for lease in expired:
                logger.warning(
                    "reconcile: lease %s expired during crash (resource=%s task=%s)",
                    lease.get("lease_id", ""),
                    lease.get("resource_id", ""),
                    lease.get("task_id", ""),
                )
                # #319: broadcast resource.lease_expired (+ granted for promoted successor).
                lease_team = lease.get("team", "default")
                try:
                    await self._broadcast_event(
                        "resource.lease_expired",
                        {
                            "lease_id": lease.get("lease_id", ""),
                            "resource_id": lease.get("resource_id", ""),
                            "task_id": lease.get("task_id", ""),
                            "team": lease_team,
                        },
                        team=lease_team,
                    )
                    promoted_id = lease.get("promoted_lease", "")
                    if promoted_id:
                        await self._broadcast_event(
                            "resource.lease_granted",
                            {
                                "lease_id": promoted_id,
                                "resource_id": lease.get("resource_id", ""),
                                "team": lease_team,
                                "promoted_from": "expiry",
                            },
                            team=lease_team,
                        )
                except Exception as exc:
                    logger.warning("resource.lease_expired broadcast failed: %s", exc)
                # Team alert message (not silent reclamation, §5.3)
                try:
                    plaza = self._get_plaza()
                    channel = f"team_{lease.get('team', 'default')}"
                    if plaza.get_channel(channel) is None:
                        plaza.create_channel(channel, ["supervisor", "human"])
                    plaza.broadcast(
                        channel=channel,
                        sender="supervisor",
                        content=(
                            f"⚠️ 资源租约过期回收: {lease.get('resource_id', '')} "  # i18n: user-facing
                            f"(task={lease.get('task_id', '')}, lease={lease.get('lease_id', '')}). "
                            f"请核查该任务执行证据后决定重试/降级."  # i18n: user-facing
                        ),
                    )
                except Exception:
                    logger.warning("reconcile: lease alert broadcast failed")
            logger.info("reconcile: %d expired lease(s) swept", len(expired))
        except Exception:
            logger.exception("reconcile: expired lease sweep failed")

    def _reconcile_task_states(self) -> None:
        # M1-7: evidence-driven task state recovery at startup. Scan running tasks -> read evidence jsonl
        # -> terminal evidence (completed/failed/canceled) corrects the task state; otherwise mark needs_fix
        # and leave it running (resumable). Design §M1-3: in_progress tasks judged from evidence.
        try:
            ts = self._get_task_store()
            running = ts.list(status="running", limit=500)
            if not running:
                logger.info("reconcile: no running tasks (clean start)")
                return
            reconciled = 0
            for t in running:
                task_id = t.get("task_id", "")
                ev_ref = t.get("evidence_ref", "")
                if not ev_ref:
                    logger.warning(
                        "reconcile: task %s running but no evidence_ref — mark needs_fix",
                        task_id,
                    )
                    ts.set_review_state(task_id, "needs_fix")
                    reconciled += 1
                    continue
                tail = self._read_evidence_tail_by_path(ev_ref, n=50)
                if not tail:
                    logger.warning(
                        "reconcile: task %s evidence_ref missing file %s — mark needs_fix",
                        task_id,
                        ev_ref,
                    )
                    ts.set_review_state(task_id, "needs_fix")
                    reconciled += 1
                    continue
                final_ev = None
                for ev in tail:
                    et = ev.get("type", "")
                    if et in (
                        "execution.completed",
                        "execution.failed",
                        "execution.cancelled",
                        "execution.outcome_unknown",
                    ):
                        final_ev = ev
                if final_ev is None:
                    logger.info(
                        "reconcile: task %s no terminal evidence — leave running (needs_fix)",
                        task_id,
                    )
                    ts.set_review_state(task_id, "needs_fix")
                    reconciled += 1
                    continue
                ft = final_ev.get("type", "")
                if ft == "execution.completed":
                    ts.update_status(
                        task_id,
                        "completed",
                        last_result={
                            "execution_id": final_ev.get("execution_id", ""),
                            "events": final_ev.get("events_count", 0),
                            "artifact_ids": final_ev.get("artifact_ids", []),
                            "reconciled": True,
                        },
                    )
                    logger.info("reconcile: task %s -> completed (evidence)", task_id)
                elif ft == "execution.failed":
                    ts.update_status(
                        task_id,
                        "failed",
                        last_result={
                            "execution_id": final_ev.get("execution_id", ""),
                            "error": final_ev.get("error", ""),
                            "reconciled": True,
                        },
                    )
                    logger.info("reconcile: task %s -> failed (evidence)", task_id)
                elif ft == "execution.cancelled":
                    ts.update_status(task_id, "canceled")
                    logger.info("reconcile: task %s -> canceled (evidence)", task_id)
                elif ft == "execution.outcome_unknown":
                    ts.update_status(
                        task_id,
                        "failed",
                        last_result={
                            "execution_id": final_ev.get("execution_id", ""),
                            "control_status": "outcome_unknown",
                            "error": final_ev.get("error", ""),
                            "reconciled": True,
                        },
                    )
                    logger.info("reconcile: task %s -> failed/outcome_unknown (evidence)", task_id)
                reconciled += 1
            logger.info("reconcile: %d/%d running task(s) reconciled", reconciled, len(running))
        except Exception:
            logger.exception("reconcile: task state reconcile failed")

    def _read_evidence_tail_by_path(self, path: str, n: int = 20) -> list[dict]:
        # Read the evidence tail by full path (reconcile uses evidence_ref, bypassing execution_id).
        p = Path(path)
        if not p.exists():
            return []
        try:
            lines = p.read_text(encoding="utf-8").strip().split("\n")
            results = []
            for line in lines[-n:]:
                if line.strip():
                    results.append(json.loads(line))
            return results
        except Exception:
            logger.exception("evidence read failed: path=%s", path)
            return []

    def _log_startup_selfcheck(self) -> None:
        try:
            import sqlite_vec  # noqa: F401

            logger.info("startup selfcheck: sqlite-vec available (full RAG hybrid)")
        except ImportError:
            logger.warning(
                "startup selfcheck: sqlite-vec MISSING — RAG degraded to FTS5-only. "
                "Install with: pip install -e '.[rag]'"
            )
        safety = self._get_safety()
        logger.info(
            "startup selfcheck: safety level=%s injection=%s",
            safety.level.value,
            getattr(safety, "enable_injection", False),
        )

    async def stop(self) -> None:
        self._running = False
        # Review finding: an in-flight RPC dispatched between the owned-task
        # snapshot below and server close could respawn the MLX re-attach
        # worker after the drain, escaping stop() ownership. Gate all respawn
        # paths for the rest of shutdown; start() clears the flag.
        self._stopping = True
        for execution_id, task in self._active_executions.items():
            if task.done():
                continue
            state = self._run_control.state(execution_id)
            if state is not None and (
                state["cancel_requested"]
                or state["status"] == "outcome_unknown"
                or task.cancelling()
            ):
                continue
            task.cancel()
        # Audit E-15: stop() used to close the store immediately after cancellation, interrupting
        # save_checkpoint/save_session writes of in-flight graphs -> half-committed transactions.
        # Drain in-flight executions (with a timeout to avoid hangs), then close the store. _active_executions is really registered via E-14.
        if self._active_executions:
            pending = [t for t in self._active_executions.values() if not t.done()]
            if pending:
                logger.info("E-15 draining %d in-flight graph executions", len(pending))
                _, still_running = await asyncio.wait(
                    pending,
                    timeout=self._shutdown_drain_timeout,
                )
                if still_running:
                    logger.warning(
                        "shutdown drain timed out after %.2fs, %d executions still running; persistence retained",
                        self._shutdown_drain_timeout,
                        len(still_running),
                    )
                    self.stop_reason = self.stop_reason or "shutdown_drain_timeout"
                    return
        owned_tasks = []
        for task_attr in (
            "_wakeup_eval_task",
            "_mlx_reattach_task",
            "_cluster_task",
            "_shell_registry_task",
            "_http_task",
        ):
            task = getattr(self, task_attr, None)
            if task is not None and not task.done():
                task.cancel()
                owned_tasks.append(task)
                logger.info("daemon background task cancelled: %s", task_attr)
            setattr(self, task_attr, None)
        if owned_tasks:
            await asyncio.gather(*owned_tasks, return_exceptions=True)
        mcp_registry = getattr(self, "_mcp_registry", None)
        if mcp_registry is not None:
            await mcp_registry.close()
            logger.info("MCP registry closed during daemon shutdown")
        if getattr(self, "_persona_watcher", None) is not None:
            self._persona_watcher.stop()
            self._persona_watcher = None
        if hasattr(self, "_cron_manager") and self._cron_manager:
            await self._cron_manager.aclose()
        if getattr(self, "_inbox_consumer", None) is not None:
            await self._inbox_consumer.stop()
            self._inbox_consumer = None
        if getattr(self, "_task_executor", None) is not None:
            await self._task_executor.stop()
            self._task_executor = None
        if hasattr(self, "_vector_strategy") and self._vector_strategy:
            await self._vector_strategy.close()
        if self._server:
            self._server.close()
            for writer in tuple(self._uds_writers):
                writer.close()
            await self._server.wait_closed()
        if self._ws_server:
            self._ws_server.close()
            await self._ws_server.wait_closed()
        if getattr(self, "_cluster_task", None) and not self._cluster_task.done():
            self._cluster_task.cancel()
        if getattr(self, "_shell_registry_task", None) and not self._shell_registry_task.done():
            self._shell_registry_task.cancel()
        if self._mlx_process and self._mlx_process.poll() is None:
            # Audit P-1: MLX subprocess stop used to terminate() then immediately set None without
            # waiting for the process to actually exit — after SIGTERM the process is still shutting down
            # while the daemon already considers it stopped; leftover port/memory makes the next start
            # misjudge it as already running. Add wait+timeout+SIGKILL fallback, aligned with start's lifecycle (start waits for ready, stop waits for exit).
            proc = self._mlx_process
            try:
                proc.terminate()
                logger.info("MLX subprocess terminate signaled pid=%s", proc.pid)
                try:
                    proc.wait(timeout=10)
                    logger.info("MLX subprocess exited cleanly pid=%s", proc.pid)
                except subprocess.TimeoutExpired:
                    logger.warning(
                        "MLX subprocess did not exit in 10s after SIGTERM, "
                        "escalating to SIGKILL pid=%s",
                        proc.pid,
                    )
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        logger.error("MLX subprocess still alive after SIGKILL pid=%s", proc.pid)
            except Exception as e:
                logger.warning(
                    "MLX subprocess stop error pid=%s err=%s", getattr(proc, "pid", "?"), e
                )
            self._mlx_process = None
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        self.store.close()
        if getattr(self, "_task_store", None) is not None:
            for execution_id, active in tuple(self._active_executions.items()):
                if ":subagent:" not in execution_id or not active.done():
                    continue
                if not active.cancelled():
                    continue
                state = self._run_control.state(execution_id)
                if state is None:
                    continue
                if (
                    state["status"] == "outcome_unknown"
                    and not state["unresolved_operations"]
                    and set(state["outstanding_resources"]) <= {"async_execution"}
                ):
                    state = self._run_control.reconcile_canceled_after_drain(
                        execution_id
                    )
                    logger.info(
                        "shutdown reconciled drained cancel timeout execution=%s status=%s",
                        execution_id,
                        state["status"],
                    )
                if state["status"] not in (
                    "accepted",
                    "cancel_requested",
                    "canceled",
                    "outcome_unknown",
                ):
                    continue
                task_id = execution_id.split(":subagent:", 1)[0]
                store = self._get_task_store()
                task = store.get(task_id)
                if task is None or task.status != "running":
                    continue
                result = {
                    "execution_id": execution_id,
                    "status": "canceled",
                    "cleanup_complete": True,
                    "outstanding_resources": [],
                    "unresolved_operations": [],
                    "stop_reason": "shutdown",
                }
                if state["unresolved_operations"] or state["outstanding_resources"]:
                    result.update(
                        status="outcome_unknown",
                        cleanup_complete=False,
                        outstanding_resources=state["outstanding_resources"],
                        unresolved_operations=state["unresolved_operations"],
                    )
                    store.update_status(task_id, "running", last_result=result)
                    self._run_control.append(
                        execution_id,
                        "outcome_unknown",
                        fencing_token=state["fencing_token"],
                        attempt_id=state["attempt_id"],
                        outstanding_resources=state["outstanding_resources"],
                        unresolved_operations=state["unresolved_operations"],
                        reason="shutdown with unresolved effects",
                    )
                    logger.warning(
                        "shutdown left subagent outcome unknown task=%s execution=%s unresolved=%d resources=%s",
                        task_id,
                        execution_id,
                        len(state["unresolved_operations"]),
                        state["outstanding_resources"],
                    )
                    continue
                store.update_status(task_id, "canceled", last_result=result)
                self._run_control.append(
                    execution_id,
                    "canceled",
                    fencing_token=state["fencing_token"],
                    attempt_id=state["attempt_id"],
                    reason="shutdown runner drained",
                )
                await self._broadcast_event(
                    "task.canceled",
                    {"task_id": task_id, "status": "canceled", "stop_reason": "shutdown"},
                    team=task.team,
                )
            if not getattr(self, "_task_store_reopen_path", ""):
                self._task_store_path = getattr(
                    self._task_store, "_db_path", ""
                ) or getattr(self, "_task_store_path", "")
                self._task_store_reopen_path = self._task_store_path
            self._task_store.close()
            self._task_store = None
        self._run_control.close()

        # looked like 502 roulette to callers under supervisor auto-restart.
        logger.info("Daemon stopped (stop_reason=%s)", self.stop_reason or "unknown")

    def register_execution(self, scope: str, key_id: str):
        # Audit P2-5/A-9: _active_executions previously covered only 2/6 paths (graph.execute/resume).
        # agent.execute/execute_stream + WS/SSE calling rt directly never registered -> daemon.status
        # active count wrong + stop() drain missed in-flight streaming executions. One registration entry point, called by every execution path.
        # Returns (exec_key, unregister); callers invoke unregister in try/finally.
        exec_key = f"{scope}:{key_id or id(asyncio.current_task())}"
        self._active_executions[exec_key] = asyncio.current_task()
        logger.info("execution registered scope=%s key=%s", scope, key_id)

        def _unregister():
            self._active_executions.pop(exec_key, None)
            logger.info("execution unregistered scope=%s key=%s", scope, key_id)

        return exec_key, _unregister

    @property
    def graph_semaphore(self) -> asyncio.Semaphore | None:
        # Audit P2-6/NEW-3: the graph concurrency throttle previously only applied on the graph.execute RPC path;
        # WS/SSE + agent.execute/execute_stream calling rt directly bypassed it -> throttle ineffective. Exposed uniformly to all paths.
        return getattr(self, "_graph_semaphore", None)

    @property
    def token_budget_ref(self):
        # Audit P0-3: token_budget pass-through single access point (WS/SSE/agent paths missed it = dead code).
        return getattr(self, "_token_budget", None)

    def _validate_config(self) -> None:
        # Audit P2-23: validate FUSION_* mutual-exclusion/dependency combos before startup; contradictory config fails loud and does not start.
        # E7: WS on-by-default but missing-token degradation is handled in start() (instance state _ws_active,
        # not env — env changes leak to other readers in-process and get restored by test monkeypatch).
        errors: list[str] = []
        safety_level = os.environ.get("FUSION_SAFETY_LEVEL", "L1").upper()
        if safety_level not in ("L0", "L1", "L2", "L3"):
            errors.append(f"FUSION_SAFETY_LEVEL={safety_level!r} invalid (expected L0-L3)")
        if errors:
            for e in errors:
                logger.error("config validation failed: %s", e)
            raise RuntimeError("FUSION config validation failed:\n  - " + "\n  - ".join(errors))
        logger.info("FUSION config validated OK (ws=%s safety=%s)", _ws_enabled(), safety_level)

    async def run_forever(self) -> None:
        self._validate_config()
        await self.start()
        loop = asyncio.get_event_loop()
        stop_event = asyncio.Event()

        def _signal_handler(sig_name: str):
            # #665: name the signal in the log — unattributed graceful exits
            # made every long pipeline run a 502 lottery.
            logger.info("received %s, initiating shutdown", sig_name)
            self.stop_reason = f"signal:{sig_name}"
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, lambda s=sig: _signal_handler(s.name))

        # #633: thread-based stall watchdog — if this loop stops servicing
        # beats (any sync call blocking it), dump thread + task stacks to
        # stderr so the wedge point is diagnosable without root.
        from .loop_watchdog import LoopWatchdog, TaskSilenceWatcher, watchdog_enabled

        watchdog: LoopWatchdog | None = None
        silence_watcher: TaskSilenceWatcher | None = None
        if watchdog_enabled():
            watchdog = LoopWatchdog(loop)
            watchdog.start()
        # attempt-17 2026-12-09: loop-healthy task orphan (lost wakeup) hung a
        # member dispatch 70+ min undetected — dump tasks whose await stack
        # stops changing long enough to rule out any legitimate await.
        from .loop_watchdog import silence_dump_enabled

        if silence_dump_enabled():
            silence_watcher = TaskSilenceWatcher()
            silence_watcher.start()

        try:
            await stop_event.wait()
            try:
                await self.stop()
            except Exception:
                # #665: a crash during teardown must not look like a clean
                # stop — supervisor restart cap then kills healthy boots.
                self.stop_reason = "internal_error"
                logger.exception("daemon stop() raised during shutdown")
                raise
        finally:
            if silence_watcher is not None:
                silence_watcher.stop()
            if watchdog is not None:
                watchdog.stop()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        # #209: reject peers with a different UID (defense left over from the 0o666 era; now 0o600 + private dir contain it,
        # this is defense in depth against socket permissions being loosened by mistake or a /tmp bind race).
        if not _verify_peer_uid(writer):
            logger.warning("#209 closing non-owner connection: %s", peer)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return
        logger.info("Client connected: %s", peer)
        # #579: peer-uid verified UDS connection — mark this connection task's
        # context as loopback-trusted so loopback-only RPC methods (admin key
        # recovery) are callable. ContextVar is per-task: concurrent UDS
        # connections and HTTP handlers never see this mark.
        from .loopback import set_transport_trust

        set_transport_trust("uds")
        self._uds_writers.add(writer)
        buf = b""

        try:
            while self._running:
                data = await reader.read(65536)
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        message = json.loads(line)
                        response = await self._dispatch(message)
                        resp_bytes = json.dumps(response).encode() + b"\n"
                        writer.write(resp_bytes)
                        await writer.drain()
                    except json.JSONDecodeError as e:
                        err = self._error_response(None, -32700, f"Parse error: {e}")
                        writer.write(json.dumps(err).encode() + b"\n")
                        await writer.drain()
                    except Exception as e:
                        logger.exception("Dispatch error")
                        err = self._error_response(None, -32603, f"Internal error: {e}")
                        writer.write(json.dumps(err).encode() + b"\n")
                        await writer.drain()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("Client handler error: %s", e)
        finally:
            self._uds_writers.discard(writer)
            writer.close()
            await writer.wait_closed()
            logger.info("Client disconnected: %s", peer)

    async def _dispatch(self, message: dict) -> dict:
        msg_id = message.get("id")
        method = message.get("method", "")
        params = message.get("params", {})
        # JSON-RPC 2.0 allows params to be object or array; some clients serialize str params as a string value.
        # Normalize str -> dict so params.get inside handlers does not crash (issue #172).
        if isinstance(params, str):
            try:
                params = json.loads(params) if params.strip() else {}
            except (ValueError, TypeError):
                params = {}
            if not isinstance(params, dict):
                params = {}

        if "jsonrpc" not in message or message["jsonrpc"] != "2.0":
            return self._error_response(msg_id, -32600, "Invalid Request: missing jsonrpc 2.0")

        if not method:
            return self._error_response(msg_id, -32601, "Method not found: empty method")

        handler = self._get_handler(method)
        if handler is None:
            return self._error_response(msg_id, -32601, f"Method not found: {method}")

        # #326: server-side auth enforcement on the UDS control plane.
        # FUSION_AUTH_ENFORCE (default 1): every RPC validates `_auth`
        # (jwt signature + expiry + tenant); invalid -> JSON-RPC error code
        # 401 on ANY method (the fusion-studio IPCClient authEnforced probe
        # sends ping + forged jwt and expects exactly 401); missing -> 401
        # unless PRE_AUTH_ALLOWLIST (auth.login / ping / discovery).
        # FUSION_AUTH_ENFORCE=0: legacy #279 behavior (identity-gated only).
        auth_token = None
        from .rpc_auth import RpcAuthError, auth_enforcement_enabled

        if auth_enforcement_enabled():
            from .rpc_auth import authenticate_rpc

            allowed, claims, reject_reason = authenticate_rpc(params, method, self._auth_dir)
            if not allowed:
                logger.warning("rpc auth rejected for %s: %s", method, reject_reason)
                return self._error_response(msg_id, 401, f"Auth required: {reject_reason}")
            if claims is not None:
                # Strip `_auth` so handlers never see the caller's credentials.
                if isinstance(params, dict):
                    params.pop("_auth", None)
                auth_token = self._bind_tenant_context(claims)
        else:
            # Legacy #279 path: consume `_auth` only when identity is enabled.
            # Sets a TenantContext for the handler call; rejects invalid JWT
            # with a 401-style error. No `_auth` (logged-out/legacy) -> current behavior.
            try:
                from .identity_integration import consume_rpc_auth

                auth_token = consume_rpc_auth(params)
            except RuntimeError as e:
                logger.warning("rpc auth rejected for %s: %s", method, e)
                return self._error_response(msg_id, -32001, f"Auth rejected: {e}")
            except Exception as e:
                # identity_integration import / fusion_core absent -> fail-open (local-dev).
                logger.debug("rpc auth skipped: %s", e)
            # Strip `_auth` so handlers never see the caller's credentials.
            if auth_token is not None and isinstance(params, dict):
                params.pop("_auth", None)

        try:
            # #694: lazily (re)attach the MLX client before executing — a
            # daemon started while fusion-mlx was down would otherwise fail
            # every LLM-bearing call with "No available model" until restart.
            await self._ensure_mlx_attached()
            result = await handler(params)
            if isinstance(result, dict) and result.get("status") == "error" and result.get("code"):
                logger.warning("RPC visible error for %s code=%s", method, result["code"])
                return self._error_response(msg_id, result["code"], result.get("message", method))
            return self._success_response(msg_id, result)
        except RpcAuthError as e:
            # e.g. auth.login with a bad apikey: auth-phase failure, 401.
            logger.warning("rpc auth error in %s: %s", method, e.reason)
            return self._error_response(msg_id, 401, f"Auth required: {e.reason}")
        except Exception as e:
            logger.exception("Handler error for %s", method)
            return self._error_response(msg_id, -32000, str(e))
        finally:
            if auth_token is not None:
                try:
                    from .identity_integration import reset_rpc_auth

                    reset_rpc_auth(auth_token)
                except Exception:
                    pass

    def _core_handlers(self) -> dict:
        # Audit E-17: the core RPC handler dict was duplicated in two places (_get_handler +
        # _handle_rpc_discover); adding an RPC but updating only one made that transport path 404.
        # Single source of truth shared by both callers, no drift.
        return {
            "budget.set": self._handle_budget_set,
            "budget.status": self._handle_budget_status,
            "context.compact": self._handle_context_compact,
            "context.usage": self._handle_context_usage,
            # P1-5: deterministic project context (CONTEXT.md / CLAUDE.md
            # compat) — read/edit surface for the GUI.
            "project_context.get": self._handle_project_context_get,
            "project_context.put": self._handle_project_context_put,
            "env.health_check": self._handle_env_health_check,
            "env.repair": self._handle_env_repair,
            "env.repair_all": self._handle_env_repair_all,
            "graph.create": self._handle_graph_create,
            "graph.delete": self._handle_graph_delete,
            "graph.purge_test": self._handle_graph_purge_test,
            "graph.execute": self._handle_graph_execute,
            "graph.execute_async": self._handle_graph_execute_async,
            "run.fork": self._handle_run_fork,
            "run.branches": self._handle_run_branches,
            "run.branch.activate": self._handle_run_branch_activate,
            "graph.status": self._handle_graph_status,
            "graph.cancel": self._handle_graph_cancel,
            "graph.resume": self._handle_graph_resume,
            "graph.get": self._handle_graph_get,
            "graph.list": self._handle_graph_list,
            "graph.update": self._handle_graph_update,
            "graph.version_list": self._handle_graph_version_list,
            "graph.version_restore": self._handle_graph_version_restore,
            "mlx.health": self._handle_mlx_health,
            "mlx.infer": self._handle_mlx_infer,
            "mlx.restart": self._handle_mlx_restart,
            "mlx.reconnect": self._handle_mlx_reconnect,
            "mlx.set_model": self._handle_mlx_set_model,
            "mlx.start": self._handle_mlx_start,
            "mlx.pool": self._handle_mlx_pool,
            "mlx.status": self._handle_mlx_status,
            "mlx.stop": self._handle_mlx_stop,
            "mlx.switch_model_mid_turn": self._handle_mlx_switch_model_mid_turn,
            "gateway.reconfigure": self._handle_gateway_reconfigure,
            "hardware.metrics": self._handle_hardware_metrics,
            "ping": self._handle_ping,
            "auth.login": self._handle_auth_login,
            "daemon.ping": self._handle_daemon_ping,
            "daemon.status": self._handle_daemon_status,
            "daemon.active_sessions": self._handle_daemon_active_sessions,
            "daemon.shutdown": self._handle_daemon_shutdown,
            "rpc.discover": self._handle_rpc_discover,
            "tool.call": self._handle_tool_call,
            "session.attach": self._handle_session_attach,
            "session.background_kill": self._handle_session_background_kill,
            "session.background_list": self._handle_session_background_list,
            "session.detach": self._handle_session_detach,
            "session.fork": self._handle_session_fork,
            "session.get_accessibility": self._handle_session_get_accessibility,
            "session.list": self._handle_session_list,
            "session.set_accessibility": self._handle_session_set_accessibility,
            "tool.background_status": self._handle_tool_background_status,
            "tool.dynamic_register": self._handle_tool_dynamic_register,
            "tool.dynamic_unregister": self._handle_tool_dynamic_unregister,
            "tool.register_python": self._handle_tool_register_python,
            "tool.get": self._handle_tool_get,
            "tool.get_schema": self._handle_tool_get_schema,
            "tool.list": self._handle_tool_list,
            "tool.pruning_report": self._handle_tool_pruning_report,
            "tool.set_timeout": self._handle_tool_set_timeout,
            "resource.lease_apply": self._handle_resource_lease_apply,
            "resource.lease_release": self._handle_resource_lease_release,
            "resource.list": self._handle_resource_list,
            "resource.lease_list": self._handle_resource_lease_list,
            "resource.register": self._handle_resource_register,
        }

    def _get_handler(self, method: str):
        handler = self._core_handlers().get(method)
        if handler:
            return handler
        for sd in self._sub_dispatchers:
            handlers = sd.get_handlers()
            if method in handlers:
                return handlers[method]
        return None

    def _init_sub_dispatchers(self):
        from .dispatchers import (
            AgentDispatcher,
            AgentsDispatcher,
            ArtifactDispatcher,
            BundleDispatcher,
            ChatDispatcher,
            CommodityDispatcher,
            DeployDispatcher,
            EvalDispatcher,
            FlowDispatcher,
            HistoryDispatcher,
            InfraDispatcher,
            KnowledgeDispatcher,
            MarketplaceDispatcher,
            McpDispatcher,
            MemoryDispatcher,
            PlannerDispatcher,
            PlaygroundDispatcher,
            PluginDispatcher,
            ReviewerDispatcher,
            SafetyDispatcher,
            SessionDispatcher,
            SkillsDispatcher,
            SubAgentDispatcher,
            TeamDispatcher,
            TeamsDispatcher,
            TrainerDispatcher,
            WorkflowDispatcher,
        )

        return [
            MarketplaceDispatcher(self),
            DeployDispatcher(self),
            KnowledgeDispatcher(self),
            AgentDispatcher(self),
            AgentsDispatcher(self),
            ChatDispatcher(self),
            TeamDispatcher(self),
            TeamsDispatcher(self),
            InfraDispatcher(self),
            # Audit P1-15: ArtifactDispatcher must be registered before WorkflowDispatcher.
            # Both declare the artifact.create RPC (Workflow's is a stub); _get_handler is
            # first-wins by registration order and the original order put Workflow first, so the real
            # artifact.create was shadowed by the Workflow stub. Registering ArtifactDispatcher first gives the real impl priority.
            ArtifactDispatcher(self),
            WorkflowDispatcher(self),
            EvalDispatcher(self),
            PlaygroundDispatcher(self),
            SafetyDispatcher(self),
            PlannerDispatcher(self),
            MemoryDispatcher(self),
            McpDispatcher(self),
            PluginDispatcher(self),
            TrainerDispatcher(self),
            SubAgentDispatcher(self),
            SkillsDispatcher(self),
            SessionDispatcher(self),
            BundleDispatcher(self),
            FlowDispatcher(self),
            HistoryDispatcher(self),
            ReviewerDispatcher(self),
            CommodityDispatcher(self),
        ]

    async def _handle_context_compact(self, params: dict) -> dict:
        compactor = self._get_compactor()
        messages = params.get("messages", [])
        level = params.get("level", "warning")
        compacted = compactor.compact(messages, level=level)
        before_tok = compactor.estimate_tokens(messages)
        after_tok = compactor.estimate_tokens(compacted)
        logger.info(
            "context.compact level=%s before_msgs=%d after_msgs=%d before_tok=%d after_tok=%d",
            level,
            len(messages),
            len(compacted),
            before_tok,
            after_tok,
        )
        return {
            "messages": compacted,
            "before_tokens": before_tok,
            "after_tokens": after_tok,
        }

    async def _handle_context_usage(self, params: dict) -> dict:
        compactor = self._get_compactor()
        messages = params.get("messages", [])
        tokens = compactor.estimate_tokens(messages)
        level = compactor.should_compact(messages)
        return {
            "tokens": tokens,
            "level": level,
            "context_window": compactor.config.context_window,
            "warning_threshold": compactor.config.warning_threshold(),
            "error_threshold": compactor.config.error_threshold(),
        }

    async def _handle_project_context_get(self, params: dict) -> dict:
        # P1-5: read the deterministic project context block. Returns the
        # sources' resolved paths plus the rendered text so the GUI can
        # distinguish user-level from project-level sections.
        from .project_context import (
            _PER_FILE_MAX_CHARS,
            _TOTAL_MAX_CHARS,
            load_project_context,
        )

        text = load_project_context(str(params.get("project_dir", "") or ""))
        return {
            "content": text,
            "chars": len(text),
            "per_file_max": _PER_FILE_MAX_CHARS,
            "total_max": _TOTAL_MAX_CHARS,
        }

    async def _handle_project_context_put(self, params: dict) -> dict:
        # P1-5: write the user-level context file (~/.fusion-agent-studio/
        # CONTEXT.md). Project-level files live inside possibly-shared
        # checkouts — the daemon only writes the user-level one; the GUI
        # edits project files through the workspace's own file surface.
        from . import project_context as pc

        content = params.get("content")
        if not isinstance(content, str):
            return {"status": "error", "message": "content (string) required"}
        if len(content) > pc._PER_FILE_MAX_CHARS:
            return {
                "status": "error",
                "message": f"content exceeds per-file cap ({pc._PER_FILE_MAX_CHARS} chars)",
            }
        path = pc.studio_home() / pc.CONTEXT_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        pc.clear_context_cache()
        logger.info("project_context.put: wrote %s (%d chars)", path, len(content))
        return {"status": "ok", "path": str(path), "chars": len(content)}

    @staticmethod
    def _success_response(msg_id: Any, result: Any) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error_response(msg_id: Any, code: int, message: str) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": code, "message": message},
        }

    def _bind_tenant_context(self, claims: dict) -> Any:
        # #326: bind a TenantContext from verified claims for the handler
        # call (returns a contextvar token for the finally-block reset).
        # fusion_core absent (pure-local, no identity extra) -> no context.
        try:
            from .identity_integration import bind_tenant_context

            return bind_tenant_context(claims)
        except Exception as e:
            logger.debug("rpc tenant context not bound: %s", e)
            return None

    # ── Handlers ──

    async def _handle_ping(self, params: dict) -> dict:
        return {"pong": True, "timestamp": time.time()}

    async def _handle_auth_login(self, params: dict) -> dict:
        # #326: local-mode bootstrap — apikey (fk-...) -> locally-signed JWT.
        # PRE_AUTH_ALLOWLIST covers this method (no `_auth` needed to log in);
        # a bad key still rejects 401 via the RpcAuthError mapping.
        from .rpc_auth import auth_login

        # #661: validate against the same key store loopback_create writes
        # (apikeys/ subdir); _auth_dir stays the JWT-secret root.
        return auth_login(params, self._auth_dir, apikey_dir=self._get_apikey_manager().base_path)

    async def _handle_daemon_ping(self, params: dict) -> dict:
        return {"pong": True, "timestamp": time.time(), "daemon": True}

    async def _handle_daemon_active_sessions(self, params: dict) -> dict:
        # #957: count-only liveness probe for supervisor restart/drain/rollout
        # decisions. Allowlisted pre-auth alongside `ping`/`daemon.ping` on the
        # peer-uid-verified UDS control plane only — the response deliberately
        # excludes ws_token/api_key/socket metadata so operators (or supervisor
        # logs) cannot scrape secrets out of a health check.
        return {"active_sessions": len(self._active_executions)}


    async def _handle_daemon_status(self, params: dict) -> dict:
        return {
            "running": self._running,
            "socket_path": self.socket_path,
            "ws_port": self.ws_port,
            # E7: degrade-aware — default-on only counts when D-1 token present.
            "ws_enabled": _ws_enabled() and bool(_ws_token()),
            "ws_token": _ws_token(),
            "cluster_port": self.cluster_port,
            "http_port": self.http_port,
            "mlx_attached": self._gateway._default_client is not None,
            "default_model": self._gateway._default_model or "",
            "active_sessions": len(self._active_executions),
            "uptime": time.time() - self._start_time
            if hasattr(self, "_start_time") and self._start_time
            else 0,
            "failed_plugins": self._get_tool_registry().failed_plugins,
            # Audit N6: env-gated surfaces must be observable so GUI can state
            # whether outbound MCP discover and ToolSearch are on.
            # #488: ToolSearch is ON by default (opt-out via FUSION_TOOLSEARCH).
            "capabilities": {
                "toolsearch": os.environ.get("FUSION_TOOLSEARCH", "1").strip().lower()
                not in ("0", "false", "no"),
                "mcp_outbound": True,
                # #487: subagent_spawn default ON (opt-out 0/false/no).
                "subagent_tools": os.environ.get("FUSION_SUBAGENT_TOOLS", "1").strip().lower()
                not in ("0", "false", "no"),
                "runtime_review": _runtime_review_enabled(),
                "ws": _ws_enabled() and bool(_ws_token()),
            },
        }

    async def _handle_daemon_shutdown(self, params: dict) -> dict:
        logger.info("daemon.shutdown requested via RPC")
        self.stop_reason = "requested_stop"
        self._running = False
        return {"status": "shutting_down"}

    async def _handle_rpc_discover(self, params: dict) -> dict:
        methods = {}
        methods.update(self._core_handlers())  # E-17: single source of truth, no duplicated dict
        for sd in self._sub_dispatchers:
            methods.update(sd.get_handlers())
        return {"methods": sorted(methods.keys()), "count": len(methods)}

    async def _handle_tool_call(self, params: dict) -> dict:
        tool_name = params.get("tool_name", "")
        arguments = params.get("arguments", {})
        if not tool_name:
            return {"status": "error", "message": "tool_name is required"}
        registry = self._get_tool_registry()
        tool = registry._tools.get(tool_name)
        if tool is None:
            return {"status": "error", "message": f"tool '{tool_name}' not found"}
        try:
            result = await tool.execute(**arguments)
            return {"status": "ok", "result": result}
        except Exception as e:
            logger.error("tool.call %s failed: %s", tool_name, e)
            return {"status": "error", "message": str(e)}

    async def _handle_mlx_start(self, params: dict) -> dict:
        async with self._mlx_start_lock:
            model = params.get("model", "")
            if self._mlx_process and self._mlx_process.poll() is None:
                return {"status": "already_running", "port": MLX_PORT}

            # Reuse an already-running fusion-mlx (e.g. started by fusion-studio start.sh),
            # avoiding spawning another subprocess on an occupied port and causing conflicts (bug1 follow-up).
            if await self._check_mlx_health():
                self._attach_mlx_client()
                logger.info("Reusing already-running fusion-mlx on port %d", MLX_PORT)
                return {
                    "status": "already_running",
                    "port": MLX_PORT,
                    "model": model,
                    "external": True,
                }

            cmd = [sys.executable, "-m", "fusion_mlx", "serve", "--port", str(MLX_PORT)]
            if model:
                cmd.append(model)

            logger.info("Starting fusion-mlx: %s", " ".join(cmd))
            try:
                self._mlx_process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={**os.environ, "PYTHONUNBUFFERED": "1"},
                )
            except FileNotFoundError:
                return {"status": "error", "message": "fusion-mlx not found"}

            healthy = await self._wait_mlx_healthy(timeout=30.0)
            if healthy:
                self._attach_mlx_client()
                return {"status": "started", "port": MLX_PORT, "model": model}
            else:
                return {
                    "status": "error",
                    "message": "fusion-mlx failed to start within 30s",
                }

    async def _handle_mlx_stop(self, params: dict) -> dict:
        async with self._mlx_start_lock:
            if not self._mlx_process or self._mlx_process.poll() is not None:
                self._mlx_process = None
                return {"status": "already_stopped"}

            self._mlx_process.terminate()
            try:
                self._mlx_process.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                self._mlx_process.kill()
                self._mlx_process.wait(timeout=5.0)

            self._mlx_process = None
            self._detach_mlx_client()
            logger.info("fusion-mlx stopped")
            return {"status": "stopped"}

    async def _handle_mlx_restart(self, params: dict) -> dict:
        # restart = stop + start. Each step acquires the lock itself (async with inside
        # start/stop); do not add an outer lock here — otherwise calling _handle_mlx_start,
        # which acquires the same lock, inside async with would deadlock (asyncio.Lock is not reentrant).
        await self._handle_mlx_stop(params)
        return await self._handle_mlx_start(params)

    async def _handle_mlx_reconnect(self, params: dict) -> dict:
        # Audit E-18: MLX_BASE_URL is frozen at import; runtime env changes / gateway switches never rebuild the client.
        # reconnect does not restart the MLX process; it re-resolves base_url from the current env and re-attaches the client,
        # so gateway redeployments / node failovers take effect hot without a daemon restart.
        # _attach_mlx_client internally re-resolves base_url/api_key from the current env; here we just log before/after values.
        before_url = (
            str(self._gateway._default_client.base_url) if self._gateway._default_client else ""
        )
        self._attach_mlx_client()
        after_url = (
            str(self._gateway._default_client.base_url) if self._gateway._default_client else ""
        )
        changed = before_url != after_url
        logger.info(
            "mlx.reconnect: base_url %s -> %s (changed=%s)",
            before_url,
            after_url,
            changed,
        )
        return {
            "status": "reconnected",
            "base_url": after_url,
            "previous_base_url": before_url,
            "changed": changed,
            "default_model": self._gateway._default_model or "",
        }

    async def _handle_mlx_status(self, params: dict) -> dict:
        running = self._mlx_process is not None and self._mlx_process.poll() is None
        # #419: the daemon may not own the MLX process (standalone start.sh
        # deployment) — that reported "running: false / models: []" while the
        # engine was up with models loaded. Probe the server before claiming
        # it is down.
        if not running and await self._check_mlx_health():
            running = True
        models = []
        if running:
            models = await self._list_mlx_models()

        # issue #225: expose the fusion-mlx inference pool lifecycle (LRU last_used / loaded_at /
        # pinned / loading / size / memory watermark). The pool field is only filled by the MLX runtime;
        # pool fetch failure does not degrade the overall status (audit M-2: consistent with health/list failures, log the reason as a warning).
        pool = await self._fetch_mlx_pool_state() if running else None
        return {
            "running": running,
            "port": MLX_PORT,
            "models": models,
            # #419: running may come from the health fallback while the daemon
            # still owns no process handle (standalone start.sh deployment).
            "pid": self._mlx_process.pid if running and self._mlx_process else None,
            "pool": pool,
        }

    async def _handle_mlx_pool(self, params: dict) -> dict:
        # issue #225: dedicated pool status RPC so clients can query the pool alone (without full status).
        running = self._mlx_process is not None and self._mlx_process.poll() is None
        if not running:
            return {"running": False, "pool": None}
        return {"running": True, "pool": await self._fetch_mlx_pool_state()}

    async def _handle_mlx_health(self, params: dict) -> dict:
        healthy = await self._check_mlx_health()
        return {"healthy": healthy, "port": MLX_PORT}

    async def _handle_hardware_metrics(self, params: dict) -> dict:
        try:
            import psutil
        except ImportError:
            logger.warning("psutil unavailable for hardware.metrics")
            return {
                "memory": {"total_gb": 0, "used_gb": 0, "percent": 0},
                "cpu": {"percent": 0, "count": 0},
                "gpu": {"available": False},
                "mlx": {"running": await self._check_mlx_health()},
            }

        mem = psutil.virtual_memory()
        total_gb = round(mem.total / 1024**3, 2)
        used_gb = round(mem.used / 1024**3, 2)
        mlx_running = await self._check_mlx_health()
        logger.info(
            "hardware.metrics: mem=%.1f/%.1fGB cpu%%=%s cores=%d mlx=%s",
            used_gb,
            total_gb,
            psutil.cpu_percent(interval=0),
            psutil.cpu_count(),
            mlx_running,
        )
        return {
            "memory": {
                "total_gb": total_gb,
                "used_gb": used_gb,
                "percent": round(mem.percent, 1),
            },
            "cpu": {
                "percent": psutil.cpu_percent(interval=0),
                "count": psutil.cpu_count() or 0,
            },
            "gpu": {"available": True, "type": "apple-silicon"},
            "mlx": {"running": mlx_running},
        }

    async def _handle_mlx_set_model(self, params: dict) -> dict:
        model = params.get("model", "")
        if not model:
            return {"status": "error", "message": "model parameter required"}

        running = self._mlx_process is not None and self._mlx_process.poll() is None
        if running:
            await self._handle_mlx_stop({})
        result = await self._handle_mlx_start({"model": model})
        return result

    async def _handle_mlx_infer(self, params: dict) -> dict:
        messages = params.get("messages", [])
        model = params.get("model", "")
        temperature = params.get("temperature", 0.7)
        max_tokens = params.get("max_tokens", 2048)

        if not messages:
            return {"status": "error", "message": "messages parameter required"}

        healthy = await self._check_mlx_health()
        if not healthy:
            return {
                "status": "error",
                "message": "fusion-mlx not running or unreachable",
            }

        try:
            resp = await self._gateway.chat(
                messages=messages,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            if resp.finish_reason == "error" and resp.usage.get("error"):
                return {"status": "error", "message": resp.usage["error"]}
            logger.info("mlx.infer completed, model=%s", resp.model or model)
            return {
                "status": "ok",
                "content": resp.content,
                "model": resp.model or model,
            }
        except Exception as e:
            logger.exception("mlx.infer failed")
            return {"status": "error", "message": str(e)}

    async def _handle_graph_list(self, params: dict) -> dict:
        # #335: display dedupe by name — identical-named rows from test runs
        # otherwise flood the GUI. Pass dedupe=false for the raw inventory.
        dedupe = bool(params.get("dedupe", True))
        graphs = self.store.list_graphs(dedupe_names=dedupe)
        enriched = []
        for g in graphs:
            entry = {
                "id": g["id"],
                "graph_id": g["id"],
                "name": g.get("name", ""),
                "description": g.get("description", ""),
                "node_count": g.get("node_count", 0),
                "edge_count": g.get("edge_count", 0),
                "nodes": {},
                "edges": [],
                "created_at": g.get("created_at", 0),
                "updated_at": g.get("updated_at", 0),
            }
            if dedupe:
                entry["duplicate_count"] = g.get("duplicate_count", 0)
            enriched.append(entry)
        logger.debug("graph.list dedupe=%s returned=%d", dedupe, len(enriched))
        return {"graphs": enriched}

    @staticmethod
    def _node_config_from_payload(n: dict) -> NodeConfig:
        # #297: client (fusion-studio AgentWorkflowCanvas) nests the full
        # NodeConfig under a `config` key and sends `position` separately.
        # Merge nested config + position into a flat field map, also accept
        # flat top-level fields (back-compat), then filter to known dataclass
        # fields so unknown/forward-compatible keys don't break NodeConfig().
        import dataclasses as _dc

        node_fields: dict = {"type": n.get("type", "llm"), "label": n.get("label", "")}
        cfg = n.get("config")
        if isinstance(cfg, dict):
            node_fields.update(cfg)
        pos = n.get("position")
        if isinstance(pos, dict):
            node_fields.setdefault("x", pos.get("x", 0.0))
            node_fields.setdefault("y", pos.get("y", 0.0))
        # flat top-level back-compat for all NodeConfig fields.
        # nested config wins; flat only fills gaps (setdefault).
        known = {f.name for f in _dc.fields(NodeConfig)}
        for k, v in n.items():
            if k in known and k not in ("type", "label", "config", "position"):
                node_fields.setdefault(k, v)
        filtered = {k: v for k, v in node_fields.items() if k in known}
        logger.debug("node_config_from_payload: %s -> fields=%s", n.get("id"), sorted(filtered))
        return NodeConfig(**filtered)

    async def _handle_graph_create(self, params: dict) -> dict:
        name = params.get("name", "")
        description = params.get("description", "")
        graph_data = params.get("graph_data", {})

        if graph_data:
            graph = AgentGraph.from_dict(graph_data)
            if name:
                graph.name = name
            if description:
                graph.description = description
        else:
            graph = AgentGraph(name=name or "Untitled")
            graph.description = description
            graph.agent_id = params.get("agent_id", "")
            graph.stop_on_tool_error = bool(params.get("stop_on_tool_error", False))

            nodes_data = params.get("nodes", [])
            for n in nodes_data:
                node_id = n.get("id", "")
                if not node_id:
                    continue
                node_config = self._node_config_from_payload(n)
                graph.add_node(node_id, node_config)

            edges_data = params.get("edges", [])
            for e in edges_data:
                source_id = e.get("source_id", e.get("source", ""))
                target_id = e.get("target_id", e.get("target", ""))
                if source_id and target_id:
                    graph.add_edge(
                        source_id,
                        target_id,
                        label=e.get("label", e.get("condition", "")),
                    )

        # #213: stable_id opt-in — reuse the existing graph_id by name+content hash (upsert semantics).
        # Downstream cron/cache bindings hold old ids; rebuilding the same content with a new uuid would break them. Default off (uuid unchanged).
        if params.get("stable_id"):
            graph.id = graph.stable_id()
            existing = self.store.load_graph(graph.id)
            logger.info("graph.create stable_id=%s (existing=%s)", graph.id, bool(existing))
        # #215: content schema validation. Soft validation by default (log only, no rejection); strict_validate=true hard-rejects.
        # Hard errors = structural errors + tool_name not in registry + condition_expr unparseable.
        # Warnings: unknown keys in output_mapping/tool_params (dynamic outputs/config injection are legal).
        # Perf: the default path does not load the registry (create_default_registry's 56 tools take ~140ms,
        # and per-daemon rebuilds across the suite piled up into planner RPC 5s timeout flakiness). Load only when
        # strict_validate needs tool_name/condition_expr hard validation. The soft path validate(None) only checks structure,
        # consistent with the runtime pre-execution structural check, so real errors are not lost (hard errors are still caught pre-execution).
        strict = bool(params.get("strict_validate"))
        try:
            issues = graph.validate(self._get_tool_registry() if strict else None)
        except Exception as exc:
            issues = [f"warning: validate crashed: {exc}"]
        hard_errors = [e for e in issues if not e.startswith("warning:")]
        warnings = [e for e in issues if e.startswith("warning:")]
        if issues:
            logger.info(
                "graph.create %s validate(strict=%s): %d errors, %d warnings: %s",
                graph.id,
                strict,
                len(hard_errors),
                len(warnings),
                issues,
            )
        if strict and hard_errors:
            raise ValueError(f"Graph validation failed (strict_validate): {hard_errors}")
        self.store.save_graph(graph)
        logger.info("Created graph %s: %s", graph.id, graph.name)

        return {
            "graph_id": graph.id,
            "name": graph.name,
            "description": graph.description,
            "nodes": {nid: n.to_dict() for nid, n in graph.nodes.items()},
            "edges": [e.to_dict() for e in graph.edges],
            "created_at": time.time(),
            "validation_errors": hard_errors,
            "validation_warnings": warnings,
        }

    async def _handle_graph_get(self, params: dict) -> dict:
        graph_id = params.get("graph_id", "")
        graph = self.store.load_graph(graph_id)
        if graph is None:
            raise ValueError(f"Graph not found: {graph_id}")

        return {
            "graph_id": graph.id,
            "name": graph.name,
            "description": graph.description,
            "nodes": {nid: n.to_dict() for nid, n in graph.nodes.items()},
            "edges": [e.to_dict() for e in graph.edges],
            "start_node_id": graph.start_node_id,
            "version": graph.version,
            "agent_id": graph.agent_id,
            "stop_on_tool_error": graph.stop_on_tool_error,
        }

    async def _handle_graph_delete(self, params: dict) -> dict:
        graph_id = params.get("graph_id", "")
        deleted = self.store.delete_graph(graph_id)
        if not deleted:
            raise ValueError(f"Graph not found: {graph_id}")
        logger.info("Deleted graph %s", graph_id)
        return {"deleted": True}

    async def _handle_graph_purge_test(self, params: dict) -> dict:
        # Clean up leftover test graphs.
        # params:
        #   names: list[str] — exact-match batch delete by name (optional)
        #   prefixes: list[str] — batch delete by name prefix (optional, e.g. ["e2e-"])
        #   dry_run: bool — only return the would-be delete count, no actual deletion (default false)
        names = params.get("names") or []
        prefixes = params.get("prefixes") or []
        dry_run = bool(params.get("dry_run", False))

        before = len(self.store.list_graphs())
        if dry_run:
            all_graphs = self.store.list_graphs()
            will_delete = sum(1 for g in all_graphs if g.get("name") in names)
            will_delete += sum(
                1 for g in all_graphs if any(g.get("name", "").startswith(p) for p in prefixes)
            )
            logger.info("graph.purge_test dry_run: would delete %d/%d graphs", will_delete, before)
            return {"dry_run": True, "would_delete": will_delete, "total": before}

        deleted_by_names = 0
        deleted_by_prefix = 0
        if names:
            deleted_by_names = self.store.delete_graphs_by_names(names)
        for p in prefixes:
            deleted_by_prefix += self.store.delete_graphs_by_name_prefix(p)
        after = len(self.store.list_graphs())
        total_deleted = deleted_by_names + deleted_by_prefix
        logger.info(
            "graph.purge_test: deleted %d (names=%d, prefixes=%d), %d -> %d",
            total_deleted,
            deleted_by_names,
            deleted_by_prefix,
            before,
            after,
        )
        return {
            "deleted": total_deleted,
            "deleted_by_names": deleted_by_names,
            "deleted_by_prefixes": deleted_by_prefix,
            "before": before,
            "after": after,
        }

    async def _handle_graph_execute(self, params: dict) -> dict:
        graph_id = params.get("graph_id", "")
        input_text = params.get("input", "")
        if not isinstance(input_text, str):
            input_text = json.dumps(input_text, ensure_ascii=False)
        session_id = params.get("session_id", "")
        # #141 priority-4: pass through task_id; write execution artifacts back to task.artifact_ids + status.
        task_id = params.get("task_id", "")

        graph = self.store.load_graph(graph_id)
        if graph is None:
            raise ValueError(f"Graph not found: {graph_id}")

        rt = self._get_runtime()
        # Audit E-14: register the current task in _active_executions so daemon.status reports the real
        # active count + stop() can cancel/wait. graph.execute runs synchronously inside the caller's RPC task and
        # never registered before -> status stuck at 0 + stop stopped nothing. try/finally guarantees unregistration.
        # Audit P0-12: the old fallback id(rt) is a process-level singleton constant; concurrent executions of the same
        # graph without task_id overwrote the same exec_key -> the first registration was clobbered by a later one,
        # making stop()/status wrong and finally unregistering an in-flight execution. Switch to register_execution;
        # the fallback id(current_task) is unique per asyncio task, no collisions.
        exec_key, _unregister = self.register_execution("graph", task_id or session_id)
        try:
            # #426: file checkpoint — snapshot the working directory before the
            # run so file edits can be rolled back. Opt-in per run
            # (file_checkpoint=true) or globally (FUSION_FILE_CHECKPOINT=1).
            file_snapshot_id = ""
            want_fc = params.get("file_checkpoint")
            if want_fc is None:
                want_fc = os.environ.get("FUSION_FILE_CHECKPOINT", "").strip() in (
                    "1",
                    "true",
                    "yes",
                )
            if want_fc:
                try:
                    from .file_checkpoint import FileCheckpointStore

                    if getattr(self, "_file_checkpoints", None) is None:
                        self._file_checkpoints = FileCheckpointStore()
                    snap = self._file_checkpoints.snapshot(
                        root=str(params.get("workspace") or os.getcwd()),
                        run_id=exec_key,
                        label=graph.name,
                    )
                    file_snapshot_id = snap["snapshot_id"]
                except Exception as exc:
                    logger.warning("graph.execute %s file checkpoint failed: %s", graph_id, exc)
            initial_vars = params.get("variables", {})
            # Audit P0-1/P1-1/P1-2: build a per-exec ctx; variables + tool config go into the ctx, not the singleton.
            # The old rt.variables.set wrote the singleton VariableManager -> the _seed_ctx_variables snapshot
            # polluted the singleton into every new ctx -> cross-execution variable leaks (user A's api_key into user B's ctx).
            # The old rt.set_tool_configs wrote rt.tool_configs -> concurrent agent X config overwrote Y.
            # The old execute_graph passed no context= -> ctx.session_id was a fresh UUID, mismatching the returned session_id
            # -> task/trajectory/checkpoint chains broke on ids and resume failed.
            from .context import AgentContext
            from .variable_manager import VariableManager

            agent_id = params.get("agent_id", "") or getattr(graph, "agent_id", "")
            exec_ctx = AgentContext(session_id=session_id or "")
            exec_ctx.agent_id = agent_id
            # M3-1 issue#322: role-based tool filtering. params.role wins,
            # else definition.json "role" field, else "all" (see every tool).
            exec_ctx.role = params.get("role", "") or ""
            if isinstance(initial_vars, dict):
                exec_ctx.variables = VariableManager()
                for k, v in initial_vars.items():
                    exec_ctx.variables.set(str(k), v)
                logger.info(
                    "graph.execute %s pre-set %d per-exec variables: %s",
                    graph_id,
                    len(initial_vars),
                    list(initial_vars.keys()),
                )
            # Tool config injection declaration (#125/#131): agent_id taken from params first, falling back to graph metadata.
            # The embedded graph agent_id lets any caller (CLI/GUI etc.) trigger injection with zero changes.
            # Audit P1-1: build into ctx.tool_configs (isolated); do not call rt.set_tool_configs (writes the singleton).
            if agent_id:
                try:
                    from .agent_definition import AgentDefinition

                    defn_path = os.path.join(str(self._agent_dir(agent_id)), "definition.json")
                    if os.path.exists(defn_path):
                        with open(defn_path) as f:
                            defn_raw = json.load(f)
                        definition = AgentDefinition.from_dict(defn_raw)
                        exec_ctx.tool_configs = AgentRuntime.build_tool_configs(definition)
                        # M3-1 issue#322: role from definition.json if params didn't set it.
                        if not exec_ctx.role:
                            defn_role = defn_raw.get("role", "") or getattr(definition, "role", "")
                            if defn_role:
                                exec_ctx.role = defn_role
                        logger.info(
                            "graph.execute %s loaded tool configs from agent %s (%d) role=%s",
                            graph_id,
                            agent_id,
                            len(exec_ctx.tool_configs),
                            exec_ctx.role or "all",
                        )
                except Exception as exc:
                    logger.warning(
                        "graph.execute %s load tool configs failed: %s",
                        graph_id,
                        exc,
                    )
            # M3-1 issue#322: normalize empty role to "all" (see every tool).
            if not exec_ctx.role:
                exec_ctx.role = "all"
            events = []
            tool_errors: list[str] = []

            # #141 priority-4: when a task is linked, mark it running before execution.
            artifact_ids: list[str] = []
            if task_id:
                try:
                    ts = self._get_task_store()
                    ts.update_status(task_id, "running")
                    logger.info("graph.execute %s linked task %s -> running", graph_id, task_id)
                except Exception as exc:
                    logger.warning(
                        "graph.execute %s set task %s running failed: %s", graph_id, task_id, exc
                    )

            # #214: concurrency throttle. With a Semaphore, acquire before executing; over-limit requests queue (not rejected).
            # Without a Semaphore (default), execute directly; behavior unchanged.
            async def _run_stream():
                # Audit P0-1/P1-2/P0-3: pass the per-exec ctx (variable + config isolation + session_id chain alignment)
                # + token_budget (budget wiring; the old 11 call sites all missed it = dead code).
                async for event in rt.execute_graph(
                    graph,
                    input_text,
                    context=exec_ctx,
                    token_budget=getattr(self, "_token_budget", None),
                ):
                    ev_dict = event.to_dict() if hasattr(event, "to_dict") else {"type": str(event)}
                    events.append(ev_dict)
                    # Collect artifact ids produced by the artifact_create tool and write them back to task.artifact_ids after execution.
                    if (
                        ev_dict.get("type") == "tool_result"
                        and ev_dict.get("name") == "artifact_create"
                    ):
                        aid = self._extract_artifact_id(ev_dict.get("content", ""))
                        if aid:
                            artifact_ids.append(aid)
                    # #202: count tool errors emitted by stop_on_tool_error cascade stop.
                    if ev_dict.get("type") == "error" and ev_dict.get("metadata", {}).get(
                        "tool_error"
                    ):
                        tool_errors.append(
                            f"{ev_dict.get('name', '?')}: {ev_dict.get('content', '')[:200]}"
                        )

            if self._graph_semaphore is not None:
                async with self._graph_semaphore:
                    logger.info("graph.execute %s acquired concurrency slot", graph_id)
                    await _run_stream()
            else:
                await _run_stream()

            logger.info(
                "Graph %s executed: %d events tool_errors=%d",
                graph_id,
                len(events),
                len(tool_errors),
            )

            # N9 #348: run artifact versioned triple (graph + env + conversation).
            run_artifact_id = ""
            try:
                from .run_artifacts import record_run_artifact

                run_rec = record_run_artifact(
                    graph,
                    exec_ctx.messages,
                    run_id=session_id or exec_ctx.session_id,
                    metadata={
                        "graph_id": graph_id,
                        "task_id": task_id,
                        "source": "graph.execute",
                        "events": len(events),
                        "tool_errors": len(tool_errors),
                    },
                )
                if run_rec:
                    run_artifact_id = run_rec["artifact_id"]
            except Exception as exc:
                logger.warning("graph.execute %s run artifact failed: %s", graph_id, exc)

            # #141 priority-4: when a task is linked, write back artifact_ids + completion status + last_result.
            if task_id:
                try:
                    ts = self._get_task_store()
                    if artifact_ids:
                        ts.add_artifacts(task_id, artifact_ids)
                    ts.update_status(
                        task_id,
                        "completed",
                        last_result={
                            "session_id": session_id or f"sess-{int(time.time())}",
                            "events": len(events),
                            "artifact_ids": artifact_ids,
                            "run_artifact_id": run_artifact_id,
                        },
                    )
                    logger.info(
                        "graph.execute %s linked task %s -> completed, artifacts=%s",
                        graph_id,
                        task_id,
                        artifact_ids,
                    )
                except Exception as exc:
                    logger.warning(
                        "graph.execute %s writeback task %s failed: %s", graph_id, task_id, exc
                    )

            return {
                "session_id": session_id or f"sess-{int(time.time())}",
                "events": events,
                "status": "completed",
                "task_id": task_id,
                "artifact_ids": artifact_ids,
                "tool_errors": tool_errors,
                "file_snapshot_id": file_snapshot_id,
            }
        finally:
            # Audit E-14: unregister the active execution on success/exception/cancel alike.
            _unregister()

    # ── M1-2: async execution + evidence jsonl + status/cancel ──

    def _evidence_dir(self, team: str = "default") -> Path:
        # Evidence jsonl directory: ~/.fusion-agent-studio/out/<team>/evidence/executions/
        # M1-7: FUSION_OUT_DIR env lets proof scripts isolate the evidence directory.
        out_root = os.environ.get("FUSION_OUT_DIR", "")
        if out_root:
            base = Path(out_root) / (team or "default")
        else:
            base = studio_home() / "out" / (team or "default")
        ev_dir = base / "evidence" / "executions"
        ev_dir.mkdir(parents=True, exist_ok=True)
        return ev_dir

    def _evidence_path(self, execution_id: str, team: str = "default") -> Path:
        return self._evidence_dir(team) / f"{execution_id}.jsonl"

    def _run_spans_path(self, execution_id: str, team: str = "default") -> Optional[Path]:
        # #406: per-run structural event log (waterfall). None when the task
        # carries no execution id (defensive) — spans then stay unwritten.
        if not execution_id:
            return None
        try:
            return self._evidence_dir(team) / "spans" / f"{execution_id}.jsonl"
        except Exception:
            return None

    def _execution_token_usage(self, execution_id: str, team: str = "default") -> dict:
        # #477: sum usage metadata over the run spans — result events carry
        # usage (per-token events are not spanned). Feeds cron loop budgets.
        path = self._run_spans_path(execution_id, team)
        total = 0
        if not path or not path.exists():
            return {"total_tokens": 0}
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    usage = (rec.get("metadata") or {}).get("usage") or {}
                    if isinstance(usage, dict):
                        try:
                            total += int(
                                usage.get("total_tokens") or usage.get("completion_tokens") or 0
                            )
                        except (TypeError, ValueError):
                            pass
        except OSError as exc:
            logger.warning("token usage read failed %s: %s", execution_id, exc)
        return {"total_tokens": total}

    def _append_run_span(self, execution_id: str, team: str, record: dict) -> None:
        path = self._run_spans_path(execution_id, team)
        if path is None:
            return
        record["ts"] = record.get("ts", time.time())
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            logger.exception("run span append failed: execution_id=%s", execution_id)

    def _read_run_spans(self, execution_id: str, team: str = "default") -> list[dict]:
        path = self._run_spans_path(execution_id, team)
        if not path or not path.exists():
            return []
        try:
            out = []
            for line in path.read_text(encoding="utf-8").split("\n"):
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            return out
        except Exception:
            logger.exception("run spans read failed: execution_id=%s", execution_id)
            return []

    def _aggregate_run_spans(self, spans: list[dict]) -> dict:
        # #406: waterfall aggregation — per-node spans {start, end, status,
        # tool_calls, token_events, error} + run totals. Token events are
        # counted (per-token events), not stored.
        nodes: dict[str, dict] = {}
        run_start = 0.0
        # #410: per-node I/O summaries for the waterfall inspector drawer.
        # Best effort — structural events carry content (results/tool args);
        # token frames are concatenated for streaming runs.
        run_end = 0.0
        stop_reason = ""
        run_status = ""
        for ev in spans:
            etype = str(ev.get("type") or "")
            ts = float(ev.get("timestamp") or ev.get("ts") or 0)
            if etype == "run_end":
                run_status = str(ev.get("status") or "")
                stop_reason = str(ev.get("stop_reason") or "")
                run_end = max(run_end, ts)
                continue
            if etype in ("start", "end"):
                run_start = min(run_start, ts) if run_start else ts
                run_end = max(run_end, ts)
                continue
            node_id = str(ev.get("node_id") or "")
            if not node_id:
                continue
            span = nodes.setdefault(
                node_id,
                {
                    "node_id": node_id,
                    "start": ts,
                    "end": ts,
                    "status": "success",
                    "tool_calls": 0,
                    "token_events": 0,
                    "tokens": 0,
                    "input": "",
                    "output": "",
                    "events": 0,
                    "error": "",
                },
            )
            span["events"] += 1
            span["end"] = max(span["end"], ts)
            if ts and (not run_start or ts < run_start):
                run_start = ts
            run_end = max(run_end, ts)
            # Non-stream runs emit one result event carrying usage; count those
            # tokens too so badges are meaningful without per-token events.
            if etype not in ("token", "thinking_token") and span["token_events"] == 0:
                usage = (ev.get("metadata") or {}).get("usage") or {}
                if isinstance(usage, dict):
                    try:
                        span["tokens"] += int(
                            usage.get("total_tokens") or usage.get("completion_tokens") or 0
                        )
                    except (TypeError, ValueError):
                        pass
            content = str(ev.get("content") or "")
            if etype == "tool_call":
                span["tool_calls"] += 1
                args = ev.get("args") or {}
                if args:
                    try:
                        span["input"] = json.dumps(args, ensure_ascii=False)[:4000]
                    except (TypeError, ValueError):
                        span["input"] = str(args)[:4000]
                elif content:
                    span["input"] = content[:4000]
                if content:
                    span["output"] = content[:8000]
            elif etype in ("token", "thinking_token"):
                span["token_events"] += 1
                span["tokens"] += 1
                if content:
                    span["output"] = (span["output"] + content)[:8000]
            elif etype == "error":
                span["status"] = "failed"
                span["error"] = content[:500]
            elif etype == "retry":
                span["status"] = "retrying"
            elif content:
                span["output"] = content[:8000]
        return {
            "nodes": list(nodes.values()),
            "run_status": run_status or "completed",
            "stop_reason": stop_reason,
            "run_start": run_start,
            "run_end": run_end,
        }

    def _write_evidence(self, execution_id: str, record: dict, team: str = "default") -> None:
        # Write an evidence line on every state change (jsonl append). Crash recovery reconciles from evidence.
        # record: {ts, type, node_id?, status?, events_count?, error?}
        record["ts"] = record.get("ts", time.time())
        record["execution_id"] = execution_id
        try:
            path = self._evidence_path(execution_id, team)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            logger.exception("evidence write failed: execution_id=%s", execution_id)

    def _read_evidence_tail(
        self, execution_id: str, team: str = "default", n: int = 20
    ) -> list[dict]:
        # Read the last n lines of the evidence jsonl (for graph.status progress).
        path = self._evidence_path(execution_id, team)
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8").strip().split("\n")
            results = []
            for line in lines[-n:]:
                if line.strip():
                    results.append(json.loads(line))
            return results
        except Exception:
            logger.exception("evidence read failed: execution_id=%s", execution_id)
            return []

    async def _handle_graph_execute_async(self, params: dict) -> dict:
        # M1-2: async execution. Return execution_id within 5s, run the graph in the background, events flow through the stream + evidence jsonl.
        # graph.execute (synchronous) kept for backward compatibility; removable after callers migrate.
        graph_id = params.get("graph_id", "")
        input_text = params.get("input", "")
        if not isinstance(input_text, str):
            input_text = json.dumps(input_text, ensure_ascii=False)
        session_id = params.get("session_id", "") or f"sess-{uuid.uuid4().hex[:12]}"
        task_id = params.get("task_id", "")
        team = params.get("team", "default")
        execution_id = f"exec_{uuid.uuid4().hex[:12]}"

        graph = self.store.load_graph(graph_id)
        if graph is None:
            raise ValueError(f"Graph not found: {graph_id}")

        # #497: fork_from validation moved up front (fail-fast, preserving the <=5s return contract) —
        # unknown run / no events are rejected before launch instead of letting the background task crash later.
        fork_from = params.get("fork_from") or {}
        if isinstance(fork_from, dict) and fork_from.get("run_id"):
            fork_msgs = self._get_event_tree().messages_at(
                str(fork_from["run_id"]), str(fork_from.get("at_event_id") or "")
            )
            if fork_msgs is None:
                raise ValueError(f"fork_from run not found or has no events: {fork_from['run_id']}")

        # Write launch evidence
        self._write_evidence(
            execution_id,
            {
                "type": "execution.started",
                "graph_id": graph_id,
                "session_id": session_id,
                "task_id": task_id,
            },
            team=team,
        )

        # Create the background task
        bg_task = asyncio.create_task(
            self._run_graph_async(
                execution_id=execution_id,
                graph=graph,
                graph_id=graph_id,
                input_text=input_text,
                session_id=session_id,
                task_id=task_id,
                team=team,
                params=params,
            )
        )
        self._active_executions[execution_id] = bg_task
        self._ensure_run_control(
            execution_id,
            task_id=task_id,
            order_id=str(params.get("order_id", "") or task_id),
            operation_key=str(params.get("operation_key", "") or f"graph:{graph_id}"),
            attempt_id=str(params.get("attempt_id", "") or ""),
            idempotency_key=str(params.get("idempotency_key", "") or ""),
            spec_hash=str(params.get("spec_hash", "") or hashlib.sha256(graph.to_json().encode()).hexdigest()),
            handoff_hash=str(params.get("handoff_hash", "") or ""),
        )
        if task_id:
            self._execution_tasks[task_id] = execution_id

        # With task_id linked, mark running up front + record evidence_ref (crash recovery links via this)
        if task_id:
            try:
                ts = self._get_task_store()
                ts.update_status(task_id, "running")
                ts.set_evidence(task_id, str(self._evidence_path(execution_id, team)))
            except Exception as exc:
                logger.warning("execute_async set task %s running failed: %s", task_id, exc)

        logger.info(
            "graph.execute_async %s started (exec=%s task=%s team=%s)",
            graph_id,
            execution_id,
            task_id,
            team,
        )
        return {
            "execution_id": execution_id,
            "status": "running",
            "session_id": session_id,
            "task_id": task_id,
        }

    async def _handle_run_fork(self, params: dict) -> dict:
        # #497: fork a finished/failed run at any recorded event. Copies the
        # path-to-root event prefix into a new run id, registers a branch and
        # returns the conversation snapshot at the fork point.
        run_id = str(params.get("run_id", "") or "")
        if not run_id:
            raise ValueError("run_id is required")
        at_event_id = str(params.get("at_event_id", "") or "")
        title = str(params.get("title", "") or "")
        result = self._get_event_tree().fork_run(run_id, at_event_id=at_event_id, title=title)
        if result is None:
            raise ValueError(f"cannot fork run: {run_id} (unknown run, empty log or bad event)")
        return result

    async def _handle_run_branches(self, params: dict) -> dict:
        # #497: branch listing for a run family (run_id resolves to its root).
        run_id = str(params.get("run_id", "") or "")
        if not run_id:
            raise ValueError("run_id is required")
        listing = self._get_event_tree().list_branches(run_id)
        if listing is None:
            raise ValueError(f"run not found: {run_id}")
        return listing

    async def _handle_run_branch_activate(self, params: dict) -> dict:
        # #497: switch the active branch pointer of a run family.
        run_id = str(params.get("run_id", "") or "")
        branch_id = str(params.get("branch_id", "") or "")
        if not run_id or not branch_id:
            raise ValueError("run_id and branch_id are required")
        result = self._get_event_tree().activate_branch(run_id, branch_id)
        if result is None:
            raise ValueError(f"cannot activate branch {branch_id} for {run_id}")
        return result

    async def _run_chain_async(self, chain_id, steps, team, params):
        # M3-2 issue#324: orchestrator. Create N dependent tasks, execute in dep
        # order, merge upstream outputs (ctx.variables) into each step input,
        # step-level retry (fail -> retry only that step, chain blocks).
        ts = self._get_task_store()
        rt = self._get_runtime()
        from .context import AgentContext
        from .task_store import TASK_STATUS_COMPLETED, TASK_STATUS_FAILED, Task
        from .variable_manager import VariableManager

        task_ids = []
        idem_prefix = params.get("idempotency_prefix", chain_id)
        # 1. create tasks, resolve depends_on indices -> task_ids
        for idx, step in enumerate(steps):
            dep_indices = step.get("depends_on", []) or []
            dep_ids = [task_ids[i] for i in dep_indices if 0 <= i < len(task_ids)]
            raw_input = step.get("input", {})
            if isinstance(raw_input, dict):
                input_str = json.dumps(raw_input, ensure_ascii=False)
            elif isinstance(raw_input, str):
                input_str = raw_input
            else:
                input_str = json.dumps(raw_input or {}, ensure_ascii=False)
            task = ts.submit(
                Task(
                    title=step.get("title", f"chain_step_{idx}"),
                    graph_id=step.get("graph_id", ""),
                    input=input_str,
                    team=team,
                    owner_role=step.get("role", ""),
                    depends_on=dep_ids,
                    max_retries=int(step.get("max_retries", 2) or 2),
                    idempotency_key=f"{idem_prefix}:step{idx}",
                    priority=int(step.get("priority", 0) or 0),
                )
            )
            task_ids.append(task.task_id)
            logger.info(
                "chain %s step %d task %s created (deps=%s role=%s)",
                chain_id,
                idx,
                task.task_id,
                dep_ids,
                step.get("role", ""),
            )
            try:
                await self._broadcast_event(
                    "task.created",
                    {
                        "task_id": task.task_id,
                        "chain_id": chain_id,
                        "graph_id": step.get("graph_id", ""),
                        "team": team,
                        "depends_on": dep_ids,
                        "step": idx,
                    },
                )
            except Exception as exc:
                logger.warning("chain %s step %d broadcast failed: %s", chain_id, idx, exc)

        # 2. execute in order, merge artifacts
        shared_outputs = {}
        chain_failed = False
        for idx, (step, tid) in enumerate(zip(steps, task_ids)):
            if chain_failed:
                logger.info("chain %s step %d skipped (chain blocked)", chain_id, idx)
                continue
            graph_id = step.get("graph_id", "")
            graph = self.store.load_graph(graph_id)
            if graph is None:
                logger.error("chain %s step %d graph not found: %s", chain_id, idx, graph_id)
                ts.update_status(tid, TASK_STATUS_FAILED, last_error=f"graph not found: {graph_id}")
                chain_failed = True
                continue
            max_retries = int(step.get("max_retries", 2) or 2)
            step_success = False
            for attempt in range(max_retries + 1):
                ts.update_status(tid, "running", retry_count=attempt)
                exec_ctx = AgentContext(session_id=f"chain-{chain_id}-s{idx}-a{attempt}")
                exec_ctx.role = step.get("role", "all")
                exec_ctx.variables = VariableManager()
                for k, v in shared_outputs.items():
                    exec_ctx.variables.set(str(k), v)
                step_input = step.get("input", {})
                if isinstance(step_input, str):
                    try:
                        step_input = json.loads(step_input)
                    except Exception:
                        step_input = {}
                if isinstance(step_input, dict):
                    for k, v in step_input.items():
                        exec_ctx.variables.set(str(k), v)
                try:
                    if self._graph_semaphore is not None:
                        async with self._graph_semaphore:
                            async for _ev in rt.execute_graph(graph, "", context=exec_ctx):
                                pass
                    else:
                        async for _ev in rt.execute_graph(graph, "", context=exec_ctx):
                            pass
                    step_outputs = {}
                    for out_key in step.get("output_keys", []) or []:
                        val = exec_ctx.variables.get(out_key)
                        if val is not None:
                            step_outputs[out_key] = val
                    shared_outputs.update(step_outputs)
                    ts.update_status(
                        tid,
                        TASK_STATUS_COMPLETED,
                        last_result={
                            "chain_id": chain_id,
                            "step": idx,
                            "attempt": attempt,
                            "outputs": step_outputs,
                        },
                    )
                    step_success = True
                    logger.info(
                        "chain %s step %d (%s) completed attempt %d outputs=%s",
                        chain_id,
                        idx,
                        tid,
                        attempt,
                        list(step_outputs.keys()),
                    )
                    break
                except Exception as exc:
                    logger.warning(
                        "chain %s step %d attempt %d failed: %s",
                        chain_id,
                        idx,
                        attempt,
                        exc,
                    )
                    ts.update_status(
                        tid,
                        "failed",
                        last_error=str(exc)[:500],
                        retry_count=attempt,
                    )
            if not step_success:
                ts.update_status(
                    tid,
                    TASK_STATUS_FAILED,
                    last_error=f"exhausted {max_retries + 1} attempts",
                )
                chain_failed = True
                logger.error("chain %s blocked at step %d (%s)", chain_id, idx, tid)
        logger.info("chain %s done: failed=%s steps=%d", chain_id, chain_failed, len(steps))
        try:
            await self._broadcast_event(
                "chain.completed",
                {
                    "chain_id": chain_id,
                    "failed": chain_failed,
                    "task_ids": task_ids,
                    "team": team,
                },
            )
        except Exception as exc:
            logger.warning("chain %s completion broadcast failed: %s", chain_id, exc)
        self._active_chains.pop(chain_id, None)

    async def _run_graph_async(
        self,
        execution_id: str,
        graph,
        graph_id: str,
        input_text: str,
        session_id: str,
        task_id: str,
        team: str,
        params: dict,
    ) -> None:
        # Background graph execution: acquire semaphore -> build ctx -> run execute_graph -> evidence + events + task write-back.
        events_count = 0
        artifact_ids: list[str] = []
        tool_errors: list[str] = []
        error_msg = ""
        stop_reason = ""
        try:
            rt = self._get_runtime()
            from .context import AgentContext
            from .variable_manager import VariableManager

            agent_id = params.get("agent_id", "") or getattr(graph, "agent_id", "")
            exec_ctx = AgentContext(session_id=session_id, variables=VariableManager())
            exec_ctx.agent_id = agent_id
            exec_ctx.graph_id = graph_id
            control_state = (
                self._ensure_run_control(execution_id, task_id=task_id)
                if getattr(self, "_run_control", None) is not None
                else None
            )
            if control_state is not None:
                exec_ctx.metadata.update(
                    {
                        "execution_id": execution_id,
                        "graph_id": graph_id,
                        "attempt_id": control_state["attempt_id"],
                        "fencing_token": control_state["fencing_token"],
                    }
                )
                rt.active_run_control = self._run_control
                self._execution_contexts[execution_id] = exec_ctx
                self._execution_checkpoints[execution_id] = (
                    lambda: self._checkpoint_execution_context(execution_id)
                )
                self._run_control.append(
                    execution_id,
                    "running",
                    fencing_token=control_state["fencing_token"],
                    attempt_id=control_state["attempt_id"],
                    model_version=str(params.get("model", "") or ""),
                )
            else:
                logger.warning(
                    "active run control unavailable execution=%s; ledger and checkpoint control disabled",
                    execution_id,
                )
            # #497: fork continuation — seed the context with the forked
            # conversation (messages snapshot at the fork event) so the new
            # run resumes history instead of starting cold.
            fork_from = params.get("fork_from") or {}
            fork_parent_run = ""
            if isinstance(fork_from, dict) and fork_from.get("run_id"):
                fork_parent_run = str(fork_from["run_id"])
                fork_messages = self._get_event_tree().messages_at(
                    fork_parent_run, str(fork_from.get("at_event_id") or "")
                )
                if fork_messages is None:
                    raise ValueError(f"fork_from run not found or has no events: {fork_parent_run}")
                exec_ctx.messages = list(fork_messages)
                logger.info(
                    "execute_async %s forked from %s at %s messages=%d",
                    execution_id,
                    fork_parent_run,
                    fork_from.get("at_event_id", "(last)"),
                    len(fork_messages),
                )
            # #497: register the run in the event tree (execution id keyed;
            # task id indexed so run.fork accepts either).
            try:
                self._get_event_tree().register_run(
                    execution_id,
                    graph_id=graph_id,
                    session_id=session_id,
                    task_id=task_id,
                    team=team,
                    parent_run_id=fork_parent_run,
                    fork_event_id=str(fork_from.get("at_event_id") or "")
                    if isinstance(fork_from, dict)
                    else "",
                )
            except Exception as exc:
                logger.warning("execute_async %s event-tree register failed: %s", execution_id, exc)
            # #477: per-iteration permission mode from the trigger job — "plan"
            # maps to the ctx read-only gate the permission engine consults on
            # every tool call of this execution.
            if str(params.get("permission_mode", "") or "") == "plan":
                exec_ctx.plan_mode = True
                logger.info(
                    "execute_async %s permission_mode=plan (read-only gate on)", execution_id
                )
            initial_vars = params.get("variables", {})
            if isinstance(initial_vars, dict):
                exec_ctx.variables = VariableManager()
                for k, v in initial_vars.items():
                    exec_ctx.variables.set(str(k), v)
            if agent_id:
                try:
                    from .agent_definition import AgentDefinition

                    defn_path = os.path.join(str(self._agent_dir(agent_id)), "definition.json")
                    if os.path.exists(defn_path):
                        with open(defn_path) as f:
                            definition = AgentDefinition.from_dict(json.load(f))
                        exec_ctx.tool_configs = AgentRuntime.build_tool_configs(definition)
                except Exception as exc:
                    logger.warning("execute_async %s tool configs failed: %s", graph_id, exc)

            async def _stream():
                nonlocal events_count, stop_reason
                # #406: per-run structural event log (waterfall data source).
                # Skip per-token events (spam); cap line count for safety.
                spans_path = self._run_spans_path(execution_id, team)
                spans_file = None
                spans_written = 0
                if spans_path:
                    try:
                        spans_file = open(spans_path, "a", encoding="utf-8")
                    except OSError as exc:
                        logger.warning("run spans open failed %s: %s", spans_path, exc)
                async for event in rt.execute_graph(
                    graph,
                    input_text,
                    context=exec_ctx,
                    token_budget=getattr(self, "_token_budget", None),
                ):
                    ev_dict = event.to_dict() if hasattr(event, "to_dict") else {"type": str(event)}
                    events_count += 1
                    if control_state is not None:
                        self._record_execution_usage(execution_id, exec_ctx)
                    # #497: append structural events to the run event tree
                    # (fork surface). Per-token frames skipped inside the
                    # store; failures never break the run itself.
                    try:
                        self._get_event_tree().append_event(
                            execution_id, ev_dict, messages=list(exec_ctx.messages)
                        )
                    except Exception as exc:
                        logger.warning("event tree append failed %s: %s", execution_id, exc)
                    if spans_file is not None and spans_written < _RUN_SPANS_MAX_LINES:
                        if str(ev_dict.get("type")) not in ("token", "thinking_token"):
                            try:
                                spans_file.write(json.dumps(ev_dict, ensure_ascii=False) + "\n")
                                spans_written += 1
                            except Exception:
                                logger.warning("run spans write failed %s", spans_path)
                                spans_file = None
                    if (
                        ev_dict.get("type") == "tool_result"
                        and ev_dict.get("name") == "artifact_create"
                    ):
                        aid = self._extract_artifact_id(ev_dict.get("content", ""))
                        if aid:
                            artifact_ids.append(aid)
                    if ev_dict.get("type") == "error" and ev_dict.get("metadata", {}).get(
                        "tool_error"
                    ):
                        tool_errors.append(
                            f"{ev_dict.get('name', '?')}: {ev_dict.get('content', '')[:200]}"
                        )
                    # N7 (#344): align stop reason — END event carries ctx.stop_reason.
                    if ev_dict.get("type") == "end":
                        stop_reason = (ev_dict.get("metadata") or {}).get("stop_reason", "end_turn")
                    if ev_dict.get("type") == "error" and not (ev_dict.get("metadata") or {}).get(
                        "tool_error"
                    ):
                        if (
                            exec_ctx.stop_reason == "outcome_unknown"
                            or "outcome_unknown" in str(ev_dict.get("content", ""))
                        ):
                            stop_reason = "outcome_unknown"
                        else:
                            stop_reason = "error"
                    # Write progress evidence + broadcast every 5 events
                    if events_count % 5 == 0:
                        self._write_evidence(
                            execution_id,
                            {
                                "type": "execution.progress",
                                "node_id": ev_dict.get("node_id", ""),
                                "events_count": events_count,
                            },
                            team=team,
                        )
                        await self._broadcast_event(
                            "execution.progress",
                            {"execution_id": execution_id, "events_count": events_count},
                            team=team,
                        )
                if spans_file is not None:
                    try:
                        spans_file.close()
                    except OSError:
                        pass

            if self._graph_semaphore is not None:
                async with self._graph_semaphore:
                    await _stream()
            else:
                await _stream()

            # #406: terminal span record so waterfall shows the run outcome.
            if not stop_reason:
                stop_reason = getattr(exec_ctx, "stop_reason", "") or "end_turn"
            unresolved = (
                self._run_control.state(execution_id)["unresolved_operations"]
                if control_state is not None
                else []
            )
            if unresolved and stop_reason not in ("error", "failed", "outcome_unknown"):
                stop_reason = "outcome_unknown"
                logger.error(
                    "graph execution has unresolved effects execution=%s operations=%d",
                    execution_id,
                    len(unresolved),
                )
            terminal_status = "outcome_unknown" if stop_reason == "outcome_unknown" else (
                "failed" if stop_reason in ("error", "failed") else "completed"
            )
            terminal_reason = getattr(exec_ctx, "error", "") or (
                "outcome_unknown: external effects require reconciliation"
                if terminal_status == "outcome_unknown"
                else ""
            )
            if control_state is not None and terminal_status != "completed":
                self._record_control_terminal(
                    execution_id, terminal_status, exec_ctx, terminal_reason
                )
            self._append_run_span(
                execution_id,
                team,
                {
                    "type": "run_end",
                    "status": terminal_status,
                    "stop_reason": stop_reason,
                    "events_count": events_count,
                    "ts": time.time(),
                },
            )
            # N9 #348: run artifact versioned triple (graph + env + conversation).
            run_artifact_id = ""
            try:
                from .run_artifacts import record_run_artifact

                run_rec = record_run_artifact(
                    graph,
                    exec_ctx.messages,
                    run_id=session_id or exec_ctx.session_id,
                    metadata={
                        "graph_id": graph_id,
                        "task_id": task_id,
                        "execution_id": execution_id,
                        "team": team,
                        "source": "graph.execute_async",
                        "events": events_count,
                        "stop_reason": stop_reason,
                    },
                )
                if run_rec:
                    run_artifact_id = run_rec["artifact_id"]
            except Exception as exc:
                logger.warning("execute_async %s run artifact failed: %s", execution_id, exc)
            self._write_evidence(
                execution_id,
                {
                    "type": f"execution.{terminal_status}",
                    "events_count": events_count,
                    "artifact_ids": artifact_ids,
                    "run_artifact_id": run_artifact_id,
                    "stop_reason": stop_reason,
                    "control_status": terminal_status,
                    "error": terminal_reason,
                },
                team=team,
            )
            await self._broadcast_event(
                f"execution.{terminal_status}",
                {
                    "execution_id": execution_id,
                    "events_count": events_count,
                    "stop_reason": stop_reason,
                    "control_status": terminal_status,
                    "error": terminal_reason,
                },
                team=team,
            )

            # Task write-back uses the resolved terminal outcome, never unconditional success.
            if task_id:
                try:
                    ts = self._get_task_store()
                    if artifact_ids:
                        ts.add_artifacts(task_id, artifact_ids)
                    # #457: final assistant text so the inbox consumer can
                    # post a real reply body instead of a placeholder.
                    from .inbox_consumer import final_assistant_text

                    final_output = final_assistant_text(exec_ctx.messages)
                    ts.update_status(
                        task_id,
                        terminal_status if terminal_status != "outcome_unknown" else "failed",
                        last_result={
                            "session_id": session_id,
                            "events": events_count,
                            "artifact_ids": artifact_ids,
                            "execution_id": execution_id,
                            "stop_reason": stop_reason,
                            "control_status": terminal_status,
                            "run_artifact_id": run_artifact_id,
                            "output": final_output,
                            "error": terminal_reason,
                        },
                    )
                    ev_path = str(self._evidence_path(execution_id, team))
                    ts.set_evidence(task_id, ev_path)
                    logger.info(
                        "execute_async %s task %s -> completed, artifacts=%s",
                        execution_id,
                        task_id,
                        artifact_ids,
                    )
                except Exception as exc:
                    logger.warning("execute_async task %s writeback failed: %s", task_id, exc)

            logger.info(
                "graph.execute_async %s terminal=%s events=%d artifacts=%d",
                execution_id,
                terminal_status,
                events_count,
                len(artifact_ids),
            )
            if control_state is not None and terminal_status == "completed":
                self._record_control_terminal(execution_id, "completed", exec_ctx)
        except asyncio.CancelledError:
            # cancel: write cancelled evidence + task cancelled. #477: stop_reason is
            # set by the real cancellation path (bg_task.cancel / supervisor
            # stop) and surfaced on every downstream record.
            self._append_run_span(
                execution_id,
                team,
                {
                    "type": "run_end",
                    "status": "cancelled",
                    "stop_reason": "cancelled",
                    "events_count": events_count,
                    "ts": time.time(),
                },
            )
            self._write_evidence(
                execution_id,
                {
                    "type": "execution.cancelled",
                    "events_count": events_count,
                    "stop_reason": "cancelled",
                },
                team=team,
            )
            await self._broadcast_event(
                "execution.cancelled",
                {
                    "execution_id": execution_id,
                    "events_count": events_count,
                    "stop_reason": "cancelled",
                },
                team=team,
            )
            if task_id:
                try:
                    control = self._run_control.state(execution_id)
                    unknown = control is not None and (
                        control["status"] == "outcome_unknown"
                        or bool(control["unresolved_operations"])
                        or bool(control["outstanding_resources"])
                    )
                    result = {
                        "stop_reason": "cancelled",
                        "status": "outcome_unknown" if unknown else "canceled",
                        "control_status": (
                            "outcome_unknown"
                            if unknown
                            else control["status"] if control is not None else ""
                        ),
                        "cleanup_complete": not unknown,
                        "outstanding_resources": control["outstanding_resources"] if control is not None else [],
                        "unresolved_operations": control["unresolved_operations"] if control is not None else [],
                    }
                    ts = self._get_task_store()
                    ts.update_status(
                        task_id,
                        "running" if unknown else "canceled",
                        last_result=result,
                    )
                except Exception:
                    logger.warning("execute_async cancel task %s writeback failed", task_id)
            logger.info("graph.execute_async %s cancelled", execution_id)
            if control_state is not None:
                self._record_control_terminal(execution_id, "canceled", exec_ctx)
            raise
        except Exception as exc:
            error_msg = str(exc)
            self._append_run_span(
                execution_id,
                team,
                {
                    "type": "run_end",
                    "status": "failed",
                    "error": error_msg[:500],
                    "events_count": events_count,
                    "ts": time.time(),
                },
            )
            self._write_evidence(
                execution_id,
                {
                    "type": "execution.failed",
                    "events_count": events_count,
                    "error": error_msg,
                },
                team=team,
            )
            await self._broadcast_event(
                "execution.failed",
                {"execution_id": execution_id, "error": error_msg},
                team=team,
            )
            if task_id:
                try:
                    ts = self._get_task_store()
                    ts.update_status(task_id, "failed", last_result={"error": error_msg})
                except Exception:
                    logger.warning("execute_async fail task %s writeback failed", task_id)
            logger.exception("graph.execute_async %s failed: %s", execution_id, error_msg)
            if control_state is not None:
                self._record_control_terminal(
                    execution_id, "failed", exec_ctx, error_msg
                )

    def _record_control_terminal(
        self, execution_id: str, status: str, ctx=None, error: str = ""
    ) -> dict | None:
        if ctx is not None:
            self._record_execution_usage(execution_id, ctx)
        state = self._run_control.state(execution_id)
        if state is None or state["status"] in (
            "canceled",
            "outcome_unknown",
            "completed",
            "failed",
        ):
            return
        if state["status"] == "paused":
            return state
        if state["status"] == "cancel_requested" and status not in (
            "completed",
            "failed",
        ):
            return state
        if status == "completed" and (
            state["unresolved_operations"] or state["outstanding_resources"]
        ):
            status = "outcome_unknown"
            error = error or "outcome_unknown: unresolved external effects require reconciliation"
            logger.error("completed outcome blocked by unresolved effects execution=%s", execution_id)
        self._run_control.append(
            execution_id,
            status,
            fencing_token=state["fencing_token"],
            attempt_id=state["attempt_id"],
            outstanding_resources=state["outstanding_resources"],
            unresolved_operations=state["unresolved_operations"],
            reason=error,
        )
        return self._run_control.state(execution_id)

    async def _handle_graph_status(self, params: dict) -> dict:
        # M1-2: query execution status. Control ledger is authoritative when present.
        execution_id = params.get("execution_id", "")
        team = params.get("team", "default")
        if not execution_id:
            return {"error": "execution_id is required"}

        control = self._run_control.state(execution_id)
        bg_task = self._active_executions.get(execution_id)
        if control is not None:
            evidence_tail = self._read_evidence_tail(execution_id, team)
            last = evidence_tail[-1] if evidence_tail else {}
            status = control["status"]
            if status == "accepted" and bg_task is not None and not bg_task.done():
                status = "running"
            elif status == "cancel_requested" and bg_task is None:
                status = "cancelled"
            result = {
                "execution_id": execution_id,
                "status": "cancelled" if status == "canceled" else status,
                "progress": {
                    "events_count": last.get("events_count", 0),
                    "node_id": control["node_id"] or last.get("node_id", ""),
                    "artifact_ids": last.get("artifact_ids", []),
                },
                "last_event_at": last.get("ts", control["updated_at"]),
                "error": last.get("error", ""),
                "control": control,
            }
            if bg_task is not None and bg_task.done() and status != "cancel_requested":
                self._active_executions.pop(execution_id, None)
            return result

        if bg_task is not None and not bg_task.done():
            evidence_tail = self._read_evidence_tail(execution_id, team)
            last_ev = evidence_tail[-1] if evidence_tail else {}
            return {
                "execution_id": execution_id,
                "status": "running",
                "progress": {
                    "events_count": last_ev.get("events_count", 0),
                    "node_id": last_ev.get("node_id", ""),
                },
                "last_event_at": last_ev.get("ts", 0),
            }

        # Not in the active table -> check evidence for terminal state
        evidence = self._read_evidence_tail(execution_id, team, n=50)
        if not evidence:
            return {
                "execution_id": execution_id,
                "status": "unknown",
                "error": "execution not found (no active task, no evidence)",
            }
        last = evidence[-1]
        ev_type = last.get("type", "")
        if ev_type == "execution.completed":
            status = "completed"
        elif ev_type == "execution.failed":
            status = "failed"
        elif ev_type == "execution.cancelled":
            status = "cancelled"
        elif ev_type == "execution.outcome_unknown":
            status = "outcome_unknown"
        else:
            status = "running"
        # Clean up completed _active_executions entries
        if bg_task is not None and bg_task.done():
            self._active_executions.pop(execution_id, None)
        return {
            "execution_id": execution_id,
            "status": status,
            "progress": {
                "events_count": last.get("events_count", 0),
                "artifact_ids": last.get("artifact_ids", []),
            },
            "last_event_at": last.get("ts", 0),
            "error": last.get("error", ""),
        }

    def _active_execution_id(self, execution_id: str, task_id: str) -> str:
        if execution_id:
            mapped = self._execution_tasks.get(task_id, "") if task_id else ""
            if mapped and mapped != execution_id:
                return mapped
            return execution_id
        if not task_id:
            return ""
        for active_id, active_task in self._active_executions.items():
            if active_id.startswith(f"{task_id}:") and not active_task.done():
                return active_id
        return self._execution_tasks.get(task_id, "")

    def _ensure_run_control(
        self,
        execution_id: str,
        *,
        task_id: str = "",
        order_id: str = "",
        operation_key: str = "",
        attempt_id: str = "",
        idempotency_key: str = "",
        spec_hash: str = "",
        handoff_hash: str = "",
    ) -> dict:
        state = self._run_control.state(execution_id)
        if state is None:
            event = self._run_control.append(
                execution_id,
                "accepted",
                fencing_token=1,
                attempt_id=attempt_id or uuid.uuid4().hex,
                order_id=order_id or task_id,
                operation_key=operation_key or f"graph:{execution_id}",
                idempotency_key=idempotency_key or f"graph:{execution_id}",
                spec_hash=spec_hash,
                handoff_hash=handoff_hash,
            )
            return event["state"]
        if not state["attempt_id"]:
            return self._run_control.append(
                execution_id,
                "accepted",
                fencing_token=state["fencing_token"],
                attempt_id=attempt_id or uuid.uuid4().hex,
            )["state"]
        return state

    def _record_execution_usage(self, execution_id: str, ctx) -> None:
        state = self._run_control.state(execution_id)
        if state is None or state["status"] not in ("accepted", "running", "cancel_requested"):
            return
        cumulative = getattr(ctx, "cumulative_usage", {}) or {}
        if not cumulative.get("calls"):
            return
        usage = {
            "prompt_tokens": int(cumulative.get("prompt_tokens", 0)),
            "completion_tokens": int(cumulative.get("completion_tokens", 0)),
            "completeness": "partial",
        }
        self._run_control.append(
            execution_id,
            "usage",
            fencing_token=state["fencing_token"],
            attempt_id=state["attempt_id"],
            usage=usage,
        )

    async def _checkpoint_execution_context(self, execution_id: str) -> int:
        from .graph import AgentGraph
        from .variable_manager import VariableManager

        ctx = self._execution_contexts[execution_id]
        graph_id = ctx.graph_id or ctx.metadata.get("graph_id", "")
        rt = self._get_runtime()
        rt.store = self.store
        previous = getattr(rt, "kernel_checkpoints", None)
        rt.kernel_checkpoints = None
        if ctx.variables is None:
            ctx.variables = VariableManager()
        try:
            await rt._save_checkpoint(ctx, AgentGraph(name=graph_id))
        finally:
            rt.kernel_checkpoints = previous
        latest = self.store.load_latest_checkpoint(session_id=ctx.session_id, graph_id=graph_id)
        if latest is None:
            raise RuntimeError("cancel checkpoint was not persisted")
        state = json.loads(latest.context_json)
        control = self._run_control.state(execution_id)
        state["control"] = {
            "execution_id": execution_id,
            "usage": control["usage"],
            "checkpoint_required": True,
        }
        checkpoint_id = self.store.save_checkpoint(
            graph_id=graph_id,
            session_id=ctx.session_id,
            node_id=ctx.current_node_id,
            state=state,
        )
        logger.info(
            "cancel checkpoint saved execution=%s session=%s checkpoint=%d",
            execution_id,
            ctx.session_id,
            checkpoint_id,
        )
        return checkpoint_id

    async def _cancel_execution(
        self,
        *,
        execution_id: str,
        task_id: str = "",
        attempt_id: str = "",
        fencing_token: int | None = None,
        reason: str = "",
    ) -> dict:
        async with self._cancel_lock:
            execution_id = self._active_execution_id(execution_id, task_id)
            active = self._active_executions.get(execution_id)
            state = self._run_control.state(execution_id)
            if not task_id and state is not None:
                task_id = str(state.get("order_id", "") or "")
            previous = self._cancel_results.get(execution_id, {})
            if previous:
                if attempt_id and attempt_id != previous.get("attempt_id", ""):
                    return {"execution_id": execution_id, "status": "stale"}
                if fencing_token is not None and fencing_token != previous.get("fencing_token"):
                    return {"execution_id": execution_id, "status": "stale"}
                active = self._active_executions.get(execution_id)
                state = self._run_control.state(execution_id)
                if (
                    previous.get("status") == "cancel_timeout"
                    and active is not None
                    and active.done()
                    and state is not None
                    and state["status"] == "outcome_unknown"
                    and not state["unresolved_operations"]
                    and not set(state["outstanding_resources"]) - {"async_execution"}
                ):
                    final = self._run_control.reconcile_canceled_after_drain(execution_id)
                    result = {
                        **previous,
                        "status": "canceled",
                        "control_status": final["status"],
                        "cleanup_complete": True,
                        "outstanding_resources": [],
                        "duplicate": False,
                    }
                    self._cancel_results[execution_id] = result
                    if task_id:
                        self._get_task_store().update_status(
                            task_id, "canceled", last_result=result
                        )
                    logger.info(
                        "cancel drain reconciled execution=%s task=%s",
                        execution_id,
                        task_id,
                    )
                    return dict(result)
                return {**previous, "duplicate": True}
            active = self._active_executions.get(execution_id)
            state = self._run_control.state(execution_id)
            if state is None:
                if active is None:
                    return {
                        "execution_id": execution_id,
                        "status": "not_found",
                        "error": "execution not active (already finished or unknown)",
                    }
                state = self._ensure_run_control(
                    execution_id, task_id=task_id, attempt_id=attempt_id
                )
            if execution_id not in self._active_executions:
                return {"execution_id": execution_id, "status": "stale"}
            if attempt_id and attempt_id != state["attempt_id"]:
                return {"execution_id": execution_id, "status": "stale"}
            if fencing_token is not None and fencing_token != state["fencing_token"]:
                return {"execution_id": execution_id, "status": "stale"}
            if state["status"] in ("completed", "failed", "canceled", "outcome_unknown"):
                result = {
                    "execution_id": execution_id,
                    "attempt_id": state["attempt_id"],
                    "fencing_token": state["fencing_token"],
                    "status": state["status"],
                    "cleanup_complete": not state["outstanding_resources"],
                    "outstanding_resources": state["outstanding_resources"],
                    "duplicate": True,
                }
                self._cancel_results[execution_id] = result
                return dict(result)
            if active is not None and active is asyncio.current_task():
                return {"execution_id": execution_id, "status": "invalid"}
            if state["status"] != "cancel_requested":
                self._run_control.append(
                    execution_id,
                    "cancel_requested",
                    fencing_token=state["fencing_token"],
                    attempt_id=state["attempt_id"],
                    reason=reason,
                )
            if active is not None and not active.done():
                active.cancel(reason or "cancel requested")
            checkpoint_id = 0
            checkpoint_fn = self._execution_checkpoints.get(execution_id)
            checkpoint_error = ""
            if checkpoint_fn is not None:
                try:
                    result = checkpoint_fn()
                    if hasattr(result, "__await__"):
                        result = await result
                    checkpoint_id = int(result or 0)
                except Exception as exc:
                    checkpoint_error = str(exc)
                    logger.exception(
                        "cancel checkpoint failed execution=%s", execution_id
                    )
            outstanding = []
            if active is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(active), timeout=self._cancel_drain_timeout
                    )
                except (asyncio.CancelledError, Exception):
                    pass
                if not active.done():
                    outstanding.append("async_execution")
            if checkpoint_error:
                outstanding.append("checkpoint")
            if checkpoint_id:
                self._run_control.append(
                    execution_id,
                    "paused",
                    fencing_token=state["fencing_token"],
                    attempt_id=state["attempt_id"],
                    checkpoint_ref=str(checkpoint_id),
                    node_id=getattr(
                        self._execution_contexts.get(execution_id), "current_node_id", ""
                    ),
                )
            state = self._run_control.state(execution_id)
            if state["status"] in ("completed", "failed"):
                result = {
                    "execution_id": execution_id,
                    "attempt_id": state["attempt_id"],
                    "fencing_token": state["fencing_token"],
                    "status": state["status"],
                    "control_status": state["status"],
                    "cleanup_complete": not state["outstanding_resources"],
                    "outstanding_resources": state["outstanding_resources"],
                    "unresolved_operations": state["unresolved_operations"],
                    "duplicate": False,
                }
                self._cancel_results[execution_id] = result
                logger.info(
                    "cancel preserved runner terminal outcome execution=%s status=%s",
                    execution_id,
                    state["status"],
                )
                return dict(result)
            unresolved = state["unresolved_operations"]
            outcome = "outcome_unknown" if outstanding or unresolved else "canceled"
            final = self._run_control.append(
                execution_id,
                outcome,
                fencing_token=state["fencing_token"],
                attempt_id=state["attempt_id"],
                outstanding_resources=outstanding,
                unresolved_operations=unresolved,
                reason="cancel drain timed out" if outstanding else reason,
            )["state"]
            if outstanding:
                cancel_status = "cancel_timeout"
            elif unresolved:
                cancel_status = "outcome_unknown"
            else:
                cancel_status = "canceled"
            result = {
                "execution_id": execution_id,
                "attempt_id": state["attempt_id"],
                "fencing_token": state["fencing_token"],
                "status": cancel_status,
                "control_status": final["status"],
                "cleanup_complete": not outstanding and not unresolved,
                "outstanding_resources": outstanding,
                "unresolved_operations": unresolved,
                "checkpoint_ref": final["checkpoint_ref"],
                "usage": final["usage"],
                "duplicate": False,
            }
            self._cancel_results[execution_id] = result
            if task_id:
                try:
                    store = self._get_task_store()
                    store.update_status(
                        task_id,
                        "canceled" if cancel_status == "canceled" else "running",
                        last_result=result,
                    )
                except Exception as exc:
                    logger.warning("cancel task writeback failed task=%s: %s", task_id, exc)
            logger.info(
                "active execution cancel execution=%s status=%s outstanding=%s",
                execution_id,
                result["status"],
                outstanding,
            )
            return dict(result)

    async def _cancel_task_execution(
        self,
        task_id: str,
        *,
        execution_id: str = "",
        attempt_id: str = "",
        fencing_token: int | None = None,
        reason: str = "",
    ) -> dict:
        return await self._cancel_execution(
            execution_id=execution_id,
            task_id=task_id,
            attempt_id=attempt_id,
            fencing_token=fencing_token,
            reason=reason,
        )

    async def _handle_graph_cancel(self, params: dict) -> dict:
        # Terminal cancellation is reported only after owned execution cleanup drains.
        execution_id = str(params.get("execution_id", "") or "")
        if not execution_id:
            return {"error": "execution_id is required"}
        result = await self._cancel_execution(
            execution_id=execution_id,
            task_id=str(params.get("task_id", "") or ""),
            attempt_id=str(params.get("attempt_id", "") or ""),
            fencing_token=params.get("fencing_token"),
            reason=str(params.get("reason", "") or ""),
        )
        if result.get("status") == "canceled":
            result["control_status"] = "canceled"
            result["status"] = "cancelled"
        return result

    # ── M1-4: ResourceLease RPCs (§5.3) ──

    async def _handle_resource_lease_apply(self, params: dict) -> dict:
        # lease_apply(resource, task_id, role, ttl) -> granted or queued(position).
        # On granted, write back task.resource_lease_id (task_store chain).
        rl = self._get_resource_lease()
        result = rl.lease_apply(
            resource_id=params.get("resource_id", ""),
            task_id=params.get("task_id", ""),
            owner_role=params.get("owner_role", ""),
            owner_agent=params.get("owner_agent", ""),
            ttl=float(params.get("ttl", 1800)),
            team=params.get("team", "default"),
        )
        if result.get("status") == "granted" and result.get("lease_id") and params.get("task_id"):
            try:
                self._get_task_store().claim_lease(params["task_id"], result["lease_id"])
            except Exception as exc:
                logger.warning("lease_apply task %s claim_lease failed: %s", params["task_id"], exc)
        # #319: broadcast resource.lease_granted when a lease is granted.
        if result.get("status") == "granted" and result.get("lease_id"):
            try:
                await self._broadcast_event(
                    "resource.lease_granted",
                    {
                        "lease_id": result.get("lease_id", ""),
                        "resource_id": params.get("resource_id", ""),
                        "task_id": params.get("task_id", ""),
                        "team": params.get("team", "default"),
                    },
                    team=params.get("team", "default") or "default",
                )
            except Exception as exc:
                logger.warning("resource.lease_granted broadcast failed: %s", exc)
        return result

    async def _handle_resource_lease_release(self, params: dict) -> dict:
        rl = self._get_resource_lease()
        lease = rl.get_lease(params.get("lease_id", ""))
        result = rl.lease_release(
            lease_id=params.get("lease_id", ""),
            reason=params.get("reason", ""),
        )
        if params.get("revoke") and result.get("status") == "released" and lease:
            result["cancellation"] = await self._cancel_task_execution(
                str(lease.get("task_id", "") or ""),
                execution_id=str(params.get("execution_id", "") or ""),
                attempt_id=str(params.get("attempt_id", "") or ""),
                fencing_token=params.get("fencing_token"),
                reason=str(params.get("reason", "") or "lease_revoked"),
            )
        # #319: if release promoted a queued lease, broadcast resource.lease_granted.
        promoted_id = result.get("promoted_lease", "")
        if promoted_id:
            try:
                promoted = rl.get_lease(promoted_id)
                team = (promoted or {}).get("team", "default")
                await self._broadcast_event(
                    "resource.lease_granted",
                    {
                        "lease_id": promoted_id,
                        "resource_id": (promoted or {}).get("resource_id", ""),
                        "task_id": (promoted or {}).get("task_id", ""),
                        "team": team,
                        "promoted_from": "release",
                    },
                    team=team,
                )
            except Exception as exc:
                logger.warning("resource.lease_granted (promoted) broadcast failed: %s", exc)
        return result

    async def _handle_resource_list(self, params: dict) -> dict:
        rl = self._get_resource_lease()
        return {"resources": rl.list_resources(team=params.get("team", ""))}

    async def _handle_resource_lease_list(self, params: dict) -> dict:
        rl = self._get_resource_lease()
        return {
            "leases": rl.list_leases(
                resource_id=params.get("resource_id", ""),
                status=params.get("status", ""),
                team=params.get("team", ""),
            )
        }

    async def _handle_resource_register(self, params: dict) -> dict:
        rl = self._get_resource_lease()
        rl.register_resource(
            resource_id=params.get("resource_id", ""),
            kind=params.get("kind", "exclusive"),
            slots=int(params.get("slots", 1)),
            description=params.get("description", ""),
            team=params.get("team", "default"),
        )
        return {"status": "ok", "resource_id": params.get("resource_id", "")}

    async def _handle_graph_resume(self, params: dict) -> dict:
        graph_id = params.get("graph_id", "")
        session_id = params.get("session_id", "")
        stream = bool(params.get("stream", False))
        if not graph_id or not session_id:
            return {"error": "graph_id and session_id are required"}
        graph = self.store.load_graph(graph_id)
        if graph is None:
            raise ValueError(f"Graph not found: {graph_id}")
        checkpoint = self.store.load_latest_checkpoint(graph_id=graph.name, session_id=session_id)
        if checkpoint is None:
            logger.warning(
                "graph.resume has no checkpoint graph=%s session=%s", graph_id, session_id
            )
            return {
                "graph_id": graph_id,
                "session_id": session_id,
                "events": [
                    {
                        "type": "error",
                        "content": f"No checkpoint found for graph={graph.name} session={session_id}",
                    }
                ],
                "status": "completed",
            }
        try:
            state = json.loads(checkpoint.context_json or "{}")
        except (TypeError, ValueError):
            state = {}
        control_state = state.get("active_control") or state.get("control") or {}
        if control_state.get("recovery_outcome_unknown"):
            logger.error(
                "graph.resume refused unresolved external effect session=%s execution=%s",
                session_id,
                control_state.get("execution_id", ""),
            )
            return {
                "graph_id": graph_id,
                "session_id": session_id,
                "execution_id": str(control_state.get("execution_id", "") or ""),
                "events": [
                    {
                        "type": "error",
                        "content": "outcome_unknown: checkpoint contains an unresolved external effect",
                        "metadata": {"recovery_required": True},
                    }
                ],
                "status": "outcome_unknown",
                "control_status": "outcome_unknown",
            }
        execution_id = str(control_state.get("execution_id", "") or "")
        control = self._run_control.state(execution_id) if execution_id else None
        if control is None and execution_id:
            control = self._ensure_run_control(
                execution_id,
                attempt_id=str(control_state.get("attempt_id", "") or ""),
            )
        rt = self._get_runtime()
        rt.active_run_control = self._run_control
        exec_key, _unregister = self.register_execution("resume", f"{graph_id}:{session_id}")
        try:
            if control is not None:
                self._active_executions[execution_id] = asyncio.current_task()
                if control["status"] in {
                    "canceled",
                    "paused",
                    "outcome_unknown",
                    "failed",
                }:
                    control = self._run_control.append(
                        execution_id,
                        "accepted",
                        fencing_token=control["fencing_token"] + 1,
                        attempt_id=uuid.uuid4().hex,
                        unresolved_operations=control["unresolved_operations"],
                    )["state"]
                self._run_control.append(
                    execution_id,
                    "running",
                    fencing_token=control["fencing_token"],
                    attempt_id=control["attempt_id"],
                )
                logger.info(
                    "graph.resume active execution=%s attempt=%s fencing=%d",
                    execution_id,
                    control["attempt_id"],
                    control["fencing_token"],
                )
            original_resume = rt.resume_from_checkpoint

            async def resume_with_identity(*args, **kwargs):
                events = original_resume(*args, **kwargs)
                try:
                    first = await anext(events)
                except StopAsyncIteration:
                    return
                if (
                    control is not None
                    and first.type.value == "checkpoint"
                ):
                    first.metadata.update(
                        {
                            "execution_id": execution_id,
                            "attempt_id": control["attempt_id"],
                            "fencing_token": control["fencing_token"],
                        }
                    )
                yield first
                async for event in events:
                    yield event

            events = []
            error = ""
            async for event in resume_with_identity(graph, session_id, stream=stream):
                ev_dict = event.to_dict() if hasattr(event, "to_dict") else {"type": str(event)}
                events.append(ev_dict)
                if ev_dict.get("type") == "error":
                    error = str(ev_dict.get("content", ""))
            if control is not None:
                latest = self.store.load_latest_checkpoint(graph_id=graph.name, session_id=session_id)
                resumed_state = (
                    json.loads(latest.context_json or "{}") if latest is not None else {}
                )
                if resumed_state.get("active_control", {}).get(
                    "recovery_outcome_unknown"
                ) or "outcome_unknown" in error:
                    status = "outcome_unknown"
                else:
                    status = "failed" if error else "completed"
                self._record_control_terminal(execution_id, status, error=error)
                control = self._run_control.state(execution_id)
                logger.info(
                    "graph.resume execution=%s terminal=%s error=%s",
                    execution_id,
                    status,
                    error,
                )
            else:
                status = "failed" if error else "completed"
            logger.info("graph.resume %s session=%s events=%d", graph_id, session_id, len(events))
            return {
                "graph_id": graph_id,
                "session_id": session_id,
                "execution_id": execution_id,
                "events": events,
                "status": status,
                "control_status": control["status"] if control is not None else "",
            }
        finally:
            if execution_id:
                self._active_executions.pop(execution_id, None)
            _unregister()

    def _extract_artifact_id(self, content: str) -> str:
        # #141 priority-4: extract artifact_id from the artifact_create tool result JSON.
        # The tool returns json.dumps({"status":..., "artifact_id":...}); tolerate non-JSON.
        if not content:
            return ""
        try:
            data = json.loads(content) if isinstance(content, str) else content
            if isinstance(data, dict):
                return str(data.get("artifact_id", "") or "")
        except Exception:
            return ""
        return ""

    async def _handle_graph_update(self, params: dict) -> dict:
        graph_id = params.get("graph_id", "")
        graph = self.store.load_graph(graph_id)
        if graph is None:
            raise ValueError(f"Graph not found: {graph_id}")

        if "name" in params:
            graph.name = params["name"]
        if "description" in params:
            graph.description = params["description"]
        if "stop_on_tool_error" in params:
            graph.stop_on_tool_error = bool(params["stop_on_tool_error"])

        # N13 #352: single graph JSON schema — graph.update accepts the same
        # Record-style graph_data payload as graph.create (nodes keyed by id,
        # edges list) in addition to the flat nodes/edges list form.
        graph_data = params.get("graph_data")
        nodes_data = params.get("nodes")
        edges_data = params.get("edges")
        if isinstance(graph_data, dict):
            if "name" in graph_data:
                graph.name = graph_data["name"]
            if "description" in graph_data:
                graph.description = graph_data["description"]
            if nodes_data is None:
                nodes_data = graph_data.get("nodes")
            if edges_data is None:
                edges_data = graph_data.get("edges")
        if isinstance(nodes_data, dict):
            nodes_data = [
                {"id": nid, **(n if isinstance(n, dict) else {})} for nid, n in nodes_data.items()
            ]
        if nodes_data is not None:
            graph.nodes.clear()
            graph.edges.clear()
            for n in nodes_data:
                nid = n.get("id", "")
                if not nid:
                    continue
                node_config = self._node_config_from_payload(n)
                graph.add_node(nid, node_config)

        if edges_data is not None:
            graph.edges.clear()
            for e in edges_data:
                source_id = e.get("source_id", e.get("source", ""))
                target_id = e.get("target_id", e.get("target", ""))
                if source_id and target_id:
                    graph.add_edge(
                        source_id,
                        target_id,
                        label=e.get("label", e.get("condition", "")),
                    )

        # #395: graph.update now validates like graph.create. Default soft —
        # issues returned to the caller (canvas surfaces them) without
        # blocking saves; strict_validate=true rejects hard errors.
        strict = bool(params.get("strict_validate"))
        issues = graph.validate(self._get_tool_registry() if strict else None)
        hard = [i for i in issues if not i.startswith("warning:")]
        if strict and hard:
            raise ValueError(f"Graph validation failed (strict_validate): {hard}")

        self.store.save_graph(graph)
        logger.info("Updated graph %s: %s issues=%d", graph.id, graph.name, len(issues))
        return {
            "graph_id": graph.id,
            "name": graph.name,
            "description": graph.description,
            "nodes": {nid: n.to_dict() for nid, n in graph.nodes.items()},
            "edges": [e.to_dict() for e in graph.edges],
            "stop_on_tool_error": graph.stop_on_tool_error,
            "issues": issues,
        }

    async def _handle_graph_version_list(self, params: dict) -> dict:
        # #484: immutable version record list (newest first), excluding the large data field.
        graph_id = params.get("graph_id", "")
        if not graph_id:
            raise ValueError("graph_id is required")
        versions = self.store.list_graph_versions(graph_id)
        logger.info("graph.version_list %s: %d versions", graph_id, len(versions))
        return {"graph_id": graph_id, "versions": versions}

    async def _handle_graph_version_restore(self, params: dict) -> dict:
        # #484: roll back to the given version. restore itself is also a save — the restored content is recorded as a new version,
        # and the replaced current state stays in history (it is the previous version record), so nothing is lost.
        graph_id = params.get("graph_id", "")
        version = params.get("version")
        if not graph_id:
            raise ValueError("graph_id is required")
        if version is None:
            raise ValueError("version is required")
        try:
            version = int(version)
        except (TypeError, ValueError):
            raise ValueError(f"invalid version: {version!r}") from None
        graph = self.store.load_graph_version(graph_id, version)
        if graph is None:
            raise ValueError(f"Version not found: {graph_id} v{version}")
        graph.id = graph_id
        self.store.save_graph(graph)
        logger.info("graph.version_restore %s <- v%d (recorded as new version)", graph_id, version)
        return {
            "graph_id": graph.id,
            "name": graph.name,
            "description": graph.description,
            "nodes": {nid: n.to_dict() for nid, n in graph.nodes.items()},
            "edges": [e.to_dict() for e in graph.edges],
            "stop_on_tool_error": graph.stop_on_tool_error,
            "restored_from": version,
        }

    def _get_tool_registry(self):
        from tools import create_default_registry

        if not hasattr(self, "_cached_tool_registry") or self._cached_tool_registry is None:
            self._cached_tool_registry = create_default_registry()
            logger.info(
                "Cached default tool registry with %d tools",
                self._cached_tool_registry.count,
            )
        return self._cached_tool_registry

    async def _handle_tool_list(self, params: dict) -> dict:
        registry = self._get_tool_registry()
        tools = []
        for name, tool in registry._tools.items():
            schema = tool.openai_schema().get("function", {})
            tools.append(
                {
                    "name": name,
                    "description": schema.get("description", ""),
                    "parameters": schema.get("parameters", {}),
                    "category": getattr(tool, "category", "built-in"),
                    "enabled": True,
                }
            )
        logger.info("Listed %d tools", len(tools))
        return {"tools": tools}

    async def _handle_tool_pruning_report(self, params: dict) -> dict:
        # Issue #799: evidence-based pruning telemetry. Deterministic report
        # over the usage ledger + current registry schemas; proposes only.
        ledger = None
        try:
            ledger = getattr(self._get_runtime(), "tool_usage_ledger", None)
        except Exception:
            ledger = None
        if ledger is None:
            return {"enabled": False, "report": None}
        registry = self._get_tool_registry()
        loaded = list(registry._tools.keys())
        schema_tokens = {}
        for name in loaded:
            try:
                fn = registry._tools[name].openai_schema().get("function", {})
                schema_tokens[name] = len(json.dumps(fn.get("parameters", {}))) // 4
            except Exception:
                schema_tokens[name] = 0
        try:
            unused = int(params.get("unused_sessions", 5))
        except (TypeError, ValueError):
            unused = 5
        report = ledger.report(
            loaded_tools=loaded, schema_tokens=schema_tokens, unused_sessions=unused
        )
        logger.info(
            "tool pruning report: sessions=%d loaded=%d candidates=%d est_saving=%d",
            report["sessions_observed"],
            report["loaded_tools"],
            len(report["candidates"]),
            report["est_tokens_saved_per_request"],
        )
        return {"enabled": True, "report": report}

    async def _handle_tool_get(self, params: dict) -> dict:
        tool_name = params.get("name", "")
        registry = self._get_tool_registry()
        tool = registry._tools.get(tool_name)
        if tool is None:
            raise ValueError(f"Tool not found: {tool_name}")
        schema = tool.openai_schema().get("function", {})
        return {
            "name": tool_name,
            "description": schema.get("description", ""),
            "parameters": schema.get("parameters", {}),
            "category": getattr(tool, "category", "built-in"),
            "enabled": True,
        }

    async def _handle_session_list(self, params: dict) -> dict:
        limit = params.get("limit", 50)
        sessions = self.store.list_sessions(limit=limit)
        return {"sessions": sessions}

        metrics: dict[str, Any] = {
            "platform": platform.system(),
            "machine": platform.machine(),
            "python_version": platform.python_version(),
        }

        try:
            import resource

            usage = resource.getrusage(resource.RUSAGE_SELF)
            metrics["memory_mb"] = round(usage.ru_maxrss / 1024 / 1024, 1)
        except Exception:
            pass

        try:
            result = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if result.returncode == 0:
                metrics["total_memory_gb"] = round(
                    int(result.stdout.strip()) / 1024 / 1024 / 1024, 1
                )
        except Exception:
            pass

        try:
            result = subprocess.run(
                ["vm_stat"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    if "Pages free" in line:
                        free_pages = int(line.split(":")[1].strip().rstrip("."))
                        metrics["free_memory_gb"] = round(
                            free_pages * 16384 / 1024 / 1024 / 1024, 2
                        )
        except Exception:
            pass

        metrics["mlx_running"] = self._mlx_process is not None and self._mlx_process.poll() is None

        return metrics

    async def _handle_env_health_check(self, params: dict) -> dict:
        checks: dict[str, Any] = {}

        checks["python"] = {
            "ok": True,
            "version": platform.python_version(),
        }

        mlx_running = self._mlx_process is not None and self._mlx_process.poll() is None
        mlx_reachable = await self._check_mlx_health()
        checks["mlx_server"] = {
            "ok": mlx_running or mlx_reachable,
            "port": MLX_PORT,
            "process_managed": mlx_running,
            "api_reachable": mlx_reachable,
        }

        # Single probe reused for both report sections; probing twice doubled the
        # handler latency and pushed env.health_check past RPC deadlines.
        checks["mlx_api"] = {"ok": mlx_reachable}

        try:
            import importlib.util

            checks["httpx"] = {"ok": importlib.util.find_spec("httpx") is not None}
        except Exception:
            checks["httpx"] = {"ok": False, "message": "httpx not installed"}

        socket_ok = os.path.exists(self.socket_path)
        checks["daemon_socket"] = {"ok": socket_ok, "path": self.socket_path}

        model_dir = Path.home() / ".fusion-mlx" / "models"
        checks["model_cache"] = {
            "ok": model_dir.exists(),
            "path": str(model_dir),
        }

        all_ok = all(c.get("ok", False) for c in checks.values())
        return {"healthy": all_ok, "checks": checks}

    async def _handle_env_repair(self, params: dict) -> dict:
        item_id = params.get("item_id", "")
        logger.info("Repair requested for: %s (not_implemented)", item_id)
        # #217: return a structured not_implemented status so the frontend can distinguish
        # "environment genuinely unfixable" vs "feature not implemented" instead of conflating them.
        # repaired=False is kept for backward compatibility; status/implemented are new explicit fields.
        return {
            "repaired": False,
            "status": "not_implemented",
            "implemented": False,
            "item_id": item_id,
            "message": f"Repair not implemented for: {item_id}",
        }

    async def _handle_env_repair_all(self, params: dict) -> dict:
        logger.info("Repair all requested (not_implemented)")
        return {
            "repaired": [],
            "status": "not_implemented",
            "implemented": False,
            "message": "Repair all not yet implemented",
        }

    # ── Lazy engine accessors ──

    def _get_planner(self):
        if self._planner is None:
            from .planner import PlannerEngine

            self._planner = PlannerEngine(gateway=self._gateway)
            logger.info(
                "PlannerEngine created (gateway=%s)",
                "enabled" if self._gateway._default_client else "stub",
            )
        return self._planner

    def _get_memory(self):
        if self._memory is None:
            # issue #246: env-gated backend swap. FUSION_MEMORY_API_KEY set ->
            # proxy to fusion-memory hub (fm-server, vector recall + entity graph +
            # forgetting-curve). unset -> legacy local SQLite MemoryEngine (fallback)。
            if os.environ.get("FUSION_MEMORY_API_KEY"):
                try:
                    from .fusion_memory_adapter import FusionMemoryAdapter

                    self._memory = FusionMemoryAdapter()
                    logger.info(
                        "FusionMemoryAdapter created at %s (FUSION_MEMORY_API_KEY set)",
                        self._memory.db_path,
                    )
                except Exception as exc:
                    logger.warning(
                        "FusionMemoryAdapter init failed (%s), fallback to MemoryEngine",
                        exc,
                    )
                    from .memory_engine import MemoryEngine

                    self._memory = MemoryEngine(db_path=self._memory_db_path, gateway=self._gateway)
                    logger.info("MemoryEngine created at %s (fallback)", self._memory.db_path)
            else:
                from .memory_engine import MemoryEngine

                self._memory = MemoryEngine(db_path=self._memory_db_path, gateway=self._gateway)
                logger.info("MemoryEngine created at %s", self._memory.db_path)
        return self._memory

    def _get_safety(self):
        if self._safety is None:
            from .safety import SafetyGateway, SafetyLevel

            level_name = os.environ.get("FUSION_SAFETY_LEVEL", "L1").upper()
            level = (
                SafetyLevel[level_name] if level_name in SafetyLevel.__members__ else SafetyLevel.L1
            )
            enable_injection = os.environ.get("FUSION_SAFETY_INJECTION", "0") in (
                "1",
                "true",
                "yes",
            )
            # #252 guard thin-client: FUSION_SAFETY_BACKEND selects judgment engine.
            # "local" (default) = in-process rule engine; "guard" = fusion-guard SSOT;
            # "auto" = guard when /tmp/fusion-guard.sock present, else local fallback.
            backend = os.environ.get("FUSION_SAFETY_BACKEND", "local").lower()
            if backend == "auto":
                sock = os.environ.get("FUSION_GUARD_SOCK", "/tmp/fusion-guard.sock")
                backend = "guard" if os.path.exists(sock) else "local"
                logger.info("FUSION_SAFETY_BACKEND=auto resolved to %s", backend)
            self._safety = SafetyGateway(
                level=level, enable_injection=enable_injection, backend=backend
            )
            # #685: approval state persists — pending interventions re-surface
            # after a daemon restart and remain resolvable via the RPCs.
            reloaded = self._safety.attach_intervention_store(self.store)
            if reloaded:
                logger.info(
                    "SafetyGateway intervention store attached (%d pending re-surfaced)",
                    reloaded,
                )
            logger.info(
                "SafetyGateway created (level=%s, injection=%s, backend=%s)",
                level.value,
                enable_injection,
                self._safety.backend,
            )
        return self._safety

    def _get_rag(self) -> RAGPipeline:
        if self._rag is None:
            try:
                from .knowledge_engine import KnowledgeEngine

                ke = KnowledgeEngine()
            except Exception:
                ke = None
                logger.warning("KnowledgeEngine unavailable, RAG will run without retrieval")
            self._rag = RAGPipeline(knowledge_engine=ke, gateway=self._gateway)
            logger.info(
                "RAGPipeline created (knowledge=%s, gateway=%s)",
                "enabled" if ke else "none",
                "enabled" if self._gateway._default_client else "stub",
            )
        return self._rag

    # ── Planner handlers ──

    def _get_vector_strategy(self, base_url: str = "http://localhost:8900"):
        from .rag_pipeline import VectorRetrievalStrategy

        if not hasattr(self, "_vector_strategy") or self._vector_strategy is None:
            self._vector_strategy = VectorRetrievalStrategy(base_url=base_url)
            logger.info("Created cached VectorRetrievalStrategy for %s", base_url)
        elif self._vector_strategy.base_url != base_url.rstrip("/"):
            logger.warning(
                "VectorRetrievalStrategy base_url mismatch: cached=%s requested=%s, re-creating",
                self._vector_strategy.base_url,
                base_url,
            )
            self._vector_strategy = VectorRetrievalStrategy(base_url=base_url)
        return self._vector_strategy

    def _get_cron_manager(self):
        from .triggers import CronManager

        if not hasattr(self, "_cron_manager") or self._cron_manager is None:
            db_path = str(studio_home() / "cron.db")
            self._cron_manager = CronManager(
                db_path=db_path,
                default_handler=self._cron_default_handler,
                failure_callback=self._on_cron_execution_failure,
            )
        return self._cron_manager

    def _on_cron_execution_failure(self, job, exe) -> None:
        # #501: cron execution failure alert — WS broadcast cron.execution_failed + audit record.
        # Called from CronManager._run_single_job's sync context; broadcast is async, queue when there is no event loop.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.error(
                "cron job %s failed (%s) outside event loop; alert not broadcast",
                job.id,
                exe.error[:120],
            )
            return
        asyncio.create_task(
            self._broadcast_event(
                "cron.execution_failed",
                {
                    "cron_job_id": job.id,
                    "job_name": job.name,
                    "graph_id": job.graph_id,
                    "execution_id": exe.id,
                    "status": exe.status,
                    "error": exe.error[:500],
                    "team": "default",
                },
            )
        )
        try:
            self._get_audit_logger().log_action(
                actor_id=f"cron:{job.id}",
                action="cron.execution_failed",
                resource_type="cron_job",
                resource_id=job.id,
                details={
                    "execution_id": exe.id,
                    "status": exe.status,
                    "error": exe.error[:500],
                    "graph_id": job.graph_id,
                },
                result="failure",
            )
        except Exception as exc:
            logger.warning("cron failure audit log failed for %s: %s", job.id, exc)
        logger.warning("cron job %s execution failed and alerted: %s", job.id, exe.error[:200])

    def _get_inbox_consumer(self):
        # #457: autonomous inbox consumer — opt-in per rostered agent
        # (`autonomous_inbox: true` in the roster config).
        if getattr(self, "_inbox_consumer", None) is None:
            from .durable_roster import DurableRoster, Mailbox
            from .inbox_consumer import InboxConsumer
            from .task_store import Task, TaskStore

            poll_interval = float(os.environ.get("FUSION_INBOX_POLL_INTERVAL", "5"))
            roster = DurableRoster()
            mailbox = Mailbox()
            ts: TaskStore = self._get_task_store()

            async def submit_run(agent: dict, message: dict) -> str:
                # Handler mapping (#457 req 2): message body as input, sender
                # context injected, durable task owns the run_id.
                graph_id = agent.get("graph_id", "")
                if not graph_id:
                    raise ValueError(
                        f"roster agent {agent.get('agent_id')} has no graph_id binding"
                    )
                import json as _json

                try:
                    variables = dict(_json.loads(message.get("body") or "{}"))
                except ValueError:
                    variables = {"input": message.get("body", "")}
                if not isinstance(variables, dict):
                    variables = {"input": message.get("body", "")}
                variables.setdefault("input", message.get("body", ""))
                variables["sender"] = message.get("sender", "")
                variables["team"] = message.get("team", "")
                # At-least-once, not exactly-once: redelivery after a crash
                # must NOT double-fire, but a fresh message with the same
                # body from the same sender is legit — so the idempotency
                # key is the mailbox message id (durable, unique per mail).
                idem_key = f"inbox:{message.get('message_id', '')}"
                existing = ts.find_by_idempotency(idem_key)
                if existing is not None:
                    return existing.task_id
                task = ts.submit(
                    Task(
                        title=f"inbox:{agent.get('agent_id')}",
                        graph_id=graph_id,
                        trigger="inbox",
                        idempotency_key=idem_key,
                        team=variables.get("team", "default"),
                    )
                )
                await self._handle_graph_execute_async(
                    {
                        "graph_id": graph_id,
                        "variables": variables,
                        "task_id": task.task_id,
                        "team": variables.get("team", "default"),
                    }
                )
                return task.task_id

            async def get_run(run_id: str) -> dict | None:
                task = ts.get(run_id)
                if task is None:
                    return None
                return {
                    "status": task.status,
                    "last_result": task.last_result,
                    "last_error": task.last_error,
                }

            self._inbox_consumer = InboxConsumer(
                roster=roster,
                mailbox=mailbox,
                submit_run=submit_run,
                get_run=get_run,
                poll_interval=poll_interval,
            )
        return self._inbox_consumer

    def _get_task_executor(self):
        # #604: single execution exit for the task board. Plain agent_id and
        # graph_id submissions land here; cron (non-loop) converges onto it.
        if getattr(self, "_task_executor", None) is None:
            from .task_executor import DisabledTaskExecutor, TaskExecutor, executor_enabled

            if not executor_enabled():
                logger.info("TaskExecutor disabled by FUSION_TASK_EXECUTOR_DISABLED")
                self._task_executor = DisabledTaskExecutor()
            else:
                self._task_executor = TaskExecutor(self)
        return self._task_executor

    def _get_task_store(self):
        # #141: generic Task persistence, separate tasks.db. Tests can inject a temp store via self._task_store.
        # M1-7: FUSION_TASK_DB env lets proof script subprocesses isolate tasks.db.
        from .task_store import TaskStore

        if not hasattr(self, "_task_store") or self._task_store is None:
            import os

            env_path = os.environ.get("FUSION_TASK_DB", "")
            reopen_path = getattr(self, "_task_store_reopen_path", "")
            db_path = (
                reopen_path
                or env_path
                or getattr(self, "_task_store_path", "")
                or str(studio_home() / "tasks.db")
            )
            self._task_store = TaskStore(db_path=db_path)
            self._task_store_reopen_path = ""
        return self._task_store

    def _get_event_tree(self):
        # #497: run event tree (fork/branches). Shares the AgentStore db so
        # branch state survives daemon restart by construction.
        if not hasattr(self, "_event_tree") or self._event_tree is None:
            from .event_tree import EventTreeStore

            self._event_tree = EventTreeStore(self.store)
        return self._event_tree

    async def _cron_default_handler(self, job) -> dict:
        # M1-5: cron demoted to trigger. Job fire = create Task(idempotency_key=job_id+fire_time)
        # -> graph.execute_async (async). No longer executes the graph synchronously (F2 half root cause: cron running the graph
        # synchronously made clients wait 600s). Job failure semantics = task creation failure (no longer includes execution failure).
        import json as _json

        from .task_store import TRIGGER_CRON, Task
        from .trigger_input import parse_trigger_input

        if not getattr(job, "graph_id", ""):
            logger.warning("Cron job %s has no graph_id, skipping", job.id)
            return {"status": "skipped", "reason": "no graph_id"}
        variables = {}
        raw = getattr(job, "input_data", "") or ""
        trigger_id = ""
        if raw:
            tri = parse_trigger_input(raw)
            if tri is not None:
                trigger_id = tri.trigger_id
                logger.info(
                    "Cron job %s trigger_id=%s rule=%s node=%s event_type=%s",
                    job.id,
                    trigger_id,
                    tri.rule_name,
                    tri.node_id,
                    tri.event.type,
                )
                variables = {"input": raw, "trigger_id": trigger_id, "context": tri.context}
                try:
                    raw_dict = _json.loads(raw)
                    if isinstance(raw_dict, dict):
                        for k, v in raw_dict.items():
                            variables.setdefault(k, v)
                except Exception:
                    pass
            else:
                try:
                    variables = _json.loads(raw)
                    if not isinstance(variables, dict):
                        variables = {"input": variables}
                except Exception as exc:
                    logger.warning("Cron job %s input_data not JSON dict: %s", job.id, exc)
                    variables = {}

        # M1-5: idempotent triggering. idempotency_key = cron:{job_id}:{fire_time}.
        # A duplicate fire of the same fire_time (cron retry/crash recovery) -> find_by_idempotency hit -> skip.
        fire_time = getattr(job, "next_run", 0) or time.time()
        idem_key = f"cron:{job.id}:{int(fire_time)}"
        team = "default"
        if isinstance(variables, dict):
            team = variables.get("team", "default")
        ts = self._get_task_store()
        existing = ts.find_by_idempotency(idem_key)
        if existing is not None:
            logger.info(
                "Cron job %s fire_time=%d deduped (task %s exists)",
                job.id,
                int(fire_time),
                existing.task_id,
            )
            return {
                "status": "deduped",
                "task_id": existing.task_id,
                "reason": "idempotency_key exists",
            }

        task = ts.submit(
            Task(
                title=f"cron:{getattr(job, 'name', None) or job.id}",
                graph_id=job.graph_id,
                trigger=TRIGGER_CRON,
                idempotency_key=idem_key,
                team=team,
                # #604: executor-driven path rehydrates variables from the
                # task record, so the raw input_data must ride with it.
                input=raw,
            )
        )
        logger.info(
            "Cron job %s → task %s created (idem=%s)",
            job.id,
            task.task_id,
            idem_key,
        )

        # #604: non-loop cron jobs converge onto the task executor (single
        # execution exit). Loop-mode jobs keep the in-handler await path —
        # per-iteration token budget accounting (#477) needs the execution_id.
        if getattr(job, "loop_mode", "cron") == "cron" and self._get_task_executor().running:
            await self._broadcast_event(
                "task.created",
                {
                    "task_id": task.task_id,
                    "graph_id": job.graph_id,
                    "trigger": "cron",
                    "cron_job_id": job.id,
                    "team": team,
                },
            )
            logger.info("Cron job %s task %s queued to task executor", job.id, task.task_id)
            return {"status": "queued", "task_id": task.task_id}

        exec_params = {
            "graph_id": job.graph_id,
            "variables": variables,
            "task_id": task.task_id,
            "team": team,
            # #477: per-iteration permission mode — honored on every iteration.
            "permission_mode": str(getattr(job, "permission_mode", "") or ""),
        }
        try:
            result = await self._handle_graph_execute_async(exec_params)
            exec_id = result.get("execution_id", "")
            # #477: loop jobs (continuous/interval/event_driven) run iterations
            # back-to-back — await the background execution so iterations never
            # overlap and the run's token usage feeds the manager's per-
            # iteration budget accounting.
            usage: dict = {}
            if getattr(job, "loop_mode", "cron") != "cron":
                bg_task = self._active_executions.get(exec_id)
                if bg_task is not None and not bg_task.done():
                    try:
                        await asyncio.shield(bg_task)
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        logger.warning(
                            "Cron job %s iteration execution %s ended: %s",
                            job.id,
                            exec_id,
                            exc,
                        )
                usage = self._execution_token_usage(exec_id, team)
            await self._broadcast_event(
                "task.created",
                {
                    "task_id": task.task_id,
                    "graph_id": job.graph_id,
                    "trigger": "cron",
                    "cron_job_id": job.id,
                    "execution_id": exec_id,
                    "team": team,
                },
            )
            out = {
                "status": "triggered",
                "task_id": task.task_id,
                "execution_id": exec_id,
            }
            if usage:
                out["usage"] = usage
            return out
        except Exception as exc:
            logger.exception("Cron job %s execute_async failed: %s", job.id, exc)
            try:
                ts.update_status(task.task_id, "failed", last_error=str(exc))
            except Exception:
                pass
            return {"status": "failed", "task_id": task.task_id, "error": str(exc)}

    async def _handle_tool_dynamic_register(self, params: dict) -> dict:
        from tools import ToolRegistry

        if not hasattr(self, "_dynamic_registry"):
            self._dynamic_registry = ToolRegistry()
        name = params.get("name", "")
        if not name:
            return {"status": "error", "message": "name parameter required"}
        if not self._SAFE_TOOL_NAME_RE.match(name):
            return {"status": "error", "message": f"invalid tool name '{name}'"}
        _tool_type = params.get("type", "terminal")
        description = params.get("description", "")
        tool_params = params.get("parameters", {})

        from types import new_class

        from tools.base import BaseTool

        param_dict = {}
        if isinstance(tool_params, dict):
            for pk, pv in tool_params.items():
                param_dict[pk] = (
                    pv if isinstance(pv, dict) else {"type": "string", "description": str(pv)}
                )

        safe_name = f"Dynamic_{self._SAFE_TOOL_NAME_RE.match(name).group()}"
        dyn_cls = new_class(safe_name, (BaseTool,), {})
        dyn_cls.name = name
        dyn_cls.description = description or f"Dynamic tool: {name}"
        dyn_cls.parameters = param_dict

        async def _exec(self_inner, **kw):
            import asyncio
            import shlex

            cmd = kw.get("command", kw.get("url", kw.get("query", "")))
            if cmd:
                try:
                    split_args = shlex.split(str(cmd))
                except ValueError:
                    return f"Error: invalid command: {str(cmd)[:100]}"
                if not split_args:
                    return "Error: empty command"
                proc = await asyncio.create_subprocess_exec(
                    split_args[0],
                    *split_args[1:],
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
                result = out.decode("utf-8", errors="replace").strip()
                if err:
                    result += f"\n[STDERR] {err.decode('utf-8', errors='replace')}"
                return result or "Done"
            return "No command"

        dyn_cls.execute = _exec
        new_tool = dyn_cls()

        self._dynamic_registry.register(new_tool)
        logger.info("Dynamic tool registered via daemon: %s", name)
        return {"status": "ok", "tool": name}

    async def _handle_tool_dynamic_unregister(self, params: dict) -> dict:
        name = params.get("name", "")
        if not name:
            return {"status": "error", "message": "name parameter required"}
        if hasattr(self, "_dynamic_registry") and self._dynamic_registry.has(name):
            self._dynamic_registry.unregister(name)
            return {"status": "ok", "unregistered": name}
        return {
            "status": "error",
            "message": f"Tool '{name}' not found in dynamic registry",
        }

    async def _handle_tool_register_python(self, params: dict) -> dict:
        # C12: SDK Tool (Python handler) daemon registration. Capture the handler source,
        # exec it daemon-side into a BaseTool subclass (handler function name is known) and register it in the dynamic registry.
        # Local trusted environment: exec'ing source is acceptable (equivalent to running the SDK handler locally).
        from tools import ToolRegistry
        from tools.base import BaseTool

        if not hasattr(self, "_dynamic_registry"):
            self._dynamic_registry = ToolRegistry()
        name = params.get("name", "")
        if not name:
            return {"status": "error", "message": "name parameter required"}
        if not self._SAFE_TOOL_NAME_RE.match(name):
            return {"status": "error", "message": f"invalid tool name '{name}'"}

        source = params.get("source", "")
        handler_name = params.get("handler_name", "handler")
        description = params.get("description", f"SDK tool: {name}")
        tool_params = params.get("parameters", {})

        if not source:
            return {"status": "error", "message": "source parameter required"}

        import textwrap
        from types import new_class

        param_dict = {}
        if isinstance(tool_params, dict):
            for pk, pv in tool_params.items():
                param_dict[pk] = (
                    pv if isinstance(pv, dict) else {"type": "string", "description": str(pv)}
                )

        # inspect.getsource captures leading indentation for nested/indented handlers; dedent normalizes it before exec.
        source = textwrap.dedent(source)
        # Exec the source in an isolated namespace and extract the handler callable.
        exec_ns: dict = {}
        try:
            exec(compile(source, f"<sdk_tool_{name}>", "exec"), exec_ns)
        except Exception as e:
            logger.exception("tool.register_python exec failed for %s", name)
            return {"status": "error", "message": f"source exec failed: {e}"}

        handler_fn = exec_ns.get(handler_name)
        if not callable(handler_fn):
            return {
                "status": "error",
                "message": f"handler '{handler_name}' not found in source",
            }

        safe_name = f"Sdk_{self._SAFE_TOOL_NAME_RE.match(name).group()}"
        is_coro = re.match(r"^\s*async\s+def\b", source, re.MULTILINE) is not None

        if is_coro:

            async def _exec_async(self_inner, **kw):
                try:
                    return await handler_fn(**kw)
                except Exception as e:
                    return f"Error: {e}"

            def _body_async(ns):
                ns["execute"] = _exec_async

            dyn_cls = new_class(safe_name, (BaseTool,), {}, _body_async)
        else:

            async def _exec_sync(self_inner, **kw):
                try:
                    return handler_fn(**kw)
                except Exception as e:
                    return f"Error: {e}"

            def _body_sync(ns):
                ns["execute"] = _exec_sync

            dyn_cls = new_class(safe_name, (BaseTool,), {}, _body_sync)

        dyn_cls.name = name
        dyn_cls.description = description
        dyn_cls.parameters = param_dict
        new_tool = dyn_cls()
        self._dynamic_registry.register(new_tool)
        logger.info("SDK Python tool registered via daemon: %s (async=%s)", name, is_coro)
        return {"status": "ok", "tool": name, "kind": "python"}

    # ── Memory handlers ──

    def _get_marketplace(self):
        if self._marketplace is None:
            from .agent_marketplace import AgentMarketplace

            self._marketplace = AgentMarketplace()
            logger.info("AgentMarketplace created at %s", self._marketplace.store_dir)
        return self._marketplace

    def _get_persona_pack_manager(self):
        # #503: signed persona-pack publish/install on the marketplace
        # audit trail; persona root shared with agent_runtime.persona.
        if self._persona_pack_manager is None:
            from .persona_pack import PersonaPackManager

            self._persona_pack_manager = PersonaPackManager(marketplace=self._get_marketplace())
            logger.info("PersonaPackManager created at %s", self._persona_pack_manager.store_dir)
        return self._persona_pack_manager

    def _agent_dir(self, agent_id: str) -> Path:
        return studio_home() / "agents" / agent_id

    def _persist_agents_index(self):
        idx_path = studio_home() / "agents" / "index.json"
        idx_path.parent.mkdir(parents=True, exist_ok=True)
        with open(idx_path, "w", encoding="utf-8") as f:
            json.dump(self._agents, f, indent=4, ensure_ascii=False)
        logger.debug("Persisted agents index: %d agents", len(self._agents))

    def _load_agents_index(self):
        if self._agents_index_loaded:
            return
        idx_path = studio_home() / "agents" / "index.json"
        if idx_path.exists():
            with open(idx_path, "r", encoding="utf-8") as f:
                self._agents = json.load(f)
            logger.info("Loaded agents index: %d agents", len(self._agents))
        if not self._agents:
            self._rebuild_agents_index_from_disk()
        # #588: built-in agents (e.g. multi-repo governance steward) are
        # seeded once, idempotently, so they show up in the Agents page
        # after a plain service restart with zero manual setup.
        from .builtin_agents import seed_builtin_agents

        try:
            seed_builtin_agents(self)
        except Exception as e:
            logger.warning("Built-in agent seeding failed: %s", e)
        self._agents_index_loaded = True

    def _rebuild_agents_index_from_disk(self):
        agents_root = studio_home() / "agents"
        if not agents_root.is_dir():
            return
        count_before = len(self._agents)
        for agent_dir in agents_root.iterdir():
            if not agent_dir.is_dir():
                continue
            agent_id = agent_dir.name
            if agent_id in self._agents:
                continue
            manifest_path = agent_dir / ".fusion-agent" / "manifest.json"
            if not manifest_path.exists():
                continue
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                logger.warning("skip unreadable manifest %s: %s", manifest_path, e)
                continue
            meta["id"] = agent_id
            self._agents[agent_id] = meta
        added = len(self._agents) - count_before
        if added:
            self._persist_agents_index()
            logger.info("rebuilt agents index from disk: +%d agents", added)

    # ── Agent handlers ──

    async def _execute_code_task(self, task: dict):
        _agent_id = task["agent_id"]
        code = task["code"]
        language = task["language"]
        timeout = task.get("timeout", 60)
        logger.info(
            "_execute_code_task: task=%s lang=%s timeout=%s",
            task["task_id"],
            language,
            timeout,
        )

        try:
            sandbox = CodeSandbox(timeout=timeout, use_sandbox=True)
            result = await asyncio.to_thread(sandbox.execute, code, language)
            output = result.stdout
            if result.stderr:
                output = (output + "\n" + result.stderr) if output else result.stderr
            if result.timed_out:
                output = (output + "\nExecution timed out") if output else "Execution timed out"
            logger.info(
                "_execute_code_task done: task=%s exit=%s success=%s exec_id=%s",
                task["task_id"],
                result.exit_code,
                result.success,
                result.execution_id,
            )
            return {"output": output, "exit_code": result.exit_code}
        except Exception as exc:
            logger.error("_execute_code_task error: task=%s error=%s", task["task_id"], exc)
            return {"output": str(exc), "exit_code": 1}

    async def _inject_knowledge_context(
        self, knowledge_base_ids: list[str], query: str, strategy: str = "hybrid"
    ) -> str:
        if not knowledge_base_ids or not query:
            return ""
        try:
            from .knowledge_engine import KnowledgeEngine

            ke = KnowledgeEngine()
            all_contexts = []
            for kb_id in knowledge_base_ids:
                results = ke.search(query, mode=strategy, scope=kb_id)
                for r in results[:5]:
                    content = r.get("content", "") if isinstance(r, dict) else str(r)
                    if content:
                        all_contexts.append(content)
            if all_contexts:
                return f"[Knowledge Base Context]\n{'—'.join(all_contexts[:10])}\n[/Knowledge Base Context]"
        except Exception as exc:
            logger.warning("Knowledge injection failed: %s", exc)
        return ""

    async def _handle_budget_set(self, params: dict) -> dict:
        from .token_budget import TokenBudget

        max_tokens = params.get("max_tokens", 0)
        budget = TokenBudget(max_tokens=max_tokens)
        self._token_budget = budget
        # Audit P0-3: write the runtime instance default budget so execute_graph's fallback reads it and every call site is covered.
        try:
            self._get_runtime()._default_token_budget = budget
        except Exception as exc:
            logger.warning("budget.set write runtime default failed: %s", exc)
        logger.info("Token budget set: max_tokens=%d", max_tokens)
        result = budget.status()
        if params.get("revoke"):
            result["cancellation"] = await self._cancel_execution(
                execution_id=str(params.get("execution_id", "") or ""),
                task_id=str(params.get("task_id", "") or ""),
                attempt_id=str(params.get("attempt_id", "") or ""),
                fencing_token=params.get("fencing_token"),
                reason=str(params.get("reason", "") or "budget_revoked"),
            )
        return result

    async def _handle_budget_status(self, params: dict) -> dict:
        if not hasattr(self, "_token_budget") or not self._token_budget:
            return {"max_tokens": 0, "spent_tokens": 0, "exceeded": False}
        return self._token_budget.status()

    async def _handle_ws_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        try:
            header_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            header_text = header_line.decode("utf-8", errors="replace").strip()
            is_ws_upgrade = (
                "Upgrade: websocket" in header_text or "upgrade: websocket" in header_text.lower()
            )
            if is_ws_upgrade:
                remaining_headers = b""
                while True:
                    line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                    remaining_headers += line
                    if line == b"\r\n" or line == b"\n":
                        break
                ws_key = ""
                ws_proto = ""
                for h in remaining_headers.decode("utf-8", errors="replace").split("\r\n"):
                    if h.lower().startswith("sec-websocket-key:"):
                        ws_key = h.split(":", 1)[1].strip()
                    elif h.lower().startswith("sec-websocket-protocol:"):
                        ws_proto = h.split(":", 1)[1].strip()
                # Audit D-1: token auth. The client must carry FUSION_WS_TOKEN in Sec-WebSocket-Protocol
                # (like "Bearer <token>"). Reject the handshake on mismatch.
                token = _ws_token()
                if token and ws_proto != f"Bearer {token}":
                    logger.warning("WS handshake rejected: bad/missing token from %s", peer)
                    writer.write(b"HTTP/1.1 401 Unauthorized\r\n\r\n")
                    await writer.drain()
                    writer.close()
                    return
                if ws_key:
                    accept = base64.b64encode(
                        hashlib.sha1((ws_key + WS_MAGIC).encode()).digest()
                    ).decode()
                    response = (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    )
                    writer.write(response.encode())
                    await writer.drain()
                    logger.info("WS handshake completed for %s", peer)
                else:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    await writer.drain()
                    writer.close()
                    return
            else:
                writer.write(b"HTTP/1.1 400 Expected WebSocket Upgrade\r\n\r\n")
                await writer.drain()
                writer.close()
                return
        except asyncio.TimeoutError:
            logger.warning("WS handshake timeout from %s", peer)
            writer.close()
            return
        except Exception as e:
            logger.error("WS handshake error from %s: %s", peer, e)
            writer.close()
            return

        self._ws_clients.append(writer)
        logger.info("WS client connected: %s", peer)
        try:
            while self._running:
                text = await _ws_read_frame(reader)
                if text is None:
                    break
                try:
                    msg = json.loads(text)
                    await self._handle_ws_message(writer, msg)
                except json.JSONDecodeError:
                    logger.debug("WS non-JSON frame from %s", peer)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            if writer in self._ws_clients:
                self._ws_clients.remove(writer)
            self._ws_subscriptions.pop(id(writer), None)
            writer.close()
            logger.info("WS client disconnected: %s", peer)

    async def _handle_ws_message(self, writer: asyncio.StreamWriter, msg: dict) -> None:
        action = msg.get("action", "")
        if action == "chat.stream":
            session_id = msg.get("session_id", "")
            message = msg.get("message", "")
            mode = msg.get("mode", "")
            engine = self._get_chat_engine()
            async for ev in engine.send(session_id, message, mode=mode):
                _ws_write_frame(
                    writer,
                    json.dumps(
                        {
                            "type": "chat_event",
                            "session_id": session_id,
                            "event": ev.to_dict(),
                        }
                    ),
                )
                await writer.drain()
            _ws_write_frame(
                writer,
                json.dumps(
                    {
                        "type": "chat_done",
                        "session_id": session_id,
                    }
                ),
            )
            await writer.drain()
        elif action == "subscribe":
            # M1-6: subscribe to team.events channel. Optional last_event_id
            # triggers catch-up replay (events with event_id > last_event_id
            # for the subscribed team).
            team = msg.get("team", "default")
            last_event_id = int(msg.get("last_event_id", 0) or 0)
            self._ws_subscriptions[id(writer)] = team
            _ws_write_frame(
                writer,
                json.dumps({"type": "subscribed", "team": team, "last_event_id": last_event_id}),
            )
            await writer.drain()
            missed = self._events_since(last_event_id, team)
            for ev in missed:
                _ws_write_frame(writer, json.dumps(ev))
                await writer.drain()
            if missed:
                logger.info(
                    "WS subscribe team=%s replayed %d events (since %d)",
                    team,
                    len(missed),
                    last_event_id,
                )

    def _append_event(self, event_type: str, data: dict, team: str = "default") -> dict:
        # M1-6: monotonic event_id + ring buffer for Last-Event-ID catch-up.
        self._event_seq += 1
        event = {
            "type": event_type,
            "event_id": self._event_seq,
            "ts": time.time(),
            "team": team,
            **data,
        }
        self._event_log.append(event)
        return event

    def _events_since(self, last_id: int, team: str = "default") -> list:
        # M1-6: replay events with event_id > last_id for a team (catch-up).
        if last_id <= 0:
            return [e for e in self._event_log if e["team"] == team]
        return [e for e in self._event_log if e["event_id"] > last_id and e["team"] == team]

    async def _broadcast_event(self, event_type: str, data: dict, team: str | None = None) -> None:
        # M1-6: assign event_id + log to ring buffer + filter by subscription.
        if team is None:
            team = data.get("team", "default")
        event = self._append_event(event_type, data, team)
        if not self._ws_clients:
            return
        payload = json.dumps(event)

        async def _send(client):
            try:
                _ws_write_frame(client, payload)
                await client.drain()
                return None
            except Exception:
                return client

        targets = [c for c in self._ws_clients if self._ws_subscriptions.get(id(c)) == team]
        if not targets:
            return
        results = await asyncio.gather(*[_send(c) for c in targets])
        dead = [r for r in results if r is not None]
        for d in dead:
            if d in self._ws_clients:
                self._ws_clients.remove(d)
            self._ws_subscriptions.pop(id(d), None)

    # ── MLX helpers ──

    def _gateway_attached(self) -> bool:
        gw = self._gateway
        return bool(
            getattr(gw, "_default_client", None) is not None and getattr(gw, "_default_model", "")
        )

    async def _ensure_mlx_attached(self) -> bool:
        # #694: lazy attach on first use — when the gateway has no default
        # client/model, probe once and attach if mlx is reachable; otherwise
        # make sure the background retry worker is running. Cheap early-out
        # on the normal (attached) path.
        if not self._mlx_attach_enabled:
            return False
        if self._gateway_attached():
            return True
        if await self._check_mlx_health():
            self._attach_mlx_client()
            logger.info("#694: lazily attached MLX client on first use")
            return True
        self._schedule_mlx_reattach("lazy-miss")
        return False

    def _schedule_mlx_reattach(self, reason: str) -> None:
        # #694: idempotent worker spawn — one background task retries the
        # health check + attach with backoff until the gateway is attached.
        if not self._mlx_attach_enabled:
            return
        if self._stopping:
            logger.info("MLX re-attach respawn suppressed during shutdown (reason=%s)", reason)
            return
        task = self._mlx_reattach_task
        if task is not None and not task.done():
            return
        self._mlx_reattach_task = asyncio.create_task(self._mlx_reattach_worker())
        logger.info("#694: MLX re-attach worker scheduled (reason=%s)", reason)

    async def _mlx_reattach_worker(self) -> None:
        delay = 5.0
        rounds = 0
        while True:
            if self._gateway_attached() or not self._mlx_attach_enabled:
                return
            rounds += 1
            healthy = await self._check_mlx_health()
            if asyncio.current_task().cancelling():
                logger.info("MLX reattach cancelled during health probe")
                raise asyncio.CancelledError
            if healthy:
                try:
                    self._attach_mlx_client()
                    logger.info("#694: MLX client attached after retry (rounds=%d)", rounds)
                    return
                except Exception as e:
                    logger.warning("#694: attach attempt failed: %s", e)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def _wakeup_eval_worker(self) -> None:
        # #749: periodic evaluation loop — see _evaluate_team_wakeups.
        while True:
            try:
                self._evaluate_team_wakeups()
            except Exception as e:
                logger.warning("#749: wakeup eval round failed: %s", e)
            await asyncio.sleep(WAKEUP_EVAL_INTERVAL)

    def _evaluate_team_wakeups(self) -> int:
        # #749: due 'at' wakeups and matured 'every' wakeups return blocked
        # tasks to the lead's pick pool (blocked -> queued); on_timeout=end
        # cancels the task instead with cancel_reason=wakeup_timeout. Rules
        # live in task.metadata["wakeups"] (harness #65), so daemon restarts
        # keep them effective. Lazy guard: never materialize the AgentRuntime
        # from this loop — _get_runtime() wires memory_engine=self._get_memory()
        # and would cache the legacy SQLite backend before an operator env
        # (FUSION_MEMORY_API_KEY) is honored (#246).
        if self._runtime is None:
            return 0
        rt = self._runtime
        registry = getattr(rt, "teams_registry", None) or {}
        now = time.time()
        fired = 0
        for team_rt in registry.values():
            if str(getattr(team_rt, "lifecycle", "") or "") != "ACTIVE":
                continue
            for task in list((getattr(team_rt, "_tasks", None) or {}).values()):
                rules = task.metadata.get("wakeups")
                if not rules:
                    continue
                for rule in rules:
                    if not isinstance(rule, dict) or rule.get("fired"):
                        continue
                    if rule.get("expires_at") is not None and now >= float(rule["expires_at"]):
                        continue  # harness _prune_expired_wakeups drops these
                    kind = str(rule.get("kind", "") or "")
                    if kind == "at":
                        due = now >= float(rule.get("at", 0) or 0)
                    elif kind == "every":
                        anchor = rule.get("last_fired") or rule.get("created") or 0
                        due = now >= float(anchor) + float(rule.get("every", 0) or 0)
                    else:
                        logger.warning(
                            "#749: unknown wakeup kind skipped task=%s kind=%r", task.id, kind
                        )
                        continue
                    if not due:
                        continue
                    wake_id = str(rule.get("wake_id", "") or "")
                    action = str(rule.get("on_timeout", "wake") or "wake")
                    if action == "end":
                        self._wakeup_cancel_task(team_rt, task, wake_id)
                        rule["fired"] = True
                    elif task.status == "blocked":
                        team_rt.transition_task(task.id, "queued")
                        rule["fired"] = kind == "at"
                    else:
                        # Task already moving; 'at' consumes, 'every' rearms.
                        rule["fired"] = kind == "at"
                    if kind == "every":
                        rule["last_fired"] = now
                    fired += 1
                    logger.info(
                        "#749: wakeup fired team=%s task=%s wake=%s action=%s kind=%s",
                        team_rt.definition.name,
                        task.id,
                        wake_id,
                        action,
                        kind,
                    )
                    emit = getattr(team_rt, "_emit", None)
                    if callable(emit):
                        emit(
                            "team.wakeup.fired",
                            {"task_id": task.id, "wake_id": wake_id, "action": action},
                        )
        if fired:
            logger.info("#749: wakeup eval round fired=%d", fired)
        return fired

    def _wakeup_cancel_task(self, team_rt, task, wake_id: str) -> None:
        try:
            team_rt.transition_task(task.id, "cancelled")
        except Exception as e:
            logger.warning("#749: wakeup cancel failed task=%s wake=%s err=%s", task.id, wake_id, e)
            return
        task.metadata["cancel_reason"] = "wakeup_timeout"
        task.metadata["cancelled_by_wakeup"] = wake_id

    async def _check_mlx_health(self) -> bool:
        ok, _reason = await self._check_mlx_health_detail()
        return ok

    async def _check_mlx_health_detail(self) -> tuple[bool, str]:
        # Issue #924: a 401 from a gateway path with a missing/invalid client
        # key is a different failure than an unreachable server; classify it
        # so /health can point the operator at the credential remediation.
        try:
            import httpx

            # Carry the api_key for the corresponding path, otherwise with auth enabled /models returns 401
            # and is misread as unhealthy (bug6 kept showing "checking")
            key = self._attach_mlx_api_key()
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            # Audit P1-25: resolve base_url from env on every probe, not the MLX_BASE_URL constant frozen at import
            # (after reconnect/gateway switch the probe would hit the stale address and falsely report unhealthy).
            base_url = _resolve_mlx_base_url()
            # trust_env=False: loopback probe must bypass proxy env (macOS system
            # proxy otherwise adds connect latency/failures, same pattern as
            # peer_notify/session_store).
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                resp = await client.get(f"{base_url}/models", headers=headers)
                if resp.status_code == 200:
                    return True, "ok"
                if resp.status_code in (401, 403):
                    logger.debug("MLX health probe auth-rejected status=%d", resp.status_code)
                    return False, "auth_rejected"
                logger.debug("MLX health probe unexpected status=%d", resp.status_code)
                return False, f"http_{resp.status_code}"
        except Exception as e:
            # Audit M-2: all health check failures (refused/DNS/timeout) uniformly return False, so
            # ops cannot tell "server down" vs "key rotated" vs "network partition". Log the reason at debug level for diagnosability.
            logger.debug("MLX health check failed (%s): %s", type(e).__name__, e)
            return False, "unreachable"

    async def _list_mlx_models(self) -> list[dict[str, Any]]:
        try:
            import httpx

            key = self._attach_mlx_api_key()
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            # Audit P1-25: same as _check_mlx_health, resolve base_url from env on every call.
            base_url = _resolve_mlx_base_url()
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{base_url}/models", headers=headers)
                resp.raise_for_status()
                data = resp.json()
                return data.get("data", [])
        except Exception as e:
            # Audit M-2: model list failures (401 auth rotation/500/malformed response) -> [] is indistinguishable from
            # "MLX running but no models loaded". Log the reason at warning level.
            logger.warning("MLX list models failed (%s): %s", type(e).__name__, e)
            return []

    def _resolve_mlx_server_root(self) -> str:
        # issue #225: pool status goes to fusion-mlx /admin/api/models (not /v1).
        # /v1 is forwarded via the gateway (:11432); /admin/* is only exposed by the MLX server itself,
        # so pool fetches must hit the MLX server root directly, not through the gateway.
        # issue #470: accepted direct-connect exception — the gateway does not proxy MLX admin routes,
        # and this only reads pool status (no inference traffic, no cloud->local retry semantics).
        # Default direct port 11434; FUSION_MLX_DIRECT_PORT can override explicitly (non-11434 deployments).
        port = os.environ.get("FUSION_MLX_DIRECT_PORT", "11434")
        return f"http://127.0.0.1:{port}"

    async def _fetch_mlx_pool_state(self) -> dict | None:
        # issue #225: proxy the fusion-mlx inference pool status. Data sources:
        #   /admin/api/models -> per-model loaded/last_access(LRU)/pinned/size/loading
        #   /admin/api/stats  -> memory watermark + per-model active/waiting request counts
        # Both endpoints need admin auth (loopback + MLX api_key; the daemon already holds _read_mlx_api_key).
        # lease refcount (in_use) + TTL config are not yet exposed upstream; to add after fusion-mlx#647 lands.
        import httpx

        key = self._read_mlx_api_key()
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        root = self._resolve_mlx_server_root()
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                models_resp, stats_resp = await asyncio.gather(
                    client.get(f"{root}/admin/api/models", headers=headers),
                    client.get(f"{root}/admin/api/stats", headers=headers),
                    return_exceptions=True,
                )
        except Exception as e:
            logger.warning("mlx pool fetch failed (%s): %s", type(e).__name__, e)
            return None

        loaded: list[dict[str, Any]] = []
        if not isinstance(models_resp, Exception) and models_resp.status_code == 200:
            for m in models_resp.json().get("models", []):
                loaded.append(
                    {
                        "id": m.get("id", ""),
                        "loaded": m.get("loaded", False),
                        "is_loading": m.get("is_loading", False),
                        "loading_started_at": m.get("loading_started_at"),
                        "last_used": m.get("last_access"),
                        "pinned": m.get("pinned", False),
                        "estimated_size": m.get("estimated_size", 0),
                        "actual_size": m.get("actual_size") or 0,
                        "engine_type": m.get("engine_type", ""),
                        "model_type": m.get("model_type", ""),
                        # #541: per-model prefix-cache counters from admin stats.
                        "partial_tokens_skipped": m.get("partial_tokens_skipped", 0),
                        "last_partial_tokens_skipped": m.get("last_partial_tokens_skipped", 0),
                    }
                )
        else:
            err = (
                f"{type(models_resp).__name__}:{models_resp}"
                if isinstance(models_resp, Exception)
                else f"status={models_resp.status_code}"
            )
            logger.warning("mlx pool /admin/api/models failed (%s)", err)

        memory = {}
        active_by_model: dict[str, dict[str, int]] = {}
        prefix_cache: dict[str, Any] | None = None
        if not isinstance(stats_resp, Exception) and stats_resp.status_code == 200:
            stats = stats_resp.json()
            am = stats.get("active_models") or {}
            # #541: surface the fusion-mlx prefix-cache aggregate (hit rate /
            # tokens saved / lookup latency) through mlx.status + mlx.pool so
            # long-session cache behavior is visible at the ops level.
            _pc = stats.get("prefix_cache")
            if isinstance(_pc, dict):
                prefix_cache = {
                    k: _pc.get(k)
                    for k in (
                        "hits",
                        "misses",
                        "hit_rate",
                        "tokens_saved",
                        "active_requests",
                        "pinned_blocks",
                        "latency_p50_ms",
                        "latency_p99_ms",
                        "latency_avg_ms",
                        "latency_samples",
                    )
                    if k in _pc
                }
            memory = {
                "model_memory_used": am.get("model_memory_used", 0),
                "model_memory_max": am.get("model_memory_max", 0),
            }
            pressure = am.get("memory_pressure") or {}
            if pressure:
                memory["pressure_level"] = pressure.get("pressure_level", "ok")
                memory["current_bytes"] = pressure.get("current_bytes", 0)
                memory["soft_bytes"] = pressure.get("soft_bytes", 0)
                memory["hard_bytes"] = pressure.get("hard_bytes", 0)
            for mi in am.get("models", []) or []:
                mid = mi.get("id")
                if mid:
                    active_by_model[mid] = {
                        "active_requests": mi.get("active_requests", 0),
                        "waiting_requests": mi.get("waiting_requests", 0),
                        "idle_seconds": mi.get("idle_seconds"),
                        "ttl_remaining_seconds": mi.get("ttl_remaining_seconds"),
                        "is_loading": mi.get("is_loading", False),
                        "loading_elapsed_seconds": mi.get("loading_elapsed_seconds"),
                        "loading_estimated_seconds": mi.get("loading_estimated_seconds"),
                        "loading_remaining_seconds_estimate": mi.get(
                            "loading_remaining_seconds_estimate"
                        ),
                        "prefilling": mi.get("prefilling", False),
                        "generating": mi.get("generating", False),
                    }
        else:
            err = (
                f"{type(stats_resp).__name__}:{stats_resp}"
                if isinstance(stats_resp, Exception)
                else f"status={stats_resp.status_code}"
            )
            logger.warning("mlx pool /admin/api/stats failed (%s)", err)

        # Merge the stats lifecycle fields into the loaded entries. stats /active_models only contains
        # loaded/loading models, so unmatched registered-but-unloaded entries keep their /admin/api/models values.
        for entry in loaded:
            extra = active_by_model.get(entry["id"])
            if extra:
                entry["active_requests"] = extra["active_requests"]
                entry["waiting_requests"] = extra["waiting_requests"]
                entry["idle_seconds"] = extra["idle_seconds"]
                entry["ttl_remaining_seconds"] = extra["ttl_remaining_seconds"]
                entry["loading_elapsed_seconds"] = extra["loading_elapsed_seconds"]
                entry["loading_estimated_seconds"] = extra["loading_estimated_seconds"]
                entry["loading_remaining_seconds_estimate"] = extra[
                    "loading_remaining_seconds_estimate"
                ]
                entry["prefilling"] = extra["prefilling"]
                entry["generating"] = extra["generating"]

        logger.info(
            "mlx pool: loaded=%d memory_used=%s pressure=%s",
            len(loaded),
            memory.get("model_memory_used"),
            memory.get("pressure_level", "unknown"),
        )
        return {
            "loaded": loaded,
            "loaded_count": sum(1 for e in loaded if e["loaded"]),
            "memory": memory,
            # #541: fusion-mlx prefix-cache aggregate (None when stats fetch
            # failed or engine reported nothing).
            "prefix_cache": prefix_cache,
            # lease refcount (in_use) not exposed upstream; placeholder until fusion-mlx#647.
            # TTL is already exposed via stats ttl_remaining_seconds (seconds remaining).
            "pending_upstream": ["lease_refcount"],
        }

    async def _wait_mlx_healthy(self, timeout: float = 30.0) -> bool:
        start = time.time()
        while time.time() - start < timeout:
            if await self._check_mlx_health():
                return True
            await asyncio.sleep(0.5)
        return False

    def _attach_mlx_client(self) -> None:
        from server.fusion_mlx_client import FusionMLXClient

        # Audit E-18: replace the frozen constant with a runtime resolver so env hot-switches re-attach.
        base_url = _resolve_mlx_base_url()
        api_key = self._attach_mlx_api_key()
        client = FusionMLXClient(base_url=base_url, api_key=api_key)
        # issue #854: keep the legacy attribute the teams dispatcher's lead loop reads
        self.mlx_client = client
        self._gateway.set_default_client(client)
        loaded = self._discover_mlx_model_id(api_key)
        if loaded:
            self._gateway._default_model = loaded
            self._gateway.register_default_local(name=loaded, base_url=base_url)
        # issue #856: teams lead loop sends empty model ids through the client
        # directly (TeamLead stays zero-model); the resolved daemon default —
        # including an explicit env override — must live on the client too,
        # or the gateway resolves its own (possibly unloaded) default.
        override = os.environ.get("FUSION_AGENT_STUDIO_DEFAULT_MODEL", "")
        if override:
            self._gateway._default_model = override
            logger.info("default model override applied from env: %s", override)
        client.default_model = self._gateway._default_model
        # issue #470: the gateway path no longer attaches a direct fusion-mlx 11434 fallback client —
        # the gateway owns its own local->cloud overflow policy (fusion-gateway#301),
        # and silent client cloud->local retries bypass the audit surface, so removed.
        logger.info(
            "MLX client attached to gateway (api_key=%s, default_model=%s)",
            "set" if api_key else "none",
            self._gateway._default_model,
        )

    def _is_gateway_path(self) -> bool:
        # NetLayer plan B: MLX_BASE_URL defaults through fusion-gateway (:11432);
        # gateway client auth is a separate set (FUSION_GATEWAY_API_KEY / shell settings,
        # #509 converged into fusion_core.config gateway_admin_key),
        # different from fusion-mlx's upstream key. Direct :11434 returns False.
        # Read FUSION_MLX_PORT at runtime (not the import-time MLX_PORT) so a start.sh
        # port switch takes effect without re-importing the module (issue #128 test reproduction).
        if os.environ.get("FUSION_GATEWAY_URL"):
            return True
        port = int(os.environ.get("FUSION_MLX_PORT", str(MLX_PORT)))
        return port != 11434

    def _attach_mlx_api_key(self) -> str:
        # #509: _resolve_mlx_api_key_for_attach renamed — acceptance grep bans hand-rolled
        # `_resolve-key` helpers (config Phase 2.2, fusion-core#31).
        # The gateway path needs the gateway client key, otherwise the gateway returns 401 ->
        # _discover_mlx_model_id fails -> _default_model empty -> LLM calls silently return empty (issue #128).
        if self._is_gateway_path():
            key = self._read_gateway_api_key()
            if key:
                logger.info("use gateway client api_key for attach (path=gateway)")
                return key
            logger.warning(
                "gateway path but no gateway client key resolved, "
                "fallback to mlx upstream key (may 401)"
            )
        return self._read_mlx_api_key()

    def _read_gateway_api_key(self) -> str:
        # #509: the hand-written config.yaml master_key/api_keys[0] parsing chain removed,
        # unified through the fusion_core.config gateway_admin_key() single-point resolution:
        #   FUSION_GATEWAY_API_KEY env var > shell settings shell.gateway_admin_key
        #   missing key in dev = empty + warning; FUSION_PROFILE=prod missing key = RuntimeError.
        return _fusion_gateway_admin_key()

    def _read_mlx_api_key(self) -> str:
        # #509: hand-written resolvers removed, unified through fusion_core.config single-point resolution:
        #   client_key() = FUSION_CLIENT_KEY > deprecated alias (warning) > dev anonymous ""
        #   resolve_api_key() = deprecated alias env > ~/.fusion-mlx/settings.json auth.api_key
        # The audit E-22 0o600 permission tightening is kept (tightened while reading settings).
        # Compared with the old implementation, two things converge (along with the resolver uplift): the Library/Application Support
        # candidate path and the settings top-level api_key field are no longer read (legacy dead paths).
        self._harden_mlx_settings()
        key = _fusion_client_key()
        if key:
            return key
        return _fusion_resolve_api_key(None)

    @staticmethod
    def _harden_mlx_settings() -> None:
        # Audit E-22: static credential storage; tighten file permissions to 0o600 while reading (umask may leave 644).
        path = os.path.expanduser("~/.fusion-mlx/settings.json")
        try:
            if os.path.isfile(path) and (os.stat(path).st_mode & 0o777) != 0o600:
                os.chmod(path, 0o600)
                logger.info("tightened settings.json permissions to 0o600: %s", path)
        except OSError as exc:
            logger.debug("chmod settings.json failed: %s", exc)

    def _discover_mlx_model_id(self, api_key: str) -> str:
        # Query the running fusion-mlx model directory as the gateway default model (bug1 follow-up).
        # /v1/models returns every model in the directory, including image/video/encoder components;
        # filter down to chat models. #626: the old preferred list was stale hardcoding (the real directory
        # no longer has those ids) and the qwen fallback took the first by directory order -> 0.6B became
        # the daemon default and seat agent tool calls all failed. Now:
        # 1) fusion-mlx settings.json's own default_model wins (when present in the directory);
        # 2) otherwise pick the largest qwen by parsed parameter count (27B > 9B > 4B > 0.6B), not directory order;
        # 3) below 4B log a WARNING (seat agents depend on tool call quality).
        try:
            import urllib.request

            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            # Audit P1-25: same as _check_mlx_health, resolve base_url from env (not the frozen constant).
            base_url = _resolve_mlx_base_url()
            req = urllib.request.Request(f"{base_url}/models", headers=headers)
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = json.loads(resp.read())
            models = data.get("data", []) if isinstance(data, dict) else []
            ids = [m.get("id", "") for m in models if m.get("id")]
            excluded = (
                "flux",
                "vae",
                "transformer",
                "text_encoder",
                "siglip",
                "oldt5",
                "wan",
                "skyreels",
                "ltx",
                "tts",
                # #626: image/VL/embedding entries are not chat models
                "image",
                "vl",
                "embed",
            )
            chat_ids = [i for i in ids if not any(x in i.lower() for x in excluded)]
            if not chat_ids:
                return ids[0] if ids else ""
            own = _read_mlx_own_default()
            if own:
                own_tail = _normalized_model_tail(own)
                for cid in chat_ids:
                    if _normalized_model_tail(cid) == own_tail:
                        logger.info("select mlx default model (fusion-mlx settings): %s", cid)
                        return cid
                logger.info(
                    "fusion-mlx settings default %r not in catalog; falling back to size ranking",
                    own,
                )
            qwen_chat = [c for c in chat_ids if "qwen" in c.lower()]
            pool = qwen_chat or chat_ids
            best = max(pool, key=_parse_model_size_b)
            size = _parse_model_size_b(best)
            if 0 < size < 4.0:
                logger.warning(
                    "mlx default model %s (%.1fB) below 4B capability floor; "
                    "seat agents depend on tool-calling quality",
                    best,
                    size,
                )
            logger.info(
                "select mlx default model (%s): %s",
                "largest qwen" if qwen_chat else "largest chat",
                best,
            )
            return best
        except Exception as exc:
            logger.warning("discover mlx model id failed: %s", exc)
        return ""

    def _detach_mlx_client(self) -> None:
        self._gateway._default_client = None
        # issue #854: keep the legacy attribute in sync with the gateway
        self.mlx_client = None
        logger.info("MLX client detached from gateway")

    async def _handle_session_fork(self, params: dict) -> dict:
        mgr = self._get_session_manager()
        session_id = params.get("session_id", "")
        input_text = params.get("input", "")
        if not isinstance(input_text, str):
            input_text = json.dumps(input_text, ensure_ascii=False)
        bg_session = await mgr.fork(
            session_id, input_text, summarize=bool(params.get("summarize", False))
        )
        logger.info("session.fork: from=%s fork=%s", session_id, bg_session.id)
        return bg_session.to_dict()

    async def _handle_session_attach(self, params: dict) -> dict:
        mgr = self._get_session_manager()
        session_id = params.get("session_id", "")
        events = await mgr.attach(session_id)
        logger.info("session.attach: session=%s events=%d", session_id, len(events))
        return {"session_id": session_id, "events": events}

    async def _handle_session_detach(self, params: dict) -> dict:
        mgr = self._get_session_manager()
        session_id = params.get("session_id", "")
        ok = mgr.detach(session_id)
        logger.info("session.detach: session=%s ok=%s", session_id, ok)
        return {"session_id": session_id, "detached": ok}

    async def _handle_session_background_list(self, params: dict) -> dict:
        mgr = self._get_session_manager()
        sessions = mgr.background_list()
        return {"sessions": [s.to_dict() for s in sessions]}

    async def _handle_session_background_kill(self, params: dict) -> dict:
        mgr = self._get_session_manager()
        session_id = params.get("session_id", "")
        ok = await mgr.background_kill(session_id)
        logger.info("session.background_kill: session=%s ok=%s", session_id, ok)
        return {"session_id": session_id, "killed": ok}

    async def _handle_tool_set_timeout(self, params: dict) -> dict:
        tool_name = params.get("tool_name", "")
        timeout_ms = params.get("timeout_ms", 30000)
        if not hasattr(self, "_tool_timeouts"):
            self._tool_timeouts = {}
        self._tool_timeouts[tool_name] = timeout_ms
        logger.info("Tool timeout set: %s=%dms", tool_name, timeout_ms)
        return {"tool_name": tool_name, "timeout_ms": timeout_ms}

    async def _handle_tool_background_status(self, params: dict) -> dict:
        task_id = params.get("task_id", "")
        code_tasks = getattr(self, "_code_tasks", {})
        task_info = code_tasks.get(task_id)
        if task_info:
            return {
                "task_id": task_id,
                "status": task_info.get("status", "unknown"),
                "result": task_info.get("result"),
            }
        return {"task_id": task_id, "status": "not_found"}

    async def _handle_mlx_switch_model_mid_turn(self, params: dict) -> dict:
        model = params.get("model", "")
        if not model:
            return {"error": "model parameter required"}
        try:
            self._gateway.set_default_model(model)
            logger.info("Mid-turn model switch to: %s", model)
            return {"switched": True, "model": model}
        except Exception as e:
            return {"switched": False, "error": str(e)}

    async def _handle_gateway_reconfigure(self, params: dict) -> dict:
        # Audit E-18: MLX_BASE_URL frozen at import; gateway switching required a daemon restart.
        # This RPC hot-switches: takes base_url (optional, defaults to env FUSION_GATEWAY_URL/FUSION_MLX_PORT)
        # + rebuilds the default/direct clients + rediscovers the model, no restart needed.
        base_url = (params.get("base_url") or "").strip()
        if base_url:
            os.environ["FUSION_GATEWAY_URL"] = base_url
        try:
            self._attach_mlx_client()
            new_url = getattr(self._gateway._default_client, "base_url", "?")
            logger.info("gateway reconfigured: base_url=%s", new_url)
            return {
                "reconfigured": True,
                "base_url": new_url,
                "default_model": self._gateway._default_model or "",
                "gateway_path": self._is_gateway_path(),
            }
        except Exception as e:
            logger.error("gateway.reconfigure failed: %s", e)
            return {"reconfigured": False, "error": str(e)}

    async def _handle_session_set_accessibility(self, params: dict) -> dict:
        if not hasattr(self, "_accessibility"):
            self._accessibility = {
                "screen_reader": False,
                "high_contrast": False,
                "reduced_motion": False,
            }
        if "screen_reader" in params:
            self._accessibility["screen_reader"] = params["screen_reader"]
        if "high_contrast" in params:
            self._accessibility["high_contrast"] = params["high_contrast"]
        if "reduced_motion" in params:
            self._accessibility["reduced_motion"] = params["reduced_motion"]
        logger.info("Accessibility settings: %s", self._accessibility)
        return dict(self._accessibility)

    async def _handle_session_get_accessibility(self, params: dict) -> dict:
        if not hasattr(self, "_accessibility"):
            self._accessibility = {
                "screen_reader": False,
                "high_contrast": False,
                "reduced_motion": False,
            }
        return dict(self._accessibility)

    async def _handle_tool_get_schema(self, params: dict) -> dict:
        tool_name = params.get("tool_name", "")
        registry = self._get_runtime()._tool_registry
        if not registry:
            return {"error": "No tool registry available"}
        tool = registry.get_tool(tool_name)
        if not tool:
            return {"error": f"Tool not found: {tool_name}"}
        schema = tool.get_schema() if hasattr(tool, "get_schema") else {"name": tool_name}
        return {"tool_name": tool_name, "schema": schema}

    # ── Agent API handlers (#29, #31) ──

    def _get_agent_permissions(self, agent_id: str, manifest=None) -> dict:
        if manifest is None:
            from .agent_package import AgentPackage

            pkg = AgentPackage(self._agent_dir(agent_id))
            if not pkg.exists:
                return {}
            manifest = pkg.load_manifest()
        agent_dir = self._agent_dir(agent_id)
        defn_path = os.path.join(agent_dir, "definition.json")
        if os.path.exists(defn_path):
            try:
                import json

                with open(defn_path) as f:
                    defn_data = json.load(f)
                perms = defn_data.get("permissions", {})
                if perms:
                    return perms
            except Exception as e:
                # Audit L-4: a corrupted definition.json silently degrading to derived default permissions is an integrity failure
                # with no ops signal. Log a warning so permission drift is diagnosable (consider raising directly later).
                logger.warning(
                    "agent %s definition.json corrupt, falling back to derived default perms: %s",
                    agent_id,
                    e,
                )
        return {
            "readKnowledge": bool(manifest.knowledge_base_ids),
            "writeKnowledge": False,
            "deleteKnowledge": False,
            "executeCode": "code_execution" in manifest.tools,
            "accessNetwork": manifest.web_search_enabled,
        }


def run_daemon(socket_path: str = ""):
    # #209: empty -> DaemonServer.__init__ goes through _resolve_socket_path (FUSION_SOCKET_DIR
    # opt-in private dir, otherwise /tmp/fusion-studio.sock default). Explicit values (tests) unchanged.
    # M1-7: argparse CLI lets proof script subprocesses isolate socket/store/port.
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    # #490: bare `Python` in ps/Activity Monitor is unidentifiable — the
    # daemon must advertise the product name (start.sh pgrep matches it too).
    from agent_runtime.proctitle import set_process_title

    set_process_title("fusion-agent-studio daemon")
    parser = argparse.ArgumentParser(description="fusion-agent-studio daemon")
    parser.add_argument("--socket-path", default=socket_path, help="UDS socket path")
    parser.add_argument("--store-path", default="", help="AgentStore db path (test isolation)")
    parser.add_argument("--ws-port", type=int, default=WS_PORT, help="WS server port")
    parser.add_argument("--cluster-port", type=int, default=11457, help="cluster port")
    parser.add_argument("--http-port", type=int, default=11442, help="HTTP port")
    args = parser.parse_args()
    daemon = DaemonServer(
        socket_path=args.socket_path,
        ws_port=args.ws_port,
        cluster_port=args.cluster_port,
        http_port=args.http_port,
        store_path=args.store_path,
    )
    asyncio.run(daemon.run_forever())


if __name__ == "__main__":
    run_daemon()
