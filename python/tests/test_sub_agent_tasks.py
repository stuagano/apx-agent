"""Tests for durable async sub-agent tasks — spawn, check and cancel (#1407).

Covers the issue's acceptance criteria with fake sub-agents only (no real
model, no live HTTP): spawn returns a handle before the sub-agent finishes and
check reports running/completed/failed/cancelled; cancel stops a running
sub-agent and refuses a finished one; task state survives a manager restart;
spawned sub-agents run with the caller's identity and fail closed rather than
falling back to the app identity.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from apx_agent._cancellation import CancelToken
from apx_agent._defaults import DatabricksAppsHeaders
from apx_agent._obo import ApxIdentityError
from apx_agent._sub_agent_tasks import (
    CallerIdentity,
    NotCancelableError,
    SubAgentManager,
    SubAgentTaskStore,
    capture_caller_identity,
    make_sub_agent_tools,
)

_JOIN_TIMEOUT_S = 5.0


def _headers(user_id: str | None = "alice", token: str | None = "user-token") -> DatabricksAppsHeaders:
    return DatabricksAppsHeaders(
        host="workspace-host",
        user_name=user_id,
        user_id=user_id,
        user_email=None,
        request_id=None,
        token=SecretStr(token) if token is not None else None,
        auth_headers=None,
    )


def _identity(user_id: str | None = "alice", token: str | None = "user-token") -> CallerIdentity:
    return CallerIdentity(owner=user_id, token=token, host="workspace-host")


def _await_status(
    manager: SubAgentManager, identity: CallerIdentity, task_id: str, status: str
) -> dict[str, Any]:
    """Poll check until the task reaches *status* (bounded — deadlocks fail)."""
    deadline = time.monotonic() + _JOIN_TIMEOUT_S
    while time.monotonic() < deadline:
        record = manager.check(identity=identity, task_id=task_id)[0]
        if record.status == status:
            return record.model_dump()
        time.sleep(0.01)
    raise AssertionError(
        f"task {task_id} never reached {status}: "
        f"{manager.check(identity=identity, task_id=task_id)[0].model_dump()}"
    )


def _tools_by_name(manager: SubAgentManager) -> dict[str, Any]:
    return {fn.__name__: fn for fn in make_sub_agent_tools(manager)}


# ---------------------------------------------------------------------------
# Criterion 1 — spawn returns a handle early; check reports all four states
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawn_returns_handle_before_finish_and_check_reports_states(tmp_path):
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path), max_concurrent=8)
    release = threading.Event()
    started = threading.Event()

    async def slow(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return f"done: {message}"

    async def quick(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        return f"quick: {message}"

    async def failer(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        raise RuntimeError("boom")

    manager.register_target("slow", slow)
    manager.register_target("quick", quick)
    manager.register_target("failer", failer)
    tools = _tools_by_name(manager)
    identity = _identity()

    # spawn returns the handle while the sub-agent is still blocked.
    payload = json.loads(await tools["spawn_sub_agent"]("slow", "job", headers=_headers()))
    slow_id = payload["task_id"]
    assert payload["status"] == "running"
    assert started.wait(_JOIN_TIMEOUT_S), "worker never started"

    running = json.loads(await tools["check_sub_agents"](headers=_headers(), task_id=slow_id))
    assert running["status"] == "running"
    assert "result" not in running

    release.set()
    done = _await_status(manager, identity, slow_id, "completed")
    assert done["result"] == "done: job"

    quick_id = manager.spawn("quick", "q", identity=identity).id
    assert _await_status(manager, identity, quick_id, "completed")["result"] == "quick: q"

    fail_id = manager.spawn("failer", "f", identity=identity).id
    failed = _await_status(manager, identity, fail_id, "failed")
    assert "boom" in failed["error"]

    # cancelled state shows up too (full cancel behavior is tested below).
    release.clear()
    cancel_id = manager.spawn("slow", "c", identity=identity).id
    manager.cancel(cancel_id, identity=identity)
    cancelled = _await_status(manager, identity, cancel_id, "cancelled")
    assert cancelled["error"] == "cancelled via cancel_sub_agent"

    # check without a task id lists every task the caller owns.
    listing = json.loads(await tools["check_sub_agents"](headers=_headers()))
    by_id = {t["task_id"]: t["status"] for t in listing["tasks"]}
    assert by_id[slow_id] == "completed"
    assert by_id[quick_id] == "completed"
    assert by_id[fail_id] == "failed"
    assert by_id[cancel_id] == "cancelled"


def test_check_reports_bounded_activity_tail(tmp_path):
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))

    def quick(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        return "ok"

    manager.register_target("quick", quick)
    identity = _identity()
    record = manager.spawn("quick", "q", identity=identity)
    done = _await_status(manager, identity, record.id, "completed")
    assert any("spawned" in entry for entry in done["activity"])
    assert any("completed" in entry for entry in done["activity"])
    assert len(done["activity"]) <= 20


# ---------------------------------------------------------------------------
# Criterion 2 — cancel stops a running sub-agent; finished is not cancelable
# ---------------------------------------------------------------------------


def test_cancel_stops_running_sub_agent_for_real(tmp_path):
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))
    started = threading.Event()
    observed_cancel = threading.Event()

    async def forever(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        started.set()
        try:
            while True:
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            observed_cancel.set()
            raise

    manager.register_target("forever", forever)
    identity = _identity()
    record = manager.spawn("forever", "x", identity=identity)
    assert started.wait(_JOIN_TIMEOUT_S)

    cancelled = manager.cancel(record.id, identity=identity)
    assert cancelled.status == "cancelled"

    # Real cancellation: the worker coroutine was cancelled, not abandoned.
    assert observed_cancel.wait(_JOIN_TIMEOUT_S)
    assert manager.check(identity=identity, task_id=record.id)[0].status == "cancelled"


def test_cancel_finished_task_is_a_clear_not_cancelable_result(tmp_path):
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))

    def quick(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        return "ok"

    manager.register_target("quick", quick)
    identity = _identity()
    record = manager.spawn("quick", "q", identity=identity)
    _await_status(manager, identity, record.id, "completed")

    with pytest.raises(NotCancelableError, match="not cancelable: already completed"):
        manager.cancel(record.id, identity=identity)


@pytest.mark.asyncio
async def test_cancel_tool_reports_not_cancelable_for_finished_task(tmp_path):
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))

    def quick(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        return "ok"

    manager.register_target("quick", quick)
    identity = _identity()
    record = manager.spawn("quick", "q", identity=identity)
    _await_status(manager, identity, record.id, "completed")

    tools = _tools_by_name(manager)
    result = await tools["cancel_sub_agent"](record.id, headers=_headers())
    assert "not cancelable" in result
    assert "completed" in result


def test_cancel_and_check_hide_other_callers_tasks(tmp_path):
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))
    release = threading.Event()

    def slow(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        release.wait(_JOIN_TIMEOUT_S)
        return "ok"

    manager.register_target("slow", slow)
    alice = _identity("alice")
    bob = _identity("bob")
    record = manager.spawn("slow", "x", identity=alice)
    try:
        with pytest.raises(KeyError):
            manager.check(identity=bob, task_id=record.id)
        with pytest.raises(KeyError):
            manager.cancel(record.id, identity=bob)
        assert manager.check(identity=bob) == []
    finally:
        release.set()


# ---------------------------------------------------------------------------
# Criterion 3 — durable state survives a restart
# ---------------------------------------------------------------------------


def test_task_state_survives_a_manager_restart(tmp_path):
    store_dir = tmp_path / "tasks"
    manager_a = SubAgentManager(store=SubAgentTaskStore(store_dir))

    def quick(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        return f"quick: {message}"

    never = threading.Event()

    def blocked(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        never.wait(_JOIN_TIMEOUT_S)
        return "unreachable"

    manager_a.register_target("quick", quick)
    manager_a.register_target("blocked", blocked)
    identity = _identity()
    done_id = manager_a.spawn("quick", "q", identity=identity).id
    assert _await_status(manager_a, identity, done_id, "completed")["result"] == "quick: q"
    blocked_id = manager_a.spawn("blocked", "b", identity=identity).id

    # The persisted record on disk really carries the state (read-after-write).
    on_disk = json.loads((store_dir / f"{done_id}.json").read_text(encoding="utf-8"))
    assert on_disk["status"] == "completed"
    assert on_disk["result"] == "quick: q"

    # A new manager over the same store — the "restart" — reads both handles.
    manager_b = SubAgentManager(store=SubAgentTaskStore(store_dir))
    finished = manager_b.check(identity=identity, task_id=done_id)[0]
    assert finished.status == "completed"
    assert finished.result == "quick: q"

    # A task that was running when the process died comes back truthfully
    # failed — never a handle that looks alive forever.
    orphaned = manager_b.check(identity=identity, task_id=blocked_id)[0]
    assert orphaned.status == "failed"
    assert "process restarted" in orphaned.error

    never.set()  # let manager_a's daemon worker exit


# ---------------------------------------------------------------------------
# Criterion 4 — caller identity, never the app identity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawned_sub_agent_runs_with_the_callers_identity(tmp_path, monkeypatch):
    """The caller's OBO token rides the spawned remote hop — the same per-hop
    trust rule as the sync delegation path, snapshotted at spawn time."""
    posted: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/agent.json":
            return httpx.Response(200, json={"name": "peer", "description": "d", "skills": []})
        posted.append(request)
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "peer answer"}],
                    }
                ]
            },
        )

    transport = httpx.MockTransport(_handler)
    real = httpx.AsyncClient

    class _Routed(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs) -> None:
            kwargs.setdefault("transport", transport)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Routed)

    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))
    manager.register_remote_target("peer", "http://peer.internal")
    identity = _identity(user_id="alice", token="user-token")
    record = manager.spawn("peer", "hello", identity=identity)
    done = _await_status(manager, identity, record.id, "completed")
    assert done["result"] == "peer answer"

    (request,) = posted
    assert request.headers["Authorization"] == "Bearer user-token"
    assert request.headers["X-Forwarded-Access-Token"] == "user-token"


def test_capture_identity_resolves_durable_host_token_at_spawn_time():
    """The durable host's request-user token is resolved NOW — the background
    task must never call auth_headers() after the request context closed."""
    calls: list[str] = []

    def _auth_headers() -> dict[str, str]:
        calls.append("called")
        return {"Authorization": "Bearer durable-token"}

    headers = DatabricksAppsHeaders(
        host="h",
        user_name=None,
        user_id="alice",
        user_email=None,
        request_id=None,
        token=None,
        auth_headers=_auth_headers,
    )
    identity = capture_caller_identity(headers)
    assert identity.token == "durable-token"
    assert identity.owner == "alice"
    assert calls == ["called"]


@pytest.mark.asyncio
async def test_spawn_fails_closed_without_caller_identity_in_apps(tmp_path, monkeypatch):
    """In the Apps runtime, a caller with no user token must not spawn a
    sub-agent as the app service principal — the spawn fails, nothing runs."""
    monkeypatch.setenv("DATABRICKS_APP_NAME", "some-app")
    ran = threading.Event()

    def target(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        ran.set()
        return "should never run"

    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))
    manager.register_target("target", target)
    tools = _tools_by_name(manager)

    with pytest.raises(ApxIdentityError):
        await tools["spawn_sub_agent"]("target", "x", headers=_headers(token=None))
    assert not ran.is_set()
    assert manager.targets == ["target"]
    # No task was persisted either — fail before any state exists.
    assert list(tmp_path.glob("*.json")) == []


def test_capture_identity_allows_local_dev_without_token(monkeypatch):
    """Outside the Apps runtime (local dev) a token-less caller is fine — the
    remote hop falls back to ambient SDK credentials like the sync path."""
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    identity = capture_caller_identity(_headers(token=None))
    assert identity.token is None


# ---------------------------------------------------------------------------
# Tool behavior — errors are clear strings, bounds are enforced
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawn_unknown_sub_agent_returns_a_clear_error(tmp_path):
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))
    manager.register_target("known", lambda m, i, t: "ok")
    tools = _tools_by_name(manager)
    result = await tools["spawn_sub_agent"]("nope", "x", headers=_headers())
    assert "cannot spawn sub-agent" in result
    assert "nope" in result
    assert "known" in result


# ---------------------------------------------------------------------------
# Registry fallback: spawn accepts a registered agent name (#1439)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawn_resolves_a_registered_agent_name(tmp_path, monkeypatch):
    """An undeclared name resolves through the agent registry and spawns."""
    resolved: list[str] = []

    def _fake_resolve(name, *, stage="prod", registry_table=None):
        resolved.append(name)
        return "http://peer.internal"

    class _FakeRemote:
        def __init__(self, card_url):
            self.card_url = card_url

        async def _run_with_incoming_headers(self, messages, forwarded):
            return "remote done"

    monkeypatch.setenv("APX_REGISTRY_TABLE", "c.apx.agent_registry")
    monkeypatch.setattr("apx_agent._publish.resolve_agent_endpoint", _fake_resolve)
    monkeypatch.setattr("apx_agent._remote.RemoteDatabricksAgent", _FakeRemote)

    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))
    tools = _tools_by_name(manager)
    identity = _identity()
    payload = json.loads(await tools["spawn_sub_agent"]("billing", "job", headers=_headers()))
    assert payload["status"] == "running"
    assert resolved == ["billing"]
    assert "billing" in manager.targets
    done = _await_status(manager, identity, payload["task_id"], "completed")
    assert done["result"] == "remote done"


@pytest.mark.asyncio
async def test_spawn_registry_resolution_failure_names_the_agent(tmp_path, monkeypatch):
    def _boom(name, *, stage="prod", registry_table=None):
        raise KeyError(f"no agent named {name!r} in registry c.apx.agent_registry")

    monkeypatch.setenv("APX_REGISTRY_TABLE", "c.apx.agent_registry")
    monkeypatch.setattr("apx_agent._publish.resolve_agent_endpoint", _boom)

    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))
    manager.register_target("known", lambda m, i, t: "ok")
    tools = _tools_by_name(manager)
    result = await tools["spawn_sub_agent"]("ghost", "x", headers=_headers())
    assert "cannot spawn sub-agent" in result
    assert "ghost" in result
    assert "known" in result  # the declared-targets hint survives
    assert "no agent named 'ghost'" in result


@pytest.mark.asyncio
async def test_spawn_without_a_registry_keeps_the_declared_error(tmp_path, monkeypatch):
    monkeypatch.delenv("APX_REGISTRY_TABLE", raising=False)

    def _boom(*_a, **_k):
        raise AssertionError("no registry configured — resolution must not run")

    monkeypatch.setattr("apx_agent._publish.resolve_agent_endpoint", _boom)
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path))
    manager.register_target("known", lambda m, i, t: "ok")
    tools = _tools_by_name(manager)
    result = await tools["spawn_sub_agent"]("nope", "x", headers=_headers())
    assert "cannot spawn sub-agent" in result
    assert "nope" in result
    assert "known" in result


@pytest.mark.asyncio
async def test_concurrent_spawn_limit_is_enforced(tmp_path):
    manager = SubAgentManager(store=SubAgentTaskStore(tmp_path), max_concurrent=1)
    release = threading.Event()

    def slow(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        release.wait(_JOIN_TIMEOUT_S)
        return "ok"

    manager.register_target("slow", slow)
    tools = _tools_by_name(manager)
    try:
        first = json.loads(await tools["spawn_sub_agent"]("slow", "1", headers=_headers()))
        assert first["status"] == "running"
        result = await tools["spawn_sub_agent"]("slow", "2", headers=_headers())
        assert "concurrent sub-agent limit (1)" in result
    finally:
        release.set()


def test_finished_tasks_are_evicted_past_the_retention_bound(tmp_path):
    store_dir = tmp_path / "tasks"
    manager = SubAgentManager(store=SubAgentTaskStore(store_dir), max_finished=2)

    def quick(message: str, identity: CallerIdentity, token: CancelToken) -> str:
        return "ok"

    manager.register_target("quick", quick)
    identity = _identity()
    ids = []
    for i in range(4):
        task_id = manager.spawn("quick", str(i), identity=identity).id
        _await_status(manager, identity, task_id, "completed")
        ids.append(task_id)

    remaining = manager.check(identity=identity)
    assert [r.id for r in remaining] == ids[2:]
    # The evicted records are gone from disk too.
    assert {p.name for p in store_dir.glob("*.json")} == {f"{i}.json" for i in ids[2:]}


# ---------------------------------------------------------------------------
# Wiring — a declared sub_agent becomes spawnable and the lifecycle tools appear
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_declared_sub_agent_is_spawnable_and_lifecycle_tools_registered(
    tmp_path, monkeypatch
):
    """The wiring hook (#1407): fetch_remote_tools registers every materialized
    sub-agent as a spawnable target and adds the three lifecycle tools once —
    advertised and callable stay the same thing."""
    from unittest.mock import MagicMock

    from apx_agent import LlmAgent

    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(
        "apx_agent._sub_agent_tasks.default_store",
        lambda: SubAgentTaskStore(tmp_path),
    )

    async def fake_card(self: Any, client: Any, base_url: str, auth_headers: dict[str, str]):
        return {"name": "peer-agent", "description": "d", "skills": []}

    monkeypatch.setattr("apx_agent._agents.LlmAgent._fetch_sub_agent_card", fake_card)

    agent = LlmAgent(tools=[], instructions="Orchestrate.")
    agent._sub_agent_urls = ["https://peer.example.com"]
    await agent.fetch_remote_tools()

    names = {fn.__name__ for fn in agent._tool_fns}
    assert {"peer_agent", "spawn_sub_agent", "check_sub_agents", "cancel_sub_agent"} <= names
    manager = agent._sub_agent_manager
    assert manager is not None
    assert manager.targets == ["peer_agent"]

    # A repeated fetch (hot path) registers nothing twice.
    await agent.fetch_remote_tools()
    assert [fn.__name__ for fn in agent._tool_fns].count("spawn_sub_agent") == 1
