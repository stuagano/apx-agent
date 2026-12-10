"""The durable host turns on LangChain autolog at startup, like the other runtimes (#1185).

Without it a deployed durable agent records one ``graph.invoke`` span per turn
and no LLM or tool spans.

It also continues an inbound trace context (#1380): a request carrying W3C
trace headers produces a ``graph.invoke`` span parented to the caller's trace,
and a request without them starts a new root trace, as before.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import mlflow
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from mlflow.utils.autologging_utils import autologging_is_disabled

from tests.test_runtime_targets import execution  # noqa: F401


@pytest.fixture(autouse=True)
def _reset_autolog() -> Iterator[None]:
    mlflow.langchain.autolog(disable=True)
    yield
    mlflow.langchain.autolog(disable=True)


def _start(execution: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # noqa: F811
    from apx_agent._durable_agent import compile_to_durable_agent_server

    (tmp_path / "pyproject.toml").write_text('[tool.apx.deploy]\nname = "proof"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    monkeypatch.setenv("MLFLOW_TRACKING_URI", f"file://{tmp_path}/mlruns")
    app = compile_to_durable_agent_server(execution.agent, model="test", service_ws=execution.ws,
                                          checkpointer=InMemorySaver())
    assert autologging_is_disabled("langchain")  # compiling alone changes nothing
    with TestClient(app):
        pass


@pytest.mark.unit
def test_durable_start_enables_langchain_autolog(execution: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                                                 tmp_path: Path) -> None:
    monkeypatch.delenv("APX_AGENT_MLFLOW_AUTOLOG", raising=False)
    _start(execution, monkeypatch, tmp_path)
    assert not autologging_is_disabled("langchain")


@pytest.mark.unit
def test_durable_start_honors_autolog_opt_out(execution: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                                              tmp_path: Path) -> None:
    monkeypatch.setenv("APX_AGENT_MLFLOW_AUTOLOG", "0")
    _start(execution, monkeypatch, tmp_path)
    assert autologging_is_disabled("langchain")


# ---------------------------------------------------------------------------
# Inbound trace continuation (#1380)
# ---------------------------------------------------------------------------

PAYLOAD = [{"role": "user", "content": "record"}]


@pytest.fixture
def recording_traces(tmp_path: Path) -> Iterator[None]:
    """A real recording destination so the turn's safe_span yields a LiveSpan."""
    old_uri = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(f"file://{tmp_path}")
    mlflow.set_experiment("apx-durable-trace-test")
    mlflow.tracing.enable()
    yield
    mlflow.set_tracking_uri(old_uri)


@pytest.fixture
def graph_span(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Capture the LiveSpan the turn opens under ``safe_span("graph.invoke")``."""
    import contextlib

    from apx_agent import _graph_turn

    captured: dict[str, Any] = {}
    real = _graph_turn.safe_span

    @contextlib.contextmanager
    def spy(*args: Any, **kwargs: Any) -> Iterator[Any]:
        with real(*args, **kwargs) as span:
            captured[args[0]] = span
            yield span

    monkeypatch.setattr(_graph_turn, "safe_span", spy)
    return captured


def _context(invocation_id: str = "inv-trace") -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(invocation_id=invocation_id, session_id="session-one",
                           request_auth=None, is_recovery=False)


@pytest.mark.unit
def test_native_turn_continues_inbound_trace(execution: Any, recording_traces: None,  # noqa: F811
                                             graph_span: dict[str, Any]) -> None:
    """Stashed trace headers parent the turn's graph.invoke span to the caller."""
    import asyncio

    from apx_agent import inject_tracing_headers
    from apx_agent._durable_agent import compile_durable_handlers, note_inbound_trace

    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws,
                                        checkpointer=InMemorySaver())
    with mlflow.start_span("caller") as caller:
        headers = inject_tracing_headers({})
    note_inbound_trace("inv-trace", headers)
    result = asyncio.run(handlers.invoke(PAYLOAD, _context()))
    assert result["status"] == "completed"
    assert execution.effects == ["proof"]
    span = graph_span["graph.invoke"]
    assert span.trace_id == caller.trace_id
    assert span.parent_id == caller.span_id


@pytest.mark.unit
def test_native_turn_without_headers_starts_new_root(execution: Any, recording_traces: None,  # noqa: F811
                                                     graph_span: dict[str, Any]) -> None:
    """No stashed headers: the turn is a new root trace, exactly as before."""
    import asyncio

    from apx_agent._durable_agent import compile_durable_handlers

    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws,
                                        checkpointer=InMemorySaver())
    result = asyncio.run(handlers.invoke(PAYLOAD, _context()))
    assert result["status"] == "completed"
    assert execution.effects == ["proof"]
    assert graph_span["graph.invoke"].parent_id is None


@pytest.mark.unit
def test_native_http_trace_headers_reach_the_turn(execution: Any, recording_traces: None,  # noqa: F811
                                                  graph_span: dict[str, Any],
                                                  monkeypatch: pytest.MonkeyPatch,
                                                  tmp_path: Path) -> None:
    """POST /api/invocations with a traceparent: the queued turn joins the caller's trace."""
    import uuid

    from apx_agent import inject_tracing_headers
    from apx_agent._durable_agent import compile_to_durable_agent_server
    from tests.test_runtime_targets import _write_native_pyproject

    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    app = compile_to_durable_agent_server(execution.agent, model="test", service_ws=execution.ws,
                                          checkpointer=InMemorySaver())
    with TestClient(app) as client:
        with mlflow.start_span("caller") as caller:
            headers = inject_tracing_headers({})
        body = {"id": str(uuid.uuid4()), "session_id": "trace-session",
                "input": {"messages": [{"role": "user", "content": "record"}]}}
        response = client.post("/api/invocations", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["output"]["status"] == "completed"
    assert execution.effects == ["proof"]
    span = graph_span["graph.invoke"]
    assert span.trace_id == caller.trace_id
    assert span.parent_id == caller.span_id


@pytest.mark.unit
def test_note_inbound_trace_keeps_only_trace_headers() -> None:
    """The stash never holds credentials, is single-use, and ignores headerless requests."""
    from apx_agent._durable_agent import _pop_inbound_trace, note_inbound_trace

    note_inbound_trace("inv-filter", {
        "Traceparent": "00-abc-def-01",
        "X-Forwarded-Access-Token": "credential-sentinel",
        "Authorization": "Bearer credential-sentinel",
    })
    assert _pop_inbound_trace("inv-filter") == {"Traceparent": "00-abc-def-01"}
    assert _pop_inbound_trace("inv-filter") is None
    note_inbound_trace("inv-none", {"Authorization": "Bearer credential-sentinel"})
    assert _pop_inbound_trace("inv-none") is None
