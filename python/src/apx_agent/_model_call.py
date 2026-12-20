"""Shared direct-model-call start used by the dev UI judge and replay routes."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse


def _pick_model(requested: str | None, config: Any) -> str:
    """The requested model wins; otherwise the agent's configured model (may be empty)."""
    return requested or getattr(config, "model", "")


def _no_model_response(model: str) -> JSONResponse | None:
    """The shared 400 response when neither the request nor the config names a model, else None."""
    if model:
        return None
    return JSONResponse({"ok": False, "error": "No model configured"}, status_code=400)


def _model_client_cls() -> Any:
    """Resolve the model client lazily, at request time: the
    ``databricks_openai.AsyncDatabricksOpenAI`` class, or the shared 500
    response when the optional import fails. Looked up on the module at call
    time, so tests that patch ``databricks_openai.AsyncDatabricksOpenAI`` keep
    working; the caller still constructs the client inside its own error
    handling."""
    try:
        from databricks_openai import AsyncDatabricksOpenAI
    except ImportError as exc:
        return JSONResponse({"ok": False, "error": f"databricks_openai not available: {exc}"}, status_code=500)
    return AsyncDatabricksOpenAI
