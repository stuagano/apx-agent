"""Tests for direct-space eval (#1323): access findings surface, the predict
fn calls the Conversation API as the invoking user, and the CLI wires it up.
All workspace clients are injected fakes; mlflow.genai.evaluate is captured.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from apx_agent._eval_datasets import EvalDatasetError
from apx_agent._genie_access import SpaceBinding, SpaceReport
from apx_agent._genie_eval import GenieEvalError, evaluate_genie_space
from apx_agent.cli import main


def _ws(msg: Any) -> SimpleNamespace:
    """A fake invoking-user workspace client with a canned Genie answer."""
    qr = SimpleNamespace(
        statement_response=SimpleNamespace(
            manifest=SimpleNamespace(
                schema=SimpleNamespace(columns=[SimpleNamespace(name="region")]),
                total_row_count=1,
            ),
            result=SimpleNamespace(data_array=[["west"]], next_chunk_index=None),
            statement_id="st-1",
        )
    )
    return SimpleNamespace(
        current_user=SimpleNamespace(me=lambda: SimpleNamespace(user_name="caller@example.com")),
        genie=SimpleNamespace(
            start_conversation_and_wait=lambda space_id, content: msg,
            get_message_query_result_by_attachment=lambda **kwargs: qr,
        ),
    )


def _msg(*, status: str = "COMPLETED", sql: str | None = "SELECT region FROM main.sales.orders") -> SimpleNamespace:
    attachments = []
    if sql is not None:
        attachments.append(SimpleNamespace(
            text=None,
            query=SimpleNamespace(query=sql, statement_id="st-1", query_result_metadata=None),
            attachment_id="att-1",
        ))
    attachments.append(SimpleNamespace(text=SimpleNamespace(content="West leads."), query=None, attachment_id=None))
    return SimpleNamespace(
        space_id="sp-1",
        conversation_id="c1",
        message_id="m1",
        status=status,
        error=None,
        attachments=attachments,
    )


@pytest.fixture
def clean_access(monkeypatch):
    def report(ws: Any, binding: SpaceBinding, principal: str) -> SpaceReport:
        return SpaceReport(binding, principal)

    monkeypatch.setattr("apx_agent._genie_access.inspect_space", report)


@pytest.fixture
def captured_eval(monkeypatch):
    captured: dict[str, Any] = {}

    def evaluate(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(run_id="r1")

    monkeypatch.setattr("mlflow.genai.evaluate", evaluate)
    return captured


def test_access_finding_fails_before_any_question(monkeypatch, captured_eval):
    def report(ws: Any, binding: SpaceBinding, principal: str) -> SpaceReport:
        found = SpaceReport(binding, principal)
        found.missing.append("CAN RUN on the space")
        return found

    monkeypatch.setattr("apx_agent._genie_access.inspect_space", report)
    with pytest.raises(GenieEvalError, match="CAN RUN on the space"):
        evaluate_genie_space("sp-1", [{"inputs": {"question": "q"}}], workspace_client=_ws(_msg()))
    assert captured_eval == {}


def test_missing_space_fails_clean(monkeypatch, captured_eval):
    def report(ws: Any, binding: SpaceBinding, principal: str) -> SpaceReport:
        found = SpaceReport(binding, principal)
        found.space_missing = True
        return found

    monkeypatch.setattr("apx_agent._genie_access.inspect_space", report)
    with pytest.raises(GenieEvalError, match="does not exist"):
        evaluate_genie_space("sp-1", [], workspace_client=_ws(_msg()))
    assert captured_eval == {}


def test_predict_returns_the_scorer_turn_dict_without_row_values(clean_access, captured_eval):
    evaluate_genie_space(
        "sp-1", [{"inputs": {"question": "revenue?"}}], workspace_client=_ws(_msg())
    )
    predict = captured_eval["predict_fn"]
    out = predict(question="revenue?")
    assert out["question"] == "revenue?"
    assert out["answer"] == "West leads."
    assert out["outcome"] == "answered"
    assert out["sql"] == "SELECT region FROM main.sales.orders"
    assert out["columns"] == ["region"]
    assert out["row_count"] == 1
    assert out["space_id"] == "sp-1"
    assert "west" not in json.dumps(out)


def test_predict_maps_api_errors_to_error_turns(clean_access, captured_eval):
    ws = _ws(_msg())
    ws.genie.start_conversation_and_wait = _raise_permission
    evaluate_genie_space("sp-1", [], workspace_client=ws)
    out = captured_eval["predict_fn"](question="q")
    assert out["outcome"] == "error"
    assert "PermissionDenied" in out["error"]
    assert out["answer"] is None


def _raise_permission(space_id: str, content: str) -> Any:
    from databricks.sdk.errors import PermissionDenied

    raise PermissionDenied("nope")


def test_scorers_default_to_the_genie_bundle(clean_access, captured_eval):
    evaluate_genie_space("sp-1", [], workspace_client=_ws(_msg()))
    names = [str(s.name) for s in captured_eval["scorers"]]
    assert names == ["genie_sql_executes", "genie_result_matches", "genie_declared_tables_only", "genie_outcome_class"]


def test_max_turns_slices_a_local_dataset(clean_access, captured_eval):
    rows = [{"inputs": {"question": f"q{i}"}} for i in range(5)]
    evaluate_genie_space("sp-1", rows, workspace_client=_ws(_msg()), max_turns=2)
    assert len(captured_eval["data"]) == 2


# ---------------------------------------------------------------------------
# CLI: eval genie-space
# ---------------------------------------------------------------------------


def test_cli_genie_space_runs_and_records(monkeypatch, tmp_path):
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text(json.dumps({"inputs": {"question": "revenue?"}}))
    monkeypatch.setattr("apx_agent.cli._read_apx_agent_config", lambda path=None: {})
    seen: dict[str, Any] = {}

    def fake_evaluate(space_id: str, data: Any, **kwargs: Any) -> SimpleNamespace:
        seen["space_id"] = space_id
        seen["data"] = data
        return SimpleNamespace(run_id="r1")

    monkeypatch.setattr("apx_agent._genie_eval.evaluate_genie_space", fake_evaluate)
    monkeypatch.setattr("apx_agent._eval_datasets.record_eval_dataset", lambda run_id, **k: None)
    result = CliRunner().invoke(main, ["eval", "genie-space", "sp-1", str(dataset)])
    assert result.exit_code == 0, result.output
    assert seen["space_id"] == "sp-1"
    assert seen["data"] == [{"inputs": {"question": "revenue?"}}]


def test_cli_genie_space_surfaces_access_findings(monkeypatch):
    monkeypatch.setattr("apx_agent.cli._read_apx_agent_config", lambda path=None: {})
    monkeypatch.setattr(
        "apx_agent._eval_datasets.get_eval_dataset", lambda name: SimpleNamespace(dataset_id="d1")
    )
    monkeypatch.setattr(
        "apx_agent._genie_eval.evaluate_genie_space",
        lambda *args, **kwargs: (_ for _ in ()).throw(GenieEvalError("caller cannot run space sp-1: CAN RUN on the space")),
    )
    result = CliRunner().invoke(main, ["eval", "genie-space", "sp-1", "main.evals.genie"])
    assert result.exit_code == 1
    assert "CAN RUN on the space" in result.output
    assert "Traceback" not in result.output


def test_cli_genie_space_rejects_a_bad_dataset_reference():
    result = CliRunner().invoke(main, ["eval", "genie-space", "sp-1", "missing.jsonl"])
    assert result.exit_code == 2
    assert "neither an existing file nor a catalog.schema.table" in result.output


def test_cli_genie_space_surfaces_dataset_errors(monkeypatch):
    def raise_error(name: str) -> Any:
        raise EvalDatasetError("main.evals.genie is not readable: no SELECT grant")

    monkeypatch.setattr("apx_agent._eval_datasets.get_eval_dataset", raise_error)
    result = CliRunner().invoke(main, ["eval", "genie-space", "sp-1", "main.evals.genie"])
    assert result.exit_code == 1
    assert "no SELECT grant" in result.output
    assert "Traceback" not in result.output


# ---------------------------------------------------------------------------
# CLI: eval run --genie-scorers
# ---------------------------------------------------------------------------


def test_cli_eval_run_genie_scorers_replaces_defaults(monkeypatch, tmp_path):
    evalset = tmp_path / "cases.jsonl"
    evalset.write_text(json.dumps({"inputs": {"question": "revenue?"}}))
    monkeypatch.setattr("apx_agent.cli._read_apx_agent_config", lambda path=None: {"model": "m"})
    monkeypatch.setattr("apx_agent._inspection._resolve_agent_pyproject", lambda: None)
    monkeypatch.setattr("apx_agent.cli._load_finalized_agent", lambda module: SimpleNamespace())
    monkeypatch.setattr("apx_agent._prompt_pins.apply_pinned_prompts", lambda agent, root: None)
    monkeypatch.setattr("apx_agent._eval.compile_to_chat_agent", lambda agent, model: SimpleNamespace())
    captured: dict[str, Any] = {}

    import apx_agent._eval as eval_mod

    def fake_evaluate_fn(mlflow: Any, versions: list[Any], **kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(run_id="r1")

    monkeypatch.setattr(eval_mod, "_evaluate_versioned", fake_evaluate_fn)
    monkeypatch.setattr("apx_agent._eval_datasets.record_eval_dataset", lambda run_id, **k: None)
    result = CliRunner().invoke(main, ["eval", "run", str(evalset), "--genie-scorers"])
    assert result.exit_code == 0, result.output
    names = [str(s.name) for s in captured["scorers"]]
    assert names == ["genie_sql_executes", "genie_result_matches", "genie_declared_tables_only", "genie_outcome_class"]
