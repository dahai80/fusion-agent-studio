"""Issue #866 follow-up: members alternating between sandboxed dispatches
(workspace at /workspace) and local dispatches (no /workspace) burned a
410k-token attempt re-probing dead container-convention paths. Local
backend remaps /workspace to the session workspace; every member context
carries deterministic environment facts."""

import re

from tools.terminal_tools import _CONTAINER_WS_PATTERN, _remap_container_workspace


def _sub(pattern: re.Pattern, root: str, text: str) -> str:
    return pattern.sub(root, text)


def test_remap_maps_workspace_to_explicit_workdir():
    cmd, wd = _remap_container_workspace(
        "tail -c 500 /workspace/bench_runs/run.log", "/Users/x/ws/team-a"
    )
    assert "/workspace" not in cmd
    assert "/Users/x/ws/team-a/bench_runs/run.log" in cmd
    assert wd == "/Users/x/ws/team-a"


def test_remap_without_workdir_uses_workspace_root():
    cmd, wd = _remap_container_workspace("cat /workspace/NOTES.md", "")
    assert not re.search(r"(?<![\w:/])/workspace", cmd)
    assert cmd.endswith("/NOTES.md")
    assert wd == ""


def test_remap_leaves_urls_alone():
    cmd, _ = _remap_container_workspace(
        "curl http://127.0.0.1:8080/workspace/list", "/Users/x/ws/team-a"
    )
    assert "http://127.0.0.1:8080/workspace/list" in cmd


def test_remap_workdir_container_form():
    cmd, wd = _remap_container_workspace("ls", "/workspace")
    assert wd != "/workspace"


def test_remap_plain_host_command_untouched():
    original = "tail -c 300 /Users/x/ws/team-a/bench_runs/run.log; uname -a"
    cmd, wd = _remap_container_workspace(original, "/Users/x/ws/team-a")
    assert cmd == original


def test_container_ws_pattern_word_boundary():
    root = "/host/ws"
    assert _sub(_CONTAINER_WS_PATTERN, root, "/workspace/a") == "/host/ws/a"
    assert _sub(_CONTAINER_WS_PATTERN, root, "x/workspace/a") == "x/workspace/a"
    assert _sub(_CONTAINER_WS_PATTERN, root, "see /workspace note") == "see /host/ws note"


def test_member_environment_facts_carries_host_root():
    from agent_runtime.dispatchers.teams import member_environment_facts

    facts = member_environment_facts()
    assert "/workspace does not exist" in facts
    assert ".fusion-agent-studio" in facts
    assert "never probe the environment" in facts
