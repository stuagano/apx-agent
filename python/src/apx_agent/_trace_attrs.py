"""Shared trace-attributes helper used by eval chain matching and canary analysis."""

from __future__ import annotations

from typing import Any


def _trace_attrs(t: Any) -> dict[str, Any]:
    """Read a trace's tags, whichever shape the trace arrives in.

    Dict traces prefer ``tags`` over ``attributes`` (falsy values fall
    through); trace objects return a copy of ``info.tags`` so callers
    can't mutate the trace's own tags.
    """
    if isinstance(t, dict):
        return t.get("tags") or t.get("attributes") or {}
    info = getattr(t, "info", None)
    return dict(getattr(info, "tags", {}) or {}) if info else {}
