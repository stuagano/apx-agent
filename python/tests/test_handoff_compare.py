"""Hand off compare: one dataset, two targets, one report (#1325).

Fake workspace, supervisor and HTTP clients; a fake mlflow that runs the
predict functions and synthesizes result frames; no live workspace, no
network.
"""

from __future__ import annotations

import itertools
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pandas as pd
import pytest
from click.testing import CliRunner

from apx_agent import _handoff_compare
from apx_agent._eval_datasets import EvalDatasetError
from apx_agent._handoff_compare import (
    CompareTarget,
    HandoffCompareError,
    ScorerTally,
    build_report,
    callable_predict_fn,
    resolve_supervisor_invocation,
    run_handoff_compare,
    supervisor_predict_fn,
    url_predict_fn,
)
from apx_agent.cli import main

SUPERVISOR_RECORD = SimpleNamespace(
    supervisor_agent_id="sup-1", display_name="Sales supervisor", endpoint_name="sup-endpoint",
)


def _supervisor_ws(payload: Any = None) -> Any:
    ws = SimpleNamespace(
        supervisor_agents=SimpleNamespace(
            get_supervisor_agent=lambda name: SUPERVISOR_RECORD,
        ),
        serving_endpoints=SimpleNamespace(
            get=lambda name: SimpleNamespace(state=SimpleNamespace(ready="READY")),
        ),
        api_client=SimpleNamespace(do=lambda method, path, body: payload),
        current_user=SimpleNamespace(me=lambda: SimpleNamespace(user_name="me@example.com")),
    )
    return ws


def _trace(duration: int) -> SimpleNamespace:
    return SimpleNamespace(info=SimpleNamespace(execution_duration=duration))


@pytest.fixture
def fake_mlflow(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A fake mlflow.genai.evaluate that runs predict and synthesizes a frame.

    The fake genie scorer passes when the outputs carry SQL and the turn
    answered — evidence the target carries is assessed, everything else is
    NaN (not assessed).
    """
    import mlflow

    calls: dict[str, Any] = {"tags": [], "experiments": [], "runs": [], "datasets": []}
    counter = itertools.count(1)

    def start_run() -> SimpleNamespace:
        run_id = f"run-{next(counter)}"
        calls["runs"].append(run_id)
        return SimpleNamespace(info=SimpleNamespace(run_id=run_id))

    def evaluate(data: Any = None, predict_fn: Any = None, scorers: Any = None) -> SimpleNamespace:
        rows = []
        for record in data:
            question = record["inputs"]["question"]
            outputs = predict_fn(question=question)
            row: dict[str, Any] = {
                "inputs": record["inputs"],
                "outputs": outputs,
                "trace": _trace(100),
            }
            if isinstance(outputs, dict) and outputs.get("sql"):
                row["genie_sql_executes/value"] = outputs.get("outcome") == "answered"
            else:
                row["genie_sql_executes/value"] = float("nan")
            rows.append(row)
        return SimpleNamespace(run_id=calls["runs"][-1], result_df=pd.DataFrame(rows))

    monkeypatch.setattr(mlflow, "set_experiment", lambda name: calls["experiments"].append(name))
    monkeypatch.setattr(mlflow, "start_run", start_run)
    monkeypatch.setattr(mlflow, "set_tag", lambda k, v: calls["tags"].append((k, v)))
    monkeypatch.setattr(mlflow, "end_run", lambda: None)
    monkeypatch.setattr("mlflow.genai.evaluate", evaluate)
    monkeypatch.setattr(
        "apx_agent._eval_datasets.record_eval_dataset",
        lambda run_id, key, uri: calls["datasets"].append((run_id, key, uri)),
    )
    return calls


DATA = [
    {"inputs": {"question": "revenue by region?"}},
    {"inputs": {"question": "orders last week?"}},
]


# ---------------------------------------------------------------------------
# Supervisor invocation: resolve, verify, fail clearly
# ---------------------------------------------------------------------------


def test_resolve_supervisor_invocation_happy_path() -> None:
    invocation = resolve_supervisor_invocation(_supervisor_ws(), "sup-1")
    assert invocation.endpoint_name == "sup-endpoint"
    assert invocation.display_name == "Sales supervisor"


def test_resolve_supervisor_invocation_accepts_a_full_resource_name() -> None:
    seen: list[str] = []
    ws = _supervisor_ws()
    ws.supervisor_agents = SimpleNamespace(
        get_supervisor_agent=lambda name: seen.append(name) or SUPERVISOR_RECORD,
    )
    resolve_supervisor_invocation(ws, "supervisor-agents/sup-1")
    assert seen == ["supervisor-agents/sup-1"]


def test_resolve_supervisor_invocation_fails_without_endpoint() -> None:
    ws = _supervisor_ws()
    ws.supervisor_agents = SimpleNamespace(
        get_supervisor_agent=lambda name: SimpleNamespace(
            supervisor_agent_id="sup-1", display_name="x", endpoint_name=None,
        ),
    )
    with pytest.raises(HandoffCompareError, match="no serving endpoint"):
        resolve_supervisor_invocation(ws, "sup-1")


def test_resolve_supervisor_invocation_fails_when_not_ready() -> None:
    ws = _supervisor_ws()
    ws.serving_endpoints = SimpleNamespace(
        get=lambda name: SimpleNamespace(state=SimpleNamespace(ready="NOT_READY")),
    )
    with pytest.raises(HandoffCompareError, match="not READY"):
        resolve_supervisor_invocation(ws, "sup-1")


def test_resolve_supervisor_invocation_fails_when_unreadable() -> None:
    ws = _supervisor_ws()
    ws.supervisor_agents = SimpleNamespace(
        get_supervisor_agent=lambda name: (_ for _ in ()).throw(RuntimeError("nope")),
    )
    with pytest.raises(HandoffCompareError, match="could not be read"):
        resolve_supervisor_invocation(ws, "sup-1")


# ---------------------------------------------------------------------------
# Predict functions
# ---------------------------------------------------------------------------


def test_supervisor_predict_extracts_answer_and_evidence() -> None:
    payload = {
        "output": [
            {"type": "function_call", "genie": {"sql": "SELECT region FROM main.sales.orders",
                                                "columns": ["region"], "row_count": 3,
                                                "space_id": "sp-1"}},
            {"type": "message", "content": [{"text": "West leads."}]},
        ]
    }
    predict = supervisor_predict_fn(_supervisor_ws(payload), "sup-endpoint")
    outputs = predict(question="revenue by region?")
    assert outputs["answer"] == "West leads."
    assert outputs["sql"] == "SELECT region FROM main.sales.orders"
    assert outputs["columns"] == ["region"]
    assert outputs["row_count"] == 3
    assert outputs["outcome"] == "answered"


def test_supervisor_predict_maps_invocation_errors_to_error_turns() -> None:
    ws = _supervisor_ws()
    ws.api_client = SimpleNamespace(
        do=lambda method, path, body: (_ for _ in ()).throw(PermissionError("denied")),
    )
    outputs = supervisor_predict_fn(ws, "sup-endpoint")(question="q")
    assert outputs["answer"] is None
    assert outputs["outcome"] == "error"
    assert "PermissionError" in outputs["error"]


def test_url_predict_wraps_the_endpoint_predict_fn(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def fake_endpoint_predict_fn(url: str, **kwargs: Any) -> Any:
        def inner(inputs: Any) -> str:
            seen.append((url, kwargs, inputs))
            return "42"

        return inner

    monkeypatch.setattr(_handoff_compare, "endpoint_predict_fn", fake_endpoint_predict_fn)
    predict = url_predict_fn("https://app.example.com", token="t", profile="p")
    outputs = predict(question="meaning?")
    assert outputs == {"question": "meaning?", "answer": "42"}
    assert seen[0][0] == "https://app.example.com"
    assert seen[0][1] == {"token": "t", "profile": "p"}
    assert seen[0][2] == {"question": "meaning?"}


def test_callable_predict_accepts_text_or_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("fake_current_agent")
    module.answer = lambda question: f"answer: {question}"
    module.answer_dict = lambda question: {"answer": "a", "sql": "SELECT 1", "outcome": "answered"}
    monkeypatch.setitem(sys.modules, "fake_current_agent", module)

    text_outputs = callable_predict_fn("fake_current_agent:answer")(question="q1")
    assert text_outputs == {"question": "q1", "answer": "answer: q1"}
    dict_outputs = callable_predict_fn("fake_current_agent:answer_dict")(question="q2")
    assert dict_outputs["sql"] == "SELECT 1"
    assert dict_outputs["question"] == "q2"


def test_callable_predict_rejects_a_bad_spec() -> None:
    with pytest.raises(HandoffCompareError, match="pkg.module:fn"):
        callable_predict_fn("no-colon-here")


# ---------------------------------------------------------------------------
# run_handoff_compare: two tagged runs, one report
# ---------------------------------------------------------------------------


def _current_predict(question: Any = None, **fields: Any) -> dict[str, Any]:
    return {
        "question": question, "answer": "a",
        "sql": "SELECT region FROM main.sales.orders",
        "columns": ["region"], "row_count": 3, "outcome": "answered",
    }


def _targets(ws: Any) -> dict[str, CompareTarget]:
    return {
        "current": CompareTarget(
            role="current", label="mod:fn", identity="the local process",
            predict=_current_predict,
        ),
        "supervisor": CompareTarget(
            role="supervisor", label="Sales supervisor", identity="user me@example.com",
            predict=supervisor_predict_fn(ws, "sup-endpoint"),
        ),
    }


def test_compare_logs_two_tagged_runs_and_records_the_dataset(fake_mlflow: dict[str, Any]) -> None:
    targets = _targets(_supervisor_ws(payload={"output": []}))
    report = run_handoff_compare(
        data=DATA, dataset="main.evals.genie", dataset_uri="ds-1", case_count=len(DATA),
        current=targets["current"], supervisor=targets["supervisor"],
        scorers=[], experiment="/Shared/handoff",
    )
    assert ("apx.handoff.role", "current") in fake_mlflow["tags"]
    assert ("apx.handoff.role", "supervisor") in fake_mlflow["tags"]
    assert fake_mlflow["experiments"] == ["/Shared/handoff", "/Shared/handoff"]
    assert len(fake_mlflow["datasets"]) == 2
    assert all(key == "main.evals.genie" and uri == "ds-1"
               for _run, key, uri in fake_mlflow["datasets"])
    assert report.dataset == "main.evals.genie"
    assert report.case_count == 2


def test_compare_reports_rates_outcomes_latency_and_not_assessed(fake_mlflow: dict[str, Any]) -> None:
    payload = {"output": [{"type": "message", "content": [{"text": "hi"}]}]}
    targets = _targets(_supervisor_ws(payload))
    report = run_handoff_compare(
        data=DATA, dataset="cases.jsonl", dataset_uri="cases.jsonl", case_count=len(DATA),
        current=targets["current"], supervisor=targets["supervisor"],
        scorers=[], experiment=None,
    )
    tally_current = report.current.scorers["genie_sql_executes"]
    assert tally_current.passed == 2 and tally_current.failed == 0
    assert tally_current.not_assessed == 0
    tally_supervisor = report.supervisor.scorers["genie_sql_executes"]
    assert tally_supervisor.assessed == 0
    assert tally_supervisor.not_assessed == 2
    assert report.current.outcome_counts == {"answered": 2}
    assert report.supervisor.outcome_counts == {"unknown": 2}
    assert report.current.latency_p50_ms == 100
    assert report.supervisor.latency_cases == 2
    assert report.regressions == ()
    summary = next(s for s in report.scorers if s.name == "genie_sql_executes")
    assert "assessed only on the current agent" in summary.verdict


def test_compare_flags_regressions_with_sql_and_shape_never_rows(fake_mlflow: dict[str, Any]) -> None:
    """A supervisor error turn (failed SQL execution) against a passing current row regresses."""
    targets = _targets(_supervisor_ws(payload={"output": []}))

    def flaky_supervisor(question: Any = None, **fields: Any) -> dict[str, Any]:
        return {
            "question": question, "answer": None, "outcome": "error",
            "sql": "SELECT bad FROM main.sales.nope", "columns": [], "row_count": None,
        }

    targets["supervisor"] = CompareTarget(
        role="supervisor", label="sup", identity="user me@example.com", predict=flaky_supervisor,
    )
    report = run_handoff_compare(
        data=DATA, dataset="d", dataset_uri="d", case_count=len(DATA),
        current=targets["current"], supervisor=targets["supervisor"],
        scorers=[], experiment=None,
    )
    assert len(report.regressions) == 2
    regression = report.regressions[0]
    assert regression.scorers == ("genie_sql_executes",)
    assert regression.question == "revenue by region?"
    assert regression.current_sql == "SELECT region FROM main.sales.orders"
    assert regression.current_columns == ("region",)
    assert regression.current_row_count == 3
    assert regression.supervisor_sql == "SELECT bad FROM main.sales.nope"
    assert regression.supervisor_outcome == "error"
    from dataclasses import asdict

    assert "West" not in json.dumps(asdict(report))  # never row values


def test_not_assessed_is_never_a_regression(fake_mlflow: dict[str, Any]) -> None:
    targets = _targets(_supervisor_ws(payload={"output": []}))
    report = run_handoff_compare(
        data=DATA, dataset="d", dataset_uri="d", case_count=len(DATA),
        current=targets["current"], supervisor=targets["supervisor"],
        scorers=[], experiment=None,
    )
    assert report.regressions == ()


def test_small_sample_is_flagged(fake_mlflow: dict[str, Any]) -> None:
    targets = _targets(_supervisor_ws(payload={"output": []}))
    report = run_handoff_compare(
        data=DATA, dataset="d", dataset_uri="d", case_count=len(DATA),
        current=targets["current"], supervisor=targets["supervisor"],
        scorers=[], experiment=None,
    )
    assert report.small_sample is True
    assert "small sample" in report.scorers[0].verdict


# ---------------------------------------------------------------------------
# build_report verdicts, straight from result frames
# ---------------------------------------------------------------------------


class _FrameResults(NamedTuple):
    """The two fake eval results for one verdict matrix."""

    current: Any
    supervisor: Any


class _FrameTargets(NamedTuple):
    """The two compare targets matching the fake frames."""

    current: CompareTarget
    supervisor: CompareTarget


def _frame(pairs: list[tuple[bool | None, bool | None]]) -> _FrameResults:
    """Both targets' results, with one scorer's verdicts per row."""
    def frame(verdicts: list[bool | None]) -> Any:
        rows = [
            {
                "inputs": {"question": f"q{i}"},
                "outputs": {"question": f"q{i}", "answer": "a"},
                "genie_result_matches/value": verdict if verdict is not None else float("nan"),
            }
            for i, verdict in enumerate(verdicts)
        ]
        return SimpleNamespace(run_id="r", result_df=pd.DataFrame(rows))

    return _FrameResults(
        current=frame([current for current, _ in pairs]),
        supervisor=frame([supervisor for _, supervisor in pairs]),
    )


def _targets_for_frames() -> _FrameTargets:
    return _FrameTargets(
        current=CompareTarget("current", "c", "id-c", lambda question=None, **f: {}),
        supervisor=CompareTarget("supervisor", "s", "id-s", lambda question=None, **f: {}),
    )


def test_verdict_names_the_better_target() -> None:
    results = _frame([(True, False)] * 12)
    targets = _targets_for_frames()
    report = build_report(
        results.current, results.supervisor, current=targets.current, supervisor=targets.supervisor,
        dataset="d", case_count=12,
    )
    summary = report.scorers[0]
    assert "current agent did better" in summary.verdict
    assert len(report.regressions) == 12
    assert report.small_sample is False


def test_verdict_even_and_informational_not_counted_as_pass() -> None:
    results = _frame([(True, True)] * 2)
    targets = _targets_for_frames()
    report = build_report(
        results.current, results.supervisor, current=targets.current, supervisor=targets.supervisor,
        dataset="d", case_count=2,
    )
    assert "even" in report.scorers[0].verdict


def test_string_assessments_are_informational_not_verdicts() -> None:
    rows = [
        {
            "inputs": {"question": "q"},
            "outputs": {"question": "q", "answer": "a"},
            "genie_outcome_class/value": "answered",
        }
    ]
    result = SimpleNamespace(run_id="r", result_df=pd.DataFrame(rows))
    targets = _targets_for_frames()
    report = build_report(result, result, current=targets.current, supervisor=targets.supervisor,
                          dataset="d", case_count=1)
    tally = report.current.scorers["genie_outcome_class"]
    assert tally.informational == 1
    assert tally.assessed == 0
    assert tally.not_assessed == 0


# ---------------------------------------------------------------------------
# CLI: handoff compare
# ---------------------------------------------------------------------------


def _compare_cli_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                         payload: Any) -> dict[str, Any]:
    from apx_agent import cli

    ws = _supervisor_ws(payload)
    monkeypatch.setattr(cli, "_require_sdk", lambda profile: ws)
    monkeypatch.setattr(cli, "_read_apx_agent_config", lambda path=None: {})
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text("\n".join(json.dumps(row) for row in DATA))
    return {"ws": ws, "dataset": dataset}


def _fake_url_target(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_endpoint_predict_fn(url: str, **kwargs: Any) -> Any:
        def inner(inputs: Any) -> str:
            return "an answer"

        return inner

    monkeypatch.setattr(_handoff_compare, "endpoint_predict_fn", fake_endpoint_predict_fn)


def test_cli_compare_url_target_table_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_mlflow: dict[str, Any],
) -> None:
    harness = _compare_cli_harness(
        monkeypatch, tmp_path,
        payload={
            "output": [
                {"type": "function_call", "genie": {"sql": "SELECT 1", "columns": ["one"],
                                                    "row_count": 1, "space_id": "sp-1"}},
                {"type": "message", "content": [{"text": "sup answer"}]},
            ]
        },
    )
    _fake_url_target(monkeypatch)
    result = CliRunner().invoke(main, [
        "handoff", "compare", str(harness["dataset"]),
        "--supervisor", "sup-1", "--current-url", "https://app.example.com",
        "--no-default-scorers",
    ])
    assert result.exit_code == 0, result.output
    assert "Dataset:" in result.output
    assert "genie_sql_executes" in result.output
    assert "current" in result.output and "supervisor" in result.output
    assert "user me@example.com" in result.output
    assert "the token resolved for --current-url" in result.output
    assert "Summary" in result.output
    assert "Regressions" in result.output
    assert "Small sample" in result.output
    assert "assessed only on the supervisor" in result.output


def test_cli_compare_callable_target_json_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_mlflow: dict[str, Any],
) -> None:
    harness = _compare_cli_harness(monkeypatch, tmp_path, payload={"output": []})
    module = types.ModuleType("fake_current_agent")
    module.answer = lambda question: {
        "answer": "a", "sql": "SELECT 1", "outcome": "answered",
        "columns": ["one"], "row_count": 1,
    }
    monkeypatch.setitem(sys.modules, "fake_current_agent", module)
    result = CliRunner().invoke(main, [
        "handoff", "compare", str(harness["dataset"]),
        "--supervisor", "sup-1", "--current-callable", "fake_current_agent:answer",
        "--no-default-scorers", "--format", "json",
    ])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["current"]["role"] == "current"
    assert report["supervisor"]["role"] == "supervisor"
    assert report["current"]["identity"] == "the local process"
    tally = report["current"]["scorers"]["genie_sql_executes"]
    assert tally["passed"] == 2
    assert report["supervisor"]["scorers"]["genie_sql_executes"]["not_assessed"] == 2
    assert any(tag == ("apx.handoff.role", "supervisor") for tag in fake_mlflow["tags"])


def test_cli_compare_fails_when_the_supervisor_cannot_be_invoked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_mlflow: dict[str, Any],
) -> None:
    harness = _compare_cli_harness(monkeypatch, tmp_path, payload={"output": []})
    harness["ws"].supervisor_agents = SimpleNamespace(
        get_supervisor_agent=lambda name: SimpleNamespace(
            supervisor_agent_id="sup-1", display_name="x", endpoint_name=None,
        ),
    )
    _fake_url_target(monkeypatch)
    result = CliRunner().invoke(main, [
        "handoff", "compare", str(harness["dataset"]),
        "--supervisor", "sup-1", "--current-url", "https://app.example.com",
    ])
    assert result.exit_code == 1
    assert "no serving endpoint" in result.output
    assert "Traceback" not in result.output
    assert fake_mlflow["runs"] == []  # nothing scored


def test_cli_compare_requires_exactly_one_current_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    harness = _compare_cli_harness(monkeypatch, tmp_path, payload={"output": []})
    both = CliRunner().invoke(main, [
        "handoff", "compare", str(harness["dataset"]), "--supervisor", "sup-1",
        "--current-url", "https://app.example.com", "--current-callable", "m:f",
    ])
    assert both.exit_code == 2
    assert "exactly one" in both.output
    neither = CliRunner().invoke(main, [
        "handoff", "compare", str(harness["dataset"]), "--supervisor", "sup-1",
    ])
    assert neither.exit_code == 2
    assert "exactly one" in neither.output


def test_cli_compare_requires_a_supervisor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    harness = _compare_cli_harness(monkeypatch, tmp_path, payload={"output": []})
    result = CliRunner().invoke(main, [
        "handoff", "compare", str(harness["dataset"]),
        "--current-url", "https://app.example.com",
    ])
    assert result.exit_code == 2
    assert "--supervisor is required" in result.output


def test_cli_compare_loads_a_managed_uc_dataset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_mlflow: dict[str, Any],
) -> None:
    _compare_cli_harness(monkeypatch, tmp_path, payload={"output": []})
    _fake_url_target(monkeypatch)

    class FakeUcDataset:
        dataset_id = "ds-uc-1"

        def __iter__(self) -> Any:
            return iter(DATA)

    monkeypatch.setattr(
        "apx_agent._eval_datasets.get_eval_dataset",
        lambda name: FakeUcDataset(),
    )
    result = CliRunner().invoke(main, [
        "handoff", "compare", "main.evals.genie",
        "--supervisor", "sup-1", "--current-url", "https://app.example.com",
        "--no-default-scorers",
    ])
    assert result.exit_code == 0, result.output
    assert any(uri == "ds-uc-1" for _run, _key, uri in fake_mlflow["datasets"])


def test_cli_compare_surfaces_dataset_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _compare_cli_harness(monkeypatch, tmp_path, payload={"output": []})

    def raise_error(name: str) -> Any:
        raise EvalDatasetError("main.evals.genie is not readable: no SELECT grant")

    monkeypatch.setattr("apx_agent._eval_datasets.get_eval_dataset", raise_error)
    result = CliRunner().invoke(main, [
        "handoff", "compare", "main.evals.genie",
        "--supervisor", "sup-1", "--current-url", "https://app.example.com",
    ])
    assert result.exit_code == 1
    assert "no SELECT grant" in result.output
    assert "Traceback" not in result.output


def test_cli_compare_rejects_a_bad_dataset_reference(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _compare_cli_harness(monkeypatch, tmp_path, payload={"output": []})
    result = CliRunner().invoke(main, [
        "handoff", "compare", "missing.jsonl",
        "--supervisor", "sup-1", "--current-url", "https://app.example.com",
    ])
    assert result.exit_code == 2
    assert "neither an existing file nor a catalog.schema.table" in result.output
