"""#1465: declarative composition registry — parse, validate, build, run.

Offline: scripted fake chat models and fake tool declarations, no serving
endpoint, no workspace.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import Field

from apx_agent import (
    HandoffAgent,
    LlmAgent,
    OutputValidationError,
    SequentialAgent,
    build_from_registry,
    compile_to_langgraph,
)
from apx_agent import _compile
from apx_agent._composition_registry import (
    COMPOSITION_REGISTRY_SCHEMA_PATH,
    CompositionRegistryError,
    composition_registry_json_schema,
    load_composition_registry,
    parse_composition_registry,
)

EXAMPLE_DIR = Path(__file__).parents[1] / "examples" / "composition-registry"

FINDING_SCHEMA = {
    "type": "object",
    "properties": {
        "record_id": {"type": "integer"},
        "evidence": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["record_id", "evidence"],
}
FINDING = {"record_id": 42, "evidence": ["record 42"]}

MINIMAL: dict[str, Any] = {"version": 1, "agents": {"only": {"prompt": "You help."}}}


def _reg(**overrides: Any) -> dict[str, Any]:
    return {**MINIMAL, **overrides}


def _with_agents(*agents: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for agent in agents:
        merged.update(agent)
    return _reg(agents=merged)


def _with_compositions(compositions: dict[str, Any], *agents: dict[str, Any]) -> dict[str, Any]:
    registry = _with_agents(*agents)
    registry["compositions"] = compositions
    return registry


def _error_text(data: Any) -> str:
    with pytest.raises(CompositionRegistryError) as excinfo:
        parse_composition_registry(data)
    return str(excinfo.value)


class _ScriptedModel(GenericFakeChatModel):
    """Replays scripted AIMessages; tools are never invoked."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


def _model(monkeypatch: pytest.MonkeyPatch, replies: list[AIMessage]) -> _ScriptedModel:
    model = _ScriptedModel(messages=iter(replies))
    monkeypatch.setattr(_compile, "_build_chat_databricks", lambda *a, **kw: model)
    return model


# ---------------------------------------------------------------------------
# 1. Format + JSON Schema artifact
# ---------------------------------------------------------------------------


def test_example_registry_loads_and_builds() -> None:
    built = build_from_registry(EXAMPLE_DIR / "registry.json")
    assert isinstance(built["classify"], LlmAgent)
    assert isinstance(built["draft"], LlmAgent)
    assert isinstance(built["pipeline"], SequentialAgent)
    assert isinstance(built["support_team"], HandoffAgent)
    pipeline = built["pipeline"]
    assert [agent._name for agent in pipeline._agents] == ["classify", "draft"]
    assert built["support_team"]._start == "classify"
    # prompt_file resolved against the registry's directory.
    classify = built["classify"]
    assert "classify incoming support tickets" in classify._instructions
    # Contracts reached the leaves.
    assert set(classify._output_schema.model_fields) == {"category", "urgency", "summary"}
    assert set(built["draft"]._input_schema.model_fields) == {"category", "urgency", "summary"}
    assert classify._output_key == built["draft"]._input_key == "triage"


def test_example_app_declares_no_agent_classes() -> None:
    source = (EXAMPLE_DIR / "app.py").read_text(encoding="utf-8")
    assert "build_from_registry" in source
    assert "Agent(" not in source
    spec = importlib.util.spec_from_file_location("composition_registry_example", EXAMPLE_DIR / "app.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.app is not None


def test_json_schema_artifact_in_sync() -> None:
    checked_in = json.loads(COMPOSITION_REGISTRY_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert checked_in == composition_registry_json_schema()


def test_json_schema_accepts_example_and_rejects_bad_registries() -> None:
    import jsonschema

    schema = json.loads(COMPOSITION_REGISTRY_SCHEMA_PATH.read_text(encoding="utf-8"))
    example = json.loads((EXAMPLE_DIR / "registry.json").read_text(encoding="utf-8"))
    jsonschema.validate(example, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_reg(bogus=1), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_with_agents({"a": {"prompt": "x", "bogus": 1}}), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_reg(version="1"), schema)


def test_loads_yaml_registry(tmp_path: Path) -> None:
    path = tmp_path / "registry.yaml"
    path.write_text(
        "version: 1\nagents:\n  only:\n    prompt: You help.\n", encoding="utf-8"
    )
    spec = load_composition_registry(path)
    assert set(spec.agents) == {"only"}


# ---------------------------------------------------------------------------
# 2. Validation — every error names the entry and field
# ---------------------------------------------------------------------------


def test_rejects_non_mapping_top_level() -> None:
    with pytest.raises(CompositionRegistryError, match="must be a mapping"):
        parse_composition_registry(["not", "a", "mapping"])


def test_rejects_unknown_top_level_field() -> None:
    assert "bogus" in _error_text(_reg(bogus=1))


def test_rejects_unknown_entry_field() -> None:
    text = _error_text(_with_agents({"a": {"prompt": "x", "bogus": 1}}))
    assert "agents.a.bogus" in text


def test_rejects_agent_without_prompt() -> None:
    text = _error_text(_with_agents({"a": {}}))
    assert "agents.a" in text and "prompt" in text


def test_rejects_prompt_and_prompt_file_together() -> None:
    text = _error_text(_with_agents({"a": {"prompt": "x", "prompt_file": "p.md"}}))
    assert "agents.a" in text and "only one of 'prompt' or 'prompt_file'" in text


def test_rejects_composition_with_leaf_fields() -> None:
    text = _error_text(_with_agents({"a": {"prompt": "x"}, "pipe": {"sequence": ["a"], "prompt": "y"}}))
    assert "agents.pipe" in text and "prompt" in text


def test_rejects_sequence_and_handoff_together() -> None:
    entry = {"sequence": ["a"], "handoff": {"start": "a", "members": ["a"]}}
    text = _error_text(_with_agents({"a": {"prompt": "x"}, "both": entry}))
    assert "agents.both" in text and "only one of 'sequence' or 'handoff'" in text


def test_rejects_unknown_ids_in_sequence() -> None:
    text = _error_text(_with_agents({"a": {"prompt": "x"}, "pipe": {"sequence": ["a", "ghost"]}}))
    assert "agents.pipe.sequence" in text and "ghost" in text


def test_rejects_unknown_ids_in_handoff_members() -> None:
    entry = {"handoff": {"start": "a", "members": ["a", "ghost"]}}
    text = _error_text(_with_agents({"a": {"prompt": "x"}, "team": entry}))
    assert "agents.team.handoff.members" in text and "ghost" in text


def test_rejects_handoff_start_not_a_member() -> None:
    entry = {"handoff": {"start": "b", "members": ["a"]}}
    text = _error_text(_with_agents({"a": {"prompt": "x"}, "b": {"prompt": "y"}, "team": entry}))
    assert "agents.team.handoff" in text and "start" in text and "'b' is not a member" in text


def test_rejects_handoff_member_that_is_a_composition() -> None:
    text = _error_text(_with_agents(
        {"a": {"prompt": "x"}},
        {"pipe": {"sequence": ["a"]}},
        {"team": {"handoff": {"start": "pipe", "members": ["pipe", "a"]}}},
    ))
    assert "agents.team.handoff.members" in text and "pipe" in text


def test_rejects_duplicate_sequence_member() -> None:
    text = _error_text(_with_agents({"a": {"prompt": "x"}, "pipe": {"sequence": ["a", "a"]}}))
    assert "agents.pipe" in text and "twice" in text


def test_rejects_duplicate_handoff_member() -> None:
    entry = {"handoff": {"start": "a", "members": ["a", "a"]}}
    text = _error_text(_with_agents({"a": {"prompt": "x"}, "team": entry}))
    assert "agents.team.handoff" in text and "twice" in text


def test_rejects_cycles() -> None:
    text = _error_text(_with_agents(
        {"p1": {"sequence": ["p2"]}},
        {"p2": {"sequence": ["p1"]}},
    ))
    assert "cycle" in text and "p1" in text and "p2" in text
    self_loop = _error_text(_with_agents({"selfy": {"sequence": ["selfy"]}}))
    assert "cycle" in self_loop and "selfy" in self_loop


def test_rejects_bad_version() -> None:
    assert "version must be 1" in _error_text(_reg(version=2))


# ---------------------------------------------------------------------------
# #1571: operators, skipped names, top-level subscriptions
# ---------------------------------------------------------------------------


def _subscription(condition: dict[str, Any]) -> dict[str, Any]:
    return {"prompt": "x", "subscriptions": [{"event_type": "step.output", "conditions": [condition]}]}


def test_condition_accepts_every_operator() -> None:
    conditions = [
        {"field": "n", "eq": 1}, {"field": "n", "ne": 1}, {"field": "n", "gt": 1}, {"field": "n", "gte": 1},
        {"field": "n", "lt": 1}, {"field": "n", "lte": 1}, {"field": "n", "in": [1, "x"]},
        {"field": "n", "exists": True}, {"field": "n", "truthy": True},
    ]
    spec = parse_composition_registry(_with_agents(
        {"a": {"prompt": "x", "subscriptions": [{"event_type": "step.output", "conditions": conditions}]}}
    ))
    parsed = spec.agents["a"].subscriptions[0].conditions
    assert [c.model_fields_set - {"field"} for c in parsed] == [
        {"eq"}, {"ne"}, {"gt"}, {"gte"}, {"lt"}, {"lte"}, {"in_"}, {"exists"}, {"truthy"},
    ]


def test_condition_rejects_zero_two_or_alias_pairs() -> None:
    cases: list[tuple[dict[str, Any], str]] = [
        ({"field": "n"}, "declare one of"),
        ({"field": "n", "equals": 1, "eq": 1}, "declare only one of"),
        ({"field": "n", "gt": 1, "greater_than": 1}, "declare only one of"),
        ({"field": "n", "is_true": True, "truthy": True}, "declare only one of"),
        ({"field": "n", "ne": 1, "in": [1]}, "declare only one of"),
        ({"field": "n", "exists": True, "truthy": True}, "declare only one of"),
    ]
    for condition, message in cases:
        assert message in _error_text(_with_agents({"a": _subscription(condition)}))


def test_condition_rejects_non_list_in() -> None:
    text = _error_text(_with_agents({"a": _subscription({"field": "n", "in": 5})}))
    assert "conditions[0].in" in text


def test_subscription_accepts_skipped_event_type() -> None:
    spec = parse_composition_registry(_with_agents(
        {"a": {"prompt": "x", "subscriptions": [{"source_agent": "b", "skipped_event_type": "a.skipped"}]}}
    ))
    subscriptions = spec.agents["a"].subscriptions
    assert subscriptions is not None and subscriptions[0].skipped_event_type == "a.skipped"


def test_top_level_subscriptions_parse_and_name_an_agent() -> None:
    spec = parse_composition_registry({
        "version": 1,
        "agents": {"a": {"prompt": "x"}, "b": {"prompt": "x"}},
        "subscriptions": [
            {
                "subscriber": "a",
                "event_type": "step.output",
                "conditions": [{"field": "n", "gt": 1}],
                "skipped_event_type": "a.skipped",
            },
        ],
    })
    declared = spec.subscriptions
    assert declared is not None and len(declared) == 1
    assert declared[0].subscriber == "a"
    assert declared[0].event_type == "step.output"
    assert declared[0].conditions[0].gt == 1
    assert declared[0].skipped_event_type == "a.skipped"


def test_top_level_subscription_rejects_unknown_subscriber() -> None:
    text = _error_text({
        "version": 1,
        "agents": {"a": {"prompt": "x"}},
        "subscriptions": [{"subscriber": "ghost", "source_agent": "a"}],
    })
    assert "subscriptions.ghost" in text and "unknown id" in text


def test_top_level_subscription_rejects_composition_subscriber() -> None:
    text = _error_text({
        "version": 1,
        "agents": {"a": {"prompt": "x"}},
        "compositions": {"flow": {"sequence": ["a"]}},
        "subscriptions": [{"subscriber": "flow", "source_agent": "a"}],
    })
    assert "subscriptions.flow" in text and "must be an agent entry" in text


def test_rejects_bad_entry_id() -> None:
    text = _error_text(_with_agents({"BadId": {"prompt": "x"}}))
    assert "agents.BadId" in text and "id must match" in text


def test_rejects_non_object_contract() -> None:
    text = _error_text(_with_agents({"a": {"prompt": "x", "output": {"type": "array"}}}))
    assert "output.type" in text and "object" in text


def test_input_and_input_key_must_come_together() -> None:
    missing_key = _error_text(_with_agents({"a": {"prompt": "x", "input": {"type": "object"}}}))
    assert "agents.a" in missing_key and "together" in missing_key
    missing_schema = _error_text(_with_agents({"a": {"prompt": "x", "input_key": "k"}}))
    assert "agents.a" in missing_schema and "together" in missing_schema


def test_rejects_unknown_tool_kind() -> None:
    # The tools map is validated as ToolSpec: an undeclared kind fails there.
    text = _error_text(_reg(tools={"t": {"kind": "webhook"}}))
    assert "tools.t.kind" in text


def test_rejects_duplicate_ids_in_json_file(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(
        '{"version": 1, "agents": {"a": {"prompt": "x"}, "a": {"prompt": "y"}}}',
        encoding="utf-8",
    )
    with pytest.raises(CompositionRegistryError, match="duplicate key 'a'"):
        load_composition_registry(path)


def test_rejects_duplicate_ids_in_yaml_file(tmp_path: Path) -> None:
    path = tmp_path / "registry.yaml"
    path.write_text(
        "version: 1\nagents:\n  a:\n    prompt: x\n  a:\n    prompt: y\n", encoding="utf-8"
    )
    with pytest.raises(CompositionRegistryError, match="invalid YAML"):
        load_composition_registry(path)


# ---------------------------------------------------------------------------
# 3. Building — leaves, compositions, tools
# ---------------------------------------------------------------------------


def test_builds_leaf_with_prompt_tools_and_contracts() -> None:
    def lookup(account_id: str) -> str:
        """Look up an account."""

        return account_id

    built = build_from_registry(
        _with_agents({
            "worker": {
                "prompt": "You work.",
                "description": "Does the work.",
                "tools": ["lookup"],
                "input": FINDING_SCHEMA,
                "input_key": "finding",
                "output": FINDING_SCHEMA,
                "output_key": "finding",
            },
        }),
        tools={"lookup": lookup},
    )
    agent = built["worker"]
    assert agent._name == "worker"
    assert agent._instructions == "You work."
    assert agent._description == "Does the work."
    assert agent._tool_fns == [lookup]
    assert set(agent._input_schema.model_fields) == {"record_id", "evidence"}
    assert agent._input_schema.model_config.get("extra") == "forbid"


def test_unknown_tool_id_errors_naming_entry_and_tool() -> None:
    with pytest.raises(CompositionRegistryError) as excinfo:
        build_from_registry(_with_agents({"a": {"prompt": "x", "tools": ["nope"]}}))
    text = str(excinfo.value)
    assert "agents.a.tools" in text and "nope" in text


def test_supplied_tool_must_be_callable() -> None:
    with pytest.raises(CompositionRegistryError, match="agents.a.tools.*not callable"):
        build_from_registry(
            _with_agents({"a": {"prompt": "x", "tools": ["t"]}}),
            tools={"t": "not-a-callable"},
        )


def test_declared_python_tool_imports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "fake_registry_tools.py").write_text(
        'def lookup(account_id: str) -> str:\n    """Look up an account."""\n    return account_id\n',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    built = build_from_registry(_reg(
        tools={"lookup": {"kind": "python", "entrypoint": "fake_registry_tools:lookup"}},
        agents={"a": {"prompt": "x", "tools": ["lookup"]}},
    ))
    assert [fn.__name__ for fn in built["a"]._tool_fns] == ["lookup"]


def test_python_entrypoint_errors_name_entry_and_tool() -> None:
    registry = _reg(
        tools={"t": {"kind": "python", "entrypoint": "no-such-module-xyz:fn"}},
        agents={"a": {"prompt": "x", "tools": ["t"]}},
    )
    with pytest.raises(CompositionRegistryError) as excinfo:
        build_from_registry(registry)
    text = str(excinfo.value)
    assert "agents.a.tools" in text and "'t'" in text and "no-such-module-xyz" in text


def test_python_entrypoint_bad_shape() -> None:
    registry = _reg(
        tools={"t": {"kind": "python", "entrypoint": "justamodule"}},
        agents={"a": {"prompt": "x", "tools": ["t"]}},
    )
    with pytest.raises(CompositionRegistryError, match="agents.a.tools.*module:function"):
        build_from_registry(registry)


def test_declared_governed_tools_build_offline() -> None:
    built = build_from_registry(_reg(
        tools={
            "lookup": {"kind": "uc_function", "name": "main.tools.lookup"},
            "kb": {"kind": "genie_space", "space_id": "space-123"},
            "receipts": {"kind": "mcp_service", "name": "main.data.receipts", "tools": ["find_receipt"]},
        },
        agents={"a": {"prompt": "x", "tools": ["lookup", "kb", "receipts"]}},
    ))
    assert [fn.__name__ for fn in built["a"]._tool_fns] == ["lookup", "kb", "receipts_find_receipt"]


def test_caller_mapping_wins_over_declaration() -> None:
    def local(question: str) -> str:
        """Answer locally."""

        return question

    built = build_from_registry(
        _reg(
            tools={"kb": {"kind": "genie_space", "space_id": "space-123"}},
            agents={"a": {"prompt": "x", "tools": ["kb"]}},
        ),
        tools={"kb": local},
    )
    assert built["a"]._tool_fns == [local]


def test_builds_nested_compositions() -> None:
    built = build_from_registry(_with_agents(
        {"intake": {"prompt": "x"}},
        {"analyst": {"prompt": "y"}},
        {"reviewer": {"prompt": "z"}},
        {"team": {"handoff": {"start": "analyst", "members": ["analyst", "reviewer"]}}},
        {"triage": {"sequence": ["intake", "team"]}},
        {"root": {"sequence": ["triage"]}},
    ))
    root = built["root"]
    assert isinstance(root, SequentialAgent)
    triage = root._agents[0]
    assert isinstance(triage, SequentialAgent)
    assert isinstance(triage._agents[0], LlmAgent)
    assert isinstance(triage._agents[1], HandoffAgent)


def test_same_built_instance_shared_between_compositions() -> None:
    built = build_from_registry(_with_agents(
        {"leaf": {"prompt": "x"}},
        {"first": {"sequence": ["leaf"]}},
        {"second": {"sequence": ["leaf"]}},
    ))
    assert built["first"]._agents[0] is built["second"]._agents[0]


def test_prompt_file_resolution(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "leaf.md").write_text("You are the leaf.", encoding="utf-8")
    registry = _with_agents({"leaf": {"prompt_file": "prompts/leaf.md"}})
    built = build_from_registry(registry, base_dir=tmp_path)
    assert built["leaf"]._instructions == "You are the leaf."
    # Building from a file path resolves against the file's directory.
    (tmp_path / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
    assert build_from_registry(tmp_path / "registry.json")["leaf"]._instructions == "You are the leaf."


def test_prompt_file_needs_base_dir_without_a_path() -> None:
    registry = _with_agents({"leaf": {"prompt_file": "prompts/leaf.md"}})
    with pytest.raises(CompositionRegistryError, match="agents.leaf.prompt_file.*base_dir"):
        build_from_registry(registry)


def test_missing_prompt_file_errors() -> None:
    registry = _with_agents({"leaf": {"prompt_file": "nope.md"}})
    with pytest.raises(CompositionRegistryError, match="agents.leaf.prompt_file.*not found"):
        build_from_registry(registry, base_dir=Path("/tmp"))


# ---------------------------------------------------------------------------
# 4. Contracts reach input_schema/output_schema; construction checks apply
# ---------------------------------------------------------------------------


def test_compatible_contracts_construct() -> None:
    built = build_from_registry(_with_agents(
        {"extract": {"prompt": "x", "output": FINDING_SCHEMA, "output_key": "finding"}},
        {"review": {"prompt": "y", "input": FINDING_SCHEMA, "input_key": "finding"}},
        {"pipeline": {"sequence": ["extract", "review"]}},
    ))
    assert isinstance(built["pipeline"], SequentialAgent)


def test_contract_mismatch_fails_at_construction_naming_entries() -> None:
    needs_verdict = {
        "type": "object",
        "properties": {"record_id": {"type": "integer"}, "verdict": {"type": "string"}},
        "required": ["record_id", "verdict"],
    }
    with pytest.raises(ValueError, match="'extract'.*'review'") as error:
        build_from_registry(_with_agents(
            {"extract": {"prompt": "x", "output": FINDING_SCHEMA, "output_key": "finding"}},
            {"review": {"prompt": "y", "input": needs_verdict, "input_key": "finding"}},
            {"pipeline": {"sequence": ["extract", "review"]}},
        ))
    assert "verdict" in str(error.value)


def test_identical_schema_text_shares_one_model_class() -> None:
    built = build_from_registry(_with_agents(
        {"extract": {"prompt": "x", "output": FINDING_SCHEMA, "output_key": "finding"}},
        {"review": {"prompt": "y", "input": FINDING_SCHEMA, "input_key": "finding"}},
    ))
    assert built["extract"]._output_schema is built["review"]._input_schema


@pytest.mark.asyncio
async def test_built_sequence_runs_and_publishes_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    _model(monkeypatch, [AIMessage(content=json.dumps(FINDING)), AIMessage(content="done")])
    built = build_from_registry(_with_agents(
        {"extract": {"prompt": "x", "output": FINDING_SCHEMA, "output_key": "finding"}},
        {"review": {"prompt": "y", "input": FINDING_SCHEMA, "input_key": "finding"}},
        {"pipeline": {"sequence": ["extract", "review"]}},
    ))
    graph = compile_to_langgraph(built["pipeline"], ws=None, model="fake")
    result = await graph.ainvoke({"messages": [HumanMessage(content="check record 42")]})
    assert result["messages"][-1].content == "done"
    assert result["state"]["finding"] == FINDING


@pytest.mark.asyncio
async def test_enum_contract_rejects_bad_output(monkeypatch: pytest.MonkeyPatch) -> None:
    status_schema = {
        "type": "object",
        "properties": {"status": {"type": "string", "enum": ["ok", "hold"]}},
        "required": ["status"],
    }
    _model(monkeypatch, [AIMessage(content=json.dumps({"status": "bogus"}))])
    built = build_from_registry(_with_agents(
        {"step": {"prompt": "x", "output": status_schema, "output_key": "status_out"}},
        {"pipeline": {"sequence": ["step"]}},
    ))
    graph = compile_to_langgraph(built["pipeline"], ws=None, model="fake")
    with pytest.raises(OutputValidationError):
        await graph.ainvoke({"messages": [HumanMessage(content="go")]})


# ---------------------------------------------------------------------------
# 5. Supplied prebuilt agents (#1473)
# ---------------------------------------------------------------------------


def _supplied_registry() -> dict[str, Any]:
    return _with_agents(
        {"writer": {"prompt": "declared, but replaced"}},
        {"reviewer": {"prompt": "y"}},
        {"team": {"handoff": {"start": "writer", "members": ["writer", "reviewer"]}}},
        {"pipeline": {"sequence": ["writer", "reviewer"]}},
    )


def test_supplied_leaf_used_as_member_and_step() -> None:
    mine = LlmAgent(name="writer", instructions="supplied", tools=[])
    built = build_from_registry(_supplied_registry(), agents={"writer": mine})
    assert built["writer"] is mine
    assert built["team"]._agents["writer"] is mine
    assert built["pipeline"]._agents[0] is mine


def test_supplied_agent_must_be_llm_agent() -> None:
    with pytest.raises(CompositionRegistryError, match=r"agents\.writer.*must be an LlmAgent.*SequentialAgent"):
        build_from_registry(_supplied_registry(), agents={"writer": SequentialAgent(agents=[LlmAgent()])})


def test_supplied_agent_unknown_id_errors() -> None:
    with pytest.raises(CompositionRegistryError, match=r"agents\.ghost.*not a declared agent id"):
        build_from_registry(_supplied_registry(), agents={"ghost": LlmAgent()})


def test_supplied_agent_composition_id_errors() -> None:
    registry = _with_compositions(
        {"pipeline": {"sequence": ["writer"]}},
        {"writer": {"prompt": "x"}},
    )
    with pytest.raises(CompositionRegistryError, match=r"agents\.pipeline.*composition id"):
        build_from_registry(registry, agents={"pipeline": LlmAgent()})
    # A composition declared the legacy way, in `agents`, is rejected too.
    with pytest.raises(CompositionRegistryError, match=r"agents\.team.*composition id"):
        build_from_registry(_supplied_registry(), agents={"team": LlmAgent()})


def test_supplied_agent_entry_may_not_declare_tools_or_contracts() -> None:
    registry = _reg(agents={
        "writer": {"prompt": "x", "tools": ["lookup"], "output": FINDING_SCHEMA, "output_key": "finding"},
    })
    with pytest.raises(CompositionRegistryError, match=r"agents\.writer.*remove: output, output_key, tools"):
        build_from_registry(registry, agents={"writer": LlmAgent()}, tools={"lookup": lambda: None})


# ---------------------------------------------------------------------------
# 6. Per-use leaf configuration (#1473)
# ---------------------------------------------------------------------------


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"verdict": {"type": "string"}},
    "required": ["verdict"],
}


def test_leaf_serves_handoff_member_and_typed_sequence_step() -> None:
    built = build_from_registry(_with_agents(
        {"writer": {"prompt": "x"}},
        {"reviewer": {"prompt": "y"}},
        {"team": {"handoff": {"start": "writer", "members": ["writer", "reviewer"]}}},
        {"pipeline": {"sequence": [
            {"id": "writer", "output": REVIEW_SCHEMA, "output_key": "verdict"},
            "reviewer",
        ]}},
    ))
    member = built["team"]._agents["writer"]
    step = built["pipeline"]._agents[0]
    assert member._output_schema is None  # the handoff use stays untyped
    assert set(step._output_schema.model_fields) == {"verdict"}
    assert step._output_key == "verdict"
    assert step is not member  # a separate instance for the typed use


def test_identical_step_overrides_share_one_instance() -> None:
    built = build_from_registry(_with_agents(
        {"writer": {"prompt": "x"}},
        {"first": {"sequence": [{"id": "writer", "output_key": "k"}]}},
        {"second": {"sequence": [{"id": "writer", "output_key": "k"}]}},
    ))
    assert built["first"]._agents[0] is built["second"]._agents[0]
    # A step object with no overrides is a plain reference: the shared instance.
    plain = build_from_registry(_with_agents(
        {"writer": {"prompt": "x"}},
        {"s1": {"sequence": ["writer"]}},
        {"s2": {"sequence": [{"id": "writer"}]}},
    ))
    assert plain["s1"]._agents[0] is plain["s2"]._agents[0]


def test_step_override_merges_with_leaf_declaration() -> None:
    built = build_from_registry(_with_agents(
        {"writer": {"prompt": "x", "output": FINDING_SCHEMA, "output_key": "finding"}},
        {"pipeline": {"sequence": [{"id": "writer", "output_key": "elsewhere"}]}},
    ))
    step = built["pipeline"]._agents[0]
    assert set(step._output_schema.model_fields) == {"record_id", "evidence"}  # leaf schema kept
    assert step._output_key == "elsewhere"


def test_step_overrides_only_apply_to_agent_entries() -> None:
    registry = _with_agents(
        {"writer": {"prompt": "x"}},
        {"team": {"handoff": {"start": "writer", "members": ["writer"]}}},
        {"pipeline": {"sequence": [{"id": "team", "output_key": "k"}]}},
    )
    text = _error_text(registry)
    assert "agents.pipeline.sequence" in text and "per-use overrides" in text


def test_step_override_on_supplied_agent_errors() -> None:
    registry = _with_agents(
        {"writer": {"prompt": "x"}},
        {"pipeline": {"sequence": [{"id": "writer", "output_key": "k"}]}},
    )
    with pytest.raises(CompositionRegistryError, match=r"agents\.pipeline\.sequence.*supplied agent"):
        build_from_registry(registry, agents={"writer": LlmAgent()})


def test_step_object_rejects_unknown_fields() -> None:
    text = _error_text(_with_agents(
        {"writer": {"prompt": "x"}},
        {"pipeline": {"sequence": [{"id": "writer", "tools": ["t"]}]}},
    ))
    # The str|SequenceStep union reports both branches; the SequenceStep one
    # names the unknown field.
    assert "Extra inputs are not permitted" in text and "tools" in text


# ---------------------------------------------------------------------------
# 7. A composition sharing an id with an agent entry (#1473)
# ---------------------------------------------------------------------------


def test_sequence_shares_id_with_its_step() -> None:
    registry = _with_compositions(
        {"writer": {"sequence": ["writer", "reviewer"]}},
        {"writer": {"prompt": "x"}},
        {"reviewer": {"prompt": "y"}},
    )
    built = build_from_registry(registry)
    leaf, sequence = built["writer"], built["writer#composition"]
    assert isinstance(leaf, LlmAgent) and isinstance(sequence, SequentialAgent)
    assert sequence._name == "writer"
    assert sequence._agents[0] is leaf


def test_handoff_shares_id_with_its_member() -> None:
    registry = _with_compositions(
        {"support": {"handoff": {"start": "support", "members": ["support"]}}},
        {"support": {"prompt": "x"}},
    )
    built = build_from_registry(registry)
    assert isinstance(built["support"], LlmAgent)
    assert isinstance(built["support#composition"], HandoffAgent)
    assert built["support#composition"]._agents["support"] is built["support"]


def test_composition_without_collision_uses_its_plain_id() -> None:
    registry = _with_compositions({"pipeline": {"sequence": ["writer"]}}, {"writer": {"prompt": "x"}})
    built = build_from_registry(registry)
    assert isinstance(built["pipeline"], SequentialAgent)


def test_compositions_map_rejects_leaves_and_duplicate_composition_ids() -> None:
    text = _error_text(_with_compositions({"leaf": {"prompt": "x"}}, {"writer": {"prompt": "x"}}))
    assert "compositions.leaf" in text
    text = _error_text(_with_compositions(
        {"team": {"sequence": ["writer"]}},
        {"writer": {"prompt": "x"}},
        {"team": {"handoff": {"start": "writer", "members": ["writer"]}}},
    ))
    assert "compositions.team" in text and "already declares a composition" in text


def test_composition_references_resolve_agents_first(tmp_path: Path) -> None:
    # The compositions-map entry named like a leaf is shadowed: references to
    # the id resolve to the agent entry, and the composition is still built.
    registry = _with_compositions({"writer": {"sequence": ["writer"]}}, {"writer": {"prompt": "x"}})
    built = build_from_registry(registry)
    assert built["writer#composition"]._agents == [built["writer"]]
    registry_json = tmp_path / "registry.json"
    registry_json.write_text(json.dumps(registry), encoding="utf-8")
    assert build_from_registry(registry_json)["writer#composition"]._name == "writer"


# ---------------------------------------------------------------------------
# 8. Handoff options (#1473)
# ---------------------------------------------------------------------------


def test_handoff_declares_options() -> None:
    built = build_from_registry(_with_agents(
        {"a": {"prompt": "x"}},
        {"b": {"prompt": "y"}},
        {"team": {"handoff": {
            "start": "a",
            "members": ["a", "b"],
            "max_handoffs": 2,
            "transfer_ends_turn": False,
            "handoffs": {"a": ["b"], "b": []},
            "model": "fake-model",
            "description": "Routes between two members.",
        }}},
    ))
    team = built["team"]
    assert team._max_handoffs == 2
    assert team._transfer_ends_turn is False
    assert team._handoffs is not None
    assert set(team._handoffs["a"]) == {"b"} and team._handoffs["b"] == frozenset()
    assert team.model == "fake-model"
    assert team._description == "Routes between two members."


def test_handoff_option_errors_name_entry_and_field() -> None:
    base = {"start": "a", "members": ["a", "b"]}
    registry = _with_agents({"a": {"prompt": "x"}, "b": {"prompt": "y"}})
    text = _error_text(_reg(agents={**registry["agents"], "team": {"handoff": {**base, "max_handoffs": 0}}}))
    assert "agents.team.handoff.max_handoffs" in text
    text = _error_text(_reg(agents={**registry["agents"], "team": {"handoff": {**base, "model": ""}}}))
    assert "agents.team.handoff.model" in text
    text = _error_text(_reg(agents={
        **registry["agents"],
        "team": {"handoff": {**base, "handoffs": {"ghost": ["a"]}}},
    }))
    assert "agents.team.handoff" in text and "ghost" in text
    text = _error_text(_reg(agents={
        **registry["agents"],
        "team": {"handoff": {**base, "handoffs": {"a": ["nowhere"]}}},
    }))
    assert "agents.team.handoff" in text and "nowhere" in text
    text = _error_text(_reg(agents={
        **registry["agents"],
        "team": {"handoff": {**base, "handoffs": {"a": ["a"]}}},
    }))
    assert "cannot include the member itself" in text
