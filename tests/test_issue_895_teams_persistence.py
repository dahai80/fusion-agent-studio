# Issue #895: the teams registry must survive daemon restarts. Every
# mutating teams.* RPC flushes a per-team snapshot under
# <studio_home>/teams-state/; a fresh daemon instance rebuilds the registry
# from disk without any bootstrap replay. Persistence failures refuse
# mutations with a visible error instead of silently degrading to
# memory-only.
from __future__ import annotations

import pytest

from agent_runtime.daemon_server import DaemonServer
from tests.test_issue_707_teams_dispatcher import _definition, _run


def _call(daemon, method, params):
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_run(daemon, method, params))
    finally:
        loop.close()


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


def _daemon(tmp_path, name):
    return DaemonServer(
        socket_path=str(tmp_path / f"{name}.sock"), store_path=str(tmp_path / f"{name}.db")
    )


def _register_and_work(daemon):
    res = _call(daemon, "teams.register", {"definition": _definition()})
    assert res["status"] == "ok", res
    team = "pair"
    task_id = _call(daemon, "teams.add_task", {"team": team, "title": "ship it"})
    return res, task_id


class TestRestartSurvival:
    def test_register_task_spend_wakeup_survive_restart(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        _register_and_work(daemon)
        task_id = _call(daemon, "teams.add_task", {"team": "pair", "title": "second"})[
            "task_id"
        ]
        _call(
            daemon,
            "teams.transition",
            {"team": "pair", "task_id": task_id, "status": "in_progress"},
        )
        dispatcher = daemon._get_handler("teams.spend").__self__
        dispatcher._spend_ledger()[("pair", "worker-a")] = 12345
        team_rt = daemon._get_runtime().teams_registry["pair"]
        if hasattr(type(team_rt), "_member_spent"):
            team_rt._member_spent["worker-b"] = 777
        # flush a snapshot including the manual ledger edits above
        dispatcher._persist_team("pair")

        fresh = _daemon(tmp_path, "b")
        res = _call(fresh, "teams.list", {})
        assert res["status"] == "ok", res
        names = [t["name"] for t in res["teams"]]
        assert "pair" in names, "team must be restored from disk, not memory"

        fresh_rt = fresh._get_runtime().teams_registry["pair"]
        tasks = {t.title: t for t in fresh_rt._tasks.values()}
        assert set(tasks) == {"ship it", "second"}
        assert tasks["second"].status == "in_progress"

        spend = _call(fresh, "teams.spend", {"team": "pair"})
        assert spend["status"] == "ok", spend
        assert spend["spend"].get("worker-a") == 12345
        if hasattr(type(fresh_rt), "_member_spent"):
            assert fresh_rt._member_spent.get("worker-b") == 777

    def test_wakeup_rules_survive_restart(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        _register_and_work(daemon)
        task_id = _call(daemon, "teams.add_task", {"team": "pair", "title": "wait"})[
            "task_id"
        ]
        res = _call(
            daemon,
            "teams.wakeup_create",
            {"team": "pair", "task_id": task_id, "rule": {"kind": "at", "at": 9_999_999_999}},
        )
        assert res["status"] == "ok", res

        fresh = _daemon(tmp_path, "b")
        _call(fresh, "teams.list", {})  # triggers lazy restore
        fresh_rt = fresh._get_runtime().teams_registry["pair"]
        task = fresh_rt._tasks[task_id]
        rules = task.metadata.get("wakeups") or []
        assert rules and rules[0]["kind"] == "at", "wakeup rules must survive restart"

    def test_restart_does_not_duplicate_tasks(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        _register_and_work(daemon)
        fresh = _daemon(tmp_path, "b")
        res = _call(fresh, "teams.list", {})
        assert res["status"] == "ok"
        # replay-based recovery is the banned pattern: a second daemon boot
        # over the same home must not re-run register/add_task side effects
        fresh2 = _daemon(tmp_path, "c")
        res2 = _call(fresh2, "teams.list", {})
        count = len(fresh2._get_runtime().teams_registry["pair"]._tasks)
        assert res2["status"] == "ok"
        assert count == 1, "restore must load the snapshot exactly once"


class TestFailVisible:
    def test_persistence_init_failure_refuses_mutations(self, tmp_path, monkeypatch):
        daemon = _daemon(tmp_path, "a")
        dispatcher = daemon._get_handler("teams.spend").__self__
        persistence = dispatcher._persistence()
        persistence.failed = True
        res = _call(daemon, "teams.add_task", {"team": "nope", "title": "x"})
        assert res.get("status") == "error", res
        assert res.get("reason_code") == "teams_persistence_failed", res

    def test_read_handlers_still_work_when_persistence_down(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        _register_and_work(daemon)
        dispatcher = daemon._get_handler("teams.spend").__self__
        dispatcher._persistence().failed = True
        res = _call(daemon, "teams.list", {})
        assert res["status"] == "ok", res
        assert [t["name"] for t in res["teams"]] == ["pair"]

    def test_disband_removes_persisted_state(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        _register_and_work(daemon)
        dispatcher = daemon._get_handler("teams.spend").__self__
        assert dispatcher._persistence().team_dir("pair").exists()
        res = _call(daemon, "teams.disband", {"team": "pair"})
        assert res["status"] == "ok", res
        assert not dispatcher._persistence().team_dir("pair").exists()

        fresh = _daemon(tmp_path, "b")
        res = _call(fresh, "teams.list", {})
        assert res["status"] == "ok"
        assert "pair" not in [t["name"] for t in res["teams"]]
