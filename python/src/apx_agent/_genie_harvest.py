"""Harvest real Genie turns from MLflow traces into eval dataset records (#1323).

``apx-agent eval dataset add NAME --from-traces --genie`` reads an
experiment's traces, picks the Genie ones — by the ``apx.genie.turns`` trace
tag, or, for traces written before tagging existed, by the Genie tool span
names — and turns each Genie turn into one dataset record:

  * ``inputs``: the question and the space ID (when known),
  * ``expectations``: the generated SQL (masked per ``APX_GENIE_SQL_TRACE``),
    the result shape (column names and row count, never row values), the
    outcome class, and any human feedback on the trace mapped to
    ``user_feedback`` polarities.

Records merge on the normalized question plus space ID — newest SQL wins,
feedback accumulates — so re-running the command is idempotent on top of the
dataset's own merge-on-inputs. Questions are scrubbed of obvious personal
data (emails, phone numbers, long digit runs) unless ``--no-scrub`` is
passed. The command prints a summary: traces and turns seen, records,
deduped, scrubbed, skipped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ._audit import AuditAttrs

# Legacy selection: spans of traces written before the apx.genie.* tags
# existed. The default apx tool names, the AgentKit binding suffixes, and the
# Genie One MCP tool names. Best effort by design — custom tool names and
# wrapped spans are simply not selected.
_LEGACY_TOOL_NAMES = frozenset({"ask_genie", "query_genie", "ask_genie_agent", "ask_genie_one", "genie_ask"})
_LEGACY_SUFFIXES = ("_ask", "_poll", "_query_result")

_SCRUB_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Phone-ish: an optional + then 8+ digits mixed with ( ) . - and spaces.
_SCRUB_PHONE = re.compile(r"\+?\d[\d().\s-]{6,}\d")
_SCRUB_DIGITS = re.compile(r"\b\d{6,}\b")


@dataclass(frozen=True)
class Scrubbed:
    """The scrubbed text and how many replacements were made."""

    text: str
    replacements: int


def scrub_question(text: str) -> Scrubbed:
    """Mask obvious personal data in a harvested question.

    Emails become ``<email>``, phone-like runs ``<phone>``, and long digit
    runs (order ids, account numbers) ``<number>``. Deterministic and
    documented — this is hygiene, not a PII guarantee. ``--no-scrub`` opts
    out at the command line.
    """
    text, emails = _SCRUB_EMAIL.subn("<email>", text)
    text, digits = _SCRUB_DIGITS.subn("<number>", text)
    text, phones = _SCRUB_PHONE.subn("<phone>", text)
    return Scrubbed(text, emails + phones + digits)


def _normalize_question(text: str) -> str:
    return " ".join(text.lower().split())


@dataclass
class GenieHarvestSummary:
    """What a harvest run saw, printed by the CLI."""

    traces_seen: int = 0
    turns_seen: int = 0
    records: int = 0
    deduped: int = 0
    scrubbed: int = 0
    skipped: int = 0


@dataclass
class GenieHarvest:
    records: list[dict[str, Any]] = field(default_factory=list)
    summary: GenieHarvestSummary = field(default_factory=GenieHarvestSummary)


# ---------------------------------------------------------------------------
# Span reading
# ---------------------------------------------------------------------------


def _span_question(span: Any) -> str | None:
    """The question a Genie tool was called with, from the span's inputs."""
    inputs = getattr(span, "inputs", None)
    if isinstance(inputs, str) and inputs.strip():
        return inputs
    if isinstance(inputs, dict):
        question = inputs.get("question")
        if isinstance(question, str) and question.strip():
            return question
        # Binding tools take the question positionally; LangChain tool spans
        # record it under the single parameter name or "input".
        for key in ("input", "query", "content"):
            value = inputs.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _attr_turn(attributes: dict[str, Any]) -> dict[str, Any] | None:
    """The record fields of a span carrying apx.genie.* attributes (None if not Genie)."""
    if AuditAttrs.GENIE_MODE not in attributes:
        return None
    columns = attributes.get(AuditAttrs.GENIE_COLUMNS)
    row_count = attributes.get(AuditAttrs.GENIE_ROW_COUNT)
    return {
        "space_id": attributes.get(AuditAttrs.GENIE_SPACE_ID),
        "sql": attributes.get(AuditAttrs.GENIE_SQL),
        "columns": [c for c in str(columns).split(",") if c] if columns else [],
        "row_count": row_count if isinstance(row_count, int) else None,
        "outcome": attributes.get(AuditAttrs.GENIE_OUTCOME),
    }


def _legacy_turn(span: Any) -> dict[str, Any] | None:
    """Best-effort record fields for a pre-tagging Genie tool span (None if not Genie).

    Reads only what the tool outputs already carried: ``generated_sql`` /
    ``result_count`` from ``genie_query_tool``, the message dict from AgentKit
    ``ask``/``poll`` bindings, columns and a row count from ``query_result``
    bindings (never its rows), and the SQL list from a structured Agent mode
    result. SQL is masked per ``APX_GENIE_SQL_TRACE``.
    """
    name = getattr(span, "name", "")
    if not isinstance(name, str):
        return None
    if name not in _LEGACY_TOOL_NAMES and not name.endswith(_LEGACY_SUFFIXES):
        return None
    outputs = getattr(span, "outputs", None)
    if isinstance(outputs, str):
        # genie_tool / genie_agent_tool / genie_one_tool return plain text.
        return {"space_id": None, "sql": None, "columns": [], "row_count": None, "outcome": "answered"}
    if not isinstance(outputs, dict):
        return {"space_id": None, "sql": None, "columns": [], "row_count": None, "outcome": None}

    from . import genie_trace

    if "error" in outputs:
        return {"space_id": None, "sql": None, "columns": [], "row_count": None, "outcome": "error"}
    if "generated_sql" in outputs or "result_count" in outputs:
        sql = outputs.get("generated_sql")
        row_count = outputs.get("result_count")
        return {
            "space_id": None,
            "sql": genie_trace.prepare_sql(str(sql)) if isinstance(sql, str) and sql else None,
            "columns": [],
            "row_count": row_count if isinstance(row_count, int) else None,
            "outcome": "answered" if isinstance(sql, str) and sql else "clarification",
        }
    if "attachments" in outputs or "timed_out" in outputs:
        turn = genie_trace.turn_from_message(outputs, mode=genie_trace.MODE_BINDING)
        return {
            "space_id": turn.space_id,
            "sql": turn.sql,
            "columns": turn.columns,
            "row_count": turn.row_count,
            "outcome": turn.outcome,
        }
    if "queries" in outputs:
        sqls = [
            q["sql"]
            for q in outputs.get("queries") or []
            if isinstance(q, dict) and isinstance(q.get("sql"), str) and q["sql"]
        ]
        joined = ";\n".join(sqls)
        return {
            "space_id": None,
            "sql": genie_trace.prepare_sql(joined) if joined else None,
            "columns": [],
            "row_count": None,
            "outcome": "answered" if joined else None,
        }
    if "columns" in outputs:
        turn = genie_trace.turn_from_binding_query_result(outputs)
        return {
            "space_id": turn.space_id,
            "sql": None,
            "columns": turn.columns,
            "row_count": turn.row_count,
            "outcome": turn.outcome,
        }
    return {"space_id": None, "sql": None, "columns": [], "row_count": None, "outcome": None}


def _trace_feedback(trace: Any) -> list[str]:
    """Polarities of the trace's human assessments ("positive" / "negative")."""
    from ._labeling import _assessment_mapping, _assessment_value, _is_human_assessment, _label_polarity

    info = getattr(trace, "info", None)
    assessments = getattr(info, "assessments", None)
    if not isinstance(assessments, list):
        return []
    polarities: list[str] = []
    for assessment in assessments:
        raw = _assessment_mapping(assessment)
        if raw is None or not _is_human_assessment(raw):
            continue
        polarity = _label_polarity(_assessment_value(raw))
        if polarity is not None:
            polarities.append(polarity)
    return polarities


def _is_genie_trace(trace: Any, spans: list[Any]) -> bool:
    """Tagged with apx.genie.turns, or (older) carrying a Genie tool span."""
    info = getattr(trace, "info", None)
    tags = getattr(info, "tags", None)
    if isinstance(tags, dict) and AuditAttrs.GENIE_TRACE_TURNS in tags:
        return True
    return any(_legacy_turn_probe(span) for span in spans)


def _legacy_turn_probe(span: Any) -> bool:
    name = getattr(span, "name", "")
    return isinstance(name, str) and (
        name in _LEGACY_TOOL_NAMES or name.endswith(_LEGACY_SUFFIXES)
    )


def _record(question: str, turn: dict[str, Any], feedback: list[str]) -> dict[str, Any]:
    inputs: dict[str, Any] = {"question": question}
    if turn["space_id"]:
        inputs["space_id"] = turn["space_id"]
    expectations: dict[str, Any] = {}
    if turn["sql"]:
        expectations["expected_sql"] = turn["sql"]
    if turn["columns"]:
        expectations["expected_columns"] = turn["columns"]
    if turn["row_count"] is not None:
        expectations["expected_row_count"] = turn["row_count"]
    if turn["outcome"]:
        expectations["expected_outcome"] = turn["outcome"]
    if feedback:
        expectations["user_feedback"] = list(feedback)
    record: dict[str, Any] = {"inputs": inputs}
    if expectations:
        record["expectations"] = expectations
    return record


# ---------------------------------------------------------------------------
# The harvest
# ---------------------------------------------------------------------------


def genie_turns_for_dataset(
    experiment: str,
    *,
    filter_string: str | None,
    max_results: int | None,
    space_id: str | None = None,
    scrub: bool = True,
) -> GenieHarvest:
    """Harvest Genie turns from ``experiment``'s traces into dataset records.

    Selects traces by the ``apx.genie.turns`` trace tag (and, for older
    traces, by the Genie span names), optionally narrowed by ``filter_string``
    (the ``mlflow.search_traces`` filter) and ``space_id`` (per turn, so one
    trace can contribute turns from several spaces). Dedupes on the
    normalized question plus space ID — newest generated SQL wins, feedback
    accumulates — so re-runs are idempotent over the dataset's own
    merge-on-inputs.
    """
    from ._mlflow_tracing import search_traces_for_experiment

    kwargs: dict[str, Any] = {"return_type": "pandas", "include_spans": True}
    if filter_string:
        kwargs["filter_string"] = filter_string
    if max_results:
        kwargs["max_results"] = max_results
    df = search_traces_for_experiment(experiment, **kwargs)

    harvest = GenieHarvest()
    if "trace" not in getattr(df, "columns", []):
        return harvest
    # Dedupe keeps the first occurrence: search_traces returns newest first,
    # so the newest generated SQL wins. Feedback accumulates onto the keeper.
    kept: dict[tuple[str, str | None], dict[str, Any]] = {}
    for trace in df["trace"]:
        spans = getattr(getattr(trace, "data", None), "spans", None)
        if not isinstance(spans, list) or not _is_genie_trace(trace, spans):
            continue
        harvest.summary.traces_seen += 1
        feedback = _trace_feedback(trace)
        for span in spans:
            attributes = getattr(span, "attributes", None)
            turn = _attr_turn(attributes) if isinstance(attributes, dict) else None
            if turn is None:
                turn = _legacy_turn(span)
            if turn is None:
                continue
            harvest.summary.turns_seen += 1
            if space_id and turn["space_id"] != space_id:
                harvest.summary.skipped += 1
                continue
            question = _span_question(span)
            if not question:
                harvest.summary.skipped += 1
                continue
            if scrub:
                scrubbed = scrub_question(question)
                question = scrubbed.text
                if scrubbed.replacements:
                    harvest.summary.scrubbed += 1
            key = (_normalize_question(question), turn["space_id"] if turn["space_id"] else None)
            existing = kept.get(key)
            if existing is not None:
                harvest.summary.deduped += 1
                if feedback:
                    existing["expectations"].setdefault("user_feedback", []).extend(feedback)
                continue
            kept[key] = _record(question, turn, feedback)
    harvest.records = list(kept.values())
    harvest.summary.records = len(harvest.records)
    return harvest
