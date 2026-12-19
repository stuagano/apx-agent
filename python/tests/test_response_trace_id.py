"""Response id ↔ trace id (#1406).

A served Responses turn's response id CARRIES the turn's trace id:
``resp-<hex>`` where ``<hex>`` is the turn's OpenTelemetry trace id — the
same id MLflow records as ``tr-<hex>`` (v3). So a trace is findable from a
response with no join table: ``trace_id_for_response_id`` maps the id back,
and ``_trace_store.get_by_response_id`` serves the captured trace from the
in-process ring buffer. Turns that continue an inbound trace keep that trace
id and carry the response id on the trace (tag + root-span attribute).
Untraced turns fall back to the legacy ``resp-<12 random hex>`` shape, and
tracing failures must never break the request.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("mlflow")
pytest.importorskip("mlflow.types.responses")
pytest.importorskip("langchain_core")


def _trivial_tool(query: str) -> str:
    """A tool with no dependencies (compile-friendly without mocks)."""
    return f"got: {query}"


def _setup_tracing(tmp_path: Any) -> str:
    """Real MLflow tracing against a LOCAL file backend (never a workspace)."""
    import mlflow

    mlflow.set_tracking_uri(f"file://{tmp_path}")
    exp_id = mlflow.create_experiment(f"apx-respid-{tmp_path.name}")
    mlflow.set_experiment(experiment_id=exp_id)
    return exp_id


def _make_fake_graph(final_text: str = "done") -> MagicMock:
    """A fake compiled graph whose invoke()/stream() emit one AIMessage."""
    from langchain_core.messages import AIMessage

    graph = MagicMock(name="fake_compiled_graph")

    def _invoke(state: dict[str, Any]) -> dict[str, Any]:
        return {"messages": [*state["messages"], AIMessage(content=final_text)]}

    def _stream(state: dict[str, Any], stream_mode: Any = "updates", subgraphs: bool = False):
        from langchain_core.messages import AIMessageChunk

        # With subgraphs=True (#1450) the real graph yields (namespace, mode, data).
        words = final_text.split(" ")
        for i, word in enumerate(words):
            piece = word if i == 0 else " " + word
            yield ((), "messages", (AIMessageChunk(content=piece, id="ai-1"), {"langgraph_node": "agent"}))
        yield ((), "updates", {"agent": {"messages": [AIMessage(content=final_text, id="ai-1")]}})

    graph.invoke.side_effect = _invoke
    graph.stream.side_effect = _stream
    return graph


def _user_request(text: str, **custom: Any) -> Any:
    from mlflow.types.responses import ResponsesAgentRequest

    return ResponsesAgentRequest(
        input=[{"role": "user", "content": text}],
        custom_inputs=custom or None,
    )


def _run_patches(graph: MagicMock):
    return patch(
        "apx_agent._defaults._make_workspace_client",
        return_value=MagicMock(name="sp_ws"),
    ), patch(
        "apx_agent._responses_agent.compile_to_langgraph",
        return_value=graph,
    )


# ---------------------------------------------------------------------------
# Pure mapping helpers
# ---------------------------------------------------------------------------


def test_trace_id_for_response_id_round_trip_and_validation():
    from apx_agent import trace_id_for_response_id

    hex32 = "0123456789abcdef" * 2
    assert trace_id_for_response_id(f"resp-{hex32}") == f"tr-{hex32}"
    # Legacy random ids (12 hex) belong to untraced turns — no mapping.
    assert trace_id_for_response_id("resp-" + "a" * 12) is None
    assert trace_id_for_response_id("not-a-response-id") is None
    assert trace_id_for_response_id("resp-" + "g" * 32) is None  # non-hex


def test_response_id_for_current_trace_without_span():
    from apx_agent import response_id_for_current_trace

    # No active span → None (caller falls back to a random id). Never raises.
    assert response_id_for_current_trace() is None

    class _BrokenSpan:
        @property
        def trace_id(self) -> str:
            raise RuntimeError("tracing broken")

    with patch(
        "apx_agent._mlflow_tracing.current_active_span", return_value=_BrokenSpan()
    ):
        assert response_id_for_current_trace() is None


def test_get_by_response_id_suffix_match():
    from apx_agent import _trace_store as ts

    ts.reset()
    hex32 = "b" * 32
    ts.put(f"tr-{hex32}", [{"name": "root"}])
    assert ts.get_by_response_id(f"resp-{hex32}") == [{"name": "root"}]
    # v4 (Unity Catalog) store keys end with the same trace-id hex.
    ts.put(f"trace:/cat.sch/{'c' * 32}", [{"name": "root-v4"}])
    assert ts.get_by_response_id(f"resp-{'c' * 32}") == [{"name": "root-v4"}]
    # Legacy random ids and non-ids miss cleanly.
    assert ts.get_by_response_id("resp-" + "b" * 12) is None
    assert ts.get_by_response_id("other") is None


# ---------------------------------------------------------------------------
# A turn that starts a new trace
# ---------------------------------------------------------------------------


def test_new_trace_response_id_maps_deterministically(tmp_path):
    import mlflow

    from apx_agent import LlmAgent, compile_to_responses_agent, trace_id_for_response_id

    _setup_tracing(tmp_path)
    agent = LlmAgent(tools=[_trivial_tool])
    non_streaming, _ = compile_to_responses_agent(agent, model="any")

    ws_patch, graph_patch = _run_patches(_make_fake_graph("answer"))
    with ws_patch, graph_patch:
        resp = non_streaming(_user_request("hi"))

    trace_id = mlflow.get_last_active_trace_id()
    assert trace_id and trace_id.startswith("tr-")
    assert resp.id == f"resp-{trace_id.removeprefix('tr-')}"
    assert trace_id_for_response_id(resp.id) == trace_id


def test_lookup_by_response_id_returns_captured_trace(tmp_path):
    import mlflow

    from apx_agent import LlmAgent, compile_to_responses_agent
    from apx_agent import _trace_store as ts

    _setup_tracing(tmp_path)
    assert ts.install_capture_processor_at_startup() is True
    agent = LlmAgent(tools=[_trivial_tool])
    non_streaming, _ = compile_to_responses_agent(agent, model="any")

    ts.reset()
    ws_patch, graph_patch = _run_patches(_make_fake_graph("answer"))
    with ws_patch, graph_patch:
        resp = non_streaming(_user_request("hi"))

    trace_id = mlflow.get_last_active_trace_id()
    captured = ts.get(trace_id)
    assert captured is not None, "capture store missed the turn's trace"
    assert ts.get_by_response_id(resp.id) == captured


def test_streaming_response_id_maps_and_lookup(tmp_path):
    import mlflow

    from apx_agent import LlmAgent, compile_to_responses_agent
    from apx_agent import _trace_store as ts

    _setup_tracing(tmp_path)
    assert ts.install_capture_processor_at_startup() is True
    agent = LlmAgent(tools=[_trivial_tool])
    _, streaming = compile_to_responses_agent(agent, model="any")

    ts.reset()
    ws_patch, graph_patch = _run_patches(_make_fake_graph("streamed"))
    with ws_patch, graph_patch:
        events = list(streaming(_user_request("go")))

    completed = next(e for e in events if e.type == "response.completed")
    resp_id = completed.response["id"]
    trace_id = mlflow.get_last_active_trace_id()
    assert resp_id == f"resp-{trace_id.removeprefix('tr-')}"
    assert ts.get_by_response_id(resp_id) is not None


# ---------------------------------------------------------------------------
# A turn that continues an inbound trace
# ---------------------------------------------------------------------------


def test_continued_trace_carries_response_id(tmp_path):
    import mlflow

    from apx_agent import (
        LlmAgent,
        compile_to_responses_agent,
        inject_tracing_headers,
        trace_id_for_response_id,
    )

    exp_id = _setup_tracing(tmp_path)
    with mlflow.start_span("sender") as sender:
        headers = inject_tracing_headers({})

    agent = LlmAgent(tools=[_trivial_tool])
    non_streaming, _ = compile_to_responses_agent(agent, model="any")

    ws_patch, graph_patch = _run_patches(_make_fake_graph("answer"))
    with patch(
        "apx_agent._responses_agent._maybe_import_request_headers",
        return_value=lambda: headers,
    ), ws_patch, graph_patch:
        resp = non_streaming(_user_request("hi"))

    # Continuation preserved: the response id derives from the INBOUND trace.
    assert trace_id_for_response_id(resp.id) == sender.trace_id
    # And the response id is recorded on that trace (info-only search: no
    # span-blob read; flush first — export is async).
    mlflow.flush_trace_async_logging()
    df = mlflow.search_traces(locations=[exp_id], include_spans=False)
    row = df[df["trace_id"] == sender.trace_id].iloc[0]
    assert row["tags"].get("apx.response.id") == resp.id


# ---------------------------------------------------------------------------
# Tracing failures never break the request
# ---------------------------------------------------------------------------


def test_tracing_failure_falls_back_and_never_breaks(tmp_path):
    from apx_agent import LlmAgent, compile_to_responses_agent, trace_id_for_response_id

    _setup_tracing(tmp_path)
    agent = LlmAgent(tools=[_trivial_tool])
    non_streaming, _ = compile_to_responses_agent(agent, model="any")

    ws_patch, graph_patch = _run_patches(_make_fake_graph("answer"))
    with patch("mlflow.start_span", side_effect=RuntimeError("tracing down")), (
        ws_patch
    ), graph_patch:
        resp = non_streaming(_user_request("hi"))

    # The turn still succeeds, with the legacy random-id shape (untraced).
    assert re.fullmatch(r"resp-[0-9a-f]{12}", resp.id)
    assert trace_id_for_response_id(resp.id) is None
