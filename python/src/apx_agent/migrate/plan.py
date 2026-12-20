"""Offline planning of a migrate export into a reviewable tool mapping (#1516).

Reads a normalized export (``migrate export-supervisor`` or
``migrate export-ka``, format version 1) and maps every source tool to an
apx-agent or Agent Bricks binding, plus instructions rewritten to the new
tool ids. Everything runs on the export dict alone — no client object, no
network — so a plan can be reviewed, edited and rerun anywhere.

Tool types with no automatic mapping (external MCP connections, apps,
tables, dashboards, and any type this module does not know) become
blockers: the plan names each one and ``migrate plan`` exits 2, so a human
decides instead of the planner guessing.

Knowledge Assistant tools (and standalone Knowledge Assistant exports) are
planned with :func:`apx_agent.migrate.ka_tools.plan_document_tools`, which
generates the document tools that replace the assistant — one Genie Agent
over the same volumes in Agent mode for files sources, a Vector Search tool
per index source — each with grounding rules (#1517). The plan format this
module writes is documented in ``docs/design/migrate-plan-format.md``.
"""

from __future__ import annotations

import re
from typing import Any

from .._tool_slug import _slug
from .ka_tools import plan_document_tools

PLAN_FORMAT_VERSION = 1

SUPPORTED_EXPORT_VERSION = 1

# Legacy tool_type spellings the API still accepts, normalized to the
# current ones (databricks/sdk/service/supervisoragents.py, Tool).
_LEGACY_TOOL_TYPES = {
    "web_search": "databricks_web_search",
    "uc_table": "table",
    "lakeview_dashboard": "dashboard",
}

# Tool types nothing can be mapped for automatically: each needs a human
# decision, surfaced as a blocker that makes `migrate plan` exit 2.
_BLOCKER_TYPES = {
    "uc_connection": "external MCP connection",
    "app": "Databricks app",
    "table": "table",
    "dashboard": "dashboard",
    "catalog": "UC catalog",
    "schema": "UC schema",
    "skill": "Agent Bricks skill",
}

_SIMPLE_TARGETS = {
    # tool_type -> (target kind, spec key, target field names to read from the spec)
    "genie_space": ("genie_space", "genie_space", {"space_id": ("space_id", "id")}),
    "uc_function": ("uc_function", "uc_function", {"function": ("name",)}),
    "volume": ("volume", "volume", {"volume": ("name",), "volume_type": ("volume_type",)}),
    "serving_endpoint": (
        "serving_endpoint",
        "serving_endpoint",
        {"endpoint": ("name",), "tasks": ("tasks",)},
    ),
}


def plan_migrate(export: dict[str, Any], *, warehouse_id: str | None = None) -> dict[str, Any]:
    """Map a migrate export dict to the plan: bindings, rewritten instructions, blockers.

    ``export`` is a ``migrate export-supervisor`` or ``migrate export-ka``
    dict. Purely offline: reads the dict, calls nothing. Returns the plan
    dict (``plan_format_version`` 1, see docs/design/migrate-plan-format.md).
    ``blockers`` lists every tool that needs a human decision; the CLI exits
    2 when it is non-empty.
    """
    kind = export.get("export_kind") or export.get("kind")
    version = export.get("format_version", export.get("export_version"))
    if kind == "supervisor_agent":
        return _plan_supervisor(export, version, warehouse_id)
    if kind == "knowledge_assistant":
        return _plan_ka(export, version, warehouse_id)
    raise ValueError(
        f"unsupported export: expected a `migrate export-supervisor` or `migrate export-ka` "
        f"dict, got export kind {kind!r}"
    )


def _check_version(version: Any, kind: str) -> None:
    if version != SUPPORTED_EXPORT_VERSION:
        raise ValueError(
            f"unsupported {kind} export format_version {version!r}: this apx-agent reads "
            f"format_version {SUPPORTED_EXPORT_VERSION}; re-export or upgrade to plan it"
        )


def _plan_supervisor(export: dict[str, Any], version: Any, warehouse_id: str | None) -> dict[str, Any]:
    _check_version(version, "supervisor_agent")
    source = export.get("source") or {}
    tools = [_plan_tool(tool, export, warehouse_id) for tool in export.get("tools") or []]
    _dedupe_names(tools)
    instructions = _rewrite_instructions(str(source.get("instructions") or ""), tools)
    instructions += _grounding_block(tools)
    return {
        "plan_format_version": PLAN_FORMAT_VERSION,
        "source_export": {"kind": "supervisor_agent", "format_version": version},
        "agent": {
            "name": source.get("supervisor_agent_id"),
            "display_name": source.get("display_name"),
            "description": source.get("description"),
            "instructions": instructions,
        },
        "tools": tools,
        "blockers": [blocker for row in tools for blocker in row["blockers"]],
    }


def _plan_ka(export: dict[str, Any], version: Any, warehouse_id: str | None) -> dict[str, Any]:
    _check_version(version, "knowledge_assistant")
    supervisor_tool = (export.get("supervisor") or {}).get("tool_id")
    tool_id = supervisor_tool or export.get("name")
    row = _plan_knowledge_assistant(
        {
            "tool_id": tool_id,
            "tool_type": "knowledge_assistant",
            "name": supervisor_tool,
            "description": export.get("description"),
            "spec": {"knowledge_assistant": {"knowledge_assistant_id": export.get("name")}},
        },
        ka_export=export,
        warehouse_id=warehouse_id,
    )
    tools = [row]
    instructions = str(export.get("instructions") or "") + _grounding_block(tools)
    return {
        "plan_format_version": PLAN_FORMAT_VERSION,
        "source_export": {"kind": "knowledge_assistant", "format_version": version},
        "agent": {
            "name": export.get("name"),
            "display_name": export.get("display_name"),
            "description": export.get("description"),
            "instructions": instructions,
        },
        "tools": tools,
        "blockers": row["blockers"],
    }


def _plan_tool(tool: dict[str, Any], export: dict[str, Any], warehouse_id: str | None) -> dict[str, Any]:
    """One mapping row for one exported tool; blockers ride on the row."""
    raw_type = tool.get("tool_type")
    tool_type: Any = _LEGACY_TOOL_TYPES.get(raw_type, raw_type) if isinstance(raw_type, str) else raw_type
    row: dict[str, Any] = {
        "source_tool_id": tool.get("tool_id"),
        "source_tool_type": tool_type,
        "source_name": tool.get("name"),
        "description": tool.get("description"),
        "blockers": [],
    }
    spec = tool.get("spec") or {}
    if tool_type == "knowledge_assistant":
        ka_id = (spec.get("knowledge_assistant") or {}).get("knowledge_assistant_id")
        return _plan_knowledge_assistant(
            tool,
            ka_export=_ka_export_from_supervisor(export, ka_id, row),
            warehouse_id=warehouse_id,
        )
    if tool_type in _SIMPLE_TARGETS:
        kind, spec_key, fields = _SIMPLE_TARGETS[tool_type]
        type_spec = spec.get(spec_key) or {}
        target: dict[str, Any] = {"kind": kind}
        for field, keys in fields.items():
            for key in keys:
                if type_spec.get(key) is not None:
                    target[field] = type_spec[key]
                    break
        if len(target) == 1:
            return _block(row, f"{tool_type} tool carries no {spec_key} reference; cannot wire it")
        row["target"] = target
        row["new_tool_name"] = _row_name(tool)
        return row
    if tool_type == "uc_mcp":
        service_spec = spec.get("uc_mcp") or {}
        service = next(
            (service_spec[key] for key in ("name", "service_name", "service") if service_spec.get(key)),
            None,
        )
        row["target"] = {"kind": "mcp_service", "service": service, "spec": service_spec}
        row["new_tool_name"] = _row_name(tool)
        return row
    if tool_type == "databricks_web_search":
        row["target"] = {"kind": "web_search", "spec": spec.get("web_search")}
        row["new_tool_name"] = _row_name(tool)
        return row
    if tool_type == "supervisor_agent":
        row["target"] = {"kind": "sub_agent", "spec": spec.get("supervisor_agent")}
        row["new_tool_name"] = _row_name(tool)
        return row
    if tool_type == "vector_search_index":
        index_spec = spec.get("vector_search_index") or {}
        index_name = next(
            (index_spec[key] for key in ("index_name", "name") if index_spec.get(key)),
            None,
        )
        if index_name is None:
            return _block(row, "vector_search_index tool carries no index name; cannot wire it")
        row["target"] = {"kind": "vector_search", "index_name": index_name}
        row["new_tool_name"] = _row_name(tool)
        return row
    if tool_type in _BLOCKER_TYPES:
        return _block(
            row,
            f"{_BLOCKER_TYPES[tool_type]} {_spec_label(tool)!r} has no automatic mapping; "
            "decide the binding by hand",
        )
    return _block(row, f"unknown tool type {tool_type!r} has no automatic mapping; decide the binding")


def _plan_knowledge_assistant(
    tool: dict[str, Any],
    *,
    ka_export: dict[str, Any] | None,
    warehouse_id: str | None,
) -> dict[str, Any]:
    """Emit the generated document tools for one Knowledge Assistant tool (#1517)."""
    row: dict[str, Any] = {
        "source_tool_id": tool.get("tool_id"),
        "source_tool_type": "knowledge_assistant",
        "source_name": tool.get("name"),
        "description": tool.get("description"),
        "blockers": [],
    }
    if ka_export is None:
        return _block(
            row,
            f"Knowledge Assistant tool {row['source_tool_id']!r}: its knowledge sources were "
            "not captured readably in the export; re-export to plan its document tools",
        )
    generated = plan_document_tools(ka_export, warehouse_id=warehouse_id)
    genie = generated["genie_space"]
    display = ka_export.get("display_name") or row["source_tool_id"]
    genie_name = _slug(str(display), "genie")
    vector_tools = generated["vector_search_tools"]
    row["target"] = {"kind": "document_tools", "genie_agent": genie, "vector_search_tools": vector_tools}
    row["new_tool_name"] = genie_name if genie is not None else (
        vector_tools[0]["name"] if vector_tools else genie_name
    )
    reasons = list(generated["blockers"])
    if genie is not None and not warehouse_id:
        reasons.append(f"the Genie Agent replacing {display!r} needs a SQL warehouse; pass --warehouse")
    for reason in reasons:
        row["blockers"].append(
            {
                "source_tool_id": row["source_tool_id"],
                "source_tool_type": "knowledge_assistant",
                "reason": reason,
            }
        )
    return row


def _ka_export_from_supervisor(
    export: dict[str, Any], ka_id: Any, row: dict[str, Any]
) -> dict[str, Any] | None:
    """An export-ka-shaped dict for one Knowledge Assistant of a supervisor export.

    The supervisor export records each Knowledge Assistant's sources under
    ``knowledge_assistant_sources[ka_id]`` in the Knowledge Assistant API's
    shape (``source_type`` plus a nested spec); this converts them to the
    export-ka shape ``plan_document_tools`` reads — offline, from the export
    only. ``None`` when the export carries no readable sources for *ka_id*.
    """
    entry = (export.get("knowledge_assistant_sources") or {}).get(ka_id)
    if not isinstance(entry, dict) or "error" in entry:
        return None
    sources = []
    for source in entry.get("sources") or []:
        kind = source.get("source_type")
        converted: dict[str, Any] = {
            "name": source.get("name"),
            "display_name": source.get("display_name"),
            "description": source.get("description"),
            "kind": kind,
        }
        detail = (source.get(kind) or {}) if isinstance(kind, str) else {}
        if kind == "files":
            converted["path"] = detail.get("path", detail.get("workspace_dir"))
        elif kind == "index":
            converted.update(
                index_name=detail.get("index_name"),
                text_col=detail.get("text_col"),
                doc_uri_col=detail.get("doc_uri_col"),
            )
        elif kind == "file_table":
            converted.update(table_name=detail.get("table_name"), file_col=detail.get("file_col"))
        sources.append(converted)
    return {
        "name": ka_id,
        "display_name": row["source_tool_id"],
        "instructions": "",
        "knowledge_sources": sources,
        "examples": [],
    }


def _row_name(tool: dict[str, Any]) -> str:
    """The new apx tool name for one 1:1-mapped tool: the source tool id, slugified."""
    return _slug(str(tool.get("tool_id") or tool.get("tool_type") or "tool"), "tool")


def _spec_label(tool: dict[str, Any]) -> str:
    """Best-effort resource name of a blocked tool, for the blocker message."""
    for value in (tool.get("spec") or {}).values():
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            return value["name"]
    return str(tool.get("tool_id") or tool.get("tool_type"))


def _block(row: dict[str, Any], reason: str) -> dict[str, Any]:
    row["blockers"].append(
        {
            "source_tool_id": row["source_tool_id"],
            "source_tool_type": row["source_tool_type"],
            "reason": reason,
        }
    )
    return row


def _dedupe_names(tools: list[dict[str, Any]]) -> None:
    """Make every row's new_tool_name unique in the plan."""
    seen: dict[str, int] = {}
    for row in tools:
        name = row.get("new_tool_name")
        if name is None:
            continue
        count = seen.get(name, 0)
        seen[name] = count + 1
        if count:
            row["new_tool_name"] = f"{name}_{count + 1}"


def _rewrite_instructions(text: str, tools: list[dict[str, Any]]) -> str:
    """Replace every source tool reference with its new tool name.

    Both the bare tool id and the full resource name are rewritten; longer
    references first, so a resource name is rewritten before the id it ends
    with. References adjacent to word characters or path separators are left
    alone, so ``billing-ka`` is not rewritten inside ``billing-ka-extra``.
    """
    replacements: list[tuple[str, str]] = []
    for row in tools:
        new_name = row.get("new_tool_name")
        if new_name is None:
            continue
        for old in (row.get("source_name"), row.get("source_tool_id")):
            if isinstance(old, str) and old:
                replacements.append((old, new_name))
    replacements.sort(key=lambda pair: len(pair[0]), reverse=True)
    for old, new in replacements:
        text = re.sub(rf"(?<![\w/-]){re.escape(old)}(?![\w/-])", new, text)
    return text


def _grounding_block(tools: list[dict[str, Any]]) -> str:
    """The grounding rules of every generated document tool, appended to the instructions."""
    sections: list[tuple[str, list[str]]] = []
    for row in tools:
        target = row.get("target") or {}
        if target.get("kind") != "document_tools":
            continue
        genie = target.get("genie_agent")
        if genie:
            sections.append((f"`{row['new_tool_name']}` (the Genie Agent, Agent mode)", genie["grounding_rules"]))
        for tool in target.get("vector_search_tools") or []:
            sections.append((f"`{tool['name']}` (the Vector Search tool)", tool["grounding_rules"]))
    if not sections:
        return ""
    lines = ["", "", "## Document grounding rules", ""]
    for label, rules in sections:
        lines.append(f"When using {label}:")
        lines.extend(f"- {rule}" for rule in rules)
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def render_mapping_md(plan: dict[str, Any]) -> str:
    """A readable ``mapping.md`` for one plan: the mapping table, blockers, instructions."""
    agent = plan["agent"]
    lines = [
        f"# Migration plan — {agent.get('display_name') or agent.get('name')}",
        "",
        f"Source: `{plan['source_export']['kind']}` export (format_version "
        f"{plan['source_export']['format_version']}); plan format {plan['plan_format_version']}.",
        "",
        "## Tool mapping",
        "",
        "| Source tool | Type | New tool name | Target |",
        "| --- | --- | --- | --- |",
    ]
    for row in plan["tools"]:
        lines.append(
            f"| `{row['source_tool_id']}` | {row['source_tool_type']} "
            f"| `{row.get('new_tool_name', '—')}` | {_target_label(row)} |"
        )
    lines.extend(["", "## Blockers", ""])
    if plan["blockers"]:
        for blocker in plan["blockers"]:
            lines.append(
                f"- **`{blocker['source_tool_id']}`** ({blocker['source_tool_type']}): {blocker['reason']}"
            )
    else:
        lines.append("None — every tool is mapped.")
    lines.extend(["", "## Rewritten instructions", "", "```text", plan["agent"]["instructions"].rstrip("\n"), "```", ""])
    return "\n".join(lines)


def _target_label(row: dict[str, Any]) -> str:
    if row["blockers"]:
        return f"needs a decision — {row['blockers'][0]['reason']}"
    target = row["target"]
    kind = target["kind"]
    if kind == "genie_space":
        return f"Genie space `{target['space_id']}`"
    if kind == "uc_function":
        return f"UC function `{target['function']}`"
    if kind == "volume":
        volume_type = f" ({target['volume_type']})" if target.get("volume_type") else ""
        return f"UC volume `{target['volume']}`{volume_type}"
    if kind == "mcp_service":
        service = target.get("service")
        return f"governed MCP service `{service}`" if service else "governed MCP service (spec in mapping.json)"
    if kind == "web_search":
        return "Databricks web search"
    if kind == "serving_endpoint":
        return f"model serving endpoint `{target['endpoint']}`"
    if kind == "sub_agent":
        return "nested agent (spec in mapping.json)"
    if kind == "vector_search":
        return f"Vector Search index `{target['index_name']}`"
    if kind == "document_tools":
        genie = target.get("genie_agent")
        vector = target.get("vector_search_tools") or []
        parts = []
        if genie:
            parts.append(f"Genie Agent `{row['new_tool_name']}` over {len(genie['volumes'])} volume(s), Agent mode")
        parts.extend(f"Vector Search tool `{tool['name']}`" for tool in vector)
        return "generated document tools: " + "; ".join(parts)
    return kind
