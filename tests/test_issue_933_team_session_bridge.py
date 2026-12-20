import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from agent_runtime.team_session_bridge import TeamSessionBridge, TeamSessionForwardError


class _FakeResponse:
    def __init__(self, status_code=202, body=None):
        self.status_code = status_code
        self._body = body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=None, response=None)


class _FakeClient:
    def __init__(self, response=None, error=None):
        self._response = response or _FakeResponse()
        self._error = error
        self.posts = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append({"url": url, "json": json, "headers": headers})
        if self._error:
            raise self._error
        return self._response


def test_forward_turn_posts_contract_body():
    client = _FakeClient(_FakeResponse(202, {"run_id": "r1", "session_run_id": "sr1", "status": "running"}))
    bridge = TeamSessionBridge("http://127.0.0.1:11436", token="svc-token", client=client)
    result = bridge.forward_turn_sync(
        "r1",
        "user turn text",
        team_id="team-1",
        member="planner",
        task_title="Quarterly plan",
        trace_id="trace-9",
    )
    assert result["session_run_id"] == "sr1"
    post = client.posts[0]
    assert post["url"] == "http://127.0.0.1:11436/api/cowork/run/r1/messages"
    assert post["json"]["message"] == "user turn text"
    assert post["json"]["team_id"] == "team-1"
    assert post["json"]["member"] == "planner"
    assert post["json"]["task_title"] == "Quarterly plan"
    assert post["headers"]["x-trace-id"] == "trace-9"
    assert post["headers"]["Authorization"] == "Bearer svc-token"


def test_forward_turn_minimal_body():
    client = _FakeClient()
    bridge = TeamSessionBridge("http://127.0.0.1:11436", client=client)
    bridge.forward_turn_sync("r2", "hello")
    post = client.posts[0]
    assert post["json"] == {"message": "hello"}
    assert "Authorization" not in post["headers"]


def test_http_error_maps_to_forward_error():
    import httpx

    client = _FakeClient(error=httpx.HTTPStatusError("boom", request=None, response=None))
    bridge = TeamSessionBridge("http://127.0.0.1:11436", client=client)
    with pytest.raises(TeamSessionForwardError) as exc_info:
        bridge.forward_turn_sync("r3", "hi")
    assert exc_info.value.code == "TEAM_SESSION_FORWARD_FAILED"


def test_transport_error_maps_to_forward_error():
    client = _FakeClient(error=RuntimeError("connection refused"))
    bridge = TeamSessionBridge("http://127.0.0.1:11436", client=client)
    with pytest.raises(TeamSessionForwardError) as exc_info:
        bridge.forward_turn_sync("r4", "hi")
    assert exc_info.value.code == "TEAM_SESSION_FORWARD_FAILED"


def test_from_env_requires_base_url(monkeypatch):
    monkeypatch.delenv("FUSION_COWORK_BASE_URL", raising=False)
    assert TeamSessionBridge.from_env() is None
    monkeypatch.setenv("FUSION_COWORK_BASE_URL", "http://127.0.0.1:11436")
    monkeypatch.setenv("FUSION_COWORK_SERVICE_TOKEN", "tok")
    bridge = TeamSessionBridge.from_env()
    assert bridge is not None
    assert bridge._base_url == "http://127.0.0.1:11436"
    assert bridge._token == "tok"


async def test_chat_send_forwards_team_session_turn(monkeypatch):
    from agent_runtime.chat_engine import ChatEvent, ChatEventType
    from agent_runtime.dispatchers.chat import ChatDispatcher

    forwarded = []

    class _Bridge:
        async def forward_turn(self, run_id, message, **kwargs):
            forwarded.append({"run_id": run_id, "message": message, **kwargs})
            return {"run_id": run_id, "session_run_id": "sr-1", "status": "running"}

    class _Engine:
        async def send(self, session_id, message, mode="", content=None):
            yield ChatEvent(type=ChatEventType.TOKEN, content="ok")

    class _Daemon:
        _team_session_bridge = _Bridge()

        def _get_chat_engine(self):
            return _Engine()

        async def _broadcast_event(self, *args, **kwargs):
            pass

    dispatcher = ChatDispatcher(_Daemon())
    result = await dispatcher._handle_chat_send(
        {
            "session_id": "s1",
            "message": "turn text",
            "cowork_team_session": {
                "run_id": "r-77",
                "team_id": "t-1",
                "member": "planner",
                "task_title": "Plan",
            },
            "trace_id": "tr-1",
        }
    )
    assert result["content"] == "ok"
    assert result["cowork_forward"]["ok"] is True
    assert result["cowork_forward"]["session_run_id"] == "sr-1"
    assert forwarded[0]["run_id"] == "r-77"
    assert forwarded[0]["message"] == "turn text"
    assert forwarded[0]["team_id"] == "t-1"
    assert forwarded[0]["trace_id"] == "tr-1"


async def test_chat_send_without_binding_skips_forward():
    from agent_runtime.chat_engine import ChatEvent, ChatEventType
    from agent_runtime.dispatchers.chat import ChatDispatcher

    class _Engine:
        async def send(self, session_id, message, mode="", content=None):
            yield ChatEvent(type=ChatEventType.TOKEN, content="hi")

    class _Daemon:
        def _get_chat_engine(self):
            return _Engine()

        async def _broadcast_event(self, *args, **kwargs):
            pass

    dispatcher = ChatDispatcher(_Daemon())
    result = await dispatcher._handle_chat_send({"session_id": "s1", "message": "m"})
    assert "cowork_forward" not in result


async def test_chat_send_forward_failure_is_reported_not_raised():
    from agent_runtime.chat_engine import ChatEvent, ChatEventType
    from agent_runtime.dispatchers.chat import ChatDispatcher
    from agent_runtime.team_session_bridge import TeamSessionForwardError

    class _Bridge:
        async def forward_turn(self, run_id, message, **kwargs):
            raise TeamSessionForwardError("TEAM_SESSION_FORWARD_FAILED", "down")

    class _Engine:
        async def send(self, session_id, message, mode="", content=None):
            yield ChatEvent(type=ChatEventType.TOKEN, content="ok")

    class _Daemon:
        _team_session_bridge = _Bridge()

        def _get_chat_engine(self):
            return _Engine()

        async def _broadcast_event(self, *args, **kwargs):
            pass

    dispatcher = ChatDispatcher(_Daemon())
    result = await dispatcher._handle_chat_send(
        {"session_id": "s1", "message": "m", "cowork_team_session": {"run_id": "r-1"}}
    )
    assert result["content"] == "ok"
    assert result["cowork_forward"]["ok"] is False
    assert result["cowork_forward"]["error"] == "TEAM_SESSION_FORWARD_FAILED"
