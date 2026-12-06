"""#861: _app_version() must track pyproject even when installed metadata lags.

An editable install keeps the dist-info version from the last
`pip install -e .`; after a release bump (without reinstall) the old code
reported the stale metadata version in /health and broke the
version-consistency test. The fix: in-tree pyproject wins when present,
installed metadata is the fallback for non-editable deployments.
"""

from __future__ import annotations

import re
from pathlib import Path

from agent_runtime import api_server


def _declared_version() -> str:
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    return re.search(r'^version = "([^"]+)"', pyproject, re.MULTILINE).group(1)


def test_version_tracks_pyproject_despite_stale_metadata(monkeypatch):
    def _stale(dist: str) -> str:
        assert dist == "fusion-agent-studio"
        return "0.0.1-stale"

    monkeypatch.setattr("importlib.metadata.version", _stale)
    assert api_server._app_version() == _declared_version()


def test_version_falls_back_to_metadata_without_pyproject(monkeypatch, tmp_path):
    monkeypatch.setattr("importlib.metadata.version", lambda dist: "9.9.9")
    real_file = api_server.__file__
    api_server.__file__ = str(tmp_path / "pkg" / "api_server.py")
    try:
        assert api_server._app_version() == "9.9.9"
    finally:
        api_server.__file__ = real_file


def test_version_unknown_when_no_sources(monkeypatch, tmp_path):
    def _raise(dist: str) -> str:
        raise KeyError(dist)

    monkeypatch.setattr("importlib.metadata.version", _raise)
    real_file = api_server.__file__
    api_server.__file__ = str(tmp_path / "pkg" / "api_server.py")
    try:
        assert api_server._app_version() == "unknown"
    finally:
        api_server.__file__ = real_file


def test_health_version_matches_declared():
    from fastapi.testclient import TestClient

    from agent_runtime.api_server import app

    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["version"] == _declared_version()
