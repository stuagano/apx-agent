"""Genie scorers for ``mlflow.genai.evaluate`` (#1323).

Four plain ``mlflow.genai`` scorers, built by :func:`genie_scorers`:

  * ``genie_sql_executes`` — the generated SQL ran without error. By default
    the turn's own completion is the evidence (Genie ran the SQL when it
    answered); ``explain=True`` also re-checks the SQL with ``EXPLAIN`` on
    the space's warehouse, which needs full (unmasked) SQL recorded.
  * ``genie_result_matches`` — the result matches the dataset's
    expectations: ``expected_sql`` (normalized), ``expected_columns``,
    ``expected_row_count``. ``strict=True`` requires every given expectation
    to match; ``strict=False`` requires one.
  * ``genie_declared_tables_only`` — the generated SQL references only the
    tables and metric views declared in the space, resolved with the
    ``_genie_access`` space reader (#1316).
  * ``genie_outcome_class`` — classifies the turn ``answered`` /
    ``clarification`` / ``error``, and passes/fails against
    ``expected_outcome`` when the dataset carries one.

Each scorer reads the turn from the predict function's outputs (the
:class:`apx_agent.genie_trace.GenieTurn` dict the direct-space path returns)
or, for agent runs, from the eval trace's ``apx.genie.*`` span attributes —
the same attributes the tools and the BYO helper stamp. A scorer returns
``None`` (not assessed) when the evidence it needs is absent.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ._audit import AuditAttrs

logger = logging.getLogger(__name__)


@dataclass
class GenieEvidence:
    """What a scorer knows about the Genie turn being scored."""

    sql: str | None = None
    outcome: str | None = None
    status: str | None = None
    columns: list[str] = field(default_factory=list)
    row_count: int | None = None
    space_id: str | None = None


@dataclass
class _SpaceInfo:
    warehouse_id: str | None
    tables: set[str]  # declared tables + metric views, lowercased


def _evidence_from_outputs(outputs: Any) -> GenieEvidence | None:
    """Evidence from a direct-space predict output (``GenieTurn.to_dict`` shape)."""
    if not isinstance(outputs, dict):
        return None
    if not any(key in outputs for key in ("sql", "outcome", "status", "row_count")):
        return None
    columns = outputs.get("columns")
    row_count = outputs.get("row_count")
    sql = outputs.get("sql")
    outcome = outputs.get("outcome")
    status = outputs.get("status")
    space_id = outputs.get("space_id")
    return GenieEvidence(
        sql=sql if isinstance(sql, str) and sql else None,
        outcome=outcome if isinstance(outcome, str) and outcome else None,
        status=status if isinstance(status, str) and status else None,
        columns=[c for c in columns if isinstance(c, str)] if isinstance(columns, list) else [],
        row_count=row_count if isinstance(row_count, int) and not isinstance(row_count, bool) else None,
        space_id=space_id if isinstance(space_id, str) and space_id else None,
    )


def _evidence_from_trace(trace: Any) -> GenieEvidence | None:
    """Evidence from the eval trace's ``apx.genie.*`` span attributes.

    The last Genie span wins: in a multi-tool turn the final Genie call is
    the one the answer stands on.
    """
    spans = getattr(getattr(trace, "data", None), "spans", None)
    if not isinstance(spans, list):
        return None
    found: dict[str, Any] | None = None
    for span in spans:
        attributes = getattr(span, "attributes", None)
        if isinstance(attributes, dict) and AuditAttrs.GENIE_MODE in attributes:
            found = attributes
    if found is None:
        return None
    columns = found.get(AuditAttrs.GENIE_COLUMNS)
    row_count = found.get(AuditAttrs.GENIE_ROW_COUNT)
    sql = found.get(AuditAttrs.GENIE_SQL)
    outcome = found.get(AuditAttrs.GENIE_OUTCOME)
    status = found.get(AuditAttrs.GENIE_STATUS)
    space_id = found.get(AuditAttrs.GENIE_SPACE_ID)
    return GenieEvidence(
        sql=sql if isinstance(sql, str) and sql else None,
        outcome=outcome if isinstance(outcome, str) and outcome else None,
        status=status if isinstance(status, str) and status else None,
        columns=[c for c in str(columns).split(",") if c] if columns else [],
        row_count=row_count if isinstance(row_count, int) and not isinstance(row_count, bool) else None,
        space_id=space_id if isinstance(space_id, str) and space_id else None,
    )


def genie_evidence(outputs: Any, trace: Any) -> GenieEvidence | None:
    """The turn's evidence: direct-space outputs first, then the trace's spans."""
    return _evidence_from_outputs(outputs) or _evidence_from_trace(trace)


# ---------------------------------------------------------------------------
# SQL reference extraction (best effort, documented)
# ---------------------------------------------------------------------------

_TABLE_REF = re.compile(r"\b(?:from|join)\s+([`\"\w.]+)", re.IGNORECASE)
_CTE_NAME = re.compile(r"(?:\bwith|,)\s*(\w+)\s+as\s*\(", re.IGNORECASE)


def _referenced_tables(sql: str) -> set[str]:
    """Table references in ``sql``: FROM/JOIN targets, minus CTE names.

    Best effort, not a parser: subqueries and CTEs are handled, exotic
    quoting is not. Names are lowercased, backticks and quotes stripped.
    """
    ctes = {name.lower() for name in _CTE_NAME.findall(sql)}
    refs = set()
    for raw in _TABLE_REF.findall(sql):
        name = raw.strip('`"').replace("`", "").replace('"', "").lower()
        if name and name not in ctes and "(" not in name:
            refs.add(name)
    return refs


def _normalize_sql(sql: str | None) -> str:
    """Whitespace- and case-normalized SQL for equality checks."""
    if not isinstance(sql, str):
        return ""
    return " ".join(sql.lower().rstrip(";").split())


def _is_declared(reference: str, declared: set[str]) -> bool:
    """True when ``reference`` names a declared table, allowing shorter qualifiers."""
    if reference in declared:
        return True
    return any(table.endswith(f".{reference}") for table in declared)


def genie_scorers(
    *,
    workspace_client: Any = None,
    strict: bool = True,
    explain: bool = False,
) -> list[Any]:
    """Return the Genie scorer bundle for ``mlflow.genai.evaluate``.

    Args:
        workspace_client: Client for the warehouse-backed checks (EXPLAIN and
            the declared-tables space read). When omitted, a default
            ``WorkspaceClient()`` is created lazily at scoring time — the
            invoking user. When no client is available, those checks are
            skipped (the scorers return ``None``), never failed.
        strict: ``genie_result_matches`` requires every given expectation to
            match (default) or any one of them.
        explain: ``genie_sql_executes`` also re-runs the SQL as ``EXPLAIN``
            on the space's warehouse. Needs full SQL recorded
            (``APX_GENIE_SQL_TRACE=full``); masked ``?`` literals are
            parameter markers and may not analyze.
    """
    from mlflow.entities import Feedback
    from mlflow.genai.scorers import scorer

    box: dict[str, Any] = {}
    spaces: dict[str, _SpaceInfo | None] = {}

    def _client() -> Any | None:
        if "ws" not in box:
            ws = workspace_client
            if ws is None:
                try:
                    from databricks.sdk import WorkspaceClient

                    ws = WorkspaceClient()
                except Exception as exc:
                    logger.warning(
                        "genie scorers: no workspace client (%s); warehouse-backed checks are skipped",
                        exc,
                    )
                    ws = None
            box["ws"] = ws
        return box["ws"]

    def _space(space_id: str) -> _SpaceInfo | None:
        if space_id not in spaces:
            info = None
            ws = _client()
            if ws is not None:
                try:
                    from ._genie_access import _resolve_space

                    read = _resolve_space(ws, space_id)
                    tables = set()
                    if read.data is not None:
                        tables = {t.lower() for t in (*read.data.tables, *read.data.metric_views)}
                    info = _SpaceInfo(warehouse_id=read.warehouse_id, tables=tables)
                except Exception as exc:
                    logger.warning("genie scorers: could not read space %s (%s)", space_id, exc)
            spaces[space_id] = info
        return spaces[space_id]

    @scorer(name="genie_sql_executes")
    def sql_executes(outputs: Any = None, trace: Any = None) -> Any:
        evidence = genie_evidence(outputs, trace)
        if evidence is None or not evidence.sql:
            return Feedback(value=False, rationale="no generated SQL was recorded for this turn")
        if explain and evidence.space_id is not None:
            ws = _client()
            info = _space(evidence.space_id) if ws is not None else None
            if ws is not None and info is not None and info.warehouse_id is not None:
                return _explain_verdict(ws, info.warehouse_id, evidence.sql, Feedback)
        ok = evidence.outcome == "answered"
        return Feedback(
            value=ok,
            rationale=(
                f"the turn completed with the generated SQL (outcome={evidence.outcome})"
                if ok
                else f"the turn did not run its SQL to completion (outcome={evidence.outcome})"
            ),
        )

    def _explain_verdict(ws: Any, warehouse_id: str, sql: str, feedback_cls: Any) -> Any:
        try:
            response = ws.statement_execution.execute_statement(
                warehouse_id=warehouse_id, statement=f"EXPLAIN {sql}", wait_timeout="30s"
            )
        except Exception as exc:
            return feedback_cls(value=False, rationale=f"EXPLAIN failed: {type(exc).__name__}: {exc}")
        state = getattr(getattr(response, "status", None), "state", None)
        ok = state == "SUCCEEDED"
        return feedback_cls(value=ok, rationale=f"EXPLAIN on warehouse {warehouse_id}: {state}")

    @scorer(name="genie_result_matches")
    def result_matches(expectations: Any = None, outputs: Any = None, trace: Any = None) -> Any:
        evidence = genie_evidence(outputs, trace)
        if evidence is None or not isinstance(expectations, dict):
            return None
        checks: list[tuple[str, bool]] = []
        expected_sql = expectations.get("expected_sql")
        if isinstance(expected_sql, str) and expected_sql:
            checks.append(("sql", _normalize_sql(evidence.sql) == _normalize_sql(expected_sql)))
        expected_columns = expectations.get("expected_columns")
        if isinstance(expected_columns, list) and expected_columns:
            actual = {c.lower() for c in evidence.columns}
            wanted = {str(c).lower() for c in expected_columns}
            checks.append(("columns", actual == wanted if strict else wanted <= actual))
        expected_rows = expectations.get("expected_row_count")
        if isinstance(expected_rows, int) and not isinstance(expected_rows, bool):
            checks.append(("row_count", evidence.row_count == expected_rows))
        if not checks:
            return None
        ok = all(matched for _, matched in checks) if strict else any(matched for _, matched in checks)
        detail = ", ".join(f"{name}={'ok' if matched else 'mismatch'}" for name, matched in checks)
        return Feedback(value=ok, rationale=detail)

    @scorer(name="genie_declared_tables_only")
    def declared_tables_only(outputs: Any = None, trace: Any = None) -> Any:
        evidence = genie_evidence(outputs, trace)
        if evidence is None or not evidence.sql:
            return None
        if evidence.space_id is None:
            return None
        if _client() is None:
            return None
        info = _space(evidence.space_id)
        if info is None or not info.tables:
            return None
        referenced = _referenced_tables(evidence.sql)
        if not referenced:
            return None
        undeclared = sorted(ref for ref in referenced if not _is_declared(ref, info.tables))
        if undeclared:
            return Feedback(
                value=False,
                rationale=f"SQL references tables not declared in the space: {', '.join(undeclared)}",
            )
        return Feedback(
            value=True,
            rationale=f"all {len(referenced)} referenced tables are declared in the space",
        )

    @scorer(name="genie_outcome_class")
    def outcome_class(expectations: Any = None, outputs: Any = None, trace: Any = None) -> Any:
        evidence = genie_evidence(outputs, trace)
        if evidence is None or not evidence.outcome:
            return None
        expected = expectations.get("expected_outcome") if isinstance(expectations, dict) else None
        if isinstance(expected, str) and expected:
            return Feedback(
                value=evidence.outcome == expected,
                rationale=f"outcome={evidence.outcome}, expected={expected}",
            )
        return Feedback(value=evidence.outcome, rationale="classified turn outcome")

    return [sql_executes, result_matches, declared_tables_only, outcome_class]
