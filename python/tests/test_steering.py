"""Steering: new input delivered to a conversation while its turn runs (#1404).

The compiled graph drains the conversation's steering inbox at ``before_model``
— the head of every agent loop iteration, always after a tool batch has fully
returned. These tests drive real ``create_agent`` graphs with fake models (and
the served ``ChatAgent`` path with an in-memory store); no model is ever called.
"""

from __future__ import annotations

import threading
from typing import Any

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
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from mlflow.types.agent import ChatAgentMessage  # noqa: E402

from apx_agent import (  # noqa: E402
    InMemoryConversationStore,
    LlmAgent,
    chat_agent_for,
)
from apx_agent import _compile, _steering  # noqa: E402
from apx_agent._audit import hash_for_audit  # noqa: E402
from apx_agent._conversation import ConversationNotFoundError  # noqa: E402
from apx_agent._steering import (  # noqa: E402
    SteeringForbiddenError,
    SteeringRegistry,
    steer,
)

INSTRUCTIONS = "You are a terse assistant."
CONV_ID = "s1"
STEER_TEXT = "steer: stop digging"
SENT: list[list[Any]] = []

_TOOL_STARTED = threading.Event()
_TOOL_RELEASE = threading.Event()


def lookup(q: str) -> str:
    """Look something up."""
    _TOOL_STARTED.set()
    _TOOL_RELEASE.wait(timeout=10)
    return f"result for {q}"


def submit_lookup(q: str) -> str:
    """Submit two steering messages mid-turn, then answer."""
    steer(CONV_ID, "steer: first", principal=None)
    steer(CONV_ID, "steer: second", principal=None)
    return f"result for {q}"


class _ScriptedFake(GenericFakeChatModel):
    """Scripted model that records every prompt handed to it."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: list[Any], *args: Any, **kwargs: Any) -> Any:
        SENT.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


class _SteerAwareFake(GenericFakeChatModel):
    """Calls the tool once, then answers — differently when steering arrived."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: list[Any], *args: Any, **kwargs: Any) -> Any:
        SENT.append(list(messages))
        if any(isinstance(m, ToolMessage) for m in messages):
            steered = any(
                isinstance(m, HumanMessage) and str(m.content).startswith("steer:")
                for m in messages
            )
            answer = "answer: steered" if steered else "answer: plain"
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=answer))])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content="",
            tool_calls=[{"name": "lookup", "args": {"q": "x"}, "id": "call-1"}],
        ))])


def _install(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    SENT.clear()
    monkeypatch.setattr(
        _compile,
        "_build_chat_databricks",
        lambda endpoint, *, temperature=None, max_tokens=None: model,
    )


@pytest.fixture(autouse=True)
def _events() -> Any:
    _TOOL_STARTED.clear()
    _TOOL_RELEASE.clear()
    yield
    _TOOL_RELEASE.set()  # never leave a worker thread blocked


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> SteeringRegistry:
    """Isolate the process-wide steering registry per test."""
    reg = SteeringRegistry()
    monkeypatch.setattr(_steering, "DEFAULT_REGISTRY", reg)
    return reg


def _wrapped(store: InMemoryConversationStore, tools: list[Any]) -> Any:
    return chat_agent_for(
        LlmAgent(tools=tools, instructions=INSTRUCTIONS),
        model="fake-endpoint",
        conversation_store=store,
    )


def _predict(wrapped: Any, text: str, session_id: str = CONV_ID) -> Any:
    from unittest.mock import MagicMock, patch

    with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
        return wrapped.predict(
            messages=[ChatAgentMessage(role="user", content=text, id="u-in")],
            custom_inputs={"session_id": session_id},
        )


def _assert_tool_pairs_intact(prompt: list[Any]) -> None:
    """No tool call is ever split from its result by an injected message."""
    for i, m in enumerate(prompt):
        if isinstance(m, AIMessage) and m.tool_calls:
            following = prompt[i + 1 : i + 1 + len(m.tool_calls)]
            assert [t.tool_call_id for t in following] == [c["id"] for c in m.tool_calls], (
                "a steering message split a tool call from its result"
            )


def _user_items(store: InMemoryConversationStore, conv_id: str) -> list[Any]:
    items = store.list_items(conv_id, limit=10_000, order="asc").data
    return [it for it in items if it.type == "message"]


def _texts(store: InMemoryConversationStore, conv_id: str) -> list[str]:
    return [it.data.content[0]["text"] for it in _user_items(store, conv_id)]


def test_mid_turn_steering_changes_next_model_call(
    monkeypatch: pytest.MonkeyPatch, registry: SteeringRegistry
) -> None:
    """Sent while the turn runs, drained at the next boundary, changes the answer."""
    _install(monkeypatch, _SteerAwareFake(messages=iter([])))
    store = InMemoryConversationStore()
    wrapped = _wrapped(store, [lookup])

    holder: dict[str, Any] = {}

    def _run() -> None:
        try:
            holder["response"] = _predict(wrapped, "dig a hole")
        except Exception as exc:  # surfaced by the assertion below
            holder["error"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    assert _TOOL_STARTED.wait(timeout=10), "turn never reached the tool call"
    receipt = steer(CONV_ID, STEER_TEXT, principal=None)
    assert receipt.status == "pending"
    _TOOL_RELEASE.set()
    worker.join(timeout=30)
    assert not worker.is_alive(), "predict never finished"
    assert "error" not in holder, f"predict failed: {holder.get('error')}"

    # Criterion 1: the next model call saw the steering message as a user
    # message, and the model's subsequent behavior changed.
    assert len(SENT) == 2
    final_prompt = SENT[1]
    assert isinstance(final_prompt[-1], HumanMessage)
    assert final_prompt[-1].content == STEER_TEXT
    assert holder["response"].messages[-1].content == "answer: steered"

    # Criterion 3: injected after the tool result, never inside the pair.
    assert isinstance(final_prompt[-2], ToolMessage)
    for prompt in SENT:
        _assert_tool_pairs_intact(prompt)


def test_applied_steering_persisted_in_application_order(
    monkeypatch: pytest.MonkeyPatch, registry: SteeringRegistry
) -> None:
    """Two mid-turn messages land in history in the order they were submitted."""
    _install(monkeypatch, _ScriptedFake(messages=iter([
        AIMessage(
            content="",
            tool_calls=[{"name": "submit_lookup", "args": {"q": "x"}, "id": "call-1"}],
        ),
        AIMessage(content="final"),
    ])))
    store = InMemoryConversationStore()
    wrapped = _wrapped(store, [submit_lookup])

    _predict(wrapped, "start")

    types = [it.type for it in store.list_items(CONV_ID, limit=10_000, order="asc").data]
    assert types == ["message", "function_call", "function_call_output", "message", "message", "message"]
    assert _texts(store, CONV_ID) == ["start", "steer: first", "steer: second", "final"]
    roles = [it.data.role for it in _user_items(store, CONV_ID)]
    assert roles == ["user", "user", "user", "assistant"]


def test_steering_never_splits_a_tool_batch(
    monkeypatch: pytest.MonkeyPatch, registry: SteeringRegistry
) -> None:
    """A batch of two tool calls completes before the steering message lands."""
    _install(monkeypatch, _ScriptedFake(messages=iter([
        AIMessage(
            content="",
            tool_calls=[
                {"name": "lookup", "args": {"q": "a"}, "id": "call-1"},
                {"name": "lookup", "args": {"q": "b"}, "id": "call-2"},
            ],
        ),
        AIMessage(content="final"),
    ])))
    store = InMemoryConversationStore()
    wrapped = _wrapped(store, [lookup])

    holder: dict[str, Any] = {}

    def _run() -> None:
        try:
            holder["response"] = _predict(wrapped, "two lookups")
        except Exception as exc:
            holder["error"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    assert _TOOL_STARTED.wait(timeout=10)
    steer(CONV_ID, STEER_TEXT, principal=None)
    _TOOL_RELEASE.set()
    worker.join(timeout=30)
    assert "error" not in holder, f"predict failed: {holder.get('error')}"

    assert len(SENT) == 2
    tail = SENT[1][-3:]
    assert [type(m) for m in tail] == [ToolMessage, ToolMessage, HumanMessage]
    assert tail[-1].content == STEER_TEXT
    for prompt in SENT:
        _assert_tool_pairs_intact(prompt)


def test_only_the_conversation_owner_can_steer() -> None:
    reg = SteeringRegistry()
    reg.begin_turn("c1", "alice")
    with pytest.raises(SteeringForbiddenError):
        reg.submit("c1", "redirect", "bob")
    assert reg.submit("c1", "redirect", "alice").status == "pending"
    reg.end_turn("c1")

    # Unknown conversation: fail closed, not silently accepted.
    with pytest.raises(ConversationNotFoundError):
        reg.submit("never-seen", "hi", "alice")

    # Principal-namespaced id (#491): the owner can queue input even before any
    # turn has run in this process; another principal cannot.
    ns_id = f"{hash_for_audit('alice')}:sess-9"
    assert reg.submit(ns_id, "queued after restart", "alice").status == "queued"
    with pytest.raises(ConversationNotFoundError):
        reg.submit(f"{hash_for_audit('bob')}:sess-9", "hi", "alice")


def test_steering_after_turn_end_is_queued_for_next_turn(
    monkeypatch: pytest.MonkeyPatch, registry: SteeringRegistry
) -> None:
    """Late input is reported queued and delivered to the next turn — not dropped."""
    _install(monkeypatch, _ScriptedFake(messages=iter([
        AIMessage(content="one"),
        AIMessage(content="two"),
    ])))
    store = InMemoryConversationStore()
    wrapped = _wrapped(store, [lookup])

    _predict(wrapped, "first")
    receipt = steer(CONV_ID, STEER_TEXT, principal=None)
    assert receipt.status == "queued"

    _predict(wrapped, "second")

    # The next turn's first model call already carries the queued message.
    assert len(SENT) == 2
    assert isinstance(SENT[1][-1], HumanMessage)
    assert SENT[1][-1].content == STEER_TEXT
    assert STEER_TEXT in _texts(store, CONV_ID)


def test_predict_stream_drains_and_persists_steering(
    monkeypatch: pytest.MonkeyPatch, registry: SteeringRegistry
) -> None:
    """The streaming path drains at the same boundary and persists in order."""
    _install(monkeypatch, _ScriptedFake(messages=iter([
        AIMessage(
            content="",
            tool_calls=[{"name": "submit_lookup", "args": {"q": "x"}, "id": "call-1"}],
        ),
        AIMessage(content="final"),
    ])))
    store = InMemoryConversationStore()
    wrapped = _wrapped(store, [submit_lookup])

    from unittest.mock import MagicMock, patch

    with patch("apx_agent._defaults._make_workspace_client", return_value=MagicMock()):
        chunks = list(wrapped.predict_stream(
            messages=[ChatAgentMessage(role="user", content="start", id="u-in")],
            custom_inputs={"session_id": CONV_ID},
        ))

    assert any(
        c.delta.role == "user"
        and c.delta.content is not None
        and "steer: first" in c.delta.content
        for c in chunks
    ), "the steering message must surface in the stream as it is applied"
    assert _texts(store, CONV_ID) == ["start", "steer: first", "steer: second", "final"]
