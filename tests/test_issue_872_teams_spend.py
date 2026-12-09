# Issue #872: teams.spend exposes the per-member cumulative token spend
# ledger (#859) read-only. Straight from _spend_ledger(), no recomputation.
from __future__ import annotations

import pytest

from agent_runtime.daemon_server import DaemonServer
from tests.test_issue_707_teams_dispatcher import _definition, _runtime


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"),
        store_path=str(tmp_path / "store.db"),
    )


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


async def _run(daemon, method, params=None):
    handler = daemon._get_handler(method)
    assert handler is not None, f"No handler for {method}"
    out = handler(params or {})
    if hasattr(out, "__await__"):
        return await out
    return out


class TestTeamsSpend:
    async def test_dispatch_table_registered(self, daemon):
        handler = daemon._get_handler("teams.spend")
        assert handler is not None

    async def test_unknown_team_structured_error(self, daemon, _home):
        rt, _client = _runtime()
        daemon._get_runtime = lambda: rt
        res = await _run(daemon, "teams.spend", {"team": "nope"})
        assert res["status"] == "error"
        assert "not registered" in res["message"]

    async def test_empty_ledger_returns_zero_map(self, daemon, _home):
        rt, _client = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        res = await _run(daemon, "teams.spend", {"team": "pair"})
        assert res["status"] == "ok"
        assert res["team"] == "pair"
        assert res["spend"] == {}

    async def test_ledger_rows_surface_per_member(self, daemon, _home):
        rt, _client = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        # Find the dispatcher and seed the ledger the way dispatch does.
        dispatcher = None
        for sd in daemon._sub_dispatchers:
            if hasattr(sd, "_spend_ledger"):
                dispatcher = sd
                break
        assert dispatcher is not None
        dispatcher._spend_ledger()[("pair", "worker-a")] = 12345
        dispatcher._spend_ledger()[("pair", "worker-b")] = 6789
        dispatcher._spend_ledger()[("other", "worker-a")] = 999
        res = await _run(daemon, "teams.spend", {"team": "pair"})
        assert res["status"] == "ok"
        assert res["spend"] == {"worker-a": 12345, "worker-b": 6789}

    async def test_read_only_never_mutates_ledger(self, daemon, _home):
        rt, _client = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        dispatcher = next(sd for sd in daemon._sub_dispatchers if hasattr(sd, "_spend_ledger"))
        dispatcher._spend_ledger()[("pair", "worker-a")] = 42
        await _run(daemon, "teams.spend", {"team": "pair"})
        assert dispatcher._spend_ledger() == {("pair", "worker-a"): 42}
