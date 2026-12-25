"""Shared direct-model-call setup and timed completion used by the dev UI judge and replay routes."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from fastapi.responses import JSONResponse


@dataclass
class _Completion:
    """One finished chat call: the reply text (unstripped) and its elapsed ms."""

    text: str
    duration_ms: int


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
    working; ``_timed_completion`` still constructs the client inside its own
    error handling."""
    try:
        from databricks_openai import AsyncDatabricksOpenAI
    except ImportError as exc:
        return JSONResponse({"ok": False, "error": f"databricks_openai not available: {exc}"}, status_code=500)
    return AsyncDatabricksOpenAI


async def _timed_completion(
    client_cls: Any, model: str, messages: list[dict[str, Any]]
) -> JSONResponse | _Completion:
    """Run the timed chat-completion call the judge and replay routes share.

    Constructs the client, awaits ``chat.completions.create`` and defensively
    extracts the reply text (empty when ``choices`` are empty or the message
    is missing). Returns the :class:`_Completion` on success, or the shared
    ``200`` error response (``ok: false``, ``error``, ``duration_ms``) when
    anything in the call raises. Callers keep their own post-processing and
    success shape: the judge strips the text and parses a verdict, replay
    returns it as-is."""
    started = time.monotonic()
    try:
        client = client_cls()
        resp = await client.chat.completions.create(model=model, messages=messages)
        duration_ms = int((time.monotonic() - started) * 1000)
        choices = getattr(resp, "choices", None) or []
        text = ""
        if choices:
            msg = getattr(choices[0], "message", None)
            text = (getattr(msg, "content", None) or "") if msg else ""
        return _Completion(text=text, duration_ms=duration_ms)
    except Exception as exc:  # noqa: BLE001
        duration_ms = int((time.monotonic() - started) * 1000)
        return JSONResponse({"ok": False, "error": str(exc), "duration_ms": duration_ms}, status_code=200)
