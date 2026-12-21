# 604 acceptance: task.submit is the only entry, TaskExecutor is the only
# exit. Plain agent_id submissions must execute without external polling;
# graph_id submissions execute and write results back; max_retries requeues;
# depends_on gates pickup; orphan running tasks recover on daemon restart.

import asyncio
import json
import tempfile

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.subagent import SubAgentReport
from agent_runtime.task_executor import TaskExecutor
from agent_runtime.task_store import Task, TaskStore


async def _wait_status(store, task_id, statuses, timeout=15.0):
    # await sleep — blocking time.sleep would starve the executor coroutine
    # (same event loop) and the task would never progress.
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    task = store.get(task_id)
    while loop.time() < deadline:
        task = store.get(task_id)
        if task is not None and task.status in statuses:
            return task
        await asyncio.sleep(0.1)
    return task


class FakeRunner:
    def __init__(self, fail_first=0, error="boom"):
        self.calls = []
        self.fail_first = fail_first
        self.error = error

    async def run(self, spec):
        self.calls.append(spec)
        if len(self.calls) <= self.fail_first:
            return SubAgentReport(name=spec.name, ok=False, report="", error=self.error)
        return SubAgentReport(name=spec.name, ok=True, report="done", turns=1, agent_id="sess-1")


@pytest.fixture
def task_db(tmp_path):
    return str(tmp_path / "tasks604.db")


@pytest.fixture
async def daemon(tmp_path, task_db):
    short_dir = tempfile.mkdtemp(prefix="fas604-")
    d = DaemonServer(
        socket_path=f"{short_dir}/s.sock",
        ws_port=0,
        cluster_port=0,
        http_port=0,
        store_path=str(tmp_path / "store.db"),
    )
    d._load_agents_index()
    await d.start()
    d._task_store = TaskStore(db_path=task_db)
    yield d
    await d.stop()


def _fake_runner(daemon, runner):
    daemon._get_runtime().subagent_runner = runner


def _history(store, task_id):
    rows = store._conn.execute(
        "SELECT from_status, to_status, actor, reason FROM task_history "
        "WHERE task_id = ? ORDER BY ts",
        (task_id,),
    ).fetchall()
    return [dict(zip(("from_status", "to_status", "actor", "reason"), r)) for r in rows]


def _submit(store, **kw):
    params = {
        "title": kw.pop("title", "t"),
        "trigger": "immediate",
        "input": kw.pop("input", "do the thing"),
    }
    params.update(kw)
    return store.submit(Task(**params))


class TestPlainAgentExecution:
    async def test_plain_agent_submit_reaches_running_and_completes(self, daemon):
        store = daemon._get_task_store()
        runner = FakeRunner()
        _fake_runner(daemon, runner)
        task = _submit(store, agent_id="governance-steward")
        final = await _wait_status(store, task.task_id, {"completed"})
        assert final is not None and final.status == "completed"
        assert final.last_result.get("ok") is True
        # executor resolved the agent package into the spec
        assert runner.calls, "executor never dispatched subagent.run_task"
        assert runner.calls[0].name == "governance-steward"

    async def test_missing_agent_fails_visibly(self, daemon):
        store = daemon._get_task_store()
        runner = FakeRunner()
        _fake_runner(daemon, runner)
        task = _submit(store, agent_id="no-such-agent-604")
        final = await _wait_status(store, task.task_id, {"failed"})
        assert final is not None and final.status == "failed"
        assert "no-such-agent-604" in (final.last_error or "")
        assert not runner.calls


class TestGraphExecution:
    def _make_graph(self, daemon, graph_id):
        from agent_runtime.graph import AgentGraph, NodeConfig
        from agent_runtime.runtime import AgentRuntime
        from tools.registry import ToolRegistry

        class _EchoTool:
            name = "echo"
            description = "Echo tool"

            @property
            def parameters(self):
                return {"msg": {"type": "string"}}

            async def execute(self, **kwargs):
                return json.dumps({"status": "ok", "msg": kwargs.get("msg", "")})

            def openai_schema(self):
                return {
                    "type": "function",
                    "function": {"name": self.name, "description": self.description},
                }

        reg = ToolRegistry()
        reg.register(_EchoTool())
        daemon._runtime = AgentRuntime(tool_registry=reg)
        graph = AgentGraph(id=graph_id, name="604 Test Graph")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "echo",
            NodeConfig(type="tool", label="Echo", tool_name="echo", tool_params={"msg": "hi"}),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "echo")
        graph.add_edge("echo", "end")
        daemon.store.save_graph(graph)

    async def test_graph_submit_executes_without_cron(self, daemon):
        store = daemon._get_task_store()
        self._make_graph(daemon, "g-604")
        task = _submit(store, graph_id="g-604", input=json.dumps({"team": "t"}))
        final = await _wait_status(store, task.task_id, {"completed"})
        assert final is not None and final.status == "completed"
        assert final.last_result.get("execution_id", "").startswith("exec_")


class TestRetries:
    async def test_max_retries_two_then_terminal(self, daemon):
        store = daemon._get_task_store()
        runner = FakeRunner(fail_first=2, error="transient-604")
        _fake_runner(daemon, runner)
        task = _submit(store, agent_id="governance-steward", max_retries=2)
        final = await _wait_status(store, task.task_id, {"completed"}, timeout=25)
        assert final is not None and final.status == "completed"
        assert len(runner.calls) == 3
        requeues = [
            h
            for h in _history(store, task.task_id)
            if h["to_status"] == "pending" and "retry" in h["reason"]
        ]
        assert len(requeues) == 2

    async def test_retries_exhausted_fails_terminal(self, daemon):
        store = daemon._get_task_store()
        runner = FakeRunner(fail_first=99, error="always-604")
        _fake_runner(daemon, runner)
        task = _submit(store, agent_id="governance-steward", max_retries=1)
        # wait past the transient failed sighting (requeue flips it back to
        # pending): terminal failed means retry_count has hit max_retries
        deadline = asyncio.get_event_loop().time() + 25
        final = store.get(task.task_id)
        while asyncio.get_event_loop().time() < deadline:
            final = store.get(task.task_id)
            if final is not None and final.status == "failed" and final.retry_count >= 1:
                break
            await asyncio.sleep(0.1)
        assert final is not None and final.status == "failed"
        assert len(runner.calls) == 2


class TestDependencies:
    async def test_unmet_dep_blocks_pickup_then_releases(self, daemon):
        store = daemon._get_task_store()
        runner = FakeRunner(fail_first=99, error="dep-block-604")
        _fake_runner(daemon, runner)
        blocker = _submit(store, agent_id="governance-steward", max_retries=0)
        final = await _wait_status(store, blocker.task_id, {"failed"})
        assert final.status == "failed"
        dependent = _submit(
            store,
            agent_id="governance-steward",
            depends_on=[blocker.task_id],
        )
        await asyncio.sleep(2)
        still = store.get(dependent.task_id)
        assert still.status == "pending", f"picked up despite unmet dep: {still.status}"
        assert still.owner_agent == ""
        # dependency satisfied -> pickup releases (runner now succeeds)
        runner.fail_first = 0
        store.update_status(blocker.task_id, "completed")
        released = await _wait_status(store, dependent.task_id, {"completed"}, timeout=20)
        assert released is not None and released.status == "completed"


class TestOrphanRecovery:
    async def test_orphan_running_task_recovers_on_restart(self, daemon, task_db):
        store = daemon._get_task_store()
        runner = FakeRunner()
        _fake_runner(daemon, runner)
        # simulate a crash: task claimed by the executor, then daemon died
        orphan = _submit(store, agent_id="governance-steward")
        store.update_status(orphan.task_id, "running")
        claimed = store.get(orphan.task_id)
        claimed.owner_agent = "task-executor"
        claimed.attempt_token = "tok-604"
        store._save_task(claimed)
        store._tasks.pop(orphan.task_id, None)

        assert daemon._task_executor is not None
        await daemon.stop()
        await daemon.start()
        d2_store = daemon._get_task_store()
        recovered = await _wait_status(d2_store, orphan.task_id, {"completed"}, timeout=20)
        assert recovered is not None and recovered.status == "completed"
        assert any("orphan reset" in h["reason"] for h in _history(d2_store, orphan.task_id))


class TestTerminalWaitCap:
    async def _finish_after_cap(self, daemon, monkeypatch, caplog, status, max_retries=0):
        store = daemon._get_task_store()
        executor = daemon._get_task_executor()
        entered = asyncio.Event()
        release = asyncio.Event()
        events = []

        async def dispatch(task):
            entered.set()

            async def finish_later():
                await release.wait()
                assert store.update_status(task.task_id, status)

            asyncio.create_task(finish_later())

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setenv("FUSION_TASK_EXECUTOR_CONCURRENCY", "1")
        monkeypatch.setattr("agent_runtime.task_executor._TERMINAL_WAIT_CAP", 0.15)
        monkeypatch.setattr("agent_runtime.task_executor._TERMINAL_POLL_INTERVAL", 0.02)
        monkeypatch.setattr(executor, "_execute_agent", dispatch)
        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        executor._sem = asyncio.Semaphore(1)
        task = _submit(store, agent_id="governance-steward", max_retries=max_retries)
        await asyncio.wait_for(entered.wait(), timeout=5)
        deadline = asyncio.get_running_loop().time() + 5
        while not any(
            "terminal wait exceeded" in record.message and task.task_id in record.message
            for record in caplog.records
        ):
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        child = next(iter(executor._children))
        assert not child.done()
        return store, executor, task, release, child, events

    async def test_wait_cap_keeps_claim_capacity_and_waits_for_real_terminal(
        self, daemon, monkeypatch, caplog
    ):
        store = daemon._get_task_store()
        executor = daemon._get_task_executor()
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        release_second = asyncio.Event()
        dispatched = []
        events = []

        async def blocked_dispatch(task):
            dispatched.append(task.task_id)
            release = release_first if len(dispatched) == 1 else release_second
            if len(dispatched) == 1:
                first_entered.set()

            async def finish_later():
                await release.wait()
                assert store.update_status(task.task_id, "completed")

            asyncio.create_task(finish_later())

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setenv("FUSION_TASK_EXECUTOR_CONCURRENCY", "1")
        monkeypatch.setattr("agent_runtime.task_executor._TERMINAL_WAIT_CAP", 0.15)
        monkeypatch.setattr("agent_runtime.task_executor._TERMINAL_POLL_INTERVAL", 0.02)
        monkeypatch.setattr(executor, "_execute_agent", blocked_dispatch)
        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        executor._sem = asyncio.Semaphore(1)
        first = _submit(store, agent_id="governance-steward")
        second = _submit(store, agent_id="governance-steward")
        await asyncio.wait_for(first_entered.wait(), timeout=5)
        deadline = asyncio.get_running_loop().time() + 5
        while not any(
            "terminal wait exceeded" in record.message and first.task_id in record.message
            for record in caplog.records
        ):
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)

        assert store.get(first.task_id).status == "running"
        assert dispatched == [first.task_id]
        assert store.get(second.task_id).status in {"pending", "running"}
        assert not any(
            event == "task.canceled" and payload["task_id"] == first.task_id
            for event, payload in events
        )
        children = list(executor._children)
        assert len(children) == 1 and not children[0].done()

        release_first.set()
        await asyncio.wait_for(asyncio.gather(*children), timeout=5)
        deadline = asyncio.get_running_loop().time() + 5
        while dispatched == [first.task_id]:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        assert dispatched == [first.task_id, second.task_id]
        assert store.get(first.task_id).status == "completed"
        assert store.get(second.task_id).status == "running"
        terminal = [
            event
            for event, payload in events
            if payload["task_id"] == first.task_id and event != "task.updated"
        ]
        assert terminal == ["task.completed"]

        release_second.set()
        final = await _wait_status(store, second.task_id, {"completed"}, timeout=5)
        assert final is not None and final.status == "completed"

    @pytest.mark.parametrize(
        ("status", "event_name", "retry_count"),
        [("canceled", "task.canceled", 0), ("failed", "task.failed", 1)],
    )
    async def test_terminal_after_wait_cap_preserves_outcome_and_capacity(
        self, daemon, monkeypatch, caplog, status, event_name, retry_count
    ):
        store, executor, task, release, child, events = await self._finish_after_cap(
            daemon, monkeypatch, caplog, status, max_retries=retry_count
        )
        assert executor._sem._value == 0
        assert store.get(task.task_id).status == "running"

        release.set()
        await asyncio.wait_for(asyncio.gather(child), timeout=5)

        assert executor._sem._value == 1
        terminal = [(event, payload) for event, payload in events if event != "task.updated"]
        assert terminal == [
            (
                event_name,
                {
                    "task_id": task.task_id,
                    "status": status,
                    "agent_id": "governance-steward",
                    "graph_id": "",
                    "team": "default",
                },
            )
        ]
        final = store.get(task.task_id)
        if status == "canceled":
            assert final.status == "canceled"
        else:
            assert final.status == "pending"
            assert final.retry_count == 1

    async def test_finalize_ignores_non_terminal_task(self, daemon, monkeypatch):
        store = daemon._get_task_store()
        executor = daemon._get_task_executor()
        task = _submit(store, agent_id="governance-steward")
        claimed = store.dequeue(team="*", owner_agent="task-executor")
        assert claimed is not None and claimed.task_id == task.task_id
        events = []

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        await executor._finalize(task.task_id)

        assert store.get(task.task_id).status == "running"
        assert not events


class TestLifecycle:
    async def test_stop_cancels_running_children(self, daemon, monkeypatch):
        store = daemon._get_task_store()
        executor = daemon._get_task_executor()
        entered = asyncio.get_running_loop().create_future()

        async def blocked_dispatch(task):
            entered.set_result((task.task_id, asyncio.current_task()))
            await asyncio.Event().wait()

        monkeypatch.setattr(executor, "_execute_agent", blocked_dispatch)
        submitted = _submit(store, agent_id="governance-steward")
        task_id, child = await asyncio.wait_for(entered, timeout=5)
        assert task_id == submitted.task_id
        assert store.get(task_id).status == "running"
        await asyncio.wait_for(executor.stop(), timeout=1)
        assert child.cancelled()


class TestDisabledMode:
    async def test_late_background_completion_cannot_overwrite_cancellation(self, task_db):
        store = TaskStore(db_path=task_db)
        task = _submit(store, agent_id="governance-steward")
        assert store.cancel(task.task_id)
        assert not store.update_status(task.task_id, "completed", last_result={"ok": True})
        final = store.get(task.task_id)
        assert final.status == "canceled"
        assert final.last_result == {}
        store.close()

    async def test_disabled_executor_never_claims(self, daemon, monkeypatch):
        executor = TaskExecutor(daemon)
        assert executor.running is False
        from agent_runtime import task_executor as te

        monkeypatch.setenv("FUSION_TASK_EXECUTOR_DISABLED", "1")
        assert te.executor_enabled() is False
        from agent_runtime.task_executor import DisabledTaskExecutor

        stub = DisabledTaskExecutor()
        assert stub.running is False
        stub.start()
        await stub.stop()


class TestSchedulePlaceholders:
    async def test_cron_placeholder_never_claimed(self, daemon):
        # task.submit trigger=cron registers a CronJob and leaves a pending
        # placeholder task on the board — the executor must not run it
        # directly (the job fire lands its own executable task).
        store = daemon._get_task_store()
        runner = FakeRunner()
        _fake_runner(daemon, runner)
        real = _submit(store, agent_id="governance-steward")
        placeholder = _submit(
            store,
            agent_id="governance-steward",
            trigger="cron",
            cron_expression="*/5 * * * *",
        )
        done = await _wait_status(store, real.task_id, {"completed"})
        assert done is not None and done.status == "completed"
        await asyncio.sleep(2)
        ph = store.get(placeholder.task_id)
        assert ph.status == "pending" and ph.owner_agent == ""
        assert len(runner.calls) == 1
