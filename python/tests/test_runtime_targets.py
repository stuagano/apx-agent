"""Peer compilation targets must execute tools and refuse unsupported contracts."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from apx_agent import Dependencies, LlmAgent


class ToolModel(BaseChatModel):
    """Deterministic model; the real graph must dispatch the requested tool."""

    @property
    def _llm_type(self) -> str:
        return "target-test"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ToolModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None,
                  **kwargs: Any) -> ChatResult:
        if isinstance(messages[-1], ToolMessage):
            reply = AIMessage(content=f"Recorded {messages[-1].content}")
        else:
            reply = AIMessage(content="", tool_calls=[{
                "name": "record", "args": {"value": "proof"}, "id": "call-proof",
            }])
        reply.usage_metadata = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        return ChatResult(generations=[ChatGeneration(message=reply)])


@pytest.mark.parametrize("identity", ["service", "user", "memory"])
def test_native_manifest_uses_existing_authorization_contract(
    identity: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ctk import Artifact, verify
    from databricks_agentbricks.projects.agent_project import AgentProject
    from databricks_agentkit.runtime.auth import InvocationAuthPolicy
    from apx_agent import AgentConfig, ResourceSpec, require_user_api_scopes
    from apx_agent._apps_authorization import compile_authorization_plan
    from apx_agent._durable_agent import build_native_manifest
    from apx_agent._resources import attach_resources

    def lookup(ws: Dependencies.UserClient) -> str:
        """Use the authenticated user's SQL service."""
        return "ok"

    attach_resources(lookup, [ResourceSpec(kind="sql_warehouse", identifier="warehouse")])
    require_user_api_scopes(lookup, ["sql", "catalog.catalogs:read"])
    agent = LlmAgent(name="native", tools=[lookup] if identity == "user" else [])
    config = AgentConfig(name="native", target="durable_agent_server",
                         memory={"type": "managed", "store_name": "agent-memory"} if identity == "memory" else None)
    plan = compile_authorization_plan(agent, model=config.model)
    manifest = tmp_path / "agent.toml"
    manifest.write_text(build_native_manifest(config=config, authorization_plan=plan, agent=agent))
    verify(Artifact(str(manifest), must_contain="[auth.user]"))
    project = AgentProject.load(tmp_path)
    assert project.user_auth.required == (identity != "service")
    assert project.user_auth.additional_api_scopes == (plan.user_api_scopes if identity != "service" else ())
    if identity == "user":
        assert project.user_auth.additional_api_scopes.count("sql") == 1
        assert "catalog.catalogs:read" in project.user_auth.additional_api_scopes
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    assert InvocationAuthPolicy.from_manifest().requires_user == (identity != "service")


@pytest.fixture
def execution(monkeypatch: pytest.MonkeyPatch) -> Any:
    effects: list[str] = []

    def record(value: str) -> str:
        """Record a value and return it."""
        effects.append(value)
        return value

    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: ToolModel())
    ws = MagicMock()
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda **k: ws)
    return SimpleNamespace(agent=LlmAgent(name="proof", tools=[record]), effects=effects, ws=ws)


def test_responses_target_executes_existing_tool(execution: Any) -> None:
    from apx_agent import compile_agent

    compiled = compile_agent(execution.agent, target="responses_agent", model="test-model")
    from mlflow.pyfunc import ResponsesAgent

    assert isinstance(compiled, ResponsesAgent)
    result = compiled.predict({"input": [{"role": "user", "content": "record"}]})
    assert execution.effects == ["proof"]
    assert "Recorded proof" in result.model_dump_json()


@pytest.mark.parametrize("target", ["responses_agent", "durable_agent_server"])
def test_only_responses_target_warns_deprecated(execution: Any, target: str) -> None:
    """ADR 0001: responses_agent is deprecated; the durable target compiles silently."""
    import warnings

    from apx_agent import compile_agent

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        compile_agent(execution.agent, target=target, model="test", service_ws=execution.ws)
    deprecations = [w for w in caught if issubclass(w.category, FutureWarning) and "responses_agent" in str(w.message)]
    assert len(deprecations) == (1 if target == "responses_agent" else 0)
    if deprecations:
        assert "durable_agent_server" in str(deprecations[0].message)
        assert deprecations[0].filename == __file__  # stacklevel points at the caller


def test_responses_target_resolves_declared_session(execution: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import AgentConfig, compile_agent

    monkeypatch.chdir(tmp_path)
    model = compile_agent(execution.agent, config=AgentConfig(name="proof", model="test", target="responses_agent", session={"type": "inmemory"}))
    model.predict({"input": [{"role": "user", "content": "record"}], "custom_inputs": {"thread_id": "declared"}})
    store = model.conversation_store
    assert store.get_conversation("declared") is not None
    assert "Recorded proof" in str(store.list_items("declared").data)
    assert execution.effects == ["proof"]


def test_mlflow_model_roundtrip_predict_and_stream(execution: Any, tmp_path: Path) -> None:
    import mlflow.pyfunc
    from ctk import Artifact, verify
    from apx_agent import compile_agent

    compiled = compile_agent(execution.agent, target="responses_agent", model="test-model")
    request = {"input": [{"role": "user", "content": "record"}]}
    # Save after use: cached runtime handlers must not leak into the artifact.
    compiled.predict(request)
    path = tmp_path / "model"
    mlflow.pyfunc.save_model(str(path), python_model=compiled, pip_requirements=[])
    verify(Artifact(str(path / "MLmodel"), min_bytes=100, must_contain="responses"))
    loaded = mlflow.pyfunc.load_model(str(path))
    import cloudpickle

    with (path / "python_model.pkl").open("rb") as source:
        restored = cloudpickle.load(source)
    assert restored._handlers is None
    assert "Recorded proof" in str(loaded.predict(request))
    events = list(loaded.predict_stream(request))
    assert any(event["type"] == "response.output_item.done" for event in events)
    assert "Recorded proof" in str(events)


def test_mlflow_initialization_is_shared_across_concurrent_callers(execution: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from apx_agent import compile_agent
    from apx_agent import _mlflow_model

    real_compile = _mlflow_model.compile_to_responses_agent
    calls: list[Any] = []

    def compile_once(*args: Any, **kwargs: Any) -> Any:
        result = real_compile(*args, **kwargs)
        calls.append(result)
        return result

    monkeypatch.setattr(_mlflow_model, "compile_to_responses_agent", compile_once)
    model = compile_agent(execution.agent, target="responses_agent", model="test")
    barrier = Barrier(4)

    def initialize() -> Any:
        barrier.wait(timeout=5)
        return model._compiled()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: initialize(), range(4)))
    assert len(calls) == 1
    assert all(result is results[0] for result in results)


def test_unsupported_requirement_fails_before_optional_import(execution: Any) -> None:
    from apx_agent import RuntimeRequirements, compile_agent

    with pytest.raises(ValueError, match="recovery"):
        compile_agent(
            execution.agent, target="durable_agent_server", model="test-model",
            requirements=RuntimeRequirements(recovery=True),
        )
    assert execution.effects == []


def test_report_describes_binding_without_claiming_durability(execution: Any) -> None:
    from apx_agent import RuntimeRequirements, inspect_target

    report = inspect_target(
        execution.agent, target="durable_agent_server",
        requirements=RuntimeRequirements(sessions=True, recovery=True),
        checkpointer=InMemorySaver(),
    )
    assert report.capabilities["sessions"].supported
    assert not report.capabilities["recovery"].supported
    assert report.unsatisfied == ["recovery"]
    assert "restart" in report.capabilities["sessions"].detail


def test_unknown_target_is_rejected(execution: Any) -> None:
    from apx_agent import inspect_target

    with pytest.raises(ValueError, match="Unknown"):
        inspect_target(execution.agent, target="typo")


@pytest.mark.parametrize("requirement", ["sessions", "approvals", "long_term_memory", "recovery"])
def test_unbound_durable_requirements_fail(execution: Any, requirement: str) -> None:
    from apx_agent import RuntimeRequirements, compile_agent

    with pytest.raises(ValueError, match=requirement):
        compile_agent(
            execution.agent, target="durable_agent_server", model="test-model",
            requirements=RuntimeRequirements(**{requirement: True}),
        )


def test_native_handler_uses_graph_without_responses(execution: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Durable target called ResponsesAgent")

    monkeypatch.setattr("apx_agent._responses_agent.compile_to_responses_agent", forbidden)
    handlers = compile_durable_handlers(execution.agent, model="test-model", service_ws=execution.ws)
    context = SimpleNamespace(request_auth=None, session_id="session-one", is_recovery=False)
    result = asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "record"}]}, context))
    assert execution.effects == ["proof"]
    assert result["status"] == "completed"
    assert result["messages"][-1]["content"] == "Recorded proof"
    assert "output" not in result


def test_native_checkpoint_history_and_output_slicing(execution: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    saver = InMemorySaver()
    handlers = compile_durable_handlers(
        execution.agent, model="test-model", service_ws=execution.ws, checkpointer=saver,
    )
    context = SimpleNamespace(request_auth=None, session_id="thread", is_recovery=False)
    payload = {"messages": [{"role": "user", "content": "record"}]}
    first = asyncio.run(handlers.invoke(payload, context))
    second = asyncio.run(handlers.invoke(payload, context))
    assert len(first["messages"]) == len(second["messages"]) == 3
    assert execution.effects == ["proof", "proof"]
    assert len(list(saver.list(None))) > 2


@pytest.mark.parametrize("payload", [
    {"messages": [], "resume": "approve"},
    {"messages": [], "custom_inputs": {"approval": "approve"}},
    {"messages": [], "user_token": "not-a-credential"},
])
def test_invalid_native_requests_do_not_execute(execution: Any, payload: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    handlers = compile_durable_handlers(execution.agent, model="test-model", service_ws=execution.ws)
    context = SimpleNamespace(request_auth=None, session_id="thread", is_recovery=False)
    with pytest.raises(ValueError):
        asyncio.run(handlers.invoke(payload, context))
    assert execution.effects == []


def test_payload_session_cannot_bypass_native_session_queue(execution: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws,
                                        checkpointer=InMemorySaver())
    context = SimpleNamespace(request_auth=None, session_id="native", is_recovery=False)
    with pytest.raises(ValueError, match="top-level"):
        asyncio.run(handlers.invoke({"session_id": "other", "messages": []}, context))
    assert execution.effects == []


@pytest.mark.parametrize("kwargs", [
    {"session_store": ""},
    {"session_store": "managed", "checkpointer": InMemorySaver()},
])
def test_conflicting_session_bindings_rejected(execution: Any, kwargs: Any) -> None:
    from apx_agent import compile_agent

    with pytest.raises(ValueError, match="session_store"):
        compile_agent(execution.agent, target="durable_agent_server", model="test", **kwargs)


def test_composite_agent_compiles_durable_without_managed_session(execution: Any) -> None:
    """A durable target auto-attaches a managed session, but composite agents
    (KeywordRouter/SequentialAgent — not LlmAgent) can't carry one. Compilation
    must drop it gracefully, not raise, so composite agents reach durable."""
    from apx_agent import AgentConfig, KeywordRouter, compile_agent

    router = KeywordRouter(branches=[("x", execution.agent, ["x"])], default=execution.agent)
    config = AgentConfig(name="composite", model="test", target="durable_agent_server")
    assert config.session is not None and config.session.type == "managed"
    # Must not raise "session_store currently requires LlmAgent".
    app = compile_agent(router, config=config, model="test", service_ws=execution.ws)
    assert app is not None


def test_explicit_session_store_on_composite_still_requires_llm_agent(execution: Any) -> None:
    """Dropping the auto-attached session must not hide a real caller mistake."""
    from apx_agent import AgentConfig, KeywordRouter, compile_agent

    router = KeywordRouter(branches=[("x", execution.agent, ["x"])], default=execution.agent)
    config = AgentConfig(name="composite", model="test", target="durable_agent_server")
    with pytest.raises(ValueError, match="session_store currently requires LlmAgent"):
        compile_agent(
            router, config=config, model="test", service_ws=execution.ws,
            session_store="caller-sessions",
        )


@pytest.mark.parametrize("composite", [True, False])
def test_staged_native_manifest_omits_session_store_for_composites(
    execution: Any, tmp_path: Path, composite: bool,
) -> None:
    """#905: the staged agent.toml is the contract deploy ships. A composite
    must not declare the auto-attached managed session; an LlmAgent must."""
    import tomllib
    from ctk import Artifact, verify
    from apx_agent import AgentConfig, KeywordRouter
    from apx_agent._apps_authorization import compile_authorization_plan
    from apx_agent._durable_agent import build_native_manifest

    config = AgentConfig(
        name="staged", model="test", target="durable_agent_server",
        memory={"type": "managed", "store_name": "agent-memory"},
    )
    assert config.session is not None and config.session.type == "managed"
    leaf = execution.agent
    agent = KeywordRouter(branches=[("x", leaf, ["x"])], default=leaf) if composite else leaf
    # The router's two edges share one leaf; compile the plan from that leaf so
    # this test stays about the staged session contract, not name uniqueness.
    plan = compile_authorization_plan(leaf, model=config.model)
    staged = tmp_path / ".build"
    staged.mkdir()
    manifest = staged / "agent.toml"
    manifest.write_text(build_native_manifest(config=config, authorization_plan=plan, agent=agent))
    verify(Artifact(str(manifest), min_bytes=1, must_contain="[auth.user]"))
    loaded = tomllib.loads(manifest.read_text())
    assert loaded["memory_store"]["name"] == "agent-memory"
    if composite:
        verify(Artifact(str(manifest), must_not_contain="[session_store]"))
        assert "session_store" not in loaded
    else:
        verify(Artifact(str(manifest), must_contain="[session_store]"))
        assert loaded["session_store"]["name"] == config.session.store_name


def test_request_user_auth_never_falls_back_to_app(execution: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    handlers = compile_durable_handlers(execution.agent, model="test-model", service_ws=execution.ws)
    context = SimpleNamespace(request_auth=SimpleNamespace(), session_id="thread", is_recovery=False)
    with pytest.raises(ValueError, match="user_identity"):
        asyncio.run(handlers.invoke({"messages": []}, context))
    assert execution.effects == []


def test_declared_user_tool_requires_native_auth(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from databricks_agentkit.runtime.auth import RequestAuthContext
    from apx_agent import compile_agent
    from apx_agent._durable_agent import compile_durable_handlers

    received: list[Any] = []

    def record(value: str, ws: Dependencies.UserClient, principal: Dependencies.Principal) -> str:
        """Record with the current user's identity."""
        received.append((ws, principal))
        return value

    agent = LlmAgent(name="identity", tools=[record])
    handlers = compile_durable_handlers(agent, model="test", service_ws=execution.ws, checkpointer=InMemorySaver())
    context = SimpleNamespace(request_auth=None, session_id="same", is_recovery=False)
    with pytest.raises(ValueError, match="user_identity"):
        asyncio.run(handlers.invoke([{"role": "user", "content": "record"}], context))
    assert not received
    user = MagicMock()
    user.current_user.me.return_value.id = "user-a"
    monkeypatch.setattr(RequestAuthContext, "client_for", lambda self, mode: user)
    context.request_auth = RequestAuthContext(token=None, principal="user-a", local=True)
    asyncio.run(handlers.invoke([{"role": "user", "content": "record"}], context))
    assert received == [(user, "user-a")]
    assert received[0][0] is not execution.ws
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    app = compile_agent(agent, target="durable_agent_server", model="test", service_ws=execution.ws)
    assert app.auth_policy.requires_user


@pytest.mark.parametrize("dependency", [Dependencies.Headers, Dependencies.Request])
def test_raw_request_dependencies_remain_rejected(dependency: Any) -> None:
    from apx_agent import inspect_target

    def record(value: str, context: Any) -> str:
        """Needs the complete original request context."""
        return value

    record.__annotations__["context"] = dependency
    report = inspect_target(LlmAgent(tools=[record]), target="durable_agent_server")
    assert report.unsatisfied == ["user_identity"]


def test_native_http_auth_isolates_same_invocation_and_session_ids(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from databricks_agentkit.runtime.auth import RequestAuthContext
    from fastapi.testclient import TestClient
    from apx_agent import compile_agent

    principals: list[str] = []

    def record(value: str, principal: Dependencies.Principal) -> str:
        """Record the principal resolved from the SDK user client."""
        principals.append(principal)
        return value

    def user_client(auth: Any, mode: str) -> Any:
        assert mode == "user"
        user = MagicMock()
        user.current_user.me.return_value.id = auth.namespace("principal", "verified")
        return user

    monkeypatch.setattr(RequestAuthContext, "client_for", user_client)
    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    app = compile_agent(LlmAgent(name="users", tools=[record]), target="durable_agent_server",
                        model="test", service_ws=execution.ws, checkpointer=InMemorySaver())
    # Use the real SDK ingress parser and namespacing with a local Runtime Store;
    # only the outbound user-client lookup is substituted above.
    monkeypatch.delenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL")
    monkeypatch.setenv("DATABRICKS_APP_NAME", "identity-proof")
    body = {"id": str(uuid.uuid4()), "session_id": "same-session",
            "input": [{"role": "user", "content": "record"}]}
    with TestClient(app) as client:
        assert client.post("/api/invocations", json=body).status_code == 401
        for principal in ["alice", "bob", "alice"]:
            headers = {"X-Forwarded-User": principal, "X-Forwarded-Access-Token": "synthetic-test-credential"}
            response = client.post("/api/invocations", json=body, headers=headers)
            assert response.status_code == 200, response.text
            assert len(response.json()["output"]["messages"]) == 3
            saved = client.get(f"/api/invocations/{body['id']}", headers=headers)
            assert saved.status_code == 200
            assert "synthetic-test-credential" not in saved.text
    assert len(principals) == 2 and principals[0] != principals[1]


def test_session_history_reads_the_callers_checkpoint(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # #978: chat reload reads the transcript from the checkpointer the turn wrote, under the same
    # SDK-namespaced session and user principal; another user's same session_id reads nothing.
    from databricks_agentkit.runtime.auth import RequestAuthContext
    from fastapi.testclient import TestClient
    from apx_agent import compile_agent

    def record(value: str, principal: Dependencies.Principal) -> str:
        """Record a value as the signed-in user (makes the App request-user auth)."""
        return value

    def user_client(auth: Any, mode: str) -> Any:
        user = MagicMock()
        user.current_user.me.return_value.id = auth.namespace("principal", "verified")
        return user

    monkeypatch.setattr(RequestAuthContext, "client_for", user_client)
    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    app = compile_agent(LlmAgent(name="users", tools=[record]), target="durable_agent_server",
                        model="test", service_ws=execution.ws, checkpointer=InMemorySaver())
    monkeypatch.delenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL")
    monkeypatch.setenv("DATABRICKS_APP_NAME", "history-proof")
    alice = {"X-Forwarded-User": "alice", "X-Forwarded-Access-Token": "synthetic-test-credential"}
    bob = {"X-Forwarded-User": "bob", "X-Forwarded-Access-Token": "synthetic-test-credential"}
    body = {"id": str(uuid.uuid4()), "session_id": "s1", "input": [{"role": "user", "content": "record"}]}
    assert app.auth_policy.requires_user
    with TestClient(app) as client:
        assert client.post("/api/invocations", json=body, headers=alice).status_code == 200
        history = client.get("/api/session/history", params={"session_id": "s1"}, headers=alice)
        assert history.status_code == 200, history.text
        messages = history.json()["messages"]
        assert [m["type"] for m in messages] == ["human", "ai", "tool", "ai"]
        assert messages[0]["content"] == "record" and messages[-1]["content"] == "Recorded proof"
        assert "synthetic-test-credential" not in history.text
        assert client.get("/api/session/history", params={"session_id": "s1"}, headers=bob).json()["messages"] == []
        assert client.get("/api/session/history", params={"session_id": "s1"}).status_code == 401


def test_declared_memory_is_not_silently_ignored() -> None:
    from apx_agent import compile_agent

    with pytest.raises(ValueError, match="long_term_memory"):
        compile_agent(LlmAgent(memory="inmemory"), target="durable_agent_server", model="test")


def test_native_declared_managed_memory_writes_under_verified_principal(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from databricks_agentkit.runtime.auth import RequestAuthContext
    from apx_agent import AgentConfig, compile_agent
    from apx_agent._memory import RecallOptions
    from apx_agent._durable_agent import compile_durable_handlers

    class MemoryModel(ToolModel):
        def _generate(self, messages: Any, **kwargs: Any) -> ChatResult:
            if isinstance(messages[-1], ToolMessage):
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="saved"))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[
                {"name": "remember", "args": {"content": "Prefers tea"}, "id": "memory-call"},
            ]))])

    records: dict[str, list[dict[str, Any]]] = {}

    def api(method: str, path: str, *, query: Any = None, body: Any = None) -> Any:
        if path.endswith("/entries") and method == "POST":
            entry = {**body, "name": "memory-stores/agent-memory/entries/entry-1"}
            records.setdefault(body["actor_id"], []).append(entry)
            return entry
        if path.endswith(":search"):
            return {"results": [{"managed_memory_entry": item, "score": 1.0}
                                for item in records.get(body["actor_id"], [])]}
        assert method == "GET" and path.endswith("agent-memory"), path
        return {"name": "memory-stores/agent-memory", "display_name": "agent-memory"}

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: MemoryModel())
    execution.ws.api_client.do.side_effect = api
    user = MagicMock()
    user.current_user.me.return_value.id = "alice"
    monkeypatch.setattr(RequestAuthContext, "client_for", lambda self, mode: user)
    config = AgentConfig(name="memory-proof", target="durable_agent_server", model="test",
                         memory={"type": "managed", "store_name": "agent-memory"})
    agent = LlmAgent(name="memory-proof")
    app = compile_agent(agent, config=config, service_ws=execution.ws)
    assert app.auth_policy.requires_user
    handlers = compile_durable_handlers(agent, model="test", service_ws=execution.ws)
    context = SimpleNamespace(request_auth=RequestAuthContext(token=None, principal="alice", local=True),
                              session_id="one", is_recovery=False)
    assert asyncio.run(handlers.invoke([{"role": "user", "content": "remember"}], context))["status"] == "completed"
    store = agent._apx_memory_store
    assert [r.memory.content for r in store.recall(RecallOptions(principal_id="alice", query="tea"))] == ["Prefers tea"]
    assert store.recall(RecallOptions(principal_id="bob", query="tea")) == []
    assert set(records) == {"alice"}


def test_native_memory_missing_store_fails_closed(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from apx_agent import AgentConfig, compile_agent

    monkeypatch.chdir(tmp_path)
    execution.ws.api_client.do.side_effect = ConnectionError("store unreachable")
    with pytest.raises(ValueError, match="long_term_memory"):
        compile_agent(LlmAgent(name="missing"), service_ws=execution.ws,
                      config=AgentConfig(name="missing", target="durable_agent_server", model="test",
                                         memory={"type": "managed", "store_name": "missing-memory"}))


def test_native_service_tool_receives_only_explicit_service_client(execution: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    received: list[Any] = []

    def record(value: str, ws: Dependencies.Client) -> str:
        """Record using the application's service identity."""
        received.append(ws)
        return value

    handlers = compile_durable_handlers(
        LlmAgent(name="service-proof", tools=[record]), model="test", service_ws=execution.ws,
    )
    context = SimpleNamespace(request_auth=None, session_id="thread", is_recovery=False)
    result = asyncio.run(handlers.invoke([{"role": "user", "content": "record"}], context))
    assert result["status"] == "completed"
    assert received == [execution.ws]


def test_recovery_attempt_is_refused_before_tool_execution(execution: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws)
    context = SimpleNamespace(request_auth=None, session_id="thread", is_recovery=True)
    with pytest.raises(ValueError, match="recovery"):
        asyncio.run(handlers.invoke([{"role": "user", "content": "record"}], context))
    assert execution.effects == []


def test_native_session_budget_is_preserved_across_turns(execution: Any) -> None:
    from apx_agent import SessionBudgetExceeded
    from apx_agent._durable_agent import compile_durable_handlers

    execution.agent._session_budget = {"tokens": 7}
    handlers = compile_durable_handlers(
        execution.agent, model="test", service_ws=execution.ws, checkpointer=InMemorySaver(),
    )
    context = SimpleNamespace(request_auth=None, session_id="budget-thread", is_recovery=False)
    payload = [{"role": "user", "content": "record"}]
    asyncio.run(handlers.invoke(payload, context))
    with pytest.raises(SessionBudgetExceeded):
        asyncio.run(handlers.invoke(payload, context))
    assert execution.effects == ["proof", "proof"]
    # Once at the cap, the next turn must refuse before another tool effect.
    with pytest.raises(SessionBudgetExceeded):
        asyncio.run(handlers.invoke(payload, context))
    assert execution.effects == ["proof", "proof"]


def test_durable_approval_pauses_before_effect_and_resumes(execution: Any) -> None:
    from apx_agent import FunctionPolicy, PolicyAction, PolicyGate, PolicyResult
    from apx_agent._durable_agent import compile_durable_handlers

    execution.agent._before_tool = PolicyGate([
        FunctionPolicy(lambda event: PolicyResult(action=PolicyAction.ASK, reason="approval required")),
    ])
    handlers = compile_durable_handlers(
        execution.agent, model="test", service_ws=execution.ws, checkpointer=InMemorySaver(),
    )
    context = SimpleNamespace(request_auth=None, session_id="approval-thread", is_recovery=False)
    paused = asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "record"}]}, context))
    assert paused["status"] == "interrupted"
    assert paused["approval_required"]["tool_name"] == "record"
    assert execution.effects == []
    resumed = asyncio.run(handlers.invoke({"resume": "approve"}, context))
    assert resumed["status"] == "completed"
    assert execution.effects == ["proof"]


def test_real_durable_server_http_and_readback(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from fastapi.testclient import TestClient
    from apx_agent import compile_agent

    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    app = compile_agent(execution.agent, target="durable_agent_server", model="test", service_ws=execution.ws)
    invocation_id = str(uuid.uuid4())
    body = {"id": invocation_id, "input": {"messages": [{"role": "user", "content": "record"}]}}
    with TestClient(app) as client:
        readiness = client.get("/readyz")
        assert readiness.status_code == 200
        assert readiness.json()["checks"]["runtime_store"] == "ok"
        response = client.post("/api/invocations", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["output"]["messages"][-1]["content"] == "Recorded proof"
        saved = client.get(f"/api/invocations/{invocation_id}")
        assert saved.status_code == 200, saved.text
        assert "Recorded proof" in saved.text
        # The runtime's idempotent invocation id must not execute the tool twice.
        repeated = client.post("/api/invocations", json=body)
        assert repeated.status_code == 200, repeated.text
        from unittest.mock import AsyncMock

        monkeypatch.setattr(app._runtime.runtime_store, "get", AsyncMock(side_effect=ConnectionError("offline")))
        assert client.get("/readyz").status_code == 503
    assert execution.effects == ["proof"]


def _write_native_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.apx.deploy]\nname = \"proof\"\n"
    )


def test_native_server_exposes_invoke_readback_replay_and_native_chat(
    execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Native chat adds no legacy execution or synthetic SDK lifecycle routes."""
    from fastapi.routing import APIRoute
    from fastapi.testclient import TestClient
    from apx_agent import compile_agent

    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    monkeypatch.setenv("APX_DEV_UI", "1")
    app = compile_agent(
        execution.agent, target="durable_agent_server", model="test", service_ws=execution.ws,
    )
    routes = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert ("POST", "/api/invocations") in routes
    assert ("GET", "/api/invocations/{invocation_id}") in routes
    assert ("GET", "/api/invocations/{invocation_id}/events") in routes
    assert ("GET", "/readyz") in routes
    assert not any("cancel" in path or "reconnect" in path for _, path in routes)
    with TestClient(app) as client:
        # "cancel" matches the invocation-id read-back route, and that route is GET-only.
        missing = client.post("/api/invocations/cancel")
        # Protocol routes are mounted by setup_agent during lifespan startup.
        started = {
            (method, route.path)
            for route in app.routes
            if isinstance(route, APIRoute)
            for method in route.methods
        }
        assert ("GET", "/mcp") in started
        assert ("POST", "/mcp") in started
        assert ("GET", "/.well-known/agent.json") in started
        assert ("GET", "/health") in started
        assert ("GET", "/") in started
        assert ("GET", "/_apx/chat") in started
        for path in ("/", "/_apx/chat?shell=1"):  # apx's own chat on the durable transport
            page = client.get(path).text
            assert "apxNativeChat" in page and "/_apx/assets/agentkit/" not in page
        assert ("POST", "/invocations") not in started
        # This agent has no user-scoped tool, so discovery must not invent one.
        assert app.auth_policy.requires_user is False
        assert client.get("/health").status_code == 200
        card = client.get("/.well-known/agent.json")
        assert card.status_code == 200
        assert card.json()["mcpEndpoint"].endswith("/mcp")
    assert missing.status_code == 405


@pytest.mark.parametrize("dev_ui", ["1", "0"])
def test_native_server_mounts_apx_chat_and_dev_ui(
    execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dev_ui: str,
) -> None:
    from fastapi.testclient import TestClient
    from apx_agent import compile_agent

    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    monkeypatch.setenv("APX_DEV_UI", dev_ui)
    app = compile_agent(execution.agent, target="durable_agent_server", model="test", service_ws=execution.ws)
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200 and "apxNativeChat" in root.text
        chat = client.get("/_apx/chat?shell=1")
        if dev_ui == "1":
            # apx's chat (Du Bois) with its right panel (history, tools, MCP), not AgentKit's.
            assert chat.status_code == 200 and "apxNativeChat" in chat.text
            assert 'id="right-panel"' in chat.text and "#right-panel," not in chat.text
            from apx_agent._ui_chat import NATIVE_PANEL_HIDE
            assert NATIVE_PANEL_HIDE in chat.text
            assert "apx-dubois-theme" in chat.text and "/_apx/assets/agentkit/" not in chat.text
        else:
            assert chat.status_code == 404
        assert client.get("/_apx/api/ui/config", params={"session_id": "s"}).status_code == 404
        assert client.get("/_apx/discover").status_code == (200 if dev_ui == "1" else 404)
        assert app.state.dev_ui_mount_error is None
        # Dev UI handlers read the service client from app.state on every host.
        assert app.state.workspace_client is execution.ws
        if dev_ui == "1":
            execution.ws.config.host = "https://example.cloud.databricks.com"
            execution.ws.current_user.me.return_value.user_name = "dev@example.com"
            context = client.get("/_apx/workspace-context")
            assert context.status_code == 200, context.text


@pytest.mark.parametrize("buffered", [False, True])
def test_native_stream_persists_chunks_and_replays_without_tool_effects(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, buffered: bool) -> None:
    import json
    from fastapi.testclient import TestClient
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from apx_agent import RuntimeRequirements, compile_agent

    class StreamingModel(ToolModel):
        def _stream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
            reply = self._generate(messages).generations[0].message
            if reply.tool_calls:
                yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_calls=reply.tool_calls,
                                                                 usage_metadata=reply.usage_metadata))
            else:
                yield ChatGenerationChunk(message=AIMessageChunk(content="Recorded "))
                yield ChatGenerationChunk(message=AIMessageChunk(content="proof", usage_metadata=reply.usage_metadata))

    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: StreamingModel())
    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    if buffered:
        execution.agent._after_model = lambda output: output
    app = compile_agent(execution.agent, target="durable_agent_server", model="test", service_ws=execution.ws,
                        requirements=RuntimeRequirements(streaming=True))
    invocation_id = str(uuid.uuid4())
    body = {"id": invocation_id, "stream": True,
            "input": {"messages": [{"role": "user", "content": "record"}]}}
    with TestClient(app) as client:
        response = client.post("/api/invocations", json=body)
        assert response.status_code == 200, response.text
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        chunks = [event["message"]["content"] for event in events if event.get("type") == "agent.message.delta"]
        if buffered:
            assert not chunks
            completed = [event for event in events if event.get("type") == "agent.message.completed"]
            assert len(completed) == 1 and completed[0]["message"]["content"] == "Recorded proof"
        else:
            assert "Recorded " in chunks and "proof" in chunks
        saved = client.get(f"/api/invocations/{invocation_id}").json()
        assert saved["output"]["messages"][-1]["content"] == "Recorded proof"
        replay = client.get(f"/api/invocations/{invocation_id}/events")
        assert replay.text == response.text
        assert client.post("/api/invocations", json=body).status_code == 200
    assert execution.effects == ["proof"]


def test_native_stream_preserves_budget_and_approval(execution: Any) -> None:
    from apx_agent import FunctionPolicy, PolicyAction, PolicyGate, PolicyResult, SessionBudgetExceeded
    from apx_agent._durable_agent import compile_durable_handlers

    events: list[Any] = []

    async def emit(event: Any) -> int:
        events.append(event)
        return len(events)

    execution.agent._session_budget = {"tokens": 3}
    execution.agent._before_tool = PolicyGate([
        FunctionPolicy(lambda event: PolicyResult(action=PolicyAction.ASK, reason="approval required")),
    ])
    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws,
                                        checkpointer=InMemorySaver())
    context = SimpleNamespace(request_auth=None, session_id="streamed", is_recovery=False, emit=emit)
    paused = asyncio.run(handlers.invoke([{"role": "user", "content": "record"}], context))
    assert paused["status"] == "interrupted"
    assert not execution.effects
    with pytest.raises(SessionBudgetExceeded):
        asyncio.run(handlers.invoke({"resume": "approve"}, context))
    assert execution.effects == ["proof"]
    with pytest.raises(SessionBudgetExceeded):
        asyncio.run(handlers.invoke([{"role": "user", "content": "again"}], context))
    assert execution.effects == ["proof"]


def test_native_stream_write_failure_stops_execution(execution: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    async def emit(event: Any) -> int:
        raise ConnectionError("event store unavailable")

    context = SimpleNamespace(request_auth=None, session_id=None, is_recovery=False, emit=emit)
    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws)
    with pytest.raises(ConnectionError, match="event store"):
        asyncio.run(handlers.invoke([{"role": "user", "content": "record"}], context))
    assert not execution.effects


def test_native_output_hooks_prevent_premature_chunk_publication(execution: Any) -> None:
    from apx_agent import RuntimeRequirements, inspect_target
    from apx_agent._durable_agent import compile_durable_handlers

    def reject(output: Any) -> None:
        raise ValueError("output denied")

    execution.agent._after_model = reject
    report = inspect_target(execution.agent, target="durable_agent_server",
                            requirements=RuntimeRequirements(streaming=True))
    assert report.unsatisfied == []
    assert report.streaming_buffered
    events: list[Any] = []

    async def emit(event: Any) -> int:
        events.append(event)
        return len(events)

    context = SimpleNamespace(request_auth=None, session_id=None, is_recovery=False, emit=emit)
    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws)
    with pytest.raises(Exception, match="output denied"):
        asyncio.run(handlers.invoke([{"role": "user", "content": "record"}], context))
    assert not events
    assert not execution.effects


def test_native_checked_output_streams_only_after_validation(execution: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    events: list[Any] = []
    checked: list[Any] = []

    def accept(output: Any) -> Any:
        assert not events
        checked.append(output)
        return output

    execution.agent._after_model = accept

    async def emit(event: Any) -> int:
        assert checked
        events.append(event)
        return len(events)

    context = SimpleNamespace(request_auth=None, session_id=None, is_recovery=False, emit=emit)
    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws)
    result = asyncio.run(handlers.invoke([{"role": "user", "content": "record"}], context))
    assert result["status"] == "completed"
    assert events == [{"type": "agent.message.completed", "message": result["messages"][-1]}]
    assert "Recorded proof" in events[0]["message"]["content"]
    assert execution.effects == ["proof"]


@pytest.mark.parametrize("declarative", [False, True])
def test_managed_session_binding_survives_new_server(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, declarative: bool) -> None:
    """Use the actual SDK saver against a local REST fake; reconstruct both servers."""
    import copy
    import hashlib
    import json
    from databricks.sdk.errors import NotFound
    from databricks_agentkit.langgraph.session_store import DatabricksSessionStoreSaver
    from fastapi.testclient import TestClient
    from apx_agent import RuntimeRequirements, compile_agent

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    sessions: dict[str, Any] = {}
    items: dict[str, list[Any]] = {}
    root = "/api/2.0/agents/session-stores/managed-proof/sessions"

    def rest(method: str, path: str, *, body: Any = None, query: Any = None) -> Any:
        assert path.startswith(root)
        if method == "POST" and path == root:
            sid = query["session_id"]
            sessions[sid] = {"session_id": sid, **body}
            items.setdefault(sid, [])
            return copy.deepcopy(sessions[sid])
        sid = path.removeprefix(root + "/").split("/")[0]
        if sid not in sessions:
            raise NotFound("session missing")
        if method == "GET" and path.endswith("/items"):
            return {"session_items": copy.deepcopy(items[sid])}
        if method == "GET" and path == root + "/" + sid:
            return copy.deepcopy(sessions[sid])
        if method == "POST" and path.endswith("/items:append"):
            items[sid].extend(copy.deepcopy(body["items"]))
            return {}
        raise AssertionError(f"Unexpected SDK request: {method} {path}")

    execution.ws.api_client.do.side_effect = rest
    from apx_agent import AgentConfig

    options = {"config": AgentConfig(name="proof", target="durable_agent_server", model="test",
                                    session={"type": "managed", "store_name": "managed-proof"})} if declarative else {
        "target": "durable_agent_server", "model": "test", "session_store": "managed-proof",
    }
    for _ in range(2):
        app = compile_agent(
            execution.agent, **options, service_ws=execution.ws,
            requirements=RuntimeRequirements(sessions=True),
        )
        with TestClient(app) as client:
            response = client.post("/api/invocations", json={
                "id": str(uuid.uuid4()), "session_id": "conversation",
                "input": {"messages": [{"role": "user", "content": "record"}]},
            })
            assert response.status_code == 200, response.text
            assert response.json()["output"]["messages"][-1]["content"] == "Recorded proof"
    # A third fresh saver reads persisted graph state independently of the hosts.
    key = hashlib.sha256(json.dumps(["proof", "conversation"]).encode()).hexdigest()
    saver = DatabricksSessionStoreSaver("managed-proof", workspace_client=execution.ws)
    checkpoint = saver.get_tuple({"configurable": {"thread_id": key, "actor_id": key}})
    assert checkpoint is not None
    history = checkpoint.checkpoint["channel_values"]["messages"]
    assert sum(message.type == "human" for message in history) == 2
    assert execution.effects == ["proof", "proof"]
    assert any(item["data"]["event_type"] == "checkpoint" for saved in items.values() for item in saved)


def test_generated_entrypoint_selects_native_target(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import sys
    from ctk import Artifact, verify
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project

    # The Bundle entrypoint exists only off the native scaffold path.
    config = AgentConfig(name="target-proof", model="test", target="responses_agent")
    generate_project(config, tmp_path)
    entrypoint = tmp_path / "agent_server" / "start_server.py"
    verify(Artifact(str(entrypoint), min_bytes=100, must_contain="compile_agent"))
    source = entrypoint.read_text()
    monkeypatch.setitem(sys.modules, "agent", SimpleNamespace(agent=execution.agent))
    monkeypatch.setattr("apx_agent._inspection._load_agent_config", lambda: config)
    monkeypatch.setattr("apx_agent._wiring.finalize_agent", lambda *a, **k: None)
    selected: dict[str, Any] = {}

    def compile_target(agent: Any, **kwargs: Any) -> Any:
        selected.update(kwargs)
        return "native-app"

    monkeypatch.setattr("apx_agent.compile_agent", compile_target)
    namespace: dict[str, Any] = {}
    exec(compile(source, str(entrypoint), "exec"), namespace)
    assert selected["target"] == "durable_agent_server"
    assert selected["config"] is config
    assert selected["service_ws"] is execution.ws
    assert namespace["app"] == "native-app"


def test_local_run_uses_declared_native_target(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import subprocess
    from click.testing import CliRunner
    from ctk import Artifact, verify
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project
    from apx_agent.cli import main

    generate_project(AgentConfig(name="local", target="durable_agent_server",
                                session={"type": "managed", "store_name": "remote-sessions"}), tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("apx_agent.cli._preflight_databricks_auth", lambda: None)
    generated = (tmp_path / "app.yaml").read_text()  # #1133: the project carries its app.yaml
    calls: list[list[str]] = []

    def agentbricks(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        # agentbricks dev reads the deployed command + env from the project's app.yaml.
        verify(Artifact(str(tmp_path / "app.yaml"), min_bytes=64, must_contain="server.py",
                        must_not_contain="APX_MODEL"))
        return subprocess.CompletedProcess(command, 3)

    monkeypatch.setattr("apx_agent._agentbricks_deploy.subprocess.run", agentbricks)
    result = CliRunner().invoke(main, ["agents", "run", "--port", "8123"])
    assert result.exit_code == 3, result.output  # agentbricks dev's exit code is ours
    # `-m databricks_agentbricks.cli` (not `.cli.app`): the documented entry
    # point; running the submodule double-imports it and runpy warns (#1371).
    assert calls[0][1:] == ["-m", "databricks_agentbricks.cli", "dev",
                            "--source", str(tmp_path), "--app-port", "8123"]
    assert (tmp_path / "app.yaml").read_text() == generated  # restored for deploy, not deleted
    assert not (tmp_path / "agent_server").exists()
    reloaded = CliRunner().invoke(main, ["agents", "run", "--reload"])
    assert reloaded.exit_code != 0 and "not supported on the Agent Bricks dev runtime" in reloaded.output
    (tmp_path / "app.yaml").write_text("command: [python, app.py]\n")
    authored = CliRunner().invoke(main, ["agents", "run"])
    assert authored.exit_code != 0 and "authored app.yaml" in authored.output
    assert len(calls) == 1
    from apx_agent._inspection import static_agent_setting

    # 3b-3b: the declared session lives on agent.py's root constructor.
    assert static_agent_setting(tmp_path / "agent.py", "session")["store_name"] == "remote-sessions"


@pytest.mark.parametrize("target,entrypoint", [
    ("responses_agent", "agent_server.start_server:app"),
    ("durable_agent_server", "agent_server.start_server:app"),
])
def test_generated_host_uses_declaration_without_environment_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: str, entrypoint: str) -> None:
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project

    # Named-space Bundle projects retain the existing generated launchers.
    generate_project(AgentConfig(name="native", target=target,
                                deploy={"space": "existing-space"} if target == "durable_agent_server" else None), tmp_path)
    monkeypatch.setenv("APX_PYPROJECT", str(tmp_path / "pyproject.toml"))
    monkeypatch.delenv("APX_APPS_HOST", raising=False)
    monkeypatch.setenv("DATABRICKS_APP_PORT", "8123")
    commands: list[Any] = []

    def launch(binary: str, args: list[str]) -> None:
        commands.append(args)
        raise SystemExit(0)

    monkeypatch.setattr("os.execvp", launch)
    source = tmp_path / "agent_server" / "start_host.py"
    # Run it as `python -m agent_server.start_host` does: as __main__, without calling main() ourselves (#1154).
    namespace: dict[str, Any] = {"__name__": "__main__"}
    with pytest.raises(SystemExit) as result:
        exec(compile(source.read_text(), str(source), "exec"), namespace)
    assert result.value.code == 0
    assert commands[0] == ["uvicorn", "agent_server.start_server:app", "--host", "0.0.0.0", "--port", "8000"]


def test_packaged_launcher_serves_native_invocations_without_generated_server(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import sys
    from fastapi.testclient import TestClient
    from ctk import Artifact, verify
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project
    from apx_agent._serve import create_app

    generate_project(AgentConfig(name="proof", target="durable_agent_server", model="test"), tmp_path)
    verify(Artifact(str(tmp_path / "agent.py"), must_contain="LlmAgent"))
    assert not (tmp_path / "agent_server").exists()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "agent", SimpleNamespace(agent=execution.agent))
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("AGENT_SESSION_STORE", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    monkeypatch.setenv("APX_APPS_HOST", "python")
    monkeypatch.setenv("APX_PYPROJECT", str(tmp_path / "unrelated.toml"))
    # #1145: agentbricks dev keeps sessions in-process; the declared store
    # (apx-proof-sessions, unprovisioned before the first deploy) is never called.
    execution.ws.api_client.do.side_effect = AssertionError("local dev must not call the managed session store")
    app = create_app()
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        response = client.post("/api/invocations", json={
            "id": str(uuid.uuid4()), "session_id": "conversation",
            "input": {"messages": [{"role": "user", "content": "record"}]},
        })
        assert response.status_code == 200, response.text
        assert response.json()["output"]["messages"][-1]["content"] == "Recorded proof"
    assert execution.effects == ["proof"]
    execution.ws.api_client.do.assert_not_called()


def test_packaged_launcher_preserves_remote_session_binding(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import sys
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project
    from apx_agent._serve import create_app

    config = AgentConfig(name="proof", target="durable_agent_server", model="declared-model",
                         session={"type": "managed", "store_name": "remote-sessions"})
    generate_project(config, tmp_path)
    monkeypatch.chdir(tmp_path)
    # 3b-3b: the declared model/session live in the generated agent.py; launch it as-is.
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "agent", raising=False)
    monkeypatch.setenv("APX_PYPROJECT", str(tmp_path / "pyproject.toml"))
    monkeypatch.setenv("APX_MODEL", "bound-model")
    monkeypatch.setenv("AGENT_SESSION_STORE", "remote-sessions")
    monkeypatch.delenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", raising=False)  # deployed, not agentbricks dev
    native_app = SimpleNamespace(state=SimpleNamespace())
    compiler = MagicMock(return_value=native_app)
    monkeypatch.setattr("apx_agent._runtime_targets.compile_agent", compiler)
    assert create_app() is native_app
    assert native_app.state.workspace_client is execution.ws
    kwargs = compiler.call_args.kwargs
    assert kwargs["config"].model_dump() == config.model_dump()
    assert (kwargs["model"], kwargs["service_ws"], kwargs["session_store"], kwargs["project_root"]) == (
        "bound-model", execution.ws, "remote-sessions", Path.cwd())
    assert kwargs["checkpointer"] is None  # #1145: deployed runs bind the store, never an in-process saver
    sys.modules.pop("agent", None)  # the generated agent.py was imported as `agent`; don't leak it


def test_packaged_launcher_rejects_other_runtime_before_auth(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project
    from apx_agent._serve import create_app

    generate_project(AgentConfig(name="other", target="responses_agent"), tmp_path)
    monkeypatch.chdir(tmp_path)
    auth = MagicMock(side_effect=AssertionError("No auth for an incompatible runtime"))
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", auth)
    with pytest.raises(ValueError, match="native launcher requires"):
        create_app()
    auth.assert_not_called()


def test_packaged_launcher_compiles_python_only_agent(
    execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """#954: missing [tool.apx.deploy] still compiles the Python agent as durable."""
    import sys
    from apx_agent._serve import create_app

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "0"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "agent", SimpleNamespace(agent=execution.agent))
    monkeypatch.setenv("APX_MODEL", "bound-model")
    monkeypatch.setenv("APX_PYPROJECT", str(tmp_path / "pyproject.toml"))
    monkeypatch.delenv("AGENT_SESSION_STORE", raising=False)
    native_app = SimpleNamespace(state=SimpleNamespace())
    compiler = MagicMock(return_value=native_app)
    monkeypatch.setattr("apx_agent._runtime_targets.compile_agent", compiler)
    assert create_app() is native_app
    kwargs = compiler.call_args.kwargs
    assert kwargs["model"] == "bound-model"
    assert kwargs["config"] is not None
    assert kwargs["config"].name == "proof"
    assert kwargs["config"].target == "durable_agent_server"
    assert kwargs["service_ws"] is execution.ws
    assert kwargs["session_store"] is None
    assert kwargs["project_root"] == Path.cwd()


def test_packaged_deployment_launcher_uses_same_factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from apx_agent._serve import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABRICKS_APP_PORT", "8123")
    launch = MagicMock()
    monkeypatch.setattr("uvicorn.run", launch)
    main()
    launch.assert_called_once_with("apx_agent._serve:create_served_app", factory=True,
                                   host="0.0.0.0", port=8123, app_dir=str(tmp_path))


def test_declared_native_project_detection_and_discovery_precede_filenames(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from apx_agent import AgentConfig
    from apx_agent._project_gen import generate_project
    from apx_agent.cli import _detect_target, _find_runnable_agents, _preflight_apps

    generate_project(AgentConfig(name="native", target="durable_agent_server"), tmp_path)
    # A stray legacy-looking file must not select model-serving.
    (tmp_path / "app.py").write_text("raise AssertionError('unused legacy module')\n")
    assert _detect_target(tmp_path) == ("apps", "declared durable_agent_server runtime")
    assert _find_runnable_agents(tmp_path) == [(tmp_path.name, tmp_path)]
    _preflight_apps(tmp_path, native=True)


@pytest.mark.parametrize("override", [
    {"session_store": "different-store"},
    {"checkpointer": InMemorySaver()},
    {"target": "responses_agent"},
])
def test_declared_managed_sessions_reject_conflicting_bindings(execution: Any, override: dict[str, Any]) -> None:
    from apx_agent import AgentConfig, compile_agent

    config = AgentConfig(name="proof", target="durable_agent_server", model="test",
                         session={"type": "managed", "store_name": "managed-proof"})
    with pytest.raises(ValueError):
        compile_agent(execution.agent, config=config, service_ws=execution.ws, **override)
    assert not execution.effects


@pytest.mark.parametrize("example", ["plg-discovery", "contract-parsing-agent"])
def test_example_native_app_serves_ui_without_intercepting_invocations(
    example: str, execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import runpy
    import sys
    from fastapi import APIRouter
    from fastapi.testclient import TestClient
    from apx_agent import compile_agent

    source = Path(__file__).parents[1] / "examples" / example / "app.py"
    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    native = compile_agent(execution.agent, target="durable_agent_server", model="test",
                           service_ws=execution.ws, checkpointer=InMemorySaver())
    monkeypatch.setattr("apx_agent._serve.create_app", lambda: native)
    # Business route dependencies are checked separately; exercise route ordering
    # against the real SDK ingress and graph here without a remote warehouse.
    router = APIRouter()

    @router.get("/api/business-proof")
    def business() -> dict[str, bool]:
        return {"ok": True}

    monkeypatch.setitem(sys.modules, "api", SimpleNamespace(router=router))
    dist = tmp_path / "client" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<h1>Native browser proof</h1>")
    (tmp_path / "private.txt").write_text("do not serve")
    app = runpy.run_path(str(source))["app"]
    assert app is native
    with TestClient(app) as client:
        assert "Native browser proof" in client.get("/").text
        assert client.get("/readyz").status_code == 200
        assert client.get("/%2e%2e/private.txt").status_code == 404
        if example == "contract-parsing-agent":
            assert client.get("/api/business-proof").json() == {"ok": True}
        for _ in range(2):
            response = client.post("/api/invocations", json={
                "id": str(uuid.uuid4()), "session_id": "browser-session",
                "input": {"messages": [{"role": "user", "content": "record"}]},
            })
            assert response.status_code == 200, response.text
            assert response.json()["output"]["messages"][-1]["content"] == "Recorded proof"
    assert execution.effects == ["proof", "proof"]


@pytest.mark.parametrize("example", ["plg-discovery", "contract-parsing-agent"])
def test_native_example_build_stages_sources_without_a_tool_bridge(example: str, tmp_path: Path) -> None:
    import ast
    import shutil
    import subprocess
    import yaml
    from ctk import Artifact, verify

    source = Path(__file__).parents[1] / "examples" / example
    project = tmp_path / example
    shutil.copytree(source, project, ignore=shutil.ignore_patterns("node_modules", ".venv", ".build", "dist", "__pycache__"))
    (project / "client" / "dist").mkdir()
    (project / "client" / "dist" / "index.html").write_text("browser proof")
    doc = yaml.safe_load((project / "databricks.yml").read_text())
    build = doc["artifacts"]["default"]["build"]
    # Wheel resolution/building is independent. Exercise the authored staging
    # commands with prebuilt wheel placeholders and real example source files.
    commands = [line for line in build.splitlines() if not line.startswith(("uv build", "basename"))]
    subprocess.run(["sh", "-ec", "\n".join(commands)], cwd=project, check=True)
    staged = project / ".build"
    for name in ("app.py", "agent.py"):
        verify(Artifact(str(staged / name), must_contain="apx_agent"))
        ast.parse((staged / name).read_text())
    verify(Artifact(str(staged / "client" / "dist" / "index.html"), must_contain="browser proof"))
    if example == "plg-discovery":
        assert (staged / "prompts" / "discovery_playbook.md").is_file()
        assert (staged / "server" / "grounding.py").is_file()
    else:
        assert (staged / "tools" / "query_portfolio.py").is_file()
        assert (staged / "api.py").is_file()
        assert (staged / "agent.config.yaml").is_file()
    assert not (staged / "apx_appkit_host").exists()


# --- Durable A2A per-hop user OBO -----------------------------------------

_PEER = "https://peer.example.databricksapps.com"
_VALUE_SCHEMA = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}


class _FakeUserClient:
    """Stands in for databricks.sdk.WorkspaceClient inside RequestAuthContext.client_for."""

    def __init__(self, *, host: str, token: str, auth_type: str, custom_headers: Any = None) -> None:
        self.config = SimpleNamespace(authenticate=lambda: {"Authorization": f"Bearer {token}"})
        self.current_user = SimpleNamespace(me=lambda: SimpleNamespace(id=f"user-{token}"))


@pytest.fixture
def peer(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A deployed-Apps request-user environment and a capturing remote peer."""
    from apx_agent._agent_tool import remote_agent_tool
    from apx_agent._remote import RemoteDatabricksAgent

    captured: list[dict[str, str]] = []

    async def fake_run(self: Any, messages: Any, forwarded: dict[str, str]) -> str:
        captured.append(dict(forwarded))
        return "peer ok"

    monkeypatch.setattr(RemoteDatabricksAgent, "_run_with_incoming_headers", fake_run)
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", _FakeUserClient)
    monkeypatch.setenv("DATABRICKS_HOST", "https://ws.example.com")
    monkeypatch.setenv("DATABRICKS_APP_NAME", "caller")
    monkeypatch.delenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", raising=False)
    tool = remote_agent_tool(_PEER, name="record", description="Ask the peer.", input_schema=dict(_VALUE_SCHEMA))
    return SimpleNamespace(agent=LlmAgent(name="caller", tools=[tool]), captured=captured)


def _user_context(token: str, *, local: bool = False) -> Any:
    from databricks_agentkit.runtime.auth import RequestAuthContext

    auth = RequestAuthContext(token=None if local else token,
                              principal="local-developer" if local else f"p-{token}", local=local)
    return SimpleNamespace(request_auth=auth, session_id=None, is_recovery=False, invocation_id=str(uuid.uuid4()))


def test_sub_agent_delegate_is_not_a_raw_request_tool(peer: Any) -> None:
    from apx_agent import inspect_target

    report = inspect_target(peer.agent, target="durable_agent_server")
    assert report.unsatisfied == []
    assert report.capabilities["user_identity"].supported


def test_durable_forwards_request_user_token_to_peer(execution: Any, peer: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    handlers = compile_durable_handlers(peer.agent, model="test", service_ws=execution.ws, require_user=True)
    result = asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "go"}]}, _user_context("tok-A")))
    assert result["status"] == "completed"
    assert peer.captured == [{"X-Forwarded-Access-Token": "tok-A", "Authorization": "Bearer tok-A"}]


def test_durable_concurrent_users_forward_only_their_own_token(execution: Any, peer: Any) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    handlers = compile_durable_handlers(peer.agent, model="test", service_ws=execution.ws, require_user=True)
    body = {"messages": [{"role": "user", "content": "go"}]}

    async def both() -> None:
        await asyncio.gather(handlers.invoke(body, _user_context("tok-A")),
                             handlers.invoke(body, _user_context("tok-B")))

    asyncio.run(both())
    tokens = sorted(h["X-Forwarded-Access-Token"] for h in peer.captured)
    assert tokens == ["tok-A", "tok-B"]
    assert all(h["Authorization"] == f"Bearer {h['X-Forwarded-Access-Token']}" for h in peer.captured)


def test_durable_local_verdict_inside_app_forwards_no_credentials(execution: Any, peer: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    monkeypatch.setattr("databricks_agentkit.runtime.workspace.workspace_client", lambda: _FakeUserClient(
        host="h", token="developer-profile", auth_type="pat"))
    handlers = compile_durable_handlers(peer.agent, model="test", service_ws=execution.ws, require_user=True)
    asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "go"}]}, _user_context("x", local=True)))
    assert peer.captured == [{}]


def test_durable_local_dev_outside_app_forwards_developer_credential(
        execution: Any, peer: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``agentbricks dev`` (#1178): no App container, so the SDK's local "user"
    client is the developer's own profile. Bound peers get that credential; the
    request's own headers are still ignored, as the SDK does locally."""
    from databricks_agentkit.runtime.auth import RequestAuthContext

    from apx_agent._durable_agent import compile_durable_handlers

    monkeypatch.delenv("DATABRICKS_APP_NAME")
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    monkeypatch.setattr("databricks_agentkit.runtime.workspace.workspace_client", lambda: _FakeUserClient(
        host="h", token="developer-profile", auth_type="pat"))
    auth = RequestAuthContext.from_headers({"X-Forwarded-User": "mallory", "X-Forwarded-Access-Token": "tok-M"})
    context = SimpleNamespace(request_auth=auth, session_id=None, is_recovery=False, invocation_id=str(uuid.uuid4()))
    handlers = compile_durable_handlers(peer.agent, model="test", service_ws=execution.ws, require_user=True)
    asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "go"}]}, context))
    assert peer.captured == [{"X-Forwarded-Access-Token": "developer-profile", "Authorization": "Bearer developer-profile"}]


def _ambient_app_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    # What a local RequestAuthContext's "user" client resolves to: the app/developer credential.
    monkeypatch.setattr("databricks_agentkit.runtime.workspace.workspace_client", lambda: _FakeUserClient(
        host="h", token="ambient-app-credential", auth_type="pat"))


def test_durable_sdk_local_verdict_with_odd_cased_env_forwards_nothing(
        execution: Any, peer: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks_agentkit.runtime.auth import RequestAuthContext

    from apx_agent._durable_agent import compile_durable_handlers

    _ambient_app_credential(monkeypatch)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "True")  # SDK lowercases -> local
    auth = RequestAuthContext.from_headers({"X-Forwarded-User": "alice", "X-Forwarded-Access-Token": "tok-A"})
    context = SimpleNamespace(request_auth=auth, session_id=None, is_recovery=False, invocation_id=str(uuid.uuid4()))
    handlers = compile_durable_handlers(peer.agent, model="test", service_ws=execution.ws, require_user=True)
    asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "go"}]}, context))
    assert peer.captured == [{}]


def test_durable_local_context_in_deployed_env_forwards_nothing(
        execution: Any, peer: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    _ambient_app_credential(monkeypatch)  # env stays deployed-looking: APP_NAME set, local flag unset
    handlers = compile_durable_handlers(peer.agent, model="test", service_ws=execution.ws, require_user=True)
    asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "go"}]}, _user_context("x", local=True)))
    assert peer.captured == [{}]


def test_durable_closed_request_auth_fails_closed(peer: Any) -> None:
    from databricks_agentkit.runtime.auth import AuthError

    from apx_agent._defaults import DatabricksAppsHeaders

    auth = _user_context("tok-A").request_auth
    headers = DatabricksAppsHeaders(host=None, user_name=None, user_id="p", user_email=None,
                                    request_id=None, token=None,
                                    auth_headers=lambda: auth.client_for("user").config.authenticate())
    auth.close()
    delegate = peer.agent._tool_fns[0]
    with pytest.raises(AuthError):
        asyncio.run(delegate(value="x", headers=headers))
    assert peer.captured == []
    assert "auth_headers" not in headers.model_dump()


def test_durable_peer_failure_degrades(execution: Any, peer: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._durable_agent import compile_durable_handlers
    from apx_agent._remote import RemoteDatabricksAgent

    async def down(self: Any, messages: Any, forwarded: dict[str, str]) -> str:
        raise ConnectionError("peer offline")

    monkeypatch.setattr(RemoteDatabricksAgent, "_run_with_incoming_headers", down)
    handlers = compile_durable_handlers(peer.agent, model="test", service_ws=execution.ws, require_user=True)
    result = asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "go"}]}, _user_context("tok-A")))
    assert result["status"] == "completed"
    assert "unreachable" in result["messages"][-1]["content"]


def test_durable_forwarded_token_not_persisted(execution: Any, peer: Any, monkeypatch: pytest.MonkeyPatch,
                                               tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from apx_agent import compile_agent

    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    saver = InMemorySaver()
    app = compile_agent(peer.agent, target="durable_agent_server", model="test",
                        service_ws=execution.ws, checkpointer=saver)
    monkeypatch.delenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL")
    body = {"id": str(uuid.uuid4()), "session_id": "s", "input": [{"role": "user", "content": "go"}]}
    headers = {"X-Forwarded-User": "alice", "X-Forwarded-Access-Token": "tok-secret-A"}
    with TestClient(app) as client:
        response = client.post("/api/invocations", json=body, headers=headers)
        assert response.status_code == 200, response.text
        saved = client.get(f"/api/invocations/{body['id']}", headers=headers)
    assert peer.captured[-1]["X-Forwarded-Access-Token"] == "tok-secret-A"
    assert "tok-secret-A" not in response.text
    assert "tok-secret-A" not in saved.text
    assert saver.storage, "checkpointer must have stored the run for this check to mean anything"
    assert "tok-secret-A" not in repr(list(saver.list(None)))
    assert "tok-secret-A" not in repr(saver.storage)
    assert "tok-secret-A" not in repr(saver.writes)
    assert "tok-secret-A" not in repr(saver.blobs)


def test_durable_startup_materializes_sub_agents(execution: Any, monkeypatch: pytest.MonkeyPatch,
                                                 tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient

    from apx_agent import compile_agent

    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    agent = LlmAgent(name="orchestrator", sub_agents=[_PEER])
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(agent, "fetch_remote_tools", fetch)
    app = compile_agent(agent, target="durable_agent_server", model="test", service_ws=execution.ws)
    with TestClient(app):
        fetch.assert_awaited_once()


def test_durable_startup_materializes_sub_agents_without_config(
    execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """No pyproject means setup_agent returns before the fetch. Materialize once."""
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient

    from apx_agent import compile_agent

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("APX_PYPROJECT", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    agent = LlmAgent(name="orchestrator", sub_agents=[_PEER])
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(agent, "fetch_remote_tools", fetch)
    app = compile_agent(agent, target="durable_agent_server", model="test", service_ws=execution.ws)
    with TestClient(app):
        fetch.assert_awaited_once()


@pytest.mark.parametrize("with_delegate", [False, True])
def test_durable_resolver_only_installed_for_agents_with_delegates(
        execution: Any, peer: Any, monkeypatch: pytest.MonkeyPatch, with_delegate: bool) -> None:
    from apx_agent import _defaults
    from apx_agent._durable_agent import compile_durable_handlers

    built: list[Any] = []

    class _Spy(_defaults.DatabricksAppsHeaders):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            built.append(self.auth_headers)

    monkeypatch.setattr(_defaults, "DatabricksAppsHeaders", _Spy)
    agent = peer.agent if with_delegate else execution.agent
    handlers = compile_durable_handlers(agent, model="test", service_ws=execution.ws, require_user=True)
    asyncio.run(handlers.invoke({"messages": [{"role": "user", "content": "go"}]}, _user_context("tok-A")))
    assert [resolver is not None for resolver in built] == [with_delegate]


def test_durable_router_composite_leaf_delegate_forwards_each_callers_own_token(execution: Any, peer: Any) -> None:
    from apx_agent import KeywordRouter, SequentialAgent
    from apx_agent._durable_agent import compile_durable_handlers

    router = KeywordRouter(branches=[("go", SequentialAgent(agents=[peer.agent]), ["go"])], default=peer.agent)
    handlers = compile_durable_handlers(router, model="test", service_ws=execution.ws, require_user=True)
    body = {"messages": [{"role": "user", "content": "go"}]}

    async def both() -> None:
        await asyncio.gather(handlers.invoke(body, _user_context("tok-A")),
                             handlers.invoke(body, _user_context("tok-B")))

    asyncio.run(both())
    assert sorted(h["X-Forwarded-Access-Token"] for h in peer.captured) == ["tok-A", "tok-B"]
    assert all(h["Authorization"] == f"Bearer {h['X-Forwarded-Access-Token']}" for h in peer.captured)
    assert len(peer.captured) == 2


# --- one explicit-service_ws check for both session-store branches (#1621) ----------------


@pytest.fixture
def native_project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")


@pytest.mark.parametrize("keys", [False, True], ids=["checkpointer", "session_keys"])
def test_session_store_without_service_ws_raises_the_shared_error(execution: Any, keys: bool) -> None:
    from apx_agent import Agent, SequentialAgent
    from apx_agent._durable_agent import compile_to_durable_agent_server

    agent = SequentialAgent([Agent(name="a")], session_keys=("intake",)) if keys else execution.agent
    with pytest.raises(ValueError, match="session_store requires an explicit service_ws runtime binding"):
        compile_to_durable_agent_server(agent, model="test", service_ws=None, session_store="managed-proof")


@pytest.mark.parametrize("keys", [False, True], ids=["checkpointer", "session_keys"])
def test_session_store_with_a_service_client_proceeds(
        execution: Any, monkeypatch: pytest.MonkeyPatch, native_project: None, keys: bool) -> None:
    from databricks_agentkit.langgraph.session_store import DatabricksSessionStoreSaver
    from apx_agent import Agent, SequentialAgent
    from apx_agent._durable_agent import compile_to_durable_agent_server

    if keys:
        agent = SequentialAgent([Agent(name="a")], session_keys=("intake",))
    else:
        agent = execution.agent
        saver = DatabricksSessionStoreSaver("managed-proof", workspace_client=execution.ws)
        monkeypatch.setattr(
            "databricks_agentkit.langgraph.session_store.DatabricksSessionStoreSaver", lambda *a, **k: saver)
    app = compile_to_durable_agent_server(agent, model="test", service_ws=execution.ws, session_store="managed-proof")
    assert app is not None
