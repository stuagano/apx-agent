"""#1488: the durable SSE stream carries handoff transfers as typed events.

HTTP-level, against a real durable host: a streamed ``HandoffAgent`` turn
surfaces each transfer as one ``agent.handoff`` event (``from``, ``to``,
0-based ``index``, member ``path``) while the ``transfer_to_*`` call and its
``HANDOFF:`` sentinel stay out of the message deltas — clients that ignore the
new event type see exactly what they saw before. A ``SequentialAgent`` turn
proves the #1468/#1480 step markers ride the same stream as
``agent.step.started`` / ``agent.step.finished``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")

from fastapi.testclient import TestClient  # noqa: E402
from langchain_core.callbacks import CallbackManagerForLLMRun  # noqa: E402
from langchain_core.language_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, AIMessageChunk  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult  # noqa: E402

from apx_agent import HandoffAgent, LlmAgent, SequentialAgent, compile_agent  # noqa: E402
from apx_agent import _compile  # noqa: E402


class _ScriptedStream(BaseChatModel):
    """Pops one scripted AIMessage per model call; streams tool calls whole."""

    script: list
    label: str = "m"

    @property
    def _llm_type(self) -> str:
        return "durable-handoff-test"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: Any, stop: Any = None,
                  run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any) -> ChatResult:
        message = self.script.pop(0)
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _stream(self, messages: Any, stop: Any = None,
                run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any) -> Any:
        reply = self._generate(messages).generations[0].message
        if reply.tool_calls:
            yield ChatGenerationChunk(message=AIMessageChunk(
                content="", tool_calls=reply.tool_calls, usage_metadata=reply.usage_metadata))
        else:
            yield ChatGenerationChunk(message=AIMessageChunk(content=str(reply.content)))


@pytest.fixture
def native_env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    (tmp_path / "pyproject.toml").write_text("[tool.apx.deploy]\nname = \"routing\"\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    ws = MagicMock(name="ws")
    ws.config.host = "https://fake.cloud.databricks.com"
    return ws


def _install(monkeypatch: pytest.MonkeyPatch, models: dict[str, Any]) -> None:
    monkeypatch.setattr(
        _compile, "_build_chat_databricks",
        lambda endpoint, *, temperature=None, max_tokens=None: models[endpoint],
    )


def _stream_turn(ws: Any, agent: Any) -> list[dict[str, Any]]:
    app = compile_agent(agent, target="durable_agent_server", model="test", service_ws=ws)
    with TestClient(app) as client:
        response = client.post("/api/invocations", json={
            "id": str(uuid.uuid4()), "stream": True,
            "input": {"messages": [{"role": "user", "content": "help"}]},
        })
        assert response.status_code == 200, response.text
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def test_durable_stream_carries_handoff_and_hides_control_flow(
    native_env: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, {
        "triage": _ScriptedStream(label="triage", script=[
            AIMessage(content="", tool_calls=[
                {"name": "transfer_to_specialist", "args": {}, "id": "t1"}]),
        ]),
        "specialist": _ScriptedStream(label="specialist", script=[
            AIMessage(content="specialist answer"),
        ]),
    })
    triage = LlmAgent(name="triage", model="triage", instructions="route")
    specialist = LlmAgent(name="specialist", model="specialist", instructions="answer")
    agent = HandoffAgent(agents=[triage, specialist], start="triage")

    events = _stream_turn(native_env, agent)

    handoffs = [e for e in events if e.get("type") == "agent.handoff"]
    assert handoffs == [{
        "type": "agent.handoff", "from": "triage", "to": "specialist",
        "index": 0, "path": ["triage", "specialist"],
    }]
    deltas = [e for e in events if e.get("type") == "agent.message.delta"]
    assert any(e["message"].get("content") == "specialist answer" for e in deltas)
    # Default-hidden holds on the wire: no transfer call, sentinel or tool
    # result reaches the stream as text.
    blob = json.dumps(events)
    assert "transfer_to_" not in blob and "HANDOFF:" not in blob
    # The event lands between the members: before the answer it routed to.
    assert events.index(handoffs[0]) < next(
        i for i, e in enumerate(events)
        if e.get("type") == "agent.message.delta" and e["message"].get("content") == "specialist answer"
    )


def test_durable_stream_carries_the_step_markers(
    native_env: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The #1468/#1480 step markers surface on the same SSE stream."""
    _install(monkeypatch, {
        "first": _ScriptedStream(label="first", script=[AIMessage(content="first done")]),
        "second": _ScriptedStream(label="second", script=[AIMessage(content="second done")]),
    })
    one = LlmAgent(name="one", model="first", instructions="step one")
    two = LlmAgent(name="two", model="second", instructions="step two")
    agent = SequentialAgent(agents=[one, two])

    events = _stream_turn(native_env, agent)

    started = [e for e in events if e.get("type") == "agent.step.started"]
    assert [(e["step"], e["index"], e["path"]) for e in started] == [
        ("one", 0, ["sequence", "one"]), ("two", 1, ["sequence", "two"]),
    ]
    finished = [e for e in events if e.get("type") == "agent.step.finished"]
    assert [e["step"] for e in finished] == ["one", "two"]
    assert all(e["status"] == "completed" and "duration_s" in e for e in finished)
    # Each start precedes its step's text; each completion follows it.
    for index, (step, answer) in enumerate([("one", "first done"), ("two", "second done")]):
        answer_at = next(i for i, e in enumerate(events) if e.get("type") == "agent.message.delta"
                         and e["message"].get("content") == answer)
        assert events.index(started[index]) < answer_at < events.index(finished[index])
