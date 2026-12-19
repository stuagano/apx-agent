"""Tests for the platform tool factories — vector_search, sql, foundation_model.

Each factory:
  * returns a callable with __name__/__doc__ overrides honored
  * attaches the correct ResourceSpec via _apx_resources
  * executes against a FakeWorkspace stub and returns the expected shape
  * survives an SDK exception with a graceful fallback (logs + safe return)

Uses MagicMock workspace clients to avoid real Databricks dependencies.
"""

from __future__ import annotations

from typing import Any
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from apx_agent import (
    ResourceSpec,
    foundation_model_tool,
    sql_tool,
    vector_search_tool,
)
from apx_agent._resources import get_resources


# ===========================================================================
# vector_search_tool
# ===========================================================================


def _fake_vs_response(rows: list[list[Any]], column_names: list[str]) -> Any:
    """Build a fake response shape matching ws.vector_search_indexes.query_index."""
    return SimpleNamespace(
        manifest=SimpleNamespace(columns=[SimpleNamespace(name=n) for n in column_names]),
        result=SimpleNamespace(data_array=rows),
    )


def test_vector_search_attaches_resource() -> None:
    tool_fn = vector_search_tool("main.search.docs_index")
    assert ResourceSpec("vector_search_index", "main.search.docs_index") in get_resources(tool_fn)


def test_vector_search_default_name_and_description() -> None:
    tool_fn = vector_search_tool("main.search.docs_index")
    assert tool_fn.__name__ == "vector_search"
    assert tool_fn.__doc__ is not None
    assert "main.search.docs_index" in tool_fn.__doc__


def test_vector_search_custom_name_and_description() -> None:
    tool_fn = vector_search_tool(
        "main.search.docs_index",
        name="find_docs",
        description="Find relevant docs.",
    )
    assert tool_fn.__name__ == "find_docs"
    assert tool_fn.__doc__ == "Find relevant docs."


@pytest.mark.asyncio
async def test_vector_search_returns_dicts_keyed_by_columns() -> None:
    tool_fn = vector_search_tool("main.search.docs_index", num_results=2)

    fake_ws = MagicMock()
    fake_ws.vector_search_indexes.query_index.return_value = _fake_vs_response(
        rows=[["doc-1", "Title 1", 0.95], ["doc-2", "Title 2", 0.87]],
        column_names=["doc_id", "title", "score"],
    )

    result = await tool_fn(query="how do I deploy", ws=fake_ws)

    assert result == [
        {"doc_id": "doc-1", "title": "Title 1", "score": 0.95},
        {"doc_id": "doc-2", "title": "Title 2", "score": 0.87},
    ]
    fake_ws.vector_search_indexes.query_index.assert_called_once()
    call_kwargs = fake_ws.vector_search_indexes.query_index.call_args.kwargs
    assert call_kwargs["index_name"] == "main.search.docs_index"
    assert call_kwargs["query_text"] == "how do I deploy"
    assert call_kwargs["num_results"] == 2


@pytest.mark.asyncio
async def test_vector_search_returns_empty_on_exception() -> None:
    tool_fn = vector_search_tool("main.search.docs_index")
    fake_ws = MagicMock()
    fake_ws.vector_search_indexes.query_index.side_effect = RuntimeError("network down")
    result = await tool_fn(query="anything", ws=fake_ws)
    assert result == []


# ===========================================================================
# sql_tool
# ===========================================================================


def test_sql_tool_attaches_warehouse_resource_when_id_given() -> None:
    tool_fn = sql_tool(warehouse_id="wh-prod-123")
    assert ResourceSpec("sql_warehouse", "wh-prod-123") in get_resources(tool_fn)


def test_sql_tool_no_resource_without_warehouse_id() -> None:
    from apx_agent._resources import get_user_api_scopes

    tool_fn = sql_tool()
    # No warehouse declared → no resource (auto-discovery at call time), but
    # the `sql` OBO scope is still declared so deploy does not depend on the
    # scaffold baseline.
    assert get_resources(tool_fn) == []
    assert get_user_api_scopes(tool_fn) == ["sql"]


def test_sql_tool_with_warehouse_derives_sql_via_resource_not_raw_scope() -> None:
    from apx_agent._resources import get_user_api_scopes, user_api_scopes_for

    tool_fn = sql_tool(warehouse_id="wh-prod-123")
    specs = get_resources(tool_fn)
    assert user_api_scopes_for(specs) == ["sql"]
    assert get_user_api_scopes(tool_fn) == []


def test_sql_tool_default_name() -> None:
    tool_fn = sql_tool()
    assert tool_fn.__name__ == "run_sql"


@pytest.mark.asyncio
async def test_sql_tool_returns_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run_sql(ws: Any, sql: str, *, warehouse_id: Any = None, parameters: Any = None) -> list[dict[str, Any]]:
        captured["sql"] = sql
        captured["warehouse_id"] = warehouse_id
        return [{"col_a": 1, "col_b": "x"}, {"col_a": 2, "col_b": "y"}]

    monkeypatch.setattr("apx_agent.sql_tools.run_sql", fake_run_sql)

    tool_fn = sql_tool(warehouse_id="wh-1")
    fake_ws = MagicMock()
    result = await tool_fn(query="SELECT * FROM t", ws=fake_ws)

    assert result == {
        "row_count": 2,
        "truncated": False,
        "rows": [{"col_a": 1, "col_b": "x"}, {"col_a": 2, "col_b": "y"}],
    }
    assert captured["sql"] == "SELECT * FROM t"
    assert captured["warehouse_id"] == "wh-1"


@pytest.mark.asyncio
async def test_sql_tool_truncates_large_results(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_sql(ws: Any, sql: str, **_: Any) -> list[dict[str, Any]]:
        return [{"i": i} for i in range(2500)]

    monkeypatch.setattr("apx_agent.sql_tools.run_sql", fake_run_sql)
    tool_fn = sql_tool(warehouse_id="wh-1", max_rows=1000)
    result = await tool_fn(query="SELECT * FROM huge", ws=MagicMock())

    assert result["row_count"] == 1000
    assert result["truncated"] is True
    assert len(result["rows"]) == 1000


@pytest.mark.asyncio
async def test_sql_tool_returns_error_payload_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_sql(ws: Any, sql: str, **_: Any) -> list[dict[str, Any]]:
        raise RuntimeError("Query failed: syntax error")

    monkeypatch.setattr("apx_agent.sql_tools.run_sql", fake_run_sql)
    tool_fn = sql_tool(warehouse_id="wh-1")
    result = await tool_fn(query="BAD SQL", ws=MagicMock())

    assert "error" in result
    assert "syntax error" in result["error"]
    assert result["rows"] == []


# ===========================================================================
# foundation_model_tool
# ===========================================================================


def _fake_chat_response(text: str) -> dict[str, Any]:
    """Unity Gateway chat-completions body returned by ``ws.api_client.do``."""
    return {"choices": [{"message": {"content": text}}]}


def test_foundation_model_attaches_model_service_resource() -> None:
    from apx_agent._apps_authorization import infer_operation_authorization

    tool_fn = foundation_model_tool("databricks-claude-opus-4-7")
    assert get_resources(tool_fn) == [ResourceSpec("model_service", "system.ai.claude-opus-4-7")]
    assert infer_operation_authorization(tool_fn).execution_identity == "service"


def test_foundation_model_default_name() -> None:
    tool_fn = foundation_model_tool("databricks-claude-opus-4-7")
    assert tool_fn.__name__ == "ask_model"


def test_foundation_model_custom_name_and_description() -> None:
    tool_fn = foundation_model_tool(
        "databricks-claude-opus-4-7",
        name="ask_opus",
        description="Ask the deep reasoning specialist.",
    )
    assert tool_fn.__name__ == "ask_opus"
    assert tool_fn.__doc__ == "Ask the deep reasoning specialist."


@pytest.mark.asyncio
async def test_foundation_model_returns_response_text() -> None:
    from apx_agent._llm import AI_GATEWAY_CHAT_PATH

    tool_fn = foundation_model_tool(
        "databricks-claude-opus-4-7",
        system_prompt="You are concise.",
        temperature=0.2,
        max_tokens=128,
    )

    fake_ws = MagicMock()
    fake_ws.api_client.do.return_value = _fake_chat_response("the answer is 42")

    result = await tool_fn(prompt="what's the answer?", ws=fake_ws)

    assert result == "the answer is 42"
    fake_ws.api_client.do.assert_called_once_with("POST", AI_GATEWAY_CHAT_PATH, body={
        "model": "system.ai.claude-opus-4-7",
        "messages": [
            {"role": "system", "content": "You are concise."},
            {"role": "user", "content": "what's the answer?"},
        ],
        "temperature": 0.2,
        "max_tokens": 128,
    }, headers={})
    fake_ws.serving_endpoints.query.assert_not_called()


@pytest.mark.asyncio
async def test_foundation_model_sends_active_traceparent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gateway call carries the active trace's W3C traceparent (#1483)."""
    from unittest.mock import MagicMock

    from apx_agent._audit import TRACEPARENT_HEADER

    span = MagicMock()
    span.trace_id = "tr-" + "ab" * 16
    span.span_id = "cd" * 8
    monkeypatch.setattr("apx_agent._audit.current_active_span", lambda: span)
    tool_fn = foundation_model_tool("databricks-sonnet")
    fake_ws = MagicMock()
    fake_ws.api_client.do.return_value = _fake_chat_response("hi")

    await tool_fn(prompt="hello", ws=fake_ws)

    headers = fake_ws.api_client.do.call_args.kwargs["headers"]
    assert headers == {TRACEPARENT_HEADER: f"00-{'ab' * 16}-{'cd' * 8}-01"}


@pytest.mark.asyncio
async def test_foundation_model_sends_no_traceparent_without_active_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("apx_agent._audit.current_active_span", lambda: None)
    tool_fn = foundation_model_tool("databricks-sonnet")
    fake_ws = MagicMock()
    fake_ws.api_client.do.return_value = _fake_chat_response("hi")

    await tool_fn(prompt="hello", ws=fake_ws)

    headers = fake_ws.api_client.do.call_args.kwargs["headers"]
    assert "traceparent" not in headers


@pytest.mark.asyncio
async def test_foundation_model_no_system_prompt_sends_only_user() -> None:
    tool_fn = foundation_model_tool("databricks-claude-sonnet-4-6")

    fake_ws = MagicMock()
    fake_ws.api_client.do.return_value = _fake_chat_response("hi")

    await tool_fn(prompt="hello", ws=fake_ws)

    messages = fake_ws.api_client.do.call_args.kwargs["body"]["messages"]
    assert messages == [{"role": "user", "content": "hello"}]


@pytest.mark.asyncio
async def test_foundation_model_returns_error_string_on_exception() -> None:
    tool_fn = foundation_model_tool("databricks-claude-opus-4-7")

    fake_ws = MagicMock()
    fake_ws.api_client.do.side_effect = RuntimeError("gateway unreachable")

    result = await tool_fn(prompt="anything", ws=fake_ws)

    assert "system.ai.claude-opus-4-7 query failed" in result
    assert "gateway unreachable" in result


@pytest.mark.asyncio
async def test_foundation_model_returns_empty_on_no_choices() -> None:
    tool_fn = foundation_model_tool("databricks-claude-opus-4-7")
    fake_ws = MagicMock()
    fake_ws.api_client.do.return_value = {"choices": []}
    result = await tool_fn(prompt="anything", ws=fake_ws)
    assert result == ""


def test_foundation_model_rejects_custom_serving_endpoint_name() -> None:
    with pytest.raises(ValueError, match="Unity Gateway model service"):
        foundation_model_tool("my-custom-endpoint")
