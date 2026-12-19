"""#1452: ``HandoffAgent`` per-member handoff allowlists and direct routing.

``handoffs=`` restricts which peers each member may transfer to (tools bound
only for allowed targets; a transfer naming a disallowed member does not
route). ``route=`` picks the first member of a turn without a model call and
falls back to ``start`` on ``None``.

Offline: scripted fake chat models, no serving endpoint, no workspace.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field

from apx_agent import Agent, HandoffAgent, Message, SequentialAgent, compile_to_langgraph
from apx_agent import _compile


class _ScriptedModel(GenericFakeChatModel):
    """Replays scripted AIMessages across all steps and records every prompt."""

    seen: list[list[Any]] = Field(default_factory=list)

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
        self.seen.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _model(monkeypatch: pytest.MonkeyPatch, replies: list[AIMessage]) -> _ScriptedModel:
    model = _ScriptedModel(messages=iter(replies))
    monkeypatch.setattr(_compile, "_build_chat_databricks", lambda *a, **kw: model)
    return model


def _transfer(target: str, context: str, call_id: str) -> dict[str, Any]:
    return {"name": f"transfer_to_{target}", "args": {"context": context}, "id": call_id}


def _members() -> dict[str, Agent]:
    # Distinct instructions so each member's prompts are identifiable by the
    # system message the scripted model records.
    return {
        "analyst": Agent(name="analyst", instructions="SYSTEM: analyst"),
        "reviewer": Agent(name="reviewer", instructions="SYSTEM: reviewer"),
        "writer": Agent(name="writer", instructions="SYSTEM: writer"),
    }


def _prompt_had(model: _ScriptedModel, marker: str) -> bool:
    return any(
        any(marker in str(m.content) for m in prompt)
        for prompt in model.seen
    )


# ── construction validation ───────────────────────────────────────────────────


def test_allowlist_rejects_unknown_key() -> None:
    with pytest.raises(ValueError, match="handoffs key 'ghost' is not a member"):
        HandoffAgent(agents=_members(), handoffs={"ghost": ["reviewer"]})


def test_allowlist_rejects_unknown_target() -> None:
    with pytest.raises(ValueError, match="target 'ghost'"):
        HandoffAgent(agents=_members(), handoffs={"analyst": ["ghost"]})


def test_allowlist_rejects_self_target() -> None:
    with pytest.raises(ValueError, match="cannot include the member itself"):
        HandoffAgent(agents=_members(), handoffs={"analyst": ["analyst"]})


# ── declared path: transfer tools ─────────────────────────────────────────────


def test_allowlist_filters_declared_transfer_tools() -> None:
    handoff = HandoffAgent(
        agents=_members(),
        handoffs={"analyst": ["reviewer"], "reviewer": ["writer"], "writer": []},
    )
    assert [t.name for t in handoff._transfer_tools_for("analyst")] == ["transfer_to_reviewer"]
    assert [t.name for t in handoff._transfer_tools_for("reviewer")] == ["transfer_to_writer"]
    # A member missing from the dict gets no transfer tools.
    assert handoff._transfer_tools_for("writer") == []


def test_without_allowlist_all_transfer_tools_bound() -> None:
    handoff = HandoffAgent(agents=_members())
    assert [t.name for t in handoff._transfer_tools_for("analyst")] == [
        "transfer_to_reviewer",
        "transfer_to_writer",
    ]


# ── compiled path: routing ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_allowed_transfer_routes_on_compiled_path(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [
        AIMessage(content="analysis done", tool_calls=[_transfer("reviewer", "ready", "t1")]),
        AIMessage(content="review done"),
    ])
    handoff = HandoffAgent(
        agents=_members(),
        start="analyst",
        handoffs={"analyst": ["reviewer"], "reviewer": [], "writer": []},
    )
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="check case 7")]})

    assert result["messages"][-1].content == "review done"
    assert len(model.seen) == 2


@pytest.mark.asyncio
async def test_disallowed_transfer_does_not_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # The analyst is only allowed to hand off to the reviewer, but its model
    # emits a transfer to the writer. The writer must not run; the turn ends
    # with the analyst's own answer.
    model = _model(monkeypatch, [
        AIMessage(content="", tool_calls=[_transfer("writer", "skip the reviewer", "t1")]),
        AIMessage(content="analysis done"),
    ])
    handoff = HandoffAgent(
        agents=_members(),
        start="analyst",
        handoffs={"analyst": ["reviewer"], "reviewer": ["writer"], "writer": []},
    )
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="check case 7")]})

    assert result["messages"][-1].content == "analysis done"
    assert not _prompt_had(model, "SYSTEM: writer")


@pytest.mark.asyncio
async def test_allowlist_inside_sequential(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [
        AIMessage(content="intake summary"),
        AIMessage(content="analysis done", tool_calls=[_transfer("reviewer", "ready", "t1")]),
        AIMessage(content="review done"),
        AIMessage(content="final report"),
    ])
    pipeline = SequentialAgent([
        Agent(name="intake"),
        HandoffAgent(
            agents=_members(),
            start="analyst",
            handoffs={"analyst": ["reviewer"], "reviewer": ["writer"], "writer": []},
        ),
        Agent(name="writer"),
    ])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="open case 7")]})

    assert result["messages"][-1].content == "final report"
    assert len(model.seen) == 4


# ── direct-routing hook ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_route_hook_starts_chosen_member_without_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = _model(monkeypatch, [AIMessage(content="review done")])
    handoff = HandoffAgent(agents=_members(), start="analyst", route=lambda m, r: "reviewer")
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="check case 7")]})

    assert result["messages"][-1].content == "review done"
    # Exactly one model call — the reviewer's. The start member never ran.
    assert len(model.seen) == 1
    assert _prompt_had(model, "SYSTEM: reviewer")
    assert not _prompt_had(model, "SYSTEM: analyst")


@pytest.mark.asyncio
async def test_route_hook_none_falls_back_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [AIMessage(content="analysis done")])
    handoff = HandoffAgent(agents=_members(), start="analyst", route=lambda m, r: None)
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="check case 7")]})

    assert result["messages"][-1].content == "analysis done"
    assert len(model.seen) == 1
    assert _prompt_had(model, "SYSTEM: analyst")


@pytest.mark.asyncio
async def test_route_hook_unknown_name_falls_back_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [AIMessage(content="analysis done")])
    handoff = HandoffAgent(agents=_members(), start="analyst", route=lambda m, r: "ghost")
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="check case 7")]})

    assert result["messages"][-1].content == "analysis done"
    assert len(model.seen) == 1
    assert _prompt_had(model, "SYSTEM: analyst")


@pytest.mark.asyncio
async def test_route_hook_receives_messages_and_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_args: list[Any] = []

    def route(messages: list[Any], request: Any) -> str | None:
        seen_args.append((list(messages), request))
        return None

    sentinel = object()
    handoff = HandoffAgent(agents=_members(), start="analyst", route=route)
    _model(monkeypatch, [AIMessage(content="analysis done")])
    graph = compile_to_langgraph(handoff, ws=None, model="fake", request=sentinel)
    await graph.ainvoke({"messages": [HumanMessage(content="check case 7")]})

    messages, request = seen_args[0]
    assert [m.content for m in messages if isinstance(m, HumanMessage)] == ["check case 7"]
    assert request is sentinel


@pytest.mark.asyncio
async def test_route_hook_receives_request_on_declared_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_requests: list[Any] = []

    def route(messages: list[Any], request: Any) -> str | None:
        seen_requests.append(request)
        return None

    model = _model(monkeypatch, [AIMessage(content="analysis done")])
    handoff = HandoffAgent(agents=_members(), start="analyst", route=route)
    request = MagicMock(name="fake_request")
    request.headers = {}
    request.app.state.workspace_client = MagicMock(name="ws")
    request.app.state.agent_context.config.model = "fake"

    final = await handoff.run([Message(role="user", content="check case 7")], request)

    assert final == "analysis done"
    assert seen_requests == [request]


@pytest.mark.asyncio
async def test_route_hook_inside_sequential(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [
        AIMessage(content="intake summary"),
        AIMessage(content="review done"),
        AIMessage(content="final report"),
    ])
    pipeline = SequentialAgent([
        Agent(name="intake"),
        HandoffAgent(agents=_members(), start="analyst", route=lambda m, r: "reviewer"),
        Agent(name="writer"),
    ])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="open case 7")]})

    assert result["messages"][-1].content == "final report"
    # Intake, the hook-chosen reviewer, then the writer — the start member's
    # model call never happened inside the handoff stage.
    assert len(model.seen) == 3
    assert not _prompt_had(model, "SYSTEM: analyst")


# ── contracts follow the allowlist ────────────────────────────────────────────


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int


def test_contracts_checked_only_along_allowed_edges() -> None:
    # The reviewer's strict input contract is unsatisfiable by the writer's
    # output — but the allowlist makes writer→reviewer impossible, so
    # construction must not reject the graph.
    members = _members()
    members["reviewer"] = Agent(name="reviewer", instructions="SYSTEM: reviewer", input_schema=_Strict, input_key="finding")
    members["writer"] = Agent(name="writer", instructions="SYSTEM: writer", output_schema=_Strict)
    handoff = HandoffAgent(
        agents=members,
        handoffs={"analyst": [], "reviewer": ["writer"], "writer": []},
    )
    assert handoff._handoffs is not None
