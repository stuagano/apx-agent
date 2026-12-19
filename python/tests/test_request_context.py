"""Structured per-request side-channel context (#1454).

A caller attaches app-defined data as ``custom_inputs["request_context"]``
(the durable host reads it from native input); tools read it through
``Dependencies.RequestContext``. It rides the per-turn compile context, so
every composite member sees it after handoffs, and it never enters model
input, streamed output, or stored conversation history. Identity-reserved
keys are refused: the context can never set or spoof the resolved identity.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from mlflow.types.agent import ChatAgentMessage

from apx_agent import Dependencies, HandoffAgent, LlmAgent, QueryIdentityConfig, chat_agent_for
from apx_agent import _tenant_sql
from apx_agent._request_context import extract_request_context
from apx_agent._tenant_sql import TenantToken

HOST = "https://fake.cloud.databricks.com"
WAREHOUSE = "wh-pinned"
GATEWAY = {"X-Forwarded-User": "gw-1", "X-Forwarded-Email": "gateway-sp"}
MESSAGES = [{"role": "user", "content": "go"}]
MARKER = "marker-7f3a9c"


# --- scripted model and capturing tool ----------------------------------------


class _ScriptedModel(BaseChatModel):
    """Plays back scripted AIMessages; records every message list it is shown."""

    scripted: list[Any]
    seen: list[list[BaseMessage]] = []

    @property
    def _llm_type(self) -> str:
        return "request-context-test"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _next(self) -> AIMessage:
        msg = self.scripted.pop(0) if self.scripted else AIMessage(content="done")
        msg.usage_metadata = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        return msg

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None,
                  **kwargs: Any) -> ChatResult:
        self.seen.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=self._next())])

    def _stream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kw: Any):  # type: ignore[override]
        self.seen.append(list(messages))
        msg = self._next()
        chunks = [
            {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
            for i, tc in enumerate(msg.tool_calls or [])
        ]
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=msg.content, tool_call_chunks=chunks)
        )


def _capture_tool(captured: list[dict[str, Any]]) -> Any:
    def capture_context(context: Dependencies.RequestContext) -> str:
        """Record the request context this tool sees."""
        captured.append(dict(context))
        return "captured"

    return capture_context


def _capture_call() -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": "capture_context", "args": {}, "id": "t1"}]
    )


def _install_model(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: model)


def _qi(**overrides: Any) -> QueryIdentityConfig:
    base: dict[str, Any] = {"warehouse_id": WAREHOUSE, "trusted_callers": ["gateway-sp"]}
    return QueryIdentityConfig(**{**base, **overrides})


# --- extract_request_context ----------------------------------------------------


def test_extract_returns_none_when_absent() -> None:
    assert extract_request_context(None) is None
    assert extract_request_context({}) is None
    assert extract_request_context({"other": 1}) is None


def test_extract_refuses_a_non_mapping() -> None:
    with pytest.raises(ValueError, match="must be a JSON object"):
        extract_request_context({"request_context": ["not", "a", "mapping"]})


def test_extract_refuses_non_string_keys() -> None:
    with pytest.raises(ValueError, match="keys must be strings"):
        extract_request_context({"request_context": {1: "x"}})


@pytest.mark.parametrize("key", ["user_token", "workspace_host", "user_id", "user_email"])
def test_extract_refuses_identity_keys(key: str) -> None:
    with pytest.raises(ValueError, match=f"identity fields.*{key}"):
        extract_request_context({"request_context": {key: "spoof"}})


def test_extract_reserves_the_tenant_claim_field() -> None:
    agent = LlmAgent(name="t", tools=[], query_identity=_qi())
    with pytest.raises(ValueError, match="tenant_id"):
        extract_request_context({"request_context": {"tenant_id": "acme"}}, agent=agent)
    plain = LlmAgent(name="p", tools=[])
    assert extract_request_context(
        {"request_context": {"tenant_id": "acme"}}, agent=plain
    ) == {"tenant_id": "acme"}


# --- ChatAgent host -------------------------------------------------------------


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> Any:
    from apx_agent import _chat_agent
    from apx_agent._defaults import DatabricksAppsHeaders

    service_ws = SimpleNamespace(config=SimpleNamespace(token="sp-token", host=HOST))
    user_ws = SimpleNamespace(config=SimpleNamespace(token="user-token", host=HOST))

    def auth(custom_inputs: dict[str, Any] | None) -> Any:
        user_id = (custom_inputs or {}).get("user_id")
        headers = DatabricksAppsHeaders(host=None, user_name=None, user_id=user_id,
                                        user_email=None, request_id=None, token=None)
        return _chat_agent._WsAndHeaders(user_ws=user_ws, service_ws=service_ws, headers=headers)

    monkeypatch.setattr(_chat_agent, "_resolve_ws_and_headers", auth)

    def build(agent: Any, **kwargs: Any) -> Any:
        return chat_agent_for(agent, model="test", **kwargs)

    return SimpleNamespace(build=build, user_ws=user_ws, service_ws=service_ws)


def _predict(chat_agent: Any, custom_inputs: dict[str, Any] | None,
             headers: dict[str, str] | None = None) -> Any:
    from apx_agent._tenant_sql import trusted_request_headers

    with trusted_request_headers(headers or {}):
        return chat_agent.predict(
            [ChatAgentMessage(role="user", content="go")], custom_inputs=custom_inputs
        )


def test_chat_tool_reads_request_context(chat: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    _install_model(monkeypatch, _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")]))
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)])
    _predict(chat.build(agent), {"request_context": {"region": "emea", "limit": 3}})
    assert captured == [{"region": "emea", "limit": 3}]


def test_chat_turn_without_context_reads_empty_mapping(chat: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    _install_model(monkeypatch, _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")]))
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)])
    _predict(chat.build(agent), {"session_id": "s"})
    assert captured == [{}]


def test_chat_context_never_reaches_model_output_or_history(
    chat: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apx_agent._conversation import InMemoryConversationStore

    captured: list[dict[str, Any]] = []
    model = _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")])
    _install_model(monkeypatch, model)
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)])
    store = InMemoryConversationStore()
    response = _predict(
        chat.build(agent, conversation_store=store),
        {"session_id": "s", "request_context": {"region": MARKER}},
    )
    assert captured == [{"region": MARKER}]
    seen_text = " ".join(str(m.content) for call in model.seen for m in call)
    assert MARKER not in seen_text
    response_text = " ".join(m.content for m in response.messages if m.content)
    assert MARKER not in response_text
    stored = store.list_items("s")
    assert MARKER not in str(stored)


def test_chat_stream_reads_context_but_never_streams_it(
    chat: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    model = _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")])
    _install_model(monkeypatch, model)
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)])
    chat_agent = chat.build(agent)
    from apx_agent._tenant_sql import trusted_request_headers

    with trusted_request_headers({}):
        chunks = list(chat_agent.predict_stream(
            [ChatAgentMessage(role="user", content="go")],
            custom_inputs={"request_context": {"region": MARKER}},
        ))
    assert captured == [{"region": MARKER}]
    streamed = " ".join(str(c.delta.content) for c in chunks)
    assert MARKER not in streamed


def test_chat_refuses_identity_keys_in_request_context(
    chat: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    _install_model(monkeypatch, _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")]))
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)])
    with pytest.raises(ValueError, match="identity fields.*user_token"):
        _predict(chat.build(agent), {"request_context": {"user_token": "spoofed"}})
    assert captured == []  # refused before the turn ran


# --- composite agents: handoff ---------------------------------------------------


def test_request_context_reaches_the_receiving_member_after_handoff(
    chat: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    # transfer_ends_turn=True: triage's turn ends at the transfer, so the next
    # model call is billing's (the receiving member).
    model = _ScriptedModel(scripted=[
        AIMessage(content="", tool_calls=[
            {"name": "transfer_to_billing", "args": {}, "id": "tc-1"},
        ]),
        _capture_call(),               # billing's first action after the handoff
        AIMessage(content="done"),
    ])
    _install_model(monkeypatch, model)
    handoff = HandoffAgent(
        agents={
            "triage": LlmAgent(tools=[], instructions="Triage."),
            "billing": LlmAgent(tools=[_capture_tool(captured)], instructions="Billing."),
        },
        start="triage",
    )
    _predict(chat.build(handoff), {"request_context": {"region": "emea"}})
    assert captured == [{"region": "emea"}]


# --- concurrency ------------------------------------------------------------------


class _CaptureOnceModel(BaseChatModel):
    """Stateless (thread-safe): call the tool until a ToolMessage arrives."""

    @property
    def _llm_type(self) -> str:
        return "request-context-concurrency"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None,
                  **kwargs: Any) -> ChatResult:
        last_tool = next((m for m in reversed(messages) if isinstance(m, ToolMessage)), None)
        msg = AIMessage(content="done") if last_tool is not None else _capture_call()
        msg.usage_metadata = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_concurrent_requests_each_see_their_own_context(
    chat: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    barrier = threading.Barrier(2, timeout=30)
    seen: list[dict[str, Any]] = []
    lock = threading.Lock()

    def capture_context(context: Dependencies.RequestContext) -> str:
        """Record the context, after both concurrent turns are inside a tool."""
        barrier.wait()
        with lock:
            seen.append(dict(context))
        return "captured"

    _install_model(monkeypatch, _CaptureOnceModel())
    agent = LlmAgent(name="a", tools=[capture_context])
    chat_agent = chat.build(agent)

    def turn(region: str) -> None:
        _predict(chat_agent, {"request_context": {"region": region}})

    threads = [
        threading.Thread(target=turn, args=("region-a",)),
        threading.Thread(target=turn, args=("region-b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    # The barrier proves the two tool calls overlapped; each still saw only
    # its own turn's context — never the other request's.
    assert sorted(json.dumps(s, sort_keys=True) for s in seen) == [
        json.dumps({"region": "region-a"}),
        json.dumps({"region": "region-b"}),
    ]


# --- identity: the context cannot set or spoof it --------------------------------


@pytest.fixture
def issued(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The built-in claim minter, stubbed: records each tenant, never touches HTTP."""
    calls: list[str] = []

    def mint(tenant_id: str, *, grant: str) -> TenantToken:
        calls.append(tenant_id)
        return TenantToken(f"token-{tenant_id}", expires_at=time.time() + 600)

    monkeypatch.setattr(_tenant_sql, "_mint_custom_claim_token", mint)
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    return calls


def test_request_context_cannot_set_the_query_identity_claim(
    chat: Any, monkeypatch: pytest.MonkeyPatch, issued: list[str],
) -> None:
    captured: list[dict[str, Any]] = []
    _install_model(monkeypatch, _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")]))
    agent = LlmAgent(name="t", tools=[_capture_tool(captured)], query_identity=_qi())
    # A look-alike key is app data: the turn runs as the caller, no claim mints.
    _predict(
        chat.build(agent),
        {"session_id": "s", "user_id": "alice", "request_context": {"tenant_filter": "acme"}},
        headers=GATEWAY,
    )
    assert captured == [{"tenant_filter": "acme"}]
    assert issued == []
    # The claim field itself is identity-reserved: naming it there is refused.
    with pytest.raises(ValueError, match="tenant_id"):
        _predict(
            chat.build(agent),
            {"session_id": "s", "user_id": "alice", "request_context": {"tenant_id": "acme"}},
            headers=GATEWAY,
        )
    assert issued == []


# --- approval resume --------------------------------------------------------------


def _ask_gate() -> Any:
    from apx_agent._policy import FunctionPolicy, PolicyAction, PolicyGate, PolicyResult

    return PolicyGate([
        FunctionPolicy(
            lambda event: PolicyResult(action=PolicyAction.ASK, reason="needs human ok"),
            name="ask",
        )
    ])


def test_resume_reruns_the_gated_tool_with_the_resume_requests_context(
    chat: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    _install_model(monkeypatch, _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")]))
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)], before_tool=_ask_gate())
    chat_agent = chat.build(agent, checkpointer=InMemorySaver())
    first = _predict(chat_agent, {"session_id": "T", "request_context": {"region": "first"}})
    assert first.custom_outputs and "approval_required" in first.custom_outputs
    assert captured == []  # gated tool has not run
    resumed = _predict(
        chat_agent, {"session_id": "T", "resume": "approve", "request_context": {"region": "second"}}
    )
    assert not (resumed.custom_outputs or {}).get("approval_required")
    assert captured == [{"region": "second"}]  # re-derived from the resume request


# --- durable host -------------------------------------------------------------------


@pytest.fixture
def durable(monkeypatch: pytest.MonkeyPatch) -> Any:
    from databricks_agentkit.runtime.auth import RequestAuthContext

    from apx_agent._durable_agent import compile_durable_handlers

    service_ws = SimpleNamespace(config=SimpleNamespace(token="sp-token", host=HOST))
    caller = SimpleNamespace(
        config=SimpleNamespace(token="caller-token", host=HOST),
        current_user=SimpleNamespace(me=lambda: SimpleNamespace(id="42", user_name="gateway-sp")),
    )
    monkeypatch.setattr(RequestAuthContext, "client_for", lambda self, mode: caller)

    def build(agent: Any) -> Any:
        handlers = compile_durable_handlers(
            agent, model="test", service_ws=service_ws, checkpointer=InMemorySaver()
        )

        def invoke(value: Any, *, session: str = "same") -> Any:
            request_auth = RequestAuthContext(token=None, principal="42", local=True)
            context = SimpleNamespace(request_auth=request_auth, session_id=session,
                                      is_recovery=False, invocation_id="inv")

            async def run() -> Any:
                return await handlers.invoke(value, context)

            return asyncio.run(run())

        return invoke

    return build


def test_durable_tool_reads_request_context(durable: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    _install_model(monkeypatch, _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")]))
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)])
    result = durable(agent)({"messages": MESSAGES, "request_context": {"region": "emea"}})
    assert result["status"] == "completed"
    assert captured == [{"region": "emea"}]


def test_durable_refuses_identity_keys_in_request_context(
    durable: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_model(monkeypatch, _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")]))
    agent = LlmAgent(name="a", tools=[_capture_tool([])])
    with pytest.raises(ValueError, match="identity fields.*user_token"):
        durable(agent)({"messages": MESSAGES, "request_context": {"user_token": "spoofed"}})


def test_durable_resume_uses_the_resume_requests_context(
    durable: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    _install_model(monkeypatch, _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")]))
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)], before_tool=_ask_gate())
    invoke = durable(agent)
    first = invoke({"messages": MESSAGES, "request_context": {"region": "first"}})
    assert first["status"] == "interrupted"
    assert captured == []
    resumed = invoke({"resume": "approve", "request_context": {"region": "second"}})
    assert resumed["status"] == "completed"
    assert captured == [{"region": "second"}]


# --- durable host over HTTP (the real ASGI app) --------------------------------------


def _http_headers() -> dict[str, str]:
    # Synthetic sentinel, never a real credential; headers model trusted App ingress.
    return {"X-Forwarded-User": "gateway-sp", "X-Forwarded-Access-Token": "rc-credential-sentinel"}


@pytest.fixture
def durable_http(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """The real durable ASGI app (`compile_agent`, target `durable_agent_server`) under TestClient."""
    from contextlib import contextmanager

    from databricks_agentkit.runtime.auth import RequestAuthContext
    from fastapi.testclient import TestClient

    from apx_agent import compile_agent

    caller = SimpleNamespace(
        config=SimpleNamespace(token="caller-token", host=HOST),
        current_user=SimpleNamespace(me=lambda: SimpleNamespace(id="42", user_name="gateway-sp")),
    )
    monkeypatch.setattr(RequestAuthContext, "client_for", lambda self, mode: caller)
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = \"request-context\"\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")

    @contextmanager
    def build(agent: Any, script: list[Any]) -> Any:
        _install_model(monkeypatch, _ScriptedModel(scripted=script))
        app = compile_agent(agent, target="durable_agent_server", model="test",
                            service_ws=SimpleNamespace(config=SimpleNamespace(token="sp-token", host=HOST)),
                            checkpointer=InMemorySaver())
        monkeypatch.delenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL")
        monkeypatch.setenv("DATABRICKS_APP_NAME", "request-context")
        # The context manager runs the lifespan, which starts the SDK runtime.
        with TestClient(app) as client:
            yield SimpleNamespace(client=client, app=app)

    return build


def _http_body(request_context: dict[str, Any] | None = None) -> dict[str, Any]:
    input_: dict[str, Any] = {"messages": MESSAGES}
    if request_context is not None:
        input_["request_context"] = request_context
    return {"id": str(uuid.uuid4()), "session_id": "rc-http", "input": input_}


def test_durable_http_tool_reads_request_context(durable_http: Any) -> None:
    captured: list[dict[str, Any]] = []
    with durable_http(LlmAgent(name="http", tools=[_capture_tool(captured)]),
                      [_capture_call(), AIMessage(content="done")]) as host:
        response = host.client.post("/api/invocations", json=_http_body({"region": "emea"}),
                                    headers=_http_headers())
        assert response.status_code == 200, response.text
        assert captured == [{"region": "emea"}]


def test_durable_http_stream_reads_request_context(durable_http: Any) -> None:
    captured: list[dict[str, Any]] = []
    with durable_http(LlmAgent(name="http", tools=[_capture_tool(captured)]),
                      [_capture_call(), AIMessage(content="done")]) as host:
        response = host.client.post("/api/invocations", json=_http_body({"region": "emea"}) | {"stream": True},
                                    headers=_http_headers())
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        assert captured == [{"region": "emea"}]


def test_durable_http_refuses_identity_keys_in_request_context(durable_http: Any) -> None:
    """Admission passes the key through; the handler refuses it before the turn runs,
    surfacing as the invocation failure contract — the tool never executes."""
    captured: list[dict[str, Any]] = []
    with durable_http(LlmAgent(name="http", tools=[_capture_tool(captured)]),
                      [_capture_call(), AIMessage(content="done")]) as host:
        response = host.client.post("/api/invocations", json=_http_body({"user_token": "spoofed"}),
                                    headers=_http_headers())
        assert response.status_code == 500, response.text
        error = response.json()["error"]
        assert error["code"] == "AGENT_ERROR" and "identity fields" in error["message"]
        assert "user_token" in error["message"]
        assert captured == []


def test_durable_http_still_rejects_unknown_input_keys(durable_http: Any) -> None:
    captured: list[dict[str, Any]] = []
    with durable_http(LlmAgent(name="http", tools=[_capture_tool(captured)]),
                      [_capture_call(), AIMessage(content="done")]) as host:
        for input_ in [{"messages": MESSAGES, "bogus": 1},
                       {"messages": MESSAGES, "request_context": {"region": "emea"}, "bogus": 1}]:
            body = _http_body()
            body["input"] = input_
            response = host.client.post("/api/invocations", json=body, headers=_http_headers())
            assert response.status_code == 422, response.text
            assert response.json() == {"detail": "Native input must contain messages and optional resume; "
                                                 "session_id belongs in the top-level invocation envelope"}
            # A rejected id is never reserved.
            saved = host.client.get(f"/api/invocations/{body['id']}", headers=_http_headers())
            assert saved.status_code == 404
        assert captured == []


# --- ResponsesAgent host ------------------------------------------------------------


def test_responses_tool_reads_request_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from mlflow.types.responses import ResponsesAgentRequest

    from apx_agent._responses_agent import compile_to_responses_agent

    captured: list[dict[str, Any]] = []
    model = _ScriptedModel(scripted=[_capture_call(), AIMessage(content="done")])
    _install_model(monkeypatch, model)
    agent = LlmAgent(name="a", tools=[_capture_tool(captured)])
    non_stream, _stream = compile_to_responses_agent(agent, model="m")
    ws = MagicMock(name="ws")
    ws.config.host = HOST
    with patch("apx_agent._defaults._make_workspace_client", return_value=ws):
        response = non_stream(ResponsesAgentRequest(
            input=[{"role": "user", "content": "go"}],
            custom_inputs={"request_context": {"region": MARKER}},
        ))
    assert captured == [{"region": MARKER}]
    assert MARKER not in " ".join(str(item.model_dump()) for item in response.output)


# --- direct /tools/<name> route -------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_route_resolves_an_empty_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from apx_agent import AgentConfig, setup_agent

    monkeypatch.setattr(
        "apx_agent._defaults._make_workspace_client",
        lambda token=None, host=None: SimpleNamespace(
            config=SimpleNamespace(token=token, host=HOST)
        ),
    )

    def capture_context(context: Dependencies.RequestContext) -> str:
        """Return the request context this direct call sees."""
        return json.dumps(dict(context), sort_keys=True)

    app = FastAPI()
    app.state.workspace_client = SimpleNamespace(config=SimpleNamespace(token="sp-token", host=HOST))
    await setup_agent(app, LlmAgent(name="a", tools=[capture_context]), AgentConfig(name="a", api_prefix="/api"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://internal") as client:
        resp = await client.post("/api/tools/capture_context", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json() == "{}"
