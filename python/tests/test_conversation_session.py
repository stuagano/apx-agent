"""One conversation id travels across agent hops (#1391).

Outbound calls send ``x-apx-conversation``; inbound hosts validate it (a
short opaque token) and stamp it as the ``mlflow.trace.session`` trace
metadata on their own root trace, falling back to the turn's local session
id — so MLflow groups a whole multi-agent conversation by one value even
though every hop is its own root trace. A2A turns are local roots like every
other host (#1384/#1388 semantics): correlation by trace id and the shared
session value, never shared parentage. The conversation id is trace metadata
only — never a thread id, checkpoint key, store key, or auth input.

These tests use a FileStore, which has no span-level ingestion, so — as on
Databricks — only complete, locally-rooted traces are exported (the same
approach as test_durable_tracing.py and test_invocations_tracing.py).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")
pytest.importorskip("mlflow")

import mlflow  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from apx_agent import AgentConfig, LlmAgent, create_app  # noqa: E402
from apx_agent._mlflow_tracing import TRACE_SESSION_METADATA_KEY  # noqa: E402
from tests.test_runtime_targets import execution  # noqa: E402,F401

EXPERIMENT = "apx-conversation-session-test"
PAYLOAD = [{"role": "user", "content": "record"}]


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    """Isolate the turn contextvars and autolog between tests."""
    from apx_agent._mlflow_tracing import _ACTIVE_CONVERSATION, _ACTIVE_SESSION

    mlflow.langchain.autolog(disable=True)
    session = _ACTIVE_SESSION.set("")
    conversation = _ACTIVE_CONVERSATION.set(None)
    try:
        yield
    finally:
        _ACTIVE_SESSION.reset(session)
        _ACTIVE_CONVERSATION.reset(conversation)
        mlflow.langchain.autolog(disable=True)


@pytest.fixture
def trace_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A real export destination shaped like Databricks' full-trace export.

    FileStore implements no span-level ingestion, so only complete,
    locally-rooted traces are exported: MLflow's exporter skips any span with
    a remote parent. Export is forced synchronous so the read-back needs no
    flush.
    """
    monkeypatch.setenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")
    old_uri = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(f"file://{tmp_path}")
    mlflow.set_experiment(EXPERIMENT)
    mlflow.tracing.reset()
    yield
    mlflow.tracing.reset()
    mlflow.set_tracking_uri(old_uri)


def _traceparent(*, sampled: bool) -> str:
    """A synthetic W3C traceparent, as the hosting proxy would forward it."""
    return f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-{'01' if sampled else '00'}"


def _exported_traces() -> list[Any]:
    from apx_agent._mlflow_tracing import search_traces_for_experiment
    from apx_agent._trace_store import WARMUP_SPAN_NAME

    return [
        trace
        for trace in search_traces_for_experiment(EXPERIMENT, return_type="list")
        if trace.info.tags.get("mlflow.traceName") != WARMUP_SPAN_NAME
    ]


def _one_turn_trace() -> Any:
    traces = _exported_traces()
    assert len(traces) == 1, f"expected exactly one exported trace, got {len(traces)}"
    return traces[0]


def _session_of(trace: Any) -> str | None:
    return trace.info.trace_metadata.get(TRACE_SESSION_METADATA_KEY)


# ---------------------------------------------------------------------------
# Header validation
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "value,expected",
    [
        ("conv-1", "conv-1"),
        ("a.b:c_d-e", "a.b:c_d-e"),
        ("x" * 128, "x" * 128),
        ("  padded  ", "padded"),  # stripped, then validated
    ],
)
def test_conversation_id_validation_accepts_short_opaque_tokens(value: str, expected: str) -> None:
    from apx_agent._audit import valid_conversation_id

    assert valid_conversation_id(value) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "x" * 129,  # over-length: ignored, never truncated into a valid id
        "bad\nconv",  # control characters
        "bad\tconv",
        "conv é",  # non-ASCII
        "naïve",
        "has space",
        "{json}",  # structural characters
        "semi;colon",
        None,
        123,
    ],
)
def test_conversation_id_validation_rejects_everything_else(value: Any) -> None:
    from apx_agent._audit import valid_conversation_id

    assert valid_conversation_id(value) is None


# ---------------------------------------------------------------------------
# Native host (durable handlers)
# ---------------------------------------------------------------------------


def _context(invocation_id: str, session_id: str, emit: Any = None) -> Any:
    return SimpleNamespace(
        invocation_id=invocation_id, session_id=session_id,
        request_auth=None, is_recovery=False, emit=emit,
    )


def _handlers(execution: Any) -> Any:  # noqa: F811
    from apx_agent._durable_agent import compile_durable_handlers

    return compile_durable_handlers(
        execution.agent, model="test", service_ws=execution.ws,
        checkpointer=InMemorySaver(),
    )


@pytest.mark.unit
def test_native_hops_share_one_conversation_session(execution: Any, trace_store: None) -> None:  # noqa: F811
    """Caller then callee, both exported: one ``x-apx-conversation`` value
    stamps the same ``mlflow.trace.session`` on both hops' root traces, even
    though each hop has its own local session id."""
    from apx_agent._durable_agent import note_inbound_trace

    handlers = _handlers(execution)
    note_inbound_trace("inv-a", {"x-apx-conversation": "conv-hop"})
    result = asyncio.run(handlers.invoke(PAYLOAD, _context("inv-a", "sess-a")))
    assert result["status"] == "completed"
    note_inbound_trace("inv-b", {"x-apx-conversation": "conv-hop"})
    result = asyncio.run(handlers.invoke(PAYLOAD, _context("inv-b", "sess-b")))
    assert result["status"] == "completed"

    traces = _exported_traces()
    assert len(traces) == 2
    assert {_session_of(trace) for trace in traces} == {"conv-hop"}
    assert traces[0].info.trace_id != traces[1].info.trace_id


@pytest.mark.unit
def test_native_conversation_falls_back_to_local_session(execution: Any, trace_store: None) -> None:  # noqa: F811
    """No header: the trace session is the turn's local session id."""
    handlers = _handlers(execution)
    result = asyncio.run(handlers.invoke(PAYLOAD, _context("inv-local", "sess-local")))
    assert result["status"] == "completed"
    assert _session_of(_one_turn_trace()) == "sess-local"


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["x" * 129, "bad\nconv", "conv é", "has space"])
def test_native_invalid_conversation_header_is_ignored(
    execution: Any, trace_store: None, bad: str,  # noqa: F811
) -> None:
    """An invalid header is treated as absent — never an error, never
    truncated into a different valid id — so the local session wins."""
    from apx_agent._durable_agent import note_inbound_trace

    handlers = _handlers(execution)
    note_inbound_trace("inv-bad", {"x-apx-conversation": bad})
    result = asyncio.run(handlers.invoke(PAYLOAD, _context("inv-bad", "sess-safe")))
    assert result["status"] == "completed"
    assert _session_of(_one_turn_trace()) == "sess-safe"


@pytest.mark.unit
def test_native_conversation_stamp_survives_langgraph_autolog(
    execution: Any, trace_store: None,  # noqa: F811
) -> None:
    """LangGraph autolog writes ``mlflow.trace.session`` from the checkpoint
    thread id DURING ``graph.invoke`` (real autolog path, offline model); the
    conversation stamp lands after the graph, inside the root span, so it
    survives."""
    from apx_agent._durable_agent import note_inbound_trace, session_thread_config

    mlflow.langchain.autolog()
    handlers = _handlers(execution)
    note_inbound_trace("inv-auto", {"x-apx-conversation": "conv-auto"})
    result = asyncio.run(handlers.invoke(PAYLOAD, _context("inv-auto", "sess-auto")))
    assert result["status"] == "completed"

    trace = _one_turn_trace()
    thread_id = session_thread_config(
        getattr(execution.agent, "_name", None), "sess-auto", None
    )["configurable"]["thread_id"]
    assert len(trace.data.spans) > 1, "autolog added no spans — not exercising the real path"
    assert _session_of(trace) == "conv-auto"
    assert _session_of(trace) != thread_id


@pytest.mark.unit
def test_native_streaming_turn_stamps_conversation(execution: Any, trace_store: None) -> None:  # noqa: F811
    """The streaming path (``graph.stream`` via ``emit_message``) stamps the
    session too — the stamp lands after the stream loop, inside the span."""
    from apx_agent._durable_agent import note_inbound_trace

    events: list[Any] = []

    async def emit(event: Any) -> None:
        events.append(event)

    handlers = _handlers(execution)
    note_inbound_trace("inv-stream", {"x-apx-conversation": "conv-stream"})
    result = asyncio.run(handlers.invoke(PAYLOAD, _context("inv-stream", "sess-stream", emit=emit)))
    assert result["status"] == "completed"
    assert events, "no streamed events — the graph.stream path did not run"
    assert _session_of(_one_turn_trace()) == "conv-stream"


@pytest.mark.unit
def test_native_conversation_id_never_reaches_checkpoint_key(
    execution: Any, trace_store: None,  # noqa: F811
) -> None:
    """The conversation id is trace metadata only: the checkpoint thread id
    stays derived from the local session, untouched by the inbound header."""
    from apx_agent._durable_agent import note_inbound_trace, session_thread_config

    handlers = _handlers(execution)
    note_inbound_trace("inv-key", {"x-apx-conversation": "conv-not-a-key"})
    result = asyncio.run(handlers.invoke(PAYLOAD, _context("inv-key", "sess-key")))
    assert result["status"] == "completed"
    expected = session_thread_config(
        getattr(execution.agent, "_name", None), "sess-key", None
    )["configurable"]["thread_id"]
    assert result["checkpoint"]["thread_id"] == expected
    assert "conv-not-a-key" not in result["checkpoint"]["thread_id"]


# ---------------------------------------------------------------------------
# POST /invocations
# ---------------------------------------------------------------------------


def _stamping_spy(seen: list[str | None]) -> Any:
    """A chat_agent_for spy whose predict stamps the local session exactly the
    way the real ChatAgent's AGENT span does (via the real set_trace_session),
    and records the conversation id outbound calls would see mid-turn."""
    from apx_agent import _chat_agent as _ca_module

    original_factory = _ca_module.chat_agent_for

    def _spy_factory(agent_arg: Any, *, model: str, **kwargs: Any) -> Any:
        ca = original_factory(agent_arg, model=model)
        from mlflow.types.agent import ChatAgentChunk, ChatAgentMessage, ChatAgentResponse

        from apx_agent._mlflow_tracing import current_conversation_id, set_trace_session

        def _local_session(call_kwargs: dict[str, Any]) -> str:
            return (call_kwargs.get("custom_inputs") or {}).get("session_id", "sess-minted")

        def _predict(messages: Any, **call_kwargs: Any) -> Any:
            set_trace_session(None, _local_session(call_kwargs))
            seen.append(current_conversation_id())
            return ChatAgentResponse(
                messages=[ChatAgentMessage(role="assistant", content="ok", id="m1")]
            )

        def _predict_stream(messages: Any, **call_kwargs: Any) -> Any:
            set_trace_session(None, _local_session(call_kwargs))
            seen.append(current_conversation_id())
            return iter(
                [ChatAgentChunk(delta=ChatAgentMessage(role="assistant", content="ok", id="m1"))]
            )

        ca.predict = MagicMock(name="mock_predict", side_effect=_predict)
        ca.predict_stream = MagicMock(name="mock_predict_stream", side_effect=_predict_stream)
        return ca

    return _spy_factory


@pytest.fixture
def invocations_client(trace_store: None) -> Iterator[Any]:
    """A create_app() TestClient with the ChatAgent's predict methods stubbed
    (session-stamping like the real ones), plus the recorded conversation ids."""
    agent = LlmAgent(tools=[])
    config = AgentConfig(name="convo-test-agent", model="test-model")
    seen: list[str | None] = []

    from apx_agent import _chat_agent as _ca_module

    with (
        patch.object(_ca_module, "chat_agent_for", side_effect=_stamping_spy(seen)),
        patch("apx_agent._wiring._make_workspace_client") as mock_ws_factory,
    ):
        mock_ws_factory.return_value = MagicMock(name="sp_ws")
        app = create_app(agent, config=config)
        with TestClient(app) as test_client:
            yield test_client, seen


def _invocations_post(client: Any, session: str, headers: dict[str, str] | None = None,
                      stream: bool = False) -> Any:
    body: dict[str, Any] = {
        "messages": [{"role": "user", "content": "hi"}],
        "custom_inputs": {"session_id": session},
    }
    if stream:
        body["stream"] = True
    resp = client.post("/invocations", json=body, headers=headers or {})
    assert resp.status_code == 200, resp.text
    return resp


@pytest.mark.unit
def test_invocations_hops_share_one_conversation_session(invocations_client: Any) -> None:
    """Caller then callee, both exported: hop 1 originates the id from its
    local session (that is what its outbound calls would send), hop 2 stamps
    the received header over its own local session."""
    client, seen = invocations_client
    _invocations_post(client, "sess-hop-one")
    assert seen == ["sess-hop-one"], "outbound calls must forward the local session id"

    _invocations_post(client, "sess-hop-two", headers={"x-apx-conversation": seen[0]})
    assert seen[1] == "sess-hop-one", "outbound calls must forward the inbound id"

    traces = _exported_traces()
    assert len(traces) == 2
    assert {_session_of(trace) for trace in traces} == {"sess-hop-one"}
    assert traces[0].info.trace_id != traces[1].info.trace_id


@pytest.mark.unit
def test_invocations_conversation_falls_back_to_local_session(invocations_client: Any) -> None:
    """No header: the trace session is the local session the turn resolved."""
    client, _ = invocations_client
    _invocations_post(client, "sess-plain")
    assert _session_of(_one_turn_trace()) == "sess-plain"


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["x" * 129, "bad\nconv", "has space"])
def test_invocations_invalid_conversation_header_is_ignored(
    invocations_client: Any, bad: str,
) -> None:
    client, _ = invocations_client
    _invocations_post(client, "sess-valid", headers={"x-apx-conversation": bad})
    assert _session_of(_one_turn_trace()) == "sess-valid"


@pytest.mark.unit
def test_invocations_streaming_stamps_conversation(invocations_client: Any) -> None:
    """The streaming path (``_traced_stream``) stamps the session too."""
    client, _ = invocations_client
    _invocations_post(client, "sess-local", headers={"x-apx-conversation": "conv-stream"}, stream=True)
    assert _session_of(_one_turn_trace()) == "conv-stream"


# ---------------------------------------------------------------------------
# A2A
# ---------------------------------------------------------------------------


@pytest.fixture
def a2a_client(trace_store: None) -> Iterator[Any]:
    """A create_app() TestClient with the A2A surface and the same
    session-stamping predict stub as the /invocations fixture."""
    agent = LlmAgent(tools=[])
    config = AgentConfig(name="convo-a2a-agent", model="test-model")
    seen: list[str | None] = []

    from apx_agent import _chat_agent as _ca_module

    with (
        patch.object(_ca_module, "chat_agent_for", side_effect=_stamping_spy(seen)),
        patch("apx_agent._wiring._make_workspace_client") as mock_ws_factory,
    ):
        mock_ws_factory.return_value = MagicMock(name="sp_ws")
        app = create_app(agent, config=config)
        with TestClient(app) as test_client:
            yield test_client, seen


def _a2a_send(client: Any, context_id: str, headers: dict[str, str] | None = None) -> Any:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {
            "message": {
                "role": "user",
                "parts": [{"kind": "text", "text": "hi"}],
                "messageId": f"m-{uuid.uuid4().hex[:8]}",
                "contextId": context_id,
            }
        },
    }
    resp = client.post("/", json=body, headers=headers or {})
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"]["status"]["state"] == "completed"
    return resp


def _a2a_root(trace: Any) -> Any:
    roots = [span for span in trace.data.spans if span.parent_id is None]
    assert [span.name for span in roots] == ["POST / (A2A)"]
    return roots[0]


@pytest.mark.unit
def test_a2a_turn_exports_root_trace_with_sampled_correlation(a2a_client: Any) -> None:
    """A2A is root-plus-correlation like the other hosts (#1391): a local root
    trace (never the sender's parentage), the sampled inbound traceparent
    recorded, and the conversation id as the trace session."""
    from apx_agent._audit import traceparent_trace_id

    client, _ = a2a_client
    headers = {"traceparent": _traceparent(sampled=True), "x-apx-conversation": "conv-a2a"}
    _a2a_send(client, "ctx-a2a", headers=headers)

    trace = _one_turn_trace()
    root = _a2a_root(trace)
    inbound_id = traceparent_trace_id(headers["traceparent"])
    assert inbound_id is not None
    assert trace.info.trace_id.removeprefix("tr-") != inbound_id
    assert trace.info.tags["apx.outbound.trace_id"] == inbound_id
    assert root.attributes["apx.traceparent"] == headers["traceparent"]
    assert _session_of(trace) == "conv-a2a"


@pytest.mark.unit
def test_a2a_unsampled_traceparent_records_no_correlation(a2a_client: Any) -> None:
    """An unsampled traceparent is treated like no header (#1386): a root
    trace with no inbound stamps. The conversation header still stamps."""
    client, _ = a2a_client
    _a2a_send(
        client, "ctx-a2a",
        headers={"traceparent": _traceparent(sampled=False), "x-apx-conversation": "conv-a2a"},
    )
    trace = _one_turn_trace()
    root = _a2a_root(trace)
    assert "apx.outbound.trace_id" not in trace.info.tags
    assert "apx.traceparent" not in (root.attributes or {})
    assert _session_of(trace) == "conv-a2a"


@pytest.mark.unit
def test_a2a_hops_share_one_conversation_session(a2a_client: Any) -> None:
    """Caller then callee, both exported: the contextId-scoped local session
    originates the id; the receiving hop stamps it over its own."""
    client, seen = a2a_client
    _a2a_send(client, "ctx-hop-one")
    assert seen == ["ctx-hop-one"], "outbound calls must forward the local session id"

    _a2a_send(client, "ctx-hop-two", headers={"x-apx-conversation": seen[0]})
    assert seen[1] == "ctx-hop-one"

    traces = _exported_traces()
    assert len(traces) == 2
    assert {_session_of(trace) for trace in traces} == {"ctx-hop-one"}


@pytest.mark.unit
def test_a2a_conversation_falls_back_to_context_session(a2a_client: Any) -> None:
    """No header: the trace session is the contextId-derived local session."""
    client, _ = a2a_client
    _a2a_send(client, "ctx-local")
    assert _session_of(_one_turn_trace()) == "ctx-local"


# ---------------------------------------------------------------------------
# Outbound header
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_correlation_headers_carry_inbound_conversation() -> None:
    """``_remote.py``'s one correlation-header builder (SDK, HTTP, durable and
    streaming paths all consume it) sends the inbound id when this hop has one."""
    from apx_agent._mlflow_tracing import set_active_conversation
    from apx_agent._remote import RemoteDatabricksAgent

    agent = RemoteDatabricksAgent("https://peer.example")
    set_active_conversation("conv-inbound")
    headers = agent._correlation_headers()
    assert headers["x-apx-conversation"] == "conv-inbound"


@pytest.mark.unit
def test_correlation_headers_fall_back_to_local_session() -> None:
    """With no inbound id the caller originates it from its local session id."""
    from apx_agent._mlflow_tracing import set_trace_session
    from apx_agent._remote import RemoteDatabricksAgent

    agent = RemoteDatabricksAgent("https://peer.example")
    set_trace_session(None, "sess-local")
    headers = agent._correlation_headers()
    assert headers["x-apx-conversation"] == "sess-local"


@pytest.mark.unit
def test_native_leaf_sends_conversation_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """``invoke_native_leaf`` posts the conversation id to the native child."""
    import httpx
    from langchain_core.messages import HumanMessage
    from pydantic import BaseModel, ConfigDict

    from apx_agent._mlflow_tracing import set_active_conversation
    from apx_agent._native_input import native_data_part
    from apx_agent._native_remote import _NATIVE_INVOCATION, invoke_native_leaf
    from apx_agent._remote import _RemoteLeafBinding

    class Packet(BaseModel):
        model_config = ConfigDict(extra="forbid")

        amount: int

    agent = LlmAgent(
        name="leaf", input_schema=Packet, input_key="signal",
        output_schema=Packet, output_key="signal", tools=[],
    )
    sent: list[dict[str, str]] = []
    saved: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(dict(request.headers))
        if request.method == "POST":
            body = json.loads(request.content)
            part = native_data_part(Packet, {"amount": 4})
            record = {
                "id": body["id"],
                "status": "completed",
                "output": {
                    "status": "completed",
                    "correlation": body["input"]["correlation"],
                    "messages": [
                        {
                            "type": "ai",
                            "content": "done",
                            "additional_kwargs": {"apx_data_parts": [part]},
                        }
                    ],
                },
            }
            saved.append(record)
            return httpx.Response(200, json=record)
        if request.url.path.endswith("/events"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=saved[0])

    transport = httpx.MockTransport(handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    scope_id = str(uuid.uuid4())
    token = _NATIVE_INVOCATION.set(
        {"id": scope_id, "sender": "fleet", "calls": {}, "emit": None}
    )
    set_active_conversation("conv-native")
    try:
        binding = _RemoteLeafBinding(
            logical_name="leaf", card_url="http://leaf.test", transport="native", timeout_s=5
        )
        state = {
            "messages": [HumanMessage(content="run")],
            "state": {"signal": {"amount": 4}},
        }
        result = asyncio.run(
            invoke_native_leaf(
                agent, binding, state,
                {"X-Forwarded-Access-Token": "test-sentinel"}, None,
            )
        )
    finally:
        _NATIVE_INVOCATION.reset(token)
    assert result["messages"], "the native leaf round trip failed"
    assert sent[0]["x-apx-conversation"] == "conv-native"
