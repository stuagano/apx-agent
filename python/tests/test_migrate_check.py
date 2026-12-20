"""Tests for apx-agent migrate check (#1519).

Every fixture is synthetic: the plans are hand-built plan-format-version-1
dicts shaped like `migrate plan` output, and the projects are tiny scaffolds
written into tmp_path. Everything is offline — the check reads local files
only and never builds a workspace client or touches the project it checks.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from apx_agent._doctor import Status
from apx_agent.cli import main
from apx_agent.migrate.check import ACCEPTED_FILENAME, check_migrated_project

AGENT_TOML = """\
schema_version = 1

[agent]
framework = "langgraph"
server = "agentbricks"

[[tools]]
id = "lookup_order_tool"
auth = "user"
source = { kind = "uc_function", function = "main.orders.lookup_order" }

[[tools]]
id = "billing_genie"
auth = "user"
[tools.source]
kind = "genie_agent"
space_id = "synthetic-space-id"

[auth.user]
required = true
additional_api_scopes = ["sql", "genie"]
"""

AGENT_PY = '''\
"""Migrated support agent (synthetic fixture)."""


def lookup_order_tool(order_id: str) -> str:
    """Look up one order."""
    return f"order {order_id}"


agent_instructions = "Route billing to billing_genie and orders to lookup_order_tool."
'''

PYPROJECT = """\
[project]
name = "support-agent"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
    "apx-agent[agentbricks]",
    "databricks-agentbricks[langgraph]>=0.9.0,<0.14",
]
"""


def _mapped_tool(
    tool_id: str = "lookup_order",
    new: str = "lookup_order_tool",
    target: dict[str, Any] | None = None,
    blockers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "source_tool_id": tool_id,
        "source_tool_type": "uc_function",
        "source_name": f"supervisor-agents/sup-1/tools/{tool_id}",
        "description": f"{tool_id} description",
        "new_tool_name": new,
        "target": target
        if target is not None
        else {"kind": "uc_function", "function": "main.orders.lookup_order"},
        "blockers": blockers if blockers is not None else [],
    }


def _blocked_tool(tool_id: str = "orders_table") -> dict[str, Any]:
    return {
        "source_tool_id": tool_id,
        "source_tool_type": "table",
        "source_name": f"supervisor-agents/sup-1/tools/{tool_id}",
        "description": f"{tool_id} description",
        "blockers": [
            {
                "source_tool_id": tool_id,
                "source_tool_type": "table",
                "reason": f"table {tool_id!r} has no automatic mapping; decide the binding by hand",
            }
        ],
    }


def _plan(tools: list[dict[str, Any]], version: Any = 1) -> dict[str, Any]:
    return {
        "plan_format_version": version,
        "source_export": {"kind": "supervisor_agent", "format_version": 1},
        "agent": {
            "name": "sup-1",
            "display_name": "Support supervisor",
            "description": "Routes to billing.",
            "instructions": "Route billing to billing_genie and orders to lookup_order_tool.",
        },
        "tools": tools,
        "blockers": [b for row in tools for b in row["blockers"]],
    }


def _project(tmp_path: Path, *, agent_toml: str = AGENT_TOML, agent_py: str | None = AGENT_PY,
             pyproject: str = PYPROJECT) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / "agent.toml").write_text(agent_toml)
    if agent_py is not None:
        (project / "agent.py").write_text(agent_py)
    (project / "pyproject.toml").write_text(pyproject)
    return project


def _write_plan(project: Path, tools: list[dict[str, Any]], *, version: Any = 1,
                name: str = "mapping.json", in_project: bool = True) -> Path:
    path = (project if in_project else project.parent) / name
    path.write_text(json.dumps(_plan(tools, version), indent=2))
    return path


def _details(findings: list[Any]) -> list[str]:
    return [c.detail for c in findings]


def _fails(findings: list[Any]) -> list[str]:
    return [c.detail for c in findings if c.status is Status.FAIL]


def _warns(findings: list[Any]) -> list[str]:
    return [c.detail for c in findings if c.status is Status.WARN]


# ---------------------------------------------------------------------------
# The passing project
# ---------------------------------------------------------------------------

def test_passing_project_has_no_failures(tmp_path: Path) -> None:
    project = _project(tmp_path)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert _fails(findings) == []
    details = _details(findings)
    assert any("lookup_order_tool: bound" in d for d in details)
    assert any("instructions use the new tool ids" in d for d in details)
    assert any("auth scopes set: sql" in d for d in details)
    assert any("version pin present" in d for d in details)
    # Parity was not provided: a WARN, never a failure.
    assert any(d == "no parity results provided" for d in _warns(findings))


def test_check_reports_each_check_kind_once(tmp_path: Path) -> None:
    project = _project(tmp_path)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    names = {c.name for c in findings}
    assert {"tool", "instructions", "auth", "version pin", "parity"} <= names


# ---------------------------------------------------------------------------
# Tool binding
# ---------------------------------------------------------------------------

def _unbound_project(tmp_path: Path) -> Path:
    return _project(
        tmp_path,
        agent_toml=AGENT_TOML.replace('id = "lookup_order_tool"\n', "").replace(
            'source = { kind = "uc_function", function = "main.orders.lookup_order" }\n', ""
        ),
        agent_py=agent_py_without_tool(),
    )


def test_unbound_tool_fails(tmp_path: Path) -> None:
    project = _unbound_project(tmp_path)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any("not bound in the project: lookup_order_tool" in d for d in _fails(findings))


def agent_py_without_tool() -> str:
    return 'agent_instructions = "Route billing to billing_genie."\n'


def test_tool_bound_only_in_agent_py_passes(tmp_path: Path) -> None:
    toml = "\n".join(
        line for line in AGENT_TOML.splitlines()
        if not line.startswith('id = "lookup_order_tool"')
        and 'kind = "uc_function"' not in line
    ) + "\n"
    project = _project(tmp_path, agent_toml=toml)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert not any("not bound" in d for d in _fails(findings))


def test_document_tools_row_binds_every_generated_name(tmp_path: Path) -> None:
    target = {
        "kind": "document_tools",
        "genie_agent": {"grounding_rules": ["Cite the contract."], "volumes": ["main.volumes.contracts"]},
        "vector_search_tools": [
            {"name": "billing_ka_handbook_idx", "index_name": "main.default.handbook_idx",
             "grounding_rules": ["Answer from the handbook."]}
        ],
    }
    row = _mapped_tool("billing-ka", "billing_ka_genie", target=target)
    toml = AGENT_TOML.replace(
        'additional_api_scopes = ["sql", "genie"]', 'additional_api_scopes = ["genie", "vector-search"]'
    ).replace('id = "lookup_order_tool"', 'id = "billing_ka_genie"').replace(
        'id = "billing_genie"', 'id = "billing_ka_handbook_idx"'
    )
    project = _project(tmp_path, agent_toml=toml)
    findings = check_migrated_project(project, _write_plan(project, [row]))
    assert _fails(findings) == []
    assert any("auth scopes set: genie, vector-search" in d for d in _details(findings))


def test_mapped_tool_with_pending_blocker_is_warn_not_fail(tmp_path: Path) -> None:
    row = _mapped_tool(
        blockers=[{"source_tool_id": "lookup_order", "source_tool_type": "uc_function",
                   "reason": "the Genie Agent needs a SQL warehouse; pass --warehouse"}],
    )
    project = _project(tmp_path)
    findings = check_migrated_project(project, _write_plan(project, [row]))
    assert _fails(findings) == []
    assert any("pending decision — the Genie Agent needs a SQL warehouse" in d
               for d in _warns(findings))


# ---------------------------------------------------------------------------
# Unmapped tools and their explicit acceptance
# ---------------------------------------------------------------------------

def test_unmapped_tool_fails_until_accepted(tmp_path: Path) -> None:
    project = _project(tmp_path)
    findings = check_migrated_project(
        project, _write_plan(project, [_mapped_tool(), _blocked_tool()])
    )
    assert any("orders_table: unmapped" in d for d in _fails(findings))


def test_accepted_unmapped_tool_is_a_warn(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / ACCEPTED_FILENAME).write_text(json.dumps(
        {"accepted": [{"source_tool_id": "orders_table", "reason": "kept as a hand-written SQL tool"}]}
    ))
    findings = check_migrated_project(
        project, _write_plan(project, [_mapped_tool(), _blocked_tool()])
    )
    assert _fails(findings) == []
    assert any(
        "orders_table: unmapped; accepted by decision" in d
        and "kept as a hand-written SQL tool" in d
        for d in _warns(findings)
    )


def test_accepted_file_accepts_a_bare_list_of_ids(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / ACCEPTED_FILENAME).write_text(json.dumps({"accepted": ["orders_table"]}))
    findings = check_migrated_project(
        project, _write_plan(project, [_mapped_tool(), _blocked_tool()])
    )
    assert _fails(findings) == []


def test_malformed_accepted_file_fails(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / ACCEPTED_FILENAME).write_text("{not json")
    findings = check_migrated_project(
        project, _write_plan(project, [_mapped_tool(), _blocked_tool()])
    )
    assert any(f"{ACCEPTED_FILENAME} does not parse" in d for d in _fails(findings))


# ---------------------------------------------------------------------------
# Instructions
# ---------------------------------------------------------------------------

def test_old_tool_id_in_instructions_fails(tmp_path: Path) -> None:
    project = _project(tmp_path, agent_py=(
        'agent_instructions = "Route billing to billing_genie and orders to lookup_order."\n'
    ))
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any(
        "instructions still reference 'lookup_order' instead of 'lookup_order_tool'" in d
        for d in _fails(findings)
    )


def test_old_source_resource_name_in_instructions_fails(tmp_path: Path) -> None:
    project = _project(tmp_path, agent_py=(
        'agent_instructions = "Ask supervisor-agents/sup-1/tools/lookup_order for orders."\n'
    ))
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any("still reference" in d and "supervisor-agents/sup-1/tools/lookup_order" in d
               for d in _fails(findings))


def test_old_name_inside_a_longer_identifier_is_not_a_hit(tmp_path: Path) -> None:
    project = _project(tmp_path, agent_py=(
        'agent_instructions = "Route orders to lookup_order_tool."\n'
    ))
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert not any("still reference" in d for d in _fails(findings))


def test_instructions_never_mentioning_the_new_tool_is_a_warn(tmp_path: Path) -> None:
    project = _project(tmp_path, agent_py=(
        'agent_instructions = "Route billing to billing_genie."\n'
    ))
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert _fails(findings) == []
    assert any("instructions never mention 'lookup_order_tool'" in d for d in _warns(findings))


def test_missing_agent_py_warns(tmp_path: Path) -> None:
    project = _project(tmp_path, agent_py=None)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any("no agent.py in the project; instructions not checked" in d
               for d in _warns(findings))


# ---------------------------------------------------------------------------
# Auth scopes
# ---------------------------------------------------------------------------

def test_missing_scope_fails(tmp_path: Path) -> None:
    genie = _mapped_tool(
        "billing-space", "billing_genie",
        target={"kind": "genie_space", "space_id": "synthetic-space-id"},
    )
    toml = AGENT_TOML.replace('additional_api_scopes = ["sql", "genie"]',
                              'additional_api_scopes = ["sql"]')
    project = _project(tmp_path, agent_toml=toml)
    findings = check_migrated_project(project, _write_plan(project, [genie]))
    assert any("user API scopes not declared: genie" in d for d in _fails(findings))


def test_required_false_fails(tmp_path: Path) -> None:
    toml = AGENT_TOML.replace("required = true", "required = false")
    project = _project(tmp_path, agent_toml=toml)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any("[auth.user] required is not true" in d for d in _fails(findings))


def test_no_agent_toml_fails(tmp_path: Path) -> None:
    project = _project(tmp_path, agent_toml="")
    (project / "agent.toml").unlink()
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any("no agent.toml in the project" in d for d in _fails(findings))


def test_plan_needing_no_scopes_passes_auth(tmp_path: Path) -> None:
    toml = AGENT_TOML.replace('additional_api_scopes = ["sql", "genie"]',
                              'additional_api_scopes = []')
    project = _project(tmp_path, agent_toml=toml)
    findings = check_migrated_project(project, _write_plan(project, []))
    assert any("no user API scopes needed by the plan" in d for d in _details(findings))


# ---------------------------------------------------------------------------
# Version pin
# ---------------------------------------------------------------------------

def test_unpinned_dependency_fails(tmp_path: Path) -> None:
    pyproject = PYPROJECT.replace('"databricks-agentbricks[langgraph]>=0.9.0,<0.14"',
                                  '"databricks-agentbricks[langgraph]"')
    project = _project(tmp_path, pyproject=pyproject)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any("not version-pinned" in d for d in _fails(findings))


def test_missing_agentbricks_dependency_fails(tmp_path: Path) -> None:
    pyproject = PYPROJECT.replace('    "databricks-agentbricks[langgraph]>=0.9.0,<0.14",\n', "")
    project = _project(tmp_path, pyproject=pyproject)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any("no databricks-agentbricks dependency" in d for d in _fails(findings))


def test_missing_pyproject_fails(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / "pyproject.toml").unlink()
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]))
    assert any("no pyproject.toml in the project" in d for d in _fails(findings))


# ---------------------------------------------------------------------------
# The plan itself
# ---------------------------------------------------------------------------

def test_unsupported_plan_version_fails_clearly(tmp_path: Path) -> None:
    project = _project(tmp_path)
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()], version=2))
    assert any("plan format version 2; this apx-agent reads version 1" in d
               for d in _fails(findings))


def test_plan_without_format_version_fails(tmp_path: Path) -> None:
    project = _project(tmp_path)
    path = project.parent / "mapping.json"
    path.write_text(json.dumps({"tools": []}))
    findings = check_migrated_project(project, path)
    assert any("has no plan_format_version" in d for d in _fails(findings))


def test_missing_plan_fails(tmp_path: Path) -> None:
    project = _project(tmp_path)
    findings = check_migrated_project(project)
    assert any("cannot read" in d for d in _fails(findings))


def test_plan_outside_the_project_is_read(tmp_path: Path) -> None:
    project = _project(tmp_path)
    path = _write_plan(project, [_mapped_tool()], name="elsewhere.json", in_project=False)
    findings = check_migrated_project(project, path)
    assert _fails(findings) == []


# ---------------------------------------------------------------------------
# Parity (optional input)
# ---------------------------------------------------------------------------

def test_parity_pass_is_ok(tmp_path: Path) -> None:
    project = _project(tmp_path)
    parity = project.parent / "parity.json"
    parity.write_text(json.dumps({"status": "pass"}))
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]),
                                      parity_path=parity)
    assert any("parity results pass" in d for d in _details(findings))


def test_parity_failure_is_a_warn(tmp_path: Path) -> None:
    project = _project(tmp_path)
    parity = project.parent / "parity.json"
    parity.write_text(json.dumps({"status": "fail", "matched": 3, "total": 5}))
    findings = check_migrated_project(project, _write_plan(project, [_mapped_tool()]),
                                      parity_path=parity)
    assert _fails(findings) == []
    assert any("parity status 'fail'" in d for d in _warns(findings))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_check_passes_and_prints_the_summary(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_plan(project, [_mapped_tool()])
    result = CliRunner().invoke(main, ["migrate", "check", str(project)])
    assert result.exit_code == 0, result.output
    assert "migrate check: " in result.output
    assert "0 fail" in result.output


def test_cli_check_exits_1_on_failure(tmp_path: Path) -> None:
    project = _unbound_project(tmp_path)
    _write_plan(project, [_mapped_tool()])
    result = CliRunner().invoke(main, ["migrate", "check", str(project)])
    assert result.exit_code == 1, result.output
    assert "not bound in the project: lookup_order_tool" in result.output


def test_cli_check_takes_an_explicit_plan(tmp_path: Path) -> None:
    project = _project(tmp_path)
    plan = _write_plan(project, [_mapped_tool()], name="elsewhere.json")
    result = CliRunner().invoke(main, ["migrate", "check", str(project), "--plan", str(plan)])
    assert result.exit_code == 0, result.output


def test_cli_check_never_modifies_the_project(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_plan(project, [_mapped_tool()])
    before = {p.name: p.read_bytes() for p in sorted(project.iterdir())}
    CliRunner().invoke(main, ["migrate", "check", str(project)])
    after = {p.name: p.read_bytes() for p in sorted(project.iterdir())}
    assert before == after
