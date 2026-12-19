"""Edge cases for the shared tool-name slug helper."""

from __future__ import annotations

from apx_agent._tool_slug import _slug


def test_slug_lowercases_and_replaces_non_alphanumerics() -> None:
    assert _slug("List Users!", "http_request") == "list_users"
    assert _slug("  My--Tool  ", "mcp_tool") == "my_tool"


def test_empty_slug_falls_back_to_each_caller_name() -> None:
    assert _slug("", "http_request") == "http_request"
    assert _slug("!!!", "http_request") == "http_request"
    assert _slug("", "mcp_tool") == "mcp_tool"
    assert _slug("___", "mcp_tool") == "mcp_tool"


def test_mcp_consume_still_exports_the_one_arg_slug() -> None:
    # _unity_gateway_mcp imports _slug from mcp_consume and calls it with one
    # argument; the mcp_tool fallback must keep applying there.
    from apx_agent.mcp_consume import _slug as consume_slug

    assert consume_slug("Genie One!") == "genie_one"
    assert consume_slug("!!!") == "mcp_tool"
