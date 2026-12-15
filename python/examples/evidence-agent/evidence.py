"""evidence-agent — the answer contract and its two gates.

``Synthesis`` is the declared output contract (``output_schema=Synthesis`` on
the agent): every final answer is one of three typed states — ``answered``,
``refused``, ``clarify``. An ``answered`` payload must carry the evidence:
takeaways, findings that cite declared sources, figures, the executed SQL, and
caveats. A ``refused`` payload must carry a typed refusal.

Two guardrails enforce the contract:

- ``make_sql_guard`` (``before_tool``): parse-based SQL policy for the
  ``run_sql`` tool — one read-only statement over the declared relations, or a
  ``PermissionError`` the model can read and adapt to.
- ``evidence_gate`` (``output_guardrails``): the backstop. An ``answered``
  payload without findings, without executed SQL, or citing an undeclared
  source is never published — the gate returns a typed refusal, which the
  runtime turns into an ``OutputValidationError`` veto. Graceful refusals come
  from the model choosing ``status="refused"`` itself; the gate exists for the
  day it doesn't.
"""
from __future__ import annotations

import json
from enum import StrEnum
from typing import Any, Callable, Literal

import sqlglot
import sqlglot.expressions as exp
from pydantic import BaseModel, ConfigDict, Field, model_validator


class RefusalKind(StrEnum):
    """Why an answer was not produced. Mirrors the Player Insights Agent taxonomy."""

    NO_EVIDENCE = "no_evidence"
    UNSUPPORTED_CLAIM = "unsupported_claim"
    SQL_REFUSED = "sql_refused"
    UPSTREAM_ERROR = "upstream_error"


class Source(BaseModel):
    """One piece of evidence: an executed SQL statement or a Genie question."""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["sql", "genie"]
    detail: str


class Finding(BaseModel):
    """A claim the answer makes, tied to at least one declared source."""

    model_config = ConfigDict(extra="forbid")

    claim: str
    source_ids: list[str] = Field(min_length=1)


class Figure(BaseModel):
    """A number in the answer, tied to the source it was derived from."""

    model_config = ConfigDict(extra="forbid")

    label: str
    value: float
    source_id: str


class Refusal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: RefusalKind
    detail: str


class Synthesis(BaseModel):
    """The only shape a final answer may take."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["answered", "refused", "clarify"]
    takeaways: list[str] = []
    findings: list[Finding] = []
    figures: list[Figure] = []
    sources: list[Source] = []
    sql: list[str] = []
    caveats: list[str] = []
    refusal: Refusal | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "Synthesis":
        if self.status == "refused" and self.refusal is None:
            raise ValueError("status=refused requires a typed refusal")
        if self.status != "refused" and self.refusal is not None:
            raise ValueError("only status=refused may carry a refusal")
        return self


def _refusal_payload(kind: RefusalKind, detail: str) -> str:
    return Synthesis(status="refused", refusal=Refusal(kind=kind, detail=detail)).model_dump_json()


def evidence_gate(text: str) -> str | None:
    """Veto an ``answered`` payload that does not carry its evidence.

    ``None`` lets the answer through. Any other return is a typed refusal —
    with ``output_schema`` declared the runtime treats it as a veto
    (``OutputValidationError``), so an unsupported answer is never published.
    """
    try:
        doc, _ = json.JSONDecoder().raw_decode(text.lstrip())
        synthesis = Synthesis.model_validate(doc)
    except (json.JSONDecodeError, ValueError):
        return _refusal_payload(RefusalKind.NO_EVIDENCE, "final answer was not a valid Synthesis payload")
    if synthesis.status != "answered":
        return None
    source_ids = {source.id for source in synthesis.sources}
    if not synthesis.sql:
        return _refusal_payload(RefusalKind.NO_EVIDENCE, "answered without executed SQL")
    if not synthesis.findings:
        return _refusal_payload(RefusalKind.NO_EVIDENCE, "answered without findings")
    for finding in synthesis.findings:
        missing = [sid for sid in finding.source_ids if sid not in source_ids]
        if missing:
            return _refusal_payload(
                RefusalKind.UNSUPPORTED_CLAIM, f"finding cites undeclared sources: {missing}"
            )
    for figure in synthesis.figures:
        if figure.source_id not in source_ids:
            return _refusal_payload(
                RefusalKind.UNSUPPORTED_CLAIM, f"figure cites undeclared source: {figure.source_id}"
            )
    return None


_WRITE_OPS = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.TruncateTable)


def _relation(table: exp.Table) -> str:
    return ".".join(part for part in (table.catalog, table.db, table.name) if part)


def make_sql_guard(allowed_relations: set[str], *, tool_name: str = "run_sql") -> Callable[[str, dict[str, Any]], None]:
    """``before_tool`` hook: read-only SQL over the declared relations only.

    Parse-based (sqlglot), never regex: exactly one statement, a SELECT/UNION
    at the root, every table reference in ``allowed_relations`` (fully
    qualified). Raises ``PermissionError`` — the model sees the refusal and
    can adapt or answer with ``status="refused"``.
    """

    def guard_sql(name: str, args: dict[str, Any]) -> None:
        if name != tool_name:
            return
        query = args["query"] if "query" in args else ""
        statements = sqlglot.parse(query)
        if len(statements) != 1 or statements[0] is None:
            raise PermissionError(f"sql_refused: expected exactly one statement, got {len(statements)}")
        statement = statements[0]
        if not isinstance(statement, (exp.Select, exp.Union)) or any(
            node is not None for node in statement.find_all(*_WRITE_OPS)
        ):
            raise PermissionError("sql_refused: only read-only SELECT queries are allowed")
        # shortcut: a CTE alias that shadows a real table name is not resolved
        # (skipped as a CTE); upgrade to sqlglot's scope analyzer if that matters.
        cte_names = {cte.alias for cte in statement.find_all(exp.CTE)}
        for table in statement.find_all(exp.Table):
            if table.name in cte_names and not table.db and not table.catalog:
                continue
            relation = _relation(table)
            if relation not in allowed_relations:
                raise PermissionError(
                    f"sql_refused: {relation} is not a declared relation "
                    f"(allowed: {', '.join(sorted(allowed_relations))})"
                )

    return guard_sql
