"""Edge cases for the shared attribute-or-dict-key lookup helper."""

from __future__ import annotations

from typing import Any

from apx_agent._attr_lookup import _attr_lookup


class _DictSubclass(dict):
    pass


class _Dynamic:
    """An SDK-style object carrying one dynamic attribute."""

    name: Any = "sdk-object"


def test_none_returns_none() -> None:
    assert _attr_lookup(None, "name") is None


def test_dict_with_key_returns_value() -> None:
    assert _attr_lookup({"name": "rest-dict"}, "name") == "rest-dict"


def test_dict_without_key_returns_none() -> None:
    assert _attr_lookup({"other": 1}, "name") is None


def test_dict_subclass_uses_key_lookup() -> None:
    assert _attr_lookup(_DictSubclass({"name": "sub"}), "name") == "sub"
    assert _attr_lookup(_DictSubclass(), "name") is None


def test_object_with_attribute_returns_value() -> None:
    assert _attr_lookup(_Dynamic(), "name") == "sdk-object"


def test_object_without_attribute_returns_none() -> None:
    assert _attr_lookup(_Dynamic(), "missing") is None


def test_present_but_none_reads_as_none() -> None:
    # Absent and present-but-None are indistinguishable, matching both
    # former copies.
    obj = _Dynamic()
    obj.name = None
    assert _attr_lookup(obj, "name") is None


def test_tool_list_and_genie_trace_use_the_one_definition() -> None:
    # The two readers keep their old private names resolvable, and both
    # resolve to the single shared helper.
    from apx_agent._tools_list import _attr
    from apx_agent.genie_trace import _field

    assert _attr is _attr_lookup
    assert _field is _attr_lookup
    assert _attr(None, "name") is None
    assert _field(None, "name") is None
