"""Shared ConversationItem history-replay walk used by both agent converters.

``_history_replay_steps`` owns the walk; ``_conv_items_to_chat_msgs`` and
``_conv_items_to_lc_messages`` only build their own message types from those
steps. These tests pin coalescing, orphan drops, compaction, skipped item
types, and the per-agent message shapes.
"""

from __future__ import annotations

import pytest

pytest.importorskip("langchain_core")
pytest.importorskip("mlflow")

from langchain_core.messages import (  # noqa: E402
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from mlflow.types.agent import ChatAgentMessage  # noqa: E402

from apx_agent._chat_agent import _conv_items_to_chat_msgs  # noqa: E402
from apx_agent._compaction import SUMMARY_PREFIX  # noqa: E402
from apx_agent._conversation import (  # noqa: E402
    CompactionData,
    ConversationItem,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NativeToolData,
    ReasoningData,
    _HistoryReplayCompaction,
    _HistoryReplayFunctionCalls,
    _HistoryReplayMessage,
    _HistoryReplayToolOutput,
    _history_replay_steps,
)
from apx_agent._responses_agent import _conv_items_to_lc_messages  # noqa: E402


def _item(
    item_id: str,
    item_type: str,
    data: MessageData
    | FunctionCallData
    | FunctionCallOutputData
    | ReasoningData
    | CompactionData
    | NativeToolData,
    *,
    response_id: str = "r1",
) -> ConversationItem:
    return ConversationItem(
        id=item_id,
        type=item_type,
        status="completed",
        response_id=response_id,
        created_at=0,
        data=data,
    )


def _user(item_id: str, text: str, *, response_id: str = "r1") -> ConversationItem:
    return _item(
        item_id,
        "message",
        MessageData(role="user", content=[{"type": "input_text", "text": text}]),
        response_id=response_id,
    )


def _assistant(
    item_id: str, text: str, *, response_id: str = "r1"
) -> ConversationItem:
    return _item(
        item_id,
        "message",
        MessageData(
            role="assistant",
            content=[{"type": "output_text", "text": text}],
            agent="bot",
        ),
        response_id=response_id,
    )


def _call(
    item_id: str,
    call_id: str,
    name: str,
    arguments: str,
    *,
    response_id: str = "r1",
) -> ConversationItem:
    return _item(
        item_id,
        "function_call",
        FunctionCallData(
            agent="bot", name=name, arguments=arguments, call_id=call_id
        ),
        response_id=response_id,
    )


def _output(
    item_id: str, call_id: str, output: str, *, response_id: str = "r1"
) -> ConversationItem:
    return _item(
        item_id,
        "function_call_output",
        FunctionCallOutputData(call_id=call_id, output=output),
        response_id=response_id,
    )


def _assert_chat_tool_call(
    msg: ChatAgentMessage, index: int, call_id: str, name: str, arguments: str
) -> None:
    """Assert one ChatAgentMessage tool call's id, name, and stored arguments."""
    tool_calls = msg.tool_calls
    assert tool_calls is not None
    call = tool_calls[index]
    assert call.id == call_id
    assert call.function.name == name
    assert call.function.arguments == arguments


def test_shared_walk_joins_text_coalesces_calls_and_skips_non_replay_types() -> None:
    items = [
        _user("i1", "hello"),
        _item(
            "i2",
            "message",
            MessageData(
                role="assistant",
                content=[
                    {"type": "output_text", "text": "part-a"},
                    {"type": "output_text"},
                    {"type": "output_text", "text": "part-b"},
                ],
                agent="bot",
            ),
        ),
        _item(
            "i3",
            "reasoning",
            ReasoningData(
                agent="bot",
                summary=[{"type": "summary_text", "text": "think"}],
            ),
        ),
        _call("i4", "c1", "lookup", '{"q": "x"}'),
        _call("i5", "c2", "fetch", '{"id": 1}'),
        _output("i6", "c1", "one"),
        _output("i7", "c2", "two"),
        _item(
            "i8",
            "native_tool",
            NativeToolData(
                item={"type": "web_search_call", "id": "ws_1", "status": "completed"}
            ),
        ),
        _item(
            "i9",
            "compaction",
            CompactionData(
                summary="earlier turns",
                last_item_id="i0",
                model="bot",
                token_count=4,
            ),
        ),
        _assistant("i10", "done"),
    ]

    steps = _history_replay_steps(items)

    assert [type(step) for step in steps] == [
        _HistoryReplayMessage,
        _HistoryReplayMessage,
        _HistoryReplayFunctionCalls,
        _HistoryReplayToolOutput,
        _HistoryReplayToolOutput,
        _HistoryReplayCompaction,
        _HistoryReplayMessage,
    ]
    user_step, assistant_join, calls_step, out1, out2, compaction, done = steps
    assert isinstance(user_step, _HistoryReplayMessage)
    assert user_step.item_id == "i1"
    assert user_step.role == "user"
    assert user_step.text == "hello"
    assert isinstance(assistant_join, _HistoryReplayMessage)
    assert assistant_join.text == "part-apart-b"
    assert isinstance(calls_step, _HistoryReplayFunctionCalls)
    assert calls_step.last_item_id == "i5"
    assert [call.call_id for call in calls_step.calls] == ["c1", "c2"]
    assert [call.arguments for call in calls_step.calls] == ['{"q": "x"}', '{"id": 1}']
    assert isinstance(out1, _HistoryReplayToolOutput)
    assert out1.call_id == "c1" and out1.output == "one" and out1.item_id == "i6"
    assert isinstance(out2, _HistoryReplayToolOutput)
    assert out2.call_id == "c2" and out2.output == "two"
    assert isinstance(compaction, _HistoryReplayCompaction)
    assert compaction.item_id == "i9" and compaction.summary == "earlier turns"
    assert isinstance(done, _HistoryReplayMessage)
    assert done.role == "assistant" and done.text == "done"


def test_shared_walk_does_not_coalesce_function_calls_with_different_response_ids() -> None:
    items = [
        _call("i1", "c1", "lookup", "{}", response_id="r1"),
        _output("i2", "c1", "one", response_id="r1"),
        _call("i3", "c2", "fetch", "{}", response_id="r2"),
        _output("i4", "c2", "two", response_id="r2"),
    ]
    steps = _history_replay_steps(items)
    call_steps = [step for step in steps if isinstance(step, _HistoryReplayFunctionCalls)]
    assert len(call_steps) == 2
    assert [step.last_item_id for step in call_steps] == ["i1", "i3"]
    assert [step.calls[0].call_id for step in call_steps] == ["c1", "c2"]


def test_shared_walk_drops_orphaned_tool_outputs_and_calls() -> None:
    items = [
        _user("i1", "go"),
        _call("i2", "c1", "lookup", "{}"),
        _output("i3", "c1", "ok"),
        _output("i4", "orphan-out", "no-call"),
        _call("i5", "orphan-call", "fetch", "{}"),
        _assistant("i6", "done"),
    ]
    steps = _history_replay_steps(items)
    assert [type(step) for step in steps] == [
        _HistoryReplayMessage,
        _HistoryReplayFunctionCalls,
        _HistoryReplayToolOutput,
        _HistoryReplayMessage,
    ]
    tool_output = steps[2]
    assert isinstance(tool_output, _HistoryReplayToolOutput)
    assert tool_output.call_id == "c1"


def test_both_converters_replay_the_shared_walk() -> None:
    items = [
        _user("i1", "hello"),
        _item(
            "i2",
            "reasoning",
            ReasoningData(
                agent="bot",
                summary=[{"type": "summary_text", "text": "think"}],
            ),
        ),
        _call("i3", "c1", "lookup", '{"q": "x"}'),
        _call("i4", "c2", "fetch", "not-json"),
        _output("i5", "c1", "one"),
        _output("i6", "c2", "two"),
        _output("i7", "orphan", "dropped"),
        _item(
            "i8",
            "native_tool",
            NativeToolData(
                item={"type": "web_search_call", "id": "ws_1", "status": "completed"}
            ),
        ),
        _item(
            "i9",
            "compaction",
            CompactionData(
                summary="earlier turns",
                last_item_id="i0",
                model="bot",
                token_count=4,
            ),
        ),
        _assistant("i10", "done"),
    ]

    chat = _conv_items_to_chat_msgs(items)
    assert [msg.role for msg in chat] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "system",
        "assistant",
    ]
    assert chat[0].id == "i1" and chat[0].content == "hello"
    assert chat[1].id == "i4" and chat[1].content == ""
    _assert_chat_tool_call(chat[1], 0, "c1", "lookup", '{"q": "x"}')
    # Chat keeps stored argument strings, including ones that are not JSON.
    _assert_chat_tool_call(chat[1], 1, "c2", "fetch", "not-json")
    assert chat[2].name == "tool" and chat[2].tool_call_id == "c1"
    assert chat[2].id == "i5" and chat[2].content == "one"
    assert chat[3].name == "tool" and chat[3].tool_call_id == "c2"
    assert chat[4].id == "i9"
    assert chat[4].content == f"{SUMMARY_PREFIX}\nearlier turns"
    assert chat[5].id == "i10" and chat[5].content == "done"

    lc = _conv_items_to_lc_messages(items)
    assert [type(msg) for msg in lc] == [
        HumanMessage,
        AIMessage,
        ToolMessage,
        ToolMessage,
        SystemMessage,
        AIMessage,
    ]
    assert lc[0].content == "hello"
    assert lc[1].tool_calls[0]["name"] == "lookup"
    assert lc[1].tool_calls[0]["id"] == "c1"
    assert lc[1].tool_calls[0]["args"] == {"q": "x"}
    # Responses coerces arguments; unparseable JSON becomes {}.
    assert lc[1].tool_calls[1]["name"] == "fetch"
    assert lc[1].tool_calls[1]["args"] == {}
    assert lc[2].tool_call_id == "c1" and lc[2].content == "one"
    assert lc[3].tool_call_id == "c2" and lc[3].content == "two"
    assert lc[4].content == f"{SUMMARY_PREFIX}\nearlier turns"
    assert lc[5].content == "done"
    # LangChain replay messages do not carry the conversation item id.
    assert lc[0].id is None
    assert lc[1].id is None
    assert lc[4].id is None
