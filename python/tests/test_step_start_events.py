"""#1468: a ``SequentialAgent`` stream carries one ``step_started`` event per
step, in step order, when the step begins — including steps after the first and
wrapped (``output_schema``) steps — on the Responses, ChatAgent and
``run_graph_turn`` paths. Framework nodes (``_continue_<i>``, the start-event
markers themselves) emit nothing, and the text clients already receive is
unchanged."""

from __future__ import annotations

import json
from typing import Any, Literal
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
)
from langchain_core.outputs import ChatGenerationChunk  # noqa: E402
from mlflow.types.agent import ChatAgentMessage  # noqa: E402
from mlflow.types.responses import ResponsesAgentRequest  # noqa: E402
from pydantic import BaseModel, ConfigDict  # noqa: E402

from apx_agent import (  # noqa: E402
    Agent,
    SequentialAgent,
    chat_agent_for,
    compile_to_langgraph,
)
from apx_agent import _compile  # noqa: E402
from apx_agent._agents import SEQUENTIAL_CONTINUATION  # noqa: E402
from apx_agent._graph_turn import run_graph_turn  # noqa: E402
from apx_agent._responses_agent import compile_to_responses_agent  # noqa: E402

STEP_EVENT = "response.apx_step_started"


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    status: Literal["supported", "needs_review"]
    evidence: list[str]


PAYLOAD = {"record_id": 42, "status": "supported", "evidence": ["record 42"]}
RAW = json.dumps(PAYLOAD, indent=2)

STEP_SCRIPT = [
    AIMessage(content="one", id="m1"),
    AIMessage(content="two", id="m2"),
    AIMessage(content="three", id="m3"),
]


class _ScriptedFake(GenericFakeChatModel):
    """Serves scripted messages, preserving tool calls through streaming."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _stream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kw: Any):  # type: ignore[override]
        msg = next(self.messages)  # type: ignore[arg-type]
        tcc = [
            {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
            for i, tc in enumerate(msg.tool_calls or [])
        ]
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=msg.content, id=msg.id, tool_call_chunks=tcc)
        )


def _install_model(monkeypatch: pytest.MonkeyPatch, script: list[AIMessage]) -> None:
    """One shared script iterator across every member's compiled model."""
    shared = iter(script)
    monkeypatch.setattr(
        _compile,
        "_build_chat_databricks",
        lambda endpoint, *, temperature=None, max_tokens=None: _ScriptedFake(messages=shared),
    )


def _pipeline() -> SequentialAgent:
    return SequentialAgent(
        name="pipeline",
        agents=[Agent(name="s1", instructions="i"), Agent(name="s2", instructions="i"),
                Agent(name="s3", instructions="i")],
    )


def _ws() -> Any:
    ws = MagicMock(name="ws")
    ws.config.host = "https://fake.cloud.databricks.com"
    return ws


def _stream_responses(agent: Any) -> list[Any]:
    _, streaming = compile_to_responses_agent(agent, model="fake-model")
    request = ResponsesAgentRequest(input=[{"role": "user", "content": "hi"}])
    with patch("apx_agent._defaults._make_workspace_client", return_value=_ws()):
        return list(streaming(request))


def _stream_chat(agent: Any) -> list[Any]:
    chat = chat_agent_for(agent, model="fake-model")
    with patch("apx_agent._defaults._make_workspace_client", return_value=_ws()):
        return list(chat.predict_stream([ChatAgentMessage(role="user", content="hi", id="u1")]))


def _step_payloads(events: list[Any]) -> list[dict[str, Any]]:
    return [e.model_dump()["step_started"] for e in events if e.type == STEP_EVENT]


# ---------------------------------------------------------------------------
# ResponsesAgent streaming
# ---------------------------------------------------------------------------


def test_responses_stream_one_start_per_step_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, STEP_SCRIPT)
    events = _stream_responses(_pipeline())

    starts = _step_payloads(events)
    assert starts == [
        {"type": "step_started", "sequence": "pipeline", "step": "s1", "index": 0,
         "path": ["pipeline", "s1"]},
        {"type": "step_started", "sequence": "pipeline", "step": "s2", "index": 1,
         "path": ["pipeline", "s2"]},
        {"type": "step_started", "sequence": "pipeline", "step": "s3", "index": 2,
         "path": ["pipeline", "s3"]},
    ]
    # No framework node (continuation, marker) announces itself: exactly one
    # event per step, named after the step.
    assert all(not s["step"].startswith(("_continue", "_apx")) for s in starts)

    # The event fires when the step begins: interleaved with the deltas, and
    # the deltas themselves are unchanged (the continuation prompts between
    # steps are the pre-existing ``_sequential_continuation`` output).
    timeline = [
        ("start", e.model_dump()["step_started"]["step"])
        if e.type == STEP_EVENT else ("delta", e.model_dump()["delta"])
        for e in events
        if e.type in {STEP_EVENT, "response.output_text.delta"}
    ]
    assert timeline == [
        ("start", "s1"), ("delta", "one"), ("delta", SEQUENTIAL_CONTINUATION),
        ("start", "s2"), ("delta", "two"), ("delta", SEQUENTIAL_CONTINUATION),
        ("start", "s3"), ("delta", "three"),
    ]
    assert events[-1].type == "response.completed"


def test_responses_stream_start_for_wrapped_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """A step with output_schema is buffered until it finishes — its start
    event still fires before the step runs."""
    _install_model(monkeypatch, [
        AIMessage(content="one", id="m1"),
        AIMessage(content=RAW, id="m2"),
        AIMessage(content="review done", id="m3"),
    ])
    agent = SequentialAgent(
        name="pipeline",
        agents=[
            Agent(name="s1", instructions="i"),
            Agent(name="s2", output_schema=Finding, output_key="finding"),
            Agent(name="s3", instructions="Finding: {finding}"),
        ],
    )
    events = _stream_responses(agent)

    starts = _step_payloads(events)
    assert [s["step"] for s in starts] == ["s1", "s2", "s3"]
    # The typed step's start event precedes its (buffered) output; the
    # re-serialized JSON delta and continuation prompts are pre-existing text.
    deltas = [e.model_dump()["delta"] for e in events if e.type == "response.output_text.delta"]
    assert deltas == [
        "one", SEQUENTIAL_CONTINUATION, json.dumps(PAYLOAD), SEQUENTIAL_CONTINUATION, "review done",
    ]
    assert events[-1].type == "response.completed"


def test_nested_sequence_carries_step_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, [
        AIMessage(content="inner", id="m1"),
        AIMessage(content="tail", id="m2"),
    ])
    agent = SequentialAgent(
        name="outer",
        agents=[
            SequentialAgent(name="inner", agents=[Agent(name="x", instructions="i")]),
            Agent(name="y", instructions="i"),
        ],
    )
    events = _stream_responses(agent)

    starts = _step_payloads(events)
    # The nested sequence is itself a step of `outer` (so it announces
    # ["outer", "inner"]); its own step announces the local path within it.
    assert [s["path"] for s in starts] == [["outer", "inner"], ["inner", "x"], ["outer", "y"]]
    assert [s["sequence"] for s in starts] == ["outer", "inner", "outer"]
    assert [s["index"] for s in starts] == [0, 0, 1]


# ---------------------------------------------------------------------------
# ChatAgent predict_stream
# ---------------------------------------------------------------------------


def test_chat_stream_step_start_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, STEP_SCRIPT)
    chunks = _stream_chat(_pipeline())

    steps = [
        c.custom_outputs["step_started"]
        for c in chunks if c.custom_outputs and "step_started" in c.custom_outputs
    ]
    assert [s["step"] for s in steps] == ["s1", "s2", "s3"]
    assert [s["index"] for s in steps] == [0, 1, 2]
    assert all(s["sequence"] == "pipeline" and s["type"] == "step_started" for s in steps)
    # The event chunks carry no text, and the visible deltas are unchanged
    # (continuation prompts are the pre-existing between-step output).
    contents = [c.delta.content for c in chunks if c.delta.content]
    assert contents == ["one", SEQUENTIAL_CONTINUATION, "two", SEQUENTIAL_CONTINUATION, "three"]


# ---------------------------------------------------------------------------
# run_graph_turn (durable/host path)
# ---------------------------------------------------------------------------


def test_run_graph_turn_emits_step_start_events(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, STEP_SCRIPT)
    agent = _pipeline()
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")
    events: list[Any] = []
    messages: list[Any] = []

    turn = run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None,
        emit_message=messages.append, emit_event=events.append,
    )

    assert [e["step"] for e in events if e["type"] == "step_started"] == ["s1", "s2", "s3"]
    assert [e["index"] for e in events if e["type"] == "step_started"] == [0, 1, 2]
    assert all(e["sequence"] == "pipeline" for e in events if e["type"] == "step_started")
    # Text and final state are unchanged by the new events.
    assert [m.content for m in turn.messages if isinstance(m.content, str)] == [
        "one", SEQUENTIAL_CONTINUATION, "two", SEQUENTIAL_CONTINUATION, "three",
    ]
    assert [m.content for m in messages if isinstance(m.content, str) and m.content] == [
        "one", SEQUENTIAL_CONTINUATION, "two", SEQUENTIAL_CONTINUATION, "three",
    ]


def test_run_graph_turn_without_emit_event_drops_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """Callers that pass no emit_event (all existing ones) are unaffected."""
    _install_model(monkeypatch, STEP_SCRIPT)
    agent = _pipeline()
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")

    turn = run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None,
        emit_message=lambda _m: None,
    )

    assert [m.content for m in turn.messages if isinstance(m.content, str)] == [
        "one", SEQUENTIAL_CONTINUATION, "two", SEQUENTIAL_CONTINUATION, "three",
    ]
