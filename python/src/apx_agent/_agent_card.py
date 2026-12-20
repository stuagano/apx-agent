"""Shared agent-card URL suffix helper used by app authorization and doctor."""

from __future__ import annotations

_AGENT_CARD_SUFFIX = "/.well-known/agent.json"


def _strip_agent_card_suffix(url: str) -> str:
    """Drop a trailing ``/.well-known/agent.json`` from a declared app URL."""
    stripped = url.rstrip("/")
    if stripped.endswith(_AGENT_CARD_SUFFIX):
        stripped = stripped[: -len(_AGENT_CARD_SUFFIX)]
    return stripped
