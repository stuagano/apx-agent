"""Edge cases for the shared resolver-then-default id lookup helper."""

from __future__ import annotations

from apx_agent._scoped_id import _resolve_scoped_id


def test_resolver_none_returns_default() -> None:
    assert _resolve_scoped_id(None, "default-id") == "default-id"


def test_resolver_none_and_default_none() -> None:
    assert _resolve_scoped_id(None, None) is None


def test_resolver_non_empty_id_wins() -> None:
    assert _resolve_scoped_id(lambda: "resolved-id", "default-id") == "resolved-id"


def test_resolver_none_value_falls_through_to_default() -> None:
    assert _resolve_scoped_id(lambda: None, "default-id") == "default-id"


def test_resolver_empty_string_falls_through_to_default() -> None:
    assert _resolve_scoped_id(lambda: "", "default-id") == "default-id"


def test_resolver_empty_string_and_no_default_is_none() -> None:
    assert _resolve_scoped_id(lambda: "", None) is None


def test_resolver_called_once_per_lookup() -> None:
    calls: list[int] = []

    def resolver() -> str | None:
        calls.append(len(calls))
        return "resolved-id"

    assert _resolve_scoped_id(resolver, None) == "resolved-id"
    assert _resolve_scoped_id(resolver, None) == "resolved-id"
    assert calls == [0, 1]


def test_both_factories_use_the_one_definition() -> None:
    # The two tool factories keep no local copy of the lookup; both resolve
    # to the single shared helper.
    from apx_agent._example_tools import _resolve_scoped_id as example_lookup
    from apx_agent._memory_tools import _resolve_scoped_id as memory_lookup

    assert example_lookup is _resolve_scoped_id
    assert memory_lookup is _resolve_scoped_id
