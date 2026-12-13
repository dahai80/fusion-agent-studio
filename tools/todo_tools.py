"""Todo tools — lightweight plan-step tracking for the main agent loop.

Claude Code parity: a long multi-step task needs a visible, model-maintained
checklist. The plan-mode tooling covers the approval gate and the team task
board covers lead-worker coordination, but a single agent executing an
approved plan had no surface to record and update its step list.

Design notes:
- ``todo_write`` replaces the whole list (the model rewrites it each update —
  matches TodoWrite semantics, no stale-entry reconciliation).
- State persists to ``~/.fusion-agent-studio/todos/current.json`` so the list
  survives context compaction (which clears old messages) and daemon
  restarts. Daemon-wide single file: the foreground agent is the writer in
  practice; concurrent sessions last-writer-wins (documented v1 scope).
- The GUI consumes the existing event stream: every todo_write surfaces as a
  normal TOOL_RESULT event with the rendered list in its content — no new
  event type needed for v1.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from agent_runtime.paths import studio_home

from .base import BaseTool

logger = logging.getLogger(__name__)

_TODO_STATUSES = ("pending", "in_progress", "completed")

MAX_ITEMS = 50
MAX_CONTENT_CHARS = 500


def _todos_path() -> Path:
    return studio_home() / "todos" / "current.json"


def _load_items() -> list[dict]:
    try:
        payload = json.loads(_todos_path().read_text(encoding="utf-8"))
        return payload.get("items", []) if isinstance(payload, dict) else []
    except (OSError, ValueError):
        return []


def _save_items(items: list[dict]) -> None:
    path = _todos_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"items": items, "updated_at": time.time()}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)


def render_items(items: list[dict]) -> str:
    marks = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
    lines = []
    for i, item in enumerate(items, 1):
        mark = marks.get(item.get("status", "pending"), "[ ]")
        lines.append(f"{i}. {mark} {item.get('content', '')}")
    return "\n".join(lines) if lines else "(empty)"


class TodoWriteTool(BaseTool):
    name = "todo_write"
    description = (
        "Write your task checklist for the current task. Pass the FULL list "
        "each time (it replaces the previous one). Mark exactly one item "
        "in_progress while working on it, and set items to completed as "
        "soon as they are done. Use this after a plan is approved to track "
        "its steps."
    )
    parameters = {
        "items": {
            "type": "array",
            "description": (
                "Full checklist. Each item: {content: string, "
                "status: pending|in_progress|completed}."
            ),
        },
    }

    async def execute(self, **kwargs) -> str:
        items = kwargs.get("items")
        if not isinstance(items, list) or not items:
            return "Error: items must be a non-empty list"
        if len(items) > MAX_ITEMS:
            return f"Error: too many items (max {MAX_ITEMS})"
        cleaned: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                return "Error: each item must be an object with content/status"
            content = str(item.get("content", "")).strip()
            status = str(item.get("status", "pending")).strip()
            if not content:
                return "Error: item content is required"
            if len(content) > MAX_CONTENT_CHARS:
                content = content[:MAX_CONTENT_CHARS]
            if status not in _TODO_STATUSES:
                return (
                    f"Error: item status must be one of {_TODO_STATUSES}, got '{status}'"
                )
            cleaned.append({"content": content, "status": status})
        in_progress = sum(1 for i in cleaned if i["status"] == "in_progress")
        if in_progress > 1:
            return (
                "Error: at most one item may be in_progress at a time "
                f"(got {in_progress})"
            )
        _save_items(cleaned)
        logger.info("todo_write: %d items (%d in_progress)", len(cleaned), in_progress)
        return f"Todo list updated ({len(cleaned)} items):\n{render_items(cleaned)}"


class TodoReadTool(BaseTool):
    name = "todo_read"
    description = (
        "Read the current task checklist. Use after context compaction or "
        "when you lose track of the plan steps."
    )
    parameters = {}

    async def execute(self, **kwargs) -> str:
        items = _load_items()
        if not items:
            return "No todo list yet. Use todo_write to create one."
        return f"Current todo list ({len(items)} items):\n{render_items(items)}"
