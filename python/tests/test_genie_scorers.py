"""Tests for the Genie scorers (#1323): each scorer's pass and fail, evidence
from direct-space outputs and from trace attributes, and the space-reader
backed declared-tables check. Workspace clients are injected fakes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from apx_agent._audit import AuditAttrs
from apx_agent._genie_access import _SpaceData, _SpaceRead
from apx_agent._genie_scorers import _referenced_tables, genie_scorers


def _outputs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "space_id": "sp-1",
        "conversation_id": "c1",
        "message_id": "m1",
        "mode": "chat",
        "status": "COMPLETED",
        "outcome": "answered",
        "sql": "SELECT region, rev FROM main.sales.orders WHERE region = ?",
        "statement_id": "st-1",
        "row_count": 4,
        "columns": ["region", "rev"],
        "latency_ms": 100,
        "error": None,
    }
    base.update(overrides)
    return base


def _trace_with_genie_span(attributes: dict[str, Any]) -> SimpleNamespace:
    spans = [
        SimpleNamespace(attributes={"apx.tool.name": "other"}),
        SimpleNamespace(attributes=dict(attributes)),
    ]
    return SimpleNamespace(data=SimpleNamespace(spans=spans))


@pytest.fixture
def scorers():
    return genie_scorers(workspace_client=SimpleNamespace())


def test_bundle_has_the_four_named_scorers(scorers):
    assert [str(s.name) for s in scorers] == [
        "genie_sql_executes",
        "genie_result_matches",
        "genie_declared_tables_only",
        "genie_outcome_class",
    ]


# ---------------------------------------------------------------------------
# genie_sql_executes
# ---------------------------------------------------------------------------


def test_sql_executes_passes_an_answered_turn(scorers):
    feedback = scorers[0](outputs=_outputs())
    assert feedback.value is True


def test_sql_executes_fails_without_sql(scorers):
    feedback = scorers[0](outputs=_outputs(sql=None, outcome="clarification"))
    assert feedback.value is False
    assert "no generated SQL" in feedback.rationale


def test_sql_executes_fails_an_error_turn(scorers):
    feedback = scorers[0](outputs=_outputs(outcome="error", status="FAILED"))
    assert feedback.value is False


def test_sql_executes_reads_the_trace_when_outputs_have_nothing(scorers):
    trace = _trace_with_genie_span({
        AuditAttrs.GENIE_MODE: "chat",
        AuditAttrs.GENIE_SQL: "SELECT 1",
        AuditAttrs.GENIE_OUTCOME: "answered",
    })
    feedback = scorers[0](outputs="plain text answer", trace=trace)
    assert feedback.value is True


def test_sql_executes_explain_pass_and_fail(monkeypatch):
    space_read = _SpaceRead("wh-1", _SpaceData(("main.sales.orders",), (), ()))
    monkeypatch.setattr("apx_agent._genie_access._resolve_space", lambda ws, space_id: space_read)
    for state, expected in (("SUCCEEDED", True), ("FAILED", False)):
        ws = SimpleNamespace(
            statement_execution=SimpleNamespace(
                execute_statement=lambda **kwargs: SimpleNamespace(status=SimpleNamespace(state=state))
            )
        )
        bundle = genie_scorers(workspace_client=ws, explain=True)
        feedback = bundle[0](outputs=_outputs())
        assert feedback.value is expected
        assert "EXPLAIN" in feedback.rationale


# ---------------------------------------------------------------------------
# genie_result_matches
# ---------------------------------------------------------------------------


def test_result_matches_passes_when_all_expectations_match(scorers):
    feedback = scorers[1](
        expectations={
            "expected_sql": "select region, rev from main.sales.orders where region = ?;",
            "expected_columns": ["rev", "region"],
            "expected_row_count": 4,
        },
        outputs=_outputs(),
    )
    assert feedback.value is True


def test_result_matches_fails_on_a_column_mismatch(scorers):
    feedback = scorers[1](
        expectations={"expected_columns": ["region", "other"]},
        outputs=_outputs(),
    )
    assert feedback.value is False
    assert "columns=mismatch" in feedback.rationale


def test_result_matches_lenient_needs_one_match():
    bundle = genie_scorers(workspace_client=SimpleNamespace(), strict=False)
    feedback = bundle[1](
        expectations={"expected_columns": ["region", "rev", "extra"], "expected_row_count": 4},
        outputs=_outputs(),
    )
    assert feedback.value is True


def test_result_matches_skips_when_no_expectations(scorers):
    assert scorers[1](expectations={}, outputs=_outputs()) is None
    assert scorers[1](expectations=None, outputs=_outputs()) is None


# ---------------------------------------------------------------------------
# genie_declared_tables_only
# ---------------------------------------------------------------------------


@pytest.fixture
def declared_orders(monkeypatch):
    monkeypatch.setattr(
        "apx_agent._genie_access._resolve_space",
        lambda ws, space_id: _SpaceRead("wh-1", _SpaceData(("main.sales.orders",), (), ())),
    )


def test_declared_tables_passes_when_all_references_are_declared(scorers, declared_orders):
    feedback = scorers[2](outputs=_outputs())
    assert feedback.value is True


def test_declared_tables_fails_on_an_undeclared_table(scorers, declared_orders):
    feedback = scorers[2](outputs=_outputs(sql="SELECT * FROM main.sales.secret JOIN main.sales.orders ON 1=1"))
    assert feedback.value is False
    assert "main.sales.secret" in feedback.rationale


def test_declared_tables_matches_shorter_qualifiers(scorers, declared_orders):
    feedback = scorers[2](outputs=_outputs(sql="SELECT * FROM sales.orders"))
    assert feedback.value is True


def test_declared_tables_skips_without_space_or_sql(scorers):
    assert scorers[2](outputs=_outputs(space_id=None)) is None
    assert scorers[2](outputs=_outputs(sql=None, outcome="clarification")) is None


def test_referenced_tables_excludes_ctes():
    refs = _referenced_tables(
        "WITH totals AS (SELECT * FROM main.sales.orders) SELECT * FROM totals JOIN main.sales.regions ON 1=1"
    )
    assert refs == {"main.sales.orders", "main.sales.regions"}


# ---------------------------------------------------------------------------
# genie_outcome_class
# ---------------------------------------------------------------------------


def test_outcome_class_returns_the_class_without_expectations(scorers):
    feedback = scorers[3](outputs=_outputs(outcome="clarification", sql=None))
    assert feedback.value == "clarification"


def test_outcome_class_passes_and_fails_against_expected(scorers):
    assert scorers[3](expectations={"expected_outcome": "answered"}, outputs=_outputs()).value is True
    feedback = scorers[3](expectations={"expected_outcome": "answered"}, outputs=_outputs(outcome="error"))
    assert feedback.value is False
    assert "expected=answered" in feedback.rationale


def test_outcome_class_skips_without_evidence(scorers):
    assert scorers[3](outputs="just text", trace=None) is None
