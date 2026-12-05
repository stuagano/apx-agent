"""Tag Genie Conversation API calls on MLflow traces (#1323).

Every Genie call an agent makes — through the apx factories in
:mod:`apx_agent.genie`, through ``agent.toml`` ``genie_agent`` bindings, or
through a direct ``WorkspaceClient().genie`` call in any framework — can carry
the same stable ``apx.genie.*`` span attributes, defined in
:class:`apx_agent._audit.AuditAttrs` and documented in
``docs/running/tracing.md``. This module holds the shared tagging machinery:

  * ``genie_span(space_id, mode=...)`` — a context manager that opens a TOOL
    span for a direct Genie call. Works inside any framework (LangGraph, an
    OpenAI-style function tool, a custom loop) because it only needs MLflow.
  * ``tag_genie_message(span, message, ...)`` — extract the documented
    attributes from a Genie message (SDK object or dict) and stamp them.
  * The ``tag_*`` entry points the apx tools and bindings call.

Privacy posture: row values are never recorded. Generated SQL has string
literals masked by default; ``APX_GENIE_SQL_TRACE`` selects ``full``
(verbatim), ``redacted`` (default), or ``off`` (never recorded). Tagging
never raises into a request and is a no-op without MLflow or an active span.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import time
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ._audit import AuditAttrs
from ._mlflow_tracing import current_active_span, safe_span, set_span_attribute, set_trace_tags

logger = logging.getLogger(__name__)

# Span name for BYO ``genie_span`` calls. The eval harvest selects Genie turns
# by the trace tags and span attributes, so the name is cosmetic.
GENIE_SPAN_NAME = "genie"

# Call surfaces (apx.genie.mode).
MODE_CHAT = "chat"
MODE_AGENT = "agent"
MODE_BINDING = "binding"

# Turn outcomes (apx.genie.outcome), derived from the attachments and status.
OUTCOME_ANSWERED = "answered"
OUTCOME_CLARIFICATION = "clarification"
OUTCOME_ERROR = "error"

# Status marker for calls that did not reach a final message status.
STATUS_TIMED_OUT = "TIMED_OUT"

# Documented attribute limits.
SQL_ATTR_LIMIT = 4000
_COLUMNS_ATTR_LIMIT = 2000
_ERROR_ATTR_LIMIT = 200

# APX_GENIE_SQL_TRACE: how generated SQL lands on spans. "full" records it
# verbatim, "redacted" (the default) masks string literals, "off" records no
# SQL. Read per call so tests and long-running apps see changes.
_ENV_SQL_TRACE = "APX_GENIE_SQL_TRACE"
_SQL_MODES = ("full", "redacted", "off")

# Single- and double-quoted SQL string literals, with '' and "" escapes.
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")


def sql_trace_mode() -> str:
    """The ``APX_GENIE_SQL_TRACE`` setting: ``full`` | ``redacted`` (default) | ``off``."""
    raw = os.environ.get(_ENV_SQL_TRACE)
    mode = raw.strip().lower() if isinstance(raw, str) and raw.strip() else "redacted"
    if mode not in _SQL_MODES:
        logger.warning(
            "%s=%r is not one of %s; using 'redacted'", _ENV_SQL_TRACE, raw, _SQL_MODES
        )
        return "redacted"
    return mode


def mask_sql_literals(sql: str) -> str:
    """Replace every string literal in ``sql`` with ``?`` (best effort).

    Handles the SQL-standard doubled-quote escape. This is masking for
    observability, not a parser: it never changes how the SQL runs.
    """
    return _STRING_LITERAL.sub("?", sql)


def prepare_sql(sql: str) -> str | None:
    """Apply the ``APX_GENIE_SQL_TRACE`` setting and the attribute length limit."""
    mode = sql_trace_mode()
    if mode == "off":
        return None
    text = sql if mode == "full" else mask_sql_literals(sql)
    return text[:SQL_ATTR_LIMIT]


@dataclass
class GenieTurn:
    """One Genie Conversation API turn, extracted for tagging.

    ``None``/empty fields are simply not stamped. ``to_dict`` is the shape the
    direct-space eval predict function returns and the scorers read.
    """

    space_id: str | None = None
    conversation_id: str | None = None
    message_id: str | None = None
    mode: str = MODE_CHAT
    status: str | None = None
    outcome: str = OUTCOME_ERROR
    sql: str | None = None  # already masked per APX_GENIE_SQL_TRACE
    statement_id: str | None = None
    row_count: int | None = None
    columns: list[str] = field(default_factory=list)
    latency_ms: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """The JSON-safe shape eval predict functions return and scorers read."""
        return {
            "space_id": self.space_id,
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
            "mode": self.mode,
            "status": self.status,
            "outcome": self.outcome,
            "sql": self.sql,
            "statement_id": self.statement_id,
            "row_count": self.row_count,
            "columns": list(self.columns),
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Extraction — SDK message objects and as_dict() / AgentKit dicts alike
# ---------------------------------------------------------------------------


def _field(obj: Any, key: str) -> Any:
    """Attribute-or-key read: SDK dataclasses and ``as_dict()`` dicts both work."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _status_text(status: Any) -> str | None:
    """The plain string of a MessageStatus enum, dict ``{"state": ...}``, or string."""
    if status is None:
        return None
    if isinstance(status, Enum):
        return str(status.value)
    if isinstance(status, dict):
        state = status.get("state")
        return str(state) if state is not None else None
    if isinstance(status, str) and status:
        return status
    return None


def _error_text(error: Any) -> str | None:
    """``error_type: message`` from a GenieMessage error payload, truncated."""
    if error is None:
        return None
    if isinstance(error, str):
        return error[:_ERROR_ATTR_LIMIT]
    kind = _field(error, "type") or _field(error, "code") or _field(error, "error") or type(error).__name__
    message = _field(error, "message")
    text = f"{kind}: {message}" if message else str(kind)
    return text[:_ERROR_ATTR_LIMIT]


def _attachment_text(attachment: Any) -> str | None:
    content = _field(_field(attachment, "text"), "content")
    return content if isinstance(content, str) and content else None


def _attachment_query(attachment: Any) -> Any:
    query = _field(attachment, "query")
    sql = _field(query, "query")
    return query if isinstance(sql, str) and sql else None


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _metadata_row_count(query: Any) -> int | None:
    """Row count Genie reports on the query attachment, without fetching rows."""
    return _int_or_none(_field(_field(query, "query_result_metadata"), "row_count"))


def _classify(status: str | None, *, has_sql: bool, has_text: bool, error: str | None) -> str:
    """answered / clarification / error from the message's status and attachments.

    A COMPLETED message with a query attachment answered with data. A COMPLETED
    text-only message is Genie asking back (a clarification or a decline).
    Anything else — a failure status, an error payload, an empty message — is
    an error for eval purposes.
    """
    if error is not None:
        return OUTCOME_ERROR
    if status is not None and status != "COMPLETED":
        return OUTCOME_ERROR
    if has_sql:
        return OUTCOME_ANSWERED
    if has_text:
        return OUTCOME_CLARIFICATION
    return OUTCOME_ERROR


def _columns_from_statement(statement_response: Any) -> list[str]:
    """Column names (never values) from a statement response's manifest schema."""
    columns = _field(_field(_field(statement_response, "manifest"), "schema"), "columns")
    if not isinstance(columns, (list, tuple)):
        return []
    names = [_field(column, "name") for column in columns]
    return [name for name in names if isinstance(name, str) and name]


def _row_count_from_statement(statement_response: Any) -> int | None:
    return _int_or_none(_field(_field(statement_response, "manifest"), "total_row_count"))


def turn_from_message(
    message: Any,
    *,
    mode: str,
    space_id: str | None = None,
    statement_response: Any = None,
    latency_ms: int | None = None,
) -> GenieTurn:
    """Build a ``GenieTurn`` from a Genie message (SDK object or dict).

    Accepts the message shapes of every chat-mode surface: the SDK
    ``GenieMessage`` and the dict AgentKit's ``ask`` / ``poll`` binding tools
    return (a ``GenieMessage.as_dict()`` with reference fields merged in).
    Fields absent from the message stay unset. Generated SQL is masked per
    ``APX_GENIE_SQL_TRACE``.
    """
    attachments = _field(message, "attachments")
    attachments = attachments if isinstance(attachments, (list, tuple)) else []
    texts = [_attachment_text(att) for att in attachments]
    queries = [_attachment_query(att) for att in attachments]
    query = next((q for q in queries if q is not None), None)
    raw_sql = _field(query, "query") if query is not None else None
    sql = prepare_sql(str(raw_sql)) if isinstance(raw_sql, str) else None
    statement_id = _field(query, "statement_id") if query is not None else None
    row_count = _row_count_from_statement(statement_response)
    if row_count is None and query is not None:
        row_count = _metadata_row_count(query)
    msg_space = _field(message, "space_id")
    msg_id = _field(message, "message_id") or _field(message, "id")
    status = _status_text(_field(message, "status"))
    if _field(message, "timed_out") is True and status != "COMPLETED":
        status = STATUS_TIMED_OUT
    error = _error_text(_field(message, "error"))
    return GenieTurn(
        space_id=space_id or (str(msg_space) if isinstance(msg_space, str) else None),
        conversation_id=_as_str(_field(message, "conversation_id")),
        message_id=_as_str(msg_id),
        mode=mode,
        status=status,
        outcome=_classify(
            status,
            has_sql=isinstance(raw_sql, str) and bool(raw_sql),
            has_text=any(texts),
            error=error,
        ),
        sql=sql,
        statement_id=str(statement_id) if isinstance(statement_id, str) else None,
        row_count=row_count,
        columns=_columns_from_statement(statement_response),
        latency_ms=latency_ms,
        error=error,
    )


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def turn_from_binding_query_result(result: dict[str, Any], *, latency_ms: int | None = None) -> GenieTurn:
    """Build a ``GenieTurn`` from an AgentKit ``<id>_query_result`` result dict.

    The dict carries column dicts, a total row count and the statement status —
    never the SQL and never the rows (rows stay unread here by design).
    """
    state = _status_text(result.get("status"))
    columns = result.get("columns")
    names = (
        [name for name in (_field(column, "name") for column in columns) if isinstance(name, str) and name]
        if isinstance(columns, list)
        else []
    )
    outcome = OUTCOME_ANSWERED if state == "SUCCEEDED" else OUTCOME_ERROR
    error = None if outcome == OUTCOME_ANSWERED else f"statement status: {state}"
    return GenieTurn(
        space_id=_as_str(result.get("space_id")),
        conversation_id=_as_str(result.get("conversation_id")),
        message_id=_as_str(result.get("message_id")),
        mode=MODE_BINDING,
        status=state,
        outcome=outcome,
        row_count=_int_or_none(result.get("total_row_count")),
        columns=names,
        latency_ms=latency_ms,
        error=error,
    )


def turn_from_genie_one_state(state: dict[str, Any], *, latency_ms: int | None = None) -> GenieTurn:
    """Build a ``GenieTurn`` from a Genie One MCP state dict (mode ``binding``, no space)."""
    status = _as_str(state.get("status"))
    answer = state.get("final_answer")
    answered = status == "completed" and isinstance(answer, str) and bool(answer.strip())
    return GenieTurn(
        conversation_id=_as_str(state.get("conversation_id")),
        message_id=_as_str(state.get("response_id")),
        mode=MODE_BINDING,
        status=status.upper() if isinstance(status, str) else None,
        outcome=OUTCOME_ANSWERED if answered else OUTCOME_ERROR,
        latency_ms=latency_ms,
        error=None if answered else "Genie One did not finish with an answer",
    )


def turn_from_agent_response(
    response: dict[str, Any],
    *,
    space_id: str | None = None,
    report: str | None = None,
    sql: str | None = None,
    latency_ms: int | None = None,
) -> GenieTurn:
    """Build a ``GenieTurn`` from a Genie Agent mode (Responses API) response dict.

    Agent mode answers over SSE with a response object, not a GenieMessage, so
    there is no message ID and no result metadata: the SQL is what the agent
    streamed, and row shape is not recorded. ``report``/``sql`` come from the
    caller's parse of the completed response (``sql`` is masked here).
    """
    status = _as_str(response.get("status"))
    error = _error_text(response.get("error"))
    answered = status == "completed" and error is None and isinstance(report, str) and bool(report)
    return GenieTurn(
        space_id=space_id,
        conversation_id=_as_str(response.get("conversation_id")),
        mode=MODE_AGENT,
        status=status.upper() if isinstance(status, str) else None,
        outcome=OUTCOME_ANSWERED if answered else OUTCOME_ERROR,
        sql=prepare_sql(sql) if isinstance(sql, str) and sql else None,
        latency_ms=latency_ms,
        error=error if error is not None else (None if answered else f"status: {status}"),
    )


def turn_from_error(
    error: BaseException,
    *,
    mode: str,
    space_id: str | None = None,
    latency_ms: int | None = None,
    status: str | None = None,
) -> GenieTurn:
    """Build an error ``GenieTurn`` for a call that raised."""
    return GenieTurn(
        space_id=space_id,
        mode=mode,
        status=status,
        outcome=OUTCOME_ERROR,
        latency_ms=latency_ms,
        error=_error_text(f"{type(error).__name__}: {error}"),
    )


# ---------------------------------------------------------------------------
# Stamping — attributes on the span, selection tags on the trace
# ---------------------------------------------------------------------------

# Per-trace accumulator for the apx.genie.space_ids / apx.genie.turns trace
# tags. Trace tags cannot be read back cheaply in-request, so the count is
# process-local: it is exact for traces this process served and undercounts
# turns a previous process served. Bounded; oldest evicted.
_TRACE_TAGS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_TRACE_TAGS_MAX = 4096


def _trace_tags(trace_id: str, space_id: str | None) -> dict[str, str]:
    entry = _TRACE_TAGS.get(trace_id)
    if entry is None:
        entry = {"spaces": set(), "turns": 0}
        _TRACE_TAGS[trace_id] = entry
        while len(_TRACE_TAGS) > _TRACE_TAGS_MAX:
            _TRACE_TAGS.popitem(last=False)
    else:
        _TRACE_TAGS.move_to_end(trace_id)
    if space_id:
        entry["spaces"].add(space_id)
    entry["turns"] += 1
    tags = {AuditAttrs.GENIE_TRACE_TURNS: str(entry["turns"])}
    if entry["spaces"]:
        tags[AuditAttrs.GENIE_TRACE_SPACE_IDS] = ",".join(sorted(entry["spaces"]))
    return tags


def stamp_genie_turn(span: Any, turn: GenieTurn) -> None:
    """Stamp ``turn`` on ``span`` (or the active span) and tag the trace.

    Never raises and never breaks a request: a ``None`` span (no MLflow, no
    active span) is a no-op, and any stamping failure is logged at debug.
    """
    try:
        target = span if span is not None else current_active_span()
        if target is None:
            return
        set_span_attribute(target, AuditAttrs.GENIE_MODE, turn.mode)
        set_span_attribute(target, AuditAttrs.GENIE_OUTCOME, turn.outcome)
        if turn.space_id:
            set_span_attribute(target, AuditAttrs.GENIE_SPACE_ID, turn.space_id)
        if turn.conversation_id:
            set_span_attribute(target, AuditAttrs.GENIE_CONVERSATION_ID, turn.conversation_id)
        if turn.message_id:
            set_span_attribute(target, AuditAttrs.GENIE_MESSAGE_ID, turn.message_id)
        if turn.status:
            set_span_attribute(target, AuditAttrs.GENIE_STATUS, turn.status)
        if turn.sql:
            set_span_attribute(target, AuditAttrs.GENIE_SQL, turn.sql)
        if turn.statement_id:
            set_span_attribute(target, AuditAttrs.GENIE_STATEMENT_ID, turn.statement_id)
        if turn.row_count is not None:
            set_span_attribute(target, AuditAttrs.GENIE_ROW_COUNT, turn.row_count)
        if turn.columns:
            set_span_attribute(
                target, AuditAttrs.GENIE_COLUMNS, ",".join(turn.columns)[:_COLUMNS_ATTR_LIMIT]
            )
        if turn.latency_ms is not None:
            set_span_attribute(target, AuditAttrs.GENIE_LATENCY_MS, turn.latency_ms)
        if turn.error:
            set_span_attribute(target, AuditAttrs.GENIE_ERROR, turn.error)
        try:
            trace_id = target.trace_id
        except AttributeError:
            trace_id = None
        if isinstance(trace_id, str) and trace_id:
            set_trace_tags(_trace_tags(trace_id, turn.space_id))
    except Exception as exc:  # pragma: no cover — defensive; tagging never breaks a call
        logger.debug("Genie trace tagging failed (continuing): %s", exc)


def stamp_result_shape(columns: list[str], row_count: int) -> None:
    """Stamp result shape (column names, row count) on the active span.

    For call surfaces that read the query result after the message was tagged
    (``genie_query_tool``): the row fetch is where the real column list and
    fetched count are known. Never raises.
    """
    try:
        span = current_active_span()
        if span is None:
            return
        if columns:
            set_span_attribute(span, AuditAttrs.GENIE_COLUMNS, ",".join(columns)[:_COLUMNS_ATTR_LIMIT])
        set_span_attribute(span, AuditAttrs.GENIE_ROW_COUNT, row_count)
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("Genie result-shape tagging failed (continuing): %s", exc)


# ---------------------------------------------------------------------------
# Public BYO API
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def genie_span(space_id: str | None = None, *, mode: str = MODE_CHAT) -> Iterator[Any]:
    """Open a TOOL span for a direct Genie call, in any framework.

    Wrap your own ``WorkspaceClient().genie`` call — or any Genie client — and
    pass the response to :func:`tag_genie_message`. The helper never wraps,
    patches, or subclasses a Databricks client; it only needs an active MLflow
    span (one is created here) and no-ops when MLflow is absent. Wall-clock
    ``apx.genie.latency_ms`` is stamped on exit.

    Plain Python::

        with genie_span(SPACE_ID, mode="chat") as span:
            msg = ws.genie.start_conversation_and_wait(SPACE_ID, "What were sales?")
            tag_genie_message(span, msg)

    A LangGraph tool node::

        @tool
        def ask_sales(question: str) -> str:
            with genie_span(SPACE_ID, mode="chat") as span:
                msg = ws.genie.start_conversation_and_wait(SPACE_ID, question)
                tag_genie_message(span, msg)
            return msg.attachments[0].text.content

    An OpenAI-style function tool::

        def ask_sales(question: str) -> str:
            with genie_span(SPACE_ID, mode="chat") as span:
                msg = ws.genie.start_conversation_and_wait(SPACE_ID, question)
                tag_genie_message(span, msg)
            return msg.attachments[0].text.content

    Args:
        space_id: The Genie space ID, or ``None`` for Genie One (workspace-wide).
        mode: ``chat`` | ``agent`` | ``binding`` — the call surface.
    """
    start = time.monotonic()
    with safe_span(GENIE_SPAN_NAME, span_type="TOOL") as span:
        if span is not None:
            set_span_attribute(span, AuditAttrs.GENIE_MODE, mode)
            if space_id:
                set_span_attribute(span, AuditAttrs.GENIE_SPACE_ID, space_id)
        try:
            yield span
        finally:
            set_span_attribute(span, AuditAttrs.GENIE_LATENCY_MS, int((time.monotonic() - start) * 1000))


def tag_genie_message(
    span: Any,
    message: Any,
    *,
    statement_response: Any = None,
    mode: str | None = None,
    space_id: str | None = None,
    latency_ms: int | None = None,
) -> GenieTurn:
    """Extract the ``apx.genie.*`` attributes from a Genie message and stamp them.

    ``message`` is the SDK ``GenieMessage`` a Conversation API call returned
    (or a dict of the same shape). Pass the ``statement_response`` of a
    ``get_message_query_result*`` call to also record the result shape —
    column names and row count, never row values. ``span`` may be ``None``:
    the current active span is tagged instead, and with no active span the
    call is a no-op. Returns the extracted :class:`GenieTurn` either way, so
    callers can inspect what was (or would have been) recorded. Never raises.
    """
    try:
        turn = turn_from_message(
            message,
            mode=mode if isinstance(mode, str) and mode else MODE_CHAT,
            space_id=space_id,
            statement_response=statement_response,
            latency_ms=latency_ms,
        )
        stamp_genie_turn(span, turn)
        return turn
    except Exception as exc:  # pragma: no cover — defensive; tagging never breaks a call
        logger.debug("tag_genie_message failed (continuing): %s", exc)
        return GenieTurn(mode=mode if isinstance(mode, str) and mode else MODE_CHAT)


# ---------------------------------------------------------------------------
# Entry points the apx tools and agent.toml bindings call
# ---------------------------------------------------------------------------


def tag_binding_result(tool_name: str, result: Any, *, latency_ms: int | None = None) -> None:
    """Tag the active span from an ``agent.toml`` ``genie_agent`` binding result.

    AgentKit's ``<id>_ask`` / ``<id>_poll`` tools return a message dict;
    ``<id>_query_result`` returns columns and a row count. Only the fields
    actually present are tagged. Never raises.
    """
    try:
        if not isinstance(result, dict):
            return
        if tool_name.endswith("_query_result"):
            turn = turn_from_binding_query_result(result, latency_ms=latency_ms)
        else:
            turn = turn_from_message(result, mode=MODE_BINDING, latency_ms=latency_ms)
        stamp_genie_turn(None, turn)
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("Genie binding tagging failed (continuing): %s", exc)


def tag_genie_error(
    error: BaseException,
    *,
    mode: str,
    space_id: str | None = None,
    latency_ms: int | None = None,
    status: str | None = None,
) -> None:
    """Tag the active span for a Genie call that raised. Never raises."""
    try:
        stamp_genie_turn(
            None,
            turn_from_error(error, mode=mode, space_id=space_id, latency_ms=latency_ms, status=status),
        )
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("Genie error tagging failed (continuing): %s", exc)


def tag_agent_response(
    response: Any,
    *,
    space_id: str,
    report: str | None = None,
    sql: str | None = None,
    latency_ms: int | None = None,
) -> None:
    """Tag the active span from a Genie Agent mode response dict. Never raises."""
    try:
        if not isinstance(response, dict):
            return
        stamp_genie_turn(
            None,
            turn_from_agent_response(
                response, space_id=space_id, report=report, sql=sql, latency_ms=latency_ms
            ),
        )
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("Genie agent tagging failed (continuing): %s", exc)


def tag_genie_one_state(state: Any, *, latency_ms: int | None = None) -> None:
    """Tag the active span from a Genie One MCP state dict. Never raises."""
    try:
        if not isinstance(state, dict):
            return
        stamp_genie_turn(None, turn_from_genie_one_state(state, latency_ms=latency_ms))
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("Genie One tagging failed (continuing): %s", exc)
