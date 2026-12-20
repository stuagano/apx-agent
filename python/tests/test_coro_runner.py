"""Focused tests for the shared run-or-offload coroutine runner (_coro_runner)."""

import contextvars
import threading
from typing import Any

import pytest

from apx_agent._coro_runner import run_or_offload

_marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker", default="unset")


def test_no_running_loop_runs_on_current_thread():
    seen = {}

    async def coro() -> str:
        seen["thread"] = threading.get_ident()
        return "ok"

    assert run_or_offload(coro) == "ok"
    # No loop was running, so the coroutine ran on the calling thread.
    assert seen["thread"] == threading.get_ident()


def test_no_running_loop_contextvars_visible():
    # Same thread and context: a var set before the call is visible.
    _marker.set("here")

    async def coro() -> str:
        return _marker.get()

    assert run_or_offload(coro) == "here"


def test_no_running_loop_exception_passes_through():
    class Boom(RuntimeError):
        pass

    async def coro() -> None:
        raise Boom("bang")

    with pytest.raises(Boom) as exc_info:
        run_or_offload(coro)
    assert exc_info.value.args == ("bang",)


@pytest.mark.asyncio
async def test_running_loop_offloads_to_worker_thread():
    seen = {}

    async def coro() -> str:
        seen["thread"] = threading.get_ident()
        _marker.set("worker")  # must not leak back into the caller's context
        return "ok"

    # Marker set by the caller before the call: the worker thread starts with
    # an empty context, so the coroutine must NOT see it.
    _marker.set("caller")
    assert run_or_offload(coro) == "ok"
    assert seen["thread"] != threading.get_ident()
    assert _marker.get() == "caller"  # worker writes didn't leak back


@pytest.mark.asyncio
async def test_running_loop_exception_passes_through():
    class Boom(RuntimeError):
        pass

    async def coro() -> None:
        raise Boom("bang")

    with pytest.raises(Boom) as exc_info:
        run_or_offload(coro)
    assert exc_info.value is not None
    assert exc_info.value.args == ("bang",)


@pytest.mark.asyncio
async def test_running_loop_coroutine_created_in_running_thread():
    # The factory runs inside the worker: the coroutine object and any capture
    # it does at creation see the worker thread, not the calling loop thread.
    created_on = {}

    def make() -> Any:
        created_on["thread"] = threading.get_ident()

        async def coro() -> str:
            return "ok"

        return coro()

    assert run_or_offload(make) == "ok"
    assert created_on["thread"] != threading.get_ident()
