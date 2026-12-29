"""Unified Chat Engine — single chat experience with branching, editing, and multi-mode support."""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, AsyncIterator

if TYPE_CHECKING:
    from .persistence import AgentStore
    from .runtime import AgentRuntime

logger = logging.getLogger(__name__)


class ChatEventType(str, Enum):
    TOKEN = "token"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    AGENT_HANDOFF = "agent_handoff"
    THINKING = "thinking"
    DONE = "done"
    ERROR = "error"


class ChatMode(str, Enum):
    SIMPLE = "simple"
    AGENT = "agent"
    CODE = "code"
    DESIGN = "design"
    RAG = "rag"


@dataclass
class ChatEvent:
    type: ChatEventType
    content: str = ""
    name: str = ""
    args: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)
    timestamp: float = 0.0

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = time.time()

    def to_dict(self) -> dict:
        return {
            "type": self.type.value,
            "content": self.content,
            "name": self.name,
            "args": self.args,
            "metadata": self.metadata,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ChatEvent:
        return cls(
            type=ChatEventType(data["type"]),
            content=data.get("content", ""),
            name=data.get("name", ""),
            args=data.get("args", {}),
            metadata=data.get("metadata", {}),
            timestamp=data.get("timestamp", 0.0),
        )


@dataclass
class ChatMessage:
    id: str = ""
    role: str = "user"
    content: str | list[dict] = ""
    mode: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    tool_call_id: str = ""
    parent_id: str = ""
    children_ids: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    created_at: float = 0.0

    def __post_init__(self):
        if not self.id:
            self.id = uuid.uuid4().hex[:16]
        if not self.created_at:
            self.created_at = time.time()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "role": self.role,
            "content": self.content,
            "mode": self.mode,
            "tool_calls": self.tool_calls,
            "tool_call_id": self.tool_call_id,
            "parent_id": self.parent_id,
            "children_ids": self.children_ids,
            "metadata": self.metadata,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ChatMessage:
        return cls(
            id=data.get("id", ""),
            role=data.get("role", "user"),
            content=data.get("content", ""),
            mode=data.get("mode", ""),
            tool_calls=data.get("tool_calls", []),
            tool_call_id=data.get("tool_call_id", ""),
            parent_id=data.get("parent_id", ""),
            children_ids=data.get("children_ids", []),
            metadata=data.get("metadata", {}),
            created_at=data.get("created_at", 0.0),
        )


@dataclass
class ChatSession:
    id: str = ""
    title: str = ""
    mode: str = ChatMode.SIMPLE.value
    messages: list[ChatMessage] = field(default_factory=list)
    active_branch: str = ""
    graph_id: str = ""
    metadata: dict = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    def __post_init__(self):
        if not self.id:
            self.id = uuid.uuid4().hex[:16]
        if not self.created_at:
            self.created_at = time.time()
        if not self.updated_at:
            self.updated_at = self.created_at
        if not self.active_branch and self.messages:
            self.active_branch = self._root_message_id() or ""

    def _root_message_id(self) -> str:
        for m in self.messages:
            if not m.parent_id:
                return m.id
        return ""

    def get_message(self, message_id: str) -> ChatMessage | None:
        for m in self.messages:
            if m.id == message_id:
                return m
        return None

    def get_linear_branch(self, leaf_id: str = "") -> list[ChatMessage]:
        if not self.messages:
            return []
        leaf = leaf_id or self.active_branch
        if not leaf:
            return list(self.messages)
        chain: list[ChatMessage] = []
        current = self.get_message(leaf)
        while current:
            chain.append(current)
            if not current.parent_id:
                break
            current = self.get_message(current.parent_id)
        chain.reverse()
        return chain

    def add_message(self, message: ChatMessage, parent_id: str = "") -> None:
        if parent_id:
            message.parent_id = parent_id
            parent = self.get_message(parent_id)
            if parent and message.id not in parent.children_ids:
                parent.children_ids.append(message.id)
        if not message.parent_id and self.messages:
            roots = [m for m in self.messages if not m.parent_id]
            if roots:
                message.parent_id = roots[-1].id
                roots[-1].children_ids.append(message.id)
        self.messages.append(message)
        self.active_branch = message.id
        self.updated_at = time.time()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "mode": self.mode,
            "messages": [m.to_dict() for m in self.messages],
            "active_branch": self.active_branch,
            "graph_id": self.graph_id,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ChatSession:
        messages = [ChatMessage.from_dict(m) for m in data.get("messages", [])]
        return cls(
            id=data.get("id", ""),
            title=data.get("title", ""),
            mode=data.get("mode", ChatMode.SIMPLE.value),
            messages=messages,
            active_branch=data.get("active_branch", ""),
            graph_id=data.get("graph_id", ""),
            metadata=data.get("metadata", {}),
            created_at=data.get("created_at", 0.0),
            updated_at=data.get("updated_at", 0.0),
        )


class ChatEngine:
    MAX_CACHED_SESSIONS = 128

    def __init__(
        self,
        runtime: "AgentRuntime | None" = None,
        store: "AgentStore | None" = None,
    ):
        self.runtime = runtime
        self.store = store
        self._sessions: dict[str, ChatSession] = {}
        logger.info(
            "ChatEngine init, runtime=%s, store=%s",
            "provided" if runtime else "none",
            "provided" if store else "none",
        )

    def _llm_funnel(self):
        from .funnels import LLMFunnel

        funnel = getattr(self.runtime, "llm_funnel", None)
        if funnel is not None:
            return funnel
        if not hasattr(self, "_local_llm_funnel"):
            self._local_llm_funnel = LLMFunnel()
            logger.warning("ChatEngine has no runtime llm_funnel, using local funnel")
        return self._local_llm_funnel

    def _funnel_ctx(self, session: "ChatSession"):
        from types import SimpleNamespace

        return SimpleNamespace(session_id=getattr(session, "id", ""), plan_mode=False, role="all")

    def create_session(
        self,
        mode: str = ChatMode.SIMPLE.value,
        title: str = "",
        graph_id: str = "",
        metadata: dict | None = None,
    ) -> ChatSession:
        session = ChatSession(
            mode=mode,
            title=title or f"Chat {time.strftime('%H:%M')}",
            graph_id=graph_id,
            metadata=metadata or {},
        )
        self._sessions[session.id] = session
        self._evict_sessions()
        self._persist_session(session)
        logger.info("ChatEngine create_session id=%s mode=%s", session.id, mode)
        return session

    def get_session(self, session_id: str) -> ChatSession | None:
        if session_id in self._sessions:
            return self._sessions[session_id]
        if self.store:
            loaded = self.store.load_chat_session(session_id)
            if loaded:
                self._sessions[session_id] = loaded
                self._evict_sessions()
                return loaded
        return None

    def list_sessions(self) -> list[ChatSession]:
        if self.store:
            stored = self.store.list_chat_sessions()
            for s in stored:
                if s.id not in self._sessions:
                    self._sessions[s.id] = s
        return sorted(self._sessions.values(), key=lambda s: s.updated_at, reverse=True)

    def delete_session(self, session_id: str) -> bool:
        # Issue #960: report store deletion too — a store-only row (evicted
        # cache, fresh engine) IS deleted, and returning False there misled
        # cleanup callers into thinking nothing was removed.
        session = self._sessions.pop(session_id, None)
        store_deleted = False
        if self.store:
            store_deleted = bool(self.store.delete_chat_session(session_id))
        existed = session is not None or store_deleted
        logger.info("ChatEngine delete_session id=%s existed=%s", session_id, existed)
        return existed

    def _evict_sessions(self) -> None:
        if len(self._sessions) <= self.MAX_CACHED_SESSIONS:
            return
        sorted_sessions = sorted(self._sessions.values(), key=lambda s: s.updated_at)
        to_remove = len(self._sessions) - self.MAX_CACHED_SESSIONS
        for s in sorted_sessions[:to_remove]:
            self._sessions.pop(s.id, None)
        logger.info("Evicted %d inactive sessions from cache", to_remove)

    async def send(
        self,
        session_id: str,
        message: str,
        mode: str = "",
        content: list[dict] | None = None,
    ) -> AsyncIterator[ChatEvent]:
        session = self.get_session(session_id)
        if not session:
            yield ChatEvent(type=ChatEventType.ERROR, content=f"Session {session_id} not found")
            return

        effective_mode = mode or session.mode
        msg_content: str | list[dict] = content if content else message
        user_msg = ChatMessage(role="user", content=msg_content, mode=effective_mode)
        parent_id = session.active_branch
        session.add_message(user_msg, parent_id=parent_id)

        logger.info(
            "ChatEngine send session=%s mode=%s msg_len=%d",
            session_id,
            effective_mode,
            len(message),
        )

        assistant_msg = ChatMessage(role="assistant", content="", mode=effective_mode)
        session.add_message(assistant_msg, parent_id=user_msg.id)

        full_content = ""

        if effective_mode == ChatMode.AGENT.value and self.runtime:
            async for event in self._execute_agent(session, message):
                if event.type == ChatEventType.TOKEN:
                    full_content += event.content
                    assistant_msg.content = full_content
                elif event.type == ChatEventType.TOOL_CALL:
                    assistant_msg.tool_calls.append(event.args)
                yield event
        elif effective_mode == ChatMode.RAG.value and self.runtime:
            async for event in self._execute_rag(session, message):
                if event.type == ChatEventType.TOKEN:
                    full_content += event.content
                    assistant_msg.content = full_content
                yield event
        elif effective_mode == ChatMode.CODE.value and self.runtime:
            async for event in self._execute_code(session, message):
                if event.type == ChatEventType.TOKEN:
                    full_content += event.content
                    assistant_msg.content = full_content
                yield event
        else:
            async for event in self._execute_simple(session, message):
                if event.type == ChatEventType.TOKEN:
                    full_content += event.content
                    assistant_msg.content = full_content
                yield event

        assistant_msg.content = full_content
        if not session.title and full_content:
            session.title = full_content[:60]
        self._persist_session(session)
        yield ChatEvent(type=ChatEventType.DONE)

    def branch(self, session_id: str, message_id: str) -> ChatSession | None:
        session = self.get_session(session_id)
        if not session:
            logger.warning("ChatEngine branch: session %s not found", session_id)
            return None
        original = session.get_message(message_id)
        if not original:
            logger.warning("ChatEngine branch: message %s not found", message_id)
            return None

        branched = ChatSession(
            mode=session.mode,
            title=f"{session.title} (branch)",
            graph_id=session.graph_id,
            metadata={"branched_from": session_id, "branched_at": message_id},
        )
        prefix = session.get_linear_branch(message_id)
        for msg in prefix:
            new_msg = ChatMessage(
                id=uuid.uuid4().hex[:16],
                role=msg.role,
                content=msg.content,
                mode=msg.mode,
                tool_calls=list(msg.tool_calls),
                tool_call_id=msg.tool_call_id,
                metadata=dict(msg.metadata),
            )
            branched.add_message(
                new_msg, parent_id=branched.active_branch if branched.messages else ""
            )

        self._sessions[branched.id] = branched
        self._persist_session(branched)
        logger.info(
            "ChatEngine branch from session=%s msg=%s -> new=%s",
            session_id,
            message_id,
            branched.id,
        )
        return branched

    def edit(self, session_id: str, message_id: str, new_content: str) -> ChatMessage | None:
        session = self.get_session(session_id)
        if not session:
            logger.warning("ChatEngine edit: session %s not found", session_id)
            return None
        original = session.get_message(message_id)
        if not original:
            logger.warning("ChatEngine edit: message %s not found", message_id)
            return None
        if original.role != "user":
            logger.warning(
                "ChatEngine edit: can only edit user messages, got role=%s",
                original.role,
            )
            return None

        edited = ChatMessage(
            role="user",
            content=new_content,
            mode=original.mode,
            parent_id=original.parent_id,
            metadata={"edited_from": message_id},
        )
        original.children_ids.append(edited.id)
        session.messages.append(edited)
        session.active_branch = edited.id
        self._persist_session(session)
        logger.info(
            "ChatEngine edit session=%s msg=%s -> new=%s",
            session_id,
            message_id,
            edited.id,
        )
        return edited

    def switch_branch(self, session_id: str, message_id: str) -> bool:
        session = self.get_session(session_id)
        if not session:
            logger.warning("ChatEngine switch_branch: session %s not found", session_id)
            return False
        msg = session.get_message(message_id)
        if not msg:
            logger.warning("ChatEngine switch_branch: message %s not found", message_id)
            return False
        chain = session.get_linear_branch(message_id)
        if not chain:
            return False
        session.active_branch = message_id
        self._persist_session(session)
        logger.info("ChatEngine switch_branch session=%s -> msg=%s", session_id, message_id)
        return True

    def get_branches(self, session_id: str, message_id: str = "") -> list[dict[str, Any]]:
        session = self.get_session(session_id)
        if not session:
            return []
        target_id = message_id or session.active_branch
        target = session.get_message(target_id)
        if not target:
            return []
        parent = session.get_message(target.parent_id) if target.parent_id else None
        if not parent:
            roots = [m for m in session.messages if not m.parent_id]
            siblings = roots
        else:
            siblings = [session.get_message(cid) for cid in parent.children_ids]
            siblings = [s for s in siblings if s is not None]
        branches = []
        for sib in siblings:
            branch_msg = session.get_linear_branch(sib.id)
            branches.append(
                {
                    "leaf_id": sib.id,
                    "content_preview": sib.content[:100] if sib.content else "",
                    "role": sib.role,
                    "created_at": sib.created_at,
                    "message_count": len(branch_msg),
                    "is_active": sib.id == session.active_branch,
                }
            )
        return branches

    def get_message_tree(self, session_id: str) -> dict[str, Any]:
        session = self.get_session(session_id)
        if not session:
            return {"nodes": [], "active_branch": ""}
        nodes = []
        for msg in session.messages:
            nodes.append(
                {
                    "id": msg.id,
                    "role": msg.role,
                    "content_preview": msg.content[:80] if msg.content else "",
                    "parent_id": msg.parent_id,
                    "children_ids": msg.children_ids,
                    "created_at": msg.created_at,
                }
            )
        return {
            "nodes": nodes,
            "active_branch": session.active_branch,
            "total_messages": len(session.messages),
        }

    async def research_turn(self, session: ChatSession, prompt: str, branch: dict | None) -> str:
        if not self.runtime or not self.runtime.llm_gateway:
            raise RuntimeError("Research requires an LLM gateway")
        user = ChatMessage(role="user", content=prompt, mode="research")
        session.add_message(user, parent_id=session.active_branch)
        parts = []
        async for event in self._execute_simple(
            session, prompt, kv_branch=branch, require_completion=True
        ):
            if event.type == ChatEventType.ERROR:
                raise RuntimeError("Research generation failed")
            if event.type == ChatEventType.TOKEN:
                parts.append(event.content)
        answer = "".join(parts)
        if not answer.strip():
            raise RuntimeError("Empty research response")
        session.add_message(
            ChatMessage(role="assistant", content=answer, mode="research"), parent_id=user.id
        )
        return answer

    async def _execute_simple(
        self,
        session: ChatSession,
        message: str,
        *,
        kv_branch: dict | None = None,
        require_completion: bool = False,
    ) -> AsyncIterator[ChatEvent]:
        if not self.runtime or not self.runtime.llm_gateway:
            yield ChatEvent(type=ChatEventType.TOKEN, content="[no LLM available]")
            return

        history = self._build_llm_history(session)
        # C16: unified soul.md loading — when the session carries agent_id, inject
        # soul as the system prefix.
        history = self._inject_soul(session, history)
        # Audit P-2: chat path is a first-class LLM call — it must pass the
        # LLMFunnel too (budget -> hooks -> compaction), not dial the gateway.
        funnel = self._llm_funnel()
        ctx = self._funnel_ctx(session)
        proceed, block_reason, history = await funnel.pre_llm(
            ctx, "chat.simple", "default", history
        )
        if not proceed:
            logger.warning(
                "chat simple blocked by llm_funnel session=%s reason=%s", session.id, block_reason
            )
            yield ChatEvent(type=ChatEventType.ERROR, content=block_reason)
            return
        usage: dict = {}
        content_parts: list[str] = []
        options: dict[str, Any] = {"kv_branch": kv_branch} if kv_branch else {}
        if require_completion:
            options["require_completion"] = True
        finish_reason = None
        try:
            if self.runtime.mlx:
                async for chunk in self.runtime.llm_gateway.chat_stream(
                    messages=history,
                    model="default",
                    **options,
                ):
                    finish_reason = chunk.get("finish_reason") or finish_reason
                    if finish_reason == "error":
                        raise RuntimeError("LLM gateway stream failed")
                    if chunk.get("delta_content"):
                        content_parts.append(chunk["delta_content"])
                        yield ChatEvent(type=ChatEventType.TOKEN, content=chunk["delta_content"])
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    if chunk.get("delta_tool_calls"):
                        for tc in chunk["delta_tool_calls"]:
                            yield ChatEvent(
                                type=ChatEventType.TOOL_CALL,
                                name=tc.get("function", {}).get("name", ""),
                                args=tc,
                            )
            else:
                resp = await self.runtime.llm_gateway.chat(
                    messages=history, model="default", **options
                )
                # Audit E-12: the gateway finish_reason=="error" sentinel with
                # content="" does not mean success.
                finish_reason = getattr(resp, "finish_reason", None)
                if finish_reason == "error":
                    err = (getattr(resp, "usage", None) or {}).get("error", "gateway error")
                    raise RuntimeError(f"LLM gateway error: {err}")
                usage = getattr(resp, "usage", None) or {}
                if resp.content:
                    content_parts.append(resp.content)
                    yield ChatEvent(type=ChatEventType.TOKEN, content=resp.content)
            funnel.post_llm(
                ctx, "chat.simple", "default", usage=usage, content="".join(content_parts)
            )
            if require_completion and finish_reason != "stop":
                raise RuntimeError("Research generation did not complete")
        except Exception as e:
            logger.error("ChatEngine _execute_simple error: %s", e)
            yield ChatEvent(type=ChatEventType.ERROR, content=str(e))

    async def _execute_agent(
        self,
        session: ChatSession,
        message: str,
    ) -> AsyncIterator[ChatEvent]:
        if not self.runtime:
            yield ChatEvent(type=ChatEventType.ERROR, content="no runtime for agent mode")
            return

        graph_id = session.graph_id
        graph = None
        if graph_id and self.runtime.store:
            graph = self.runtime.store.load_graph(graph_id)

        # #482: resolve agent/tenant/team identities before graph creation — the
        # default-graph soul injection and ctx.persona declaration resolution share
        # one resolve pass to avoid duplication.
        agent_id = self._resolve_session_agent_id(session)
        meta = getattr(session, "metadata", None) or {}

        if not graph:
            from .graph import AgentGraph, NodeConfig

            graph = AgentGraph(name=f"chat-agent-{session.id}")
            # C16: unified soul.md loading — agent mode's default graph uses soul
            # as the system_prompt.
            from .agent_package import resolve_soul_prompt

            soul_prompt = resolve_soul_prompt(
                agent_id,
                fallback="You are a helpful assistant.",
                tenant_id=str(meta.get("tenant_id", "") or ""),
                team_id=str(meta.get("team_id", "") or ""),
            )
            graph.add_node(
                "start",
                NodeConfig(type="start", system_prompt=soul_prompt),
            )
            graph.add_node("llm", NodeConfig(type="llm", model="default"))
            graph.add_node("end", NodeConfig(type="end"))
            graph.add_edge("start", "llm")
            graph.add_edge("llm", "end")

        try:
            from .context import AgentContext, AgentEventType

            # Preload session history so agent mode does not lose context (bug2/3/4)
            # send() already appended the new user message + an empty assistant
            # message; drop the last two entries, otherwise they duplicate
            # initial_input=message.
            history = self._build_llm_history(session)
            if len(history) >= 2:
                history = history[:-2]
            else:
                history = []
            ctx = AgentContext()
            # #482: agent mode attaches agent/tenant/team identities onto ctx;
            # runtime _resolve_persona_declarations resolves declarations in one place.
            if agent_id:
                ctx.agent_id = agent_id
                for k in ("tenant_id", "team_id"):
                    if meta.get(k):
                        ctx.metadata[k] = str(meta[k])
            for msg in history:
                ctx.add_message(
                    msg.get("role", "user"),
                    msg.get("content", ""),
                    tool_calls=msg.get("tool_calls"),
                    tool_call_id=msg.get("tool_call_id", ""),
                )
            logger.info(
                "ChatEngine _execute_agent session=%s preloaded %d history msgs",
                session.id,
                len(history),
            )
            async for event in self.runtime.execute_graph_stream(
                graph, initial_input=message, context=ctx
            ):
                if event.type == AgentEventType.TOKEN:
                    yield ChatEvent(type=ChatEventType.TOKEN, content=event.content)
                elif event.type == AgentEventType.THINKING_TOKEN:
                    yield ChatEvent(type=ChatEventType.THINKING, content=event.content)
                elif (
                    event.type == AgentEventType.TOOL_CALL
                    or event.type == AgentEventType.TOOL_CALL_START
                ):
                    yield ChatEvent(
                        type=ChatEventType.TOOL_CALL,
                        name=event.name,
                        args=event.args,
                    )
                elif (
                    event.type == AgentEventType.TOOL_RESULT
                    or event.type == AgentEventType.TOOL_CALL_END
                ):
                    yield ChatEvent(
                        type=ChatEventType.TOOL_RESULT,
                        name=event.name,
                        content=event.content,
                        args=event.args,
                    )
                elif event.type == AgentEventType.ERROR:
                    yield ChatEvent(type=ChatEventType.ERROR, content=event.content)
        except Exception as e:
            logger.error("ChatEngine _execute_agent error: %s", e)
            yield ChatEvent(type=ChatEventType.ERROR, content=str(e))

    async def _execute_rag(
        self,
        session: ChatSession,
        message: str,
    ) -> AsyncIterator[ChatEvent]:
        if not self.runtime:
            yield ChatEvent(type=ChatEventType.ERROR, content="no runtime for RAG mode")
            return

        context_text = ""
        if hasattr(self.runtime, "knowledge_engine") and self.runtime.knowledge_engine:
            import asyncio

            results = await asyncio.to_thread(
                self.runtime.knowledge_engine.search, message, top_k=5
            )
            context_text = "\n".join(r.get("content", "") for r in results)
            logger.info(
                "ChatEngine _execute_rag: %d results from knowledge_engine",
                len(results),
            )

        rag_prompt = (
            f"Based on the following context, answer the question.\n\nContext:\n{context_text}\n\nQuestion: {message}"
            if context_text
            else message
        )
        async for event in self._execute_simple(session, rag_prompt):
            yield event

    async def _execute_code(
        self,
        session: ChatSession,
        message: str,
    ) -> AsyncIterator[ChatEvent]:
        code_prompt = (
            f"You are a code assistant. Help with coding tasks.\n\nUser request: {message}"
        )
        async for event in self._execute_simple(session, code_prompt):
            yield event

    def _build_llm_history(self, session: ChatSession) -> list[dict]:
        branch = session.get_linear_branch()
        history: list[dict] = []
        for msg in branch:
            entry: dict[str, Any] = {"role": msg.role, "content": msg.content}
            if msg.tool_calls:
                entry["tool_calls"] = msg.tool_calls
            if msg.tool_call_id:
                entry["tool_call_id"] = msg.tool_call_id
            history.append(entry)
        return history

    def _resolve_session_agent_id(self, session: ChatSession) -> str:
        # C16: a session can carry the agent identity via metadata.agent_id or graph_id.
        agent_id = ""
        if session.metadata:
            agent_id = session.metadata.get("agent_id", "")
        if not agent_id and session.graph_id and self.runtime and self.runtime.store:
            try:
                graph_data = self.runtime.store.load_graph(session.graph_id)
                if graph_data:
                    agent_id = graph_data.get("agent_id", "")
            except Exception as e:
                logger.debug("resolve agent_id from graph failed: %s", e)
        return agent_id or ""

    def _inject_soul(self, session: ChatSession, history: list[dict]) -> list[dict]:
        # C16: unified soul.md loading. When agent_id is available, inject soul as
        # the first system message; merge instead of overwriting an existing system
        # message (only prepend when there is no system prefix yet).
        agent_id = self._resolve_session_agent_id(session)
        if not agent_id:
            return history
        try:
            from .agent_package import resolve_soul_prompt

            meta = getattr(session, "metadata", None) or {}
            soul = resolve_soul_prompt(
                agent_id,
                tenant_id=str(meta.get("tenant_id", "") or ""),
                team_id=str(meta.get("team_id", "") or ""),
            )
        except Exception as e:
            logger.warning("chat soul resolve failed for agent=%s: %s", agent_id, e)
            return history
        if not soul:
            return history
        # If the first history entry is already a system message, merge; otherwise prepend.
        if history and history[0].get("role") == "system":
            existing = history[0].get("content", "")
            history[0]["content"] = f"{soul}\n\n{existing}" if existing else soul
        else:
            history.insert(0, {"role": "system", "content": soul})
        logger.info("chat injected soul for agent=%s", agent_id)
        return history

    def _persist_session(self, session: ChatSession) -> None:
        if self.store:
            try:
                self.store.save_chat_session(session)
            except Exception as e:
                logger.error("ChatEngine persist session %s failed: %s", session.id, e)
