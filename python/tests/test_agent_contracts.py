"""#1451: input/output contracts between agents in SequentialAgent and HandoffAgent.

Offline: scripted fake chat models, no serving endpoint, no workspace.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field

from apx_agent import Agent, HandoffAgent, OutputValidationError, SequentialAgent, compile_to_langgraph
from apx_agent import _compile
from apx_agent._contracts import HANDOFF_PATH_KEY


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    evidence: list[str]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    evidence: list[str]
    verdict: str


class WriteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    evidence: list[str]
    verdict: str | None = None


class StrictFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    evidence: list[str] = Field(min_length=1)


class Intake(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: int


FINDING = {"record_id": 42, "evidence": ["record 42"]}
REVIEW = {"record_id": 42, "evidence": ["record 42"], "verdict": "sound"}


class _ScriptedModel(GenericFakeChatModel):
    """Replays scripted AIMessages across all members and records every prompt."""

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


# ---------------------------------------------------------------------------
# Construction-time contract checks
# ---------------------------------------------------------------------------


def test_sequential_contract_mismatch_names_both_steps() -> None:
    class Other(BaseModel):
        model_config = ConfigDict(extra="forbid")

        missing_field: str

    with pytest.raises(ValueError, match="'extract'.*'review'") as error:
        SequentialAgent([
            Agent(name="extract", output_schema=Finding, output_key="finding"),
            Agent(name="review", input_schema=Other, input_key="finding"),
        ])
    assert "missing_field" in str(error.value)


def test_sequential_check_only_when_producer_publishes_the_consumers_slot() -> None:
    # Different slots: the consumer's typed input arrives from the caller's
    # data part or an earlier step, so there is no direct contract to check.
    SequentialAgent([
        Agent(name="extract", output_schema=Finding, output_key="finding"),
        Agent(name="review", input_schema=Review, input_key="request"),
    ])


def test_handoff_contract_mismatch_names_both_members() -> None:
    class Other(BaseModel):
        model_config = ConfigDict(extra="forbid")

        missing_field: str

    with pytest.raises(ValueError, match="'analyst'.*'writer'") as error:
        HandoffAgent(agents={
            "analyst": Agent(name="analyst", output_schema=Finding, output_key="finding"),
            "writer": Agent(name="writer", input_schema=Other, input_key="other"),
        })
    assert "missing_field" in str(error.value)


def test_compatible_contracts_construct() -> None:
    SequentialAgent([
        Agent(name="extract", output_schema=Finding, output_key="finding"),
        Agent(name="review", input_schema=Finding, input_key="finding"),
    ])
    HandoffAgent(agents={
        "analyst": Agent(name="analyst", output_schema=Finding),
        "reviewer": Agent(name="reviewer", input_schema=Finding, input_key="finding", output_schema=Review),
        "writer": Agent(name="writer", input_schema=WriteInput, input_key="write_input"),
    })


# ---------------------------------------------------------------------------
# Runtime: handoff delivery, validation, provenance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_three_hop_handoff_delivers_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    # transfer_ends_turn (#1449): a member stops right after its transfer
    # call, so there is no closing reply to script after each transfer.
    model = _model(monkeypatch, [
        AIMessage(content=json.dumps(FINDING), tool_calls=[_transfer("reviewer", "finding ready", "t1")]),
        AIMessage(content=json.dumps(REVIEW), tool_calls=[_transfer("writer", "review done", "t2")]),
        AIMessage(content="report written"),
    ])
    handoff = HandoffAgent(
        agents={
            "analyst": Agent(name="analyst", output_schema=Finding),
            "reviewer": Agent(name="reviewer", input_schema=Finding, input_key="finding", output_schema=Review),
            "writer": Agent(name="writer", input_schema=WriteInput, input_key="write_input"),
        },
        start="analyst",
        max_handoffs=2,
    )
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="check record 42")]})

    assert result["messages"][-1].content == "report written"
    # The writer's input still ends with a user message carrying the contracts.
    writer_prompt = model.seen[-1]
    assert isinstance(writer_prompt[-1], HumanMessage)
    content = writer_prompt[-1].content
    assert "[Routed from reviewer to writer]" in content
    assert "Transfer context: review done" in content
    assert "Visited path: analyst -> reviewer" in content
    assert content.index(f"- analyst: {json.dumps(FINDING)}") < content.index(f"- reviewer: {json.dumps(REVIEW)}")
    assert "upstream agent" not in content
    # No synthetic handoff message leaks into the conversation output.
    assert all("Routed from" not in str(m.content) for m in result["messages"])
    # Hop records carry the validated outputs in order.
    path = result["state"][HANDOFF_PATH_KEY]
    assert [r["agent"] for r in path] == ["analyst", "reviewer", "writer"]
    assert path[0]["output"] == FINDING
    assert path[1]["output"] == REVIEW


@pytest.mark.asyncio
async def test_invalid_member_output_stops_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [
        AIMessage(content="not json", tool_calls=[_transfer("reviewer", "", "t1")]),
    ])
    handoff = HandoffAgent(
        agents={
            "analyst": Agent(name="analyst", output_schema=Finding),
            "reviewer": Agent(name="reviewer", input_schema=Finding, input_key="finding"),
        },
        start="analyst",
        max_handoffs=1,
    )
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    with pytest.raises(OutputValidationError) as error:
        await graph.ainvoke({"messages": [HumanMessage(content="check record 42")]})
    assert error.value.agent_name == "analyst"
    # The invalid output was not delivered: the reviewer never ran. The
    # transfer ends the analyst's turn (#1449), so its transfer call is its
    # only model call.
    assert len(model.seen) == 1


@pytest.mark.asyncio
async def test_receiver_input_contract_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    """The producer passes its own schema but fails the receiver's stricter one."""
    model = _model(monkeypatch, [
        AIMessage(
            content=json.dumps({"record_id": 42, "evidence": []}),
            tool_calls=[_transfer("reviewer", "", "t1")],
        ),
    ])
    handoff = HandoffAgent(
        agents={
            "analyst": Agent(name="analyst", output_schema=Finding),
            "reviewer": Agent(name="reviewer", input_schema=StrictFinding, input_key="strict_finding"),
        },
        start="analyst",
        max_handoffs=1,
    )
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    with pytest.raises(OutputValidationError) as error:
        await graph.ainvoke({"messages": [HumanMessage(content="check record 42")]})
    assert error.value.agent_name == "reviewer"
    # The transfer ends the analyst's turn (#1449): one model call, and the
    # receiver's contract rejects the payload before the reviewer ever runs.
    assert len(model.seen) == 1


@pytest.mark.asyncio
async def test_untyped_handoff_keeps_plain_input_with_real_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [
        AIMessage(content="", tool_calls=[_transfer("billing", "", "t1")]),
        AIMessage(content="done"),
    ])
    handoff = HandoffAgent(
        agents={
            "triage": Agent(name="triage"),
            "billing": Agent(name="billing"),
        },
        start="triage",
        max_handoffs=1,
    )
    graph = compile_to_langgraph(handoff, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="why is my bill high?")]})

    assert result["messages"][-1].content == "done"
    content = model.seen[-1][-1].content
    assert content == "[Routed from triage to billing] Please help with the request above."
    assert "upstream agent" not in content


@pytest.mark.asyncio
async def test_nested_handoff_receives_earlier_sequence_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [
        AIMessage(content=json.dumps({"case_id": 7})),
        AIMessage(content=json.dumps(FINDING), tool_calls=[_transfer("reviewer", "", "t1")]),
        AIMessage(content="reviewed"),
        AIMessage(content="final"),
    ])
    pipeline = SequentialAgent([
        Agent(name="intake", output_schema=Intake, output_key="intake"),
        HandoffAgent(
            agents={
                "analyst": Agent(name="analyst", output_schema=Finding),
                "reviewer": Agent(name="reviewer", input_schema=Finding, input_key="finding"),
            },
            start="analyst",
            max_handoffs=1,
        ),
        Agent(name="writer"),
    ])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="open case 7")]})

    assert result["messages"][-1].content == "final"
    reviewer_prompt = next(p for p in model.seen if any("Routed from analyst to reviewer" in str(m.content) for m in p))
    content = reviewer_prompt[-1].content
    assert "State from earlier steps:" in content
    assert f"- intake: {json.dumps({'case_id': 7})}" in content


# ---------------------------------------------------------------------------
# Routing by output contract type (optional criterion)
# ---------------------------------------------------------------------------


def test_contract_switch_selects_next_agent_by_output_type() -> None:
    branch_a = Agent(name="branch_a")
    branch_b = Agent(name="branch_b")
    pipeline = SequentialAgent([
        Agent(name="extract", output_schema=Finding, output_key="finding"),
        {Finding: branch_a, Review: branch_b},
    ])
    assert pipeline._agents[1] is branch_a


def test_contract_switch_without_matching_route_fails() -> None:
    with pytest.raises(ValueError, match="no route for output contract 'Finding'"):
        SequentialAgent([
            Agent(name="extract", output_schema=Finding, output_key="finding"),
            {Review: Agent(name="branch_b")},
        ])


def test_contract_switch_requires_typed_producer() -> None:
    with pytest.raises(ValueError, match="requires a previous step with output_schema"):
        SequentialAgent([Agent(name="plain"), {Finding: Agent(name="branch_a")}])


@pytest.mark.asyncio
async def test_contract_switch_chain_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING)), AIMessage(content="switched done")])
    pipeline = SequentialAgent([
        Agent(name="extract", output_schema=Finding, output_key="finding"),
        {Finding: Agent(name="consume", input_schema=Finding, input_key="finding")},
    ])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="find")]})
    assert result["messages"][-1].content == "switched done"
    assert result["state"]["finding"] == FINDING


# ---------------------------------------------------------------------------
# The enriched handoff input helper
# ---------------------------------------------------------------------------


def test_enriched_handoff_input_helper() -> None:
    from apx_agent._compile import _build_subagent_input_messages

    messages = [
        HumanMessage(content="original question"),
        AIMessage(content="", tool_calls=[_transfer("writer", "ctx", "t1")]),
    ]
    scrubbed = _build_subagent_input_messages(
        messages,
        "analyst",
        "writer",
        transfer_context="ctx",
        hop_outputs=[("analyst", {"a": 1}), ("reviewer", {"b": 2})],
        visited_path=["analyst", "reviewer"],
        keyed={"intake": {"case_id": 7}, HANDOFF_PATH_KEY: [{"agent": "x"}]},
    )
    assert isinstance(scrubbed[-1], HumanMessage)
    content = scrubbed[-1].content
    assert content.startswith("[Routed from analyst to writer] Please help with the request above.")
    assert "Transfer context: ctx" in content
    assert "Visited path: analyst -> reviewer" in content
    assert content.index("- analyst:") < content.index("- reviewer:")
    assert f"- intake: {json.dumps({'case_id': 7})}" in content
    assert HANDOFF_PATH_KEY not in content

    plain = _build_subagent_input_messages(messages, "analyst", "writer")
    assert plain[-1].content == "[Routed from analyst to writer] Please help with the request above."


# ---------------------------------------------------------------------------
# Contract refs (#1466)
# ---------------------------------------------------------------------------


def test_agent_ref_adopts_the_referenced_output_contract() -> None:
    pipeline = SequentialAgent([
        Agent(name="extract", output_schema=Finding, output_key="finding"),
        Agent(name="review", input_schema="agent:extract", input_key="finding"),
    ])
    assert pipeline._agents[1]._input_schema is Finding


def test_tool_ref_adopts_the_tool_input_model() -> None:
    def load_records(record_id: int) -> str:
        """Load one record."""
        return "ok"

    pipeline = SequentialAgent([
        Agent(name="extract", tools=[load_records], output_schema="tool:load_records", output_key="record"),
        Agent(name="review", input_schema="tool:load_records", input_key="record"),
    ])
    schema = pipeline._agents[0]._output_schema
    assert schema is not None
    assert schema.model_validate({"record_id": 42}).record_id == 42
    assert pipeline._agents[1]._input_schema is schema


def test_handoff_ref_resolves() -> None:
    handoff = HandoffAgent(agents={
        "analyst": Agent(name="analyst", output_schema=Finding),
        "reviewer": Agent(name="reviewer", input_schema="agent:analyst", input_key="finding"),
    })
    assert handoff._agents["reviewer"]._input_schema is Finding


def test_unknown_contract_ref_names_the_ref() -> None:
    with pytest.raises(ValueError, match="'agent:ghost'"):
        SequentialAgent([Agent(name="extract", output_schema="agent:ghost", output_key="finding")])


def test_circular_contract_ref_names_the_ref() -> None:
    extract = Agent(name="extract", output_schema="agent:review")
    review = Agent(name="review", output_schema="agent:extract")
    with pytest.raises(ValueError, match="circular contract ref 'agent:review'"):
        SequentialAgent([extract, review])


def test_unresolved_ref_fails_at_compile() -> None:
    agent = Agent(name="lone", output_schema="agent:nowhere")
    with pytest.raises(ValueError, match="'agent:nowhere'"):
        compile_to_langgraph(agent, ws=None, model="fake")


@pytest.mark.asyncio
async def test_ref_declared_pipeline_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING)), AIMessage(content="reviewed")])
    pipeline = SequentialAgent([
        Agent(name="extract", output_schema=Finding, output_key="finding"),
        Agent(name="review", input_schema="agent:extract", input_key="finding"),
    ])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="find")]})
    assert result["messages"][-1].content == "reviewed"
    assert result["state"]["finding"] == FINDING


# ---------------------------------------------------------------------------
# Tolerant typed-output parsing (#1466)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trailing_extra_brace_recovered(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING) + "}")])
    pipeline = SequentialAgent([Agent(name="extract", output_schema=Finding, output_key="finding")])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="find")]})
    assert result["state"]["finding"] == FINDING


@pytest.mark.asyncio
async def test_markdown_fence_recovered(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=f"```json\n{json.dumps(FINDING)}\n```")])
    pipeline = SequentialAgent([Agent(name="extract", output_schema=Finding, output_key="finding")])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="find")]})
    assert result["state"]["finding"] == FINDING


@pytest.mark.asyncio
async def test_other_invalid_json_still_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content='{"record_id": 42, "evidence": ["record 42"],}')])
    pipeline = SequentialAgent([Agent(name="extract", output_schema=Finding, output_key="finding")])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    with pytest.raises(OutputValidationError):
        await graph.ainvoke({"messages": [HumanMessage(content="find")]})


# ---------------------------------------------------------------------------
# Grounded figures (#1466)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_grounded_instruction_injected(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [AIMessage(content=json.dumps(FINDING))])
    pipeline = SequentialAgent([
        Agent(name="extract", instructions="Extract.", output_schema=Finding, output_key="finding", grounded=True),
    ])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    await graph.ainvoke({"messages": [HumanMessage(content="find")]})
    prompt = "\n".join(str(m.content) for m in model.seen[0])
    assert "Quote only figures present in your input" in prompt


@pytest.mark.asyncio
async def test_grounding_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model(monkeypatch, [AIMessage(content=json.dumps(FINDING))])
    pipeline = SequentialAgent([
        Agent(name="extract", instructions="Extract.", output_schema=Finding, output_key="finding"),
    ])
    graph = compile_to_langgraph(pipeline, ws=None, model="fake")
    await graph.ainvoke({"messages": [HumanMessage(content="find")]})
    prompt = "\n".join(str(m.content) for m in model.seen[0])
    assert "Quote only figures" not in prompt


# ---------------------------------------------------------------------------
# Own-findings check helper (#1466)
# ---------------------------------------------------------------------------


def test_nested_upstream_outputs_flags_copies() -> None:
    from apx_agent._contracts import nested_upstream_outputs

    upstream = {"finding": dict(FINDING), "intake": {"case_id": 7}}
    assert nested_upstream_outputs({"verdict": "sound"}, upstream) == []
    assert nested_upstream_outputs({"verdict": "sound", "detail": {"record": dict(FINDING)}}, upstream) == ["finding"]
    assert nested_upstream_outputs(dict(FINDING), upstream) == ["finding"]
