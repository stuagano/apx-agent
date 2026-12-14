"""Layered context compaction before a model call (#1403).

``context_window_tokens`` used to only slide a window that drops the oldest
turns outright. Compaction instead shrinks the prompt in stages, least to
most lossy, stopping as soon as the prompt fits the budget:

1. :func:`clear_old_tool_results` runs per model call (see
   ``_compile._context_window_middleware``): tool-result bodies and binary
   content blocks older than the recent window are replaced with a short
   marker. No message is removed, so tool-call/tool-result pairing is kept.
2. :func:`maybe_compact_history` runs when conversation history is loaded
   from a store (``_chat_agent`` / ``_responses_agent``): the latest stored
   compaction summary replaces the items it covers, and when clearing alone
   still leaves the replayed prompt over budget the older items are
   summarized with the agent's model and persisted as one ``compaction``
   item whose ``last_item_id`` marks the coverage boundary. Later turns
   reuse it instead of the covered items.
3. ``_trim_to_window`` in ``_compile.py`` drops the oldest whole turns only
   when the prompt still does not fit.

Compaction changes only what is sent to the model and may append a
``compaction`` item; it never rewrites or deletes stored items. System
instructions and the current turn are always kept.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from ._conversation import (
    CompactionData,
    ConversationItem,
    MessageData,
    NewConversationItem,
)

logger = logging.getLogger(__name__)

#: Stage-1 marker replacing a cleared tool-result body.
TOOL_RESULT_CLEARED = "[tool result cleared by context compaction]"
#: Stage-1 marker replacing a binary (image/file/audio) content block.
BINARY_CONTENT_CLEARED = "[binary content cleared by context compaction]"
#: Prefix on the summary message replay converters emit for a compaction item.
SUMMARY_PREFIX = "[Compacted summary of the earlier conversation]"
#: How many trailing user turns stay verbatim (stage 1) and unsummarized
#: (stage 2).
RECENT_TURNS = 2

_BINARY_BLOCK_TYPES = frozenset({
    "image",
    "image_url",
    "input_image",
    "file",
    "input_file",
    "audio",
    "input_audio",
    "video",
    "document",
    "pdf",
})

_SUMMARY_INSTRUCTIONS = (
    "Summarize this conversation transcript for an agent that will continue "
    "the conversation. Keep the user's goals, decisions made, facts learned, "
    "tool actions taken and their outcomes, and any pending tasks. Drop "
    "greetings, filler, and verbatim tool output. Reply with the summary "
    "only, at most 300 words."
)


def clear_old_tool_results(
    messages: list[Any],
    *,
    recent_turns: int = RECENT_TURNS,
) -> list[Any]:
    """Stage 1: blank old tool-result bodies and binary blocks with a marker.

    A turn starts at a HumanMessage. Messages in the last ``recent_turns``
    turns are returned verbatim; older ToolMessages get their content
    replaced by :data:`TOOL_RESULT_CLEARED`, and older messages get binary
    content blocks (images, files, audio) replaced by a text block holding
    :data:`BINARY_CONTENT_CLEARED`. Replacements are copies — the caller's
    messages (graph state) are never mutated — and no message is removed, so
    tool-call/tool-result pairing is preserved.

    :param messages: The model request's messages, oldest first.
    :param recent_turns: Trailing user turns to keep verbatim.
    :returns: A new message list; cleared entries are copies.
    """
    from langchain_core.messages import HumanMessage, ToolMessage

    starts = [i for i, m in enumerate(messages) if isinstance(m, HumanMessage)]
    cutoff = starts[-recent_turns] if len(starts) > recent_turns else 0
    out: list[Any] = []
    for i, message in enumerate(messages):
        if i < cutoff:
            if isinstance(message, ToolMessage):
                message = message.model_copy(update={"content": TOOL_RESULT_CLEARED})
            elif isinstance(message.content, list) and any(
                _is_binary_block(b) for b in message.content
            ):
                message = message.model_copy(
                    update={
                        "content": [_clear_binary_block(b) for b in message.content]
                    }
                )
        out.append(message)
    return out


def _is_binary_block(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") in _BINARY_BLOCK_TYPES


def _clear_binary_block(block: Any) -> Any:
    if _is_binary_block(block):
        return {"type": "text", "text": BINARY_CONTENT_CLEARED}
    return block


def collapse_compaction(items: list[ConversationItem]) -> list[ConversationItem]:
    """Replay view with the latest ``compaction`` item replacing its coverage.

    Covered items (everything through the latest compaction item's
    ``last_item_id``) drop out of the replay view, and the compaction item
    moves to where the coverage began so replay converters emit its summary
    before the uncovered tail. The store is never touched — this is only the
    view handed to history replay. Older compaction items sit inside the
    latest one's coverage and drop out with it. When the coverage anchor has
    scrolled out of the loaded window, everything loaded is newer than the
    summary, so the summary is kept and nothing is dropped.

    :param items: Ascending-ordered ConversationItems from the store.
    :returns: The replay view of ``items``.
    """
    latest = max(
        (
            i
            for i, it in enumerate(items)
            if it.type == "compaction" and isinstance(it.data, CompactionData)
        ),
        default=None,
    )
    if latest is None:
        return items
    compaction = items[latest]
    data = compaction.data
    assert isinstance(data, CompactionData)  # guaranteed by the filter above
    rest = [*items[:latest], *items[latest + 1 :]]
    anchor = next((i for i, it in enumerate(rest) if it.id == data.last_item_id), None)
    if anchor is None:
        return [compaction, *rest]
    return [compaction, *rest[anchor + 1 :]]


def coverage_split(
    items: list[ConversationItem],
    *,
    recent_turns: int = RECENT_TURNS,
) -> int:
    """Store index where summarizable coverage ends.

    Everything before the start of the last ``recent_turns`` user turns may
    be folded into a summary; the recent turns stay verbatim. Cutting at a
    user-message boundary keeps every tool call with its result.

    :param items: Ascending-ordered ConversationItems (replay view).
    :param recent_turns: Trailing user turns to keep unsummarized.
    :returns: The split index, or 0 when nothing is coverable.
    """
    starts = [
        i
        for i, it in enumerate(items)
        if it.type == "message"
        and isinstance(it.data, MessageData)
        and it.data.role == "user"
    ]
    if len(starts) <= recent_turns:
        return 0
    return starts[-recent_turns]


def summarize_messages(model: Any, messages: list[Any]) -> str:
    """Summarize ``messages`` with ``model`` (stage 2's model call).

    :param model: A LangChain chat model (the agent's own endpoint).
    :param messages: The older history being compacted.
    :returns: The summary text.
    """
    from langchain_core.messages import HumanMessage

    transcript = _render_transcript(messages)
    result = model.invoke(
        [HumanMessage(content=f"{_SUMMARY_INSTRUCTIONS}\n\n{transcript}")]
    )
    content = result.content
    return content if isinstance(content, str) else str(content)


def _render_transcript(messages: list[Any]) -> str:
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

    lines: list[str] = []
    for message in messages:
        if isinstance(message, HumanMessage):
            role = "user"
        elif isinstance(message, SystemMessage):
            role = "context"
        elif isinstance(message, ToolMessage):
            role = "tool result"
        else:
            role = "assistant"
        text = _content_text(message.content)
        if isinstance(message, AIMessage) and message.tool_calls:
            names = ", ".join(str(tc.get("name")) for tc in message.tool_calls)
            text = f"{text} [called tools: {names}]" if text else f"[called tools: {names}]"
        if text:
            lines.append(f"{role}: {text}")
    return "\n".join(lines)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b["text"]
            for b in content
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        )
    return str(content)


def maybe_compact_history(
    items: list[ConversationItem],
    *,
    budget: int | None,
    instructions: str | None,
    to_messages: Callable[[list[ConversationItem]], list[Any]],
    model_factory: Callable[[], Any],
    model_name: str,
    append: Callable[[NewConversationItem], ConversationItem],
) -> list[ConversationItem]:
    """Stage 2 at history load: reuse the latest summary, or create one.

    The latest ``compaction`` item's summary replaces the items it covers
    (see :func:`collapse_compaction`). When ``budget`` is set and the
    replayed prompt — system instructions plus the history with old tool
    results already cleared (stage 1) — still exceeds it, the older turns
    (all but :data:`RECENT_TURNS`) are summarized with the agent's model and
    persisted via ``append`` as one ``compaction`` item covering them, and
    the view collapses onto it.

    Stored items are never rewritten or deleted. A summarization or
    persistence failure degrades to the collapsed-but-unsummarized view: the
    per-call middleware still bounds what the model sees.

    :param items: Ascending-ordered ConversationItems from the store.
    :param budget: ``context_window_tokens``; ``None`` disables creation
        (reuse still applies).
    :param instructions: The agent's system instructions, counted in the
        budget estimate when present.
    :param to_messages: The caller's history-replay conversion
        (items → LangChain messages).
    :param model_factory: Builds the agent's chat model for summarization;
        called only when a summary is needed.
    :param model_name: Model endpoint recorded on the compaction item.
    :param append: Persists one new item and returns it with its
        store-assigned id.
    :returns: The replay view of ``items``.
    """
    items = collapse_compaction(items)
    if budget is None or not items:
        return items
    from langchain_core.messages import SystemMessage
    from langchain_core.messages.utils import count_tokens_approximately

    messages = to_messages(items)
    fixed: list[Any] = [SystemMessage(content=instructions)] if instructions else []
    if count_tokens_approximately([*fixed, *clear_old_tool_results(messages)]) <= budget:
        return items
    split = coverage_split(items)
    if split <= 0:
        return items
    covered = items[:split]
    try:
        summary = summarize_messages(model_factory(), to_messages(covered))
        persisted = append(
            NewConversationItem(
                type="compaction",
                response_id=covered[-1].response_id,
                data=CompactionData(
                    summary=summary,
                    last_item_id=covered[-1].id,
                    model=model_name,
                    token_count=max(1, len(summary) // 4),
                ),
            )
        )
    except Exception as exc:
        logger.warning(
            "history compaction failed; continuing with cleared-but-"
            "unsummarized replay (per-call trim still applies): %s",
            exc,
        )
        return items
    return collapse_compaction([*items, persisted])
