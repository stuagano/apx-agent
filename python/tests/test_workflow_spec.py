"""Tests for _workflow_spec.py — the declarative workflow spec and Omnigent compiler.

Covers:
  1. The example spec loads and the checked-in JSON Schema artifact is in sync
     with the models (and itself accepts/rejects correctly via `jsonschema`).
  2. Validation rejects invalid specs — unknown fields, missing dependencies,
     cycles, bad types — with errors that name the field.
  3. The compiler emits the Omnigent saved-workflow payload (checked against
     the recorded output) and reports every field it cannot represent.
  4. Round-trip: compiling and reading back preserves the platform-supported
     parts of the spec, including via a recorded server workflow object.
  5. The `workflow validate` / `workflow compile` CLI dry-run, offline.

No live calls anywhere: the platform format is a faithful fixture of
Omnigent's public saved-workflow shape.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from apx_agent._workflow_spec import (
    PLAN_MAX_RAW_BYTES,
    WorkflowSpecError,
    compile_workflow,
    load_workflow_spec,
    parse_saved_workflow,
    parse_workflow_spec,
    platform_view,
    workflow_spec_json_schema,
    WORKFLOW_SPEC_SCHEMA_PATH,
)
from apx_agent.cli import main

EXAMPLE_DIR = Path(__file__).parents[1] / "examples" / "omnigent-workflow-spec"
EXAMPLE_SPEC = EXAMPLE_DIR / "expense-approval.yaml"
EXAMPLE_COMPILED = EXAMPLE_DIR / "expense-approval.compiled.json"
SERVER_OBJECT_FIXTURE = (
    Path(__file__).parent / "fixtures" / "workflow_spec" / "omnigent_workflow_object.json"
)

MINIMAL: dict[str, Any] = {
    "spec_version": 1,
    "name": "mini",
    "description": "A minimal workflow.",
    "steps": [{"id": "only", "name": "Only", "goal": "Do the thing."}],
}


def _spec(**overrides: Any) -> dict[str, Any]:
    return {**MINIMAL, **overrides}


def _error_text(data: Any) -> str:
    with pytest.raises(WorkflowSpecError) as excinfo:
        parse_workflow_spec(data)
    return str(excinfo.value)


# ---------------------------------------------------------------------------
# 1. Format + JSON Schema artifact
# ---------------------------------------------------------------------------


def test_example_spec_loads() -> None:
    spec = load_workflow_spec(EXAMPLE_SPEC)
    assert spec.name == "expense-approval"
    assert [step.id for step in spec.steps] == ["fetch_expenses", "summarize", "post_reimbursement"]
    assert spec.steps[2].gate is not None
    assert set(spec.tools) == {"expenses-by-employee", "spend-policy", "receipt-archive"}
    assert spec.tools["receipt-archive"].kind == "mcp_service"
    assert spec.tools["receipt-archive"].tools == ["find_receipt", "get_receipt_image"]
    assert spec.steps[0].agent == "<agent-name>"


def test_json_schema_artifact_in_sync() -> None:
    checked_in = json.loads(WORKFLOW_SPEC_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert checked_in == workflow_spec_json_schema()


def test_json_schema_accepts_example_and_rejects_bad_specs() -> None:
    import jsonschema

    from ruamel.yaml import YAML

    schema = json.loads(WORKFLOW_SPEC_SCHEMA_PATH.read_text(encoding="utf-8"))
    example = YAML(typ="safe").load(EXAMPLE_SPEC.read_text(encoding="utf-8"))
    jsonschema.validate(example, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_spec(bogus=1), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_spec(steps=[{"id": "Bad Id", "name": "x"}]), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_spec(tools={"t": {"kind": "webhook"}}), schema)


# ---------------------------------------------------------------------------
# 2. Validation — every error names the field
# ---------------------------------------------------------------------------


def test_rejects_unknown_top_level_field() -> None:
    assert "bogus" in _error_text(_spec(bogus=1))


def test_rejects_unknown_step_field() -> None:
    text = _error_text(_spec(steps=[{"id": "a", "name": "A", "bogus": 1}]))
    assert "steps[0].bogus" in text


def test_rejects_unknown_gate_field() -> None:
    gate = {"decisions": ["approve"], "approvers": ["role:manager"], "reason": "r", "bogus": 1}
    text = _error_text(_spec(steps=[{"id": "a", "name": "A", "gate": gate}]))
    assert "gate" in text and "bogus" in text


def test_rejects_unknown_schema_field() -> None:
    text = _error_text(_spec(inputs={"type": "object", "bogus": 1}))
    assert "inputs.bogus" in text


def test_rejects_missing_dependency() -> None:
    steps = [
        {"id": "a", "name": "A"},
        {"id": "b", "name": "B", "depends_on": ["nope"]},
    ]
    assert "steps[1].depends_on: unknown step id(s): nope" in _error_text(_spec(steps=steps))


def test_rejects_dependency_listed_twice() -> None:
    steps = [
        {"id": "a", "name": "A"},
        {"id": "b", "name": "B", "depends_on": ["a", "a"]},
    ]
    assert "steps[1].depends_on: lists a dependency twice" in _error_text(_spec(steps=steps))


def test_rejects_cycle() -> None:
    steps = [
        {"id": "a", "name": "A", "depends_on": ["b"]},
        {"id": "b", "name": "B", "depends_on": ["a"]},
    ]
    assert "steps: dependencies form a cycle among: a, b" in _error_text(_spec(steps=steps))


def test_rejects_duplicate_step_ids() -> None:
    steps = [{"id": "a", "name": "A"}, {"id": "a", "name": "A again"}]
    assert "steps: duplicate step id(s): a" in _error_text(_spec(steps=steps))


def test_rejects_steps_not_a_list() -> None:
    assert "steps" in _error_text(_spec(steps="fetch"))


def test_rejects_depends_on_not_a_list() -> None:
    text = _error_text(_spec(steps=[{"id": "a", "name": "A", "depends_on": "b"}]))
    assert "steps[0].depends_on" in text


def test_rejects_unknown_spec_version() -> None:
    assert "spec_version must be 1, got 2" in _error_text(_spec(spec_version=2))


def test_rejects_bad_input_type() -> None:
    assert "inputs.type" in _error_text(_spec(inputs={"type": "strng"}))


def test_rejects_non_object_inputs() -> None:
    assert "inputs.type" in _error_text(_spec(inputs={"type": "string"}))


def test_rejects_required_name_not_in_properties() -> None:
    assert "inputs" in _error_text(_spec(inputs={"type": "object", "required": ["x"]}))


def test_rejects_bad_step_id() -> None:
    assert "steps[0].id" in _error_text(_spec(steps=[{"id": "Bad Id", "name": "x"}]))


def test_rejects_overlong_name_and_description() -> None:
    assert "name" in _error_text(_spec(name="n" * 81))
    assert "description" in _error_text(_spec(description="d" * 2001))


def test_rejects_empty_and_oversized_step_lists() -> None:
    assert "steps" in _error_text(_spec(steps=[]))
    steps = [{"id": f"s{i}", "name": f"S{i}"} for i in range(101)]
    assert "steps" in _error_text(_spec(steps=steps))


def test_rejects_bad_gate_decision_and_approver() -> None:
    base_gate = {"decisions": ["approve"], "approvers": ["role:manager"], "reason": "r"}
    bad_decision = {**base_gate, "decisions": ["maybe"]}
    text = _error_text(_spec(steps=[{"id": "a", "name": "A", "gate": bad_decision}]))
    assert "gate" in text and "decisions" in text
    bad_approver = {**base_gate, "approvers": ["manager"]}
    text = _error_text(_spec(steps=[{"id": "a", "name": "A", "gate": bad_approver}]))
    assert "approver 'manager' must be 'role:<name>' or 'user:<email>'" in text


def test_rejects_undeclared_step_tool() -> None:
    text = _error_text(_spec(steps=[{"id": "a", "name": "A", "tools": ["ghost"]}]))
    assert "steps[0].tools: not declared in tools: ghost" in text


def test_rejects_policy_on_unknown_step() -> None:
    policies = {"p1": {"effect": "ask", "steps": ["ghost"], "reason": "r"}}
    assert "policies.p1.steps: unknown step id(s): ghost" in _error_text(_spec(policies=policies))


def test_tool_locator_matches_kind() -> None:
    text = _error_text(_spec(tools={"t": {"kind": "uc_function"}}))
    assert "kind 'uc_function' requires 'name'" in text
    text = _error_text(_spec(tools={"t": {"kind": "genie_space", "name": "x.y.z"}}))
    assert "requires 'space_id'" in text
    text = _error_text(_spec(tools={"t": {"kind": "genie_space", "space_id": "s", "name": "x"}}))
    assert "does not take: name" in text


def test_mcp_service_tool_accepted() -> None:
    spec = parse_workflow_spec(_spec(
        tools={"svc": {"kind": "mcp_service", "name": "cat.sch.svc"}},
        steps=[{"id": "a", "name": "A", "tools": ["svc"]}],
    ))
    tool = spec.tools["svc"]
    assert tool.kind == "mcp_service" and tool.name == "cat.sch.svc" and tool.tools is None


def test_mcp_service_tool_allowlist_accepted() -> None:
    spec = parse_workflow_spec(_spec(
        tools={"svc": {"kind": "mcp_service", "name": "cat.sch.svc", "tools": ["search", "fetch"]}},
    ))
    assert spec.tools["svc"].tools == ["search", "fetch"]


def test_mcp_service_rejects_malformed_name() -> None:
    for bad in ("cat.sch", "a.b.c.d", "cat..svc"):
        text = _error_text(_spec(tools={"svc": {"kind": "mcp_service", "name": bad}}))
        assert "tools.svc" in text
        assert f"name {bad!r} must be a three-part UC name (catalog.schema.service)" in text


def test_mcp_service_locator_rules() -> None:
    text = _error_text(_spec(tools={"t": {"kind": "mcp_service"}}))
    assert "kind 'mcp_service' requires 'name'" in text
    text = _error_text(_spec(tools={"t": {"kind": "mcp_service", "name": "a.b.c", "space_id": "s"}}))
    assert "does not take: space_id" in text
    text = _error_text(_spec(tools={"t": {"kind": "uc_function", "name": "a.b.c", "tools": ["x"]}}))
    assert "kind 'uc_function' does not take: tools" in text


def test_rejects_unknown_tool_kind() -> None:
    text = _error_text(_spec(tools={"t": {"kind": "webhook", "name": "a.b.c"}}))
    assert "tools.t.kind" in text and "got 'webhook'" in text


def test_step_agent_reference_accepted() -> None:
    spec = parse_workflow_spec(_spec(steps=[{"id": "a", "name": "A", "agent": "expense-runner"}]))
    assert spec.steps[0].agent == "expense-runner"


def test_step_agent_rejects_empty_name() -> None:
    text = _error_text(_spec(steps=[{"id": "a", "name": "A", "agent": ""}]))
    assert "steps[0].agent" in text


def test_validation_collects_multiple_errors() -> None:
    steps = [
        {"id": "a", "name": "A", "depends_on": ["ghost"]},
        {"id": "a", "name": "A2"},
    ]
    text = _error_text(_spec(steps=steps))
    assert "duplicate step id(s): a" in text
    assert "unknown step id(s): ghost" in text


def test_load_rejects_missing_file_and_bad_yaml(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_workflow_spec(tmp_path / "nope.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("steps: [unclosed", encoding="utf-8")
    with pytest.raises(WorkflowSpecError, match="invalid YAML"):
        load_workflow_spec(bad)


# ---------------------------------------------------------------------------
# 3. Compilation and the unsupported-field report
# ---------------------------------------------------------------------------


def _compile_report(spec_path: Path) -> dict[str, Any]:
    result = compile_workflow(load_workflow_spec(spec_path))
    return {
        "payload": result.payload,
        "unsupported": [{"path": f.path, "reason": f.reason} for f in result.unsupported],
    }


def test_compile_matches_checked_in_output() -> None:
    recorded = json.loads(EXAMPLE_COMPILED.read_text(encoding="utf-8"))
    assert _compile_report(EXAMPLE_SPEC) == recorded


def test_compile_reports_every_unsupported_field() -> None:
    spec = parse_workflow_spec(_spec(
        identity={"mode": "per_hop_obo"},
        inputs={"type": "object", "properties": {"q": {"type": "string"}}},
        outputs={"type": "object", "properties": {"a": {"type": "string"}}},
        tools={"t": {"kind": "python", "entrypoint": "mod:fn"}},
        policies={"p": {"effect": "deny", "steps": ["only"], "reason": "r"}},
        steps=[{
            "id": "only",
            "name": "Only",
            "tools": ["t"],
            "gate": {"decisions": ["approve", "deny"], "approvers": ["role:manager"], "reason": "r"},
            "output": {"type": "object"},
            "agent": "expense-runner",
        }],
    ))
    result = compile_workflow(spec)
    assert [f.path for f in result.unsupported] == [
        "identity.mode",
        "inputs",
        "outputs",
        "tools.t",
        "policies.p",
        "steps[0].tools",
        "steps[0].gate",
        "steps[0].output",
        "steps[0].agent",
    ]
    assert all(f.reason for f in result.unsupported)


def test_compile_session_owner_identity_is_not_a_gap() -> None:
    spec = parse_workflow_spec(_spec(identity={"mode": "session_owner"}))
    result = compile_workflow(spec)
    assert result.unsupported == []


def test_compile_payload_has_only_platform_fields() -> None:
    result = compile_workflow(load_workflow_spec(EXAMPLE_SPEC))
    assert set(result.payload) == {"name", "description", "steps"}
    for step in result.payload["steps"]:
        assert set(step) == {"id", "name", "goal", "depends_on"}


def test_compile_rejects_oversized_plan() -> None:
    spec = parse_workflow_spec(_spec(steps=[{
        "id": "big",
        "name": "Big",
        "goal": "x" * PLAN_MAX_RAW_BYTES,
    }]))
    with pytest.raises(WorkflowSpecError, match="bytes"):
        compile_workflow(spec)


def test_parse_saved_workflow_recorded_server_object() -> None:
    """Read-back of a recorded `GET /v1/workflows/{id}` object (placeholder ids)."""
    recorded = json.loads(SERVER_OBJECT_FIXTURE.read_text(encoding="utf-8"))
    view = parse_saved_workflow(recorded)
    assert view.name == "expense-approval"
    assert [step.id for step in view.steps] == ["fetch_expenses", "summarize", "post_reimbursement"]
    assert view.steps[2].depends_on == ["summarize"]


def test_parse_saved_workflow_rejects_platform_violations() -> None:
    with pytest.raises(WorkflowSpecError, match="unknown fields: nope"):
        parse_saved_workflow({"name": "n", "description": "d", "steps": [], "nope": 1})
    with pytest.raises(WorkflowSpecError, match=r"steps\[0\] has unknown fields: bogus"):
        parse_saved_workflow({
            "name": "n",
            "description": "d",
            "steps": [{"id": "a", "name": "A", "bogus": 1}],
        })
    with pytest.raises(WorkflowSpecError, match="depends on steps not in the workflow: ghost"):
        parse_saved_workflow({
            "name": "n",
            "description": "d",
            "steps": [{"id": "a", "name": "A", "depends_on": ["ghost"]}],
        })
    with pytest.raises(WorkflowSpecError, match="cycle among: a, b"):
        parse_saved_workflow({
            "name": "n",
            "description": "d",
            "steps": [
                {"id": "a", "name": "A", "depends_on": ["b"]},
                {"id": "b", "name": "B", "depends_on": ["a"]},
            ],
        })


# ---------------------------------------------------------------------------
# 4. Round-trip: compile, read back, compare the platform-supported view
# ---------------------------------------------------------------------------


def test_round_trip_example() -> None:
    spec = load_workflow_spec(EXAMPLE_SPEC)
    payload = compile_workflow(spec).payload
    assert parse_saved_workflow(payload) == platform_view(spec)


def test_round_trip_recorded_server_object() -> None:
    """What the server stores and returns preserves the platform view too."""
    spec = load_workflow_spec(EXAMPLE_SPEC)
    recorded = json.loads(SERVER_OBJECT_FIXTURE.read_text(encoding="utf-8"))
    assert parse_saved_workflow(recorded) == platform_view(spec)


def test_round_trip_normalization() -> None:
    """Platform one-line normalization (whitespace collapse) survives read-back."""
    spec = parse_workflow_spec(_spec(
        name="two  spaces",
        steps=[{"id": "a", "name": "  Padded   Name "}],
    ))
    view = parse_saved_workflow(compile_workflow(spec).payload)
    assert view == platform_view(spec)
    assert view.name == "two spaces"
    assert view.steps[0].name == "Padded Name"
    assert view.steps[0].goal is None


# ---------------------------------------------------------------------------
# 5. CLI dry-run (offline)
# ---------------------------------------------------------------------------


def test_cli_validate() -> None:
    result = CliRunner().invoke(main, ["workflow", "validate", str(EXAMPLE_SPEC)])
    assert result.exit_code == 0
    assert "valid: expense-approval (3 steps)" in result.output


def test_cli_validate_rejects_invalid_spec(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("spec_version: 1\nname: x\ndescription: d\nbogus: 1\n"
                   "steps: [{id: a, name: A}]\n", encoding="utf-8")
    result = CliRunner().invoke(main, ["workflow", "validate", str(bad)])
    assert result.exit_code != 0
    assert "bogus" in result.output


def test_cli_compile_prints_payload_and_gaps() -> None:
    result = CliRunner().invoke(main, ["workflow", "compile", str(EXAMPLE_SPEC)])
    assert result.exit_code == 0
    report = json.loads(result.output)
    assert report["payload"]["name"] == "expense-approval"
    assert len(report["payload"]["steps"]) == 3
    paths = [entry["path"] for entry in report["unsupported"]]
    assert "steps[2].gate" in paths and "policies.reimbursement-needs-approval" in paths


def test_cli_compile_output_writes_payload(tmp_path: Path) -> None:
    out = tmp_path / "payload.json"
    result = CliRunner().invoke(
        main, ["workflow", "compile", str(EXAMPLE_SPEC), "--output", str(out)]
    )
    assert result.exit_code == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written == json.loads(result.output)["payload"]
