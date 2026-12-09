"""#633: event-loop stall watchdog.

The daemon serves UDS RPC, cluster API (11457) and HTTP (11442) from ONE
asyncio loop. A sync call that blocks that loop (file IO, subprocess, lock
wait) wedges every surface at once — ports stay LISTENING but nothing is
serviced, and historically there was no trace left (issue #633 incident
2026-11-07: /health hung 18s+, registry heartbeat gaps, SIGTERM delivered
~50s late, zero diagnostics).

This watchdog runs in a plain thread and pokes the loop every
``check_interval`` via ``call_soon_threadsafe``. If the poke is not serviced
within ``stall_threshold`` the loop is stalled; the thread then dumps to
stderr (1) every thread's current stack — which shows the exact sync call
the loop is blocked in — and (2) every asyncio task's stack, without
needing root (py-spy/sample were unavailable on the incident host).

Env: FUSION_LOOP_WATCHDOG=0 disables; FUSION_LOOP_WATCHDOG_THRESHOLD (float
seconds, default 30) tunes detection latency. Dumps repeat every threshold
while the stall persists, and a recovery line is logged when beats resume.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import threading
import time
import traceback

logger = logging.getLogger(__name__)

DEFAULT_STALL_THRESHOLD = 30.0
DEFAULT_CHECK_INTERVAL = 5.0

# Task-level silence watcher: complement to the loop watchdog below. The
# watchdog fires when the LOOP is blocked; the opposite failure — loop healthy
# while a task is orphaned on a future whose wakeup was lost (attempt-17
# incident 2026-12-09: a member dispatch hung 70+ min on an idle kevent loop,
# no pending timer, no thread blocked — invisible to py-spy, sample, and the
# #633 watchdog) — needs the task stacks themselves. The watcher snapshots
# every pending task's await stack on an interval; a task whose stack is
# byte-identical for longer than the threshold gets a one-shot ERROR dump.
# Threshold must exceed the longest legitimate single await (LLM deadline
# 900s, terminal sleep-poll 600s), so the default is 1800s.
DEFAULT_SILENCE_THRESHOLD = 1800.0


def watchdog_enabled() -> bool:
    return os.environ.get("FUSION_LOOP_WATCHDOG", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )


def stall_threshold() -> float:
    raw = os.environ.get("FUSION_LOOP_WATCHDOG_THRESHOLD", "")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_STALL_THRESHOLD
    if val <= 0:
        return DEFAULT_STALL_THRESHOLD
    return val


def silence_dump_enabled() -> bool:
    return os.environ.get("FUSION_TASK_SILENCE_DUMP", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )


def silence_threshold() -> float:
    raw = os.environ.get("FUSION_TASK_SILENCE_THRESHOLD", "")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_SILENCE_THRESHOLD
    if val <= 0:
        return DEFAULT_SILENCE_THRESHOLD
    return val


def _render_task_stack(task: asyncio.Task) -> str:
    # deterministic render of a pending task's await stack — used both as the
    # change-detection signature and as the human-readable dump body
    buf = io.StringIO()
    buf.write("task %s coro=%s\n" % (task.get_name(), task.get_coro()))
    for frame in task.get_stack():
        buf.write(
            "  File %s:%d in %s\n"
            % (frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name)
        )
        try:
            buf.write("    %s\n" % frame.f_code.co_names[:8])
        except Exception:
            pass
    return buf.getvalue()


class LoopWatchdog:
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        threshold: float | None = None,
        check_interval: float = DEFAULT_CHECK_INTERVAL,
    ):
        self.loop = loop
        self.threshold = threshold if threshold is not None else stall_threshold()
        self.check_interval = check_interval
        self._beat = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._stalled = False
        self._last_beat_ts = time.monotonic()
        # watchdog is constructed on the loop thread (run_forever) — record it
        # so dumps can label which blocked stack is the loop's
        self.loop_thread_id = threading.get_ident()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="fusion-loop-watchdog", daemon=True)
        self._thread.start()
        logger.info(
            "loop watchdog started (threshold=%.1fs check=%.1fs)",
            self.threshold,
            self.check_interval,
        )

    def stop(self) -> None:
        self._stop.set()
        self._beat.set()
        if self._thread is not None:
            self._thread.join(timeout=self.threshold + self.check_interval + 5.0)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            self._beat.clear()
            try:
                self.loop.call_soon_threadsafe(self._on_beat)
            except RuntimeError:
                # loop closed during shutdown — normal exit path
                break
            if self._beat.wait(self.threshold):
                if self._stalled:
                    stalled_for = time.monotonic() - self._last_beat_ts
                    logger.warning("event loop resumed after stall of %.1fs", stalled_for)
                    self._stalled = False
                self._last_beat_ts = time.monotonic()
            else:
                self._stalled = True
                self._dump()
            # pace the poke loop; repeat dumps fall out of wait(timeout) timing
            self._stop.wait(self.check_interval)

    def _on_beat(self) -> None:
        self._beat.set()

    def _dump(self) -> None:
        try:
            text = self._render_dump()
        except Exception as e:
            logger.error("loop watchdog dump failed: %s", type(e).__name__)
            return
        logger.error("%s", text)

    def _render_dump(self) -> str:
        buf = io.StringIO()
        buf.write(
            "#633 event loop STALLED: no beat serviced for >%.1fs; dumping "
            "thread + task stacks for diagnosis\n" % self.threshold
        )
        loop_tid = self.loop_thread_id
        try:
            frames = sys._current_frames()
        except Exception:
            frames = {}
        for tid, frame in frames.items():
            label = "LOOP THREAD" if tid == loop_tid else f"thread tid={tid}"
            buf.write(f"--- {label} current stack ---\n")
            for line in traceback.format_stack(frame):
                buf.write(line)
        try:
            tasks = asyncio.all_tasks(self.loop)
        except RuntimeError:
            tasks = []
        for task in tasks:
            buf.write(f"--- task {task.get_name()} ---\n")
            try:
                task.print_stack(file=buf)
            except Exception as e:
                buf.write(f"(print_stack failed: {type(e).__name__})\n")
        return buf.getvalue()


class TaskSilenceWatcher:
    # Runs ON the loop (a plain asyncio task): if the loop wedges, the #633
    # watchdog covers it; this watcher only needs the loop alive.
    def __init__(
        self,
        threshold: float | None = None,
        check_interval: float | None = None,
    ):
        self.threshold = threshold if threshold is not None else silence_threshold()
        interval = (
            check_interval
            if check_interval is not None
            else max(30.0, min(300.0, self.threshold / 6.0))
        )
        self.check_interval = interval
        self._task: asyncio.Task | None = None
        # task id -> [signature, first_seen_ts, reported]
        self._seen: dict[int, list] = {}

    def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.get_running_loop().create_task(self._run())
        self._task.set_name("fusion-task-silence-watcher")
        logger.info(
            "task silence watcher started (threshold=%.0fs check=%.0fs)",
            self.threshold,
            self.check_interval,
        )

    def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.check_interval)
                self._check()
            except asyncio.CancelledError:
                return
            except Exception as e:
                # a watcher failure must never take the loop down
                logger.error("task silence watcher pass failed: %s", type(e).__name__)

    def _check(self) -> None:
        now = time.monotonic()
        live_ids = set()
        for task in asyncio.all_tasks():
            if task is self._task or task.done():
                continue
            live_ids.add(id(task))
            sig = _render_task_stack(task)
            entry = self._seen.get(id(task))
            if entry is None:
                self._seen[id(task)] = [sig, now, False]
                continue
            if sig != entry[0]:
                entry[0] = sig
                entry[1] = now
                entry[2] = False
                continue
            if now - entry[1] >= self.threshold and not entry[2]:
                entry[2] = True
                logger.error(
                    "task SILENT for %.0fs (await stack unchanged; possible lost "
                    "wakeup on an orphaned future) — dumping stack:\n%s",
                    now - entry[1],
                    sig,
                )
        for stale in [tid for tid in self._seen if tid not in live_ids]:
            del self._seen[stale]
