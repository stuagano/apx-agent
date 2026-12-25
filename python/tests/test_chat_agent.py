"""Tests for _chat_agent.py — MLflow ChatAgent wrapping.

Verifies that:

  1. ``chat_agent_for`` returns an mlflow.pyfunc.ChatAgent subclass.
  2. ``predict`` accepts ChatAgentMessage list, routes through the compile path,
     and returns a ChatAgentResponse with only NEW messages (input is not echoed).
  3. ``predict_stream`` yields ChatAgentChunk per langchain message produced.
  4. **User-scope auth is preserved**: when ``custom_inputs["user_token"]`` is
     present, the compiled graph's tools see the OBO WorkspaceClient — not the
     default SP client. This is the load-bearing assertion.
  5. Without ``user_token``, falls back to the default auth chain (SP via
     oauth-m2m env vars, or CLI in local dev).

Skips if optional extras (``langgraph``, ``eval``) are not installed.
"""

from __future__ import annotations

import textwrap
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")
pytest.importorskip("mlflow")


from langchain_core.messages import AIMessage  # noqa: E402
from mlflow.pyfunc import ChatAgent  # noqa: E402
from mlflow.types.agent import (  # noqa: E402
    ChatAgentMessage,
    ChatAgentResponse,
    ChatAgentChunk,
)

from apx_agent import Agent, AgentConfig, AgentContext, LlmAgent, chat_agent_for, genie_tool  # noqa: E402
from apx_agent._audit import AuditAttrs  # noqa: E402
from apx_agent._conversation import InMemoryConversationStore  # noqa: E402
from apx_agent._resources import collect_resource_specs  # noqa: E402
from apx_agent._wiring import finalize_agent  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _trivial_tool(query: str) -> str:
    """A tool with no dependencies (compile-friendly without mocks)."""
    return f"got: {query}"


def _make_fake_graph(final_text: str = "done") -> MagicMock:
    """A fake compiled graph whose invoke() appends an AIMessage to messages."""
    graph = MagicMock(name="fake_compiled_graph")

    def _invoke(state: dict[str, Any]) -> dict[str, Any]:
        return {"messages": [*state["messages"], AIMessage(content=final_text)]}

    def _stream(state: dict[str, Any], stream_mode: Any = "updates", subgraphs: bool = False):
        # Emit one "node update" with one new AI message. With subgraphs=True
        # (#1450) and multi-mode streaming (#1468) the real graph yields
        # (namespace, mode, chunk) — mirror that here.
        yield ((), "updates", {"reporter": {"messages": [AIMessage(content=final_text)]}})

    graph.invoke.side_effect = _invoke
    graph.stream.side_effect = _stream
    return graph


@dataclass(frozen=True)
class _RecordedTurn:
    """What one fake-graph turn recorded: the compile mock and the message
    lists the graph was fed."""

    compile: MagicMock
    graph_inputs: list[list[Any]]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestChatAgentFactory:
    def test_returns_mlflow_chat_agent_subclass(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        wrapped = chat_agent_for(agent, model="databricks-claude-sonnet-4-6")
        assert isinstance(wrapped, ChatAgent)


class TestPredict:
    def test_returns_chat_agent_response_with_only_new_messages(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        wrapped = chat_agent_for(agent, model="any-endpoint")

        fake_graph = _make_fake_graph(final_text="final answer")
        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            return_value=fake_graph,
        ):
            resp = wrapped.predict(
                messages=[ChatAgentMessage(role="user", content="hi", id="u1")]
            )

        assert isinstance(resp, ChatAgentResponse)
        # Input ("hi") must NOT be echoed; only the new assistant message.
        assert len(resp.messages) == 1
        assert resp.messages[0].role == "assistant"
        assert resp.messages[0].content == "final answer"


class TestPredictStream:
    def test_yields_chunks_per_message(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        wrapped = chat_agent_for(agent, model="any")

        fake_graph = _make_fake_graph(final_text="streamed!")
        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            return_value=fake_graph,
        ):
            chunks = list(
                wrapped.predict_stream(
                    messages=[ChatAgentMessage(role="user", content="go", id="u1")]
                )
            )

        assert len(chunks) == 1
        assert isinstance(chunks[0], ChatAgentChunk)
        assert chunks[0].delta.content == "streamed!"
        assert chunks[0].delta.role == "assistant"

    def test_threads_distinct_user_and_service_clients(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        wrapped = chat_agent_for(agent, model="any")
        user_ws = MagicMock(name="user_ws")
        service_ws = MagicMock(name="service_ws")

        with patch(
            "apx_agent._chat_agent._resolve_ws_and_headers",
            return_value=SimpleNamespace(
                user_ws=user_ws, service_ws=service_ws, headers=None
            ),
        ), patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            return_value=_make_fake_graph("streamed!"),
        ) as mock_compile:
            list(
                wrapped.predict_stream(
                    messages=[ChatAgentMessage(role="user", content="go", id="u1")]
                )
            )

        assert mock_compile.call_args.kwargs["ws"] is user_ws
        assert mock_compile.call_args.kwargs["service_ws"] is service_ws


class TestSharedTurnSetup:
    """#1742: predict and predict_stream share one per-turn setup
    (``_prepare_turn`` + ``_turn_graph``). These pins keep the two entry
    points from drifting on scoping, history replay, auth threading, the
    budget pre-check, steering cleanup and the trace span structure."""

    @staticmethod
    def _recording_graph() -> _RecordedTurn:
        """A fake compiled graph that records the messages each run receives."""
        from types import SimpleNamespace

        graph = MagicMock(name="fake_compiled_graph")
        graph_inputs: list[list[Any]] = []
        # lg_config is set (checkpointer thread) → get_state is read for the
        # approval check and predict's pre_count; answer with real values so
        # the MagicMock's truthy .interrupts can't fake a paused turn.
        graph.get_state.return_value = SimpleNamespace(
            values={"messages": []}, interrupts=[]
        )

        def _invoke(state: dict[str, Any], config: Any = None) -> dict[str, Any]:
            graph_inputs.append(list(state["messages"]))
            return {"messages": [*state["messages"], AIMessage(content="ok")]}

        def _stream(state: dict[str, Any], stream_mode: Any = "updates",
                    subgraphs: bool = False, config: Any = None):
            graph_inputs.append(list(state["messages"]))
            yield ((), "updates", {"reporter": {"messages": [AIMessage(content="ok")]}})

        graph.invoke.side_effect = _invoke
        graph.stream.side_effect = _stream
        return _RecordedTurn(compile=graph, graph_inputs=graph_inputs)

    def _run_turn(
        self,
        stream: bool,
        *,
        store: Any = None,
        checkpointer: Any = None,
        custom_inputs: dict[str, Any] | None = None,
        compile_side_effect: Any = None,
    ) -> _RecordedTurn:
        """Run one turn through predict or predict_stream with a fake graph.

        Returns the ``compile_to_langgraph`` mock (for kwargs assertions) and
        the message lists the graph was fed (for history-replay assertions).
        """
        agent = LlmAgent(tools=[_trivial_tool])
        wrapped = chat_agent_for(
            agent, model="any-endpoint",
            conversation_store=store, checkpointer=checkpointer,
        )
        recorded = self._recording_graph()
        graph = recorded.compile
        graph_inputs = recorded.graph_inputs
        compile_kwargs: dict[str, Any] = {"return_value": graph}
        if compile_side_effect is not None:
            compile_kwargs = {"side_effect": compile_side_effect}
        with patch(
            "apx_agent._defaults._make_workspace_client",
            return_value=MagicMock(name="sp_ws"),
        ), patch(
            "apx_agent._chat_agent.compile_to_langgraph", **compile_kwargs
        ) as mock_compile:
            if stream:
                list(wrapped.predict_stream(
                    messages=[ChatAgentMessage(role="user", content="go", id="u1")],
                    custom_inputs=custom_inputs,
                ))
            else:
                wrapped.predict(
                    messages=[ChatAgentMessage(role="user", content="go", id="u1")],
                    custom_inputs=custom_inputs,
                )
        return _RecordedTurn(compile=mock_compile, graph_inputs=graph_inputs)

    def test_compile_receives_identical_arguments_on_both_paths(self) -> None:
        """One turn setup → both entry points compile with the same arguments."""
        kw_predict = self._run_turn(stream=False).compile.call_args.kwargs
        kw_stream = self._run_turn(stream=True).compile.call_args.kwargs
        assert set(kw_predict) == set(kw_stream)
        assert {"ws", "service_ws", "model", "headers", "steering"} <= set(kw_predict)
        for key in ("model", "headers", "steering", "request_context",
                    "checkpointer", "tenant"):
            assert kw_predict.get(key) == kw_stream.get(key), key
        assert kw_predict["model"] == "any-endpoint"
        # Sessionless turn (no store, no session_id): no steering drain.
        assert kw_predict["steering"] is None and kw_stream["steering"] is None

    def test_capture_processor_installed_on_both_paths(self) -> None:
        """The capture-processor install is part of the shared setup, both paths."""
        with patch("apx_agent._trace_store.ensure_capture_processor") as ensure:
            self._run_turn(stream=False)
            self._run_turn(stream=True)
        assert ensure.call_count == 2

    def test_steering_registered_and_cleaned_on_both_paths(self) -> None:
        """A sessioned turn registers steering and always ends the same turn."""
        store = InMemoryConversationStore()
        begin_calls: list[tuple[Any, Any]] = []
        end_calls: list[Any] = []

        def _begin(conv_id: Any, custom: Any, tenant: Any) -> Any:
            begin_calls.append((conv_id, tenant))
            return "drain"

        with patch(
            "apx_agent._chat_agent._begin_steering", side_effect=_begin
        ), patch(
            "apx_agent._chat_agent._end_steering", side_effect=end_calls.append
        ):
            self._run_turn(
                stream=False, store=store, custom_inputs={"session_id": "s1"})
            self._run_turn(
                stream=True, store=store, custom_inputs={"session_id": "s2"})

        assert [conv for conv, _tenant in begin_calls] == end_calls
        assert all(conv is not None for conv, _tenant in begin_calls)
        assert all(tenant is None for _conv, tenant in begin_calls)

    def test_steering_cleaned_up_when_compile_fails_on_both_paths(self) -> None:
        """A compile failure must not leak the steering registration (#1404)."""
        for stream in (False, True):
            ended: list[Any] = []
            with patch(
                "apx_agent._chat_agent._end_steering", side_effect=ended.append
            ), patch(
                "apx_agent._chat_agent.compile_to_langgraph",
                side_effect=RuntimeError("compile boom"),
            ):
                with pytest.raises(RuntimeError, match="compile boom"):
                    self._run_turn(
                        stream=stream, store=InMemoryConversationStore(),
                        custom_inputs={"session_id": "s"},
                        compile_side_effect=RuntimeError("compile boom"),
                    )
            assert len(ended) == 1

    def test_agent_span_names_and_compile_chain_span(self) -> None:
        """Span structure is unchanged: per-method AGENT span name with its
        MODEL_STREAMING attribute, and the compile CHAIN span in predict only."""
        import apx_agent._chat_agent as ca

        for stream, op, streaming in (
            (False, "predict", False), (True, "predict_stream", True),
        ):
            recorded: list[tuple[str, Any, Any]] = []
            real_safe_span = ca.safe_span

            def _spy(name: str, **kwargs: Any) -> Any:
                recorded.append((name, kwargs.get("span_type"), kwargs.get("attributes")))
                return real_safe_span(name, **kwargs)

            with patch.object(ca, "safe_span", _spy):
                self._run_turn(stream=stream)

            agent_spans = [
                (name, attrs) for name, span_type, attrs in recorded
                if span_type == "AGENT" and attrs
            ]
            assert len(agent_spans) == 1
            span_name, attrs = agent_spans[0]
            assert span_name == f"ApxChatAgent.{op}"
            assert attrs.get(AuditAttrs.OPERATION) == op
            assert attrs.get(AuditAttrs.MODEL_STREAMING) is streaming
            chain_names = [name for name, span_type, _attrs in recorded
                           if span_type == "CHAIN"]
            if stream:
                assert "compile_to_langgraph" not in chain_names
            else:
                assert "compile_to_langgraph" in chain_names

    def test_history_replay_identical_on_both_paths(self) -> None:
        """Without a checkpointer, turn 2 replays the stored transcript plus the
        new turn — on BOTH entry points."""
        for stream in (False, True):
            store = InMemoryConversationStore()
            inputs = self._run_turn(
                stream=stream, store=store, custom_inputs={"session_id": "s"}).graph_inputs
            assert len(inputs[0]) == 1  # first turn: only the new user message
            inputs = self._run_turn(
                stream=stream, store=store, custom_inputs={"session_id": "s"}).graph_inputs
            assert len(inputs[-1]) == 3  # user + assistant from turn 1 + new user

    def test_checkpointer_thread_sends_only_new_turn_on_both_paths(self) -> None:
        """With a checkpointer thread, the transcript is NOT replayed — only the
        new turn reaches the graph, on BOTH entry points."""
        from langgraph.checkpoint.memory import InMemorySaver

        for stream in (False, True):
            checkpointer = InMemorySaver()
            for _turn in range(2):
                graph_inputs = self._run_turn(
                    stream=stream, checkpointer=checkpointer,
                    custom_inputs={"session_id": "s"}).graph_inputs
                assert len(graph_inputs[-1]) == 1


class TestUserScopeAuth:
    """The load-bearing test: user_token in custom_inputs MUST flow to compile."""

    def test_user_token_builds_obo_workspace_client(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        wrapped = chat_agent_for(agent, model="any")

        fake_graph = _make_fake_graph()
        captured: dict[str, Any] = {}

        def _spy_compile(agent_arg, *, ws, service_ws, model, headers=None, steering=None):
            captured["ws"] = ws
            captured["service_ws"] = service_ws
            captured["model"] = model
            return fake_graph

        # Patch _make_workspace_client where _chat_agent imports it: inside
        # _resolve_ws_for_request, which uses ``from ._defaults import ...``.
        with patch(
            "apx_agent._defaults._make_workspace_client"
        ) as mock_factory, patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            side_effect=_spy_compile,
        ):
            user_ws = MagicMock(name="user_ws")
            service_ws = MagicMock(name="service_ws")
            mock_factory.side_effect = [user_ws, service_ws]

            wrapped.predict(
                messages=[ChatAgentMessage(role="user", content="hi", id="u1")],
                custom_inputs={
                    "user_token": "tok-abc",
                    "workspace_host": "https://fake.cloud.databricks.com",
                },
            )

        # The factory was called with the OBO token — i.e. the closure-based
        # user-scope auth made it from custom_inputs all the way to the
        # WorkspaceClient construction.
        assert mock_factory.call_args_list == [
            call(token="tok-abc", host="https://fake.cloud.databricks.com"),
            call(),
        ]
        assert captured["ws"] is user_ws
        assert captured["service_ws"] is service_ws
        assert captured["ws"] is not captured["service_ws"]

    def test_no_user_token_falls_back_to_default(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        wrapped = chat_agent_for(agent, model="any")

        fake_graph = _make_fake_graph()

        with patch(
            "apx_agent._defaults._make_workspace_client"
        ) as mock_factory, patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            return_value=fake_graph,
        ):
            user_ws = MagicMock(name="user_ws")
            service_ws = MagicMock(name="service_ws")
            mock_factory.side_effect = [user_ws, service_ws]
            wrapped.predict(
                messages=[ChatAgentMessage(role="user", content="hi", id="u1")],
                custom_inputs=None,
            )

        # Local compatibility keeps the default chain, but the two slots do not alias.
        assert mock_factory.call_args_list == [call(), call()]

    def test_thread_interrupt_threads_distinct_user_and_service_clients(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        checkpointer = MagicMock(name="checkpointer")
        wrapped = chat_agent_for(agent, model="any", checkpointer=checkpointer)
        user_ws = MagicMock(name="user_ws")
        service_ws = MagicMock(name="service_ws")
        graph = MagicMock(name="graph")
        graph.get_state.return_value.interrupts = []

        with patch(
            "apx_agent._chat_agent._resolve_ws_and_headers",
            return_value=SimpleNamespace(
                user_ws=user_ws, service_ws=service_ws, headers=None
            ),
        ), patch(
            "apx_agent._chat_agent.compile_to_langgraph",
            return_value=graph,
        ) as mock_compile:
            assert wrapped.thread_interrupt("thread-1") is None

        assert mock_compile.call_args.kwargs["ws"] is user_ws
        assert mock_compile.call_args.kwargs["service_ws"] is service_ws


# --- _from_langchain_message conversion (model-serving deploy regressions) ---

def test_from_langchain_message_serializes_tool_call_arguments() -> None:
    """AIMessage tool-call args (a dict) must become a JSON *string* for
    ChatAgentMessage. Regression: model-serving deploy failed at log_agent's
    input-example validation with `arguments` as a dict."""
    import json
    from apx_agent._chat_agent import _from_langchain_message

    msg = AIMessage(
        content="",
        tool_calls=[{"id": "call_1", "name": "run_sql",
                     "args": {"query": "SELECT 1"}}],
    )
    dumped = _from_langchain_message(msg, 0).model_dump()
    arguments = dumped["tool_calls"][0]["function"]["arguments"]
    assert isinstance(arguments, str)
    assert json.loads(arguments) == {"query": "SELECT 1"}


def test_from_langchain_message_tool_message_has_name_and_id() -> None:
    """ToolMessage -> ChatAgentMessage must carry both name and tool_call_id;
    ChatAgentMessage rejects tool messages missing either."""
    from langchain_core.messages import ToolMessage
    from apx_agent._chat_agent import _from_langchain_message

    out = _from_langchain_message(
        ToolMessage(content="result", tool_call_id="call_1", name="run_sql"), 1
    )
    assert out.role == "tool"
    assert out.name == "run_sql"
    assert out.tool_call_id == "call_1"


def test_from_langchain_message_tool_message_name_fallback() -> None:
    """A nameless ToolMessage still satisfies ChatAgentMessage via a fallback."""
    from langchain_core.messages import ToolMessage
    from apx_agent._chat_agent import _from_langchain_message

    out = _from_langchain_message(ToolMessage(content="r", tool_call_id="c2"), 2)
    assert out.name  # non-empty fallback
    assert out.tool_call_id == "c2"


def test_chat_msg_to_new_items_keeps_assistant_text_with_tool_calls() -> None:
    """#493: an assistant turn with both prose and tool calls persists the prose
    as a message item too — not just the function_call items."""
    from apx_agent._chat_agent import _chat_msg_to_new_items

    msg = ChatAgentMessage(
        role="assistant",
        content="Let me check the database.",
        tool_calls=[{
            "id": "call_1", "type": "function",
            "function": {"name": "run_sql", "arguments": "{}"},
        }],
        id="a1",
    )
    items = _chat_msg_to_new_items(msg, model="m", response_id="r1")
    types = [it.type for it in items]
    # Prose preserved (message) alongside the call, prose first.
    assert types == ["message", "function_call"]
    msg_item = next(it for it in items if it.type == "message")
    assert msg_item.data.content[0]["text"] == "Let me check the database."


def test_chat_msg_to_new_items_no_empty_message_without_text() -> None:
    """A tool-call turn with no prose stores only the function_call (no empty msg)."""
    from apx_agent._chat_agent import _chat_msg_to_new_items

    msg = ChatAgentMessage(
        role="assistant",
        content="",
        tool_calls=[{
            "id": "c1", "type": "function",
            "function": {"name": "f", "arguments": "{}"},
        }],
        id="a2",
    )
    items = _chat_msg_to_new_items(msg, model="m", response_id="r1")
    assert [it.type for it in items] == ["function_call"]


# --- finalize_agent contributes resources (GOVERNANCE) ---


def test_finalized_agent_contributes_genie_space_resource():
    space_id = "01ef0000000000000000000000000000"
    agent = Agent(tools=[genie_tool(space_id, name="ask_sales")])
    finalize_agent(agent, AgentConfig(name="t"))
    resources = collect_resource_specs(agent, model="m")
    assert ("genie_space", space_id) in {(s.kind, s.identifier) for s in resources}






def test_resolve_ws_keeps_user_client_absent_in_app_without_obo(monkeypatch):
    """The A2A/Chat path does not place App credentials in the user slot."""
    from apx_agent._chat_agent import _resolve_ws_and_headers

    monkeypatch.setenv("DATABRICKS_APP_NAME", "my-app")
    monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", "true")
    with patch(
        "apx_agent._defaults._make_workspace_client",
        return_value=MagicMock(name="service_ws"),
    ) as factory:
        auth = _resolve_ws_and_headers(custom_inputs=None)
    assert auth.user_ws is None
    assert auth.service_ws is factory.return_value
    factory.assert_called_once_with()


def test_resolve_ws_builds_ambient_user_client_outside_app(monkeypatch):
    """Without a token outside an App, the ChatAgent runtime builds an ambient
    user client (local dev); inside an App it must stay None (test above)."""
    from apx_agent._chat_agent import _resolve_ws_and_headers

    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    with patch(
        "apx_agent._defaults._make_workspace_client",
        return_value=MagicMock(name="ws"),
    ) as factory:
        auth = _resolve_ws_and_headers(custom_inputs=None)
    assert auth.user_ws is factory.return_value
    assert auth.service_ws is factory.return_value
    assert factory.call_count == 2
    factory.assert_called_with()


def _resolve_headers(monkeypatch, custom_inputs):
    from apx_agent._chat_agent import _resolve_ws_and_headers

    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
        return _resolve_ws_and_headers(custom_inputs=custom_inputs).headers


def test_token_without_user_id_still_builds_forwarding_headers(monkeypatch) -> None:
    """#467: a user_token but no user_id must still yield headers carrying the
    token, else the A2A sub-agent hop launders the caller's privilege away."""
    headers = _resolve_headers(monkeypatch, {"user_token": "tok-xyz"})
    assert headers is not None
    assert headers.token is not None
    assert headers.token.get_secret_value() == "tok-xyz"


def test_user_id_without_token_still_builds_headers(monkeypatch) -> None:
    headers = _resolve_headers(monkeypatch, {"user_id": "u-1"})
    assert headers is not None
    assert headers.token is None
    assert headers.user_id == "u-1"


def test_no_identity_yields_none_headers(monkeypatch) -> None:
    assert _resolve_headers(monkeypatch, {}) is None


def test_chat_landing_renders_workflow_examples_once_and_escapes_text() -> None:
    from html import escape
    from html.parser import HTMLParser

    from apx_agent._models import AgentCard
    from apx_agent._ui_chat import _render_landing

    question = 'What is the <b>position</b>? <script>alert("x")</script> & peers?'
    config = AgentConfig(
        name="demo-agent",
        examples=[question],
        workflows=[{
            "id": "position",
            "title": "<Pricing review>",
            "question": question,
            "purpose": "Compare <b>peers</b>.",
            "route": ["calibrate"],
        }],
    )
    ctx = AgentContext(
        config=config,
        tools=[],
        card=AgentCard(name=config.name, description="", skills=[]),
        agent=None,  # type: ignore[arg-type]
    )

    html = _render_landing(ctx)

    assert escape(question) in html
    assert "<b>position</b>" not in html
    assert "<script>alert(\"x\")</script>" not in html

    class _WorkflowButtonParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.starter_button_count = 0
            self.starter_data_qs: list[str] = []
            self.workflow_data_qs: list[str] = []
            self.workflow_uses_example: list[bool] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            attributes = dict(attrs)
            class_attr = attributes.get("class")
            if tag != "button" or class_attr is None:
                return
            classes = class_attr.split()
            if "starter-chip" not in classes:
                return
            self.starter_button_count += 1
            data_q = attributes.get("data-q")
            if data_q is None:
                return
            self.starter_data_qs.append(data_q)
            if "workflow-chip" in classes:
                self.workflow_data_qs.append(data_q)
                self.workflow_uses_example.append(
                    attributes.get("onclick") == "useExample(this)"
                )

    parser = _WorkflowButtonParser()
    parser.feed(html)
    assert parser.starter_button_count == 1
    assert parser.starter_data_qs == [question]
    assert parser.workflow_data_qs == [question]
    assert parser.workflow_uses_example == [True]
    assert "&lt;Pricing review&gt;" in html
    assert "Compare &lt;b&gt;peers&lt;/b&gt;." in html


def test_chat_landing_renders_attached_workflow_examples_once_and_escapes_text() -> None:
    from html import escape
    from types import SimpleNamespace

    from apx_agent._models import AgentCard
    from apx_agent._ui_chat import _render_landing

    title = "<Attached pricing review>"
    purpose = 'Compare <b>peers</b> & "positioning".'
    question = 'What is the <b>position</b>? <script>alert("x")</script> & peers?'
    workflow = {
        "id": "attached-position",
        "title": title,
        "question": question,
        "purpose": purpose,
        "route": ["calibrate"],
    }
    config = AgentConfig(name="demo-agent")
    ctx = AgentContext(
        config=config,
        tools=[],
        card=AgentCard(name=config.name, description="", skills=[]),
        agent=SimpleNamespace(__apx_workflows__=[workflow]),
    )

    html = _render_landing(ctx)

    data_q = escape(question, quote=True).replace("?", "&#x3f;")
    assert html.count(escape(title)) == 1
    assert html.count(escape(purpose)) == 1
    assert html.count(escape(question)) == 1
    assert "<b>position</b>" not in html
    assert "<script>alert(\"x\")</script>" not in html
    assert (
        'class="starter-chip workflow-chip" onclick="useExample(this)" '
        f'data-q="{data_q}"'
    ) in html


# ---------------------------------------------------------------------------
# Conversation load-or-create (shared pipeline; session_id-ONLY key order)
# ---------------------------------------------------------------------------


def _chat_loader(store: Any = None, agent_id: str | None = "my-agent") -> Any:
    """A ChatAgent whose conversation loader is callable directly."""
    return chat_agent_for(
        LlmAgent(tools=[_trivial_tool]),
        model="m",
        conversation_store=store,
        agent_id=agent_id,
    )._load_or_create_conversation


def test_chat_load_none_without_store_inputs_or_session_key() -> None:
    """No store, no custom_inputs, or no ``session_id`` → sessionless (None).

    ``thread_id``-only inputs stay sessionless here — Model Serving convention
    reads ``session_id`` ONLY (the deliberate asymmetry with the Apps runtime).
    """

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            return object()

        def create_conversation(self, **kw: Any) -> None:
            ...

        def list_items(self, *a: Any, **k: Any) -> Any:
            return None

    load = _chat_loader()
    assert load is not None
    assert load(None) is None
    assert load({}) is None
    assert load({"other": "x"}) is None
    assert load({"thread_id": "T"}) is None

    no_store = _chat_loader(store=None)
    assert no_store is not None
    assert no_store({"session_id": "s"}) is None


def test_chat_load_creates_missing_conversation_with_agent_id_and_replays() -> None:
    """A missing conversation is created bound to ``agent_id`` (``is_new``), and
    history is requested newest-first (order='desc', limit=10_000) then replayed
    chronologically as ChatAgentMessages."""
    from apx_agent._conversation import ConversationItem, MessageData, PagedList

    recorded: dict[str, Any] = {}
    created: dict[str, Any] = {}

    def _msg(item_id: str, text: str) -> ConversationItem:
        return ConversationItem(
            id=item_id, type="message", status="completed", response_id="r",
            created_at=1000,
            data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
        )

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            return None  # missing → create

        def create_conversation(self, **kw: Any) -> None:
            created.update(kw)

        def list_items(
            self, conversation_id: str, limit: int = 100, after: Any = None,
            before: Any = None, order: str = "asc", type: Any = None,
        ) -> Any:
            recorded["order"] = order
            recorded["limit"] = limit
            # Newest-first page, like the real store for order="desc".
            return PagedList(data=[_msg("i3", "t3"), _msg("i2", "t2")])

    load = _chat_loader(store=_Store())({"session_id": "s-1"})
    assert load is not None
    assert load.conversation_id == "s-1"
    assert load.is_new is True
    assert created == {"id": "s-1", "agent_id": "my-agent"}
    assert recorded == {"order": "desc", "limit": 10_000}
    assert [(m.role, m.content, m.id) for m in load.messages] == [
        ("user", "t2", "i2"), ("user", "t3", "i3"),
    ]


def test_chat_load_keeps_turn_when_history_load_fails() -> None:
    """#488: a list_items failure keeps conv_id + is_new with empty history, so
    the turn still persists instead of being dropped."""

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            return object()  # existing conversation

        def create_conversation(self, **kw: Any) -> None:
            ...

        def list_items(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("warehouse throttled")

    load = _chat_loader(store=_Store())({"session_id": "s-1"})
    assert load is not None  # NOT degraded to sessionless
    assert load.conversation_id == "s-1"
    assert load.messages == []
    assert load.is_new is False


def test_chat_load_degrades_to_none_when_resolve_fails() -> None:
    """A get/create failure can't key the turn → sessionless (return None)."""

    class _Store:
        def get_conversation(self, cid: str) -> Any:
            raise RuntimeError("store down")

        def create_conversation(self, **kw: Any) -> None:
            ...

        def list_items(self, *a: Any, **k: Any) -> Any:
            return None

    load = _chat_loader(store=_Store())
    assert load is not None
    assert load({"session_id": "s-1"}) is None
