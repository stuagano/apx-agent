"""Read-only export of a Supervisor Agent definition to normalized JSON (#1514).

The first step of the Agent Bricks migration (epic #1513): capture a
Supervisor Agent — its instructions, every tool with its type and spec, the
routing examples, and the knowledge sources of any Knowledge Assistant it
uses — in one file that later steps (``migrate plan``) consume offline and
repeatably.

GET calls only
    Every request goes through :func:`_get`, which hardcodes the HTTP method
    to ``GET``. Nothing here creates, updates or deletes anything, so
    exporting a production agent is always safe. The test suite proves this
    with a fake client that fails on any other method.

Export format (``format_version`` 1)
    One JSON object with stable top-level keys:

    ``format_version``  Schema version of this export (1). Read this first.
    ``export_kind``     Always ``"supervisor_agent"``.
    ``exported_at``     UTC timestamp of the export.
    ``source``          The Supervisor Agent object as the API returned it
                        (lossless), with ``supervisor_agent_id`` guaranteed
                        to be the id that was exported.
    ``tools[]``         ``{tool_id, name, tool_type, description, spec}``.
                        ``spec`` is the API's type-specific object for the
                        tool, preserved verbatim — including fields the typed
                        SDK models drop (volume types, serving-endpoint
                        tasks, and anything added later). ``tool_type`` is
                        the API's string (``genie_space``,
                        ``knowledge_assistant``, ``uc_function``,
                        ``volume``, ``serving_endpoint``, ...).
    ``examples[]``      The supervisor's routing examples, verbatim
                        (``question`` plus ``guidelines``).
    ``knowledge_assistant_sources``
                        For every ``knowledge_assistant`` tool, keyed by the
                        KA id: ``{"sources": [...]}`` with each knowledge
                        source as the KA API returned it (``source_type``
                        ``files`` / ``index`` / ``file_table`` plus its
                        spec). A source list the caller cannot read is
                        recorded as ``{"error": "..."}`` instead of being
                        dropped, so the export says what it could not see.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

EXPORT_FORMAT_VERSION = 1

# Tool fields the export normalizes into typed keys; everything else in the
# raw tool object is the tool's ``spec`` and is preserved verbatim. ``id`` is
# the deprecated spelling of ``tool_id`` and is folded away.
_TOOL_KEYS = ("tool_id", "id", "name", "tool_type", "description")

_PAGE_SIZE = 100


def _get(api_client: Any, path: str, query: dict[str, Any] | None = None) -> dict[str, Any]:
    """The only request this module issues: a GET. Exports never write (#1514)."""
    return api_client.do("GET", path, query=query)


def _list_all(api_client: Any, path: str, key: str) -> list[dict[str, Any]]:
    """Read every page of a paginated collection endpoint (GETs only)."""
    items: list[dict[str, Any]] = []
    query: dict[str, Any] = {"page_size": _PAGE_SIZE}
    while True:
        page = _get(api_client, path, query)
        values = page.get(key)
        if values:
            items.extend(values)
        token = page.get("next_page_token")
        if not token:
            return items
        query["page_token"] = token


def supervisor_id(raw: str) -> str:
    """Normalize a bare id, a ``supervisor-agents/{id}`` resource name or a UI URL to the id."""
    return raw.rstrip("/").split("supervisor-agents/")[-1]


def _tool(raw: dict[str, Any]) -> dict[str, Any]:
    """Split one raw tool into normalized keys plus its verbatim ``spec``."""
    return {
        "tool_id": raw.get("tool_id", raw.get("id")),
        "name": raw.get("name"),
        "tool_type": raw.get("tool_type"),
        "description": raw.get("description"),
        "spec": {k: v for k, v in raw.items() if k not in _TOOL_KEYS},
    }


def _ka_sources(api_client: Any, ka_id: str) -> dict[str, Any]:
    """Read one Knowledge Assistant's knowledge sources, degrading loudly.

    A source list the caller cannot read (no permission, or the KA was
    deleted after the tool listing) is recorded as an ``error`` entry rather
    than silently omitted — the export must say what it could not see.
    """
    from databricks.sdk.errors import NotFound, PermissionDenied

    try:
        sources = _list_all(
            api_client,
            f"/api/2.1/knowledge-assistants/{ka_id}/knowledge-sources",
            "knowledge_sources",
        )
    except (PermissionDenied, NotFound) as exc:
        return {"error": f"knowledge sources not readable: {type(exc).__name__}: {exc}"}
    return {"sources": sources}


def export_supervisor(
    api_client: Any,
    supervisor_agent_id: str,
    *,
    exported_at: str | None = None,
) -> dict[str, Any]:
    """Read a Supervisor Agent definition (GET calls only) into the export dict.

    ``api_client`` is a ``WorkspaceClient.api_client`` (or any object whose
    ``do(method, path, query=...)`` behaves like it). ``supervisor_agent_id``
    accepts the bare id, the ``supervisor-agents/{id}`` resource name or a UI
    URL. Nothing in the workspace is modified.
    """
    sid = supervisor_id(supervisor_agent_id)
    parent = f"supervisor-agents/{sid}"
    source = _get(api_client, f"/api/2.1/{parent}")
    tools = [_tool(raw) for raw in _list_all(api_client, f"/api/2.1/{parent}/tools", "tools")]
    examples = _list_all(api_client, f"/api/2.1/{parent}/examples", "examples")

    ka_sources: dict[str, dict[str, Any]] = {}
    for tool in tools:
        ref = tool["spec"].get("knowledge_assistant")
        if not isinstance(ref, dict):
            continue
        ka_id = ref.get("knowledge_assistant_id")
        if isinstance(ka_id, str) and ka_id:
            ka_sources[ka_id] = _ka_sources(api_client, ka_id)

    if not source.get("supervisor_agent_id"):
        source["supervisor_agent_id"] = sid
    return {
        "format_version": EXPORT_FORMAT_VERSION,
        "export_kind": "supervisor_agent",
        "exported_at": exported_at if exported_at is not None else datetime.now(UTC).isoformat(timespec="seconds"),
        "source": source,
        "tools": tools,
        "examples": examples,
        "knowledge_assistant_sources": ka_sources,
    }
