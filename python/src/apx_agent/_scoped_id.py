"""Shared resolver-then-default id lookup used by the example tools and memory tools."""

from __future__ import annotations

from collections.abc import Callable


def _resolve_scoped_id(
    resolver: Callable[[], str | None] | None,
    default: str | None,
) -> str | None:
    """Run resolver-then-default lookup — once per tool call.

    Call ``resolver()`` when it is set; return its value when truthy.
    Otherwise return ``default`` (which may be ``None``).
    """
    if resolver is not None:
        from_resolver = resolver()
        if from_resolver:
            return from_resolver
    return default
