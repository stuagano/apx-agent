"""Shared run-or-offload coroutine runner: bridge one coroutine into sync code.

With no running event loop the coroutine runs on the current thread via
``asyncio.run``; inside a running loop it runs in a single worker thread
with its own loop (callers may themselves be constructed inside an
already-running loop). Context variables are deliberately NOT copied into
the worker — callers that need that use ``_compile._run_coroutine_sync``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from collections.abc import Callable, Coroutine
from typing import Any


def run_or_offload(make: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    """Run the coroutine ``make()`` returns, from sync code.

    ``make`` is called at run time in the thread that runs the coroutine, so
    the coroutine object is created there too.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(make())
    # Already inside a running loop — run the coroutine in a worker thread.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(lambda: asyncio.run(make())).result()
