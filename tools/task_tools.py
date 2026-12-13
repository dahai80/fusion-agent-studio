"""Background task tools — run_in_background for the terminal + task handles.

The terminal tool was one-shot: every command blocked its caller until exit,
so long-running work (dev servers, builds, watchers) wedged the agent loop.
This module adds Claude-Code-style background execution:

- ``TerminalTool(background=True)`` spawns the command in its own process
  group, tees stdout/stderr to a log file under
  ``~/.fusion-agent-studio/tasks/``, and returns a task handle immediately.
- ``task_output`` / ``task_stop`` / ``task_list`` poll, kill (process-group
  SIGTERM then SIGKILL), and enumerate the handles.

Status tracking is best-effort in-process: a waiter task flips the record to
completed/failed when the process exits. Daemon restart loses the process
handles (orphan reaping is the OS's job); the log files survive, and
task_output can still read them for post-mortem.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
import uuid
from pathlib import Path

from agent_runtime.paths import studio_home

from .base import BaseTool

logger = logging.getLogger(__name__)

_TASKS_DIR_NAME = "tasks"
# Cap on a single task_output read, so a chatty server can't flood the model.
_OUTPUT_TAIL_BYTES = 64 * 1024


def tasks_dir() -> Path:
    d = studio_home() / _TASKS_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


class TaskRecord:
    def __init__(self, task_id: str, command: str, workdir: str, log_path: Path):
        self.task_id = task_id
        self.command = command
        self.workdir = workdir
        self.log_path = log_path
        self.pid: int | None = None
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.exit_code: int | None = None
        self.status = "running"  # running | completed | failed | stopped
        self.proc: asyncio.subprocess.Process | None = None

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "command": self.command,
            "workdir": self.workdir,
            "log_path": str(self.log_path),
            "pid": self.pid,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "status": self.status,
        }


class BackgroundTaskRegistry:
    """In-process registry of background tasks. Thread-safe enough for the
    single event loop; JSON snapshot written best-effort for post-mortem."""

    def __init__(self):
        self._tasks: dict[str, TaskRecord] = {}

    def spawn(self, command: str, workdir: str = "") -> TaskRecord:
        task_id = f"task-{uuid.uuid4().hex[:12]}"
        log_path = tasks_dir() / f"{task_id}.log"
        record = TaskRecord(task_id, command, workdir, log_path)
        self._tasks[task_id] = record
        return record

    def get(self, task_id: str) -> TaskRecord | None:
        return self._tasks.get(task_id)

    def list(self) -> list[TaskRecord]:
        return sorted(self._tasks.values(), key=lambda r: r.started_at)

    async def attach_waiter(self, record: TaskRecord) -> None:
        """Wait for process exit and update the record (fire-and-forget)."""
        proc = record.proc
        if proc is None:
            return
        try:
            code = await proc.wait()
        except Exception as e:
            logger.warning("task %s waiter error: %s", record.task_id, e)
            return
        record.exit_code = code
        record.finished_at = time.time()
        if record.status == "running":
            record.status = "completed" if code == 0 else "failed"
        self._snapshot()

    def _snapshot(self) -> None:
        try:
            path = tasks_dir() / "registry.json"
            payload = [r.to_dict() for r in self.list()]
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2))
            tmp.replace(path)
        except Exception as e:
            logger.debug("task registry snapshot failed: %s", e)


# Module-level singleton: background tasks live for the daemon's lifetime.
_registry = BackgroundTaskRegistry()


def get_task_registry() -> BackgroundTaskRegistry:
    return _registry


class TerminalBackgroundMixin:
    """Background branch for TerminalTool.execute."""

    async def execute_background(self, command: str, workdir: str = "") -> str:
        registry = get_task_registry()
        record = registry.spawn(command, workdir)
        try:
            log_handle = open(record.log_path, "wb")  # noqa: SIM115 — closed on exit below
        except OSError as e:
            del registry._tasks[record.task_id]
            return f"Error: cannot open task log file: {e}"
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=log_handle,
                stderr=asyncio.subprocess.STDOUT,
                cwd=workdir if workdir else None,
                # Own process group so task_stop can kill children too
                # (servers spawning workers are the norm, not the exception).
                start_new_session=True,
            )
        except FileNotFoundError:
            log_handle.close()
            del registry._tasks[record.task_id]
            return f"Error: Command not found: {command.split()[0]}"
        except Exception as e:
            log_handle.close()
            del registry._tasks[record.task_id]
            return f"Error starting background command: {e}"
        record.proc = proc
        record.pid = proc.pid
        log_handle.close()  # child owns the fd now
        asyncio.get_running_loop().create_task(registry.attach_waiter(record))
        registry._snapshot()
        logger.info(
            "background task started task_id=%s pid=%s cmd=%s",
            record.task_id,
            proc.pid,
            command[:200],
        )
        return (
            f"Started background task {record.task_id} (pid {proc.pid}, "
            f"log {record.log_path}). Use task_output(task_id='{record.task_id}') "
            f"to poll output and task_stop(task_id='{record.task_id}') to stop it."
        )


class TaskOutputTool(BaseTool):
    name = "task_output"
    description = (
        "Read the recent output of a background task started with "
        "terminal(background=true). Returns the last bytes of the task log "
        "plus its status (running/completed/failed/stopped) and exit code."
    )
    parameters = {
        "task_id": {"type": "string", "description": "Background task handle"},
        "tail_bytes": {
            "type": "integer",
            "description": "How many trailing bytes to return (default 65536, max 262144)",
            "default": 65536,
        },
    }

    async def execute(self, **kwargs) -> str:
        task_id = str(kwargs.get("task_id", ""))
        if not task_id:
            return "Error: task_id is required"
        record = get_task_registry().get(task_id)
        log_path = record.log_path if record else tasks_dir() / f"{task_id}.log"
        if not log_path.exists():
            return f"Error: no such task or log file: {task_id}"
        tail = int(kwargs.get("tail_bytes", _OUTPUT_TAIL_BYTES) or _OUTPUT_TAIL_BYTES)
        tail = max(1, min(tail, 4 * _OUTPUT_TAIL_BYTES))
        try:
            size = log_path.stat().st_size
            with open(log_path, "rb") as f:
                if size > tail:
                    f.seek(size - tail)
                data = f.read(tail)
            text = data.decode("utf-8", errors="replace")
            truncated = size > len(data)
        except OSError as e:
            return f"Error reading task log: {e}"
        status_line = "unknown task (log file only)" if record is None else record.status
        exit_line = ""
        if record is not None and record.exit_code is not None:
            exit_line = f", exit code {record.exit_code}"
        header = f"[task {task_id}] status={status_line}{exit_line}, {size} bytes logged"
        if truncated:
            header += f" (showing last {tail} bytes)"
        body = text if text.strip() else "(no output yet)"
        return f"{header}\n{body}"


class TaskStopTool(BaseTool):
    name = "task_stop"
    description = (
        "Stop a background task: SIGTERM to the task's process group, "
        "escalating to SIGKILL after a short grace period."
    )
    parameters = {
        "task_id": {"type": "string", "description": "Background task handle"},
    }

    async def execute(self, **kwargs) -> str:
        task_id = str(kwargs.get("task_id", ""))
        if not task_id:
            return "Error: task_id is required"
        record = get_task_registry().get(task_id)
        if record is None:
            return f"Error: no such task: {task_id}"
        if record.proc is None or record.proc.returncode is not None:
            record.status = "stopped" if record.status == "running" else record.status
            return f"Task {task_id} already exited (status={record.status})"
        pgid = os.getpgid(record.proc.pid)
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(record.proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await record.proc.wait()
        record.status = "stopped"
        record.exit_code = record.proc.returncode
        record.finished_at = time.time()
        get_task_registry()._snapshot()
        logger.info("background task stopped task_id=%s", task_id)
        return f"Task {task_id} stopped (exit code {record.exit_code})."


class TaskListTool(BaseTool):
    name = "task_list"
    description = (
        "List background tasks started this session (terminal background=true): "
        "id, status, exit code, command."
    )
    parameters = {}

    async def execute(self, **kwargs) -> str:
        records = get_task_registry().list()
        if not records:
            return "No background tasks."
        lines = []
        for r in records:
            exit_info = f", exit {r.exit_code}" if r.exit_code is not None else ""
            lines.append(
                f"{r.task_id}  status={r.status}{exit_info}  cmd={r.command[:120]}"
            )
        return "\n".join(lines)
