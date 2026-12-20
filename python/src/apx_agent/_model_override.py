"""Shared runtime model-override lookup used by the ChatAgent and Responses hosts."""

from __future__ import annotations

import os


def _resolve_model(default: str) -> str:
    """Return the model endpoint to use for this request.

    Reads ``APX_AGENT_MODEL_OVERRIDE`` at runtime so operators can hot-swap
    the LLM of a deployed agent without rebuilding it — the override is
    deployment-scoped config set by the operator (e.g. as an App env var),
    never ambient server state. The override wins when set and non-empty;
    unset or empty falls back to the compile-time model.
    """
    return os.environ.get("APX_AGENT_MODEL_OVERRIDE") or default
