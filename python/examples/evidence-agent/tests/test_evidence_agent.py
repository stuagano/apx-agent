"""evidence-agent — contract and gate tests. No Databricks access needed.

The gates and the declared surface are exercised directly; nothing here talks
to a workspace, a warehouse, or a Genie space.
"""
from __future__ import annotations

import importlib
import json
import sys
from types import ModuleType
from typing import Any

import pytest

from evidence import RefusalKind, Synthesis, evidence_gate, make_sql_guard

ALLOWED = {"main.evidence_demo.players", "main.evidence_demo.game_stats"}
SQL = "SELECT player_id, AVG(points) FROM main.evidence_demo.game_stats GROUP BY player_id"


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "answered",
        "takeaways": ["Novak leads the synthetic league in points per game."],
        "findings": [{"claim": "Novak averages 31 points over the sample.", "source_ids": ["q1"]}],
        "figures": [{"label": "Novak PPG", "value": 31.0, "source_id": "q1"}],
        "sources": [{"id": "q1", "kind": "sql", "detail": SQL}],
        "sql": [SQL],
        "caveats": ["Six-game synthetic sample."],
    }
    payload.update(overrides)
    return payload


def _refusal_of(gate_result: str | None) -> Synthesis:
    assert gate_result is not None, "expected the gate to refuse"
    refusal = Synthesis.model_validate_json(gate_result)
    assert refusal.status == "refused"
    assert refusal.refusal is not None
    return refusal


# --- the evidence gate ---------------------------------------------------------


def test_valid_answer_passes_the_gate() -> None:
    assert evidence_gate(json.dumps(_payload())) is None


@pytest.mark.parametrize("status", ["refused", "clarify"])
def test_refused_and_clarify_pass_through(status: str) -> None:
    overrides: dict[str, Any] = {"status": status, "findings": [], "figures": [], "sources": [], "sql": []}
    if status == "refused":
        overrides["refusal"] = {"kind": "no_evidence", "detail": "No data supports the question."}
    assert evidence_gate(json.dumps(_payload(**overrides))) is None


def test_gate_ignores_trailing_data_parts() -> None:
    # The compile path appends the answer's DataParts after the JSON document.
    text = json.dumps(_payload()) + "\n" + json.dumps({"apx_native_artifacts": {}})
    assert evidence_gate(text) is None


def test_answer_without_executed_sql_is_refused() -> None:
    refusal = _refusal_of(evidence_gate(json.dumps(_payload(sql=[]))))
    assert refusal.refusal is not None and refusal.refusal.kind is RefusalKind.NO_EVIDENCE


def test_answer_without_findings_is_refused() -> None:
    refusal = _refusal_of(evidence_gate(json.dumps(_payload(findings=[]))))
    assert refusal.refusal is not None and refusal.refusal.kind is RefusalKind.NO_EVIDENCE


def test_finding_citing_an_undeclared_source_is_refused() -> None:
    payload = _payload(findings=[{"claim": "Unsourced claim.", "source_ids": ["ghost"]}])
    refusal = _refusal_of(evidence_gate(json.dumps(payload)))
    assert refusal.refusal is not None and refusal.refusal.kind is RefusalKind.UNSUPPORTED_CLAIM


def test_figure_citing_an_undeclared_source_is_refused() -> None:
    payload = _payload(figures=[{"label": "PPG", "value": 31.0, "source_id": "ghost"}])
    refusal = _refusal_of(evidence_gate(json.dumps(payload)))
    assert refusal.refusal is not None and refusal.refusal.kind is RefusalKind.UNSUPPORTED_CLAIM


def test_unparseable_answer_is_refused() -> None:
    refusal = _refusal_of(evidence_gate("here is my prose answer"))
    assert refusal.refusal is not None and refusal.refusal.kind is RefusalKind.NO_EVIDENCE


# --- the contract itself --------------------------------------------------------


def test_refused_status_requires_a_typed_refusal() -> None:
    with pytest.raises(ValueError, match="typed refusal"):
        Synthesis(status="refused")


def test_answered_status_must_not_carry_a_refusal() -> None:
    with pytest.raises(ValueError, match="only status=refused"):
        Synthesis(status="answered", refusal={"kind": "no_evidence", "detail": "x"})


def test_finding_requires_at_least_one_source() -> None:
    with pytest.raises(ValueError):
        Synthesis.model_validate(_payload(findings=[{"claim": "x", "source_ids": []}]))


# --- the SQL guard ---------------------------------------------------------------


@pytest.fixture
def guard() -> Any:
    return make_sql_guard(ALLOWED)


def test_select_over_declared_relations_passes(guard: Any) -> None:
    guard("run_sql", {"query": "SELECT player_name FROM main.evidence_demo.players"})
    guard("run_sql", {"query": (
        "SELECT p.player_name, g.points FROM main.evidence_demo.players p "
        "JOIN main.evidence_demo.game_stats g ON g.player_id = p.player_id"
    )})


def test_cte_over_declared_relations_passes(guard: Any) -> None:
    guard("run_sql", {"query": (
        "WITH averages AS (SELECT player_id, AVG(points) AS ppg "
        "FROM main.evidence_demo.game_stats GROUP BY player_id) SELECT * FROM averages"
    )})


@pytest.mark.parametrize("query", [
    "DELETE FROM main.evidence_demo.players",
    "DROP TABLE main.evidence_demo.players",
    "INSERT INTO main.evidence_demo.players VALUES ('p9', 'x', 'y', 'z')",
    "UPDATE main.evidence_demo.players SET team = 'x'",
    "MERGE INTO main.evidence_demo.players USING main.evidence_demo.game_stats ON TRUE WHEN MATCHED THEN DELETE",
    "USE CATALOG main",
])
def test_writes_and_commands_are_refused(guard: Any, query: str) -> None:
    with pytest.raises(PermissionError, match="sql_refused"):
        guard("run_sql", {"query": query})


def test_undeclared_relation_is_refused(guard: Any) -> None:
    with pytest.raises(PermissionError, match="not a declared relation"):
        guard("run_sql", {"query": "SELECT * FROM main.other_schema.secrets"})


def test_multiple_statements_are_refused(guard: Any) -> None:
    with pytest.raises(PermissionError, match="exactly one statement"):
        guard("run_sql", {"query": "SELECT 1; DROP TABLE main.evidence_demo.players"})


def test_guard_only_applies_to_the_sql_tool(guard: Any) -> None:
    guard("ask_genie", {"question": "DELETE FROM main.evidence_demo.players"})


# --- the declared agent surface ---------------------------------------------------


@pytest.fixture
def example_agent(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("EVIDENCE_WAREHOUSE_ID", "warehouse-for-tests")
    monkeypatch.delenv("EVIDENCE_GENIE_SPACE_ID", raising=False)
    monkeypatch.delenv("EVIDENCE_CATALOG", raising=False)
    monkeypatch.delenv("EVIDENCE_SCHEMA", raising=False)
    sys.modules.pop("agent", None)
    return importlib.import_module("agent")


def test_agent_declares_the_contract_and_gates(example_agent: ModuleType) -> None:
    agent = example_agent.agent
    assert agent._output_schema is Synthesis
    assert evidence_gate in agent._output_guardrails
    assert agent._before_tool is not None
    # The wired guard enforces the module's own allowlist.
    with pytest.raises(PermissionError, match="not a declared relation"):
        agent._before_tool("run_sql", {"query": "SELECT * FROM main.other_schema.secrets"})
    agent._before_tool("run_sql", {"query": "SELECT player_name FROM main.evidence_demo.players"})


def test_agent_is_sql_only_without_a_genie_space(example_agent: ModuleType) -> None:
    assert len(example_agent.tools) == 1


def test_genie_tool_is_added_when_a_space_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVIDENCE_GENIE_SPACE_ID", "space-for-tests")
    sys.modules.pop("agent", None)
    module = importlib.import_module("agent")
    assert len(module.tools) == 2
