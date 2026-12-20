"""Edge cases for the shared trace-attributes helper."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from apx_agent._trace_attrs import _trace_attrs


def test_dict_with_tags_prefers_tags() -> None:
    assert _trace_attrs({"tags": {"a": "1"}, "attributes": {"b": "2"}}) == {"a": "1"}


def test_dict_with_only_attributes_falls_back() -> None:
    assert _trace_attrs({"attributes": {"b": "2"}}) == {"b": "2"}


def test_dict_with_empty_tags_and_attributes_returns_empty() -> None:
    assert _trace_attrs({"tags": {}, "attributes": {}}) == {}


def test_dict_with_neither_returns_empty() -> None:
    assert _trace_attrs({"status": "OK"}) == {}


@dataclass
class _Trace:
    info: Any = None


@dataclass
class _Info:
    tags: dict[str, str] = field(default_factory=dict)


def test_object_with_info_tags_returns_copy() -> None:
    tags = {"a": "1"}
    out = _trace_attrs(_Trace(info=_Info(tags=tags)))
    assert out == {"a": "1"}
    out["a"] = "mutated"
    assert tags["a"] == "1"  # the trace's own tags are untouched


def test_object_without_info_returns_empty() -> None:
    assert _trace_attrs(_Trace(info=None)) == {}
