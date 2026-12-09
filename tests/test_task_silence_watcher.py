# TaskSilenceWatcher regression tests (attempt-17 2026-12-09 incident):
# loop-healthy task orphan on a lost-wakeup future hung a member dispatch
# 70+ min undetected; the watcher must dump tasks whose await stack stops
# changing, and stay quiet while stacks keep moving.
#
# Deterministic design: _check() is driven directly instead of relying on
# wall-clock sampling of alternating awaits (sampling aliasing made the
# timing-based variant flaky).
from __future__ import annotations

import asyncio
import logging

from agent_runtime.loop_watchdog import (
    TaskSilenceWatcher,
    silence_dump_enabled,
    silence_threshold,
)


def test_env_toggles():
    import os

    old = os.environ.get("FUSION_TASK_SILENCE_DUMP")
    old_thr = os.environ.get("FUSION_TASK_SILENCE_THRESHOLD")
    try:
        os.environ["FUSION_TASK_SILENCE_DUMP"] = "0"
        assert not silence_dump_enabled()
        os.environ["FUSION_TASK_SILENCE_DUMP"] = "1"
        assert silence_dump_enabled()
        os.environ["FUSION_TASK_SILENCE_THRESHOLD"] = "60"
        assert silence_threshold() == 60.0
        os.environ["FUSION_TASK_SILENCE_THRESHOLD"] = "bogus"
        assert silence_threshold() > 0
        os.environ["FUSION_TASK_SILENCE_THRESHOLD"] = "-1"
        assert silence_threshold() > 0
    finally:
        if old is None:
            os.environ.pop("FUSION_TASK_SILENCE_DUMP", None)
        else:
            os.environ["FUSION_TASK_SILENCE_DUMP"] = old
        if old_thr is None:
            os.environ.pop("FUSION_TASK_SILENCE_THRESHOLD", None)
        else:
            os.environ["FUSION_TASK_SILENCE_THRESHOLD"] = old_thr


async def test_silent_task_dumped_once_with_live_stack(caplog):
    # never auto-fire: check_interval larger than the test duration; _check
    # is invoked explicitly for deterministic passes
    watcher = TaskSilenceWatcher(threshold=10.0, check_interval=3600)
    hang = asyncio.Event()  # never set — the lost-wakeup shape
    task = asyncio.create_task(hang.wait())
    task.set_name("orphaned-member-dispatch")
    await asyncio.sleep(0)  # let the task reach its await point

    watcher._check()
    entry = watcher._seen.get(id(task))
    assert entry is not None and entry[2] is False, "first pass must register the task"

    with caplog.at_level(logging.ERROR, logger="agent_runtime.loop_watchdog"):
        # age the entry past the threshold, then re-check
        entry[1] -= watcher.threshold + 1
        watcher._check()
        assert "task SILENT" in caplog.text
        assert "orphaned-member-dispatch" in caplog.text
        assert "Event.wait" in caplog.text
        # one-shot: the identical stack must not dump again
        watcher._check()
        assert caplog.text.count("task orphaned-member-dispatch") == 1

    hang.set()
    await task
    watcher._check()
    assert id(task) not in watcher._seen, "finished task entry must be dropped"
    watcher.stop()


async def test_stack_change_resets_and_active_tasks_stay_quiet(caplog):
    watcher = TaskSilenceWatcher(threshold=10.0, check_interval=3600)
    phase1 = asyncio.Event()
    phase2 = asyncio.Event()
    moved = asyncio.Event()

    async def _moves():
        await phase1.wait()
        # signal BEFORE suspending on the second await: when `moved` fires,
        # this task is guaranteed to be parked on phase2.wait() — the fixed
        # 3x sleep(0) handshake raced under CI load and left the task parked
        # on phase1.wait(), so a later phase2.set() was missed and the
        # trailing await hung past the 120s pytest-timeout.
        moved.set()
        await phase2.wait()

    task = asyncio.create_task(_moves())
    task.set_name("active-member-dispatch")
    await asyncio.sleep(0)

    with caplog.at_level(logging.ERROR, logger="agent_runtime.loop_watchdog"):
        watcher._check()
        entry = watcher._seen[id(task)]
        entry[1] -= watcher.threshold + 1  # old enough to dump...
        # ...but the task moves to a different await first
        phase1.set()
        await asyncio.wait_for(moved.wait(), 5)
        watcher._check()
        assert "active-member-dispatch" not in caplog.text, (
            "stack change must reset the silence clock instead of dumping"
        )
        assert entry[2] is False and entry[1] >= 0

    phase2.set()
    await asyncio.wait_for(task, 5)
    watcher.stop()
