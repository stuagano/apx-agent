"""Tests for the Genie harvest: eval dataset records from real traces (#1323).

Traces are SimpleNamespace fakes of the mlflow.search_traces pandas shape;
search_traces_for_experiment is monkeypatched. No live workspace.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from click.testing import CliRunner

from apx_agent import _eval_datasets
from apx_agent._audit import AuditAttrs
from apx_agent._genie_harvest import genie_turns_for_dataset, scrub_question
from apx_agent.cli import main


def _span(
    name: str,
    *,
    attributes: dict[str, Any] | None = None,
    inputs: Any = None,
    outputs: Any = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name, attributes=dict(attributes or {}), inputs=inputs, outputs=outputs
    )


def _trace(
    *,
    tags: dict[str, str] | None = None,
    spans: list[SimpleNamespace] | None = None,
    assessments: list[Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        info=SimpleNamespace(tags=dict(tags or {}), assessments=assessments),
        data=SimpleNamespace(spans=list(spans or [])),
    )


def _df(*traces: SimpleNamespace) -> pd.DataFrame:
    return pd.DataFrame({"trace_id": [f"t{i}" for i in range(len(traces))], "trace": list(traces)})


def _search(df: pd.DataFrame):
    def search(experiment: str, **kwargs: Any) -> pd.DataFrame:
        return df

    return search


def _tagged_span(question: str, *, space: str = "sp-1", outcome: str = "answered") -> SimpleNamespace:
    return _span(
        "query_genie",
        attributes={
            AuditAttrs.GENIE_MODE: "chat",
            AuditAttrs.GENIE_SPACE_ID: space,
            AuditAttrs.GENIE_OUTCOME: outcome,
            AuditAttrs.GENIE_SQL: "SELECT * FROM sales.orders WHERE region = ?",
            AuditAttrs.GENIE_COLUMNS: "region,rev",
            AuditAttrs.GENIE_ROW_COUNT: 4,
            AuditAttrs.GENIE_STATUS: "COMPLETED",
        },
        inputs={"question": question},
    )


def test_harvests_a_tagged_turn_into_one_record(monkeypatch):
    trace = _trace(tags={AuditAttrs.GENIE_TRACE_TURNS: "1"}, spans=[_tagged_span("revenue by region?")])
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert harvest.summary.traces_seen == 1
    assert harvest.summary.turns_seen == 1
    assert harvest.records == [{
        "inputs": {"question": "revenue by region?", "space_id": "sp-1"},
        "expectations": {
            "expected_sql": "SELECT * FROM sales.orders WHERE region = ?",
            "expected_columns": ["region", "rev"],
            "expected_row_count": 4,
            "expected_outcome": "answered",
        },
    }]


def test_untagged_trace_without_genie_spans_is_ignored(monkeypatch):
    trace = _trace(spans=[_span("chat", inputs={"question": "hi"}, outputs="hello")])
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert harvest.summary.traces_seen == 0
    assert harvest.records == []


@pytest.mark.parametrize(
    ("filter_string", "max_results", "expected"),
    [
        (None, None, {}),
        ("tags.env = 'prod'", None, {"filter_string": "tags.env = 'prod'"}),
        (None, 10, {"max_results": 10}),
        ("tags.env = 'prod'", 10, {"filter_string": "tags.env = 'prod'", "max_results": 10}),
        ("", 10, {"max_results": 10}),
        ("tags.env = 'prod'", 0, {"filter_string": "tags.env = 'prod'"}),
    ],
)
def test_harvest_search_kwargs_from_filter_and_max_results(monkeypatch, filter_string, max_results, expected):
    seen: list[dict[str, Any]] = []

    def search(experiment: str, **kwargs: Any) -> pd.DataFrame:
        seen.append(kwargs)
        return pd.DataFrame({"trace_id": []})

    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", search)
    genie_turns_for_dataset("42", filter_string=filter_string, max_results=max_results)
    assert seen == [{"return_type": "pandas", "include_spans": True, **expected}]


def test_legacy_query_tool_span_is_harvested_with_masked_sql(monkeypatch):
    span = _span(
        "query_genie",
        inputs={"question": "top products"},
        outputs={
            "question": "top products",
            "generated_sql": "SELECT * FROM t WHERE sku = 'abc-123'",
            "result_count": 3,
            "genie_response": "A, B, C",
        },
    )
    monkeypatch.setattr(
        "apx_agent._mlflow_tracing.search_traces_for_experiment",
        _search(_df(_trace(spans=[span]))),
    )
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert len(harvest.records) == 1
    record = harvest.records[0]
    assert record["inputs"] == {"question": "top products"}
    assert record["expectations"]["expected_sql"] == "SELECT * FROM t WHERE sku = ?"
    assert record["expectations"]["expected_row_count"] == 3
    assert record["expectations"]["expected_outcome"] == "answered"


def test_legacy_binding_query_result_never_stores_rows(monkeypatch):
    span = _span(
        "sales_query_result",
        inputs={"conversation_id": "c", "message_id": "m", "attachment_id": "a"},
        outputs={
            "space_id": "f" * 32,
            "status": {"state": "SUCCEEDED"},
            "columns": [{"name": "region"}],
            "rows": [["west", 10]],
            "total_row_count": 1,
        },
    )
    # A binding query_result span has no question input: the turn is skipped.
    monkeypatch.setattr(
        "apx_agent._mlflow_tracing.search_traces_for_experiment",
        _search(_df(_trace(spans=[span]))),
    )
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert harvest.records == []
    assert harvest.summary.skipped == 1
    assert "west" not in str(harvest.records)


def test_legacy_binding_ask_span_records_space_and_outcome(monkeypatch):
    span = _span(
        "sales_ask",
        inputs={"question": "sales last quarter"},
        outputs={
            "space_id": "f" * 32,
            "status": "COMPLETED",
            "attachments": [{"query": {"query": "SELECT 'x'", "statement_id": "st"}}],
        },
    )
    monkeypatch.setattr(
        "apx_agent._mlflow_tracing.search_traces_for_experiment",
        _search(_df(_trace(spans=[span]))),
    )
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    record = harvest.records[0]
    assert record["inputs"]["space_id"] == "f" * 32
    assert record["expectations"]["expected_sql"] == "SELECT ?"
    assert record["expectations"]["expected_outcome"] == "answered"


def test_space_id_filter_keeps_only_matching_turns(monkeypatch):
    spans = [_tagged_span("q one", space="sp-1"), _tagged_span("q two", space="sp-2")]
    trace = _trace(tags={AuditAttrs.GENIE_TRACE_TURNS: "2"}, spans=spans)
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None, space_id="sp-2")
    assert [r["inputs"]["question"] for r in harvest.records] == ["q two"]
    assert harvest.summary.skipped == 1


def test_dedupe_keeps_newest_sql_and_accumulates_feedback(monkeypatch):
    newer = _trace(
        tags={AuditAttrs.GENIE_TRACE_TURNS: "1"},
        spans=[_tagged_span("Revenue   by region?")],
        assessments=[{"assessment_name": "thumbs", "source": {"source_type": "HUMAN"}, "feedback": {"value": True}}],
    )
    older_span = _tagged_span("revenue by region?")
    older_span.attributes[AuditAttrs.GENIE_SQL] = "SELECT * FROM old"
    older = _trace(
        tags={AuditAttrs.GENIE_TRACE_TURNS: "1"},
        spans=[older_span],
        assessments=[{"assessment_name": "thumbs", "source": {"source_type": "HUMAN"}, "feedback": {"value": False}}],
    )
    monkeypatch.setattr(
        "apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(newer, older))
    )
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert len(harvest.records) == 1
    assert harvest.summary.deduped == 1
    record = harvest.records[0]
    assert record["expectations"]["expected_sql"] == "SELECT * FROM sales.orders WHERE region = ?"
    assert record["expectations"]["user_feedback"] == ["positive", "negative"]


def test_harvest_is_idempotent_across_reruns(monkeypatch):
    trace = _trace(tags={AuditAttrs.GENIE_TRACE_TURNS: "1"}, spans=[_tagged_span("same question")])
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    first = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    second = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert first.records == second.records


def test_judge_assessments_are_not_user_feedback(monkeypatch):
    trace = _trace(
        tags={AuditAttrs.GENIE_TRACE_TURNS: "1"},
        spans=[_tagged_span("q")],
        assessments=[{"assessment_name": "correct", "source": {"source_type": "LLM_JUDGE"}, "feedback": {"value": True}}],
    )
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert "user_feedback" not in harvest.records[0]["expectations"]


def test_turn_without_a_question_is_skipped(monkeypatch):
    span = _tagged_span("q")
    span.inputs = {"conversation_id": "c"}
    trace = _trace(tags={AuditAttrs.GENIE_TRACE_TURNS: "1"}, spans=[span])
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert harvest.records == []
    assert harvest.summary.skipped == 1


# ---------------------------------------------------------------------------
# Scrubbing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("email me at jane.doe@example.com please", "email me at <email> please"),
    ("call +1 (415) 555-0132 now", "call <phone> now"),
    ("order 883402911342 status?", "order <number> status?"),
    ("revenue by region?", "revenue by region?"),
])
def test_scrub_question_masks_personal_data(raw, expected):
    scrubbed = scrub_question(raw)
    assert scrubbed.text == expected


def test_harvest_scrubs_questions_by_default_and_counts(monkeypatch):
    trace = _trace(
        tags={AuditAttrs.GENIE_TRACE_TURNS: "1"},
        spans=[_tagged_span("what did jane@example.com order?")],
    )
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None)
    assert harvest.records[0]["inputs"]["question"] == "what did <email> order?"
    assert harvest.summary.scrubbed == 1


def test_no_scrub_opt_out_keeps_the_question(monkeypatch):
    trace = _trace(
        tags={AuditAttrs.GENIE_TRACE_TURNS: "1"},
        spans=[_tagged_span("what did jane@example.com order?")],
    )
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    harvest = genie_turns_for_dataset("42", filter_string=None, max_results=None, scrub=False)
    assert harvest.records[0]["inputs"]["question"] == "what did jane@example.com order?"
    assert harvest.summary.scrubbed == 0


# ---------------------------------------------------------------------------
# CLI: eval dataset add --from-traces --genie
# ---------------------------------------------------------------------------


def _cli_harvest(monkeypatch, spans: list[SimpleNamespace]):
    monkeypatch.setattr("apx_agent.cli._read_apx_agent_config", lambda path=None: {})
    monkeypatch.setattr("apx_agent._mlflow_tracing._resolve_experiment_id", lambda experiment: "42")
    trace = _trace(tags={AuditAttrs.GENIE_TRACE_TURNS: str(len(spans))}, spans=spans)
    monkeypatch.setattr("apx_agent._mlflow_tracing.search_traces_for_experiment", _search(_df(trace)))
    merged: list[Any] = []
    monkeypatch.setattr(
        _eval_datasets, "add_eval_records",
        lambda name, records, *, experiment_id: merged.append((name, records, experiment_id)),
    )
    return merged


def test_cli_genie_harvest_merges_records_and_prints_summary(monkeypatch):
    merged = _cli_harvest(monkeypatch, [_tagged_span("revenue?"), _tagged_span("Revenue?")])
    result = CliRunner().invoke(
        main, ["eval", "dataset", "add", "main.evals.genie", "--from-traces", "--genie", "--experiment", "42"]
    )
    assert result.exit_code == 0, result.output
    name, records, experiment_id = merged[0]
    assert name == "main.evals.genie"
    assert experiment_id == "42"
    assert len(records) == 1  # the duplicate question deduped
    assert "2 turns seen" in result.output
    assert "1 records (1 deduped)" in result.output
    assert "Merged 1 records" in result.output


def test_cli_genie_without_from_traces_is_an_error():
    result = CliRunner().invoke(main, ["eval", "dataset", "add", "main.evals.genie", "--genie"])
    assert result.exit_code == 2
    assert "--genie needs --from-traces" in result.output


def test_cli_space_id_without_genie_is_an_error():
    result = CliRunner().invoke(
        main, ["eval", "dataset", "add", "main.evals.x", "--from-traces", "--space-id", "sp-1", "--experiment", "42"]
    )
    assert result.exit_code == 2
    assert "--space-id and --no-scrub need --genie" in result.output


def test_cli_genie_with_no_matching_turns_fails(monkeypatch):
    _cli_harvest(monkeypatch, [])
    monkeypatch.setattr(
        "apx_agent._mlflow_tracing.search_traces_for_experiment",
        _search(_df(_trace(spans=[_span("chat")]))),
    )
    result = CliRunner().invoke(
        main, ["eval", "dataset", "add", "main.evals.genie", "--from-traces", "--genie", "--experiment", "42"]
    )
    assert result.exit_code == 1
    assert "No Genie turns matched" in result.output
