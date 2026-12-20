"""Tests for apx-agent migrate apply (#1518).

Library tests run `apply_plan` over a plan built by `plan_migrate` from
synthetic export dicts, into a durable scaffold generated offline; CLI tests
invoke the command over a saved mapping.json. Everything is offline — apply
takes no client object and never touches a workspace — and all fixture data
is synthetic.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from apx_agent._doctor import Status, run_checks
from apx_agent._models import AgentConfig
from apx_agent._project_gen import generate_project
from apx_agent.cli import main
from apx_agent.migrate.apply import MIGRATED_MAX_ITERATIONS, apply_plan
from apx_agent.migrate.plan import plan_migrate

SUP_ID = "sup-fixture-1"
KA_ID = "ka-fixture-1"
WAREHOUSE = "warehouse-fixture-1"
SPACE_ID = "0" * 31 + "1"  # 32-hex Genie space id shape, synthetic
PUSHED_HOST = "https://fake.cloud.databricks.com"


def _tool(tool_id: str, tool_type: str, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "tool_id": tool_id,
        "name": f"supervisor-agents/{SUP_ID}/tools/{tool_id}",
        "tool_type": tool_type,
        "description": f"{tool_id} description",
        "spec": spec,
    }


def _export(tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "format_version": 1,
        "export_kind": "supervisor_agent",
        "exported_at": "2026-01-01T00:00:00+00:00",
        "source": {
            "supervisor_agent_id": SUP_ID,
            "display_name": "Support supervisor",
            "description": "Routes to billing.",
            "instructions": "Route billing to billing-ka and orders to lookup_order.",
        },
        "tools": tools
        if tools is not None
        else [
            _tool("billing-genie", "genie_space", {"genie_space": {"space_id": SPACE_ID}}),
            _tool("lookup_order", "uc_function", {"uc_function": {"name": "main.default.lookup_order"}}),
            _tool("web_search", "databricks_web_search", {"web_search": {}}),
            _tool("billing-ka", "knowledge_assistant", {"knowledge_assistant": {"knowledge_assistant_id": KA_ID}}),
        ],
        "examples": [],
        "knowledge_assistant_sources": {
            KA_ID: {
                "sources": [
                    {
                        "id": "src-files-1",
                        "name": f"knowledge-assistants/{KA_ID}/knowledge-sources/src-files-1",
                        "display_name": "Contract PDFs",
                        "source_type": "files",
                        "files": {"workspace_dir": "/Volumes/main/default/contracts"},
                    },
                    {
                        "id": "src-index-1",
                        "name": f"knowledge-assistants/{KA_ID}/knowledge-sources/src-index-1",
                        "display_name": "Handbook index",
                        "source_type": "index",
                        "index": {
                            "index_name": "main.default.handbook_idx",
                            "text_col": "text",
                            "doc_uri_col": "doc_uri",
                        },
                    },
                ]
            }
        },
    }


def _plan(tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    plan = plan_migrate(_export(tools), warehouse_id=WAREHOUSE)
    assert plan["blockers"] == []
    return plan


def _scaffold(tmp_path: Path) -> Path:
    project = tmp_path / "migrated-agent"
    generate_project(AgentConfig(name="migrated-agent", target="durable_agent_server"), project)
    return project


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# ---------------------------------------------------------------------------


def test_apply_wires_a_supervisor_plan(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    outcome = apply_plan(_plan(), project)

    from apx_agent._agent_toml import load_agent_toml
    from databricks_agentbricks.projects.agent_project import ToolSource

    toml = load_agent_toml(project)
    assert toml is not None
    by_id = {spec.id: spec for spec in toml.tools}
    assert by_id["billing_genie"].source == ToolSource(kind="genie_agent", space_id=SPACE_ID)
    assert by_id["lookup_order"].source == ToolSource(
        kind="uc_function", function="main.default.lookup_order"
    )
    assert by_id["web_search"].source == ToolSource(kind="mcp", service="system.ai.web_search")
    assert all(spec.auth == "user" for spec in toml.tools)
    assert toml.user_auth.required is True
    assert set(toml.user_auth.additional_api_scopes) >= {"ai-gateway", "genie", "sql", "vector-search"}

    agent_py = (project / "agent.py").read_text()
    assert "from apx_agent import LlmAgent, platform_tools, vector_search_tool" in agent_py
    assert "*platform_tools('billing_genie', 'lookup_order', 'web_search')" in agent_py
    assert (
        "vector_search_tool(index_name='main.default.handbook_idx', "
        "name='handbook_index'" in agent_py
    )
    assert f"max_iterations={MIGRATED_MAX_ITERATIONS}" in agent_py
    # the plan's rewritten instructions, including the grounding section
    assert "Route billing to billing_ka and orders to lookup_order." in agent_py
    assert "## Document grounding rules" in agent_py

    genie_file = project / "genie-spaces" / "billing_ka.json"
    config = json.loads(genie_file.read_text())
    assert config["warehouse_id"] == WAREHOUSE
    assert config["serialized_space"]["data_sources"]["volumes"] == [
        {"path": "/Volumes/main/default/contracts", "description": ["Contract PDFs"]}
    ]
    assert any("genie-space push" in note for note in outcome.pending)
    assert outcome.changes


def test_apply_rerun_changes_nothing(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    plan = _plan()  # one reviewed plan, as a rerun would reuse the same mapping.json
    apply_plan(plan, project)
    before = _snapshot(project)

    outcome = apply_plan(plan, project)

    assert outcome.changes == []
    assert _snapshot(project) == before


def test_apply_preserves_toml_formatting(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    toml_path = project / "agent.toml"
    toml_path.write_text(
        "# hand-written header comment\n" + toml_path.read_text().replace(
            "[session_store]",
            "[session_store]  # hand-annotated",
        )
    )
    before = toml_path.read_text()

    apply_plan(_plan(), project)

    after = toml_path.read_text()
    # everything apply does not own survives byte-for-byte, in order
    assert after.startswith("# hand-written header comment\n")
    assert before.split("[auth.user]")[0] == after.split("[auth.user]")[0]
    assert "[session_store]  # hand-annotated" in after
    assert "required = true" in after
    assert "required = false" not in after


@pytest.mark.parametrize(
    "mangle, missing",
    [
        pytest.param(lambda p: (p / "agent.toml").unlink(), "agent.toml", id="no-agent-toml"),
        pytest.param(lambda p: (p / "agent.py").unlink(), "agent.py", id="no-agent-py"),
        pytest.param(
            lambda p: (p / "agent.py").write_text(
                "from apx_agent import LlmAgent\n\nagent = LlmAgent(\n"
                "    name='migrated-agent', tools=[], target='durable_agent_server',\n)\n"
            ),
            "spans several lines",
            id="multiline-declaration",
        ),
        pytest.param(
            lambda p: (p / "agent.toml").write_text(
                (p / "agent.toml").read_text().split("[auth.user]")[0]
            ),
            "[auth.user]",
            id="no-auth-user-section",
        ),
    ],
)
def test_missing_anchor_errors_without_partial_write(
    tmp_path: Path, mangle: Any, missing: str
) -> None:
    project = _scaffold(tmp_path)
    mangle(project)
    before = _snapshot(project)

    with pytest.raises(ValueError) as excinfo:
        apply_plan(_plan(), project)

    assert missing in str(excinfo.value)
    assert _snapshot(project) == before


def test_apply_refuses_unresolved_blockers(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    plan = plan_migrate(_export(tools=[_tool("t1", "table", {"table": {"name": "main.default.t"}})]))
    assert plan["blockers"]
    before = _snapshot(project)

    with pytest.raises(ValueError) as excinfo:
        apply_plan(plan, project)

    assert "unresolved blockers" in str(excinfo.value)
    assert "t1" in str(excinfo.value)
    assert _snapshot(project) == before


def test_apply_rejects_unsupported_plan_version(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    plan = _plan()
    plan["plan_format_version"] = 99

    with pytest.raises(ValueError) as excinfo:
        apply_plan(plan, project)

    assert "plan_format_version 99" in str(excinfo.value)


def test_apply_pending_sub_agent_then_wired(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    sub_tool = _tool("billing-sup", "supervisor_agent", {"supervisor_agent": {"display_name": "Billing"}})
    plan = plan_migrate(_export(tools=[sub_tool]))

    outcome = apply_plan(plan, project)
    assert any("nested agent" in note and "target.url" in note for note in outcome.pending)

    plan["tools"][0]["target"]["url"] = f"{PUSHED_HOST}/billing"
    outcome = apply_plan(plan, project)
    assert "sub_agents=['https://fake.cloud.databricks.com/billing']" in (
        project / "agent.py"
    ).read_text()
    assert outcome.changes


def test_apply_wires_pushed_genie_on_rerun(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    plan = _plan()  # one reviewed plan, as a rerun would reuse the same mapping.json
    apply_plan(plan, project)
    genie_file = project / "genie-spaces" / "billing_ka.json"
    config = json.loads(genie_file.read_text())
    config["deployments"] = {PUSHED_HOST: SPACE_ID}
    genie_file.write_text(json.dumps(config, indent=2) + "\n")

    outcome = apply_plan(plan, project)

    assert any("billing_ka" in change and "genie_agent" in change for change in outcome.changes)
    assert not any("genie-space push" in note for note in outcome.pending)
    from apx_agent._agent_toml import load_agent_toml

    toml = load_agent_toml(project)
    assert toml is not None
    by_id = {spec.id: spec for spec in toml.tools}
    assert by_id["billing_ka"].source.space_id == SPACE_ID
    assert "*platform_tools('billing_genie', 'billing_ka', 'lookup_order', 'web_search')" in (
        project / "agent.py"
    ).read_text()
    assert apply_plan(plan, project).changes == []


def test_apply_cli(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps(_plan()))

    result = CliRunner().invoke(main, ["migrate", "apply", str(mapping), "--project", str(project)])
    assert result.exit_code == 0, result.output
    assert "applied:" in result.output

    rerun = CliRunner().invoke(main, ["migrate", "apply", str(mapping), "--project", str(project)])
    assert rerun.exit_code == 0, rerun.output
    assert "applied:" not in rerun.output  # nothing changed; only the pending step is reminded

    mapping.write_text(json.dumps({"plan_format_version": 99}))
    broken = CliRunner().invoke(main, ["migrate", "apply", str(mapping), "--project", str(project)])
    assert broken.exit_code == 1
    assert "plan_format_version 99" in broken.output


def test_applied_project_passes_doctor_and_agentbricks_conformance(tmp_path: Path) -> None:
    project = _scaffold(tmp_path)
    apply_plan(_plan(), project)

    groups = dict(run_checks(project, online=False, durable=True))
    fails = [check for check in groups.get("Project", []) if check.status is Status.FAIL]
    assert fails == []
    agent_toml_rows = [check for check in groups.get("Project", []) if check.name == "agent.toml"]
    assert any(check.status is Status.OK for check in agent_toml_rows)
    # Durable readiness compiles and starts the applied agent locally; the
    # Request stage is a live probe (user-auth MCP tools need the workspace),
    # so only the offline stages are gated here.
    durable = {check.name: check for check in groups.get("Durable readiness", [])}
    for stage in ("Config", "Compile", "Startup"):
        assert stage in durable and durable[stage].status is Status.OK, durable

    # Agent Bricks conformance: the upstream `agentbricks doctor` reads files only.
    cli = Path(sys.executable).parent / "agentbricks"
    proc = subprocess.run(
        [str(cli), "--output", "json", "doctor", str(project)],
        capture_output=True,
        text=True,
        env={**os.environ, "AGENTBRICKS_DISABLE_AGENT_HINT": "1"},
        check=False,
    )
    report = json.loads(proc.stdout)
    assert proc.returncode == 0, report
    assert report["framework"] == "langgraph"
    statuses = {check["id"]: check["status"] for check in report["checks"]}
    assert set(statuses.values()) == {"pass"}, statuses
