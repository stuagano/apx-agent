"""#1453: a ``HandoffAgent`` step inside a ``SequentialAgent`` is reliable.

A fixed pipeline (``intake -> handoff(analyst, reviewer) -> writer``) must pass
the earlier steps' outputs to a member that receives a transfer, must not
re-run that member because of the consumed transfer, and must hand the next
step the handoff's result without repeated member outputs.

Offline: scripted fake chat models, no serving endpoint, no workspace.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import Field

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


def _pipeline() -> SequentialAgent:
    return SequentialAgent([
        Agent(name="intake"),
        HandoffAgent(
            agents={"analyst": Agent(name="analyst"), "reviewer": Agent(name="reviewer")},
            start="analyst",
        ),
        Agent(name="writer"),
    ])


def _replies() -> list[AIMessage]:
    # The transfer is return_direct (transfer_ends_turn=True), so the analyst's
    # turn ends at the transfer — there is no post-transfer continuation reply.
    # The reviewer and writer answer without transferring.
    return [
        AIMessage(content="intake summary"),
        AIMessage(content="analysis done", tool_calls=[_transfer("reviewer", "ready", "t1")]),
        AIMessage(content="review done"),
        AIMessage(content="final report"),
    ]


def _reviewer_prompts(model: _ScriptedModel) -> list[list[Any]]:
    return [
        prompt for prompt in model.seen
        if any("Routed from analyst to reviewer" in str(m.content) for m in prompt)
    ]


@pytest.mark.asyncio
async def test_compiled_pipeline_runs_handoff_step(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, _replies())
    graph = compile_to_langgraph(_pipeline(), ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="open case 7")]})

    assert result["messages"][-1].content == "final report"
    # Every scripted reply was consumed exactly once: the reviewer was not
    # re-run by the consumed transfer, and nothing stopped early.
    assert len(model.seen) == 4

    reviewer_prompts = _reviewer_prompts(model)
    assert len(reviewer_prompts) == 1
    # The transferred-to member received the earlier sequence step's output.
    assert any(m.content == "intake summary" for m in reviewer_prompts[0])

    # The step after the handoff received its result exactly once — the old
    # re-run bug repeated member outputs into the next step.
    writer_prompt = model.seen[-1]
    assert sum(1 for m in writer_prompt if m.content == "review done") == 1


@pytest.mark.asyncio
async def test_inprocess_pipeline_runs_handoff_step(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, _replies())
    request = MagicMock(name="fake_request")
    request.headers = {}
    request.app.state.workspace_client = MagicMock(name="ws")
    request.app.state.agent_context.config.model = "fake"

    final = await _pipeline().run([Message(role="user", content="open case 7")], request)

    assert final == "final report"
    assert len(model.seen) == 4
    reviewer_prompts = _reviewer_prompts(model)
    assert len(reviewer_prompts) == 1
    assert any(m.content == "intake summary" for m in reviewer_prompts[0])


@pytest.mark.asyncio
async def test_standalone_handoff_does_not_rerun_receiver(monkeypatch: pytest.MonkeyPatch) -> None:
    # return_direct ends the analyst's turn at the transfer, so the script is
    # just the transfer and the receiver's single reply.
    model = _model(monkeypatch, [
        AIMessage(content="analysis done", tool_calls=[_transfer("reviewer", "ready", "t1")]),
        AIMessage(content="review done"),
    ])
    handoff = HandoffAgent(
        agents={"analyst": Agent(name="analyst"), "reviewer": Agent(name="reviewer")},
        start="analyst",
    )
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="check case 7")]})

    assert result["messages"][-1].content == "review done"
    # The old routing re-found the consumed transfer in the message history and
    # re-ran the reviewer until max_handoffs; the reviewer runs exactly once.
    assert len(model.seen) == 2


def test_sequential_member_rejected_with_clear_error() -> None:
    # The reverse nesting (a SequentialAgent as a handoff member) used to fail
    # at compile time with AttributeError: 'SequentialAgent' object has no
    # attribute '_output_schema'. Construction stays permissive because
    # remote-leaf binding resolution builds such trees; the compiler rejects
    # the member with a clear error instead.
    handoff = HandoffAgent(agents={
        "pipeline": SequentialAgent([Agent(name="step")]),
        "other": Agent(name="other"),
    })
    with pytest.raises(ValueError, match="must be an LlmAgent"):
        compile_to_langgraph(handoff, ws=None, model="fake")
