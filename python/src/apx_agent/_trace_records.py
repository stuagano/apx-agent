"""Shared trace-search-result normalization used by chain eval and trace export."""

from __future__ import annotations

from typing import Any


def _trace_records(result: Any) -> Any:
    """Normalise a trace-search result (DataFrame-like or plain list) to records.

    DataFrame-like results (anything with ``to_dict``) are read with
    ``to_dict(orient="records")``; a failure there falls back to an empty
    list. Anything else is passed through as-is, or an empty list when falsy.
    """
    if hasattr(result, "to_dict"):
        try:
            return result.to_dict(orient="records")
        except Exception:
            return []
    return result or []
