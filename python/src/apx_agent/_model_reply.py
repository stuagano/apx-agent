"""Shared chat-completion reply-text helper used by the dev UI setup route and UI grounding."""

from __future__ import annotations

from typing import Any


def _model_reply_text(resp: Any) -> str:
    """Read a chat completion's first-choice message text, stripped, minus any code fence."""
    choices = getattr(resp, "choices", None) or []
    raw = ""
    if choices:
        msg = getattr(choices[0], "message", None)
        raw = ((getattr(msg, "content", None) or "") if msg else "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return raw
