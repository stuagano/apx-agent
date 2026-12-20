"""Shared tool-call arguments coercion helper used by the ChatAgent and Responses hosts."""

from __future__ import annotations

import json
from typing import Any


def _coerce_tool_args(arguments: Any) -> dict[str, Any]:
    """Coerce a tool-call ``arguments`` value to the dict langchain requires.

    Tool calls carry ``arguments`` as a JSON string on the wire (and so does
    anything round-tripped through ``session.history``); langchain
    ``AIMessage.tool_calls[*].args`` validates as a dict and raises on a
    string. Parse JSON strings; fall back to an empty dict for unparseable or
    non-dict values rather than crashing the whole conversion.
    """
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments.strip():
        try:
            parsed = json.loads(arguments)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}
