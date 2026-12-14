"""Layered context compaction (#1403).

Stage 1 clears old tool-result bodies (and binary blocks) per model call;
stage 2 summarizes older history into a stored ``compaction`` item at
history load and later turns reuse it; stage 3 drops the oldest whole turns
only when the prompt still does not fit. Stored items are never rewritten
or deleted, and a tool call is never split from its result.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")
pytest.importorskip("mlflow")

from langchain_core.language_models.fake_chat_models import (  # noqa: E402
    GenericFakeChatModel,
)
from langchain_core.messages import (  # noqa: E402
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.messages.utils import count_tokens_approximately  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from mlflow.types.agent import ChatAgentMessage  # noqa: E402

from apx_agent import LlmAgent, _compile, chat_agent_for  # noqa: E402
from apx_agent._chat_agent import _conv_items_to_chat_msgs, _to_langchain_messages  # noqa: E402
from apx_agent._compaction import (  # noqa: E402
    BINARY_CONTENT_CLEARED,
    RECENT_TURNS,
    SUMMARY_PREFIX,
    TOOL_RESULT_CLEARED,
    clear_old_tool_results,
    collapse_compaction,
    coverage_split,
)
from apx_agent._conversation import (  # noqa: E402
    CompactionData,
    ConversationItem,
    FunctionCallData,
    FunctionCallOutputData,
    InMemoryConversationStore,
    MessageData,
    NewConversationItem,
)
from apx_agent._responses_agent import (  # noqa: E402
    _conv_items_to_lc_messages,
    _maybe_compact_conv_items,
)

INSTRUCTIONS = "You are a terse assistant."
SENT: list[list[Any]] = []


class _RecordingFake(GenericFakeChatModel):
    """Scripted model that records every prompt (module list: Pydantic rejects attrs)."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: list[Any], *args: Any, **kwargs: Any) -> Any:
        SENT.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


def lookup(q: str) -> str:
    """Look something up."""
    return f"result for {q}"


def _install(monkeypatch: pytest.MonkeyPatch, replies: list[AIMessage]) -> None:
    SENT.clear()
    model = _RecordingFake(messages=iter(replies))
    monkeypatch.setattr(
        _compile,
        "_build_chat_databricks",
        lambda endpoint, *, temperature=None, max_tokens=None: model,
    )


def _turn(t: int, *, tool_chars: int = 400, text_chars: int = 40) -> list[Any]:
    return [
        HumanMessage(content=f"question {t} " + "q" * text_chars),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"q": str(t)}, "id": f"c{t}"}]),
        ToolMessage(content="tool " + "t" * tool_chars, tool_call_id=f"c{t}"),
        AIMessage(content=f"answer {t} " + "a" * text_chars),
    ]


def _history(turns: int, **kwargs: Any) -> list[Any]:
    return [m for t in range(turns) for m in _turn(t, **kwargs)]


def _assert_pairs_intact(prompt: list[Any]) -> None:
    calls = {c["id"] for m in prompt if isinstance(m, AIMessage) for c in m.tool_calls}
    results = {m.tool_call_id for m in prompt if isinstance(m, ToolMessage)}
    assert calls == results, f"split tool pair: calls={calls} results={results}"


def _tool_messages(messages: list[Any]) -> list[Any]:
    return [m for m in messages if isinstance(m, ToolMessage)]


def _msg_text(message: Any) -> str:
    content = message.content
    return content if isinstance(content, str) else str(content)


def _run(agent: LlmAgent, messages: list[Any]) -> Any:
    graph = _compile.compile_to_langgraph(agent, ws=None, model="m", checkpointer=InMemorySaver())
    graph.invoke({"messages": messages}, {"configurable": {"thread_id": "t1"}})
    return graph


# ---------------------------------------------------------------------------
# Stage 1 — clear old tool results (per model call, request only)
# ---------------------------------------------------------------------------


def test_stage1_clears_old_tool_results_and_keeps_recent_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _history(8, tool_chars=400, text_chars=40)
    system = SystemMessage(content=INSTRUCTIONS)
    cleared_estimate = count_tokens_approximately([system, *clear_old_tool_results(history)])
    budget = cleared_estimate + 20
    assert count_tokens_approximately([system, *history]) > budget, "precondition: over budget"
    _install(monkeypatch, [AIMessage(content="done")])

    graph = _run(
        LlmAgent(tools=[lookup], instructions=INSTRUCTIONS, context_window_tokens=budget),
        history,
    )

    (prompt,) = SENT
    assert prompt[0] == system or _msg_text(prompt[0]) == INSTRUCTIONS
    assert count_tokens_approximately(prompt) <= budget
    # No truncation: every turn is still present.
    assert len([m for m in prompt if isinstance(m, HumanMessage)]) == 8
    # Old tool results are markers; the recent window stays verbatim.
    tools = _tool_messages(prompt)
    assert len(tools) == 8
    assert [m.content for m in tools[:-RECENT_TURNS]] == [TOOL_RESULT_CLEARED] * (
        len(tools) - RECENT_TURNS
    )
    assert all(m.content.startswith("tool ") for m in tools[-RECENT_TURNS:])
    _assert_pairs_intact(prompt)
    # The caller's messages and graph state keep the original bodies.
    assert all(m.content.startswith("tool ") for m in _tool_messages(history))
    stored = graph.get_state({"configurable": {"thread_id": "t1"}}).values["messages"]
    assert all(m.content.startswith("tool ") for m in _tool_messages(stored))


def test_fitting_prompt_is_sent_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    history = _history(4)
    budget = count_tokens_approximately([SystemMessage(content=INSTRUCTIONS), *history]) + 100
    _install(monkeypatch, [AIMessage(content="done")])

    _run(
        LlmAgent(tools=[lookup], instructions=INSTRUCTIONS, context_window_tokens=budget),
        history,
    )

    (prompt,) = SENT
    assert [m.content for m in _tool_messages(prompt)] == [
        m.content for m in _tool_messages(history)
    ]


def test_clear_old_tool_results_strips_binary_blocks_in_old_turns() -> None:
    old = HumanMessage(content=[
        {"type": "text", "text": "look at this"},
        {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}},
    ])
    messages = [old, *_history(RECENT_TURNS)]
    cleared = clear_old_tool_results(messages)

    content = cleared[0].content
    assert content[0] == {"type": "text", "text": "look at this"}
    assert content[1] == {"type": "text", "text": BINARY_CONTENT_CLEARED}
    # The original message is untouched.
    assert old.content[1]["type"] == "image_url"


# ---------------------------------------------------------------------------
# Stage 3 — truncate only when clearing is not enough; never split a pair
# ---------------------------------------------------------------------------


def test_stage3_truncates_only_when_clearing_is_not_enough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _history(10, tool_chars=200, text_chars=300)
    system = SystemMessage(content=INSTRUCTIONS)
    budget = 500
    assert (
        count_tokens_approximately([system, *clear_old_tool_results(history)]) > budget
    ), "precondition: over budget even after stage 1"
    _install(monkeypatch, [AIMessage(content="done")])

    _run(
        LlmAgent(tools=[lookup], instructions=INSTRUCTIONS, context_window_tokens=budget),
        history,
    )

    (prompt,) = SENT
    assert isinstance(prompt[0], SystemMessage)
    assert count_tokens_approximately(prompt) <= budget
    assert 1 < len(prompt) < len(history), "stage 3 dropped the oldest turns"
    assert _msg_text(prompt[-1]).startswith("answer 9"), "the latest turn is kept"
    _assert_pairs_intact(prompt)
    kept_old_tools = _tool_messages(prompt)[:-RECENT_TURNS]
    assert all(m.content == TOOL_RESULT_CLEARED for m in kept_old_tools)


# ---------------------------------------------------------------------------
# Stage 2 — summarize older history into a stored compaction item
# ---------------------------------------------------------------------------


def _seed_turn_items(turn: int, response_id: str, *, big: bool) -> list[NewConversationItem]:
    user_text = f"user turn {turn} " + ("u" * 1200 if big else "brief")
    answer_text = f"assistant turn {turn} " + ("a" * 400 if big else "brief")
    return [
        NewConversationItem(
            type="message",
            response_id=response_id,
            data=MessageData(role="user", content=[{"type": "input_text", "text": user_text}]),
        ),
        NewConversationItem(
            type="function_call",
            response_id=response_id,
            data=FunctionCallData(agent="m", name="lookup", arguments="{}", call_id=f"call{turn}"),
        ),
        NewConversationItem(
            type="function_call_output",
            response_id=response_id,
            data=FunctionCallOutputData(call_id=f"call{turn}", output=f"tool output {turn} " + "t" * 800),
        ),
        NewConversationItem(
            type="message",
            response_id=response_id,
            data=MessageData(
                role="assistant",
                content=[{"type": "output_text", "text": answer_text}],
                agent="m",
            ),
        ),
    ]


class _Seed(NamedTuple):
    """A pre-populated store and the persisted seed items, in order."""

    store: InMemoryConversationStore
    seeded: list[ConversationItem]


def _seed_store(turns: int = 6, *, big_before: int = 4) -> _Seed:
    store = InMemoryConversationStore()
    store.create_conversation(id="s1", agent_id="a")
    seeded: list[ConversationItem] = []
    for t in range(turns):
        seeded += store.append("s1", _seed_turn_items(t, f"resp{t}", big=t < big_before))
    return _Seed(store=store, seeded=seeded)


def _cleared_history_tokens(items: list[ConversationItem]) -> int:
    messages = _to_langchain_messages(_conv_items_to_chat_msgs(items))
    return count_tokens_approximately(
        [SystemMessage(content=INSTRUCTIONS), *clear_old_tool_results(messages)]
    )


def test_stage2_summarizes_old_history_and_next_turn_reuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, seeded = _seed_store()
    all_items = store.list_items("s1", limit=10_000).data
    before = [(it.id, it.type, it.data.model_dump_json()) for it in all_items]
    # Clearing alone cannot fit this history, so stage 2 must summarize it.
    budget = _cleared_history_tokens(all_items) - 50
    assert count_tokens_approximately(
        [SystemMessage(content=INSTRUCTIONS), *_to_langchain_messages(_conv_items_to_chat_msgs(all_items))]
    ) > budget

    summary_text = "compact summary of turns 0-3"
    summarizer = GenericFakeChatModel(messages=iter([AIMessage(content=summary_text)]))
    monkeypatch.setattr(
        "apx_agent._chat_agent._build_chat_databricks",
        lambda endpoint, **kwargs: summarizer,
    )
    recorded: list[list[Any]] = []
    fake_graph = MagicMock(name="graph")

    def _invoke(state: dict[str, Any]) -> dict[str, Any]:
        recorded.append(list(state["messages"]))
        return {"messages": [*state["messages"], AIMessage(content="done")]}

    fake_graph.invoke.side_effect = _invoke
    wrapped = chat_agent_for(
        LlmAgent(tools=[lookup], instructions=INSTRUCTIONS, context_window_tokens=budget),
        model="fake-endpoint",
        conversation_store=store,
    )

    with patch("apx_agent._chat_agent.compile_to_langgraph", return_value=fake_graph), patch(
        "apx_agent._defaults._make_workspace_client", return_value=MagicMock()
    ):
        wrapped.predict(
            messages=[ChatAgentMessage(role="user", content="now", id="u1")],
            custom_inputs={"session_id": "s1"},
        )

    # One compaction item was persisted, covering turns 0-3 (recent two stay).
    compactions = [
        it for it in store.list_items("s1", limit=10_000).data if it.type == "compaction"
    ]
    assert len(compactions) == 1
    data = compactions[0].data
    assert isinstance(data, CompactionData)
    assert data.summary == summary_text
    assert data.model == "fake-endpoint"
    assert data.token_count > 0
    assert data.last_item_id == seeded[4 * 4 - 1].id, "coverage ends at turn 3's last item"

    # The model saw the summary, the recent turns verbatim, and the live turn.
    (messages,) = recorded
    assert isinstance(messages[0], SystemMessage)
    assert SUMMARY_PREFIX in _msg_text(messages[0])
    assert summary_text in _msg_text(messages[0])
    transcript = "\n".join(_msg_text(m) for m in messages)
    assert "user turn 0" not in transcript
    assert "user turn 4" in transcript
    assert "user turn 5" in transcript
    assert isinstance(messages[-1], HumanMessage)
    assert _msg_text(messages[-1]) == "now"

    # Turn 2: the stored summary is reused — no second summarization.
    recorded.clear()
    with patch("apx_agent._chat_agent.compile_to_langgraph", return_value=fake_graph), patch(
        "apx_agent._defaults._make_workspace_client", return_value=MagicMock()
    ):
        wrapped.predict(
            messages=[ChatAgentMessage(role="user", content="again", id="u2")],
            custom_inputs={"session_id": "s1"},
        )
    compactions = [
        it for it in store.list_items("s1", limit=10_000).data if it.type == "compaction"
    ]
    assert len(compactions) == 1, "the replay fits with the summary — no new compaction"
    (messages2,) = recorded
    assert isinstance(messages2[0], SystemMessage)
    assert summary_text in _msg_text(messages2[0])
    transcript2 = "\n".join(_msg_text(m) for m in messages2)
    assert "user turn 0" not in transcript2
    assert "now" in transcript2, "turn 1 replays after the summary"

    # Stored items were never rewritten or deleted.
    after = store.list_items("s1", limit=10_000).data
    assert [(it.id, it.type, it.data.model_dump_json()) for it in after[: len(before)]] == before


# ---------------------------------------------------------------------------
# Responses-agent wiring
# ---------------------------------------------------------------------------


def test_responses_maybe_compact_conv_items_creates_and_collapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, seeded = _seed_store()
    items = store.list_items("s1", limit=10_000).data
    cleared_estimate = count_tokens_approximately(
        [
            SystemMessage(content=INSTRUCTIONS),
            *clear_old_tool_results(_conv_items_to_lc_messages(items)),
        ]
    )
    agent = SimpleNamespace(
        _context_window_tokens=cleared_estimate - 50,
        _instructions=INSTRUCTIONS,
    )
    summarizer = GenericFakeChatModel(messages=iter([AIMessage(content="sum of old")]))
    monkeypatch.setattr(
        "apx_agent._responses_agent._build_chat_databricks",
        lambda endpoint, **kwargs: summarizer,
    )

    out = _maybe_compact_conv_items(
        agent, store, "s1", items, "fake-endpoint", replay_active=True
    )

    assert out[0].type == "compaction"
    data = out[0].data
    assert isinstance(data, CompactionData)
    assert data.last_item_id == seeded[4 * 4 - 1].id
    assert [it.id for it in out[1:]] == [it.id for it in items[4 * 4 :]]
    compactions = [
        it for it in store.list_items("s1", limit=10_000).data if it.type == "compaction"
    ]
    assert len(compactions) == 1
    assert compactions[0].data.model == "fake-endpoint"


def test_responses_maybe_compact_conv_items_skips_without_replay_or_budget() -> None:
    store, _seeded = _seed_store()
    items = store.list_items("s1", limit=10_000).data
    tight = SimpleNamespace(_context_window_tokens=10, _instructions=INSTRUCTIONS)

    # Checkpointer mode: history is not replayed, so nothing is created.
    out = _maybe_compact_conv_items(tight, store, "s1", items, "m", replay_active=False)
    assert [it.id for it in out] == [it.id for it in items]
    # Fits comfortably: nothing to do.
    roomy = SimpleNamespace(_context_window_tokens=10**9, _instructions=INSTRUCTIONS)
    out = _maybe_compact_conv_items(roomy, store, "s1", items, "m", replay_active=True)
    assert [it.id for it in out] == [it.id for it in items]
    compactions = [
        it for it in store.list_items("s1", limit=10_000).data if it.type == "compaction"
    ]
    assert compactions == []


# ---------------------------------------------------------------------------
# Replay helpers
# ---------------------------------------------------------------------------


def _user_item(item_id: str, text: str) -> ConversationItem:
    return ConversationItem(
        id=item_id,
        type="message",
        status="completed",
        response_id="r",
        created_at=1,
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )


def _compaction_item(item_id: str, last_item_id: str, summary: str) -> ConversationItem:
    return ConversationItem(
        id=item_id,
        type="compaction",
        status="completed",
        response_id="r",
        created_at=1,
        data=CompactionData(
            summary=summary, last_item_id=last_item_id, model="m", token_count=1
        ),
    )


def test_collapse_compaction_replaces_covered_prefix() -> None:
    u1, u2, u3 = _user_item("i1", "first"), _user_item("i2", "second"), _user_item("i3", "third")
    comp = _compaction_item("ic", "i2", "sum")
    out = collapse_compaction([u1, u2, u3, comp])
    assert [it.id for it in out] == ["ic", "i3"]


def test_collapse_compaction_anchor_outside_window_keeps_everything() -> None:
    u1, u2 = _user_item("i1", "first"), _user_item("i2", "second")
    comp = _compaction_item("ic", "scrolled-out", "sum")
    out = collapse_compaction([u1, u2, comp])
    assert [it.id for it in out] == ["ic", "i1", "i2"]


def test_collapse_compaction_uses_the_latest_summary() -> None:
    u1, u2, u3 = _user_item("i1", "first"), _user_item("i2", "second"), _user_item("i3", "third")
    old = _compaction_item("ic1", "i1", "old summary")
    latest = _compaction_item("ic2", "i2", "new summary")
    out = collapse_compaction([u1, old, u2, u3, latest])
    assert [it.id for it in out] == ["ic2", "i3"]


def test_converters_emit_summary_system_message_for_compaction() -> None:
    comp = _compaction_item("ic", "i0", "the summary text")
    (lc_msg,) = _conv_items_to_lc_messages([comp])
    assert isinstance(lc_msg, SystemMessage)
    assert SUMMARY_PREFIX in _msg_text(lc_msg)
    assert "the summary text" in _msg_text(lc_msg)

    (chat_msg,) = _conv_items_to_chat_msgs([comp])
    assert chat_msg.role == "system"
    assert SUMMARY_PREFIX in str(chat_msg.content)
    assert "the summary text" in str(chat_msg.content)


def test_coverage_split_respects_turn_boundaries() -> None:
    items: list[ConversationItem] = []
    store = InMemoryConversationStore()
    store.create_conversation(id="s", agent_id="a")
    for t in range(4):
        items += store.append("s", _seed_turn_items(t, f"r{t}", big=False))

    split = coverage_split(items)
    assert split == 2 * 4, "the last RECENT_TURNS turns stay unsummarized"
    boundary = items[split]
    assert boundary.type == "message"
    assert isinstance(boundary.data, MessageData)
    assert boundary.data.role == "user"
    # Nothing coverable when only the recent window exists.
    assert coverage_split(items[: RECENT_TURNS * 4]) == 0
