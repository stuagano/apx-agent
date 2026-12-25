"""The shared direct-model-call start used by the dev UI judge and replay routes."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse

from apx_agent._model_call import _Completion, _model_client_cls, _no_model_response, _pick_model, _timed_completion


class _Configured:
    """An agent context config carrying a configured model."""

    model = "configured-model"


def test_pick_model_requested_wins() -> None:
    assert _pick_model("requested-model", _Configured()) == "requested-model"


def test_pick_model_falls_back_to_configured() -> None:
    assert _pick_model(None, _Configured()) == "configured-model"
    assert _pick_model("", _Configured()) == "configured-model"


def test_pick_model_without_either_is_empty() -> None:
    assert _pick_model(None, SimpleNamespace()) == ""
    assert _pick_model("", SimpleNamespace()) == ""


def test_no_model_response_none_when_model_set() -> None:
    assert _no_model_response("requested-model") is None


def test_no_model_response_400_when_empty() -> None:
    response = _no_model_response("")
    assert isinstance(response, JSONResponse)
    assert response.status_code == 400
    assert response.body == b'{"ok":false,"error":"No model configured"}'


@pytest.fixture
def fake_databricks_openai(monkeypatch: pytest.MonkeyPatch) -> type:
    """A stand-in module so the helper resolves the class at call time."""

    class _FakeAsyncDatabricksOpenAI:
        pass

    module = ModuleType("databricks_openai")
    module.AsyncDatabricksOpenAI = _FakeAsyncDatabricksOpenAI  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks_openai", module)
    return _FakeAsyncDatabricksOpenAI


def test_model_client_cls_resolves_class_at_call_time(
    fake_databricks_openai: type,
) -> None:
    assert _model_client_cls() is fake_databricks_openai


def test_model_client_cls_500_when_import_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # None in sys.modules makes ``import databricks_openai`` raise ImportError.
    monkeypatch.setitem(sys.modules, "databricks_openai", None)
    response = _model_client_cls()
    assert isinstance(response, JSONResponse)
    assert response.status_code == 500
    assert isinstance(response.body, bytes)
    assert response.body.startswith(b'{"ok":false,"error":"databricks_openai not available:')


def _completion_client_cls(resp: Any = None, exc: Exception | None = None) -> Any:
    """A client class whose completion call returns ``resp``, or raises ``exc``."""

    class _Client:
        def __init__(self) -> None:
            create = AsyncMock(return_value=resp, side_effect=exc)
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

    return _Client


@pytest.mark.asyncio
async def test_timed_completion_returns_unstripped_text_and_duration() -> None:
    resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="  hi  "))])
    out = await _timed_completion(_completion_client_cls(resp), "m", [{"role": "user", "content": "q"}])
    assert isinstance(out, _Completion)
    assert out.text == "  hi  "
    assert isinstance(out.duration_ms, int)


@pytest.mark.asyncio
async def test_timed_completion_empty_or_messageless_choices_are_empty_text() -> None:
    for resp in (SimpleNamespace(choices=[]), SimpleNamespace(choices=[SimpleNamespace()])):
        out = await _timed_completion(_completion_client_cls(resp), "m", [{"role": "user", "content": "q"}])
        assert isinstance(out, _Completion)
        assert out.text == ""


@pytest.mark.asyncio
async def test_timed_completion_error_is_200_ok_false_with_duration() -> None:
    out = await _timed_completion(
        _completion_client_cls(exc=Exception("boom")), "m", [{"role": "user", "content": "q"}]
    )
    assert isinstance(out, JSONResponse)
    assert out.status_code == 200
    assert out.body.startswith(b'{"ok":false,"error":"boom","duration_ms":')
