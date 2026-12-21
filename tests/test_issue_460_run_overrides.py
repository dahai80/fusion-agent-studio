"""Tests for issue #460 — per-run agent overrides on POST /v1/runs.

Importers: pytest runner
API: POST /v1/runs accepts `spec` (or top-level tools/model/max_turns/
     budget_tokens); spec runs ride the SubAgentRunner path with TaskStore
     writeback via the subagent.run_task RPC.
Data schemas: SubAgentSpec fields (tools/model/max_turns/budget_tokens)
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_runtime.active_run_control import ActiveRunControl


@pytest.fixture()
def client(monkeypatch):
    from agent_runtime import api_server

    calls = []

    async def fake_rpc(method, params):
        calls.append((method, params))
        if method == "task.submit":
            return {
                "task": {"task_id": "run-460", "status": "pending"},
                "deduped": False,
            }
        if method == "subagent.run_task":
            return {"status": "ok", "task_id": params.get("task_id"), "name": "spec-name"}
        if method == "graph.execute_async":
            return {"status": "ok"}
        if method == "task.status":
            return {"status": "ok"}
        return {"status": "ok"}

    monkeypatch.setattr(api_server, "_rpc", fake_rpc)
    monkeypatch.setattr(api_server, "_auth_configured", lambda: False)
    # keep the run.overrides audit write out of the real audit.db
    fake_audit = type("A", (), {"log_action": staticmethod(lambda **kw: None)})()
    monkeypatch.setattr(api_server, "_get_audit_logger", lambda: fake_audit)
    return TestClient(api_server.app), calls


def test_spec_runs_via_subagent_path(client):
    tc, calls = client
    resp = tc.post(
        "/v1/runs",
        json={
            "goal": "do the thing",
            "agent_id": "agent-x",
            "spec": {"tools": ["read_file"], "model": "qwen", "max_turns": 3, "budget_tokens": 500},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == "run-460"
    assert body["spec_applied"] is True
    methods = [m for m, _ in calls]
    assert "subagent.run_task" in methods
    assert "graph.execute_async" not in methods
    spec_call = dict(calls[methods.index("subagent.run_task")][1])
    assert spec_call["task_id"] == "run-460"
    assert spec_call["goal"] == "do the thing"
    assert spec_call["spec"]["tools"] == ["read_file"]
    assert spec_call["spec"]["max_turns"] == 3


def test_top_level_overrides_merged_into_spec(client):
    tc, calls = client
    resp = tc.post(
        "/v1/runs",
        json={
            "goal": "g",
            "tools": ["shell_exec"],
            "max_turns": 5,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["spec_applied"] is True
    methods = [m for m, _ in calls]
    spec = dict(calls[methods.index("subagent.run_task")][1])["spec"]
    assert spec["tools"] == ["shell_exec"]
    assert spec["max_turns"] == 5


def test_no_spec_keeps_graph_path(client):
    tc, calls = client
    resp = tc.post("/v1/runs", json={"goal": "g", "graph_id": "graph-1"})
    assert resp.status_code == 200
    assert "spec_applied" not in resp.json()
    methods = [m for m, _ in calls]
    assert "graph.execute_async" in methods
    assert "subagent.run_task" not in methods


def test_unknown_spec_key_rejected(client):
    tc, _ = client
    resp = tc.post("/v1/runs", json={"goal": "g", "spec": {"nonsense": 1}})
    assert resp.status_code == 400
    assert "nonsense" in resp.text


def test_bad_max_turns_rejected(client):
    tc, _ = client
    resp = tc.post("/v1/runs", json={"goal": "g", "spec": {"max_turns": 0}})
    assert resp.status_code == 400
    resp = tc.post("/v1/runs", json={"goal": "g", "spec": {"max_turns": "abc"}})
    assert resp.status_code == 400


def test_spec_not_dict_rejected(client):
    tc, _ = client
    resp = tc.post("/v1/runs", json={"goal": "g", "spec": ["nope"]})
    assert resp.status_code == 400


def test_deduped_hit_does_not_redispatch(client):
    from agent_runtime import api_server

    tc, calls = client

    async def deduped_submit(method, params):
        calls.append((method, params))
        if method == "task.submit":
            return {"task": {"task_id": "run-old", "status": "completed"}, "deduped": True}
        return {"status": "ok"}

    api_server._rpc = deduped_submit
    resp = tc.post("/v1/runs", json={"goal": "g", "spec": {"max_turns": 2}})
    assert resp.status_code == 200
    methods = [m for m, _ in calls]
    assert "subagent.run_task" not in methods


def test_cancel_run_propagates_cleanup_timeout(monkeypatch):
    from agent_runtime import api_server

    async def fake_rpc(method, params):
        return {
            "status": "cancel_timeout",
            "message": "task cancellation is awaiting resource cleanup",
            "cancellation": {
                "status": "cancel_timeout",
                "cleanup_complete": False,
                "outstanding_resources": ["async_execution"],
            },
        }

    monkeypatch.setattr(api_server, "_rpc", fake_rpc)
    monkeypatch.setattr(api_server, "_auth_configured", lambda: False)
    tc = TestClient(api_server.app)

    resp = tc.post("/v1/runs/run-timeout/cancel")

    assert resp.status_code == 200
    assert resp.json()["status"] == "cancel_timeout"
    assert resp.json()["cancellation"]["cleanup_complete"] is False


class _Report:
    def __init__(self, ok=True):
        self.ok = ok
        self.report = "final answer"
        self.turns = 2
        self.tokens_used = 42
        self.agent_id = "sub-1"
        self.partial = False
        self.error = "" if ok else "boom"
        self.duration_ms = 5


class _Runner:
    def __init__(self, report):
        self._report = report
        self.spec = None

    async def run(self, spec):
        self.spec = spec
        return self._report


class _Runtime:
    def __init__(self, runner):
        self.subagent_runner = runner


class _Daemon:
    def __init__(self, runtime, store, control_path):
        self._runtime = runtime
        self._store = store
        self._active_executions = {}
        self._execution_tasks = {}
        self._run_control = ActiveRunControl(str(control_path))

    def _get_runtime(self):
        return self._runtime

    def _get_task_store(self):
        return self._store

    def _active_execution_id(self, execution_id, task_id):
        return self._execution_tasks.get(task_id, execution_id)

    def _ensure_run_control(self, execution_id, **kwargs):
        state = self._run_control.state(execution_id)
        if state is not None:
            return state
        return self._run_control.append(
            execution_id,
            "accepted",
            fencing_token=1,
            attempt_id=kwargs.get("attempt_id", ""),
        )["state"]

    async def _cancel_execution(self, **kwargs):
        execution_id = kwargs["execution_id"]
        active = self._active_executions[execution_id]
        active.cancel()
        try:
            await active
        except (asyncio.CancelledError, Exception):
            pass
        return {
            "execution_id": execution_id,
            "status": "canceled",
            "cleanup_complete": True,
            "outstanding_resources": [],
        }

    def _record_control_terminal(self, execution_id, status, ctx=None, error=""):
        state = self._run_control.state(execution_id)
        if state is not None:
            self._run_control.append(
                execution_id,
                status,
                fencing_token=state["fencing_token"],
                attempt_id=state["attempt_id"],
                reason=error,
            )


class TestSubagentRunTask:
    @pytest.fixture()
    def store(self, tmp_path):
        from agent_runtime.task_store import Task, TaskStore

        ts = TaskStore(db_path=str(tmp_path / "tasks.db"))
        ts.submit(Task(task_id="t1", title="t", input="goal text"))
        yield ts
        ts.close()

    @pytest.fixture()
    def runner(self):
        return _Runner(_Report())

    @pytest.fixture()
    def test_daemon(self, runner, store, tmp_path):
        daemon = _Daemon(
            _Runtime(runner),
            store,
            tmp_path / "run_control.db",
        )
        yield daemon
        daemon._run_control.close()

    async def test_cancel_drains_subagent_runner_before_task_canceled(
        self, tmp_path, monkeypatch
    ):
        import agent_runtime.task_executor as task_executor
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.infra import InfraDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-cancel.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(
            Task(task_id="t-cancel", title="t", input="goal", agent_id="governance-steward")
        )
        daemon._runtime = type("Runtime", (), {})()
        entered = asyncio.Event()
        cleaned = asyncio.Event()
        events = []

        class BlockingRunner:
            async def run(self, spec):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.set()
                    assert not any(
                        event == "task.canceled" for event, payload in events
                    )

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        monkeypatch.setattr(task_executor, "_TERMINAL_POLL_INTERVAL", 0.01)
        monkeypatch.setattr(task_executor, "_EMPTY_POLL_SLEEP", 0.01)
        daemon._runtime.subagent_runner = BlockingRunner()
        from agent_runtime.task_executor import TaskExecutor

        executor = TaskExecutor(daemon)
        executor.start()
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)

            result = await InfraDispatcher(daemon)._handle_task_cancel(
                {"task_id": "t-cancel"}
            )

            assert result["status"] == "ok"
            assert result["cancellation"]["status"] == "canceled"
            assert cleaned.is_set()
            assert daemon._task_store.get("t-cancel").status == "canceled"
            for _ in range(200):
                if any(event == "task.canceled" for event, payload in events):
                    break
                await asyncio.sleep(0.01)
            assert [event for event, payload in events if event == "task.canceled"] == [
                "task.canceled"
            ]
        finally:
            await executor.stop()
            for active in daemon._active_executions.values():
                active.cancel()
            await asyncio.gather(*daemon._active_executions.values(), return_exceptions=True)
            daemon.store.close()
            daemon._task_store.close()
            daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_cancel_timeout_keeps_subagent_running_without_terminal_event(
        self, tmp_path, monkeypatch
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.infra import InfraDispatcher
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-cancel-timeout.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(Task(task_id="t-timeout", title="t", input="goal"))
        daemon._runtime = type("Runtime", (), {})()
        daemon._cancel_drain_timeout = 0.02
        entered = asyncio.Event()
        release = asyncio.Event()
        cleaned = asyncio.Event()
        events = []

        class ResistantRunner:
            async def run(self, spec):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await release.wait()
                finally:
                    cleaned.set()

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        daemon._runtime.subagent_runner = ResistantRunner()
        try:
            disp = SubAgentDispatcher(daemon)
            await disp._handle_subagent_run_task({"task_id": "t-timeout", "goal": "g"})
            await asyncio.wait_for(entered.wait(), timeout=2)

            result = await InfraDispatcher(daemon)._handle_task_cancel(
                {"task_id": "t-timeout"}
            )

            assert result["status"] == "cancel_timeout"
            assert daemon._task_store.get("t-timeout").status == "running"
            assert not cleaned.is_set()
            assert not any(event == "task.canceled" for event, payload in events)

            release.set()
            await asyncio.gather(
                *daemon._active_executions.values(), return_exceptions=True
            )
            reconciled = await InfraDispatcher(daemon)._handle_task_cancel(
                {"task_id": "t-timeout"}
            )

            assert reconciled["status"] == "ok"
            assert reconciled["cancellation"]["status"] == "canceled"
            assert daemon._task_store.get("t-timeout").status == "canceled"
            execution_id = daemon._execution_tasks["t-timeout"]
            assert daemon._run_control.state(execution_id)["status"] == "canceled"
        finally:
            release.set()
            await asyncio.gather(*daemon._active_executions.values(), return_exceptions=True)
            daemon.store.close()
            daemon._task_store.close()
            daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_cancel_with_unresolved_effect_preserves_unknown_outcome(
        self, tmp_path, monkeypatch
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.infra import InfraDispatcher
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-cancel-unresolved.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(
            Task(task_id="t-cancel-unresolved", title="t", input="goal")
        )
        daemon._runtime = type("Runtime", (), {})()
        entered = asyncio.Event()
        events = []

        class BlockingRunner:
            async def run(self, spec):
                entered.set()
                await asyncio.Event().wait()

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        daemon._runtime.subagent_runner = BlockingRunner()
        disp = SubAgentDispatcher(daemon)
        try:
            await disp._handle_subagent_run_task(
                {"task_id": "t-cancel-unresolved", "goal": "g"}
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            execution_id = daemon._execution_tasks["t-cancel-unresolved"]
            state = daemon._run_control.state(execution_id)
            daemon._run_control.begin_external_effect(
                execution_id,
                operation_key="external-op",
                effect_hash="effect-hash",
                fencing_token=state["fencing_token"],
                attempt_id=state["attempt_id"],
            )

            result = await InfraDispatcher(daemon)._handle_task_cancel(
                {"task_id": "t-cancel-unresolved"}
            )

            assert result["status"] == "error"
            assert result["cancellation"]["status"] == "outcome_unknown"
            assert result["cancellation"]["cleanup_complete"] is False
            assert daemon._task_store.get("t-cancel-unresolved").status == "running"
            final = daemon._run_control.state(execution_id)
            assert final["status"] == "outcome_unknown"
            assert final["unresolved_operations"]
            assert not any(event == "task.canceled" for event, payload in events)
        finally:
            for active in daemon._active_executions.values():
                active.cancel()
            await asyncio.gather(
                *daemon._active_executions.values(), return_exceptions=True
            )
            daemon.store.close()
            daemon._task_store.close()
            daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_daemon_stop_drains_subagent_before_store_close(self, tmp_path, monkeypatch):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-stop.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(Task(task_id="t-stop", title="t", input="goal"))
        daemon._runtime = type("Runtime", (), {})()
        entered = asyncio.Event()
        cleaned = asyncio.Event()
        events = []

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)

        class BlockingRunner:
            async def run(self, spec):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    assert daemon._task_store._conn is not None
                    cleaned.set()

        daemon._runtime.subagent_runner = BlockingRunner()
        await SubAgentDispatcher(daemon)._handle_subagent_run_task(
            {"task_id": "t-stop", "goal": "g"}
        )
        await asyncio.wait_for(entered.wait(), timeout=2)

        await asyncio.wait_for(daemon.stop(), timeout=2)

        assert cleaned.is_set()
        assert daemon._task_store is None
        assert [event for event, payload in events if event == "task.canceled"] == [
            "task.canceled"
        ]
        execution_id = next(iter(daemon._active_executions))
        events_path = daemon._run_control.path
        daemon._run_control.close()
        control = ActiveRunControl(events_path)
        try:
            assert control.state(execution_id)["status"] == "canceled"
            assert not [
                event
                for event in control.events(execution_id, include_stale=True)
                if event["event_type"] == "failed" and event["accepted"]
            ]
        finally:
            control.close()

    @pytest.mark.asyncio
    async def test_shutdown_finalizes_running_store_with_canceled_ledger(
        self, tmp_path, monkeypatch
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-stop-race.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(
            Task(task_id="t-stop-race", title="t", input="goal")
        )
        daemon._task_store.update_status("t-stop-race", "running")
        daemon._runtime = type("Runtime", (), {})()
        events = []

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        async def running_task():
            await asyncio.Event().wait()

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        execution_id = "t-stop-race:subagent:test"
        daemon._ensure_run_control(execution_id, task_id="t-stop-race")
        state = daemon._run_control.state(execution_id)
        daemon._run_control.append(
            execution_id,
            "canceled",
            fencing_token=state["fencing_token"],
            attempt_id=state["attempt_id"],
        )
        active = asyncio.create_task(running_task())
        daemon._active_executions[execution_id] = active
        try:
            await asyncio.wait_for(daemon.stop(), timeout=2)

            assert [event for event, payload in events if event == "task.canceled"] == [
                "task.canceled"
            ]
        finally:
            control_path = daemon._run_control.path
            daemon._run_control.close()
            if daemon._task_store is not None:
                store_path = daemon._task_store._db_path
                daemon._task_store.close()
            else:
                store_path = str(tmp_path / "tasks.db")
        control = ActiveRunControl(control_path)
        store = TaskStore(db_path=store_path)
        try:
            assert control.state(execution_id)["status"] == "canceled"
            assert store.get("t-stop-race").status == "canceled"
        finally:
            control.close()
            store.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("initial_status", ["accepted", "canceled"])
    async def test_shutdown_preserves_unresolved_external_effects(
        self, tmp_path, monkeypatch, initial_status
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-stop-unresolved.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(
            Task(task_id="t-stop-unresolved", title="t", input="goal")
        )
        daemon._task_store.update_status("t-stop-unresolved", "running")
        daemon._runtime = type("Runtime", (), {})()
        events = []

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        async def running_task():
            await asyncio.Event().wait()

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        execution_id = "t-stop-unresolved:subagent:test"
        daemon._ensure_run_control(execution_id, task_id="t-stop-unresolved")
        state = daemon._run_control.state(execution_id)
        if initial_status == "canceled":
            daemon._run_control.append(
                execution_id,
                "canceled",
                fencing_token=state["fencing_token"],
                attempt_id=state["attempt_id"],
            )
        daemon._run_control.begin_external_effect(
            execution_id,
            operation_key="external-op",
            effect_hash="effect-hash",
            fencing_token=state["fencing_token"],
            attempt_id=state["attempt_id"],
        )
        active = asyncio.create_task(running_task())
        daemon._active_executions[execution_id] = active
        try:
            await asyncio.wait_for(daemon.stop(), timeout=2)
            assert not any(event == "task.canceled" for event, payload in events)
        finally:
            control_path = daemon._run_control.path
            daemon._run_control.close()
            store_path = str(tmp_path / "tasks.db")
            if daemon._task_store is not None:
                store_path = daemon._task_store._db_path
                daemon._task_store.close()
        control = ActiveRunControl(control_path)
        store = TaskStore(db_path=store_path)
        try:
            final = control.state(execution_id)
            assert final["status"] == "outcome_unknown"
            assert final["unresolved_operations"]
            task = store.get("t-stop-unresolved")
            assert task.status == "running"
            assert task.last_result["status"] == "outcome_unknown"
            assert task.last_result["cleanup_complete"] is False
        finally:
            control.close()
            store.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("terminal_status", ["completed", "failed"])
    async def test_cancel_terminal_subagent_preserves_original_outcome(
        self, tmp_path, monkeypatch, terminal_status
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.infra import InfraDispatcher
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / f"subagent-terminal-{terminal_status}.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(
            Task(task_id="t-terminal", title="t", input="goal")
        )
        daemon._runtime = _Runtime(_Runner(_Report(ok=terminal_status == "completed")))
        events = []

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        disp = SubAgentDispatcher(daemon)
        try:
            started = await disp._handle_subagent_run_task(
                {"task_id": "t-terminal", "goal": "g"}
            )
            assert started["status"] == "ok"
            await asyncio.gather(*list(disp._run_task_bg_tasks))
            assert daemon._task_store.get("t-terminal").status == terminal_status

            result = await InfraDispatcher(daemon)._handle_task_cancel(
                {"task_id": "t-terminal"}
            )

            assert result["status"] == "error"
            assert result["cancellation"]["status"] == terminal_status
            assert daemon._task_store.get("t-terminal").status == terminal_status
            assert not any(event == "task.canceled" for event, payload in events)
        finally:
            daemon.store.close()
            daemon._task_store.close()
            daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_duplicate_active_run_task_preserves_execution_ownership(
        self, tmp_path
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-duplicate.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(
            Task(task_id="t-duplicate", title="t", input="goal")
        )
        daemon._runtime = type("Runtime", (), {})()
        entered = asyncio.Event()

        class BlockingRunner:
            async def run(self, spec):
                entered.set()
                await asyncio.Event().wait()

        daemon._runtime.subagent_runner = BlockingRunner()
        disp = SubAgentDispatcher(daemon)
        try:
            first = await disp._handle_subagent_run_task(
                {"task_id": "t-duplicate", "goal": "g"}
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            execution_id = daemon._execution_tasks["t-duplicate"]

            second = await disp._handle_subagent_run_task(
                {"task_id": "t-duplicate", "goal": "g"}
            )

            assert first["status"] == "ok"
            assert second["status"] == "error"
            assert "already running" in second["message"]
            assert daemon._execution_tasks["t-duplicate"] == execution_id
            assert list(daemon._active_executions) == [execution_id]
            assert len(disp._run_task_bg_tasks) == 1
        finally:
            for active in daemon._active_executions.values():
                active.cancel()
            await asyncio.gather(
                *daemon._active_executions.values(), return_exceptions=True
            )
            daemon.store.close()
            daemon._task_store.close()
            daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_run_task_rejects_nonexistent_task_without_execution(
        self, store, test_daemon
    ):
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher

        disp = SubAgentDispatcher(test_daemon)
        res = await disp._handle_subagent_run_task(
            {"task_id": "missing-task", "goal": "g"}
        )

        assert res["status"] == "error"
        assert "not found" in res["message"]
        assert not getattr(disp, "_run_task_bg_tasks", set())
        assert not test_daemon._active_executions

    @pytest.mark.asyncio
    async def test_restart_task_store_reuses_prior_path_after_environment_change(
        self, tmp_path, monkeypatch
    ):
        from agent_runtime.daemon_server import DaemonServer

        monkeypatch.setenv("FUSION_TASK_DB", str(tmp_path / "first.db"))
        daemon = DaemonServer(
            socket_path=str(tmp_path / "task-store-restart.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        first = daemon._get_task_store()
        assert Path(first._db_path) == tmp_path / "first.db"
        await daemon.stop()
        monkeypatch.setenv("FUSION_TASK_DB", str(tmp_path / "second.db"))

        second = daemon._get_task_store()

        assert Path(second._db_path) == tmp_path / "first.db"
        second.close()
        daemon._task_store = None
        daemon.store.close()
        daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_restart_task_store_reuses_injected_path_after_environment_clear(
        self, tmp_path, monkeypatch
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.task_store import TaskStore

        monkeypatch.delenv("FUSION_TASK_DB", raising=False)
        daemon = DaemonServer(
            socket_path=str(tmp_path / "task-store-injected-restart.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "injected.db"))
        await daemon.stop()

        reopened = daemon._get_task_store()

        assert Path(reopened._db_path) == tmp_path / "injected.db"
        reopened.close()
        daemon._task_store = None
        daemon._run_control.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("terminal_status", ["completed", "failed"])
    async def test_cancel_preserves_subagent_terminal_outcome_during_drain(
        self, tmp_path, monkeypatch, terminal_status
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.infra import InfraDispatcher
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / f"subagent-drain-terminal-{terminal_status}.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(Task(task_id="t-drain-terminal", title="t", input="goal"))
        daemon._runtime = type("Runtime", (), {})()
        entered = asyncio.Event()
        events = []

        class CompletingRunner:
            async def run(self, spec):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await asyncio.sleep(0)
                    return _Report(ok=terminal_status == "completed")

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        daemon._runtime.subagent_runner = CompletingRunner()
        try:
            disp = SubAgentDispatcher(daemon)
            started = await disp._handle_subagent_run_task(
                {"task_id": "t-drain-terminal", "goal": "g"}
            )
            assert started["status"] == "ok"
            await asyncio.wait_for(entered.wait(), timeout=2)

            result = await InfraDispatcher(daemon)._handle_task_cancel(
                {"task_id": "t-drain-terminal"}
            )

            assert result["status"] == "error"
            assert result["cancellation"]["status"] == terminal_status
            execution_id = daemon._execution_tasks["t-drain-terminal"]
            assert daemon._run_control.state(execution_id)["status"] == terminal_status
            assert daemon._task_store.get("t-drain-terminal").status == terminal_status
            assert not any(event == "task.canceled" for event, payload in events)
        finally:
            await asyncio.gather(
                *daemon._active_executions.values(), return_exceptions=True
            )
            daemon.store.close()
            daemon._task_store.close()
            daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_completed_subagent_with_unresolved_effect_never_reports_completed(
        self, tmp_path, monkeypatch
    ):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-complete-unresolved.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(
            Task(task_id="t-complete-unresolved", title="t", input="goal")
        )
        daemon._runtime = _Runtime(_Runner(_Report(ok=True)))
        events = []
        write_statuses = []
        original_update = daemon._task_store.update_status

        def record_update(task_id, status, **kwargs):
            write_statuses.append(status)
            return original_update(task_id, status, **kwargs)

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon._task_store, "update_status", record_update)
        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        disp = SubAgentDispatcher(daemon)
        try:
            started = await disp._handle_subagent_run_task(
                {"task_id": "t-complete-unresolved", "goal": "g"}
            )
            assert started["status"] == "ok"
            execution_id = daemon._execution_tasks["t-complete-unresolved"]
            state = daemon._run_control.state(execution_id)
            daemon._run_control.begin_external_effect(
                execution_id,
                operation_key="external-op",
                effect_hash="effect-hash",
                fencing_token=state["fencing_token"],
                attempt_id=state["attempt_id"],
            )

            await asyncio.gather(*list(disp._run_task_bg_tasks))

            final = daemon._run_control.state(execution_id)
            task = daemon._task_store.get("t-complete-unresolved")
            assert final["status"] == "outcome_unknown"
            assert final["unresolved_operations"]
            assert task.status == "running"
            assert task.last_result["control_status"] == "outcome_unknown"
            assert task.last_result["cleanup_complete"] is False
            assert "completed" not in write_statuses
            assert not any(event == "task.completed" for event, payload in events)
        finally:
            await asyncio.gather(
                *daemon._active_executions.values(), return_exceptions=True
            )
            daemon.store.close()
            daemon._task_store.close()
            daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_shutdown_reconciles_drained_cancel_timeout(self, tmp_path, monkeypatch):
        from agent_runtime.daemon_server import DaemonServer
        from agent_runtime.dispatchers.infra import InfraDispatcher
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher
        from agent_runtime.task_store import Task, TaskStore

        daemon = DaemonServer(
            socket_path=str(tmp_path / "subagent-stop-timeout-reconcile.sock"),
            ws_port=0,
            cluster_port=0,
            http_port=0,
            store_path=str(tmp_path / "store.db"),
        )
        daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
        daemon._task_store.submit(Task(task_id="t-stop-reconcile", title="t", input="goal"))
        daemon._runtime = type("Runtime", (), {})()
        daemon._cancel_drain_timeout = 0.02
        daemon._shutdown_drain_timeout = 0.02
        entered = asyncio.Event()
        release = asyncio.Event()
        cleaned = asyncio.Event()
        events = []

        class ResistantRunner:
            async def run(self, spec):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    while task.cancelling():
                        task.uncancel()
                    try:
                        await release.wait()
                    finally:
                        cleaned.set()
                    raise

        async def record_event(event, payload, team=""):
            events.append((event, payload))

        monkeypatch.setattr(daemon, "_broadcast_event", record_event)
        daemon._runtime.subagent_runner = ResistantRunner()
        first_stop = None
        try:
            await SubAgentDispatcher(daemon)._handle_subagent_run_task(
                {"task_id": "t-stop-reconcile", "goal": "g"}
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            result = await InfraDispatcher(daemon)._handle_task_cancel(
                {"task_id": "t-stop-reconcile"}
            )
            assert result["status"] == "cancel_timeout"
            execution_id = daemon._execution_tasks["t-stop-reconcile"]

            first_stop = asyncio.create_task(daemon.stop())
            await asyncio.wait_for(first_stop, timeout=2)

            assert not cleaned.is_set()
            assert daemon.store._conn is not None
            assert daemon._task_store is not None
            assert daemon._task_store._conn is not None
            assert daemon._run_control.is_open
            assert daemon._task_store.get("t-stop-reconcile").status == "running"
            assert daemon._run_control.state(execution_id)["status"] == "outcome_unknown"
            assert not any(event == "task.canceled" for event, payload in events)

            release.set()
            await asyncio.gather(
                *daemon._active_executions.values(), return_exceptions=True
            )
            await asyncio.wait_for(daemon.stop(), timeout=2)

            assert cleaned.is_set()
            assert daemon.store._conn is None
            assert daemon._task_store is None
            assert not daemon._run_control.is_open
            assert [event for event, payload in events if event == "task.canceled"] == [
                "task.canceled"
            ]
            control = ActiveRunControl(daemon._run_control.path)
            store = TaskStore(db_path=str(tmp_path / "tasks.db"))
            try:
                assert control.state(execution_id)["status"] == "canceled"
                assert store.get("t-stop-reconcile").status == "canceled"
            finally:
                control.close()
                store.close()
        finally:
            release.set()
            if first_stop is not None and not first_stop.done():
                first_stop.cancel()
                await asyncio.gather(first_stop, return_exceptions=True)
            await asyncio.gather(
                *daemon._active_executions.values(), return_exceptions=True
            )
            daemon.store.close()
            if daemon._task_store is not None:
                daemon._task_store.close()
            daemon._run_control.close()

    @pytest.mark.asyncio
    async def test_run_task_writes_back_completed(self, runner, store, test_daemon):
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher

        runner._report = _Report(ok=True)
        disp = SubAgentDispatcher(test_daemon)
        res = await disp._handle_subagent_run_task(
            {"task_id": "t1", "goal": "goal text", "spec": {"max_turns": 4}}
        )
        assert res["status"] == "ok"
        await list(disp._run_task_bg_tasks)[0]
        task = store.get("t1")
        assert task.status == "completed"
        assert task.last_result["report"] == "final answer"
        assert task.last_result["turns"] == 2
        assert task.last_result["tokens_used"] == 42
        assert runner.spec.max_turns == 4
        assert runner.spec.task == "goal text"

    @pytest.mark.asyncio
    async def test_run_task_requires_task_id(self, store, test_daemon):
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher

        disp = SubAgentDispatcher(test_daemon)
        res = await disp._handle_subagent_run_task({})
        assert res["status"] == "error"
        assert "task_id" in res["message"]

    @pytest.mark.asyncio
    async def test_run_task_writes_back_failed(self, runner, store, test_daemon):
        from agent_runtime.dispatchers.subagent import SubAgentDispatcher

        runner._report = _Report(ok=False)
        disp = SubAgentDispatcher(test_daemon)
        res = await disp._handle_subagent_run_task({"task_id": "t1", "goal": "g"})
        assert res["status"] == "ok"
        await list(disp._run_task_bg_tasks)[0]
        task = store.get("t1")
        assert task.status == "failed"
        assert task.last_error == "boom"
