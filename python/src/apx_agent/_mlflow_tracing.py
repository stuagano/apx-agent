"""MLflow tracing helpers for the compile / ChatAgent / /invocations path.

Replaces the bucket-3 custom ``_trace.py`` machinery for the supported runtime
with native MLflow spans. Traces emitted via these helpers flow into:

  * The MLflow UI (any tracking URI — Databricks Managed MLflow, OSS, local)
  * Databricks Agent Evaluation (trace-based scorers)
  * Databricks AI Playground / Review App
  * BigQuery Agent Analytics (when configured)

Design principles:

  1. **No-op when MLflow is missing.** ``safe_span`` returns a null context
     manager so the compile path works without the ``eval`` extra installed.
     Users opt into MLflow tracing by installing it.

  2. **Autolog by default.** ``mlflow.langchain.autolog()`` is the standard
     path for LangChain/LangGraph trace capture. Users can opt out with
     ``APX_AGENT_MLFLOW_AUTOLOG=0`` if model artifact logging overhead matters
     more than complete auto-instrumentation.

  3. **No forced tracking URI.** We never call ``mlflow.set_tracking_uri``.
     The user (or Databricks env) configures the destination; we just emit.

  4. **Errors during tracing must not break requests.** Every helper catches
     and logs; the agent runs even if span emission fails.

Encoded conventions:

  * Top-level ``ChatAgent.predict`` / ``predict_stream`` → span_type=AGENT
  * ``/invocations`` route handler → span_type=CHAIN
  * Compiled graph invocation → span_type=CHAIN
  * Individual tool dispatch → span_type=TOOL
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Export-error buffer — read by /_apx/probe/checks for the mlflow_export check
# ---------------------------------------------------------------------------

# Bounded deque of recent export-failure log messages.  The probe reads from
# this to detect the FEVM/private-link blob-storage footgun without injecting
# test traces.
_mlflow_export_errors: collections.deque[str] = collections.deque(maxlen=20)


class _ExportErrorCapture(logging.Handler):
    """Capture WARNING+ messages from the MLflow v3 exporter into a deque."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.WARNING:
            _mlflow_export_errors.append(self.format(record))


def _install_export_error_handler() -> None:
    """Attach the capture handler to the MLflow v3 tracing exporter logger.

    Called once at module import.  Safe to call multiple times — the guard
    skips reinstall if our handler is already present.
    """
    target = logging.getLogger("mlflow.tracing.export.mlflow_v3")
    for h in target.handlers:
        if isinstance(h, _ExportErrorCapture):
            return
    handler = _ExportErrorCapture()
    handler.setFormatter(logging.Formatter("%(message)s"))
    target.addHandler(handler)
    # Ensure WARNING-level messages propagate even if the root logger is higher.
    if target.level == logging.NOTSET or target.level > logging.WARNING:
        target.setLevel(logging.WARNING)


_install_export_error_handler()


# ---------------------------------------------------------------------------
# Availability + setup
# ---------------------------------------------------------------------------


def is_mlflow_available() -> bool:
    """Return True iff MLflow's tracing API is importable."""
    try:
        import mlflow  # noqa: F401
    except ImportError:
        return False
    return True


def mlflow_filter_literal(value: str) -> str:
    """Quote ``value`` as a string literal for an MLflow search filter.

    MLflow's filter parser strips the outer quotes and does no unescaping, so
    SQL-style doubling (``''``) or backslash escapes would be matched
    literally. The only safe form is a quote character absent from the value.
    Raises ``ValueError`` when the value contains both quote characters.
    """
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    raise ValueError(
        f"{value!r} contains both ' and \" and cannot be expressed in an MLflow filter"
    )


def _resolve_experiment_id(experiment: str) -> str:
    """Resolve an experiment name/path (or id) to an experiment id.

    Raises ``ValueError`` if ``experiment`` is neither a known experiment name
    nor a valid experiment id, so a mistyped/missing experiment surfaces as an
    error rather than mis-reporting a failed read as "no traces".
    """
    import mlflow

    by_name = mlflow.get_experiment_by_name(experiment)
    if by_name is not None:
        return by_name.experiment_id
    # Not a known name — maybe it's already an id. Validate it exists.
    try:
        exp = mlflow.get_experiment(experiment)
    except Exception:
        exp = None
    if exp is not None:
        return exp.experiment_id
    raise ValueError(
        f"MLflow experiment {experiment!r} not found "
        "(neither a known experiment name nor a valid experiment id)"
    )


def search_traces_for_experiment(experiment: str, **kwargs: Any) -> Any:
    """Search MLflow traces scoped to one experiment, given its name or id.

    Resolves ``experiment`` to an id and calls
    ``mlflow.search_traces(locations=[id], **kwargs)``. The ``locations``
    selector matters: mlflow 3.x ``search_traces`` has **no**
    ``experiment_names`` parameter (passing it raises ``TypeError``), and
    ``experiment_ids`` is deprecated in favour of ``locations``. Pass-through
    kwargs (``filter_string``, ``max_results``, ``include_spans``, …) are
    forwarded unchanged, so callers keep full control of the query.
    """
    import mlflow

    exp_id = _resolve_experiment_id(experiment)
    return mlflow.search_traces(locations=[exp_id], **kwargs)


def search_traces_kwargs(filter_string: str | None, max_results: int | None) -> dict[str, Any]:
    """Optional ``search_traces`` arguments, included only when truthy.

    ``filter_string`` and ``max_results`` are added only when truthy, so an
    empty filter and a ``max_results`` of 0 leave the search at its defaults.
    Callers spread this over their own base arguments.
    """
    kwargs: dict[str, Any] = {}
    if filter_string:
        kwargs["filter_string"] = filter_string
    if max_results:
        kwargs["max_results"] = max_results
    return kwargs


def enable_langchain_autolog() -> bool:
    """Turn on ``mlflow.langchain.autolog()`` for deep auto-tracing.

    This auto-instruments every LangChain / LangGraph call (LLM invocations,
    tool calls, graph nodes) into MLflow traces. Costs ~30s overhead per run
    in some configurations (model logging side-effect), so callers can opt out
    with ``APX_AGENT_MLFLOW_AUTOLOG=0``.

    Returns True if autolog was enabled; False if MLflow isn't installed.
    """
    try:
        import mlflow.langchain as _lc
    except ImportError:
        logger.warning(
            "Cannot enable LangChain autolog: mlflow not installed. "
            "Install apx-agent[eval]."
        )
        return False
    try:
        _lc.autolog()
        logger.info("Enabled mlflow.langchain.autolog() — deep LangGraph tracing")
        return True
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("Failed to enable LangChain autolog: %s", exc)
        return False


def autolog_if_env() -> None:
    """Enable LangChain autolog unless ``APX_AGENT_MLFLOW_AUTOLOG=0``.

    MLflow autolog is the primary tracing path for LangChain/LangGraph apps.
    Set ``APX_AGENT_MLFLOW_AUTOLOG=0`` to force it off when startup/model
    artifact overhead is unacceptable.
    """
    _autolog_raw = os.environ.get("APX_AGENT_MLFLOW_AUTOLOG")
    if _autolog_raw is None or _autolog_raw.strip().lower() in ("1", "true", "yes"):
        enable_langchain_autolog()


# ---------------------------------------------------------------------------
# Active session — the turn's session key, readable by tools
# ---------------------------------------------------------------------------

# The session key the current turn runs under (the principal-scoped
# thread_id / session_id / conversation id). Bound where the trace session is
# resolved — every AGENT root span and ``set_trace_session`` — so tools that keep
# per-session state (Genie follow-ups, #1254) read the same key the trace groups
# by. Empty string = no session. Never reset: each request runs in its own
# context, and an AGENT root span rebinds it (possibly to empty) every turn.
_ACTIVE_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar(
    "apx_active_session", default=""
)


def current_session_id() -> str | None:
    """Return the session key of the running turn, or ``None`` when sessionless."""
    return _ACTIVE_SESSION.get() or None


# The cross-hop conversation id (#1391): the value a validated inbound
# ``x-apx-conversation`` header carried, or the turn's resolved conversation
# id (inbound, else local session) where the host resolves it. Outbound calls
# read it so one conversation id travels a whole multi-agent conversation.
# Trace metadata only — never a thread id, checkpoint key, store key, or auth
# input. Not reset: each request runs in its own context and the inbound
# hosts rebind it (possibly to None) every turn.
_ACTIVE_CONVERSATION: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "apx_active_conversation", default=None
)


def current_conversation_id() -> str | None:
    """Return the conversation id outbound calls should propagate this turn.

    The inbound id when this hop received a valid one, else the turn's local
    session id — so the first hop of a conversation originates the id.
    """
    return _ACTIVE_CONVERSATION.get() or current_session_id()


def set_active_conversation(conversation_id: str | None) -> None:
    """Bind the turn's resolved conversation id (inbound, else local session)."""
    _ACTIVE_CONVERSATION.set(conversation_id)


def stamp_trace_conversation(conversation_id: str | None) -> None:
    """Stamp ``mlflow.trace.session`` with the cross-hop conversation id (#1391).

    Unlike ``set_trace_session`` this never rebinds ``_ACTIVE_SESSION``:
    tools keep per-session state keyed by the LOCAL session id while traces
    group by the conversation. Metadata only; never raises — a request must
    not fail because tracing failed.
    """
    if not conversation_id or not is_mlflow_available():
        return
    import mlflow

    try:
        mlflow.update_current_trace(
            metadata={TRACE_SESSION_METADATA_KEY: str(conversation_id)}
        )
    except Exception as exc:
        logger.debug("Failed to stamp trace conversation: %s", exc)


# ---------------------------------------------------------------------------
# Span helpers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def safe_span(
    name: str,
    *,
    span_type: str = "UNKNOWN",
    inputs: Any = None,
    attributes: dict[str, Any] | None = None,
):
    """Context manager wrapping ``mlflow.start_span`` with belt-and-suspenders
    safety.

    No-ops if:
      * MLflow isn't installed
      * ``mlflow.start_span`` raises (e.g. tracking misconfigured)

    The wrapped block always runs to completion regardless of tracing state —
    a request must never fail because tracing failed.

    Args:
        name: Human-readable span name (e.g. ``"ChatAgent.predict"``).
        span_type: One of MLflow's SpanType strings — ``"AGENT"``, ``"CHAIN"``,
            ``"TOOL"``, ``"LLM"``, ``"RETRIEVER"``, etc. Defaults to
            ``"UNKNOWN"`` if a more specific type isn't obvious.
        inputs: Optional input payload (must be JSON-serializable; MLflow
            stringifies).
        attributes: Optional dict of extra attributes for the span. When it
            includes ``apx.session.id``, the enclosing trace is automatically
            tagged with ``mlflow.trace.session`` so multi-turn traces group
            in the MLflow UI — session stamping is the framework default,
            not a call-site responsibility.

    Every AGENT-typed span (the top-level predict / invoke root spans) also
    gets the harness version and version-correlation identity stamped
    automatically — call sites no longer stamp either by hand.

    Usage::

        with safe_span("ChatAgent.predict", span_type="AGENT",
                       attributes={"message_count": 3}) as span:
            result = do_work()
            if span is not None:
                span.set_outputs(result)
    """
    session = attributes.get("apx.session.id") if attributes else None
    if span_type == "AGENT" or session:
        # An AGENT root span starts a turn: rebind so a sessionless turn never
        # inherits a previous turn's session in a reused context.
        _ACTIVE_SESSION.set(str(session) if session else "")
    if not is_mlflow_available():
        yield None
        return

    import mlflow

    try:
        cm = mlflow.start_span(name=name, span_type=span_type)
    except Exception as exc:
        logger.debug("mlflow.start_span failed (continuing without trace): %s", exc)
        yield None
        return

    try:
        with cm as span:
            try:
                if inputs is not None and span is not None:
                    span.set_inputs(inputs)
                if attributes and span is not None:
                    for k, v in attributes.items():
                        span.set_attribute(k, v)
            except Exception as exc:  # pragma: no cover — defensive
                logger.debug("Failed to set span inputs/attrs: %s", exc)
            # Session grouping is a framework default, not opt-in: any span
            # carrying apx.session.id gets its trace tagged so multi-turn
            # traces group in the MLflow UI. No call-site opt-in required.
            if attributes and span is not None:
                set_trace_session(span, attributes.get("apx.session.id"))
            # Harness + version-correlation identity is likewise a default on
            # every AGENT-typed (top-level) span — call sites used to stamp
            # both by hand on all 4 root spans. Gated on AGENT so inner
            # CHAIN/TOOL spans stay clean. Late import: _audit imports this
            # module, so a top-level import would be circular.
            if span_type == "AGENT" and span is not None:
                from ._audit import stamp_harness_version, stamp_version_correlation
                from ._resolved_versions import stamp_resolved_versions

                stamp_harness_version(span)
                stamp_version_correlation(span)
                stamp_resolved_versions(span)
            yield span
    except Exception as exc:
        logger.debug("Exception during traced block (re-raising): %s", exc)
        raise


def set_span_outputs(span: Any, outputs: Any) -> None:
    """Safely call ``span.set_outputs(...)`` — no-op if span is None or fails."""
    if span is None:
        return
    try:
        span.set_outputs(outputs)
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("Failed to set span outputs: %s", exc)


def set_span_attribute(span: Any, key: str, value: Any) -> None:
    """Safely set a single attribute on a span — no-op if span is None."""
    if span is None:
        return
    try:
        span.set_attribute(key, value)
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("Failed to set span attribute %r: %s", key, exc)


# Canonical MLflow trace-metadata key that groups multi-turn traces into one
# session in the MLflow / Databricks trace UI. Mirrors
# ``mlflow.entities.TraceMetadataKey.TRACE_SESSION`` ("mlflow.trace.session").
# Hardcoded so this module stays import-light (no mlflow import at top level).
TRACE_SESSION_METADATA_KEY = "mlflow.trace.session"


def set_trace_session(span, session_id, attributes=None):
    """Tag the ACTIVE trace with the chat session so per-turn traces group.

    Every chat turn is its own trace (own trace_id) by design; MLflow groups
    turns into a single *session* when the trace carries
    ``metadata['mlflow.trace.session']``. The framework already keys
    conversation memory off ``session_id``/``thread_id``/``conversation_id``
    but never stamped it on the trace, so each turn showed up as an isolated
    trace.

    ``safe_span`` calls this automatically whenever the span attributes carry
    ``apx.session.id`` — session stamping is the framework default, not a
    call-site responsibility. Call it explicitly only when the session id is
    resolved *after* span entry (e.g. the responses agent's ``thread_id``
    fallback chain). The function is idempotent.

    Resolution order (first non-empty wins):

      1. ``attributes['apx.session.id']`` -- the value the root span already
         stamped (single source of truth; matches the AuditAttrs.SESSION_ID
         span attribute).
      2. The explicit ``session_id`` argument.

    Also sets the ``apx.session.id`` attribute on ``span`` when it resolved
    from the argument, so span-level filtering sees the same value. Never
    raises -- tracing must not break a turn.
    """
    try:
        resolved = session_id
        if attributes:
            resolved = attributes.get("apx.session.id") or resolved
        if not resolved:
            return
        sid = str(resolved)
        _ACTIVE_SESSION.set(sid)
        if is_mlflow_available():
            import mlflow

            try:
                mlflow.update_current_trace(metadata={TRACE_SESSION_METADATA_KEY: sid})
            except Exception as exc:
                logger.debug("Failed to stamp trace session: %s", exc)
        if span is not None:
            try:
                span.set_attribute("apx.session.id", sid)
            except Exception:
                pass
    except Exception:  # pragma: no cover -- defensive; never break a turn
        return


def set_trace_tags(tags: dict[str, str]) -> None:
    """Safely set trace-level tags on the ACTIVE trace.

    Trace tags (unlike span attributes) are readable from a metadata-only
    ``search_traces(include_spans=False)`` — which is how ``canary analyze``
    partitions traffic. No-op when MLflow is missing, no trace is active, or
    the write fails: a request must never fail because tagging failed.
    """
    if not tags or not is_mlflow_available():
        return
    import mlflow

    try:
        mlflow.update_current_trace(tags=tags)
    except Exception as exc:
        logger.debug("Failed to set trace tags %r: %s", sorted(tags), exc)


def emit_progress(message: str, **attributes: Any) -> None:
    """Record a progress marker as an event on the current active MLflow span.

    Surfaces tool progress (e.g. a SQL-warehouse cold-start) in the trace
    without streaming. No-ops safely when MLflow is absent or there is no
    active span — never raises into the caller.
    """
    try:
        from mlflow.entities import SpanEvent

        span = current_active_span()
        if span is None:
            return
        attrs: dict[str, Any] = {"message": message}
        attrs.update({k: str(v) for k, v in attributes.items()})
        span.add_event(SpanEvent(name="apx.progress", attributes=attrs))
    except Exception:  # pragma: no cover — tracing must never break a tool
        return


def current_active_span() -> Any:
    """Return the currently active MLflow span, or ``None``.

    Used by callbacks that fire inside an outer span (e.g. LangChain's
    autolog spans, or apx-agent's own predict span) to attach audit
    attributes without owning the span lifecycle themselves.

    Returns ``None`` when MLflow isn't installed, no span is active,
    or the lookup raises — never raises itself.
    """
    try:
        import mlflow
        return mlflow.get_current_active_span()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Response id ↔ trace id (#1406)
# ---------------------------------------------------------------------------

# A served Responses turn's response id CARRIES the turn's trace id, so a
# trace can be found from a response with no join table: ``resp-<hex>`` where
# ``<hex>`` is the turn's OpenTelemetry trace id — the same id MLflow records
# as ``tr-<hex>`` (v3) or ``trace:/<location>/<hex>`` (v4).
RESPONSE_ID_PREFIX = "resp-"


def response_id_for_current_trace() -> str | None:
    """Derive the turn's response id from the active trace.

    Returns ``resp-<hex>`` (see above), or ``None`` when MLflow is missing or
    no span is active — the caller falls back to a random id, so an untraced
    turn keeps the legacy ``resp-<12 random hex>`` shape. Never raises:
    tracing must not break a request.
    """
    span = current_active_span()
    if span is None:
        return None
    try:
        trace_id = span.trace_id  # "tr-<hex>" or "trace:/<location>/<hex>"
        if not trace_id:
            return None
        return RESPONSE_ID_PREFIX + trace_id.rsplit("/", 1)[-1].removeprefix("tr-")
    except Exception:
        return None


def trace_id_for_response_id(response_id: str) -> str | None:
    """Map a derived ``resp-<hex>`` response id back to its MLflow trace id.

    Inverse of :func:`response_id_for_current_trace`; returns the v3 form
    ``tr-<hex>``. Returns ``None`` for legacy random ids (their turn was
    never traced) and malformed values.
    """
    if not response_id.startswith(RESPONSE_ID_PREFIX):
        return None
    hex_part = response_id[len(RESPONSE_ID_PREFIX):]
    if len(hex_part) != 32 or any(c not in "0123456789abcdef" for c in hex_part):
        return None
    return f"tr-{hex_part}"


def inject_tracing_headers(headers: dict[str, str]) -> dict[str, str]:
    """Add MLflow distributed-tracing headers to an outbound request's headers.

    Call on the **client** side of an inter-agent (A2A) or service HTTP call so
    the remote agent continues *this* trace instead of starting a new root trace.
    Mutates and returns ``headers``.

    Raw OpenTelemetry ``traceparent`` injection alone does NOT make MLflow
    continue a trace across processes — MLflow 3.x needs its own propagation
    headers, which this emits. Pairs with :func:`continue_trace_from_headers` on
    the server side. No-ops if MLflow is unavailable or no trace is active; never
    raises — a request must not fail because tracing failed.

    Usage::

        headers = inject_tracing_headers({"Authorization": f"Bearer {token}"})
        http_post(url, headers=headers, json=payload)
    """
    if not is_mlflow_available():
        return headers
    try:
        from mlflow.tracing import get_tracing_context_headers_for_http_request

        headers.update(get_tracing_context_headers_for_http_request())
    except Exception as exc:
        logger.debug("could not inject tracing headers (continuing): %s", exc)
    return headers


@contextlib.contextmanager
def continue_trace_from_headers(headers: Any):
    """Continue the caller's MLflow trace inside a request handler.

    Call on the **server** side of an inter-agent (A2A) or service HTTP call,
    wrapping the work, so spans created within join the caller's trace (shared
    trace id) instead of starting a new root trace. ``headers`` may be any
    mapping (e.g. a framework request-headers object); it is coerced to a dict.

    Pairs with :func:`inject_tracing_headers` on the client side. No-ops if
    MLflow is unavailable or the headers carry no trace context; never raises.

    Usage::

        with continue_trace_from_headers(request.headers):
            with safe_span("tool:do_work", span_type="TOOL"):
                ...
    """
    if not is_mlflow_available():
        yield
        return
    try:
        from mlflow.tracing import set_tracing_context_from_http_request_headers

        cm = set_tracing_context_from_http_request_headers(dict(headers or {}))
        cm.__enter__()
    except Exception as exc:
        logger.debug("could not continue trace from headers (continuing): %s", exc)
        yield
        return

    try:
        yield
    except BaseException as body_exc:
        try:
            cm.__exit__(type(body_exc), body_exc, body_exc.__traceback__)
        except Exception as exc:
            logger.debug("could not close continued trace context: %s", exc)
        raise
    else:
        try:
            cm.__exit__(None, None, None)
        except Exception as exc:
            logger.debug("could not close continued trace context: %s", exc)
