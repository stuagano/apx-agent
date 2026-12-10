"""The durable host turns on LangChain autolog at startup, like the other runtimes (#1185).

Without it a deployed durable agent records one ``graph.invoke`` span per turn
and no LLM or tool spans.

It also records an inbound W3C trace context on the turn's own root trace
(#1380, #1384), but only when the inbound ``traceparent`` is sampled (#1386):
the hosting proxy injects an unsampled header on requests that arrive with
none, so an unsampled or malformed header is treated like no header and
nothing is stamped. The native host never parents a turn to a remote trace.
Databricks' full-trace export drops any span with a remote parent, so a
continued turn exports nothing; and behind the hosting proxy the caller's span
id is rewritten, so correlation is by trace id plus the recorded attributes.
Every turn exports a local root trace — sampled header, unsampled header, or
no header alike.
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
# Inbound trace correlation (#1380, #1384)
# ---------------------------------------------------------------------------

PAYLOAD = [{"role": "user", "content": "record"}]
EXPERIMENT = "apx-durable-trace-test"


@pytest.fixture
def trace_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A real export destination shaped like Databricks' full-trace export.

    FileStore implements no span-level ingestion (``log_spans`` is
    unimplemented), so — as on Databricks — only complete, locally-rooted
    traces are exported: MLflow's exporter skips any span with a remote parent
    (``_export_traces`` in mlflow/tracing/export/mlflow_v3.py). Export is
    forced synchronous so the read-back needs no flush, and the provider is
    reset so this test's store is the destination.
    """
    monkeypatch.setenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")
    old_uri = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(f"file://{tmp_path}")
    mlflow.set_experiment(EXPERIMENT)
    mlflow.tracing.reset()
    yield
    mlflow.tracing.reset()
    mlflow.set_tracking_uri(old_uri)


def _traceparent(*, sampled: bool) -> str:
    """A synthetic W3C traceparent, as the hosting proxy would forward it."""
    import uuid

    return f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-{'01' if sampled else '00'}"


def _exported_traces() -> list[Any]:
    from apx_agent._mlflow_tracing import search_traces_for_experiment

    return search_traces_for_experiment(EXPERIMENT, return_type="list")


def _context(invocation_id: str = "inv-trace") -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(invocation_id=invocation_id, session_id="session-one",
                           request_auth=None, is_recovery=False)


def _one_turn_trace() -> Any:
    traces = _exported_traces()
    assert len(traces) == 1, f"expected exactly one exported trace, got {len(traces)}"
    return traces[0]


def _root_span(trace: Any) -> Any:
    roots = [span for span in trace.data.spans if span.parent_id is None]
    assert [span.name for span in roots] == ["graph.invoke"]
    return roots[0]


@pytest.mark.unit
def test_native_turn_exports_root_trace_with_inbound_correlation(execution: Any, trace_store: None,  # noqa: F811
                                                                 ) -> None:
    """Sampled traceparent: the turn exports its OWN root trace, stamped with
    the inbound trace id and the raw header (which carries the parent span id).
    """
    import asyncio

    from apx_agent._audit import traceparent_trace_id
    from apx_agent._durable_agent import compile_durable_handlers, note_inbound_trace

    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws,
                                        checkpointer=InMemorySaver())
    headers = {"traceparent": _traceparent(sampled=True)}
    note_inbound_trace("inv-trace", headers)
    result = asyncio.run(handlers.invoke(PAYLOAD, _context()))
    assert result["status"] == "completed"
    assert execution.effects == ["proof"]

    trace = _one_turn_trace()
    root = _root_span(trace)
    inbound_id = traceparent_trace_id(headers["traceparent"])
    assert inbound_id is not None
    # Correlation is by trace id plus the recorded stamps — never by sharing
    # the caller's trace id, which full-trace export cannot keep.
    assert trace.info.tags["apx.outbound.trace_id"] == inbound_id
    assert trace.info.trace_id.removeprefix("tr-") != inbound_id
    assert root.attributes["apx.outbound.trace_id"] == inbound_id
    assert root.attributes["apx.traceparent"] == headers["traceparent"]


@pytest.mark.unit
def test_native_turn_with_unsampled_header_exports_root_trace(execution: Any, trace_store: None,  # noqa: F811
                                                              ) -> None:
    """An unsampled traceparent is treated like no header (#1386): the hosting
    proxy injects one on requests that arrive with none, so stamping it would
    join the turn to a trace id the proxy made up. The turn still exports a
    root trace, with no inbound correlation stamps."""
    import asyncio

    from apx_agent._durable_agent import compile_durable_handlers, note_inbound_trace

    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws,
                                        checkpointer=InMemorySaver())
    note_inbound_trace("inv-trace", {"traceparent": _traceparent(sampled=False)})
    result = asyncio.run(handlers.invoke(PAYLOAD, _context()))
    assert result["status"] == "completed"
    assert execution.effects == ["proof"]

    trace = _one_turn_trace()
    root = _root_span(trace)
    assert "apx.outbound.trace_id" not in trace.info.tags
    assert "apx.traceparent" not in (root.attributes or {})


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["format", "zero-trace-id", "zero-parent-id", "version-ff"])
def test_native_turn_with_malformed_header_exports_root_trace(execution: Any, trace_store: None,  # noqa: F811
                                                              kind: str) -> None:
    """A malformed traceparent is treated like no header (#1386): the turn
    exports a root trace with no inbound correlation stamps. Malformed here:
    wrong shape, an all-zero trace or parent id, or version ``ff``."""
    import asyncio
    import uuid

    from apx_agent._durable_agent import compile_durable_handlers, note_inbound_trace

    tid, pid = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    headers = {"traceparent": {
        "format": "not-a-traceparent",
        "zero-trace-id": f"00-{'0' * 32}-{pid}-01",
        "zero-parent-id": f"00-{tid}-{'0' * 16}-01",
        "version-ff": f"ff-{tid}-{pid}-01",
    }[kind]}
    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws,
                                        checkpointer=InMemorySaver())
    note_inbound_trace("inv-trace", headers)
    result = asyncio.run(handlers.invoke(PAYLOAD, _context()))
    assert result["status"] == "completed"
    assert execution.effects == ["proof"]

    trace = _one_turn_trace()
    root = _root_span(trace)
    assert "apx.outbound.trace_id" not in trace.info.tags
    assert "apx.traceparent" not in (root.attributes or {})


@pytest.mark.unit
def test_native_turn_without_headers_exports_root_trace(execution: Any, trace_store: None,  # noqa: F811
                                                        ) -> None:
    """No stashed headers: the turn exports a new root trace, as before, with
    no inbound correlation stamps."""
    import asyncio

    from apx_agent._durable_agent import compile_durable_handlers

    handlers = compile_durable_handlers(execution.agent, model="test", service_ws=execution.ws,
                                        checkpointer=InMemorySaver())
    result = asyncio.run(handlers.invoke(PAYLOAD, _context()))
    assert result["status"] == "completed"
    assert execution.effects == ["proof"]

    trace = _one_turn_trace()
    root = _root_span(trace)
    assert "apx.outbound.trace_id" not in trace.info.tags
    assert "apx.traceparent" not in (root.attributes or {})


@pytest.mark.unit
def test_native_http_turn_exports_correlated_root_trace(execution: Any, trace_store: None,  # noqa: F811
                                                        monkeypatch: pytest.MonkeyPatch,
                                                        tmp_path: Path) -> None:
    """POST /api/invocations with a traceparent: the queued turn exports a root
    trace stamped with the inbound trace id."""
    import uuid

    from apx_agent._audit import traceparent_trace_id
    from apx_agent._durable_agent import compile_to_durable_agent_server
    from tests.test_runtime_targets import _write_native_pyproject

    _write_native_pyproject(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTBRICKS_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "true")
    app = compile_to_durable_agent_server(execution.agent, model="test", service_ws=execution.ws,
                                          checkpointer=InMemorySaver())
    headers = {"traceparent": _traceparent(sampled=True)}
    with TestClient(app) as client:
        body = {"id": str(uuid.uuid4()), "session_id": "trace-session",
                "input": {"messages": [{"role": "user", "content": "record"}]}}
        response = client.post("/api/invocations", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["output"]["status"] == "completed"
    assert execution.effects == ["proof"]

    trace = _one_turn_trace()
    _root_span(trace)
    assert trace.info.tags["apx.outbound.trace_id"] == traceparent_trace_id(headers["traceparent"])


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
