"""Issue #960: agent.create accepted an arbitrary lifecycle status ("active")
written by an external caller, and /v1/agents then served an entry outside the
documented draft/published/archived lifecycle — nightly-eval agent-studio-s26
regression. Create-time intake must validate status against the same lifecycle
AgentDefinition.validate enforces."""

import pytest

from agent_runtime.daemon_server import DaemonServer


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(fake_home / ".fusion-agent-studio"))
    d = DaemonServer(socket_path=str(tmp_path / "test.sock"))
    d._agents = {}
    d._agents_index_loaded = True
    yield d


async def _run(daemon, method, params=None):
    handler = daemon._get_handler(method)
    assert handler is not None, f"No handler for {method}"
    return await handler(params or {})


class TestAgentCreateStatusValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_status", ["active", "running", "enabled", ""])
    async def test_create_rejects_unknown_status(self, daemon, bad_status):
        result = await _run(
            daemon, "agent.create", {"name": "BadBot", "status": bad_status}
        )
        assert result["status"] == "error"
        assert "status" in result["message"].lower()
        assert "draft" in result["message"]
        assert "active" not in daemon._agents

    @pytest.mark.asyncio
    @pytest.mark.parametrize("good_status", ["draft", "published", "archived"])
    async def test_create_accepts_documented_lifecycle(self, daemon, good_status):
        result = await _run(
            daemon, "agent.create", {"name": f"Bot-{good_status}", "status": good_status}
        )
        assert "status" not in result or result["status"] != "error"
        assert result["manifest"]["status"] == good_status

    @pytest.mark.asyncio
    async def test_create_default_status_is_draft(self, daemon):
        result = await _run(daemon, "agent.create", {"name": "DefaultBot"})
        assert result["manifest"]["status"] == "draft"

    @pytest.mark.asyncio
    async def test_rejected_create_leaves_no_agent_dir(self, daemon, tmp_path):
        await _run(daemon, "agent.create", {"name": "GhostBot", "status": "active"})
        agents_root = tmp_path / "home" / ".fusion-agent-studio" / "agents"
        if agents_root.exists():
            names = {p.name for p in agents_root.iterdir()}
            assert "ghostbot" not in {n.lower() for n in names}
