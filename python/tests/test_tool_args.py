"""Edge cases for the shared tool-call arguments coercion helper."""

from __future__ import annotations

from apx_agent._tool_args import _coerce_tool_args


def test_dict_passes_through() -> None:
    args = {"query": "hello"}
    assert _coerce_tool_args(args) is args


def test_json_object_string_is_parsed() -> None:
    assert _coerce_tool_args('{"query": "hello"}') == {"query": "hello"}


def test_blank_string_gives_empty_dict() -> None:
    assert _coerce_tool_args("") == {}
    assert _coerce_tool_args("   ") == {}


def test_none_gives_empty_dict() -> None:
    assert _coerce_tool_args(None) == {}


def test_invalid_json_gives_empty_dict() -> None:
    assert _coerce_tool_args("{not json") == {}


def test_json_array_and_scalar_give_empty_dict() -> None:
    assert _coerce_tool_args("[1, 2]") == {}
    assert _coerce_tool_args('"a string"') == {}
    assert _coerce_tool_args("42") == {}


def test_both_hosts_use_the_one_definition() -> None:
    # The two agent hosts keep their old private names resolvable and both
    # resolve to the single shared helper.
    from apx_agent._chat_agent import _coerce_tool_args as chat_args
    from apx_agent._responses_agent import _coerce_args as resp_args

    assert chat_args is _coerce_tool_args
    assert resp_args is _coerce_tool_args
