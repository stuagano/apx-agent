"""Tests for ``_compile_run.py`` — the runtime that replaces the legacy
``run_via_sdk`` for ``BaseAgent.run()`` / ``BaseAgent.stream()``.

Verifies:

  1. Request resolution keeps the OBO user client separate from the initialized
     app service client.
  2. Missing OBO leaves the user client absent rather than falling back to the
     service identity.
  3. ``run_via_compile`` drives a ``LangGraphExecutor`` against both clients
     and returns the final assistant text (raising on an ExecutorError).
  4. ``stream_via_compile`` yields one chunk per non-tool-call AIMessage from
     the graph's node updates.
  5. The agent classes' public ``.run()`` / ``.stream()`` API still works
     end-to-end after the swap (smoke test through ``LlmAgent.run``).
  6. Both entry points build the executor from the one shared per-request
     setup — resolved model, OBO user client and service client threaded in.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")

from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402

from apx_agent import LlmAgent, Message  # noqa: E402
from apx_agent._compile_run import (  # noqa: E402
    _RequestExecutor,
    _resolve_request_service_ws,
    _resolve_request_user_ws,
    _to_langchain,
    run_via_compile,
    stream_via_compile,
)
from apx_agent._executor import ExecutorConfig, TextChunk, TurnComplete  # noqa: E402
from apx_agent._langgraph_executor import _final_text_from_messages  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers + fixtures
# ---------------------------------------------------------------------------


def _trivial_tool(query: str) -> str:
    """Return the query."""
    return f"got: {query}"


def _fake_request(
    *,
    obo_token: str | None = None,
    sp_ws: Any = None,
    model: str = "databricks-claude-sonnet-4-6",
) -> MagicMock:
    """Build a request stand-in that ``run_via_compile`` can consume."""
    req = MagicMock(name="fake_request")
    req.headers = {}
    if obo_token:
        req.headers["X-Forwarded-Access-Token"] = obo_token
    req.app.state.workspace_client = sp_ws or MagicMock(name="sp_ws")
    req.app.state.agent_context.config.model = model
    return req


# ---------------------------------------------------------------------------
# Request client resolution
# ---------------------------------------------------------------------------


class TestResolveRequestClients:
    def test_no_token_keeps_service_client_out_of_user_slot(self) -> None:
        sp_ws = MagicMock(name="sp_ws")
        req = _fake_request(obo_token=None, sp_ws=sp_ws)

        assert _resolve_request_user_ws(req) is None
        assert _resolve_request_service_ws(req) is sp_ws

    def test_obo_header_wins(self) -> None:
        sp_ws = MagicMock(name="sp_ws")
        req = _fake_request(obo_token="user-tok", sp_ws=sp_ws)
        with patch(
            "apx_agent._defaults._make_workspace_client"
        ) as mock_factory:
            obo_ws = MagicMock(name="obo_ws")
            mock_factory.return_value = obo_ws
            result = _resolve_request_user_ws(req)
            mock_factory.assert_called_once()
            assert result is obo_ws
            assert result is not sp_ws
            assert _resolve_request_service_ws(req) is sp_ws

    def test_service_client_uses_app_state(self) -> None:
        sp_ws = MagicMock(name="sp_ws")
        req = _fake_request(obo_token=None, sp_ws=sp_ws)
        result = _resolve_request_service_ws(req)
        assert result is sp_ws


# ---------------------------------------------------------------------------
# Message conversion
# ---------------------------------------------------------------------------


class TestMessageConversion:
    def test_to_langchain_prepends_system_prompt_when_absent(self) -> None:
        msgs = [Message(role="user", content="hi")]
        out = _to_langchain(msgs, system_prompt="You are helpful.")
        from langchain_core.messages import SystemMessage

        assert isinstance(out[0], SystemMessage)
        assert out[0].content == "You are helpful."

    def test_to_langchain_skips_system_when_already_present(self) -> None:
        msgs = [
            Message(role="system", content="Existing system"),
            Message(role="user", content="hi"),
        ]
        out = _to_langchain(msgs, system_prompt="Would-be-duplicate")
        # Only one system message, and it's the existing one.
        from langchain_core.messages import SystemMessage

        systems = [m for m in out if isinstance(m, SystemMessage)]
        assert len(systems) == 1
        assert systems[0].content == "Existing system"

    def test_final_text_picks_last_assistant_message(self) -> None:
        # run_via_compile no longer has its own _final_text; the surviving
        # extractor is _langgraph_executor._final_text_from_messages (used by
        # the executor's ainvoke fallback).
        msgs = [
            HumanMessage(content="hi"),
            AIMessage(content="thinking", tool_calls=[{"id": "t1", "name": "x", "args": {}}]),
            AIMessage(content="final answer"),
        ]
        assert _final_text_from_messages(msgs) == "final answer"


# ---------------------------------------------------------------------------
# run_via_compile / stream_via_compile
# ---------------------------------------------------------------------------


class TestRunViaCompile:
    @pytest.mark.asyncio
    async def test_compiles_invokes_returns_text(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        req = _fake_request()

        # run_via_compile now drives the LangGraphExecutor, whose production
        # path is astream(stream_mode="updates").  Mock it to yield one final
        # AIMessage node update.
        async def _fake_astream(*args: Any, **kwargs: Any) -> Any:
            # With subgraphs=True (#1450) the executor unpacks (namespace, chunk).
            yield ((), {"agent": {"messages": [AIMessage(content="hello!")]}})

        fake_graph = MagicMock()
        fake_graph.astream = _fake_astream

        with patch(
            "apx_agent._compile.compile_to_langgraph", return_value=fake_graph
        ) as mock_compile:
            text = await run_via_compile(
                agent, [Message(role="user", content="hi")], req
            )

        assert text == "hello!"
        mock_compile.assert_called_once()
        # The model came from request.app.state.agent_context.config.model
        _, kwargs = mock_compile.call_args
        assert kwargs["model"] == "databricks-claude-sonnet-4-6"
        assert kwargs["ws"] is None
        assert kwargs["service_ws"] is req.app.state.workspace_client

    @pytest.mark.asyncio
    async def test_obo_ws_threaded_into_compile(self) -> None:
        """The OBO header builds a user-scoped ws and that ws is what compile
        gets — the whole OBO chain stays intact through this runtime."""
        agent = LlmAgent(tools=[_trivial_tool])
        req = _fake_request(obo_token="user-tok")
        fake_graph = MagicMock()
        fake_graph.ainvoke = AsyncMock(
            return_value={"messages": [AIMessage(content="ok")]}
        )
        obo_ws = MagicMock(name="obo_ws")

        with patch(
            "apx_agent._defaults._make_workspace_client", return_value=obo_ws
        ), patch(
            "apx_agent._compile.compile_to_langgraph", return_value=fake_graph
        ) as mock_compile:
            await run_via_compile(agent, [Message(role="user", content="hi")], req)

        _, kwargs = mock_compile.call_args
        assert kwargs["ws"] is obo_ws
        assert kwargs["service_ws"] is req.app.state.workspace_client

    @pytest.mark.asyncio
    async def test_returns_last_text_via_astream_multinode(self) -> None:
        """Production path: run_via_compile drives the executor's astream loop.
        For a multi-node graph (Sequential/Router/Handoff/…) the returned text
        is the LAST user-visible AIMessage, with tool-call messages skipped."""
        agent = LlmAgent(tools=[_trivial_tool])
        req = _fake_request()

        chunks_to_yield = [
            {"node_a": {"messages": [AIMessage(content="intermediate")]}},
            {"node_b": {"messages": [AIMessage(
                content="thinking",
                tool_calls=[{"id": "t1", "name": "x", "args": {}}],
            )]}},
            {"node_c": {"messages": [AIMessage(content="final answer")]}},
        ]

        async def _fake_astream(*args: Any, **kwargs: Any) -> Any:
            for chunk in chunks_to_yield:
                yield ((), chunk)  # (namespace, chunk) — subgraphs=True (#1450)

        fake_graph = MagicMock()
        fake_graph.astream = _fake_astream

        with patch(
            "apx_agent._compile.compile_to_langgraph", return_value=fake_graph
        ):
            text = await run_via_compile(
                agent, [Message(role="user", content="hi")], req
            )

        assert text == "final answer"

    @pytest.mark.asyncio
    async def test_executor_error_raises_not_silent_empty(self) -> None:
        """A runtime failure surfaces as RuntimeError — the executor swallows
        the native exception into an ExecutorError, and run_via_compile must
        re-raise it rather than return an empty string."""
        agent = LlmAgent(tools=[_trivial_tool])
        req = _fake_request()

        async def _boom(*args: Any, **kwargs: Any) -> Any:
            raise ValueError("kaboom")
            yield  # pragma: no cover — makes this an async generator

        fake_graph = MagicMock()
        fake_graph.astream = _boom

        with patch(
            "apx_agent._compile.compile_to_langgraph", return_value=fake_graph
        ):
            with pytest.raises(RuntimeError, match="kaboom"):
                await run_via_compile(
                    agent, [Message(role="user", content="hi")], req
                )


class TestStreamViaCompile:
    @pytest.mark.asyncio
    async def test_yields_text_chunks_per_ai_message(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        req = _fake_request()

        # H1: stream_via_compile now consumes compiled.astream(...) via
        # ``async for`` — the async graph API — so astream must return an
        # async generator yielding the stream_mode="updates" chunks.
        chunks_to_yield = [
            {"node_a": {"messages": [AIMessage(content="first")]}},
            {"node_b": {"messages": [AIMessage(
                content="thinking",
                tool_calls=[{"id": "t1", "name": "x", "args": {}}],
            )]}},
            {"node_c": {"messages": [AIMessage(content="last")]}},
        ]

        async def _fake_astream(*args: Any, **kwargs: Any) -> Any:
            for chunk in chunks_to_yield:
                yield ((), chunk)  # (namespace, chunk) — subgraphs=True (#1450)

        fake_graph = MagicMock()
        fake_graph.astream = _fake_astream

        with patch(
            "apx_agent._compile.compile_to_langgraph", return_value=fake_graph
        ) as mock_compile:
            chunks = [
                c
                async for c in stream_via_compile(
                    agent, [Message(role="user", content="hi")], req
                )
            ]

        # Tool-call AIMessage is filtered out; only "first" and "last" stream.
        assert chunks == ["first", "last"]
        _, kwargs = mock_compile.call_args
        assert kwargs["ws"] is None
        assert kwargs["service_ws"] is req.app.state.workspace_client


# ---------------------------------------------------------------------------
# Shared per-request executor setup (used by both entry points)
# ---------------------------------------------------------------------------


class TestSharedRequestSetup:
    @pytest.mark.asyncio
    async def test_run_builds_executor_with_resolved_model_and_clients(self) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        obo_ws = MagicMock(name="obo_ws")
        sp_ws = MagicMock(name="sp_ws")
        req = _fake_request(obo_token="user-tok", sp_ws=sp_ws, model="endpoint-x")
        messages = [Message(role="user", content="hi")]
        run_turn_calls: list[dict[str, Any]] = []

        def _run_turn(**kwargs: Any) -> Any:
            run_turn_calls.append(kwargs)

            async def _gen() -> Any:
                yield TurnComplete(response="final text")

            return _gen()

        fake_executor = MagicMock(name="executor")
        fake_executor.run_turn = _run_turn
        constructed: list[dict[str, Any]] = []

        def _executor_cls(agent_arg: Any, **kwargs: Any) -> Any:
            constructed.append({"agent": agent_arg, **kwargs})
            return fake_executor

        with patch(
            "apx_agent._defaults._make_workspace_client", return_value=obo_ws
        ), patch(
            "apx_agent._langgraph_executor.LangGraphExecutor",
            side_effect=_executor_cls,
        ):
            text = await run_via_compile(
                agent, messages, req, instructions="be brief"
            )

        assert text == "final text"
        assert constructed == [
            {
                "agent": agent,
                "user_ws": obo_ws,
                "service_ws": sp_ws,
                "model": "endpoint-x",
                "request": req,
            }
        ]
        assert run_turn_calls == [
            {
                "messages": messages,
                "tools": [],
                "system_prompt": "be brief",
                "config": ExecutorConfig(model="endpoint-x"),
            }
        ]

    @pytest.mark.asyncio
    async def test_stream_builds_executor_with_resolved_model_and_clients(
        self,
    ) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        obo_ws = MagicMock(name="obo_ws")
        sp_ws = MagicMock(name="sp_ws")
        req = _fake_request(obo_token="user-tok", sp_ws=sp_ws, model="endpoint-x")
        messages = [Message(role="user", content="hi")]
        run_turn_calls: list[dict[str, Any]] = []

        def _run_turn(**kwargs: Any) -> Any:
            run_turn_calls.append(kwargs)

            async def _gen() -> Any:
                yield TextChunk(text="chunk one")
                yield TextChunk(text="chunk two")

            return _gen()

        fake_executor = MagicMock(name="executor")
        fake_executor.run_turn = _run_turn
        constructed: list[dict[str, Any]] = []

        def _executor_cls(agent_arg: Any, **kwargs: Any) -> Any:
            constructed.append({"agent": agent_arg, **kwargs})
            return fake_executor

        with patch(
            "apx_agent._defaults._make_workspace_client", return_value=obo_ws
        ), patch(
            "apx_agent._langgraph_executor.LangGraphExecutor",
            side_effect=_executor_cls,
        ):
            chunks = [
                c
                async for c in stream_via_compile(agent, messages, req)
            ]

        assert chunks == ["chunk one", "chunk two"]
        assert constructed == [
            {
                "agent": agent,
                "user_ws": obo_ws,
                "service_ws": sp_ws,
                "model": "endpoint-x",
                "request": req,
            }
        ]
        assert run_turn_calls == [
            {
                "messages": messages,
                "tools": [],
                "system_prompt": "",
                "config": ExecutorConfig(model="endpoint-x"),
            }
        ]

    @pytest.mark.asyncio
    async def test_both_entry_points_build_their_executor_from_one_helper(
        self,
    ) -> None:
        agent = LlmAgent(tools=[_trivial_tool])
        req = _fake_request()

        async def _fake_run_turn(*args: Any, **kwargs: Any) -> Any:
            yield TextChunk(text="streamed")
            yield TurnComplete(response="final")

        fake_executor = MagicMock(name="executor")
        fake_executor.run_turn = _fake_run_turn

        with patch(
            "apx_agent._compile_run._request_executor",
            return_value=_RequestExecutor(executor=fake_executor, model="endpoint-x"),
        ) as mock_setup:
            text = await run_via_compile(
                agent, [Message(role="user", content="hi")], req
            )
            chunks = [
                c
                async for c in stream_via_compile(
                    agent, [Message(role="user", content="hi")], req
                )
            ]

        assert mock_setup.call_count == 2
        assert text == "final"
        assert chunks == ["streamed"]


# ---------------------------------------------------------------------------
# End-to-end: agent class .run() now flows through compile
# ---------------------------------------------------------------------------


class TestAgentRunIntegratesCompile:
    @pytest.mark.asyncio
    async def test_llm_agent_run_uses_compile_runtime(self) -> None:
        """``LlmAgent.run`` no longer reaches ``run_via_sdk`` — it goes
        through ``run_via_compile`` and out to the compile path."""
        agent = LlmAgent(tools=[_trivial_tool])
        req = _fake_request()

        async def _fake_astream(*args: Any, **kwargs: Any) -> Any:
            # With subgraphs=True (#1450) the executor unpacks (namespace, chunk).
            yield ((), {"agent": {"messages": [AIMessage(content="answer")]}})

        fake_graph = MagicMock()
        fake_graph.astream = _fake_astream

        with patch(
            "apx_agent._compile.compile_to_langgraph", return_value=fake_graph
        ) as mock_compile:
            result = await agent.run([Message(role="user", content="hi")], req)

        assert result == "answer"
        mock_compile.assert_called_once()  # the compile path was exercised
