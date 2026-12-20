"""Tests for apx-agent migrate plan (#1516).

Library tests run `plan_migrate` over synthetic export dicts shaped like
`migrate export-supervisor` / `migrate export-ka` output; CLI tests invoke
the command over saved export files and read the written artifacts back.
Everything is offline — the planner takes no client object and the CLI
never builds one — and all fixture data is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from apx_agent.cli import main
from apx_agent.migrate.plan import plan_migrate, render_mapping_md

SUP_ID = "sup-fixture-1"
KA_ID = "ka-fixture-1"


def _tool(tool_id: str, tool_type: str, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "tool_id": tool_id,
        "name": f"supervisor-agents/{SUP_ID}/tools/{tool_id}",
        "tool_type": tool_type,
        "description": f"{tool_id} description",
        "spec": spec,
    }


def _ka_tool() -> dict[str, Any]:
    return _tool(
        "billing-ka",
        "knowledge_assistant",
        {"knowledge_assistant": {"knowledge_assistant_id": KA_ID}},
    )


def _ka_sources() -> dict[str, Any]:
    return {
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
    }


def _supervisor_export(
    tools: list[dict[str, Any]] | None = None,
    *,
    instructions: str = "Route billing to billing-ka and orders to lookup_order.",
    ka_sources: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "format_version": 1,
        "export_kind": "supervisor_agent",
        "exported_at": "2026-01-01T00:00:00+00:00",
        "source": {
            "supervisor_agent_id": SUP_ID,
            "display_name": "Support supervisor",
            "description": "Routes to billing.",
            "instructions": instructions,
        },
        "tools": tools if tools is not None else [_ka_tool()],
        "examples": [],
        "knowledge_assistant_sources": ka_sources if ka_sources is not None else _ka_sources(),
    }


def _ka_export(sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "export_version": 1,
        "kind": "knowledge_assistant",
        "name": f"knowledge-assistants/{KA_ID}",
        "display_name": "Contract answers",
        "description": "Answers questions about contracts.",
        "instructions": "Cite the source document.",
        "endpoint_name": "ka-endpoint",
        "examples": [],
        "knowledge_sources": sources
        if sources is not None
        else [
            {
                "name": f"knowledge-assistants/{KA_ID}/knowledge-sources/ks-files",
                "display_name": "Contract PDFs",
                "kind": "files",
                "path": "/Volumes/main/default/contracts/",
            }
        ],
    }


def _blocked_types(plan: dict[str, Any]) -> dict[str | None, str]:
    return {b["source_tool_type"]: b["reason"] for b in plan["blockers"]}


# ---------------------------------------------------------------------------
# Mapping rows — one test per tool type
# ---------------------------------------------------------------------------


def test_genie_space_tool_maps_to_a_genie_space_binding() -> None:
    plan = plan_migrate(
        _supervisor_export([_tool("billing-genie", "genie_space", {"genie_space": {"space_id": "space-1"}})])
    )
    row = plan["tools"][0]
    assert row["target"] == {"kind": "genie_space", "space_id": "space-1"}
    assert row["new_tool_name"] == "billing_genie"
    assert plan["blockers"] == []


def test_genie_space_tool_falls_back_to_the_deprecated_id_field() -> None:
    plan = plan_migrate(_supervisor_export([_tool("g", "genie_space", {"genie_space": {"id": "space-2"}})]))
    assert plan["tools"][0]["target"]["space_id"] == "space-2"


def test_uc_function_tool_maps_to_a_function_binding() -> None:
    plan = plan_migrate(
        _supervisor_export([_tool("lookup_order", "uc_function", {"uc_function": {"name": "main.tools.lookup_order"}})])
    )
    row = plan["tools"][0]
    assert row["target"] == {"kind": "uc_function", "function": "main.tools.lookup_order"}
    assert row["new_tool_name"] == "lookup_order"


def test_volume_tool_maps_to_a_volume_binding_with_its_type() -> None:
    plan = plan_migrate(
        _supervisor_export(
            [_tool("docs", "volume", {"volume": {"name": "main.volumes.docs", "volume_type": "MANAGED"}})]
        )
    )
    assert plan["tools"][0]["target"] == {
        "kind": "volume",
        "volume": "main.volumes.docs",
        "volume_type": "MANAGED",
    }


def test_governed_mcp_service_tool_maps_to_an_mcp_service_binding() -> None:
    plan = plan_migrate(
        _supervisor_export([_tool("ship-mcp", "uc_mcp", {"uc_mcp": {"name": "main.services.shipping"}})])
    )
    row = plan["tools"][0]
    assert row["target"]["kind"] == "mcp_service"
    assert row["target"]["service"] == "main.services.shipping"
    assert row["target"]["spec"] == {"name": "main.services.shipping"}


def test_web_search_tool_maps_to_a_web_search_binding() -> None:
    plan = plan_migrate(
        _supervisor_export([_tool("search", "databricks_web_search", {"web_search": {"enabled": True}})])
    )
    assert plan["tools"][0]["target"]["kind"] == "web_search"


def test_legacy_web_search_alias_maps_the_same_way() -> None:
    plan = plan_migrate(_supervisor_export([_tool("search", "web_search", {"web_search": {}})]))
    assert plan["tools"][0]["target"]["kind"] == "web_search"
    assert plan["tools"][0]["source_tool_type"] == "databricks_web_search"


def test_serving_endpoint_tool_maps_to_an_endpoint_binding() -> None:
    plan = plan_migrate(
        _supervisor_export(
            [_tool("scorer", "serving_endpoint", {"serving_endpoint": {"name": "score-endpoint", "tasks": ["agent"]}})]
        )
    )
    assert plan["tools"][0]["target"] == {
        "kind": "serving_endpoint",
        "endpoint": "score-endpoint",
        "tasks": ["agent"],
    }


def test_nested_supervisor_agent_tool_maps_to_a_sub_agent_binding() -> None:
    plan = plan_migrate(
        _supervisor_export(
            [_tool("regional", "supervisor_agent", {"supervisor_agent": {"name": "supervisor-agents/sup-2"}})]
        )
    )
    row = plan["tools"][0]
    assert row["target"]["kind"] == "sub_agent"
    assert row["target"]["spec"] == {"name": "supervisor-agents/sup-2"}


def test_vector_search_index_tool_maps_to_a_vector_search_binding() -> None:
    plan = plan_migrate(
        _supervisor_export(
            [_tool("faq", "vector_search_index", {"vector_search_index": {"index_name": "main.rag.faq_idx"}})]
        )
    )
    row = plan["tools"][0]
    assert row["target"] == {"kind": "vector_search", "index_name": "main.rag.faq_idx"}
    assert row["new_tool_name"] == "faq"


def test_duplicate_tool_ids_get_unique_new_names() -> None:
    tools = [_tool("docs", "volume", {"volume": {"name": "main.volumes.a"}}),
             _tool("docs", "volume", {"volume": {"name": "main.volumes.b"}})]
    plan = plan_migrate(_supervisor_export(tools))
    names = [row["new_tool_name"] for row in plan["tools"]]
    assert names == ["docs", "docs_2"]


# ---------------------------------------------------------------------------
# Knowledge Assistant document tools (#1517 emission)
# ---------------------------------------------------------------------------


def test_ka_tool_with_files_source_emits_the_genie_agent_and_its_grounding_rules() -> None:
    plan = plan_migrate(_supervisor_export([_ka_tool()]))
    row = plan["tools"][0]
    assert row["target"]["kind"] == "document_tools"
    genie = row["target"]["genie_agent"]
    assert genie["kind"] == "genie_agent"
    assert genie["mode"] == "agent"
    # The workspace_dir of the raw KA-API source became the volume path.
    assert genie["volumes"] == ["/Volumes/main/default/contracts"]
    assert any("Answer only from" in rule for rule in genie["grounding_rules"])
    assert row["new_tool_name"] == "billing_ka"


def test_ka_tool_with_index_source_emits_a_vector_search_tool_with_grounding_rules() -> None:
    sources = _ka_sources()
    sources[KA_ID]["sources"] = [s for s in sources[KA_ID]["sources"] if s["source_type"] == "index"]
    plan = plan_migrate(_supervisor_export([_ka_tool()], ka_sources=sources))
    row = plan["tools"][0]
    tools = row["target"]["vector_search_tools"]
    assert len(tools) == 1
    assert tools[0]["kind"] == "vector_search"
    assert tools[0]["index_name"] == "main.default.handbook_idx"
    assert any("`handbook_index` tool" in rule for rule in tools[0]["grounding_rules"])
    assert row["target"]["genie_agent"] is None
    assert row["new_tool_name"] == "handbook_index"


def test_grounding_rules_are_appended_to_the_rewritten_instructions() -> None:
    plan = plan_migrate(_supervisor_export([_ka_tool()]))
    instructions = plan["agent"]["instructions"]
    assert instructions.startswith("Route billing to billing_ka and orders to lookup_order.")
    assert "## Document grounding rules" in instructions
    assert "When using `billing_ka` (the Genie Agent, Agent mode):" in instructions
    assert "Answer only from the documents under the attached volumes." in instructions


def test_ka_sources_unreadable_in_the_export_is_a_blocker() -> None:
    plan = plan_migrate(
        _supervisor_export([_ka_tool()], ka_sources={KA_ID: {"error": "knowledge sources not readable"}})
    )
    blockers = _blocked_types(plan)
    assert "knowledge_assistant" in blockers
    assert "re-export" in blockers["knowledge_assistant"]


def test_ka_sources_missing_from_the_export_is_a_blocker() -> None:
    plan = plan_migrate(_supervisor_export([_ka_tool()], ka_sources={}))
    assert plan["blockers"]


def test_file_table_ka_source_surfaces_the_document_tool_blocker() -> None:
    sources = _ka_sources()
    sources[KA_ID]["sources"] = [
        {
            "id": "src-table-1",
            "display_name": "Scanned pages",
            "source_type": "file_table",
            "file_table": {"table_name": "main.default.scans", "file_col": "content"},
        }
    ]
    plan = plan_migrate(_supervisor_export([_ka_tool()], ka_sources=sources))
    assert any("file_table source" in b["reason"] for b in plan["blockers"])


def test_managed_volume_limit_surfaces_as_a_blocker() -> None:
    from apx_agent.genie import MAX_GENIE_VOLUMES

    sources = [
        {
            "id": f"src-{n}",
            "source_type": "files",
            "files": {"workspace_dir": f"/Volumes/main/default/vol_{n}"},
        }
        for n in range(MAX_GENIE_VOLUMES + 1)
    ]
    plan = plan_migrate(_supervisor_export([_ka_tool()], ka_sources={KA_ID: {"sources": sources}}))
    assert any("at most 10" in b["reason"] for b in plan["blockers"])


def test_ka_genie_agent_without_a_warehouse_is_a_blocker() -> None:
    plan = plan_migrate(_supervisor_export([_ka_tool()]))
    assert any("pass --warehouse" in b["reason"] for b in plan["blockers"])


def test_ka_genie_agent_with_a_warehouse_has_no_warehouse_blocker() -> None:
    plan = plan_migrate(_supervisor_export([_ka_tool()]), warehouse_id="wh-1")
    assert not any("warehouse" in b["reason"] for b in plan["blockers"])
    assert plan["tools"][0]["target"]["genie_agent"]["warehouse_id"] == "wh-1"


def test_standalone_ka_export_plans_document_tools() -> None:
    plan = plan_migrate(_ka_export(), warehouse_id="wh-1")
    assert plan["source_export"] == {"kind": "knowledge_assistant", "format_version": 1}
    assert plan["agent"]["display_name"] == "Contract answers"
    assert plan["agent"]["instructions"].startswith("Cite the source document.")
    assert "## Document grounding rules" in plan["agent"]["instructions"]
    genie = plan["tools"][0]["target"]["genie_agent"]
    assert genie["volumes"] == ["/Volumes/main/default/contracts"]
    assert plan["tools"][0]["new_tool_name"] == "contract_answers"


# ---------------------------------------------------------------------------
# Blockers — one test per decision-requiring tool type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool_type", "label"),
    [
        ("uc_connection", "external MCP connection"),
        ("app", "Databricks app"),
        ("table", "table"),
        ("dashboard", "dashboard"),
        ("catalog", "UC catalog"),
        ("schema", "UC schema"),
        ("skill", "Agent Bricks skill"),
    ],
)
def test_decision_required_tool_types_block(tool_type: str, label: str) -> None:
    spec = {tool_type: {"name": f"fixture-{tool_type}"}}
    plan = plan_migrate(_supervisor_export([_tool(f"blocked-{tool_type}", tool_type, spec)]))
    blockers = _blocked_types(plan)
    assert tool_type in blockers
    assert label in blockers[tool_type]
    assert "fixture-" + tool_type in blockers[tool_type]
    assert "target" not in plan["tools"][0]


def test_legacy_blocker_aliases_block_under_their_current_type() -> None:
    plan = plan_migrate(
        _supervisor_export(
            [
                _tool("t1", "uc_table", {"uc_table": {"name": "main.default.orders"}}),
                _tool("t2", "lakeview_dashboard", {"lakeview_dashboard": {"name": "dash-1"}}),
            ]
        )
    )
    blockers = _blocked_types(plan)
    assert blockers["table"] and blockers["dashboard"]
    assert "main.default.orders" in blockers["table"]
    assert "dash-1" in blockers["dashboard"]


def test_unknown_tool_type_blocks() -> None:
    plan = plan_migrate(_supervisor_export([_tool("mystery", "quantum_entangler", {})]))
    blockers = _blocked_types(plan)
    assert "quantum_entangler" in blockers["quantum_entangler"] or "unknown tool type" in blockers["quantum_entangler"]
    assert blockers["quantum_entangler"].startswith("unknown tool type")


def test_tools_missing_their_reference_block() -> None:
    plan = plan_migrate(_supervisor_export([_tool("g", "genie_space", {"genie_space": {}})]))
    assert "genie_space" in _blocked_types(plan)


# ---------------------------------------------------------------------------
# Instruction rewriting
# ---------------------------------------------------------------------------


def test_instructions_are_rewritten_to_the_new_tool_names() -> None:
    tools = [
        _ka_tool(),
        _tool("lookup_order", "uc_function", {"uc_function": {"name": "main.tools.lookup_order"}}),
    ]
    plan = plan_migrate(_supervisor_export(tools))
    instructions = plan["agent"]["instructions"]
    assert instructions.startswith("Route billing to billing_ka and orders to lookup_order.")
    assert "billing-ka" not in instructions.split("## Document grounding rules")[0]


def test_instruction_rewriting_rewrites_the_resource_name_too() -> None:
    text = "Call supervisor-agents/sup-fixture-1/tools/lookup_order for orders."
    tools = [_tool("lookup_order", "uc_function", {"uc_function": {"name": "main.tools.lookup_order"}})]
    plan = plan_migrate(_supervisor_export(tools, instructions=text))
    assert plan["agent"]["instructions"].startswith("Call lookup_order for orders.")


def test_instruction_rewriting_leaves_ids_inside_longer_words_alone() -> None:
    text = "Use billing-ka-extra first, then billing-ka."
    plan = plan_migrate(_supervisor_export([_ka_tool()], instructions=text))
    assert "billing-ka-extra" in plan["agent"]["instructions"]
    assert "then billing_ka." in plan["agent"]["instructions"]


# ---------------------------------------------------------------------------
# Export versioning
# ---------------------------------------------------------------------------


def test_unsupported_supervisor_export_version_is_rejected_clearly() -> None:
    export = _supervisor_export()
    export["format_version"] = 2
    with pytest.raises(ValueError, match="format_version 2"):
        plan_migrate(export)


def test_unsupported_ka_export_version_is_rejected_clearly() -> None:
    export = _ka_export()
    export["export_version"] = 3
    with pytest.raises(ValueError, match="format_version 3"):
        plan_migrate(export)


def test_unrecognized_export_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="export kind"):
        plan_migrate({"format_version": 1, "export_kind": "mystery_agent"})


# ---------------------------------------------------------------------------
# mapping.md
# ---------------------------------------------------------------------------


def test_render_mapping_md_lists_rows_blockers_and_instructions() -> None:
    tools = [
        _ka_tool(),
        _tool("blocked-app", "app", {"app": {"name": "fixture-app"}}),
    ]
    plan = plan_migrate(_supervisor_export(tools), warehouse_id="wh-1")
    md = render_mapping_md(plan)
    assert "# Migration plan — Support supervisor" in md
    assert "`billing-ka`" in md
    assert "Genie Agent `billing_ka` over 1 volume(s), Agent mode" in md
    assert "**`blocked-app`** (app)" in md
    assert "## Rewritten instructions" in md
    # The md carries the instructions verbatim, grounding rules included.
    assert "## Document grounding rules" in md


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _write_export(tmp_path: Path, export: dict[str, Any]) -> Path:
    path = tmp_path / "supervisor.export.json"
    path.write_text(json.dumps(export, indent=2), encoding="utf-8")
    return path


def test_cli_plan_writes_all_three_artifacts(tmp_path: Path) -> None:
    export_path = _write_export(tmp_path, _supervisor_export())
    out_dir = tmp_path / "plan"
    result = CliRunner().invoke(
        main, ["migrate", "plan", str(export_path), "--warehouse", "wh-1", "--output-dir", str(out_dir)]
    )
    assert result.exit_code == 0, result.output
    # Read the artifacts back: they must be real, not just present.
    plan = json.loads((out_dir / "mapping.json").read_text())
    assert plan["plan_format_version"] == 1
    assert plan["agent"]["name"] == SUP_ID
    assert plan["tools"][0]["target"]["kind"] == "document_tools"
    assert plan["blockers"] == []
    md = (out_dir / "mapping.md").read_text()
    assert "## Tool mapping" in md
    assert "None — every tool is mapped." in md
    instructions = (out_dir / "instructions.md").read_text()
    assert instructions == plan["agent"]["instructions"]
    assert "## Document grounding rules" in instructions


def test_cli_plan_is_offline_and_needs_no_profile(tmp_path: Path) -> None:
    export_path = _write_export(
        tmp_path, _supervisor_export([_tool("docs", "volume", {"volume": {"name": "main.volumes.docs"}})])
    )
    out_dir = tmp_path / "plan"
    result = CliRunner().invoke(main, ["migrate", "plan", str(export_path), "--output-dir", str(out_dir)])
    assert result.exit_code == 0, result.output
    plan = json.loads((out_dir / "mapping.json").read_text())
    assert plan["blockers"] == []


def test_cli_plan_exits_2_and_names_each_blocker(tmp_path: Path) -> None:
    export_path = _write_export(
        tmp_path,
        _supervisor_export(
            [
                _tool("conn", "uc_connection", {"uc_connection": {"name": "fixture-conn"}}),
                _tool("extra", "volume", {"volume": {"name": "main.volumes.docs"}}),
            ]
        ),
    )
    out_dir = tmp_path / "plan"
    result = CliRunner().invoke(main, ["migrate", "plan", str(export_path), "--output-dir", str(out_dir)])
    assert result.exit_code == 2
    assert "1 blocker(s) need a human decision" in result.output
    assert "`conn` (uc_connection)" in result.output
    # The artifacts are still written, so a human can review and edit them.
    assert (out_dir / "mapping.json").exists()
    assert json.loads((out_dir / "mapping.json").read_text())["blockers"]


def test_cli_plan_clean_export_says_no_blockers(tmp_path: Path) -> None:
    export_path = _write_export(
        tmp_path,
        _supervisor_export([_tool("docs", "volume", {"volume": {"name": "main.volumes.docs"}})]),
    )
    out_dir = tmp_path / "plan"
    result = CliRunner().invoke(main, ["migrate", "plan", str(export_path), "--output-dir", str(out_dir)])
    assert result.exit_code == 0, result.output
    md = (out_dir / "mapping.md").read_text()
    assert "None — every tool is mapped." in md


def test_cli_plan_rejects_unreadable_file(tmp_path: Path) -> None:
    result = CliRunner().invoke(main, ["migrate", "plan", str(tmp_path / "missing.json")])
    assert result.exit_code != 0
    assert "cannot read" in result.output


def test_cli_plan_rejects_unsupported_version(tmp_path: Path) -> None:
    export = _supervisor_export()
    export["format_version"] = 2
    export_path = _write_export(tmp_path, export)
    result = CliRunner().invoke(main, ["migrate", "plan", str(export_path)])
    assert result.exit_code != 0
    assert "format_version 2" in result.output


def test_cli_plan_passes_warehouse_to_the_generated_genie_agent(tmp_path: Path) -> None:
    export_path = _write_export(tmp_path, _supervisor_export([_ka_tool()]))
    out_dir = tmp_path / "plan"
    result = CliRunner().invoke(
        main, ["migrate", "plan", str(export_path), "--warehouse", "wh-9", "--output-dir", str(out_dir)]
    )
    assert result.exit_code == 0, result.output
    plan = json.loads((out_dir / "mapping.json").read_text())
    genie = plan["tools"][0]["target"]["genie_agent"]
    assert genie["warehouse_id"] == "wh-9"
    assert not any("warehouse" in b["reason"] for b in plan["blockers"])
