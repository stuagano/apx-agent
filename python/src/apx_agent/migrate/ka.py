"""Read-only export of an Agent Bricks Knowledge Assistant.

Captures a Knowledge Assistant's description, instructions, examples and
knowledge sources as a normalized, JSON-ready dict — standalone, or as the
Knowledge Assistant tool attached to a Supervisor Agent. Later migrate steps
(#1516, #1517) need to know what each knowledge source is, so every source is
classified as ``files`` (a UC volume path), ``index`` (a vector search index)
or ``file_table`` (a table holding binary file content).

Every Databricks call made here maps to an HTTP GET; a migration must never
change the source agent.
"""

from __future__ import annotations

from typing import Any

_KA_PREFIX = "knowledge-assistants/"
_SUPERVISOR_PREFIX = "supervisor-agents/"
_EXPORT_VERSION = 1


def _load_ka(ws: Any, ref: str) -> Any:
    """Fetch the Knowledge Assistant for ``ref``: an id, resource name, or display name."""
    from databricks.sdk.errors import NotFound

    name = ref if ref.startswith(_KA_PREFIX) else f"{_KA_PREFIX}{ref}"
    try:
        return ws.knowledge_assistants.get_knowledge_assistant(name)
    except NotFound:
        pass
    for ka in ws.knowledge_assistants.list_knowledge_assistants():
        if ka.display_name == ref:
            return ws.knowledge_assistants.get_knowledge_assistant(ka.name)
    raise LookupError(f"No Knowledge Assistant matches {ref!r}; pass its id or display name")


def _load_supervisor(ws: Any, ref: str) -> Any:
    """Fetch the Supervisor Agent for ``ref``: an id, resource name, or display name."""
    from databricks.sdk.errors import NotFound

    name = ref if ref.startswith(_SUPERVISOR_PREFIX) else f"{_SUPERVISOR_PREFIX}{ref}"
    try:
        return ws.supervisor_agents.get_supervisor_agent(name)
    except NotFound:
        pass
    for sup in ws.supervisor_agents.list_supervisor_agents():
        if sup.display_name == ref:
            return ws.supervisor_agents.get_supervisor_agent(sup.name)
    raise LookupError(f"No Supervisor Agent matches {ref!r}; pass its id or display name")


def _example_export(example: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"question": example.question}
    if example.guidelines:
        out["guidelines"] = list(example.guidelines)
    return out


def _source_export(source: Any) -> dict[str, Any]:
    """One normalized knowledge source: its ``kind`` plus the fields that kind carries."""
    kind = source.source_type
    spec: dict[str, Any] = {}
    if source.files is not None:
        kind, spec = "files", {"path": source.files.path}
    elif source.index is not None:
        kind, spec = "index", {
            "index_name": source.index.index_name,
            "text_col": source.index.text_col,
            "doc_uri_col": source.index.doc_uri_col,
        }
    elif source.file_table is not None:
        kind, spec = "file_table", {
            "table_name": source.file_table.table_name,
            "file_col": source.file_table.file_col,
        }
    return {
        "name": source.name,
        "display_name": source.display_name,
        "description": source.description,
        "kind": kind,
        **spec,
    }


def _ka_export(ws: Any, ka: Any) -> dict[str, Any]:
    return {
        "export_version": _EXPORT_VERSION,
        "kind": "knowledge_assistant",
        "name": ka.name,
        "display_name": ka.display_name,
        "description": ka.description,
        "instructions": ka.instructions,
        "endpoint_name": ka.endpoint_name,
        "examples": [
            _example_export(e) for e in ws.knowledge_assistants.list_examples(ka.name)
        ],
        "knowledge_sources": [
            _source_export(s) for s in ws.knowledge_assistants.list_knowledge_sources(ka.name)
        ],
    }


def export_knowledge_assistant(
    ws: Any,
    *,
    ka: str | None = None,
    supervisor: str | None = None,
    tool_id: str | None = None,
) -> dict[str, Any]:
    """Export a Knowledge Assistant as a normalized, JSON-ready dict.

    Exactly one of ``ka`` (the Knowledge Assistant's id, resource name
    ``knowledge-assistants/<id>``, or display name) and ``supervisor`` (the
    Supervisor Agent whose Knowledge Assistant tool to export) must be given.
    With ``supervisor``, ``tool_id`` picks the tool when that supervisor has
    several Knowledge Assistant tools.

    Read-only: only GET-mapped SDK calls are made, so the source agent and its
    sources are never modified.
    """
    if ka is not None:
        if supervisor is not None:
            raise ValueError("pass either ka= or supervisor=, not both")
        return _ka_export(ws, _load_ka(ws, ka))
    if supervisor is None:
        raise ValueError("pass exactly one of ka= or supervisor=")

    sup = _load_supervisor(ws, supervisor)
    ka_tools = [
        t
        for t in ws.supervisor_agents.list_tools(sup.name)
        if t.tool_type == "knowledge_assistant" and t.knowledge_assistant is not None
    ]
    tools = (
        [t for t in ka_tools if tool_id in (t.tool_id, t.id)] if tool_id else ka_tools
    )
    if len(tools) != 1:
        available = sorted(filter(None, (t.tool_id or t.id for t in ka_tools)))
        hint = f"; pass tool_id one of {available}" if available else ""
        raise LookupError(
            f"Supervisor {supervisor!r} must resolve to exactly one Knowledge Assistant tool, "
            f"found {len(tools)}{hint}"
        )
    tool = tools[0]
    export = _ka_export(ws, _load_ka(ws, tool.knowledge_assistant.knowledge_assistant_id))
    export["supervisor"] = {
        "name": sup.name,
        "display_name": sup.display_name,
        "tool_id": tool.tool_id or tool.id,
        "tool_description": tool.description,
    }
    return export
