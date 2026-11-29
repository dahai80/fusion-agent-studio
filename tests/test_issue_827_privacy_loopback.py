"""Privacy local-only loopback matching (issue #827).

Tests: _endpoint_is_loopback accepts localhost / 127.0.0.1 / ::1 spellings
as the same loopback endpoint; _enforce_privacy passes a model whose stored
base_url spells the host differently from default_base_url(); non-loopback
still fails closed.
"""

import os
import sys
from dataclasses import dataclass

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_runtime.subagent import (
    PRIVACY_LOCAL_ONLY,
    SubAgentRunner,
    SubAgentSpec,
    _endpoint_is_loopback,
)


@dataclass
class _FakeCfg:
    name: str
    base_url: str


@dataclass
class _FakeClient:
    base_url: str


class _FakeGateway:
    def __init__(self, models=None, default_model="", default_base=""):
        self._models = models or {}
        self.default_model = default_model
        self._default_client = _FakeClient(default_base) if default_base else None

    def get_model(self, name):
        return self._models.get(name)

    def route(self):
        if self.default_model and self._default_client:
            return _FakeCfg(self.default_model, self._default_client.base_url)
        return None


CLOUD = "https://api.cloud.example/v1"


def _runner(gateway):
    class RT:
        llm_gateway = gateway

    return SubAgentRunner.__new__(SubAgentRunner), RT()


class TestLoopbackHelper:
    def test_localhost_spellings_equal(self):
        assert _endpoint_is_loopback("http://localhost:11432/v1")
        assert _endpoint_is_loopback("http://127.0.0.1:11432/v1")
        assert _endpoint_is_loopback("http://[::1]:11432/v1")
        assert _endpoint_is_loopback("http://127.000.000.001:11432/v1") is False

    def test_other_loopback_ips(self):
        assert _endpoint_is_loopback("http://127.0.0.2:9/v1")
        assert _endpoint_is_loopback("http://::1:9/v1") is False

    def test_non_loopback_rejected(self):
        assert not _endpoint_is_loopback(CLOUD)
        assert not _endpoint_is_loopback("")
        assert not _endpoint_is_loopback("not a url")
        assert not _endpoint_is_loopback("http://localhost.evil.example/v1")


class TestEnforcePrivacySpellings:
    def test_config_127_spelling_passes(self, monkeypatch):
        # Issue repro: default_base_url() returns the localhost spelling,
        # stored model config carries 127.0.0.1 — must still count local.
        import server.fusion_mlx_client as fmc

        monkeypatch.setattr(fmc, "default_base_url", lambda: "http://localhost:11432/v1")
        runner, rt = _runner(
            _FakeGateway(models={"m-127": _FakeCfg("m-127", "http://127.0.0.1:11432/v1")})
        )
        runner.parent_runtime = rt
        spec = SubAgentSpec(name="w", task="t", privacy=PRIVACY_LOCAL_ONLY)
        assert runner._enforce_privacy(spec, "m-127") == "m-127"

    def test_default_client_localhost_when_env_127(self, monkeypatch):
        # Inverse repro: FUSION_GATEWAY_URL in 127.0.0.1 form, model config
        # carries the localhost spelling.
        import server.fusion_mlx_client as fmc

        monkeypatch.setattr(fmc, "default_base_url", lambda: "http://127.0.0.1:11432/v1")
        runner, rt = _runner(
            _FakeGateway(models={"m-loc": _FakeCfg("m-loc", "http://localhost:11432/v1")})
        )
        runner.parent_runtime = rt
        spec = SubAgentSpec(name="w", task="t", privacy=PRIVACY_LOCAL_ONLY)
        assert runner._enforce_privacy(spec, "m-loc") == "m-loc"

    def test_fallback_with_other_spelling_accepted(self, monkeypatch):
        import server.fusion_mlx_client as fmc

        monkeypatch.setattr(fmc, "default_base_url", lambda: "http://localhost:11432/v1")
        runner, rt = _runner(
            _FakeGateway(
                models={"cloud-1": _FakeCfg("cloud-1", CLOUD)},
                default_model="loc-1",
                default_base="http://127.0.0.1:11432/v1",
            )
        )
        runner.parent_runtime = rt
        spec = SubAgentSpec(name="w", task="t", privacy=PRIVACY_LOCAL_ONLY)
        assert runner._enforce_privacy(spec, "cloud-1") == "loc-1"

    def test_non_loopback_still_fails_closed(self):
        runner, rt = _runner(
            _FakeGateway(models={"cloud-1": _FakeCfg("cloud-1", CLOUD)})
        )
        runner.parent_runtime = rt
        spec = SubAgentSpec(name="w", task="t", privacy=PRIVACY_LOCAL_ONLY)
        try:
            runner._enforce_privacy(spec, "cloud-1")
            raise AssertionError("expected ValueError")
        except ValueError:
            pass
