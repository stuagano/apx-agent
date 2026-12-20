"""Focused tests for the shared Genie binding-call tagging in _tag_genie_bindings.

Both wrappers (sync ``func``, async ``coroutine``) go through one private
definition of the elapsed-time and error/result tagging: a successful call is
result-tagged and returned unchanged; a raised call is error-tagged with the
space id and re-raised unchanged.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import pytest

from apx_agent._platform_tools import _tag_genie_bindings


@dataclass
class _BindingTool:
    """Stand-in for an AgentKit tool record: name, func, coroutine, model_copy."""

    name: str
    func: Callable[..., Any] | None = None
    coroutine: Callable[..., Any] | None = None

    def model_copy(self, *, update: dict[str, Any]) -> _BindingTool:
        return replace(self, **update)


@pytest.fixture
def tags(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Capture the genie_trace tag calls so no active span is needed."""
    calls: dict[str, list[Any]] = {"error": [], "result": []}
    monkeypatch.setattr(
        "apx_agent.genie_trace.tag_genie_error",
        lambda exc, **kwargs: calls["error"].append((exc, kwargs)),
    )
    monkeypatch.setattr(
        "apx_agent.genie_trace.tag_binding_result",
        lambda tool_name, result, **kwargs: calls["result"].append((tool_name, result, kwargs)),
    )
    return calls


def _assert_result_tagged(
    tags: dict[str, list[Any]], name: str, result: Any, space_id: str
) -> None:
    (tag_name, tag_result, kwargs), = tags["result"]
    assert tag_name == name
    assert tag_result is result
    assert isinstance(kwargs["latency_ms"], int) and kwargs["latency_ms"] >= 0
    assert tags["error"] == []
    assert space_id  # the fixture mapping is wired through the helper


def _assert_error_tagged(
    tags: dict[str, list[Any]], err: Exception, space_id: str
) -> None:
    (tag_exc, kwargs), = tags["error"]
    assert tag_exc is err
    assert kwargs["mode"] == "binding"
    assert kwargs["space_id"] == space_id
    assert isinstance(kwargs["latency_ms"], int) and kwargs["latency_ms"] >= 0
    assert tags["result"] == []


SPACE_IDS = {"genie_sales": "fake-space-id"}


def test_tag_genie_bindings_sync_success(tags: dict[str, list[Any]]) -> None:
    result: dict[str, str] = {"answer": "ok"}
    wrapped = _tag_genie_bindings(
        [_BindingTool("genie_sales_ask", func=lambda: result)], SPACE_IDS
    )[0]
    assert not inspect.iscoroutinefunction(wrapped.func)
    assert wrapped.func() is result
    assert wrapped.coroutine is None  # only func is present, only func is wrapped
    _assert_result_tagged(tags, "genie_sales_ask", result, "fake-space-id")


def test_tag_genie_bindings_sync_error(tags: dict[str, list[Any]]) -> None:
    err = ValueError("binding call failed")
    wrapped = _tag_genie_bindings(
        [_BindingTool("genie_sales_poll", func=lambda: (_ for _ in ()).throw(err))],
        SPACE_IDS,
    )[0]
    with pytest.raises(ValueError) as exc_info:
        wrapped.func()
    assert exc_info.value is err  # re-raised unchanged
    _assert_error_tagged(tags, err, "fake-space-id")


async def test_tag_genie_bindings_async_success(tags: dict[str, list[Any]]) -> None:
    result: dict[str, str] = {"answer": "ok"}

    async def ask() -> dict[str, str]:
        return result

    wrapped = _tag_genie_bindings([_BindingTool("genie_sales_ask", coroutine=ask)], SPACE_IDS)[0]
    assert inspect.iscoroutinefunction(wrapped.coroutine)
    assert wrapped.func is None  # only coroutine is present, only coroutine is wrapped
    assert await wrapped.coroutine() is result
    _assert_result_tagged(tags, "genie_sales_ask", result, "fake-space-id")


async def test_tag_genie_bindings_async_error(tags: dict[str, list[Any]]) -> None:
    err = ValueError("binding call failed")

    async def poll() -> None:
        raise err

    wrapped = _tag_genie_bindings([_BindingTool("genie_sales_poll", coroutine=poll)], SPACE_IDS)[0]
    with pytest.raises(ValueError) as exc_info:
        await wrapped.coroutine()
    assert exc_info.value is err  # re-raised unchanged
    _assert_error_tagged(tags, err, "fake-space-id")
