"""Behavioral tests for HandoffAgent's ``transfer_ends_turn`` option (#1449).

The compiled ``transfer_to_<name>`` tools are synthetic sentinels. With
``transfer_ends_turn=True`` (the default) they are built with
``return_direct``, so a member's tool loop ends as soon as it calls a
transfer — no further model or tool calls — and the outer graph routes
control to the named member. With ``False`` the transfer is an ordinary tool
call: the member keeps looping, and a later self-tool call hides the transfer
from ``_route``, so the turn ends without handing off.

Both tests drive the same scripted analyst: transfer to the writer, then
(under the legacy behavior) call its own ``lookup`` tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")

from langchain_core.language_models.fake_chat_models import (  # noqa: E402
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402

from apx_agent import Agent, HandoffAgent, compile_to_langgraph  # noqa: E402
from apx_agent import _compile  # noqa: E402


class _ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


def _scripted(messages: list[AIMessage], consumed: list[AIMessage]) -> _ScriptedModel:
    """A chat model popping one scripted AIMessage per model call, recording pops."""
    def _gen() -> Any:
        for message in messages:
            consumed.append(message)
            yield message

    return _ScriptedModel(messages=_gen())


def _tool_call(name: str, args: dict[str, str], call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _last_text(result: dict[str, Any]) -> str:
    return next(
        message.content
        for message in reversed(result["messages"])
        if isinstance(message, AIMessage)
    )


@dataclass
class _HandoffRig:
    """A compiled two-member HandoffAgent plus its side-effect logs."""

    graph: Any
    analyst_consumed: list[AIMessage]
    writer_consumed: list[AIMessage]
    lookup_calls: list[str]
    write_calls: list[str]


def _compile_handoff(monkeypatch: pytest.MonkeyPatch, **handoff_kwargs: Any) -> _HandoffRig:
    """Compile a two-member HandoffAgent driven by scripted fake models.

    The analyst is scripted to transfer to the writer and then — under the
    legacy behavior — call its own ``lookup`` tool, hiding the transfer from
    routing. The writer drafts with its own ``write_doc`` tool and answers.
    """
    rig = _HandoffRig(graph=None, analyst_consumed=[], writer_consumed=[], lookup_calls=[], write_calls=[])

    def lookup(topic: str) -> str:
        """Look up a fact by topic."""
        rig.lookup_calls.append(topic)
        return f"fact about {topic}"

    def write_doc(text: str) -> str:
        """Write a document section."""
        rig.write_calls.append(text)
        return "written"

    analyst_model = _scripted(
        [
            _tool_call("transfer_to_writer", {}, "t1"),
            _tool_call("lookup", {"topic": "x"}, "t2"),
            AIMessage(content="analyst final"),
        ],
        rig.analyst_consumed,
    )
    writer_model = _scripted(
        [
            _tool_call("write_doc", {"text": "draft"}, "w1"),
            AIMessage(content="draft ready"),
        ],
        rig.writer_consumed,
    )
    models = {"analyst-model": analyst_model, "writer-model": writer_model}
    monkeypatch.setattr(
        _compile,
        "_build_chat_databricks",
        lambda endpoint, *, temperature=None, max_tokens=None: models[endpoint],
    )
    analyst = Agent(name="analyst", tools=[lookup])
    writer = Agent(name="writer", tools=[write_doc])
    # _compile_llm_agent reads the per-agent model from _overrides (normally
    # written by resolve_settings at app build); set it directly so each
    # member gets its own scripted model.
    analyst._overrides = {"model": "analyst-model"}
    writer._overrides = {"model": "writer-model"}
    ws = MagicMock(name="fake_user_obo_ws")
    ws.config.host = "https://fake.cloud.databricks.com"
    rig.graph = compile_to_langgraph(
        HandoffAgent(agents=[analyst, writer], **handoff_kwargs), ws=ws, model="unused"
    )
    return rig


def test_transfer_ends_turn_stops_the_member_and_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default on: the transfer call is the member's last act (#1449)."""
    rig = _compile_handoff(monkeypatch)

    result = rig.graph.invoke({"messages": [HumanMessage(content="write a report")]})

    # The analyst stopped right after the transfer: its scripted follow-up
    # model call (which would have called its own tool) never happened.
    assert len(rig.analyst_consumed) == 1
    assert rig.lookup_calls == []
    # Control reached the named member, which did its own work and answered.
    assert rig.write_calls == ["draft"]
    assert _last_text(result) == "draft ready"


def test_transfer_ends_turn_off_keeps_legacy_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off: the transfer is an ordinary tool call and the member keeps looping."""
    rig = _compile_handoff(monkeypatch, transfer_ends_turn=False)

    result = rig.graph.invoke({"messages": [HumanMessage(content="write a report")]})

    # Legacy: the member loops on after transferring, calls its own tool, and
    # that later call hides the transfer from _route — the writer never runs.
    assert len(rig.analyst_consumed) == 3
    assert rig.lookup_calls == ["x"]
    assert rig.writer_consumed == []
    assert rig.write_calls == []
    assert _last_text(result) == "analyst final"
