# Issue #925: teams.status on an unregistered team that still has durable
# TaskStore work must report that work honestly (registered=false + durable
# counts) instead of spamming team_not_registered every poll cycle. Truly
# unknown teams keep the typed error.
from __future__ import annotations

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.task_store import (
    TASK_STATUS_PENDING,
    TASK_STATUS_RUNNING,
    Task,
    TaskStore,
)


async def _run(daemon, method, params=None):
    handler = daemon._get_handler(method)
    assert handler is not None, f"No handler for {method}"
    out = handler(params or {})
    if hasattr(out, "__await__"):
        return await out
    return out


@pytest.fixture
def daemon(tmp_path):
    ds = DaemonServer(
        socket_path=str(tmp_path / "test.sock"),
        store_path=str(tmp_path / "store.db"),
    )
    ds._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
    return ds


@pytest.mark.asyncio
async def test_teams_status_unregistered_with_durable_work_reports_counts(daemon):
    store = daemon._get_task_store()
    for i, status in enumerate(
        [TASK_STATUS_PENDING, TASK_STATUS_PENDING, TASK_STATUS_RUNNING]
    ):
        store.submit(Task(task_id=f"t{i}", title=f"job {i}", team="default", status=status))

    res = await _run(daemon, "teams.status", {"team": "default"})

    assert res["status"] == "ok"
    assert res["team"] == "default"
    assert res["registered"] is False
    durable = res["durable_tasks"]
    assert durable["pending"] == 2
    assert durable["running"] == 1
    assert durable["total"] == 3


@pytest.mark.asyncio
async def test_teams_status_unknown_team_keeps_typed_error(daemon):
    res = await _run(daemon, "teams.status", {"team": "ghost-team"})

    assert res.get("status") == "error"
    assert res.get("reason_code") == "team_not_registered"


@pytest.mark.asyncio
async def test_teams_status_registered_team_unchanged(daemon):
    await _run(daemon, "teams.register", {"definition": _definition()})

    res = await _run(daemon, "teams.status", {"team": "pair"})

    assert res["status"] == "ok"
    assert res["team"] == "pair"
    assert res.get("registered", True) is True


def _definition():
    return {
        "name": "pair",
        "namespace_key": "team:pair",
        "lead_budget_tokens": 100000,
        "members": [
            {
                "name": "dev",
                "role": "engineer",
                "system_prompt": "build it",
                "model": "",
                "tool_allowlist": ["file_read"],
            }
        ],
    }
