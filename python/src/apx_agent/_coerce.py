"""Shared private scalar-coercion helpers used by eval, topology and trace export."""

from __future__ import annotations

from typing import Any


def _coerce_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
