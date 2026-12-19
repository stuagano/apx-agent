"""#1450: streaming a composite agent (``HandoffAgent``) delivers member tokens
and tool events while the member is still running — not buffered until the
member finishes — on all four streaming paths (``run_graph_turn``, Responses,
ChatAgent, ``LangGraphExecutor``).

Every path streams with ``subgraphs=True`` now, so these tests drive REAL
compiled graphs (a scripted fake chat model, never a mock graph) and assert:

- member messages arrive live (a gate inside the running member proves the
  consumer saw them mid-member),
- control-flow messages (``transfer_to_*`` calls, ``HANDOFF:`` sentinels)
  never surface as client-visible text,
- the outer graph's per-member completion replay is not double-emitted,
- a single non-composite ``LlmAgent`` streams exactly what it streamed before.
"""

from __future__ import annotations

import itertools
import json
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")
pytest.importorskip("mlflow")

from langchain_core.language_models.fake_chat_models import (  # noqa: E402
    GenericFakeChatModel,
)
from langchain_core.messages import (  # noqa: E402
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGenerationChunk  # noqa: E402
from mlflow.types.agent import ChatAgentMessage  # noqa: E402
from mlflow.types.responses import ResponsesAgentRequest  # noqa: E402

from apx_agent import HandoffAgent, LlmAgent, LoopAgent, chat_agent_for, compile_to_langgraph  # noqa: E402
from apx_agent import _compile  # noqa: E402
from apx_agent._graph_turn import run_graph_turn  # noqa: E402
from apx_agent._langgraph_executor import LangGraphExecutor  # noqa: E402
from apx_agent._models import Message  # noqa: E402
from apx_agent._executor import TextChunk, TurnComplete  # noqa: E402
from apx_agent._responses_agent import compile_to_responses_agent  # noqa: E402
from apx_agent._stream import (  # noqa: E402
    handoff_target,
    is_completion_echo,
    is_control_flow_message,
)


def lookup(query: str) -> str:
    """Look something up."""
    return f"result:{query}"


def _tc(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


# member a: real tool call, then a transfer — return_direct ends a's turn
# right there (#1449), so there is no closing text to script. member b answers
# exactly once: #1453's next_hop routing consumes the transfer, so the old
# re-run (the routing check re-reading a's transfer call until max_handoffs)
# is gone.
HANDOFF_SCRIPT = [
    AIMessage(content="", id="a1", tool_calls=[_tc("lookup", {"query": "x"}, "c1")]),
    AIMessage(content="", id="a2", tool_calls=[_tc("transfer_to_b", {"context": "go"}, "c2")]),
    AIMessage(content="b answer", id="b1"),
]

LLM_SCRIPT = [
    AIMessage(content="", id="a1", tool_calls=[_tc("lookup", {"query": "x"}, "c1")]),
    AIMessage(content="done", id="a2"),
]

# a hands to b, b hands to c, c answers: two hops for the index/path assertions.
CHAIN_SCRIPT = [
    AIMessage(content="", id="a1", tool_calls=[_tc("transfer_to_b", {"context": "go"}, "c1")]),
    AIMessage(content="", id="b1", tool_calls=[_tc("transfer_to_c", {}, "c2")]),
    AIMessage(content="c answer", id="c1"),
]

LOOP_FINISH_SCRIPT = [
    AIMessage(content="", id="l1", tool_calls=[_tc("finish_loop", {}, "c1")]),
    AIMessage(content="loop done", id="l2"),
]


class _ScriptedFake(GenericFakeChatModel):
    """Serves scripted messages, preserving tool calls through streaming."""

    on_call: Any = None

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _stream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kw: Any):  # type: ignore[override]
        if self.on_call is not None:
            self.on_call()
        msg = next(self.messages)  # type: ignore[arg-type]
        tcc = [
            {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
            for i, tc in enumerate(msg.tool_calls or [])
        ]
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=msg.content, id=msg.id, tool_call_chunks=tcc)
        )


def _install_model(monkeypatch: pytest.MonkeyPatch, script: list[AIMessage], on_call: Any = None) -> None:
    """One shared script iterator across every member's compiled model."""
    shared = iter(script)
    monkeypatch.setattr(
        _compile,
        "_build_chat_databricks",
        lambda endpoint, *, temperature=None, max_tokens=None: _ScriptedFake(
            messages=shared, on_call=on_call
        ),
    )


def _handoff() -> HandoffAgent:
    return HandoffAgent(
        agents=[
            LlmAgent(name="a", instructions="start", tools=[lookup]),
            LlmAgent(name="b", instructions="member"),
        ],
        start="a",
    )


def _ws() -> Any:
    ws = MagicMock(name="ws")
    ws.config.host = "https://fake.cloud.databricks.com"
    return ws


def _tool_call_names(m: Any) -> list[str]:
    """Tool-call names on a streamed chunk (empty for non-AI messages)."""
    if not isinstance(m, AIMessageChunk):
        return []
    return [tc["name"] for tc in m.tool_calls or [] if tc.get("name")]


# ---------------------------------------------------------------------------
# Helper units
# ---------------------------------------------------------------------------


def test_control_flow_message_detection() -> None:
    transfer = AIMessage(content="", tool_calls=[_tc("transfer_to_b", {}, "c")])
    finish = AIMessage(content="", tool_calls=[_tc("finish_loop", {}, "c")])
    real_call = AIMessage(content="", tool_calls=[_tc("lookup", {}, "c")])
    assert is_control_flow_message(transfer)
    assert is_control_flow_message(finish)
    assert is_control_flow_message(ToolMessage(content="HANDOFF:b:go", tool_call_id="c"))
    assert is_control_flow_message(ToolMessage(content="LOOP_FINISHED", tool_call_id="c"))
    assert not is_control_flow_message(real_call)
    assert not is_control_flow_message(AIMessage(content="hello"))
    assert not is_control_flow_message(ToolMessage(content="result:x", tool_call_id="c"))


def test_handoff_target_reads_the_sentinel() -> None:
    """#1488: the executed transfer's sentinel names the target member."""
    assert handoff_target(ToolMessage(content="HANDOFF:b", tool_call_id="c")) == "b"
    assert handoff_target(ToolMessage(content="HANDOFF:b:go", tool_call_id="c")) == "b"
    assert handoff_target(ToolMessage(content="LOOP_FINISHED", tool_call_id="c")) is None
    assert handoff_target(ToolMessage(content="result:x", tool_call_id="c")) is None
    # The call chunk names no target: the sentinel announces, exactly once.
    assert handoff_target(AIMessage(content="", tool_calls=[_tc("transfer_to_b", {}, "c")])) is None


def test_completion_echo_detection() -> None:
    seen: list[tuple[str, ...]] = [("a:task-1",), ("seq:task-2", "b:task-3")]
    assert is_completion_echo(seen, (), "a")
    assert is_completion_echo(seen, ("seq:task-2",), "b")
    assert not is_completion_echo(seen, (), "b")  # different depth, not an echo
    assert not is_completion_echo(seen, (), "missing")
    assert not is_completion_echo(seen, ("a:task-1",), "model")  # inner node, live


# ---------------------------------------------------------------------------
# run_graph_turn (durable/host path)
# ---------------------------------------------------------------------------


def test_run_graph_turn_streams_member_events_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """Member a's in-flight messages reach emit_message BEFORE a finishes.

    The gate is checked inside a's final model call: without subgraphs=True,
    a's messages only surface when the member node completes (after that call),
    so the wait would time out.
    """
    gate = threading.Event()
    emitted: list[Any] = []

    def _emit(message: Any) -> None:
        emitted.append(message)
        saw_call = any(_tool_call_names(m) for m in emitted)
        saw_result = any(isinstance(m, ToolMessage) and m.content == "result:x" for m in emitted)
        if saw_call and saw_result:
            gate.set()

    calls = itertools.count()

    def _on_call() -> None:
        if next(calls) == 1:  # a's transfer call — member a still running
            assert gate.wait(10), "member events were buffered until the member finished"

    _install_model(monkeypatch, HANDOFF_SCRIPT, on_call=_on_call)
    agent = _handoff()
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")

    turn = run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None, emit_message=_emit,
    )

    contents = [m.content for m in emitted]
    assert "result:x" in contents and "b answer" in contents
    assert not any(isinstance(c, str) and "HANDOFF" in c for c in contents)
    assert not any(
        n.startswith("transfer_to_") for m in emitted for n in _tool_call_names(m)
    )
    # Final state is the outer graph's, unchanged: input + 5 produced messages
    # (a's tool call, result, transfer call and HANDOFF sentinel; b's one).
    assert len(turn.values["messages"]) == 6
    assert len(turn.messages) == 5


def test_run_graph_turn_single_agent_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, LLM_SCRIPT)
    agent = LlmAgent(name="solo", tools=[lookup])
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")
    emitted: list[Any] = []

    turn = run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None, emit_message=emitted.append,
    )

    # The empty AIMessageChunks are langchain's trailing chunk_position="last"
    # markers — emitted on main too; the subgraphs flag changes nothing here.
    assert [(type(m).__name__, m.content, bool(_tool_call_names(m))) for m in emitted] == [
        ("AIMessageChunk", "", True),   # the lookup tool call
        ("AIMessageChunk", "", False),  # langchain's end-of-stream marker
        ("ToolMessage", "result:x", False),
        ("AIMessageChunk", "done", False),
        ("AIMessageChunk", "", False),  # langchain's end-of-stream marker
    ]
    assert [m.content for m in turn.values["messages"]] == ["hi", "", "result:x", "done"]


# ---------------------------------------------------------------------------
# #1488: transfers surface as typed agent.handoff events
# ---------------------------------------------------------------------------


def test_run_graph_turn_emits_one_handoff_event_per_transfer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_model(monkeypatch, HANDOFF_SCRIPT)
    agent = _handoff()
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")
    stream: list[tuple[str, Any]] = []

    run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None,
        emit_message=lambda m: stream.append(("msg", m)),
        emit_event=lambda e: stream.append(("event", e)),
    )

    handoffs = [e for kind, e in stream if kind == "event"]
    assert handoffs == [
        {"type": "agent.handoff", "from": "a", "to": "b", "index": 0, "path": ["a", "b"]}
    ]
    # The event sits between the members: after a's tool result, before b's
    # answer — and the transfer itself never streams as text.
    timeline = ["<handoff>" if kind == "event" else str(value.content) for kind, value in stream]
    assert timeline.index("<handoff>") > timeline.index("result:x")
    assert timeline.index("<handoff>") < timeline.index("b answer")
    assert not any(kind == "msg" and "HANDOFF" in str(value.content) for kind, value in stream)


def test_run_graph_turn_handoff_events_carry_each_hop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_model(monkeypatch, CHAIN_SCRIPT)
    agent = HandoffAgent(
        agents=[
            LlmAgent(name="a", instructions="start"),
            LlmAgent(name="b", instructions="middle"),
            LlmAgent(name="c", instructions="last"),
        ],
        start="a",
    )
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")
    events: list[Any] = []

    run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None,
        emit_message=lambda _m: None, emit_event=events.append,
    )

    assert events == [
        {"type": "agent.handoff", "from": "a", "to": "b", "index": 0, "path": ["a", "b"]},
        {"type": "agent.handoff", "from": "b", "to": "c", "index": 1, "path": ["a", "b", "c"]},
    ]


def test_run_graph_turn_loop_finish_emits_no_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``finish_loop`` is internal bookkeeping: no event, no text (#1488)."""
    _install_model(monkeypatch, LOOP_FINISH_SCRIPT)
    agent = LoopAgent(agent=LlmAgent(name="worker", tools=[lookup]), max_iterations=3)
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")
    emitted: list[Any] = []
    events: list[Any] = []

    run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None,
        emit_message=emitted.append, emit_event=events.append,
    )

    assert events == []
    assert not any(isinstance(m, ToolMessage) and "LOOP_FINISHED" in str(m.content) for m in emitted)


# ---------------------------------------------------------------------------
# ChatAgent predict_stream
# ---------------------------------------------------------------------------


def _stream_chat(agent: Any) -> list[Any]:
    chat = chat_agent_for(agent, model="fake-model")
    with patch("apx_agent._defaults._make_workspace_client", return_value=_ws()):
        return list(chat.predict_stream([ChatAgentMessage(role="user", content="hi", id="u1")]))


def test_chat_stream_handoff_live_filtered_no_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, HANDOFF_SCRIPT)
    chunks = _stream_chat(_handoff())
    deltas = [c.delta for c in chunks]
    contents = [d.content for d in deltas]

    # Member tool events and tokens arrive; control-flow messages never do.
    assert "result:x" in contents
    assert "b answer" in contents
    assert not any("HANDOFF" in c for c in contents if c)
    assert not any(
        tc.function.name.startswith("transfer_to_")
        for d in deltas for tc in (d.tool_calls or [])
    )
    # The receiver runs once, and the per-member completion replay is not
    # double-emitted.
    assert contents.count("b answer") == 1
    # The real tool call streams as an assistant delta with tool_calls.
    assert any(
        any(tc.function.name == "lookup" for tc in (d.tool_calls or []))
        for d in deltas
    )


def test_chat_stream_single_agent_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, LLM_SCRIPT)
    chunks = _stream_chat(LlmAgent(name="solo", tools=[lookup]))
    deltas = [c.delta for c in chunks]

    assert [d.role for d in deltas] == ["assistant", "tool", "assistant"]
    assert [d.content for d in deltas] == ["", "result:x", "done"]
    assert (deltas[0].tool_calls or [])[0].function.name == "lookup"


# ---------------------------------------------------------------------------
# ResponsesAgent streaming
# ---------------------------------------------------------------------------


def _stream_responses(agent: Any) -> list[Any]:
    _, streaming = compile_to_responses_agent(agent, model="fake-model")
    request = ResponsesAgentRequest(input=[{"role": "user", "content": "hi"}])
    with patch("apx_agent._defaults._make_workspace_client", return_value=_ws()):
        return list(streaming(request))


def test_responses_stream_handoff_live_filtered_no_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, HANDOFF_SCRIPT)
    events = _stream_responses(_handoff())

    deltas = [e.model_dump()["delta"] for e in events if e.type == "response.output_text.delta"]
    assert "b answer" in deltas
    assert not any("HANDOFF" in d for d in deltas)

    items = [e.model_dump()["item"] for e in events if e.type == "response.output_item.done"]
    calls = [i for i in items if i.get("type") == "function_call"]
    outputs = [i for i in items if i.get("type") == "function_call_output"]
    texts = [t for i in items if i.get("type") == "message" for t in [i["content"][0]["text"]]]
    assert [c["name"] for c in calls] == ["lookup"]  # no transfer_to_b function_call
    assert [o["output"] for o in outputs] == ["result:x"]  # no HANDOFF sentinel output
    # The receiver runs once, with no completion-replay duplicate.
    assert texts.count("b answer") == 1
    assert events[-1].type == "response.completed"


def test_responses_stream_single_agent_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, LLM_SCRIPT)
    events = _stream_responses(LlmAgent(name="solo", tools=[lookup]))

    deltas = [e.model_dump()["delta"] for e in events if e.type == "response.output_text.delta"]
    assert deltas == ["result:x", "done"]
    items = [e.model_dump()["item"] for e in events if e.type == "response.output_item.done"]
    assert [i.get("type") for i in items] == ["function_call", "function_call_output", "message"]
    completed = events[-1].model_dump()["response"]
    assert len(completed["output"]) == 3


# ---------------------------------------------------------------------------
# LangGraphExecutor
# ---------------------------------------------------------------------------


async def _run_executor(agent: Any) -> list[Any]:
    executor = LangGraphExecutor(agent, model="fake-model")
    return [e async for e in executor.run_turn([Message(role="user", content="hi")], [], "", None)]


async def test_executor_streams_handoff_live_no_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, HANDOFF_SCRIPT)
    events = await _run_executor(_handoff())

    texts = [e.text for e in events if isinstance(e, TextChunk)]
    assert texts == ["b answer"]
    complete = events[-1]
    assert isinstance(complete, TurnComplete)
    assert complete.response == "b answer"


async def test_executor_single_agent_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, LLM_SCRIPT)
    events = await _run_executor(LlmAgent(name="solo", tools=[lookup]))

    texts = [e.text for e in events if isinstance(e, TextChunk)]
    assert texts == ["done"]
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "done"
