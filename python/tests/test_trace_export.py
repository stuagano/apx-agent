"""Tests for _trace_export.py — MLflow traces → Delta table.

Covers:
  - Target table path validation (must be three-part)
  - Auto-create DDL fires on first run
  - Trace normalisation pulls apx.* attrs off DataFrame rows and
    Trace objects
  - MERGE statement built from the normalised rows
  - Failures degrade to ExportResult with rows_written=0
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("mlflow")

from apx_agent import export_traces  # noqa: E402
from apx_agent._trace_export import (  # noqa: E402
    _normalise_trace,
    ExportResult,
)


# ---------------------------------------------------------------------------
# _normalise_trace
# ---------------------------------------------------------------------------


def test_normalise_dataframe_row() -> None:
    row = {
        "trace_id": "tr-1",
        "experiment_id": "exp-1",
        "tags": {
            "apx.agent.name": "triage",
            "apx.operation": "predict",
            "apx.session.id": "user:alice:thread-1",
            "apx.user.token_provided": True,
            "apx.model.endpoint": "databricks-claude-sonnet-4-6",
            "apx.tools.count": 5,
            "apx.governance.action": "allow",
        },
        "status": "OK",
        "timestamp_ms": 1700000000000,
        "execution_time_ms": 1234,
    }
    norm = _normalise_trace(row)
    assert norm is not None
    assert norm["trace_id"] == "tr-1"
    assert norm["agent_name"] == "triage"
    assert norm["operation"] == "predict"
    assert norm["session_id"] == "user:alice:thread-1"
    assert norm["user_token_provided"] is True
    assert norm["model_endpoint"] == "databricks-claude-sonnet-4-6"
    assert norm["tool_count"] == 5
    assert norm["governance_action"] == "allow"


def test_normalise_trace_object() -> None:
    span = SimpleNamespace(attributes={
        "apx.agent.name": "billing",
        "apx.operation": "tool_call",
    })
    info = SimpleNamespace(
        trace_id="tr-2",
        experiment_id="exp-1",
        status="OK",
        timestamp_ms=1700000001000,
        execution_time_ms=42,
        tags={},
    )
    trace = SimpleNamespace(info=info, data=SimpleNamespace(spans=[span]))
    norm = _normalise_trace(trace)
    assert norm is not None
    assert norm["trace_id"] == "tr-2"
    assert norm["agent_name"] == "billing"
    assert norm["operation"] == "tool_call"


def test_normalise_returns_none_when_no_trace_id() -> None:
    assert _normalise_trace({"tags": {}}) is None
    assert _normalise_trace(SimpleNamespace(info=None)) is None


_SHARED_ATTRS: dict[str, Any] = {
    "apx.agent.name": "triage",
    "apx.operation": "predict",
    "apx.session.id": "user:alice:thread-1",
    "apx.user.token_provided": True,
    "apx.model.endpoint": "https://fake.cloud.databricks.com/serving-endpoints/demo",
    "apx.tools.count": 5,
    "apx.governance.action": "allow",
    "apx.governance.policy_id": "pol-1",
    "mlflow.traceName": "ignored",
}

_UNSET = object()


def _dataframe_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "trace_id": "tr-shared",
        "experiment_id": "exp-1",
        "tags": dict(_SHARED_ATTRS),
        "status": "OK",
        "timestamp_ms": 1700000000000,
        "execution_time_ms": 1234,
    }
    row.update(overrides)
    return row


def _trace_object(
    *,
    tags: dict[str, Any] | None = None,
    span_attrs: dict[str, Any] | None = None,
    spans: list[SimpleNamespace] | None = None,
    info: Any = _UNSET,
    data: Any = _UNSET,
) -> SimpleNamespace:
    if span_attrs is None:
        span_attrs = dict(_SHARED_ATTRS)
    if spans is None:
        spans = [SimpleNamespace(attributes=span_attrs, parent_id=None)]
    if info is _UNSET:
        info = SimpleNamespace(
            trace_id="tr-shared",
            experiment_id="exp-1",
            status="OK",
            timestamp_ms=1700000000000,
            execution_time_ms=1234,
            tags={} if tags is None else tags,
        )
    if data is _UNSET:
        data = SimpleNamespace(spans=spans)
    return SimpleNamespace(info=info, data=data)


def test_normalise_dataframe_and_trace_object_build_identical_rows() -> None:
    """Both input shapes that describe the same trace must emit the same export row."""
    row = _normalise_trace(_dataframe_row())
    obj = _normalise_trace(_trace_object())
    assert row is not None
    assert obj is not None
    assert row == obj
    assert row["trace_id"] == "tr-shared"
    assert row["experiment_id"] == "exp-1"
    assert row["status"] == "OK"
    assert row["start_time_ms"] == 1700000000000
    assert row["execution_time_ms"] == 1234
    assert row["agent_name"] == "triage"
    assert row["operation"] == "predict"
    assert row["session_id"] == "user:alice:thread-1"
    assert row["user_token_provided"] is True
    assert row["model_endpoint"] == "https://fake.cloud.databricks.com/serving-endpoints/demo"
    assert row["tool_count"] == 5
    assert row["governance_action"] == "allow"
    assert row["governance_policy_id"] == "pol-1"
    assert "mlflow.traceName" not in row["tags"]
    assert "apx.agent.name" in row["tags"]


def test_normalise_skip_cases_for_both_input_shapes() -> None:
    """Unusable traces stay skipped: no trace_id, no info, no spans."""
    assert _normalise_trace({"tags": dict(_SHARED_ATTRS)}) is None
    assert _normalise_trace({"request_id": "", "tags": {}}) is None
    assert _normalise_trace(_trace_object(info=None)) is None
    assert _normalise_trace(
        _trace_object(
            info=SimpleNamespace(
                trace_id=None,
                request_id=None,
                experiment_id="exp-1",
                status="OK",
                timestamp_ms=1,
                execution_time_ms=2,
                tags={},
            )
        )
    ) is None
    assert _normalise_trace(_trace_object(spans=[])) is None
    assert _normalise_trace(_trace_object(data=None)) is None
    assert _normalise_trace(_trace_object(data=SimpleNamespace(spans=None))) is None


def test_normalise_request_id_fallback_matches_across_shapes() -> None:
    row = _normalise_trace({"request_id": "req-1", "tags": {}})
    obj = _normalise_trace(
        _trace_object(
            info=SimpleNamespace(
                trace_id=None,
                request_id="req-1",
                experiment_id=None,
                status=None,
                timestamp_ms=None,
                execution_time_ms=None,
                tags={},
            ),
            span_attrs={},
        )
    )
    assert row is not None
    assert obj is not None
    assert row == obj
    assert row["trace_id"] == "req-1"
    assert row["experiment_id"] == ""
    assert row["status"] == ""
    assert row["start_time_ms"] is None
    assert row["execution_time_ms"] is None


def test_normalise_dataframe_reads_attributes_when_tags_missing() -> None:
    from_attrs = _normalise_trace(
        {
            "trace_id": "tr-attrs",
            "attributes": {"apx.agent.name": "from-attrs"},
            "status": "OK",
        }
    )
    empty_tags = _normalise_trace(
        {
            "trace_id": "tr-attrs",
            "tags": {},
            "attributes": {"apx.agent.name": "from-attrs"},
            "status": "OK",
        }
    )
    assert from_attrs is not None
    assert empty_tags is not None
    assert from_attrs == empty_tags
    assert from_attrs["agent_name"] == "from-attrs"


def test_normalise_dataframe_start_time_ms_fallback() -> None:
    norm = _normalise_trace(
        {"trace_id": "tr-start", "tags": {}, "start_time_ms": 99, "status": "OK"}
    )
    assert norm is not None
    assert norm["start_time_ms"] == 99


def test_normalise_root_span_and_tag_precedence() -> None:
    """Root-span attrs win over a child listed first, and over info.tags."""
    child = SimpleNamespace(
        attributes={"apx.agent.name": "child", "apx.operation": "child-op"},
        parent_id="root",
    )
    root = SimpleNamespace(
        attributes={"apx.agent.name": "root", "apx.operation": "from-span"},
        parent_id=None,
    )
    norm = _normalise_trace(
        _trace_object(
            tags={"apx.agent.name": "from-tag", "apx.session.id": "sess-tag"},
            spans=[child, root],
            info=SimpleNamespace(
                trace_id="tr-p",
                experiment_id="e",
                status="OK",
                timestamp_ms=1,
                execution_time_ms=2,
                tags={"apx.agent.name": "from-tag", "apx.session.id": "sess-tag"},
            ),
        )
    )
    assert norm is not None
    assert norm["agent_name"] == "root"
    assert norm["operation"] == "from-span"
    assert norm["session_id"] == "sess-tag"
    assert '"apx.agent.name": "root"' in norm["tags"]
    assert "from-tag" not in norm["tags"]
    assert "child" not in norm["tags"]


def test_normalise_both_shapes_use_shared_export_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both branches must assemble the row through ``_export_row``."""
    from apx_agent import _trace_export

    calls: list[Any] = []
    real = _trace_export._export_row

    def _wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(args if args else kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(_trace_export, "_export_row", _wrapped)
    assert _trace_export._normalise_trace(_dataframe_row()) is not None
    assert _trace_export._normalise_trace(_trace_object()) is not None
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# export_traces
# ---------------------------------------------------------------------------


def test_export_traces_rejects_bad_table_path() -> None:
    with pytest.raises(ValueError, match="three-part"):
        export_traces(
            experiment_name="x",
            target_table="not.three",
            ws=MagicMock(),
        )


def test_export_traces_runs_create_table_when_auto_create() -> None:
    ws = MagicMock()
    fake_traces = SimpleNamespace(to_dict=lambda orient: [])

    with patch("apx_agent._mlflow_tracing.search_traces_for_experiment", return_value=fake_traces), \
         patch("apx_agent._trace_export.run_sql") as mock_sql, \
         patch("apx_agent._data_governance.run_sql"):
        export_traces(
            experiment_name="exp",
            target_table="main.x.traces",
            ws=ws,
        )

    create_calls = [c for c in mock_sql.call_args_list if "CREATE TABLE IF NOT EXISTS" in c.args[1]]
    assert len(create_calls) == 1


def test_export_traces_auto_create_applies_default_tags() -> None:
    """Tag-at-auto_create: the trace export table carries apx_agent_* governed tags."""
    ws = MagicMock()
    fake_traces = SimpleNamespace(to_dict=lambda orient: [])

    with patch("apx_agent._mlflow_tracing.search_traces_for_experiment", return_value=fake_traces), \
         patch("apx_agent._trace_export.run_sql"), \
         patch("apx_agent._data_governance.run_sql") as tag_sql:
        export_traces(
            experiment_name="exp",
            target_table="main.x.traces",
            ws=ws,
        )

    stmts = [c.args[1] for c in tag_sql.call_args_list]
    assert any("CREATE GOVERNED TAG `apx_agent_managed`" in s for s in stmts)
    assert any(
        "ALTER TABLE `main`.`x`.`traces` SET TAGS" in s
        and "'apx_agent_kind' = 'traces'" in s
        for s in stmts
    )


def test_export_traces_skips_tagging_when_auto_create_disabled() -> None:
    ws = MagicMock()
    fake_traces = SimpleNamespace(to_dict=lambda orient: [])

    with patch("apx_agent._mlflow_tracing.search_traces_for_experiment", return_value=fake_traces), \
         patch("apx_agent._trace_export.run_sql"), \
         patch("apx_agent._data_governance.run_sql") as tag_sql:
        export_traces(
            experiment_name="exp",
            target_table="main.x.traces",
            ws=ws,
            auto_create=False,
        )
    tag_sql.assert_not_called()


def test_export_traces_skips_create_table_when_disabled() -> None:
    ws = MagicMock()
    fake_traces = SimpleNamespace(to_dict=lambda orient: [])

    with patch("apx_agent._mlflow_tracing.search_traces_for_experiment", return_value=fake_traces), \
         patch("apx_agent._trace_export.run_sql") as mock_sql:
        export_traces(
            experiment_name="exp",
            target_table="main.x.traces",
            ws=ws,
            auto_create=False,
        )

    create_calls = [c for c in mock_sql.call_args_list if "CREATE TABLE" in c.args[1]]
    assert create_calls == []


def test_export_traces_writes_merge_with_normalised_rows() -> None:
    ws = MagicMock()
    fake_traces = SimpleNamespace(to_dict=lambda orient: [
        {
            "trace_id": "tr-1",
            "tags": {"apx.agent.name": "triage", "apx.operation": "predict"},
            "status": "OK",
            "execution_time_ms": 100,
        },
        {
            "trace_id": "tr-2",
            "tags": {"apx.agent.name": "billing"},
            "status": "OK",
            "execution_time_ms": 50,
        },
    ])

    with patch("apx_agent._mlflow_tracing.search_traces_for_experiment", return_value=fake_traces), \
         patch("apx_agent._trace_export.run_sql") as mock_sql:
        result = export_traces(
            experiment_name="exp",
            target_table="main.x.traces",
            ws=ws,
            auto_create=False,
        )

    assert result.rows_written == 2
    assert result.skipped == 0
    merge_calls = [c for c in mock_sql.call_args_list if "MERGE INTO main.x.traces" in c.args[1]]
    assert len(merge_calls) == 1
    sql = merge_calls[0].args[1]
    assert "tr-1" in sql
    assert "tr-2" in sql
    assert "triage" in sql


def test_export_traces_returns_zero_written_on_sql_failure() -> None:
    ws = MagicMock()
    fake_traces = SimpleNamespace(to_dict=lambda orient: [
        {"trace_id": "tr-1", "tags": {}, "status": "OK"},
    ])

    call_count = {"n": 0}

    def _fail_on_merge(_ws, sql, **kwargs):
        call_count["n"] += 1
        if "MERGE" in sql:
            raise RuntimeError("merge denied")
        return []

    with patch("apx_agent._mlflow_tracing.search_traces_for_experiment", return_value=fake_traces), \
         patch("apx_agent._trace_export.run_sql", side_effect=_fail_on_merge):
        result = export_traces(
            experiment_name="exp",
            target_table="main.x.traces",
            ws=ws,
            auto_create=False,
        )

    assert result.rows_written == 0
    assert result.traces_pulled == 1


def test_export_traces_counts_unusable_traces_as_skipped() -> None:
    ws = MagicMock()
    fake_traces = SimpleNamespace(to_dict=lambda orient: [
        {"tags": {}},  # no trace_id — should skip
        {"trace_id": "tr-2", "tags": {"apx.agent.name": "x"}, "status": "OK"},
    ])

    with patch("apx_agent._mlflow_tracing.search_traces_for_experiment", return_value=fake_traces), \
         patch("apx_agent._trace_export.run_sql"):
        result = export_traces(
            experiment_name="exp",
            target_table="main.x.traces",
            ws=ws,
            auto_create=False,
        )

    assert result.skipped == 1
    assert result.rows_written == 1


def test_export_result_is_frozen() -> None:
    r = ExportResult(target_table="x.y.z", traces_pulled=1, rows_written=1, skipped=0)
    with pytest.raises(Exception):
        r.rows_written = 99  # type: ignore[misc]
