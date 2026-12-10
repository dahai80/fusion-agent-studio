# Teams hardening batch (#854/#855/#856/#858/#860/#862/#863):
# - member max_turns + auto_compact_window passthrough into the kernel TeamMember
# - SubAgentSpec / AgentDefinition default compaction window ON (24000, 0 opts out)
# - kernel agent_fn: a partial turn-cap run raises instead of completing the task
# - FusionMLXClient fills an empty model from client default_model (#856)
# - daemon attach: resolved default (+ env override) lands on the client
# - teams.list tolerates tuple-key lead registry entries (#855)
# - lead verdict prompt carries member roles (#860)
from __future__ import annotations

import inspect
import json

import httpx
import pytest
from fusion_harness.subagent import SubagentSpec

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.kernel_wiring import make_studio_agent_fn
from agent_runtime.subagent import SubAgentSpec
from agent_runtime.subagent_defs import AgentDefinition
from server.fusion_mlx_client import FusionMLXClient
from tests.test_issue_707_teams_dispatcher import _definition, _run, _runtime


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


def _kernel_member_fields() -> set:
    # Kernel TeamMember carries max_turns/auto_compact_window only on
    # releases newer than the 0.41 PyPI pin; the dispatcher feature-detects.
    from fusion_harness.team_runtime import TeamMember

    return set(inspect.signature(TeamMember).parameters)


def _kernel_has_member_ledger() -> bool:
    # Issue #878 dual-ledger merge reads TeamRuntime._member_spent /
    # member_spend(), added to fusion-harness after the 0.41 PyPI pin.
    # The dispatcher feature-detects; these tests skip on older kernels.
    from fusion_harness.team_runtime import TeamRuntime

    return hasattr(TeamRuntime, "_member_spent") and hasattr(TeamRuntime, "member_spend")


_requires_member_ledger = pytest.mark.skipif(
    not _kernel_has_member_ledger(),
    reason="fusion-harness TeamRuntime lacks _member_spent (pre-0.42 pin)",
)


class TestMemberSpecPassthrough:
    async def test_member_max_turns_passthrough(self, daemon):
        fields = _kernel_member_fields()
        rt, _ = _runtime()
        daemon._get_runtime = lambda: rt
        d = _definition()
        d["members"][0]["max_turns"] = 60
        res = await _run(daemon, "teams.register", {"definition": d})
        assert res["status"] == "ok", res
        members = {m.name: m for m in rt.teams_registry["pair"].definition.members}
        if "max_turns" in fields:
            assert members["worker-a"].max_turns == 60
            assert members["worker-b"].max_turns == 20
        else:
            assert res["status"] == "ok"

    async def test_member_auto_compact_window_default_and_optout(self, daemon):
        fields = _kernel_member_fields()
        rt, _ = _runtime()
        daemon._get_runtime = lambda: rt
        d = _definition()
        d["members"][0]["auto_compact_window"] = 0
        res = await _run(daemon, "teams.register", {"definition": d})
        assert res["status"] == "ok", res
        members = {m.name: m for m in rt.teams_registry["pair"].definition.members}
        if "auto_compact_window" in fields:
            assert members["worker-a"].auto_compact_window == 0
            assert members["worker-b"].auto_compact_window == 24000
        else:
            assert res["status"] == "ok"


class TestCompactionDefaults:
    def test_subagent_spec_default_window_on(self):
        assert SubAgentSpec(name="n", task="t").auto_compact_window == 24000

    def test_subagent_spec_explicit_zero_opts_out(self):
        assert SubAgentSpec.from_dict({"auto_compact_window": 0}).auto_compact_window == 0

    def test_agent_definition_default_window_on(self):
        d = AgentDefinition.from_dict({"name": "a", "description": "d"})
        assert d.auto_compact_window == 24000

    def test_agent_definition_explicit_zero_opts_out(self):
        d = AgentDefinition.from_dict(
            {"name": "a", "description": "d", "autoCompactWindow": 0}
        )
        assert d.auto_compact_window == 0


class TestPartialRunContract:
    async def test_partial_run_raises_instead_of_completing(self):
        class _Report:
            ok = True
            partial = True
            report = "tried what I could"
            tokens_used = 238151
            error = ""

        class _Runner:
            async def run(self, sspec):
                return _Report()

        class _Rt:
            subagent_runner = _Runner()

        class _Session:
            def record_turn(self, tokens):
                return "ok"

        agent_fn = make_studio_agent_fn(_Rt())
        spec = SubagentSpec(name="w", prompt="p", max_turns=8, budget_tokens=5000)
        with pytest.raises(RuntimeError, match="turn cap"):
            await agent_fn(spec, session=_Session())

    async def test_non_partial_completed_run_still_returns_report(self):
        class _Report:
            ok = True
            partial = False
            report = "done"
            tokens_used = 10
            error = ""

        class _Runner:
            async def run(self, sspec):
                return _Report()

        class _Rt:
            subagent_runner = _Runner()

        class _Session:
            def record_turn(self, tokens):
                return "ok"

        agent_fn = make_studio_agent_fn(_Rt())
        spec = SubagentSpec(name="w", prompt="p", max_turns=8, budget_tokens=5000)
        text = await agent_fn(spec, session=_Session())
        assert text == "done"

    async def test_partial_run_charges_tokens_before_raising(self):
        # Issue #878: a turn-cap partial run must charge the harness session
        # before raising, or the per-member budget gate (#859) and the
        # teams.spend ledger (#872) never see the wasted tokens.
        class _Report:
            ok = True
            partial = True
            report = "tried what I could"
            tokens_used = 664031
            error = ""

        class _Runner:
            async def run(self, sspec):
                return _Report()

        class _Rt:
            subagent_runner = _Runner()

        charged: list[int] = []

        class _Session:
            def record_turn(self, tokens):
                charged.append(tokens)
                return "ok"

        agent_fn = make_studio_agent_fn(_Rt())
        spec = SubagentSpec(name="w", prompt="p", max_turns=8, budget_tokens=5000)
        with pytest.raises(RuntimeError, match="turn cap"):
            await agent_fn(spec, session=_Session())
        assert charged == [664031]

    async def test_failed_run_charges_tokens_before_raising(self):
        # Issue #878: a failed run (report.ok=False) must also charge — dead
        # runs are exactly the spend the budget gate exists to catch.
        class _Report:
            ok = False
            partial = False
            report = ""
            tokens_used = 15000
            error = "boom"

        class _Runner:
            async def run(self, sspec):
                return _Report()

        class _Rt:
            subagent_runner = _Runner()

        charged: list[int] = []

        class _Session:
            def record_turn(self, tokens):
                charged.append(tokens)
                return "ok"

        agent_fn = make_studio_agent_fn(_Rt())
        spec = SubagentSpec(name="w", prompt="p", max_turns=8, budget_tokens=5000)
        with pytest.raises(RuntimeError, match="failed"):
            await agent_fn(spec, session=_Session())
        assert charged == [15000]


def _llm_transport(captured: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    return httpx.MockTransport(handler)


class TestClientDefaultModel:
    async def test_empty_model_resolves_to_client_default(self):
        client = FusionMLXClient(base_url="http://127.0.0.1:1/v1", default_model="glm-5")
        captured: list[dict] = []
        client._client = httpx.AsyncClient(base_url="http://127.0.0.1:1/v1", transport=_llm_transport(captured))
        await client.chat(model="", messages=[{"role": "user", "content": "hi"}])
        assert captured[0]["model"] == "glm-5"

    async def test_explicit_model_wins_over_default(self):
        client = FusionMLXClient(base_url="http://127.0.0.1:1/v1", default_model="glm-5")
        captured: list[dict] = []
        client._client = httpx.AsyncClient(base_url="http://127.0.0.1:1/v1", transport=_llm_transport(captured))
        await client.chat(model="qwen3", messages=[{"role": "user", "content": "hi"}])
        assert captured[0]["model"] == "qwen3"

    async def test_no_default_keeps_empty(self):
        client = FusionMLXClient(base_url="http://127.0.0.1:1/v1")
        captured: list[dict] = []
        client._client = httpx.AsyncClient(base_url="http://127.0.0.1:1/v1", transport=_llm_transport(captured))
        await client.chat(model="", messages=[{"role": "user", "content": "hi"}])
        assert captured[0]["model"] == ""


class TestAttachWiring:
    async def test_attach_sets_client_default_from_env_override(self, daemon, monkeypatch):
        monkeypatch.setenv("FUSION_AGENT_STUDIO_DEFAULT_MODEL", "glm-5")
        monkeypatch.setattr(daemon, "_discover_mlx_model_id", lambda api_key: "")
        daemon._attach_mlx_client()
        assert daemon.mlx_client is not None
        assert daemon.mlx_client.default_model == "glm-5"
        assert daemon._gateway._default_model == "glm-5"

    async def test_detach_clears_legacy_client(self, daemon, monkeypatch):
        monkeypatch.setattr(daemon, "_discover_mlx_model_id", lambda api_key: "")
        daemon._attach_mlx_client()
        daemon._detach_mlx_client()
        assert daemon.mlx_client is None


class TestMergedSpendLedger:
    # Issue #878 (dual-ledger split): lead-path dispatches charge only the
    # harness TeamRuntime ledger; teams.run_member charges the dispatcher
    # ledger. teams.spend and the #859 gate must see the max of both.
    @_requires_member_ledger
    async def test_spend_merges_harness_ledger(self, daemon):
        rt, _ = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        team_rt = rt.teams_registry["pair"]
        dispatcher = daemon._get_handler("teams.spend").__self__
        dispatcher._spend_ledger()[("pair", "worker-a")] = 100
        team_rt._member_spent["worker-a"] = 500
        team_rt._member_spent["worker-b"] = 200
        res = await _run(daemon, "teams.spend", {"team": "pair"})
        assert res["status"] == "ok", res
        assert res["spend"]["worker-a"] == 500  # max(harness 500, dispatcher 100)
        assert res["spend"]["worker-b"] == 200

    @_requires_member_ledger
    async def test_gate_rejects_on_harness_ledger_spend(self, daemon):
        rt, _ = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        team_rt = rt.teams_registry["pair"]
        team_rt._member_spent["worker-a"] = 40000  # == budget_tokens
        res = await _run(
            daemon,
            "teams.run_member",
            {"team": "pair", "member": "worker-a", "task": "t", "brief": {}},
        )
        assert res.get("error") or res.get("status") == "error", res

    async def test_tolerates_harness_without_accessor(self, daemon):
        rt, _ = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        team_rt = rt.teams_registry["pair"]
        if hasattr(type(team_rt), "member_spend"):
            # simulate an older harness without the accessor
            team_rt.member_spend = None
        dispatcher = daemon._get_handler("teams.spend").__self__
        dispatcher._spend_ledger()[("pair", "worker-a")] = 300
        res = await _run(daemon, "teams.spend", {"team": "pair"})
        assert res["status"] == "ok", res
        assert res["spend"] == {"worker-a": 300}


class TestTeamsListRegistryFilter:
    async def test_list_ignores_tuple_key_lead_entries(self, daemon):
        rt, _ = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        rt.teams_registry[("lead", "pair")] = {"running": True}
        res = await _run(daemon, "teams.list", {})
        assert res["status"] == "ok", res
        names = [t["name"] for t in res.get("teams", res.get("items", []))]
        assert "pair" in names


class TestVerdictRosterRoles:
    async def test_progress_prompt_carries_member_roles(self, daemon):
        from agent_runtime.team_lead import TeamLead

        rt, _ = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        team_rt = rt.teams_registry["pair"]

        captured: list[str] = []

        class _Client:
            async def chat(self, model, messages, **kw):
                captured.append(messages[0]["content"])
                verdict = {
                    "is_request_satisfied": False,
                    "is_in_loop": False,
                    "is_progress_being_made": True,
                    "next_speaker": "worker-a",
                    "instruction_or_question": "continue",
                    "reasons": {},
                }
                return type("R", (), {"content": json.dumps(verdict), "usage": {}})()

        lead = TeamLead(team_rt, _Client(), agent_fn=None)
        ledger = {
            "goal": "g",
            "facts": {"given": [], "to_look_up": [], "to_derive": [], "guesses": []},
            "plan": [{"step": "s1", "depends_on": []}],
            "replan_count": 0,
        }
        verdict = await lead.progress_verdict_call(ledger, "(none yet)")
        assert verdict["next_speaker"] == "worker-a"
        assert any("worker-a: does A" in p for p in captured)
