"""Tests for genie_trace (#1323): apx.genie.* attributes, SQL masking, the BYO
helper, binding + Genie One tagging, and the four apx tool surfaces.

Everything runs on injected fakes: a capture-all span stands in for MLflow and
workspace clients are stubs — no live workspace, no tracking server.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import MagicMock

import apx_agent.genie as g
from apx_agent import genie_tool, genie_trace, genie_query_tool
from apx_agent._audit import AuditAttrs
from apx_agent.genie_trace import (
    GenieTurn,
    mask_sql_literals,
    prepare_sql,
    stamp_genie_turn,
    tag_binding_result,
    tag_genie_error,
    tag_genie_message,
    tag_genie_one_state,
    turn_from_binding_query_result,
    turn_from_message,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeSpan:
    """A capture-all stand-in for an MLflow span."""

    def __init__(self, trace_id: str = "tr-test") -> None:
        self.trace_id = trace_id
        self.attributes: dict[str, Any] = {}

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value


@pytest.fixture
def span(monkeypatch):
    """An active fake span; trace tags are captured instead of written."""
    genie_trace._TRACE_TAGS.clear()
    fake = _FakeSpan()
    monkeypatch.setattr(genie_trace, "current_active_span", lambda: fake)
    tags: list[dict[str, str]] = []
    monkeypatch.setattr(genie_trace, "set_trace_tags", lambda t: tags.append(t))
    fake.captured_tags = tags
    return fake


def _msg(
    *,
    status: str = "COMPLETED",
    text: str | None = None,
    sql: str | None = None,
    statement_id: str | None = None,
    row_count: int | None = None,
    error: Any = None,
) -> SimpleNamespace:
    """A chat-mode Genie message in the SDK/as_dict shape (attributes + keys)."""
    attachments = []
    if text is not None:
        attachments.append({"text": {"content": text}})
    if sql is not None:
        attachments.append({
            "query": {
                "query": sql,
                "statement_id": statement_id,
                "query_result_metadata": {"row_count": row_count},
            }
        })
    return SimpleNamespace(
        space_id="sp-1",
        conversation_id="conv-1",
        message_id="msg-1",
        status=status,
        error=error,
        attachments=attachments,
    )


def _statement(columns: list[str], total: int) -> SimpleNamespace:
    return SimpleNamespace(
        manifest=SimpleNamespace(
            schema=SimpleNamespace(columns=[SimpleNamespace(name=c) for c in columns]),
            total_row_count=total,
        ),
        result=SimpleNamespace(data_array=[], next_chunk_index=None),
    )


# ---------------------------------------------------------------------------
# SQL literal masking — APX_GENIE_SQL_TRACE
# ---------------------------------------------------------------------------


def test_mask_replaces_single_and_double_quoted_literals():
    assert mask_sql_literals("SELECT * FROM t WHERE a = 'west' AND b = \"x\"") == (
        "SELECT * FROM t WHERE a = ? AND b = ?"
    )


def test_mask_handles_doubled_quote_escapes():
    assert mask_sql_literals("WHERE name = 'it''s'") == "WHERE name = ?"


def test_prepare_sql_redacts_by_default(monkeypatch):
    monkeypatch.delenv("APX_GENIE_SQL_TRACE", raising=False)
    assert prepare_sql("SELECT * FROM t WHERE a = 'secret'") == "SELECT * FROM t WHERE a = ?"


def test_prepare_sql_full_records_verbatim(monkeypatch):
    monkeypatch.setenv("APX_GENIE_SQL_TRACE", "full")
    assert prepare_sql("WHERE a = 'secret'") == "WHERE a = 'secret'"


def test_prepare_sql_off_records_nothing(monkeypatch):
    monkeypatch.setenv("APX_GENIE_SQL_TRACE", "off")
    assert prepare_sql("SELECT 1") is None


def test_prepare_sql_unknown_value_falls_back_to_redacted(monkeypatch):
    monkeypatch.setenv("APX_GENIE_SQL_TRACE", "verbose")
    assert prepare_sql("WHERE a = 'x'") == "WHERE a = ?"


def test_sql_is_truncated_to_the_documented_limit(monkeypatch):
    monkeypatch.setenv("APX_GENIE_SQL_TRACE", "full")
    turn = turn_from_message(_msg(sql=f"SELECT {'x' * 5000}"), mode="chat")
    assert turn.sql is not None
    assert len(turn.sql) == genie_trace.SQL_ATTR_LIMIT


# ---------------------------------------------------------------------------
# turn_from_message — classification and field extraction
# ---------------------------------------------------------------------------


def test_completed_query_turn_is_answered_with_masked_sql():
    turn = turn_from_message(
        _msg(sql="SELECT * FROM sales.orders WHERE region = 'west'", statement_id="st-1", row_count=7),
        mode="chat",
    )
    assert turn.outcome == "answered"
    assert turn.status == "COMPLETED"
    assert turn.sql == "SELECT * FROM sales.orders WHERE region = ?"
    assert turn.statement_id == "st-1"
    assert turn.row_count == 7
    assert turn.conversation_id == "conv-1"
    assert turn.message_id == "msg-1"


def test_completed_text_only_turn_is_a_clarification():
    turn = turn_from_message(_msg(text="Which region did you mean?"), mode="chat")
    assert turn.outcome == "clarification"
    assert turn.sql is None


def test_failed_status_is_an_error_outcome():
    turn = turn_from_message(_msg(status="FAILED", error={"type": "GENERIC_ERROR", "message": "boom"}), mode="chat")
    assert turn.outcome == "error"
    assert turn.status == "FAILED"
    assert turn.error == "GENERIC_ERROR: boom"


def test_timed_out_binding_message_gets_the_timeout_marker():
    result = {"status": "IN_PROGRESS", "timed_out": True, "conversation_id": "c", "message_id": "m"}
    turn = turn_from_message(result, mode="binding")
    assert turn.status == genie_trace.STATUS_TIMED_OUT
    assert turn.outcome == "error"


def test_statement_response_adds_shape_without_row_values():
    turn = turn_from_message(
        _msg(sql="SELECT a, b FROM t"),
        mode="chat",
        statement_response=_statement(["a", "b"], 42),
    )
    assert turn.columns == ["a", "b"]
    assert turn.row_count == 42


# ---------------------------------------------------------------------------
# Stamping — attributes on the span, tags on the trace, no-op without a span
# ---------------------------------------------------------------------------


def test_tag_genie_message_stamps_the_documented_attributes(span):
    tag_genie_message(span, _msg(sql="SELECT 'x'", statement_id="st-9"), mode="chat", latency_ms=120)
    assert span.attributes[AuditAttrs.GENIE_MODE] == "chat"
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "answered"
    assert span.attributes[AuditAttrs.GENIE_SPACE_ID] == "sp-1"
    assert span.attributes[AuditAttrs.GENIE_CONVERSATION_ID] == "conv-1"
    assert span.attributes[AuditAttrs.GENIE_MESSAGE_ID] == "msg-1"
    assert span.attributes[AuditAttrs.GENIE_STATUS] == "COMPLETED"
    assert span.attributes[AuditAttrs.GENIE_SQL] == "SELECT ?"
    assert span.attributes[AuditAttrs.GENIE_STATEMENT_ID] == "st-9"
    assert span.attributes[AuditAttrs.GENIE_LATENCY_MS] == 120


def test_tag_genie_message_returns_the_turn_even_without_a_span(monkeypatch):
    monkeypatch.setattr(genie_trace, "current_active_span", lambda: None)
    turn = tag_genie_message(None, _msg(text="hi"), mode="chat")
    assert isinstance(turn, GenieTurn)
    assert turn.outcome == "clarification"


def test_tag_genie_message_uses_the_active_span_when_span_is_none(span):
    tag_genie_message(None, _msg(text="hi"), mode="chat")
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "clarification"


def test_stamp_updates_space_ids_and_turns_tags(span):
    stamp_genie_turn(span, GenieTurn(space_id="sp-b", mode="chat", outcome="answered"))
    stamp_genie_turn(span, GenieTurn(space_id="sp-a", mode="chat", outcome="answered"))
    assert span.captured_tags[-1] == {
        AuditAttrs.GENIE_TRACE_SPACE_IDS: "sp-a,sp-b",
        AuditAttrs.GENIE_TRACE_TURNS: "2",
    }


def test_error_tagging_records_class_and_message(span):
    tag_genie_error(ValueError("no space"), mode="chat", space_id="sp-1", latency_ms=5)
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "error"
    assert span.attributes[AuditAttrs.GENIE_ERROR].startswith("ValueError: no space")
    assert span.attributes[AuditAttrs.GENIE_SPACE_ID] == "sp-1"


def test_row_values_are_never_recorded(span):
    msg = _msg(sql="SELECT a FROM t")
    tag_genie_message(
        span, msg, mode="chat",
        statement_response=SimpleNamespace(
            manifest=SimpleNamespace(
                schema=SimpleNamespace(columns=[SimpleNamespace(name="a")]),
                total_row_count=1,
            ),
            result=SimpleNamespace(data_array=[["secret-value"]], next_chunk_index=None),
        ),
    )
    assert "secret-value" not in json.dumps(span.attributes)
    assert span.attributes[AuditAttrs.GENIE_COLUMNS] == "a"
    assert span.attributes[AuditAttrs.GENIE_ROW_COUNT] == 1


# ---------------------------------------------------------------------------
# BYO helper — genie_span + tag_genie_message in plain and tool-shaped code
# ---------------------------------------------------------------------------


@pytest.fixture
def byo_spans(monkeypatch):
    """genie_span yields fresh fake spans; each is recorded for assertions."""
    import contextlib

    made: list[_FakeSpan] = []

    @contextlib.contextmanager
    def fake_safe_span(name: str, *, span_type: str = "UNKNOWN", inputs: Any = None, attributes: Any = None):
        fake = _FakeSpan()
        made.append(fake)
        yield fake

    monkeypatch.setattr(genie_trace, "safe_span", fake_safe_span)
    return made


def test_genie_span_stamps_mode_space_and_latency(byo_spans):
    with genie_trace.genie_span("sp-7", mode="chat") as span:
        pass
    assert byo_spans[0].attributes[AuditAttrs.GENIE_MODE] == "chat"
    assert byo_spans[0].attributes[AuditAttrs.GENIE_SPACE_ID] == "sp-7"
    assert AuditAttrs.GENIE_LATENCY_MS in byo_spans[0].attributes


def test_genie_span_without_space_omits_the_space_id(byo_spans):
    with genie_trace.genie_span(mode="binding"):
        pass
    assert AuditAttrs.GENIE_SPACE_ID not in byo_spans[0].attributes


def test_byo_plain_python_tags_a_direct_sdk_call(byo_spans):
    class FakeGenie:
        def start_conversation_and_wait(self, space_id: str, content: str):
            return _msg(sql="SELECT * FROM sales.orders", text="Sales were up.")

    ws = SimpleNamespace(genie=FakeGenie())
    with genie_trace.genie_span("sp-1", mode="chat") as span:
        msg = ws.genie.start_conversation_and_wait("sp-1", "How were sales?")
        tag_genie_message(span, msg)
    assert byo_spans[0].attributes[AuditAttrs.GENIE_OUTCOME] == "answered"
    assert byo_spans[0].attributes[AuditAttrs.GENIE_SQL] == "SELECT * FROM sales.orders"


def test_byo_langgraph_style_tool_tags_its_own_span(byo_spans):
    """A LangGraph tool node shape: a function the graph calls with one question arg."""

    def ask_sales(question: str) -> str:
        """Ask the sales Genie space."""
        ws = SimpleNamespace(genie=SimpleNamespace(
            start_conversation_and_wait=lambda space_id, content: _msg(text="clarify?"),
        ))
        with genie_trace.genie_span("sp-1", mode="chat") as span:
            msg = ws.genie.start_conversation_and_wait("sp-1", question)
            tag_genie_message(span, msg)
        return "done"

    assert ask_sales("top products?") == "done"
    assert byo_spans[0].attributes[AuditAttrs.GENIE_OUTCOME] == "clarification"


def test_byo_openai_style_function_tool(byo_spans):
    """An OpenAI-style function tool: same helper, sync function, dict result."""

    def ask_sales(arguments: dict[str, Any]) -> dict[str, Any]:
        ws = SimpleNamespace(genie=SimpleNamespace(
            start_conversation_and_wait=lambda space_id, content: _msg(sql="SELECT 1"),
        ))
        with genie_trace.genie_span("sp-1", mode="chat") as span:
            msg = ws.genie.start_conversation_and_wait("sp-1", arguments["question"])
            tag_genie_message(span, msg)
        return {"answer": "ok"}

    assert ask_sales({"question": "q"}) == {"answer": "ok"}
    assert byo_spans[0].attributes[AuditAttrs.GENIE_OUTCOME] == "answered"


# ---------------------------------------------------------------------------
# agent.toml genie_agent binding results
# ---------------------------------------------------------------------------


def test_binding_ask_result_tags_message_fields(span):
    result = {
        "space_id": "0" * 32,
        "conversation_id": "c1",
        "message_id": "m1",
        "deep_link": "https://example/genie",
        "status": "COMPLETED",
        "attachments": [{"query": {"query": "SELECT 'lit'", "statement_id": "st"}}],
    }
    tag_binding_result("sales_ask", result, latency_ms=50)
    assert span.attributes[AuditAttrs.GENIE_MODE] == "binding"
    assert span.attributes[AuditAttrs.GENIE_SPACE_ID] == "0" * 32
    assert span.attributes[AuditAttrs.GENIE_SQL] == "SELECT ?"
    assert span.attributes[AuditAttrs.GENIE_STATEMENT_ID] == "st"
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "answered"


def test_binding_query_result_tags_shape_and_never_rows(span):
    result = {
        "space_id": "1" * 32,
        "conversation_id": "c1",
        "message_id": "m1",
        "attachment_id": "a1",
        "status": {"state": "SUCCEEDED"},
        "columns": [{"name": "region"}, {"name": "rev"}],
        "rows": [["west", 10], ["east", 5]],
        "total_row_count": 2,
        "truncated": False,
    }
    tag_binding_result("sales_query_result", result, latency_ms=10)
    assert span.attributes[AuditAttrs.GENIE_COLUMNS] == "region,rev"
    assert span.attributes[AuditAttrs.GENIE_ROW_COUNT] == 2
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "answered"
    assert "west" not in json.dumps(span.attributes)


def test_binding_query_result_failed_statement_is_an_error():
    turn = turn_from_binding_query_result({"status": {"state": "FAILED"}, "columns": []})
    assert turn.outcome == "error"
    assert turn.status == "FAILED"


def test_binding_result_that_is_not_a_dict_is_ignored(span):
    tag_binding_result("sales_ask", "not a dict")
    assert span.attributes == {}


# ---------------------------------------------------------------------------
# Genie One — mode binding, no space ID
# ---------------------------------------------------------------------------


def test_genie_one_completed_answer(span):
    tag_genie_one_state(
        {"status": "completed", "final_answer": "Sales were up.", "conversation_id": "c1", "response_id": "r1"},
        latency_ms=900,
    )
    assert span.attributes[AuditAttrs.GENIE_MODE] == "binding"
    assert AuditAttrs.GENIE_SPACE_ID not in span.attributes
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "answered"
    assert span.attributes[AuditAttrs.GENIE_CONVERSATION_ID] == "c1"


def test_genie_one_unfinished_is_an_error(span):
    tag_genie_one_state({"status": "in_progress"}, latency_ms=100)
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "error"
    assert AuditAttrs.GENIE_SPACE_ID not in span.attributes


# ---------------------------------------------------------------------------
# The four apx tool surfaces, wired end to end
# ---------------------------------------------------------------------------


def _ws_chat(msg: Any, *, columns: list[str] | None = None, rows: list[list[Any]] | None = None) -> MagicMock:
    """A WorkspaceClient stub for chat-mode tools (mirrors tests/test_genie.py)."""
    ws = MagicMock()
    ws.genie.start_conversation_and_wait.return_value = msg
    qr = MagicMock()
    qr.statement_response.manifest.schema.columns = [SimpleNamespace(name=c) for c in (columns or [])]
    qr.statement_response.manifest.total_row_count = len(rows or [])
    qr.statement_response.result.next_chunk_index = None
    qr.statement_response.result.data_array = rows or []
    ws.genie.get_message_query_result_by_attachment.return_value = qr
    return ws


def _sdk_msg(*, status: str, text: str | None = None, sql: str | None = None) -> MagicMock:
    """A MagicMock GenieMessage (the MagicMock shape decode paths expect)."""
    from databricks.sdk.service.dashboards import MessageStatus

    msg = MagicMock()
    msg.status = MessageStatus(status)
    msg.error = None
    msg.conversation_id = "conv-1"
    msg.message_id = "msg-1"
    attachments = []
    if text is not None:
        att = MagicMock()
        att.text = MagicMock(content=text)
        att.query = None
        att.attachment_id = None
        attachments.append(att)
    if sql is not None:
        att = MagicMock()
        att.text = None
        att.query = MagicMock(query=sql, statement_id="st-1")
        att.query.query_result_metadata = None
        att.attachment_id = "att-1"
        attachments.append(att)
    msg.attachments = attachments
    return msg


@pytest.mark.asyncio
async def test_genie_tool_tags_chat_turn(span):
    ws = _ws_chat(_sdk_msg(status="COMPLETED", text="Revenue was up", sql="SELECT * FROM t WHERE r = 'w'"))
    result = await genie_tool("sp-1")(question="revenue?", ws=ws)
    assert result == "Revenue was up"
    assert span.attributes[AuditAttrs.GENIE_MODE] == "chat"
    assert span.attributes[AuditAttrs.GENIE_SPACE_ID] == "sp-1"
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "answered"
    assert span.attributes[AuditAttrs.GENIE_SQL] == "SELECT * FROM t WHERE r = ?"
    assert span.attributes[AuditAttrs.GENIE_LATENCY_MS] >= 0
    assert span.captured_tags[-1][AuditAttrs.GENIE_TRACE_SPACE_IDS] == "sp-1"


@pytest.mark.asyncio
async def test_genie_tool_failed_message_tags_error(span):
    ws = _ws_chat(_sdk_msg(status="FAILED"))
    result = await genie_tool("sp-1")(question="bad", ws=ws)
    assert "did not complete" in result
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "error"
    assert span.attributes[AuditAttrs.GENIE_STATUS] == "FAILED"


@pytest.mark.asyncio
async def test_genie_query_tool_stamps_result_shape(span):
    ws = _ws_chat(
        _sdk_msg(status="COMPLETED", text="Top: A", sql="SELECT product FROM t"),
        columns=["product"],
        rows=[["A"], ["B"]],
    )
    result = await genie_query_tool("sp-1")(question="top products?", ws=ws)
    assert result["result_count"] == 2
    assert span.attributes[AuditAttrs.GENIE_COLUMNS] == "product"
    assert span.attributes[AuditAttrs.GENIE_ROW_COUNT] == 2
    assert "A" not in str(span.attributes[AuditAttrs.GENIE_COLUMNS])


@pytest.mark.asyncio
async def test_genie_tool_exception_tags_error_turn(span):
    from databricks.sdk.errors.base import DatabricksError

    from apx_agent._errors import ToolError

    ws = MagicMock()
    ws.genie.start_conversation_and_wait.side_effect = DatabricksError("api down")
    with pytest.raises(ToolError):
        await genie_tool("sp-1")(question="q", ws=ws)
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "error"
    assert "DatabricksError" in span.attributes[AuditAttrs.GENIE_ERROR]


def _sse(events: list[dict[str, Any]]) -> bytes:
    return b"".join(
        f"event: {e['type']}\r\ndata: {json.dumps(e)}\r\n\r\n".encode() for e in events
    )


class _Stream:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.pos = 0

    def read(self, n: int = -1) -> bytes:
        chunk = self.payload[self.pos:self.pos + n]
        self.pos += len(chunk)
        return chunk

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _fresh_agent_registry(monkeypatch):
    registry = g.GenieConversations()
    monkeypatch.setattr(g, "_AGENT_CONVERSATIONS", registry)
    yield registry


@pytest.mark.asyncio
async def test_genie_agent_tool_tags_agent_turn(span):
    from apx_agent import genie_agent_tool

    output = [
        {"type": "function_call", "id": "fc1", "call_id": "call1", "name": "execute_sql",
         "arguments": json.dumps({"sql": "SELECT region FROM sales WHERE region = 'west'"})},
        {"type": "message", "role": "assistant", "id": "m1",
         "content": [{"type": "output_text", "text": "West leads.", "annotations": []}]},
    ]
    events = [
        {"type": "response.completed", "sequence_number": 1,
         "response": {"id": "r1", "status": "completed", "conversation_id": "c1", "output": output}},
    ]
    ws = MagicMock()
    ws.api_client.do.return_value = {"contents": _Stream(_sse(events))}
    answer = await genie_agent_tool("sp-1")(question="revenue?", ws=ws)
    assert "West leads." in answer
    assert span.attributes[AuditAttrs.GENIE_MODE] == "agent"
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "answered"
    assert span.attributes[AuditAttrs.GENIE_CONVERSATION_ID] == "c1"
    assert span.attributes[AuditAttrs.GENIE_SQL] == "SELECT region FROM sales WHERE region = ?"


@pytest.mark.asyncio
async def test_genie_agent_tool_failed_response_tags_error(span):
    from apx_agent import genie_agent_tool
    from apx_agent._errors import ToolError

    events = [
        {"type": "response.failed", "sequence_number": 1,
         "response": {"id": "r1", "status": "failed", "conversation_id": "c1",
                      "error": {"code": "boom", "message": "failed hard"}, "output": []}},
    ]
    ws = MagicMock()
    ws.api_client.do.return_value = {"contents": _Stream(_sse(events))}
    with pytest.raises(ToolError):
        await genie_agent_tool("sp-1")(question="q", ws=ws)
    assert span.attributes[AuditAttrs.GENIE_MODE] == "agent"
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "error"


@pytest.mark.asyncio
async def test_genie_one_tool_tags_binding_mode_without_space(span, monkeypatch):
    from apx_agent import genie_one_tool

    monkeypatch.setattr(
        g, "_genie_one_state",
        lambda ws, question, *, wait_s, poll_s: _async_state(
            {"status": "completed", "final_answer": "Up.", "conversation_id": "c1", "response_id": "r1"}
        ),
    )
    result = await genie_one_tool()(question="q", ws=MagicMock())
    assert result.startswith("Up.")
    assert span.attributes[AuditAttrs.GENIE_MODE] == "binding"
    assert AuditAttrs.GENIE_SPACE_ID not in span.attributes
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "answered"


async def _async_state(state: dict[str, Any]) -> dict[str, Any]:
    return state


# ---------------------------------------------------------------------------
# The _platform_tools binding wrapper
# ---------------------------------------------------------------------------


class _FakeBindingTool:
    """The LangChain-tool shape _tag_genie_bindings wraps (name/func/coroutine/model_copy)."""

    def __init__(self, name: str, func: Any = None, coroutine: Any = None) -> None:
        self.name = name
        self.func = func
        self.coroutine = coroutine

    def model_copy(self, update: dict[str, Any]) -> "_FakeBindingTool":
        copied = _FakeBindingTool(self.name, self.func, self.coroutine)
        for key, value in update.items():
            if key == "func":
                copied.func = value
            elif key == "coroutine":
                copied.coroutine = value
        return copied


def test_binding_wrapper_tags_sync_results(span):
    from apx_agent._platform_tools import _tag_genie_bindings

    tool = _FakeBindingTool("sales_ask", func=lambda question: {"status": "COMPLETED", "attachments": []})
    wrapped = _tag_genie_bindings([tool], {"sales_": "f" * 32})[0]
    result = wrapped.func(question="hi")
    assert result["status"] == "COMPLETED"
    assert span.attributes[AuditAttrs.GENIE_MODE] == "binding"
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "error"  # COMPLETED but no content


@pytest.mark.asyncio
async def test_binding_wrapper_tags_async_results(span):
    from apx_agent._platform_tools import _tag_genie_bindings

    async def ask(question: str) -> dict[str, Any]:
        return {"status": "COMPLETED", "attachments": [{"text": {"content": "which one?"}}]}

    tool = _FakeBindingTool("sales_ask", coroutine=ask)
    wrapped = _tag_genie_bindings([tool], {"sales_": "f" * 32})[0]
    await wrapped.coroutine(question="hi")
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "clarification"


def test_binding_wrapper_tags_raised_calls_with_the_space(span):
    from apx_agent._platform_tools import _tag_genie_bindings

    def boom(question: str) -> dict[str, Any]:
        raise RuntimeError("auth failed")

    tool = _FakeBindingTool("sales_ask", func=boom)
    wrapped = _tag_genie_bindings([tool], {"sales_": "f" * 32})[0]
    with pytest.raises(RuntimeError, match="auth failed"):
        wrapped.func(question="hi")
    assert span.attributes[AuditAttrs.GENIE_OUTCOME] == "error"
    assert span.attributes[AuditAttrs.GENIE_SPACE_ID] == "f" * 32
