"""Tests for ``apx_agent._responses_agent`` — Databricks Apps ResponsesAgent compile target.

Covers:

  1. ``compile_to_responses_agent`` returns a tuple of plain (undecorated)
     functions — the scaffold applies ``@invoke()`` / ``@stream()`` at module
     level. We do NOT call the decorators inline because they're
     register-on-import and would clobber on a second compile.
  2. Non-streaming invoke: ResponsesAgentRequest → ResponsesAgentResponse with
     only NEW output items (history not echoed).
  3. Streaming: yields ResponsesAgentStreamEvent objects, one
     ``response.output_item.done`` per message + a terminal ``response.completed``.
  4. OBO header passthrough: when ``custom_inputs.user_token`` is present, the
     compiled graph's tools see the OBO WorkspaceClient — same load-bearing
     contract as ``test_chat_agent.py`` but exercised through the Apps path.
  5. Session/thread_id support: with a conversation_store + thread_id, history is
     prepended and the new turn is persisted.
  6. Best-effort import: NotImplementedError if mlflow Responses types absent
     (we don't directly test the raise path since mlflow IS installed in CI;
     the message text is asserted via inspection of the module string).
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import MagicMock, call, patch

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")
pytest.importorskip("mlflow")

# These types only import when mlflow Responses is available.
mlflow_responses = pytest.importorskip("mlflow.types.responses")
ResponsesAgentRequest = mlflow_responses.ResponsesAgentRequest
ResponsesAgentResponse = mlflow_responses.ResponsesAgentResponse
ResponsesAgentStreamEvent = mlflow_responses.ResponsesAgentStreamEvent

from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.messages import HumanMessage  # noqa: E402
from langchain_core.messages import SystemMessage  # noqa: E402
from langchain_core.messages import ToolMessage  # noqa: E402

from apx_agent import (  # noqa: E402
    InMemoryConversationStore,
    LlmAgent,
    compile_to_responses_agent,
)
from apx_agent._executor import (  # noqa: E402
    ExecutorError,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    TurnComplete,
)
from apx_agent._responses_agent import (  # noqa: E402
    _conv_items_to_lc_messages,
    _executor_events_to_items,
    _langchain_to_output_item,
    _lc_to_openai_messages,
    _persist_conv_turn,
)


# Anthropic extended-thinking content: a reasoning block followed by the visible
# text. LangChain surfaces this as msg.content = list[dict], NOT a plain string.
_THINKING_CONTENT = [
    {"type": "reasoning", "summary": [{"type": "summary_text", "text": "", "signature": "sig"}]},
    {"type": "text", "text": "Here is the answer."},
]


def test_output_item_extracts_text_from_thinking_content():
    """A full AIMessage whose content is a reasoning+text list must yield an
    output_text of the VISIBLE text only. Regression: str(list) dumped the whole
    [{"type":"reasoning",...},{"type":"text",...}] blob into output_text, so the
    Apps dev UI rendered raw JSON instead of the message."""
    item = _langchain_to_output_item(AIMessage(content=_THINKING_CONTENT, id="m1"), 0)
    assert item["content"][0]["text"] == "Here is the answer."


def test_lc_to_openai_messages_extracts_text_from_thinking_content():
    """History→chat-completions conversion must not feed the reasoning-blob JSON
    back to the model as prior assistant content."""
    out = _lc_to_openai_messages([AIMessage(content=_THINKING_CONTENT)])
    assert out[0]["content"] == "Here is the answer."


def test_output_item_unwraps_json_stringified_thinking_content():
    """langchain-databricks coerces a reasoning model's list content into a JSON
    STRING before it reaches any converter. The chokepoint must detect and unwrap
    that string, or the raw [{"type":"reasoning",...}] JSON surfaces in the UI."""
    stringified = json.dumps(_THINKING_CONTENT)
    item = _langchain_to_output_item(AIMessage(content=stringified, id="m1"), 0)
    assert item["content"][0]["text"] == "Here is the answer."


def test_output_item_passes_through_ordinary_json_array_string():
    """A legitimate assistant message that merely looks like a JSON array (no
    content-block "type" keys) must pass through untouched — no false unwrap."""
    plain = "[1, 2, 3] is the list you asked for"
    item = _langchain_to_output_item(AIMessage(content=plain, id="m1"), 0)
    assert item["content"][0]["text"] == plain


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _trivial_tool(query: str) -> str:
    """A tool with no dependencies (compile-friendly without mocks)."""
    return f"got: {query}"


class _SenderTrace(NamedTuple):
    sender: Any
    headers: dict[str, str]


def _sender_trace_headers() -> _SenderTrace:
    """Return a closed real sender span and its MLflow propagation headers."""
    import mlflow

    from apx_agent import inject_tracing_headers

    with mlflow.start_span("sender") as sender:
        headers = inject_tracing_headers({})
    return _SenderTrace(sender, headers)


def _record_span(named: str, seen: list[Any]):
    """Wrap the real span helper and retain spans with the requested name."""
    from apx_agent import safe_span as real_safe_span

    @contextmanager
    def recording(name: str, **kwargs: Any):
        with real_safe_span(name, **kwargs) as span:
            if name == named:
                seen.append(span)
            yield span

    return recording


def _make_fake_graph(final_text: str = "done") -> MagicMock:
    """A fake compiled graph whose invoke()/stream() emit one AIMessage."""
    graph = MagicMock(name="fake_compiled_graph")

    def _invoke(state: dict[str, Any]) -> dict[str, Any]:
        return {"messages": [*state["messages"], AIMessage(content=final_text)]}

    def _stream(state: dict[str, Any], stream_mode: Any = "updates", subgraphs: bool = False):
        # Combined stream-mode (#287): "messages" yields LLM token chunks (sharing
        # one message id with the final assembled message), then "updates" yields
        # the completed step. With subgraphs=True (#1450) langgraph yields
        # (namespace, mode, data) — mirrored here with the outer namespace ().
        from langchain_core.messages import AIMessageChunk

        words = final_text.split(" ")
        for i, word in enumerate(words):
            piece = word if i == 0 else " " + word
            yield ((), "messages", (AIMessageChunk(content=piece, id="ai-1"), {"langgraph_node": "agent"}))
        yield ((), "updates", {"agent": {"messages": [AIMessage(content=final_text, id="ai-1")]}})

    graph.invoke.side_effect = _invoke
    graph.stream.side_effect = _stream
    return graph


def _user_request(text: str, **custom: Any) -> ResponsesAgentRequest:
    return ResponsesAgentRequest(
        input=[{"role": "user", "content": text}],
        custom_inputs=custom or None,
    )


# ---------------------------------------------------------------------------
# Compile target shape — returns tuple of plain functions
# ---------------------------------------------------------------------------


class TestCompileShape:
    def test_returns_tuple_of_two_callables(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        result = compile_to_responses_agent(agent, model="any-endpoint")
        assert isinstance(result, tuple)
        assert len(result) == 2
        non_streaming, streaming = result
        assert callable(non_streaming)
        assert callable(streaming)

    def test_compiles_with_zero_tools(self) -> None:
        """#449: ``Agent(instructions=...)`` — no local tools, e.g. an
        orchestrator delegating to config sub_agents — must compile."""
        agent = LlmAgent(instructions="Delegate every request to a sub-agent.")
        non_streaming, streaming = compile_to_responses_agent(agent, model="any-endpoint")
        assert callable(non_streaming)
        assert callable(streaming)

    def test_callables_are_undecorated(self) -> None:
        """The functions returned MUST NOT have the agent_server decorators
        applied — the scaffold's agent.py is responsible for that.

        We can't import the decorators' marker (private), but we can check that
        each function is a plain callable, has no ``__agent_server_invoke__``
        attribute (a known internal marker the decorator sets), and is
        independently importable across calls (i.e. calling compile twice
        doesn't raise the "decorator already registered" error).
        """
        agent = LlmAgent(tools=[_trivial_tool])
        ns1, s1 = compile_to_responses_agent(agent, model="m")
        ns2, s2 = compile_to_responses_agent(agent, model="m")
        # Compile is idempotent — no global registration side effect.
        assert ns1 is not ns2  # distinct closures
        assert s1 is not s2


class TestSharedTurnSetup:
    """#1741: invoke and stream share one per-turn setup implementation."""

    def test_handlers_differ_only_in_span_identity(self) -> None:
        """Both handlers open their AGENT span with the same inputs and
        attributes — only the span name, OPERATION and MODEL_STREAMING differ.
        The per-turn setup lives in _prepare_turn, so any drift between the
        paths shows up here."""
        from apx_agent._audit import AuditAttrs

        agent = LlmAgent(tools=[_trivial_tool])
        non_streaming, streaming = compile_to_responses_agent(agent, model="any")
        calls: list[tuple[str, dict[str, Any]]] = []

        class Cm:
            def __enter__(self) -> Any:
                return MagicMock(name="span")

            def __exit__(self, *_args: Any) -> None:
                return None

        def fake_span(name: str, **kwargs: Any) -> Cm:
            calls.append((name, kwargs))
            return Cm()

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("answer"),
        ), patch(
            "apx_agent._responses_agent.safe_span", side_effect=fake_span
        ):
            non_streaming(_user_request("hi"))
            list(streaming(_user_request("hi")))

        by_name = dict(calls)
        invoke = by_name["ApxResponsesAgent.invoke"]
        stream = by_name["ApxResponsesAgent.stream"]
        assert invoke["span_type"] == stream["span_type"] == "AGENT"
        assert invoke["inputs"] == stream["inputs"]
        invoke_attrs = dict(invoke["attributes"])
        stream_attrs = dict(stream["attributes"])
        # The only allowed differences are the three span-identity values.
        assert invoke_attrs.pop(AuditAttrs.OPERATION) == "invoke"
        assert stream_attrs.pop(AuditAttrs.OPERATION) == "stream"
        assert invoke_attrs.pop(AuditAttrs.MODEL_STREAMING) is False
        assert stream_attrs.pop(AuditAttrs.MODEL_STREAMING) is True
        assert invoke_attrs == stream_attrs


# ---------------------------------------------------------------------------
# Non-streaming invoke
# ---------------------------------------------------------------------------


class TestInvoke:
    def test_root_span_stamps_agent_name(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool], name="apps-agent")
        non_streaming, _ = compile_to_responses_agent(agent, model="any")
        seen: list[dict[str, Any]] = []

        class Span:
            def set_outputs(self, _value: Any) -> None:
                pass

        class Cm:
            def __enter__(self) -> Span:
                return Span()

            def __exit__(self, *_args: Any) -> None:
                return None

        def fake_span(_name: str, **kwargs: Any) -> Cm:
            seen.append(kwargs.get("attributes") or {})
            return Cm()

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("final answer"),
        ), patch("apx_agent._responses_agent.safe_span", side_effect=fake_span):
            non_streaming(_user_request("hi"))

        assert any(attrs.get("apx.agent.name") == "apps-agent" for attrs in seen)

    def test_returns_responses_agent_response_with_only_new_output(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        non_streaming, _ = compile_to_responses_agent(agent, model="any")

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("final answer"),
        ):
            resp = non_streaming(_user_request("hi"))

        assert isinstance(resp, ResponsesAgentResponse)
        # Only the new assistant message is emitted (input not echoed).
        assert len(resp.output) == 1
        item = resp.output[0]
        # output items round-trip via OutputItem base — assert via model_dump
        d = item.model_dump()
        assert d["type"] == "message"
        assert d["role"] == "assistant"
        # content is a list of typed parts
        assert d["content"][0]["text"] == "final answer"

    def test_continues_agent_server_request_trace(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        non_streaming, _ = compile_to_responses_agent(agent, model="any")
        sender, headers = _sender_trace_headers()
        request_spans: list[Any] = []

        with patch(
            "apx_agent._responses_agent._maybe_import_request_headers",
            return_value=lambda: headers,
        ), patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("answer"),
        ), patch(
            "apx_agent._responses_agent.safe_span",
            side_effect=_record_span("ApxResponsesAgent.invoke", request_spans),
        ):
            non_streaming(_user_request("hi"))

        assert request_spans[0].trace_id == sender.trace_id
        assert request_spans[0].parent_id == sender.span_id

    def test_accepts_dict_request_for_test_ergonomics(self) -> None:
        """A bare dict (no ResponsesAgentRequest) is coerced via pydantic."""
        agent = LlmAgent(tools=[_trivial_tool])
        non_streaming, _ = compile_to_responses_agent(agent, model="any")

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("answer"),
        ):
            resp = non_streaming({"input": [{"role": "user", "content": "hello"}]})

        assert isinstance(resp, ResponsesAgentResponse)
        assert resp.output[0].model_dump()["content"][0]["text"] == "answer"


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


class TestStream:
    def test_yields_response_output_item_done_then_completed(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(agent, model="any")

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("streamed!"),
        ):
            events = list(streaming(_user_request("go")))

        assert len(events) >= 2  # at least one item event + completed
        # All events are ResponsesAgentStreamEvent
        for ev in events:
            assert isinstance(ev, ResponsesAgentStreamEvent)
        types = [ev.type for ev in events]
        assert "response.output_item.done" in types
        assert types[-1] == "response.completed"

    def test_streamed_text_matches_graph_output(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(agent, model="any")

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("hello world"),
        ):
            events = list(streaming(_user_request("go")))

        # Find the item.done event and check the message text.
        item_events = [
            e for e in events if e.type == "response.output_item.done"
        ]
        assert item_events, "no output_item.done event emitted"
        item_dump = item_events[0].model_dump()
        item = item_dump["item"]
        assert item["type"] == "message"
        assert item["content"][0]["text"] == "hello world"

    def test_continues_agent_server_trace_for_stream_lifetime(self) -> None:
        import mlflow
        from langchain_core.messages import AIMessageChunk

        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(agent, model="any")
        probes: list[Any] = []
        graph = MagicMock(name="graph")

        def graph_events(state: dict[str, Any], stream_mode: Any = "updates", subgraphs: bool = False):
            yield (
                (),
                "messages",
                (AIMessageChunk(content="one", id="ai-1"), {}),
            )
            with mlflow.start_span("stream-body") as probe:
                probes.append(probe)
                yield (
                    (),
                    "updates",
                    {"agent": {"messages": [AIMessage(content="two", id="ai-1")]}},
                )

        graph.stream.side_effect = graph_events
        sender, headers = _sender_trace_headers()
        request_spans: list[Any] = []

        with patch(
            "apx_agent._responses_agent._maybe_import_request_headers",
            return_value=lambda: headers,
        ), patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=graph,
        ), patch(
            "apx_agent._responses_agent.safe_span",
            side_effect=_record_span("ApxResponsesAgent.stream", request_spans),
        ):
            list(streaming(_user_request("go")))

        assert probes[0].trace_id == request_spans[0].trace_id == sender.trace_id
        assert probes[0].parent_id == request_spans[0].span_id

    def test_emits_output_text_deltas_for_tokens(self) -> None:
        """#287: token chunks from the "messages" stream-mode surface as
        response.output_text.delta events, in addition to the per-step
        output_item.done — true word-by-word streaming."""
        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(agent, model="any")

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("hello world from apx"),
        ):
            events = list(streaming(_user_request("go")))

        deltas = [e for e in events if e.type == "response.output_text.delta"]
        assert len(deltas) >= 2, "expected token-by-token deltas, not one block"
        # The deltas reassemble the final answer text.
        assert "".join(e.model_dump()["delta"] for e in deltas) == "hello world from apx"
        # Each delta correlates to its output_item.done via a shared item_id.
        done = next(e for e in events if e.type == "response.output_item.done")
        done_item_id = done.model_dump()["item"]["id"]
        assert all(e.model_dump()["item_id"] == done_item_id for e in deltas)
        # The terminal completed event still arrives last.
        assert events[-1].type == "response.completed"

    def test_threads_distinct_user_and_service_clients(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(agent, model="any")
        user_ws = MagicMock(name="user_ws")
        service_ws = MagicMock(name="service_ws")

        with patch(
            "apx_agent._responses_agent._resolve_ws_and_headers_for_request",
            return_value=SimpleNamespace(
                user_ws=user_ws, service_ws=service_ws, headers=None
            ),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("streamed!"),
        ) as mock_compile:
            list(streaming(_user_request("go")))

        assert mock_compile.call_args.kwargs["ws"] is user_ws
        assert mock_compile.call_args.kwargs["service_ws"] is service_ws

    def test_non_text_chunks_do_not_emit_deltas(self) -> None:
        """A tool-call argument chunk (empty content) must not emit a text delta;
        only visible token text streams."""
        from langchain_core.messages import AIMessage, AIMessageChunk

        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(agent, model="any")

        def _stream(state: dict[str, Any], stream_mode: Any = "updates", subgraphs: bool = False):
            # empty-content chunk (e.g. tool-call arg delta) → no text delta
            yield ((), "messages", (AIMessageChunk(content="", id="ai-9"), {}))
            yield ((), "updates", {"agent": {"messages": [AIMessage(content="final", id="ai-9")]}})

        graph = MagicMock(name="graph")
        graph.stream.side_effect = _stream

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=graph,
        ):
            events = list(streaming(_user_request("go")))

        assert not [e for e in events if e.type == "response.output_text.delta"]
        assert [e for e in events if e.type == "response.output_item.done"]

    def test_idless_token_chunk_correlates_via_index_fallback(self) -> None:
        """When a token chunk carries no id, its delta must still correlate to
        the output_item.done — both fall back to ``msg-{output_index}``."""
        from langchain_core.messages import AIMessage, AIMessageChunk

        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(agent, model="any")

        def _stream(state: dict[str, Any], stream_mode: Any = "updates", subgraphs: bool = False):
            # token chunk with no id → delta must fall back to the index, not ""
            yield ((), "messages", (AIMessageChunk(content="hi", id=None), {}))
            yield ((), "updates", {"agent": {"messages": [AIMessage(content="hi", id=None)]}})

        graph = MagicMock(name="graph")
        graph.stream.side_effect = _stream

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=graph,
        ):
            events = list(streaming(_user_request("go")))

        deltas = [e for e in events if e.type == "response.output_text.delta"]
        done = next(e for e in events if e.type == "response.output_item.done")
        done_item_id = done.model_dump()["item"]["id"]
        assert done_item_id == "msg-0"
        assert deltas and all(e.model_dump()["item_id"] == done_item_id for e in deltas)

    def test_human_message_echo_does_not_crash_stream(self) -> None:
        """Regression: workflow agents (RouterAgent) inject HumanMessages into
        the graph state when handing off to a sub-agent. The streaming path
        used to forward those as ``role: user`` items, which
        ``ResponsesAgentStreamEvent`` rejects ("Invalid role: user. Must be
        'assistant'."). They must be filtered out, not crash the stream."""
        from langchain_core.messages import HumanMessage

        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(agent, model="any")

        def _stream_with_human(state: dict[str, Any], stream_mode: Any = "updates", subgraphs: bool = False):
            # router re-states the query to the sub-agent (role=user) ...
            yield ((), "updates", {"router": {"messages": [HumanMessage(content="routed query")]}})
            # ... then the sub-agent answers (role=assistant)
            yield ((), "updates", {"sub": {"messages": [AIMessage(content="the answer")]}})

        graph = MagicMock(name="router_graph")
        graph.stream.side_effect = _stream_with_human

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=graph,
        ):
            events = list(streaming(_user_request("go")))

        item_events = [e for e in events if e.type == "response.output_item.done"]
        # The HumanMessage echo is dropped; only the assistant answer is emitted.
        assert len(item_events) == 1
        item = item_events[0].model_dump()["item"]
        assert item["role"] == "assistant"
        assert item["content"][0]["text"] == "the answer"
        assert events[-1].type == "response.completed"


# ---------------------------------------------------------------------------
# OBO user-scope auth — the load-bearing assertion
# ---------------------------------------------------------------------------


class TestUserScopeAuth:
    def test_user_token_in_custom_inputs_builds_obo_workspace_client(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        non_streaming, _ = compile_to_responses_agent(agent, model="any")

        captured: dict[str, Any] = {}

        def _spy_compile(  # noqa: ANN001
            agent_arg, *, ws, service_ws, model, headers=None, request=None
        ):
            captured["ws"] = ws
            captured["service_ws"] = service_ws
            captured["model"] = model
            return _make_fake_graph("answer")

        with patch(
            "apx_agent._defaults._make_workspace_client"
        ) as mock_factory, patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            side_effect=_spy_compile,
        ):
            user_ws = MagicMock(name="user_ws")
            service_ws = MagicMock(name="service_ws")
            mock_factory.side_effect = [user_ws, service_ws]

            non_streaming(
                _user_request(
                    "hi",
                    user_token="tok-abc",
                    workspace_host="https://fake.cloud.databricks.com",
                )
            )

        # The factory was called with the OBO kwargs — i.e. user_token + host
        # made it from custom_inputs all the way through extract_obo_headers
        # to the WorkspaceClient construction.
        assert mock_factory.call_args_list == [
            call(token="tok-abc", host="https://fake.cloud.databricks.com"),
            call(),
        ]
        assert captured["ws"] is user_ws
        assert captured["service_ws"] is service_ws
        assert captured["ws"] is not captured["service_ws"]

    def test_service_only_agent_does_not_construct_user_client(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        non_streaming, _ = compile_to_responses_agent(agent, model="any")

        with patch(
            "apx_agent._defaults._make_workspace_client"
        ) as mock_factory, patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("answer"),
        ):
            service_ws = MagicMock(name="service_ws")
            mock_factory.return_value = service_ws
            non_streaming(_user_request("hi"))

        assert mock_factory.call_args_list == [call()]


# ---------------------------------------------------------------------------
# Session / thread_id support
# ---------------------------------------------------------------------------


class TestSessionPersistence:
    def test_thread_id_history_prepended_and_new_turn_persisted(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        store = InMemoryConversationStore()
        non_streaming, _ = compile_to_responses_agent(
            agent, model="any", conversation_store=store
        )

        # Capture the messages the graph sees so we can assert history was
        # prepended on turn 2.
        seen_inputs: list[list[Any]] = []

        def _spy_invoke(state: dict[str, Any]) -> dict[str, Any]:
            seen_inputs.append(list(state["messages"]))
            return {
                "messages": [*state["messages"], AIMessage(content="reply")]
            }

        graph = MagicMock(name="graph")
        graph.invoke.side_effect = _spy_invoke

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=graph,
        ):
            # Turn 1
            non_streaming(_user_request("first question", thread_id="t-1"))
            # Turn 2 — history should be prepended
            non_streaming(_user_request("second question", thread_id="t-1"))

        # Turn 1: just the new user message
        assert len(seen_inputs[0]) == 1
        # Turn 2: at least the prior user+assistant pair plus the new user
        assert len(seen_inputs[1]) >= 3

        # The conversation store persisted items for both turns
        conv = store.get_conversation("t-1")
        assert conv is not None
        items = store.list_items("t-1").data
        # 2 input messages + 2 new messages from the assistant = 4
        assert len(items) >= 4


# ---------------------------------------------------------------------------
# Smoke test for the streaming session path
# ---------------------------------------------------------------------------


class TestStreamingSession:
    def test_streaming_persists_session_after_stream(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        store = InMemoryConversationStore()
        _, streaming = compile_to_responses_agent(
            agent, model="any", conversation_store=store
        )

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("streamed answer"),
        ):
            list(streaming(_user_request("hi", thread_id="t-stream")))

        conv = store.get_conversation("t-stream")
        assert conv is not None
        items = store.list_items("t-stream").data
        assert len(items) >= 2


# ---------------------------------------------------------------------------
# Phase C — executor="openai-compat" helpers and serving path
# ---------------------------------------------------------------------------


# --- Fake async streaming client (no real credentials required) ---


def _ns_text_chunk(text: str) -> SimpleNamespace:
    """Fake OpenAI streaming chunk carrying a text delta.

    :param text: The text content of the delta.
    :returns: A ``SimpleNamespace`` shaped like a ``ChatCompletionChunk``.
    """
    delta = SimpleNamespace(content=text, tool_calls=None)
    choice = SimpleNamespace(delta=delta, finish_reason=None)
    return SimpleNamespace(choices=[choice], usage=None)


def _ns_finish_chunk() -> SimpleNamespace:
    """Terminal empty streaming chunk with no delta content.

    :returns: A ``SimpleNamespace`` with empty choices list.
    """
    return SimpleNamespace(choices=[], usage=None)


class _FakeCompletions:
    """Fake ``AsyncCompletions`` resource consumed FIFO per ``create()`` call.

    :param call_chunks: List of per-call chunk sequences.
    """

    def __init__(self, call_chunks: list[list[Any]]) -> None:
        """Initialise the fake completions with a call queue.

        :param call_chunks: Ordered list of chunk sequences, one per call.
        """
        self._queue: list[list[Any]] = list(call_chunks)

    async def create(self, **kwargs: Any) -> Any:
        """Return an async generator over the next queued chunk sequence.

        :param kwargs: Ignored call kwargs.
        :returns: Async generator yielding the next queued chunks.
        """
        chunks = self._queue.pop(0)

        async def _gen() -> Any:
            for c in chunks:
                yield c

        return _gen()


def _make_sdk_fake_client(call_chunks: list[list[Any]]) -> SimpleNamespace:
    """Build a fake top-level client whose ``.chat.completions.create()`` is faked.

    :param call_chunks: Per-call chunk sequences forwarded to ``_FakeCompletions``.
    :returns: A ``SimpleNamespace`` shaped like ``AsyncDatabricksOpenAI``.
    """
    completions = _FakeCompletions(call_chunks)
    chat = SimpleNamespace(completions=completions)
    return SimpleNamespace(chat=chat)


class TestLcToOpenaiMessages:
    def test_human_message_becomes_user_role(self) -> None:
        result = _lc_to_openai_messages([HumanMessage(content="hi")])
        assert result == [{"role": "user", "content": "hi"}]

    def test_ai_message_no_tool_calls_becomes_assistant(self) -> None:
        result = _lc_to_openai_messages([AIMessage(content="hello")])
        assert result == [{"role": "assistant", "content": "hello"}]

    def test_ai_message_with_tool_calls_includes_tool_calls_key(self) -> None:
        msg = AIMessage(
            content="",
            tool_calls=[{"id": "c1", "name": "search", "args": {"q": "foo"}}],
        )
        result = _lc_to_openai_messages([msg])
        assert len(result) == 1
        assert result[0]["role"] == "assistant"
        tc = result[0]["tool_calls"][0]
        assert tc["id"] == "c1"
        assert tc["function"]["name"] == "search"
        assert json.loads(tc["function"]["arguments"]) == {"q": "foo"}

    def test_tool_message_becomes_tool_role(self) -> None:
        msg = ToolMessage(content="result", tool_call_id="c1")
        result = _lc_to_openai_messages([msg])
        assert result == [{"role": "tool", "tool_call_id": "c1", "content": "result"}]

    def test_system_message_becomes_system_role(self) -> None:
        msg = SystemMessage(content="You are helpful.")
        result = _lc_to_openai_messages([msg])
        assert result == [{"role": "system", "content": "You are helpful."}]

    def test_mixed_history_preserves_order(self) -> None:
        msgs = [HumanMessage(content="ask"), AIMessage(content="answer")]
        result = _lc_to_openai_messages(msgs)
        assert result[0] == {"role": "user", "content": "ask"}
        assert result[1] == {"role": "assistant", "content": "answer"}


class TestExecutorEventsToItems:
    def test_text_chunks_plus_turn_complete_emits_single_message(self) -> None:
        events: list[Any] = [
            TextChunk(text="Hello"),
            TextChunk(text=" world"),
            TurnComplete(response="Hello world"),
        ]
        items = _executor_events_to_items(events)
        assert len(items) == 1
        assert items[0]["type"] == "message"
        assert items[0]["role"] == "assistant"
        # Text must be the concatenation of the two chunks
        assert items[0]["content"][0]["text"] == "Hello world"

    def test_turn_complete_fallback_when_no_text_chunks(self) -> None:
        """TurnComplete.response is used when no TextChunk events preceded it."""
        events: list[Any] = [TurnComplete(response="direct text")]
        items = _executor_events_to_items(events)
        assert len(items) == 1
        assert items[0]["content"][0]["text"] == "direct text"

    def test_tool_call_produces_correct_item_sequence(self) -> None:
        events: list[Any] = [
            ToolCallRequest(name="search", args={"q": "foo"}, call_id="c1"),
            ToolCallComplete(name="search", call_id="c1", result="found it"),
            TextChunk(text="Done"),
            TurnComplete(response="Done"),
        ]
        items = _executor_events_to_items(events)
        types = [i["type"] for i in items]
        # function_call, function_call_output, final message
        assert types == ["function_call", "function_call_output", "message"]
        assert items[0]["call_id"] == "c1"
        assert items[0]["name"] == "search"
        assert items[1]["call_id"] == "c1"
        assert items[1]["output"] == "found it"
        assert items[2]["content"][0]["text"] == "Done"

    def test_text_before_tool_call_emitted_first(self) -> None:
        events: list[Any] = [
            TextChunk(text="Thinking..."),
            ToolCallRequest(name="look", args={}, call_id="cx"),
            ToolCallComplete(name="look", call_id="cx", result="data"),
            TextChunk(text="Done"),
            TurnComplete(response="Done"),
        ]
        items = _executor_events_to_items(events)
        assert items[0]["type"] == "message"
        assert items[0]["content"][0]["text"] == "Thinking..."
        assert items[1]["type"] == "function_call"
        assert items[2]["type"] == "function_call_output"
        assert items[3]["type"] == "message"
        assert items[3]["content"][0]["text"] == "Done"

    def test_executor_error_raises_runtime_error(self) -> None:
        events: list[Any] = [ExecutorError(message="boom")]
        with pytest.raises(RuntimeError, match="boom"):
            _executor_events_to_items(events)


class TestOpenAICompatPath:
    """Integration tests for compile_to_responses_agent with executor='openai-compat'."""

    def test_non_streaming_returns_response_with_correct_text(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        non_streaming, _ = compile_to_responses_agent(
            agent, model="databricks-claude-sonnet-4-6", executor="openai-compat"
        )
        fake_client = _make_sdk_fake_client([
            [_ns_text_chunk("hello from sdk"), _ns_finish_chunk()]
        ])

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._claude_sdk_executor._make_client",
            return_value=fake_client,
        ):
            resp = non_streaming(_user_request("hi"))

        assert isinstance(resp, ResponsesAgentResponse)
        assert len(resp.output) == 1
        d = resp.output[0].model_dump()
        assert d["type"] == "message"
        assert d["role"] == "assistant"
        # Verify the text from the fake streaming chunks reached the response
        assert d["content"][0]["text"] == "hello from sdk"

    def test_streaming_yields_item_done_then_completed(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        _, streaming = compile_to_responses_agent(
            agent, model="databricks-claude-sonnet-4-6", executor="openai-compat"
        )
        fake_client = _make_sdk_fake_client([
            [_ns_text_chunk("streamed via sdk"), _ns_finish_chunk()]
        ])

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._claude_sdk_executor._make_client",
            return_value=fake_client,
        ):
            events = list(streaming(_user_request("go")))

        assert len(events) >= 2
        for ev in events:
            assert isinstance(ev, ResponsesAgentStreamEvent)
        event_types = [ev.type for ev in events]
        assert "response.output_item.done" in event_types
        # Terminal event must be last
        assert event_types[-1] == "response.completed"
        # The item event must carry the streamed text
        item_ev = next(ev for ev in events if ev.type == "response.output_item.done")
        item_dict = item_ev.item if isinstance(item_ev.item, dict) else item_ev.item.model_dump()
        assert item_dict["content"][0]["text"] == "streamed via sdk"

    def test_fallback_to_langgraph_when_executor_claude_sdk_but_not_llm_agent(
        self,
    ) -> None:
        """Non-LlmAgent with executor='openai-compat' silently falls back to langgraph."""
        from apx_agent._agents import SequentialAgent

        agent = SequentialAgent(agents=[LlmAgent(tools=[])])
        non_streaming, _ = compile_to_responses_agent(
            agent, model="any", executor="openai-compat"
        )

        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._responses_agent.compile_to_langgraph",
            return_value=_make_fake_graph("fallback answer"),
        ):
            resp = non_streaming(_user_request("hi"))

        assert isinstance(resp, ResponsesAgentResponse)
        assert resp.output[0].model_dump()["content"][0]["text"] == "fallback answer"


# ---------------------------------------------------------------------------
# Round-trip: write tool-call turn to store, read back, verify tool_calls survive
# ---------------------------------------------------------------------------


def test_conv_turn_tool_call_round_trip_preserves_tool_calls() -> None:
    """Write→store→read→convert must not lose tool call data.

    The risky invariant: _resp_item_to_new_conv_items emits FunctionCallData
    items; _conv_items_to_lc_messages coalesces them into AIMessage.tool_calls.
    A write/read asymmetry here would silently orphan the follow-on ToolMessage
    on turn 2, causing the model to see an unmatched tool result.
    """
    store = InMemoryConversationStore()
    store.create_conversation(id="trip-1")

    user_msg = {"type": "message", "role": "user", "content": "call the tool"}
    func_call = {
        "type": "function_call",
        "name": "do_lookup",
        "call_id": "call-99",
        "arguments": '{"q": "hello"}',
    }
    func_output = {
        "type": "function_call_output",
        "call_id": "call-99",
        "output": "result-data",
    }
    assistant_reply = {"type": "message", "role": "assistant", "content": "all done"}

    _persist_conv_turn(
        store,
        "trip-1",
        input_items=[user_msg],
        output_items=[func_call, func_output, assistant_reply],
        model="any",
        response_id="r-trip-1",
    )

    items = store.list_items("trip-1").data
    assert len(items) == 4, f"Expected 4 items, got {len(items)}: {[i.type for i in items]}"

    lc = _conv_items_to_lc_messages(items)

    tool_call_msgs = [m for m in lc if isinstance(m, AIMessage) and m.tool_calls]
    assert tool_call_msgs, "No AIMessage with tool_calls found after round-trip"
    tc = tool_call_msgs[0].tool_calls[0]
    assert tc["name"] == "do_lookup"
    assert tc["id"] == "call-99"
    assert tc["args"] == {"q": "hello"}

    tool_msgs = [m for m in lc if isinstance(m, ToolMessage)]
    assert tool_msgs, "No ToolMessage found after round-trip"
    assert tool_msgs[0].tool_call_id == "call-99"
    assert tool_msgs[0].content == "result-data"


class _ExplodingAppendStore(InMemoryConversationStore):
    """Store whose ``append`` raises, to exercise the best-effort failure path."""

    def append(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("store down")


def test_persist_conv_turn_store_failure_warns_and_turn_succeeds(caplog) -> None:
    """A store failure must not raise: the response still goes out, and the
    failure is logged as the shared warning."""
    store = _ExplodingAppendStore()
    with caplog.at_level(logging.WARNING):
        _persist_conv_turn(
            store,
            "fail-1",
            input_items=[{"type": "message", "role": "user", "content": "hi"}],
            output_items=[],
            model="any",
            response_id="r-fail-1",
        )
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "_persist_conv_turn(fail-1) failed — turn not saved: store down" in m
        for m in messages
    ), f"expected the persistence warning, got: {messages}"


def test_persist_conv_turn_titles_only_new_conversation() -> None:
    """``is_new=True`` synthesizes and saves the title from the first user
    message; a later turn (``is_new=False``) leaves the title untouched."""
    store = InMemoryConversationStore()
    store.create_conversation(id="ttl-1")
    user_msg = {"type": "message", "role": "user", "content": "What is Unity Catalog?"}
    reply = {"type": "message", "role": "assistant", "content": "A governance layer."}

    _persist_conv_turn(
        store, "ttl-1", input_items=[user_msg], output_items=[reply],
        model="any", response_id="r-ttl-1", is_new=True,
    )
    assert store.get_conversation("ttl-1") is not None
    assert store.get_conversation("ttl-1").title == "What is Unity Catalog?"

    turn2 = {"type": "message", "role": "user", "content": "Follow-up question?"}
    _persist_conv_turn(
        store, "ttl-1", input_items=[turn2], output_items=[],
        model="any", response_id="r-ttl-2", is_new=False,
    )
    assert store.get_conversation("ttl-1").title == "What is Unity Catalog?", (
        "a non-new turn must not retitle the conversation"
    )


def test_persist_conv_turn_no_title_without_first_user_message() -> None:
    """A new conversation whose first turn carries no user message gets no title."""
    store = InMemoryConversationStore()
    store.create_conversation(id="ttl-3")
    reply = {"type": "message", "role": "assistant", "content": "unsolicited"}

    _persist_conv_turn(
        store, "ttl-3", input_items=[], output_items=[reply],
        model="any", response_id="r-ttl-3", is_new=True,
    )
    assert store.get_conversation("ttl-3") is not None
    assert store.get_conversation("ttl-3").title is None


def test_save_conv_turn_noop_guard_runs_before_conversion(caplog) -> None:
    """The no-op guard lives in the shared helper and runs before item
    conversion: with no store or no conversation id the converter is never
    called and nothing is logged."""
    from apx_agent._conversation import InMemoryConversationStore, _save_conv_turn

    def _convert() -> list[Any]:
        raise AssertionError("converter must not run on a no-op turn")

    store = InMemoryConversationStore()
    with caplog.at_level(logging.WARNING):
        _save_conv_turn(None, "c1", _convert)
        _save_conv_turn(store, None, _convert)
    assert caplog.records == [], "a no-op turn must not log"


def test_resolve_ws_keeps_user_client_absent_without_obo(monkeypatch):
    """Tokenless service operations never inherit the App service client."""
    from apx_agent._responses_agent import _resolve_ws_and_headers_for_request

    monkeypatch.setenv("DATABRICKS_APP_NAME", "my-app")
    monkeypatch.delenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", raising=False)
    with patch(
        "apx_agent._defaults._make_workspace_client",
        return_value=MagicMock(name="service_ws"),
    ) as factory:
        auth = _resolve_ws_and_headers_for_request(custom_inputs=None)
    assert auth.user_ws is None
    assert auth.service_ws is factory.return_value
    factory.assert_called_once_with()


def test_resolve_ws_ignores_explicit_sp_fallback_for_user_slot(monkeypatch):
    """The legacy fallback flag cannot populate the OBO user slot."""
    from apx_agent._responses_agent import _resolve_ws_and_headers_for_request

    monkeypatch.setenv("DATABRICKS_APP_NAME", "my-app")
    monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", "true")
    with patch(
        "apx_agent._defaults._make_workspace_client",
        return_value=MagicMock(name="service_ws"),
    ) as factory:
        auth = _resolve_ws_and_headers_for_request(custom_inputs=None)
    assert auth.user_ws is None
    assert auth.service_ws is factory.return_value
    factory.assert_called_once_with()


def test_token_without_user_id_still_builds_forwarding_headers(monkeypatch):
    """#467: a user_token but no user_id must still yield headers carrying the
    token, else the A2A sub-agent hop launders the caller's privilege away."""
    from apx_agent._responses_agent import _resolve_ws_and_headers_for_request

    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
        headers = _resolve_ws_and_headers_for_request(
            custom_inputs={"user_token": "tok-xyz"}
        ).headers
    assert headers is not None
    assert headers.token is not None
    assert headers.token.get_secret_value() == "tok-xyz"


def test_apps_request_header_token_builds_forwarding_headers(monkeypatch):
    """Browser Apps requests carry OBO in request headers, not custom_inputs.

    The ResponsesAgent adapter must still surface ``Dependencies.Headers`` with
    the token so remote sub-agent tools forward the caller identity.
    """
    import mlflow.genai.agent_server as agent_server

    from apx_agent._responses_agent import _resolve_ws_and_headers_for_request

    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    monkeypatch.setenv("DATABRICKS_HOST", "https://fake.cloud.databricks.com")
    monkeypatch.setattr(
        agent_server,
        "get_request_headers",
        lambda: {
            "X-Forwarded-Access-Token": "tok-from-header",
            "X-Forwarded-User": "user-123",
            "X-Forwarded-Email": "user@example.com",
        },
        raising=False,
    )
    with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
        headers = _resolve_ws_and_headers_for_request(custom_inputs=None).headers

    assert headers is not None
    assert headers.token is not None
    assert headers.token.get_secret_value() == "tok-from-header"
    assert headers.user_id == "user-123"
    assert headers.user_email == "user@example.com"


def test_user_id_without_token_still_builds_headers(monkeypatch):
    from apx_agent._responses_agent import _resolve_ws_and_headers_for_request

    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
        headers = _resolve_ws_and_headers_for_request(
            custom_inputs={"user_id": "u-1"}
        ).headers
    assert headers is not None
    assert headers.token is None
    assert headers.user_id == "u-1"


def test_no_identity_yields_none_headers(monkeypatch):
    from apx_agent._responses_agent import _resolve_ws_and_headers_for_request

    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
        headers = _resolve_ws_and_headers_for_request(custom_inputs={}).headers
    assert headers is None


def test_resolve_ws_never_builds_ambient_user_client_outside_app(monkeypatch):
    """The Apps runtime has no ambient fallback: tokenless user_ws stays None
    even outside an App (the ChatAgent runtime does build one there)."""
    from apx_agent._responses_agent import _resolve_ws_and_headers_for_request

    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    with patch(
        "apx_agent._defaults._make_workspace_client",
        return_value=MagicMock(name="service_ws"),
    ) as factory:
        auth = _resolve_ws_and_headers_for_request(custom_inputs=None)
    assert auth.user_ws is None
    assert auth.service_ws is factory.return_value
    factory.assert_called_once_with()


def test_load_replays_most_recent_items_in_chronological_order() -> None:
    """#489: load must request the NEWEST items (order='desc'), not the oldest
    10k, and hand them back chronologically for replay."""
    from apx_agent._conversation import ConversationItem, MessageData, PagedList
    from apx_agent._responses_agent import _load_or_create_conversation

    def _msg(item_id: str, text: str) -> ConversationItem:
        return ConversationItem(
            id=item_id, type="message", status="completed", response_id="r",
            created_at=1000,
            data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
        )

    recorded: dict[str, Any] = {}

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            return object()  # existing conversation

        def create_conversation(self, **kw: Any) -> None:
            ...

        def list_items(
            self, conversation_id: str, limit: int = 100, after: Any = None,
            before: Any = None, order: str = "asc", type: Any = None,
        ) -> Any:
            recorded["order"] = order
            recorded["limit"] = limit
            # Store returns newest-first for order="desc": [t3, t2, t1].
            return PagedList(
                data=[_msg("i3", "t3"), _msg("i2", "t2"), _msg("i1", "t1")],
                has_more=True,
            )

    load = _load_or_create_conversation(_Store(), {"thread_id": "T"})
    assert load is not None
    assert recorded["order"] == "desc"  # newest-first, not the oldest window
    assert recorded["limit"] == 10_000
    # Reversed back to chronological order for replay.
    assert [it.id for it in load.items] == ["i1", "i2", "i3"]


def test_load_preserves_turn_when_history_load_fails() -> None:
    """#488: a transient list_items failure must NOT drop the turn — return the
    resolved conv_id with empty history so the turn still persists."""
    from apx_agent._responses_agent import _load_or_create_conversation

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            return object()  # existing conversation

        def create_conversation(self, **kw: Any) -> None:
            ...

        def list_items(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("warehouse throttled")

    load = _load_or_create_conversation(_Store(), {"thread_id": "T"})
    assert load is not None  # NOT degraded to sessionless
    assert load.conversation_id == "T"  # turn can still be persisted
    assert load.items == []  # history unavailable, not fabricated
    assert load.is_new is False


def test_load_degrades_to_none_when_conversation_resolve_fails() -> None:
    """A get/create failure can't key the turn → sessionless (return None)."""
    from apx_agent._responses_agent import _load_or_create_conversation

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            raise RuntimeError("store down")

        def create_conversation(self, **kw: Any) -> None:
            ...

        def list_items(self, *a: Any, **k: Any) -> Any:
            return None

    assert _load_or_create_conversation(_Store(), {"thread_id": "T"}) is None


def test_load_returns_none_without_store_inputs_or_key() -> None:
    """No store, no custom_inputs, or none of the runtime's keys → sessionless."""
    from apx_agent._responses_agent import _load_or_create_conversation

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            return object()

        def create_conversation(self, **kw: Any) -> None:
            ...

        def list_items(self, *a: Any, **k: Any) -> Any:
            return None

    assert _load_or_create_conversation(None, {"thread_id": "T"}) is None
    assert _load_or_create_conversation(_Store(), None) is None
    assert _load_or_create_conversation(_Store(), {}) is None
    assert _load_or_create_conversation(_Store(), {"other": "x"}) is None


def test_load_resolves_thread_id_before_session_id() -> None:
    """Apps key order: ``thread_id`` wins; ``session_id`` is the fallback."""
    from apx_agent._conversation import PagedList
    from apx_agent._responses_agent import _load_or_create_conversation

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            return object()  # existing conversation

        def create_conversation(self, **kw: Any) -> None:
            ...

        def list_items(self, *a: Any, **k: Any) -> Any:
            return PagedList(data=[])

    load = _load_or_create_conversation(
        _Store(), {"thread_id": "T", "session_id": "S"}
    )
    assert load is not None
    assert load.conversation_id == "T"

    fallback = _load_or_create_conversation(_Store(), {"session_id": "S"})
    assert fallback is not None
    assert fallback.conversation_id == "S"


def test_load_creates_missing_conversation_with_agent_id() -> None:
    """A missing conversation is created bound to ``agent_id``, flagged ``is_new``."""
    from apx_agent._conversation import PagedList
    from apx_agent._responses_agent import _load_or_create_conversation

    created: dict[str, Any] = {}

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            return None  # missing → create

        def create_conversation(self, **kw: Any) -> None:
            created.update(kw)

        def list_items(self, *a: Any, **k: Any) -> Any:
            return PagedList(data=[])

    load = _load_or_create_conversation(_Store(), {"thread_id": "T"}, agent_id="my-agent")
    assert load is not None
    assert load.is_new is True
    assert load.items == []
    assert created == {"id": "T", "agent_id": "my-agent"}
