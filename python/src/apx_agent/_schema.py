"""Unity Catalog schema introspection + deterministic instruction generation.

Shared by ``DataAgent`` (to wire + ground an agent against a schema) and the
dev-UI setup wizard. Pure of any UI dependency.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar, Any

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

APX_DIR = ".apx"
SCHEMA_MANIFEST_NAME = "schema.json"


def load_baked_schema(start: "Path | str | None" = None) -> "dict | None":
    """Find and parse the baked schema manifest ``.apx/schema.json``.

    Walks up from ``start`` (default: current working directory) to the
    filesystem root, returning the first ``.apx/schema.json`` parsed as a dict
    (keys: ``catalog``, ``schema``, ``tables``). Returns ``None`` when no
    manifest is found or it cannot be parsed — callers degrade to the generic
    (ungrounded) path rather than crash.
    """
    here = Path(start) if start is not None else Path.cwd()
    here = here.resolve()
    for d in [here, *here.parents]:
        okf_root = d / APX_DIR / "okf"
        if okf_root.is_dir():
            try:
                from ._okf import okf_manifest

                parsed = okf_manifest(okf_root)  # totalised; None on any miss
            except Exception:
                parsed = None
            if parsed is not None:
                return parsed
            logger.warning(
                "OKF bundle at %s did not parse; falling back to schema.json cache.",
                okf_root,
            )
        candidate = d / APX_DIR / SCHEMA_MANIFEST_NAME
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text())
            except Exception:
                return None
            return data if isinstance(data, dict) else None
    return None


def load_okf_grounding(start: "Path | str | None" = None) -> "dict | None":
    """Harvest optional OKF enrichment for the first ``.apx/okf/`` found.

    Walks up from ``start`` (default cwd) like ``load_baked_schema``. Returns the
    per-table enrichment payload (see ``_okf.okf_grounding``) or ``None`` when no
    bundle is found or none carries enrichment. Totalised — never raises.
    """
    here = Path(start) if start is not None else Path.cwd()
    here = here.resolve()
    for d in [here, *here.parents]:
        okf_root = d / APX_DIR / "okf"
        if okf_root.is_dir():
            try:
                from ._okf import okf_grounding

                return okf_grounding(okf_root)
            except Exception:
                return None
    return None


def load_grounding_from_path(okf_root: "Path | str") -> "tuple[dict | None, dict | None]":
    """Load ``(manifest, grounding)`` directly from an explicit OKF bundle dir.

    Bypasses the cwd upward-walk — used by the ``knowledge =`` envelope knob.
    Returns ``(None, None)`` on any miss/error (totalised)."""
    from ._okf import okf_manifest, okf_grounding

    try:
        root = Path(okf_root)
        if not root.is_dir():
            return None, None
        return okf_manifest(root), okf_grounding(root)
    except Exception:
        return None, None


def load_okf_glossary(start: "Path | str | None" = None) -> "list[dict]":
    """Glossary entries ``[{term, definition, synonyms}]`` for the first
    ``.apx/okf/`` found walking up from ``start`` (default cwd), or ``[]``.
    Totalised — never raises."""
    here = (Path(start) if start is not None else Path.cwd()).resolve()
    for d in [here, *here.parents]:
        okf_root = d / APX_DIR / "okf"
        if okf_root.is_dir():
            try:
                from ._okf import okf_glossary

                return okf_glossary(okf_root)
            except Exception:
                return []
    return []


def _query_information_schema_columns(
    ws: Any,
    warehouse_id: str | None,
    catalog: str,
    schema: str,
) -> dict[str, list[str]]:
    """Run the ``information_schema.columns`` query and shape its response.

    Returns ``{table_name: ["column(type)", ...]}``, or ``{}`` when the
    response has no result rows. Raises on query/transport failure — callers
    keep their own error policy (``introspect_schema`` swallows; the dev-UI
    tools route propagates so it can retry other warehouses).
    """
    from databricks.sdk.service.sql import StatementParameterListItem

    resp = ws.statement_execution.execute_statement(
        warehouse_id=warehouse_id,
        statement=(
            "SELECT table_name, column_name, data_type "
            "FROM information_schema.columns "
            "WHERE table_schema = :schema "
            "ORDER BY table_name, ordinal_position"
        ),
        parameters=[
            StatementParameterListItem(name="schema", value=schema, type="STRING")
        ],
        catalog=catalog,
        schema=schema,
    )
    if not resp.result or not resp.result.data_array:
        return {}
    col_names = [c.name for c in resp.manifest.schema.columns]
    result: dict[str, list[str]] = {}
    for row in resp.result.data_array:
        r = dict(zip(col_names, row))
        result.setdefault(r["table_name"], []).append(
            f"{r['column_name']}({r['data_type']})"
        )
    return result


_T = TypeVar("_T")


def _query_first_accessible_warehouse(
    ws: Any,
    warehouse_id: str,
    query: Callable[[str], _T],
) -> _T:
    """Run ``query`` against the configured warehouse, then against every
    warehouse with an id from ``warehouses.list()`` in listing order. Raises
    RuntimeError naming the configured id when none succeed — callers keep
    their own terminal-failure policy."""
    try:
        return query(warehouse_id)
    except Exception:
        for wh in ws.warehouses.list():
            if wh.id:
                try:
                    return query(wh.id)
                except Exception:
                    continue
        raise RuntimeError(f"No accessible warehouse found (configured: {warehouse_id})")


def introspect_schema(
    ws: Any,
    catalog: str,
    schema: str,
    warehouse_id: str | None = None,
) -> dict[str, list[str]]:
    """Return ``{table_name: ["column(type)", ...]}`` for a UC schema.

    Queries ``information_schema.columns`` via the workspace client's SQL
    execution. Best-effort: returns ``{}`` on any failure (missing args, no
    warehouse, permission/network errors) so callers degrade gracefully rather
    than crash.
    """
    if not (ws and catalog and schema):
        return {}
    try:
        return _query_information_schema_columns(ws, warehouse_id, catalog, schema)
    except Exception:
        return {}


def introspect_schema_columns(
    ws: Any, catalog: str, schema: str
) -> dict[str, list[str]]:
    """Return ``{table_name: ["column(type)", ...]}`` via the Unity Catalog
    Tables API — no SQL warehouse required (unlike ``introspect_schema``).

    Used at scaffold time, where no warehouse is resolved. Best-effort: returns
    ``{}`` on any failure (no client, perms, network) so the scaffold proceeds
    without a manifest.
    """
    if not (ws and catalog and schema):
        return {}
    try:
        listed = list(ws.tables.list(catalog_name=catalog, schema_name=schema))
    except Exception:
        return {}
    result: dict[str, list[str]] = {}
    for t in listed:
        if not getattr(t, "name", None):
            continue
        cols = [
            f"{c.name}({c.type_text or ''})"
            for c in (getattr(t, "columns", None) or [])
            if getattr(c, "name", None)
        ]
        result[t.name] = cols
    return result


def _introspect_function_signature(ws: Any, full_name: str) -> "dict | None":
    try:
        function = ws.functions.get(full_name)
    except Exception as error:
        logger.warning("Could not bake UC function %s: %s", full_name, error)
        return None
    parameters = [
        {
            "name": parameter.name,
            "position": parameter.position if parameter.position is not None else 0,
            "type_name": str(
                parameter.type_name
                if parameter.type_name is not None
                else "STRING"
            ),
        }
        for parameter in (
            function.input_params.parameters if function.input_params else []
        )
        if parameter.name
    ]
    comment = function.comment
    data_type = function.data_type
    return {
        "comment": str(comment).strip() if comment else None,
        "data_type": str(data_type) if data_type is not None else None,
        "parameters": sorted(parameters, key=lambda parameter: parameter["position"]),
    }


def introspect_named_function_signatures(
    ws: Any, function_names: list[str]
) -> dict[str, dict]:
    """Return signatures for explicitly declared UC function resources."""
    result: dict[str, dict] = {}
    for full_name in function_names:
        signature = _introspect_function_signature(ws, full_name)
        if signature is not None:
            result[full_name] = signature
    return result


def introspect_function_signatures(
    ws: Any, catalog: str, schema: str
) -> "dict[str, dict] | None":
    """Return deploy-time UC function signatures, or ``None`` if listing fails."""
    if not (ws and catalog and schema):
        return None
    try:
        listed = list(ws.functions.list(catalog_name=catalog, schema_name=schema))
    except Exception:
        return None
    result: dict[str, dict] = {}
    for listed_function in listed:
        name = listed_function.name
        if not name:
            continue
        full_name = listed_function.full_name or f"{catalog}.{schema}.{name}"
        signature = _introspect_function_signature(ws, full_name)
        if signature is None:
            return None
        result[full_name] = signature
    return result


def _format_schema_block(
    tables: dict[str, list[str]], max_cols: int = 12, max_tables: int = 20
) -> str:
    """A bounded ``- table: col(type), ... (+N more)`` block for the prompt."""
    lines = []
    for name in list(tables.keys())[:max_tables]:
        cols = tables[name] or []
        shown = ", ".join(cols[:max_cols])
        if len(cols) > max_cols:
            shown += f" (+{len(cols) - max_cols} more)"
        lines.append(f"- {name}: {shown}" if shown else f"- {name}")
    if len(tables) > max_tables:
        lines.append(f"- (+{len(tables) - max_tables} more tables)")
    return "\n".join(lines)


# Caps for golden-query few-shot rendering in the grounded schema block. A bare
# (question=None) example renders identically to the pre-golden-query form, so a
# single-example bundle stays byte-identical.
_MAX_GOLDEN_QUERIES = 3
_MAX_EXAMPLE_LINES = 6


def _format_grounded_schema_block(
    tables: dict[str, list[str]],
    grounding: dict,
    max_cols: int = 12,
    max_tables: int = 20,
) -> str:
    """Like ``_format_schema_block`` but appends per-table OKF enrichment.

    For a table with no enrichment entry the emitted line is byte-identical to
    ``_format_schema_block``'s line (F7 — every table is kept). Enriched tables
    gain indented description / column-descriptions / joins / one example, all
    bounded to mirror the plain block's caps.
    """
    lines: list[str] = []
    for name in list(tables.keys())[:max_tables]:
        cols = tables[name] or []
        shown = ", ".join(cols[:max_cols])
        if len(cols) > max_cols:
            shown += f" (+{len(cols) - max_cols} more)"
        lines.append(f"- {name}: {shown}" if shown else f"- {name}")
        enr = grounding.get(name) if grounding else None
        if not enr:
            continue
        if enr.get("description"):
            lines.append(f"    {enr['description'].splitlines()[0]}")
        described = [c for c in enr.get("columns", []) if c.get("description")][:max_cols]
        for c in described:
            lines.append(f"    - {c['name']}: {c['description']}")
        if enr.get("joins"):
            lines.append(f"    Joins: {enr['joins'].splitlines()[0]}")
        # Golden queries: render up to N labelled ``Q: …`` → SQL few-shot pairs.
        # A bare (question=None) example renders as the pre-golden-query
        # ``Example:`` form, so single-example bundles stay byte-identical.
        golden = enr.get("golden_queries") or []
        for gq in golden[:_MAX_GOLDEN_QUERIES]:
            sql_lines = gq["sql"].strip().splitlines()[:_MAX_EXAMPLE_LINES]
            lines.append(f"    Q: {gq['question']}" if gq.get("question") else "    Example:")
            lines.extend(f"      {l}" for l in sql_lines)
        if not golden and enr.get("examples"):
            # Defensive: a grounding dict predating the golden_queries key.
            ex_lines = enr["examples"].strip().splitlines()[:_MAX_EXAMPLE_LINES]
            lines.append("    Example:")
            lines.extend(f"      {l}" for l in ex_lines)
    if len(tables) > max_tables:
        lines.append(f"- (+{len(tables) - max_tables} more tables)")
    return "\n".join(lines)


_MAX_GLOSSARY = 40


def _format_glossary_block(glossary: list[dict], max_terms: int = _MAX_GLOSSARY) -> str:
    """Render glossary entries as ``- term: definition (also: syn1, syn2)`` lines."""
    lines: list[str] = []
    for e in glossary[:max_terms]:
        syn = e.get("synonyms") or []
        also = f" (also: {', '.join(syn)})" if syn else ""
        lines.append(f"- {e['term']}: {e['definition']}{also}")
    if len(glossary) > max_terms:
        lines.append(f"- (+{len(glossary) - max_terms} more terms)")
    return "\n".join(lines)


def build_instructions_from_schema(
    catalog: str,
    schema: str,
    tables: dict[str, list[str]],
    persona: str | None = None,
    objective: str | None = None,
    grounding: dict | None = None,
    glossary: "list[dict] | None" = None,
) -> str:
    """Build agent instructions from schema metadata without an LLM call.

    When tables (with columns) are known, the instructions LIST the schema and
    tell the agent to query directly — no discovery step. When no tables are
    known, the agent is told the schema is not known and to answer from the
    data with the SQL tool.

    ``persona`` sets the agent's role ("a payroll analyst").
    ``objective`` sets its mission ("surface mismatches between hours worked and paychecks issued").
    When both persona and objective are given the lead is:
    "You are {persona} designed to {objective}."
    """
    if persona and objective:
        lead = f"You are {persona} designed to {objective}. "
    elif persona:
        lead = f"You are {persona}. "
    elif objective:
        lead = f"Your objective: {objective}. "
    else:
        lead = ""
    fqn = f"{catalog}.{schema}" if catalog and schema else schema or catalog or "the data"
    table_names = list(tables.keys())

    # Bundle-level business glossary (#296). Gated on a non-empty glossary so the
    # prompt is byte-identical when there is none.
    glossary_section = ""
    if glossary:
        glossary_section = (
            "Business glossary — map these terms and their synonyms onto the schema:\n"
            + _format_glossary_block(glossary) + "\n\n"
        )

    if not table_names:
        # Ungrounded: nothing known — state what is unknown and the goal; the
        # model decides how and when to discover (#1373).
        return (
            lead + f"You are a data assistant for {fqn}. The schema of {fqn} is "
            f"not known ahead of time.\n\n"
            f"{glossary_section}"
            f"Answer the user's data question from the data, using the SQL tool.\n\n"
            f"Always base your answers on tool results. Never estimate or fabricate "
            f"data values. If you cannot retrieve what was asked, say so clearly "
            f"and describe what you can provide."
        )

    if len(table_names) == 1:
        chain = (
            f"To answer questions about {table_names[0]}: query the table with "
            f"targeted filters and return the results directly."
        )
    else:
        chain = (
            f"To answer questions about {table_names[0]}: query it with the relevant "
            f"filters. For questions spanning multiple tables "
            f"(e.g. {' and '.join(table_names[:2])}): run separate queries then "
            f"combine the results."
        )

    _block = (
        _format_grounded_schema_block(tables, grounding)
        if grounding
        else _format_schema_block(tables)
    )
    return (
        lead + f"You are a data assistant for {fqn}. You already know the schema below — "
        f"query the relevant table directly with the SQL tool.\n\n"
        f"Schema:\n{_block}\n\n"
        f"{glossary_section}"
        f"{chain}\n\n"
        f"Always base your answers on tool results. Never estimate or fabricate "
        f"data values. If you cannot retrieve what was asked, say so clearly and "
        f"describe what you can provide."
    )
