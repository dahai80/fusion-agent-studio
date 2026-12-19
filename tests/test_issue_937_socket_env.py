import os

from agent_runtime.daemon_server import SOCKET_PATH, _resolve_socket_path


def test_explicit_socket_env_wins_over_default(monkeypatch, tmp_path):
    monkeypatch.delenv("FUSION_SOCKET_DIR", raising=False)
    explicit = str(tmp_path / "custom.sock")
    monkeypatch.setenv("FUSION_STUDIO_SOCKET", explicit)
    assert _resolve_socket_path() == explicit


def test_explicit_socket_env_wins_over_socket_dir(monkeypatch, tmp_path):
    d = str(tmp_path / "dirsock")
    explicit = str(tmp_path / "custom.sock")
    monkeypatch.setenv("FUSION_SOCKET_DIR", d)
    monkeypatch.setenv("FUSION_STUDIO_SOCKET", explicit)
    assert _resolve_socket_path() == explicit


def test_blank_explicit_socket_env_falls_back(monkeypatch, tmp_path):
    d = str(tmp_path / "dirsock2")
    monkeypatch.setenv("FUSION_SOCKET_DIR", d)
    monkeypatch.setenv("FUSION_STUDIO_SOCKET", "   ")
    assert _resolve_socket_path() == os.path.join(d, "fusion-studio.sock")


def test_socket_dir_still_works_without_explicit_env(monkeypatch, tmp_path):
    d = str(tmp_path / "dirsock3")
    monkeypatch.setenv("FUSION_SOCKET_DIR", d)
    monkeypatch.delenv("FUSION_STUDIO_SOCKET", raising=False)
    assert _resolve_socket_path() == os.path.join(d, "fusion-studio.sock")


def test_no_env_keeps_default(monkeypatch):
    monkeypatch.delenv("FUSION_SOCKET_DIR", raising=False)
    monkeypatch.delenv("FUSION_STUDIO_SOCKET", raising=False)
    assert _resolve_socket_path() == SOCKET_PATH
