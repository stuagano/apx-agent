"""Pluggable event sink for validated step outputs (#1467).

After a composed agent's step output passes its declared output contract, the
compiled graph emits one event to the configured sink:

    {"agent": <agent name>, "type": "step.output",
     "payload": <the validated output>, "request_id": <turn id or None>,
     "ts": <ISO-8601 UTC>}

A sink lets a downstream multi-agent app persist each validated step output
(to Postgres, a table, a queue) and dispatch subscribers later. Events fire
for ``SequentialAgent`` steps and ``HandoffAgent`` members, nested or not; an
agent without an ``output_schema`` produces no validated step output and so
no event. The default sink is a no-op: without one nothing is emitted and no
behavior changes.

Two ways to configure:

- ``event_sink=`` on the root composed agent — the sink then receives events
  on every host that compiles the agent (chat, responses, durable, local).
- Set the ``EVENT_SINK`` contextvar around a turn for serve-time injection.

``request_id`` reuses the served turn's own id where one exists: the durable
native invocation id, else the turn's trace-derived response id
(``resp-<hex>``); ``None`` on untraced local runs.

Relation to ``agent.step.completed``: that SDK event (durable runtime only,
``_native_remote.emit_native_step``) carries allowlisted digests — never the
output itself — and is not pluggable. This sink is app-facing and carries the
validated payload; a durable native step can emit both, unchanged.

``emit`` runs synchronously in the step's node. An exception from a sink is
logged and swallowed — a broken sink never fails the turn.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class EventSink(Protocol):
    """Receives one event per validated step output.

    Implement ``emit``; any object with that method works. Return values are
    ignored — persist or forward inside ``emit``.
    """

    def emit(self, event: dict[str, Any]) -> None: ...


EVENT_SINK: ContextVar[EventSink | None] = ContextVar("apx_event_sink", default=None)
"""Serve-time sink: set around a turn to receive that turn's step events.

Read when the turn's graph is compiled — the served hosts compile per turn
inside the request context — so set it before the turn runs. An agent-level
``event_sink=`` wins when both are set."""


def emit_step_output(agent_name: str | None, payload: Any, sink: EventSink | None) -> None:
    """Emit one ``step.output`` event for a validated step output.

    No-op without a sink. The payload is deep-copied so the event stays a
    stable snapshot even if later steps mutate the state it came from. A
    failing sink is logged and never fails the turn.
    """
    if sink is None:
        return
    from ._mlflow_tracing import response_id_for_current_trace
    from ._native_remote import _NATIVE_INVOCATION

    scope = _NATIVE_INVOCATION.get()
    invocation_id = scope.get("id") if scope is not None else None
    request_id = invocation_id if isinstance(invocation_id, str) else response_id_for_current_trace()
    event = {
        "agent": agent_name,
        "type": "step.output",
        "payload": deepcopy(payload),
        "request_id": request_id,
        "ts": datetime.now(UTC).isoformat(),
    }
    try:
        sink.emit(event)
    except Exception:
        logger.warning(
            "event sink %s failed on step.output for agent %r; continuing the turn",
            type(sink).__name__, agent_name, exc_info=True,
        )
