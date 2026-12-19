"""request-context example — the specialist tool reads the caller's context after a handoff.

No Databricks access needed. A scripted stand-in model drives the real
compile path (HandoffAgent → triage → transfer → orders → tool); everything
between — the handoff input scrub, the per-turn compile context, the
dependency injection — is the real ``apx_agent`` code.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _ScriptedModel(BaseChatModel):
    """Plays back scripted AIMessages so the demo runs without an endpoint."""

    scripted: list[Any]

    @property
    def _llm_type(self) -> str:
        return "request-context-demo"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None,
                  **kwargs: Any) -> ChatResult:
        msg = self.scripted.pop(0) if self.scripted else AIMessage(content="done")
        msg.usage_metadata = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_specialist_reads_the_request_context_after_the_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent as example
    from apx_agent import _compile, compile_to_langgraph

    monkeypatch.setattr(_compile, "_build_chat_databricks", lambda *a, **k: _ScriptedModel(scripted=[
        AIMessage(content="", tool_calls=[
            {"name": "transfer_to_orders", "args": {}, "id": "tc-1"},
        ]),
        AIMessage(content="triaged"),  # triage's loop ends; __check__ routes
        AIMessage(content="", tool_calls=[
            {"name": "list_orders", "args": {"query": "recent"}, "id": "t1"},
        ]),
        AIMessage(content="done"),
    ]))
    graph = compile_to_langgraph(
        example.agent, ws=None, service_ws=None, model="demo",
        request_context={"region": "emea", "display_limit": 1},
    )
    result = graph.invoke({"messages": [HumanMessage(content="show recent orders")]})
    tool_message = next(
        m for m in result["messages"] if m.type == "tool" and m.name == "list_orders"
    )
    # region=emea filtered ORD-102 (amers) out; display_limit=1 kept one row.
    assert "ORD-100" in tool_message.content
    assert "ORD-102" not in tool_message.content
    assert "ORD-101" not in tool_message.content


def test_a_turn_without_context_returns_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent as example
    from apx_agent import _compile, compile_to_langgraph

    monkeypatch.setattr(_compile, "_build_chat_databricks", lambda *a, **k: _ScriptedModel(scripted=[
        AIMessage(content="", tool_calls=[
            {"name": "transfer_to_orders", "args": {}, "id": "tc-1"},
        ]),
        AIMessage(content="triaged"),
        AIMessage(content="", tool_calls=[
            {"name": "list_orders", "args": {"query": "recent"}, "id": "t1"},
        ]),
        AIMessage(content="done"),
    ]))
    graph = compile_to_langgraph(example.agent, ws=None, service_ws=None, model="demo")
    result = graph.invoke({"messages": [HumanMessage(content="show recent orders")]})
    tool_message = next(
        m for m in result["messages"] if m.type == "tool" and m.name == "list_orders"
    )
    assert "ORD-100" in tool_message.content
    assert "ORD-102" in tool_message.content  # no region filter: all regions
