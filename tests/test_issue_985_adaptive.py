import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from agent_runtime.chat_engine import ChatEngine
from agent_runtime.dispatchers.agent import AgentDispatcher
from agent_runtime.llm_gateway import LLMGateway, ModelConfig
from server.fusion_mlx_client import FusionMLXClient


@pytest.fixture
def research(monkeypatch):
    monkeypatch.setenv("FUSION_RESEARCH_KV_BRANCH", "1")
    calls = []
    answers = ["## Sub-question 1: detail", "finding", "INSUFFICIENT: gap", "extra", "answer"]

    async def reply(request):
        body = json.loads(request.content)
        calls.append(body)
        text = answers[(len(calls) - 1) % len(answers)]
        if isinstance(text, BaseException):
            raise text
        if isinstance(text, httpx.Response):
            return text
        choice = {"finish_reason": "stop"}
        if body.get("stream"):
            choice["delta"] = {"content": text}
            data = json.dumps({"choices": [choice]})
            return httpx.Response(200, text=f"data: {data}\n\ndata: [DONE]\n\n")
        choice["message"] = {"content": text}
        return httpx.Response(200, json={"choices": [choice]})

    gateway = LLMGateway(default_model="fixture")
    client = FusionMLXClient(base_url="http://127.0.0.1:11432", api_key="")
    client._client = httpx.AsyncClient(
        base_url=client.base_url, transport=httpx.MockTransport(reply)
    )
    gateway.set_default_client(client)
    runtime = SimpleNamespace(mlx=client, llm_gateway=gateway)
    engine = ChatEngine(runtime=runtime)
    dispatcher = AgentDispatcher(SimpleNamespace(_get_chat_engine=lambda: engine))
    run = dispatcher.get_handlers()["research.adaptive"]
    return run, calls, answers, engine


@pytest.mark.parametrize("stream", [True, False])
async def test_research_lifecycle(research, stream):
    run, calls, _, engine = research
    if not stream:
        engine.runtime.mlx = None
    for _ in range(2):
        result = await run({"question": "fixture", "max_steps": 5})
        assert result["answer"] == "answer"
        assert result["sufficient"] is False
        assert result["steps_taken"] == 5
        batch = calls[-5:]
        assert [len(c["messages"]) for c in batch] == [1, 3, 5, 7, 9]
        assert all(c["messages"][-1]["role"] == "user" for c in batch)
        assert all("require_completion" not in c for c in batch)
        hints = [c["kv_branch"] for c in batch]
        assert len({h["id"] for h in hints}) == 1
        assert [h["version"] for h in hints] == [1, 2, 3, 4, 5]
        assert [h.get("end", False) for h in hints] == [False] * 4 + [True]
    assert calls[0]["kv_branch"]["id"] != calls[5]["kv_branch"]["id"]
    assert not engine._sessions


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("path", ["off", "provider", "external"])
async def test_no_hints_outside_local_opt_in(research, monkeypatch, path, stream):
    run, calls, _, engine = research
    client = engine.runtime.mlx
    gateway = engine.runtime.llm_gateway
    if not stream:
        engine.runtime.mlx = None
    if path == "off":
        monkeypatch.delenv("FUSION_RESEARCH_KV_BRANCH")
    elif path == "provider":
        gateway.register_model(ModelConfig(name="fixture", provider="other"))
        monkeypatch.setattr(gateway, "_get_transport", lambda *_: client)
    else:
        client.base_url = "https://example.invalid/v1"
        client._client.base_url = client.base_url
    result = await run({"question": "fixture", "max_steps": 4})
    assert result["steps_taken"] == len(calls) == 4
    assert all("kv_branch" not in c for c in calls)


async def test_no_extra_call_on_error_or_cancel(research):
    run, calls, answers, engine = research
    answers[1] = ValueError("fixture failure")
    result = await run({"question": "fixture"})
    assert result["status"] == "error" and len(calls) == 2
    calls.clear()
    answers[1] = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await run({"question": "fixture"})
    assert len(calls) == 2 and not engine._sessions


async def test_no_duplicate_default_after_rejection(research):
    run, calls, answers, engine = research
    engine.runtime.mlx = None
    engine.runtime.llm_gateway.register_default_local(name="fixture")
    answers[1] = httpx.Response(400, json={"error": "fixture"})
    result = await run({"question": "fixture"})
    assert len(calls) == 2
    assert result["status"] == "error" and result["steps_taken"] == 1


@pytest.mark.parametrize("mode", ["length", "stream_length", "stream_error", "stream_eof"])
async def test_incomplete_synthesis_is_not_an_answer(research, mode):
    run, calls, answers, engine = research
    if mode == "length":
        engine.runtime.mlx = None
        choice = {"message": {"content": "partial"}, "finish_reason": "length"}
        answers[-1] = httpx.Response(200, json={"choices": [choice]})
    else:
        reason = {"stream_length": "length", "stream_error": "stop"}.get(mode)
        choice = {"delta": {"content": "partial"}, "finish_reason": reason}
        data = json.dumps({"choices": [choice]})
        suffix = {
            "stream_error": 'data: {"error":{"message":"fixture"}}\n\ndata: [DONE]\n\n',
            "stream_length": "data: [DONE]\n\n",
        }.get(mode, "")
        answers[-1] = httpx.Response(200, text=f"data: {data}\n\n{suffix}")
    result = await run({"question": "fixture"})
    assert len(calls) == 5
    assert result.get("status") == "error" and "answer" not in result


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "null",
        "error",
        "no_done",
        "malformed",
        "late_content",
        "partial_marker",
        "missing_blank",
        "merged_marker",
        "extra_marker_data",
    ],
)
async def test_terminal_evidence_required(research, monkeypatch, mode, enabled):
    run, calls, answers, engine = research
    monkeypatch.setenv("FUSION_RESEARCH_KV_BRANCH", "1" if enabled else "0")
    engine.runtime.llm_gateway.register_default_local(name="fixture")
    if mode in ("missing", "null", "error"):
        engine.runtime.mlx = None
        choice = {"message": {"content": "partial"}}
        body = {"choices": [choice]}
        if mode == "null":
            choice["finish_reason"] = None
        elif mode == "error":
            choice["finish_reason"] = "stop"
            body["error"] = {"message": "fixture"}
        answers[-1] = httpx.Response(200, json=body)
    else:
        frame = 'data: {"choices":[{"delta":{"content":"part"},"finish_reason":"stop"}]}\n\n'
        if mode == "merged_marker":
            frame = frame.rstrip() + "\n"
        suffix = {
            "no_done": "",
            "partial_marker": "data: [DONE]",
            "missing_blank": "data: [DONE]\n",
            "merged_marker": "data: [DONE]\n\n",
            "extra_marker_data": "data: [DONE]\ndata: broken\n\n",
            "malformed": "data: {broken\n\ndata: [DONE]\n\n",
            "late_content": 'data: {"choices":[{"delta":{"content":"late"}}]}\n\ndata: [DONE]\n\n',
        }[mode]
        answers[-1] = httpx.Response(200, text=frame + suffix)
    result = await run({"question": "fixture", "max_steps": 5})
    assert len(calls) == 5 and not engine._sessions
    assert result.get("status") == "error" and "answer" not in result
    assert result["steps_taken"] == 4


@pytest.mark.parametrize("ending", ["data:[DONE]\n\n", "data:[DONE]\r\n: comment\r\n\r\n"])
async def test_compact_sse_and_terminal_usage(research, ending):
    run, calls, answers, _ = research
    answers[-1] = httpx.Response(
        200,
        text=(
            'data:{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            'data:{"choices":[],"usage":{"completion_tokens":1}}\n\n' + ending
        ),
    )
    result = await run({"question": "fixture", "max_steps": 5})
    assert result.get("answer") == "ok"
    assert all("require_completion" not in body for body in calls)


async def test_ordinary_client_still_accepts_legacy_endings(research):
    _, calls, answers, engine = research
    client = engine.runtime.mlx
    answers[0] = httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    answers[1] = httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
    response = await client.chat(model="fixture", messages=[])
    assert response.content == "ok" and response.finish_reason == "stop"
    chunks = [chunk async for chunk in client.chat_stream(model="fixture", messages=[])]
    assert [c.delta_content for c in chunks] == ["ok"]
    assert len(calls) == 2


async def test_ordinary_chat_unchanged(research):
    _, calls, _, engine = research
    session = engine.create_session()
    events = [event async for event in engine.send(session.id, "fixture")]
    assert events[-1].type.value == "done" and len(calls) == 1
    assert "kv_branch" not in calls[0]
