"""#1480: a ``SequentialAgent`` stream carries one ``step_completed`` event per
step, after that step's ``step_started`` event and in step order — including
steps after the first and wrapped (``output_schema``) steps — on the Responses,
ChatAgent and ``run_graph_turn`` paths. Each event names the step, its position
and the step path, and carries the step's wall-clock ``duration_s`` and its
``status`` (completed / halted / escalated). Framework nodes
(``_continue_<i>``, the internal markers) emit nothing, and the text clients
already receive is unchanged."""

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

START_EVENT = "response.apx_step_started"
DONE_EVENT = "response.apx_step_completed"


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    status: Literal["supported", "needs_review"]
    evidence: list[str]


class Intake(BaseModel):
    status: str
    question: str | None = None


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


def _completed_payloads(events: list[Any]) -> list[dict[str, Any]]:
    return [e.model_dump()["step_completed"] for e in events if e.type == DONE_EVENT]


# ---------------------------------------------------------------------------
# ResponsesAgent streaming
# ---------------------------------------------------------------------------


def test_responses_stream_one_completed_per_step_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, STEP_SCRIPT)
    events = _stream_responses(_pipeline())

    done = _completed_payloads(events)
    assert [(d["type"], d["sequence"], d["step"], d["index"], d["path"], d["status"]) for d in done] == [
        ("step_completed", "pipeline", "s1", 0, ["pipeline", "s1"], "completed"),
        ("step_completed", "pipeline", "s2", 1, ["pipeline", "s2"], "completed"),
        ("step_completed", "pipeline", "s3", 2, ["pipeline", "s3"], "completed"),
    ]
    assert all(isinstance(d["duration_s"], float) and d["duration_s"] >= 0 for d in done)
    # No framework node (continuation, marker) reports itself: exactly one
    # event per step, named after the step.
    assert all(not d["step"].startswith(("_continue", "_apx")) for d in done)

    # Each completed event fires when its step ends: after the step's own
    # deltas and start event, before the next step begins. The deltas
    # themselves are unchanged (the continuation prompts between steps are the
    # pre-existing ``_sequential_continuation`` output).
    timeline = [
        ("start", e.model_dump()["step_started"]["step"]) if e.type == START_EVENT
        else ("completed", e.model_dump()["step_completed"]["step"]) if e.type == DONE_EVENT
        else ("delta", e.model_dump()["delta"])
        for e in events
        if e.type in {START_EVENT, DONE_EVENT, "response.output_text.delta"}
    ]
    assert timeline == [
        ("start", "s1"), ("delta", "one"), ("completed", "s1"), ("delta", SEQUENTIAL_CONTINUATION),
        ("start", "s2"), ("delta", "two"), ("completed", "s2"), ("delta", SEQUENTIAL_CONTINUATION),
        ("start", "s3"), ("delta", "three"), ("completed", "s3"),
    ]
    assert events[-1].type == "response.completed"


def test_responses_stream_completed_for_wrapped_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """A step with output_schema is buffered until it finishes — its completed
    event still fires, with the step's identity."""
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

    done = _completed_payloads(events)
    assert [d["step"] for d in done] == ["s1", "s2", "s3"]
    assert all(d["status"] == "completed" for d in done)
    assert all(isinstance(d["duration_s"], float) and d["duration_s"] >= 0 for d in done)
    assert events[-1].type == "response.completed"


def test_nested_sequence_carries_completed_step_path(monkeypatch: pytest.MonkeyPatch) -> None:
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

    done = _completed_payloads(events)
    # The same path coverage as the start events: the nested sequence is
    # itself a step of `outer` (["outer", "inner"]); its own step announces
    # the local path within it. Completed events stream in completion order,
    # so the nested sequence's internal step completes before the outer's
    # marker for that sequence step.
    assert [d["path"] for d in done] == [["inner", "x"], ["outer", "inner"], ["outer", "y"]]
    assert [d["sequence"] for d in done] == ["inner", "outer", "outer"]
    assert [d["index"] for d in done] == [0, 0, 1]


# ---------------------------------------------------------------------------
# ChatAgent predict_stream
# ---------------------------------------------------------------------------


def test_chat_stream_step_completed_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, STEP_SCRIPT)
    chunks = _stream_chat(_pipeline())

    done = [
        c.custom_outputs["step_completed"]
        for c in chunks if c.custom_outputs and "step_completed" in c.custom_outputs
    ]
    assert [d["step"] for d in done] == ["s1", "s2", "s3"]
    assert [d["index"] for d in done] == [0, 1, 2]
    assert all(d["sequence"] == "pipeline" and d["type"] == "step_completed" for d in done)
    # The event chunks carry no text, and the visible deltas are unchanged
    # (continuation prompts are the pre-existing between-step output).
    contents = [c.delta.content for c in chunks if c.delta.content]
    assert contents == ["one", SEQUENTIAL_CONTINUATION, "two", SEQUENTIAL_CONTINUATION, "three"]


# ---------------------------------------------------------------------------
# run_graph_turn (durable/host path) and the status vocabulary
# ---------------------------------------------------------------------------


def test_run_graph_turn_emits_step_completed_events(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_model(monkeypatch, STEP_SCRIPT)
    agent = _pipeline()
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")
    events: list[Any] = []
    messages: list[Any] = []

    run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None,
        emit_message=messages.append, emit_event=events.append,
    )

    # Each completed event follows its own start event, in step order.
    assert [(e["type"], e["step"]) for e in events] == [
        ("step_started", "s1"), ("step_completed", "s1"),
        ("step_started", "s2"), ("step_completed", "s2"),
        ("step_started", "s3"), ("step_completed", "s3"),
    ]
    done = [e for e in events if e["type"] == "step_completed"]
    assert [d["index"] for d in done] == [0, 1, 2]
    assert all(d["sequence"] == "pipeline" and isinstance(d["duration_s"], float) for d in done)
    # Text seen by the client is unchanged by the new events.
    assert [m.content for m in messages if isinstance(m.content, str) and m.content] == [
        "one", SEQUENTIAL_CONTINUATION, "two", SEQUENTIAL_CONTINUATION, "three",
    ]


def test_completed_status_escalated(monkeypatch: pytest.MonkeyPatch) -> None:
    """In an escalating sequence, the step whose output failed its schema
    completes with status ``escalated``; earlier steps stay ``completed``."""
    _install_model(monkeypatch, [
        AIMessage(content=RAW, id="m1"),
        AIMessage(content="not a Finding", id="m2"),
    ])
    agent = SequentialAgent(
        [
            Agent(name="gather", output_schema=Finding, output_key="finding"),
            Agent(name="inspect", output_schema=Finding, output_key="rejected"),
        ],
        name="review", on_failure="escalate",
    )
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")
    events: list[Any] = []

    run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None,
        emit_message=lambda _m: None, emit_event=events.append,
    )

    done = [e for e in events if e["type"] == "step_completed"]
    assert [(d["step"], d["status"]) for d in done] == [
        ("gather", "completed"), ("inspect", "escalated"),
    ]


def test_completed_status_halted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A step whose declared status is a halt status completes with status
    ``halted`` and later steps never run (so never report)."""
    _install_model(monkeypatch, [
        AIMessage(content='{"status": "needs_input", "question": "Which window?"}', id="m1"),
    ])
    agent = SequentialAgent(
        [
            Agent(name="intake", output_schema=Intake, output_key="intake",
                  output_status_path=("status",)),
            Agent(name="downstream", instructions="i"),
        ],
        name="pipeline", halt_statuses=("needs_input",),
    )
    graph = compile_to_langgraph(agent, ws=None, model="fake-model")
    events: list[Any] = []

    run_graph_turn(
        graph, agent, [HumanMessage(content="hi", id="h1")],
        config=None, read_interrupt=lambda _g, _c: None,
        emit_message=lambda _m: None, emit_event=events.append,
    )

    done = [e for e in events if e["type"] == "step_completed"]
    assert [(d["step"], d["status"]) for d in done] == [("intake", "halted")]
