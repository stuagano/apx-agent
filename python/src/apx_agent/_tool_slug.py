"""Shared tool-name slugifier used by the HTTP tool factories and MCP tool consumption."""

from __future__ import annotations

import re


def _slug(text: str, fallback: str) -> str:
    """Slugify ``text`` into a safe tool name: lowercase, non-alphanumerics → ``_``."""
    s = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
    return s or fallback
