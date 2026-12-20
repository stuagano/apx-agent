"""Document tools that replace a Knowledge Assistant (#1517).

A Knowledge Assistant answers questions over documents. In an apx-agent
project that role is filled either by a Genie Agent over the same volumes,
called in Agent mode, or by a Vector Search tool when the source is an index.
``plan_document_tools`` maps an ``export_knowledge_assistant`` dict to those
tools, each with grounding rules that keep answers tied to the documents, so
``migrate plan`` (#1516) can emit them and ``migrate ka-to-genie`` can create
the Genie Agent.

Everything here is offline: the documented per-agent volume limit is checked
against the export, never against the workspace.
"""

from __future__ import annotations

import uuid
from typing import Any

from .._genie_space_as_code import (
    SPACE_VERSION,
    GenieSpaceConfig,
    GenieSpaceConfigError,
    _VOLUME_PATH,
    validate_serialized_space,
)
from .._tool_slug import _slug
from ..genie import MAX_GENIE_VOLUMES

# Grounding rules every generated tool ships with: answers stay tied to the
# documents the Knowledge Assistant served.
_VOLUME_GROUNDING = (
    "Answer only from the documents under the attached volumes.",
    "Cite the volume path and file name for every claim.",
    "If the documents do not answer the question, say so; do not speculate.",
)


def _index_grounding(tool_name: str, doc_uri_col: str | None) -> list[str]:
    cite = (
        f"the {doc_uri_col} of every passage used"
        if doc_uri_col
        else "the source of every passage used"
    )
    return [
        f"Answer only from passages returned by the `{tool_name}` tool.",
        f"Cite {cite}.",
        "If no returned passage supports the answer, say so; do not speculate.",
    ]


def check_volume_limits(volumes: list[str]) -> list[str]:
    """Report every documented per-agent volume limit *volumes* would break.

    A Genie Agent attaches at most ``MAX_GENIE_VOLUMES`` volumes, each a
    ``/Volumes/<catalog>/<schema>/<volume>`` path, attached once. An empty
    return means the volumes can be attached as-is.
    """
    problems: list[str] = []
    if len(volumes) > MAX_GENIE_VOLUMES:
        problems.append(
            f"{len(volumes)} volumes; a Genie Agent attaches at most {MAX_GENIE_VOLUMES} — "
            "split the Knowledge Assistant or drop sources"
        )
    seen: set[str] = set()
    for path in volumes:
        if not _VOLUME_PATH.fullmatch(path):
            problems.append(f"{path!r} is not a /Volumes/<catalog>/<schema>/<volume> path")
        elif path in seen:
            problems.append(f"{path} is attached more than once; dedupe the knowledge sources")
        else:
            seen.add(path)
    return problems


def plan_document_tools(
    export: dict[str, Any], *, warehouse_id: str | None = None
) -> dict[str, Any]:
    """Map an ``export_knowledge_assistant`` dict to the tools that replace it.

    Returns a JSON-ready dict:

    * ``genie_space`` — for a files-based (volume) Knowledge Assistant, one
      Genie Agent as code over the same volumes, called in Agent mode; its
      text instruction carries the grounding rules. ``None`` when the export
      has no files sources.
    * ``vector_search_tools`` — one per index-backed source, with grounding
      rules for the migrated agent's instructions.
    * ``blockers`` — sources nothing can be generated for, managed-volume
      limits the Genie Agent would break, and offline serialized-space
      validation problems.
    """
    sources: list[dict[str, Any]] = export.get("knowledge_sources") or []
    blockers: list[str] = []
    if not sources:
        blockers.append("the Knowledge Assistant has no knowledge sources; nothing to generate")

    paths: set[str] = set()
    for source in sources:
        if source.get("kind") != "files":
            continue
        path = source.get("path")
        if not isinstance(path, str) or not path.strip():
            blockers.append(f"files source {source.get('name')!r} has no volume path")
            continue
        paths.add(path.rstrip("/"))
    volumes = sorted(paths)

    limits = check_volume_limits(volumes)
    blockers.extend(limits)

    genie = _genie_part(export, volumes, warehouse_id, blockers)
    tools = _vector_search_part(sources, blockers)
    for source in sources:
        if source.get("kind") == "file_table":
            label = source.get("display_name") or source.get("name")
            blockers.append(
                f"source {label!r} is a file_table source "
                f"({source.get('table_name')}.{source.get('file_col')}); a document tool "
                "cannot serve it — extract the files to a UC volume or keep a custom reader tool"
            )
    return {"genie_space": genie, "vector_search_tools": tools, "blockers": blockers}


def _genie_part(
    export: dict[str, Any],
    volumes: list[str],
    warehouse_id: str | None,
    blockers: list[str],
) -> dict[str, Any] | None:
    """The Genie Agent over *volumes*, as code; ``None`` without files sources."""
    if not volumes:
        return None
    display = export.get("display_name") or "Knowledge Assistant"
    grounding = list(_VOLUME_GROUNDING)
    content: list[str] = []
    if export.get("instructions"):
        content.append(str(export["instructions"]))
    content.extend(grounding)
    serialized: dict[str, Any] = {
        "version": SPACE_VERSION,
        "data_sources": {
            "volumes": [
                {
                    "path": path,
                    **({"description": blurbs} if (blurbs := _volume_descriptions(export, path)) else {}),
                }
                for path in volumes
            ]
        },
        "instructions": {"text_instructions": [{"id": uuid.uuid4().hex, "content": content}]},
    }
    questions = [str(e["question"]) for e in export.get("examples") or [] if e.get("question")]
    if questions:
        items = [{"id": uuid.uuid4().hex, "question": [q]} for q in questions]
        items.sort(key=lambda item: item["id"])
        serialized["config"] = {"sample_questions": items}
    blockers.extend(f"serialized_space: {e}" for e in validate_serialized_space(serialized))
    return {
        "kind": "genie_agent",
        "mode": "agent",
        "title": display,
        "description": export.get("description")
        or f"Answers questions over the documents of the {display} Knowledge Assistant.",
        "warehouse_id": warehouse_id,
        "volumes": volumes,
        "grounding_rules": grounding,
        "serialized_space": serialized,
    }


def _volume_descriptions(export: dict[str, Any], path: str) -> list[str]:
    blurbs: list[str] = []
    for source in export.get("knowledge_sources") or []:
        source_path = source.get("path")
        if (
            source.get("kind") == "files"
            and isinstance(source_path, str)
            and source_path.rstrip("/") == path
        ):
            blurbs.extend(
                str(source[key]) for key in ("display_name", "description") if source.get(key)
            )
    return blurbs


def _vector_search_part(sources: list[dict[str, Any]], blockers: list[str]) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for source in sources:
        if source.get("kind") != "index":
            continue
        index_name = source.get("index_name")
        if not isinstance(index_name, str) or not index_name.strip():
            blockers.append(f"index source {source.get('name')!r} has no index_name")
            continue
        name = _slug(source.get("display_name") or index_name, "vector_search")
        tool: dict[str, Any] = {
            "kind": "vector_search",
            "name": name,
            "index_name": index_name,
            "description": (
                f"Search the Vector Search index `{index_name}` for documents matching "
                "a natural-language query. Returns up to 5 results."
            ),
            "grounding_rules": _index_grounding(name, source.get("doc_uri_col")),
        }
        columns = [str(source[key]) for key in ("text_col", "doc_uri_col") if source.get(key)]
        if columns:
            tool["columns"] = columns
        tools.append(tool)
    return tools


def genie_space_config(plan: dict[str, Any]) -> GenieSpaceConfig | None:
    """The ``genie_space`` of a ``plan_document_tools`` result as an as-code config.

    ``None`` when the plan has no Genie Agent (no files sources). Raises
    ``GenieSpaceConfigError`` when the plan carries no warehouse — resolve one
    before creating.
    """
    genie = plan.get("genie_space")
    if genie is None:
        return None
    warehouse = genie.get("warehouse_id")
    if not warehouse:
        raise GenieSpaceConfigError(
            "genie_space: warehouse_id is required — pass --warehouse (migrate plan resolves its own)"
        )
    return GenieSpaceConfig(
        title=str(genie["title"]),
        warehouse_id=str(warehouse),
        serialized_space=genie["serialized_space"],
        description=str(genie["description"]) if genie.get("description") is not None else None,
    )
