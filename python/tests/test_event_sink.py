"""#1467: pluggable event sink for validated step outputs.

Offline: scripted fake chat models, no serving endpoint, no workspace.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field

from apx_agent import EVENT_SINK, Agent, HandoffAgent, OutputValidationError, SequentialAgent, compile_to_langgraph
from apx_agent import _compile
from apx_agent._event_sink import emit_step_output


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    evidence: list[str]


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    verdict: str


class StrictFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    evidence: list[str] = Field(min_length=1)


FINDING = {"record_id": 42, "evidence": ["record 42"]}
VERDICT = {"record_id": 42, "verdict": "sound"}


class _ScriptedModel(GenericFakeChatModel):
    """Replays scripted AIMessages, one per model call."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


class RecordingSink:
    """The test sink the issue asks for: records events so apps can persist them."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, event: dict[str, Any]) -> None:
        self.events.append(event)


def _model(monkeypatch: pytest.MonkeyPatch, replies: list[AIMessage]) -> _ScriptedModel:
    model = _ScriptedModel(messages=iter(replies))
    monkeypatch.setattr(_compile, "_build_chat_databricks", lambda *a, **kw: model)
    return model


def _transfer(target: str, context: str, call_id: str) -> dict[str, Any]:
    return {"name": f"transfer_to_{target}", "args": {"context": context}, "id": call_id}


# ---------------------------------------------------------------------------
# SequentialAgent steps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sequential_steps_emit_validated_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING)), AIMessage(content=json.dumps(VERDICT))])
    sink = RecordingSink()
    root = SequentialAgent(
        [
            Agent(name="gather", output_schema=Finding, output_key="finding"),
            Agent(name="decide", output_schema=Verdict, output_key="verdict"),
        ],
        event_sink=sink,
    )
    result = await compile_to_langgraph(root, ws=None, model="fake").ainvoke(
        {"messages": [HumanMessage(content="check record 42")]}
    )

    assert [e["agent"] for e in sink.events] == ["gather", "decide"]
    assert sink.events[0]["type"] == "step.output"
    assert sink.events[0]["payload"] == FINDING
    assert sink.events[1]["payload"] == VERDICT
    # Every event carries the full shape the issue requires.
    for event in sink.events:
        assert set(event) == {"agent", "type", "payload", "request_id", "ts"}
        datetime.fromisoformat(event["ts"])
    # Untraced local run: no served request id, carried as None.
    assert all(e["request_id"] is None for e in sink.events)
    # State and output are unchanged by the sink.
    assert result["state"]["finding"] == FINDING
    assert result["state"]["verdict"] == VERDICT


def test_sequential_steps_emit_on_sync_invoke(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING))])
    sink = RecordingSink()
    root = SequentialAgent([Agent(name="gather", output_schema=Finding)], event_sink=sink)
    compile_to_langgraph(root, ws=None, model="fake").invoke({"messages": [HumanMessage(content="go")]})
    assert [e["agent"] for e in sink.events] == ["gather"]
    assert sink.events[0]["payload"] == FINDING


@pytest.mark.asyncio
async def test_invalid_step_output_is_not_emitted(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content="not json")])
    sink = RecordingSink()
    root = SequentialAgent([Agent(name="gather", output_schema=StrictFinding)], event_sink=sink)
    with pytest.raises(OutputValidationError):
        await compile_to_langgraph(root, ws=None, model="fake").ainvoke(
            {"messages": [HumanMessage(content="go")]}
        )
    assert sink.events == []


@pytest.mark.asyncio
async def test_nested_sequences_emit_inner_step_events(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [
        AIMessage(content=json.dumps(FINDING)),
        AIMessage(content=json.dumps(VERDICT)),
        AIMessage(content=json.dumps({"record_id": 42, "verdict": "final"})),
    ])
    sink = RecordingSink()
    root = SequentialAgent(
        [
            SequentialAgent(
                [
                    Agent(name="gather", output_schema=Finding),
                    Agent(name="decide", output_schema=Verdict),
                ],
                name="analysis",
            ),
            Agent(name="publish", output_schema=Verdict),
        ],
        event_sink=sink,
    )
    await compile_to_langgraph(root, ws=None, model="fake").ainvoke(
        {"messages": [HumanMessage(content="go")]}
    )

    # Inner steps of the nested sequence emit their own events.
    assert [e["agent"] for e in sink.events] == ["gather", "decide", "publish"]
    assert sink.events[0]["payload"] == FINDING


@pytest.mark.asyncio
async def test_serve_time_contextvar_receives_events(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING))])
    sink = RecordingSink()
    root = SequentialAgent([Agent(name="gather", output_schema=Finding)])
    # The contextvar is read when the turn's graph compiles (served hosts
    # compile per turn inside the request context), so set it first.
    token = EVENT_SINK.set(sink)
    try:
        graph = compile_to_langgraph(root, ws=None, model="fake")
        await graph.ainvoke({"messages": [HumanMessage(content="go")]})
    finally:
        EVENT_SINK.reset(token)
    assert [e["agent"] for e in sink.events] == ["gather"]


def test_request_id_reuses_the_durable_invocation_id() -> None:
    from apx_agent._native_remote import _NATIVE_INVOCATION

    events: list[dict[str, Any]] = []

    class _Sink:
        def emit(self, event: dict[str, Any]) -> None:
            events.append(event)

    scope = {"id": "inv-123", "emit": None, "sender": "app", "calls": {}}
    token = _NATIVE_INVOCATION.set(scope)
    try:
        emit_step_output("gather", FINDING, _Sink())
    finally:
        _NATIVE_INVOCATION.reset(token)
    assert events[0]["request_id"] == "inv-123"


@pytest.mark.asyncio
async def test_durable_turn_events_carry_the_invocation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # The durable host sets the native invocation scope for the turn, then
    # invokes the same compiled graph — events carry that id as request_id.
    from apx_agent._native_remote import _NATIVE_INVOCATION

    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING))])
    sink = RecordingSink()
    root = SequentialAgent([Agent(name="gather", output_schema=Finding)], event_sink=sink)
    graph = compile_to_langgraph(root, ws=None, model="fake")
    scope = {"id": "inv-abc", "emit": None, "sender": "app", "calls": {}}
    token = _NATIVE_INVOCATION.set(scope)
    try:
        await graph.ainvoke({"messages": [HumanMessage(content="go")]})
    finally:
        _NATIVE_INVOCATION.reset(token)
    assert [(e["agent"], e["request_id"]) for e in sink.events] == [("gather", "inv-abc")]


def test_request_id_falls_back_to_the_traced_response_id(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Span:
        trace_id = "tr-" + "a" * 32

    monkeypatch.setattr("apx_agent._mlflow_tracing.current_active_span", lambda: _Span())
    sink = RecordingSink()
    emit_step_output("gather", FINDING, sink)
    # The served turn's response id (#1406), derived from the active trace.
    assert sink.events[0]["request_id"] == "resp-" + "a" * 32


def test_sink_error_does_not_fail_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING))])

    class _BrokenSink:
        def emit(self, event: dict[str, Any]) -> None:
            raise RuntimeError("postgres down")

    root = SequentialAgent(
        [Agent(name="gather", output_schema=Finding, output_key="finding")], event_sink=_BrokenSink()
    )
    result = compile_to_langgraph(root, ws=None, model="fake").invoke(
        {"messages": [HumanMessage(content="go")]}
    )
    # The validated output still lands in state; the broken sink only logged.
    assert result["state"]["finding"] == FINDING


# ---------------------------------------------------------------------------
# HandoffAgent members
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handoff_members_emit_validated_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [
        AIMessage(content=json.dumps(FINDING), tool_calls=[_transfer("reviewer", "finding ready", "t1")]),
        AIMessage(content=json.dumps(VERDICT), tool_calls=[_transfer("writer", "review done", "t2")]),
        AIMessage(content="report written"),
    ])
    sink = RecordingSink()
    handoff = HandoffAgent(
        agents={
            "analyst": Agent(name="analyst", output_schema=Finding),
            "reviewer": Agent(name="reviewer", input_schema=Finding, input_key="finding", output_schema=Verdict),
            "writer": Agent(name="writer"),
        },
        start="analyst",
        max_handoffs=2,
        event_sink=sink,
    )
    result = await compile_to_langgraph(handoff, ws=None, model="fake").ainvoke(
        {"messages": [HumanMessage(content="check record 42")]}
    )

    assert result["messages"][-1].content == "report written"
    # Typed members emit once, in hop order; the untyped writer emits nothing.
    assert [(e["agent"], e["payload"]) for e in sink.events] == [
        ("analyst", FINDING),
        ("reviewer", VERDICT),
    ]


@pytest.mark.asyncio
async def test_invalid_handoff_member_output_is_not_emitted(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content="not json", tool_calls=[_transfer("reviewer", "", "t1")])])
    sink = RecordingSink()
    handoff = HandoffAgent(
        agents={
            "analyst": Agent(name="analyst", output_schema=StrictFinding),
            "reviewer": Agent(name="reviewer"),
        },
        start="analyst",
    )
    with pytest.raises(OutputValidationError):
        await compile_to_langgraph(handoff, ws=None, model="fake").ainvoke(
            {"messages": [HumanMessage(content="go")]}
        )
    assert sink.events == []


# ---------------------------------------------------------------------------
# Configuration surface
# ---------------------------------------------------------------------------


def test_event_sink_setting_validation() -> None:
    class _NotASink:
        pass

    with pytest.raises(TypeError, match="emit"):
        SequentialAgent([Agent()], event_sink=_NotASink())
    agent = SequentialAgent([Agent()])
    agent.configure(event_sink=RecordingSink())
    assert agent.event_sink is not None and callable(agent.event_sink.emit)


def test_default_sink_is_a_noop() -> None:
    root = SequentialAgent([Agent(name="gather", output_schema=Finding)])
    assert root.event_sink is None


@pytest.mark.asyncio
async def test_without_sink_behavior_and_output_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [AIMessage(content=json.dumps(FINDING)), AIMessage(content=json.dumps(VERDICT))]
    _model(monkeypatch, replies)
    root = SequentialAgent(
        [
            Agent(name="gather", output_schema=Finding, output_key="finding"),
            Agent(name="decide", output_schema=Verdict, output_key="verdict"),
        ]
    )
    result = await compile_to_langgraph(root, ws=None, model="fake").ainvoke(
        {"messages": [HumanMessage(content="check record 42")]}
    )
    assert result["state"]["finding"] == FINDING
    assert result["state"]["verdict"] == VERDICT
    # No sink was configured: nothing was emitted anywhere.
    assert EVENT_SINK.get() is None


def test_emit_step_output_without_sink_is_a_noop() -> None:
    # The default path: no sink configured, no event, no error.
    assert emit_step_output("gather", FINDING, None) is None
