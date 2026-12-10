"""The legacy ``POST /invocations`` route exports one root trace per turn (#1388).

The route no longer continues the inbound trace: the hosting proxy injects a
``traceparent`` on header-less requests and rewrites the parent span id on
requests that carry one, and full-trace export drops any span with a remote
parent — so a continued turn would export nothing. Every turn is a local root
trace instead — sampled header, unsampled header, malformed header, or no
header alike. A valid, sampled ``traceparent`` is recorded on that root trace
(the ``apx.outbound.trace_id`` trace tag and the ``apx.traceparent`` span
attribute, via ``stamp_caller_correlation``, exactly like the native host);
anything else records nothing (#1386). A2A keeps the shared-trace continuation
of #443 — it has the same export exposure behind the proxy, out of scope here.

These tests use a FileStore, which has no span-level ingestion, so — as on
Databricks — only complete, locally-rooted traces are exported (the same
approach as the native-host tests in test_durable_tracing.py).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_core")
pytest.importorskip("mlflow")

import mlflow  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from apx_agent import AgentConfig, LlmAgent, create_app  # noqa: E402

EXPERIMENT = "apx-invocations-trace-test"
MESSAGES = {"messages": [{"role": "user", "content": "hi"}]}


def _traceparent(*, sampled: bool) -> str:
    """A synthetic W3C traceparent, as the hosting proxy would forward it."""
    return f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-{'01' if sampled else '00'}"


@pytest.fixture
def trace_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A real export destination shaped like Databricks' full-trace export.

    FileStore implements no span-level ingestion, so only complete,
    locally-rooted traces are exported: MLflow's exporter skips any span with
    a remote parent (``_export_traces`` in mlflow/tracing/export/mlflow_v3.py).
    Export is forced synchronous so the read-back needs no flush.
    """
    monkeypatch.setenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")
    old_uri = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(f"file://{tmp_path}")
    mlflow.set_experiment(EXPERIMENT)
    mlflow.tracing.reset()
    yield
    mlflow.tracing.reset()
    mlflow.set_tracking_uri(old_uri)


@pytest.fixture
def client(trace_store: None) -> Iterator[Any]:
    """A create_app() TestClient with the ChatAgent's predict methods stubbed."""
    agent = LlmAgent(tools=[])
    config = AgentConfig(name="trace-test-agent", model="test-model")

    from apx_agent import _chat_agent as _ca_module

    original_factory = _ca_module.chat_agent_for

    def _spy_factory(agent_arg: Any, *, model: str, **kwargs: Any) -> Any:
        ca = original_factory(agent_arg, model=model)
        from mlflow.types.agent import ChatAgentChunk, ChatAgentMessage, ChatAgentResponse

        ca.predict = MagicMock(
            name="mock_predict",
            return_value=ChatAgentResponse(
                messages=[ChatAgentMessage(role="assistant", content="ok", id="m1")]
            ),
        )
        ca.predict_stream = MagicMock(
            name="mock_predict_stream",
            return_value=iter(
                [ChatAgentChunk(delta=ChatAgentMessage(role="assistant", content="ok", id="m1"))]
            ),
        )
        return ca

    with (
        patch.object(_ca_module, "chat_agent_for", side_effect=_spy_factory),
        patch("apx_agent._wiring._make_workspace_client") as mock_ws_factory,
    ):
        mock_ws_factory.return_value = MagicMock(name="sp_ws")
        app = create_app(agent, config=config)
        with TestClient(app) as test_client:
            yield test_client


def _exported_traces() -> list[Any]:
    from apx_agent._mlflow_tracing import search_traces_for_experiment
    from apx_agent._trace_store import WARMUP_SPAN_NAME

    return [
        trace
        for trace in search_traces_for_experiment(EXPERIMENT, return_type="list")
        if trace.info.tags.get("mlflow.traceName") != WARMUP_SPAN_NAME
    ]


def _one_turn_trace() -> Any:
    traces = _exported_traces()
    assert len(traces) == 1, f"expected exactly one exported trace, got {len(traces)}"
    return traces[0]


def _root_span(trace: Any) -> Any:
    roots = [span for span in trace.data.spans if span.parent_id is None]
    assert [span.name for span in roots] == ["POST /invocations"]
    return roots[0]


def _assert_no_inbound_stamps(trace: Any, root: Any) -> None:
    assert "apx.outbound.trace_id" not in trace.info.tags
    assert "apx.traceparent" not in (root.attributes or {})
    assert "apx.outbound.trace_id" not in (root.attributes or {})


@pytest.mark.unit
def test_invocations_sampled_header_exports_correlated_root_trace(client: Any) -> None:
    """Sampled traceparent: the turn exports its OWN root trace, stamped with
    the inbound trace id and the raw header — correlation by trace id, never
    shared parentage."""
    from apx_agent._audit import traceparent_trace_id

    headers = {"traceparent": _traceparent(sampled=True)}
    resp = client.post("/invocations", json=MESSAGES, headers=headers)
    assert resp.status_code == 200, resp.text

    trace = _one_turn_trace()
    root = _root_span(trace)
    inbound_id = traceparent_trace_id(headers["traceparent"])
    assert inbound_id is not None
    assert trace.info.tags["apx.outbound.trace_id"] == inbound_id
    assert trace.info.trace_id.removeprefix("tr-") != inbound_id
    assert root.attributes["apx.outbound.trace_id"] == inbound_id
    assert root.attributes["apx.traceparent"] == headers["traceparent"]


@pytest.mark.unit
def test_invocations_unsampled_header_exports_root_trace(client: Any) -> None:
    """An unsampled traceparent is treated like no header (#1386): the hosting
    proxy injects one on requests that arrive with none. The turn still
    exports a root trace, with no inbound correlation stamps."""
    resp = client.post(
        "/invocations", json=MESSAGES,
        headers={"traceparent": _traceparent(sampled=False)},
    )
    assert resp.status_code == 200, resp.text

    trace = _one_turn_trace()
    _assert_no_inbound_stamps(trace, _root_span(trace))


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["format", "zero-trace-id", "zero-parent-id", "version-ff"])
def test_invocations_malformed_header_exports_root_trace(client: Any, kind: str) -> None:
    """A malformed traceparent is treated like no header (#1386): the turn
    exports a root trace with no inbound correlation stamps."""
    tid, pid = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    header = {
        "format": "not-a-traceparent",
        "zero-trace-id": f"00-{'0' * 32}-{pid}-01",
        "zero-parent-id": f"00-{tid}-{'0' * 16}-01",
        "version-ff": f"ff-{tid}-{pid}-01",
    }[kind]
    resp = client.post("/invocations", json=MESSAGES, headers={"traceparent": header})
    assert resp.status_code == 200, resp.text

    trace = _one_turn_trace()
    _assert_no_inbound_stamps(trace, _root_span(trace))


@pytest.mark.unit
def test_invocations_without_headers_exports_root_trace(client: Any) -> None:
    """No traceparent: the turn exports a root trace with no inbound stamps."""
    resp = client.post("/invocations", json=MESSAGES)
    assert resp.status_code == 200, resp.text

    trace = _one_turn_trace()
    _assert_no_inbound_stamps(trace, _root_span(trace))


@pytest.mark.unit
def test_invocations_streaming_sampled_header_exports_correlated_root_trace(
    client: Any,
) -> None:
    """The streaming path (``_traced_stream``) follows the same semantics: a
    local root trace, stamped only for a sampled traceparent."""
    from apx_agent._audit import traceparent_trace_id

    headers = {"traceparent": _traceparent(sampled=True)}
    resp = client.post(
        "/invocations", json={**MESSAGES, "stream": True}, headers=headers
    )
    assert resp.status_code == 200, resp.text

    trace = _one_turn_trace()
    root = _root_span(trace)
    inbound_id = traceparent_trace_id(headers["traceparent"])
    assert inbound_id is not None
    assert trace.info.tags["apx.outbound.trace_id"] == inbound_id
    assert root.attributes["apx.traceparent"] == headers["traceparent"]
