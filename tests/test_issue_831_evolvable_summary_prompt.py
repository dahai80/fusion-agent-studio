"""Issue #831: FUSION_COMPACTION_SUMMARY_INSTRUCTIONS wires into the
studio Compactor config. Unset = default CompactionConfig, zero change."""


from agent_runtime.daemon_server import DaemonServer


def _daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "t.sock"),
        store_path=str(tmp_path / "store.db"),
    )


def test_default_config_has_no_summary_instructions(tmp_path, monkeypatch):
    monkeypatch.delenv("FUSION_COMPACTION_SUMMARY_INSTRUCTIONS", raising=False)
    daemon = _daemon(tmp_path)
    daemon._get_runtime()
    assert daemon._runtime.compactor is not None
    assert daemon._runtime.compactor.config.summary_instructions is None


def test_env_var_wires_summary_instructions(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "FUSION_COMPACTION_SUMMARY_INSTRUCTIONS",
        "Copy every TASK_MARKER_ token and pinned rule verbatim.",
    )
    daemon = _daemon(tmp_path)
    daemon._get_runtime()
    assert (
        daemon._runtime.compactor.config.summary_instructions
        == "Copy every TASK_MARKER_ token and pinned rule verbatim."
    )


def test_empty_env_var_falls_back_to_default(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COMPACTION_SUMMARY_INSTRUCTIONS", "")
    daemon = _daemon(tmp_path)
    daemon._get_runtime()
    assert daemon._runtime.compactor.config.summary_instructions is None


def test_pin_allows_harness_035():
    import importlib.metadata


    reqs = importlib.metadata.requires("fusion-agent-studio") or []
    harness = [r for r in reqs if r.startswith("fusion-harness")]
    assert harness, "fusion-harness requirement missing"
    assert "0.35" in harness[0], "pin must allow harness 0.35: %s" % harness[0]
