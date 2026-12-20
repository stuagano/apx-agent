"""Shared attribute-or-dict-key lookup helper used by the tool list and the Genie trace reader."""

from __future__ import annotations

from typing import Any


def _attr_lookup(obj: Any, key: str) -> Any:
    """Attribute (or dict key) lookup; None when absent. SDK objects, REST
    dicts and test fakes all flow through here."""
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)
