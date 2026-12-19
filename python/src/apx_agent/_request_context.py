"""Structured per-request side-channel context (#1454).

A caller attaches app-defined structured data (filters, ids, display
settings) to a turn as ``custom_inputs["request_context"]`` — a dedicated
request field, never the user message. Tools read it through
``Dependencies.RequestContext``. The value lives on the per-turn compile
context, so every member of a composite agent sees it after handoffs, and
it never enters model input, streamed output, or stored conversation
history.

It is app data, not identity: the identity path never reads it, and the
keys identity resolution consumes (``user_token``, ``workspace_host``,
``user_id``, ``user_email``, plus the agent's tenant claim field) are
refused here so a caller cannot smuggle an identity override through the
side channel. Tools must never trust the values as an identity source.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REQUEST_CONTEXT_KEY = "request_context"
"""The ``custom_inputs`` / durable native-input field carrying the context."""

_IDENTITY_RESERVED_KEYS = frozenset({"user_token", "workspace_host", "user_id", "user_email"})
"""Keys identity resolution consumes; a request context may not carry them."""


def _reserved_keys(agent: Any | None) -> frozenset[str]:
    """Identity-reserved keys plus the agent's tenant claim field, when set."""
    if agent is None:
        return _IDENTITY_RESERVED_KEYS
    from ._tenant_sql import tenant_sql_for

    cfg = tenant_sql_for(agent)
    if cfg is None:
        return _IDENTITY_RESERVED_KEYS
    return _IDENTITY_RESERVED_KEYS | {cfg.tenant_field}


def extract_request_context(
    fields: Mapping[str, Any] | None, *, agent: Any | None = None
) -> dict[str, Any] | None:
    """Validate and return the turn's request context, or ``None`` when absent.

    *fields* is the request's ``custom_inputs`` mapping (ChatAgent,
    ResponsesAgent) or the durable host's native input ``value``. A malformed
    or identity-carrying value is refused with ``ValueError`` before the turn
    runs — never silently rewritten or dropped.
    """
    if not fields:
        return None
    raw = fields.get(REQUEST_CONTEXT_KEY)
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(
            f"{REQUEST_CONTEXT_KEY} must be a JSON object, got {type(raw).__name__}."
        )
    bad_keys = [key for key in raw if not isinstance(key, str)]
    if bad_keys:
        raise ValueError(f"{REQUEST_CONTEXT_KEY} keys must be strings: {bad_keys!r}.")
    clash = sorted(_reserved_keys(agent) & raw.keys())
    if clash:
        raise ValueError(
            f"{REQUEST_CONTEXT_KEY} may not carry identity fields {clash}; "
            "the request context is app data and never sets or overrides identity."
        )
    return dict(raw)
