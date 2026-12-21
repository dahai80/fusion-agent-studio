# Issue #946: the harness spend ledger (lead-path charges) must survive
# daemon restarts. restore_into() guarded the harness ledger restore on
# `hasattr(type(team_rt), "_member_spent")` — but TeamRuntime defines
# _member_spent only in __init__, so the class-attr guard was always
# False and the harness ledger silently reset to zero on every restart.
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


def test_harness_spend_survives_restart(tmp_path):
    daemon = _daemon(tmp_path, "a")
    res = _call(daemon, "teams.register", {"definition": _definition()})
    assert res["status"] == "ok", res
    team_rt = daemon._get_runtime().teams_registry["pair"]
    team_rt._member_spent["worker-a"] = 672580
    dispatcher = daemon._get_handler("teams.spend").__self__
    dispatcher._persist_team("pair")

    fresh = _daemon(tmp_path, "b")
    res = _call(fresh, "teams.list", {})
    assert res["status"] == "ok", res
    fresh_rt = fresh._get_runtime().teams_registry["pair"]
    assert fresh_rt._member_spent.get("worker-a") == 672580


def test_harness_and_dispatcher_ledgers_max_merge_after_restart(tmp_path):
    daemon = _daemon(tmp_path, "a")
    _call(daemon, "teams.register", {"definition": _definition()})
    dispatcher = daemon._get_handler("teams.spend").__self__
    dispatcher._spend_ledger()[("pair", "worker-a")] = 5000
    dispatcher._spend_ledger()[("pair", "worker-b")] = 100
    team_rt = daemon._get_runtime().teams_registry["pair"]
    team_rt._member_spent["worker-b"] = 900
    dispatcher._persist_team("pair")

    fresh = _daemon(tmp_path, "b")
    _call(fresh, "teams.list", {})
    spend = _call(fresh, "teams.spend", {"team": "pair"})
    assert spend["status"] == "ok", spend
    assert spend["spend"].get("worker-a") == 5000
    assert spend["spend"].get("worker-b") == 900


def test_restart_without_spend_file_keeps_zero(tmp_path):
    daemon = _daemon(tmp_path, "a")
    _call(daemon, "teams.register", {"definition": _definition()})
    fresh = _daemon(tmp_path, "b")
    _call(fresh, "teams.list", {})
    spend = _call(fresh, "teams.spend", {"team": "pair"})
    assert spend["status"] == "ok", spend
    assert spend["spend"] == {}
