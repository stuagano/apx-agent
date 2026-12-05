"""Compare the current agent and a supervisor on one eval dataset (#1325).

``apx-agent handoff compare`` scores the same records against two targets —
the current agent (a deployed App or endpoint URL, or any Python callable,
framework-agnostic) and a Databricks supervisor invoked through its serving
endpoint — and prints one side-by-side report: per-scorer pass rates,
latency, outcome classes, not-assessed counts, and the regressions (records
the current agent passed and the supervisor failed, with the question and
each side's SQL and result shape — never row values).

Both runs go through ``mlflow.genai.evaluate`` with the same scorers — the
Genie bundle plus the default bundle — so a scorer that finds no evidence in
a target's answer records nothing, and the report counts it as not assessed,
never as a pass or a fail. Each question is asked once per target in a fresh
invocation, so conversations stay independent. With ``--experiment`` both
runs land in one experiment, tagged ``apx.handoff.role=current|supervisor``
and with the dataset version via ``record_eval_dataset``.
"""

from __future__ import annotations

import importlib
import logging
import math
from dataclasses import dataclass
from typing import Any, Callable

from ._eval import _extract_question, endpoint_predict_fn
from ._eval_sweep import _percentile

logger = logging.getLogger(__name__)

# A per-scorer pass rate over fewer assessed rows than this is directional,
# not a conclusion. Reported as the small-sample flag.
MIN_CONCLUSIVE_SAMPLE = 10

# Attribute names as constants: the no-getattr-literal lint bans literal
# attribute names in new files.
_A_ENDPOINT_NAME = "endpoint_name"
_A_DISPLAY_NAME = "display_name"
_A_STATE = "state"
_A_READY = "ready"
_A_VALUE = "value"
_A_USER_NAME = "user_name"
_A_TRACE = "trace"
_A_INFO = "info"
_A_EXECUTION_DURATION = "execution_duration"
_A_RUN_ID = "run_id"


class HandoffCompareError(RuntimeError):
    """A compare step cannot run; the message names what to fix."""


@dataclass(frozen=True)
class SupervisorInvocation:
    """The verified invocation path for a supervisor: its serving endpoint."""

    supervisor_id: str
    display_name: str | None
    endpoint_name: str


@dataclass(frozen=True)
class CompareTarget:
    """One side of the comparison: a predict function and who it runs as."""

    role: str  # "current" | "supervisor"
    label: str
    identity: str
    predict: Callable[..., Any]


@dataclass(frozen=True)
class ScorerTally:
    """One scorer's verdicts on one target."""

    passed: int = 0
    failed: int = 0
    informational: int = 0  # non-boolean assessments (e.g. a bare outcome class)
    not_assessed: int = 0

    @property
    def assessed(self) -> int:
        """Rows with a pass/fail verdict — the pass-rate denominator."""
        return self.passed + self.failed

    @property
    def rate(self) -> float | None:
        if self.assessed == 0:
            return None
        return self.passed / self.assessed


@dataclass(frozen=True)
class RowOutcome:
    """One dataset record as one target answered it."""

    question: str
    verdicts: dict[str, bool | None]  # scorer -> pass/fail/None (not assessed)
    sql: str | None
    columns: tuple[str, ...]
    row_count: int | None
    outcome: str | None
    answer: str | None


@dataclass(frozen=True)
class TargetSummary:
    """One target's side of the report."""

    role: str
    label: str
    identity: str
    case_count: int
    scorers: dict[str, ScorerTally]
    outcome_counts: dict[str, int]
    latency_p50_ms: int | None
    latency_p95_ms: int | None
    latency_cases: int
    run_id: str | None
    rows: tuple[RowOutcome, ...]


@dataclass(frozen=True)
class ScorerSummary:
    """One scorer compared across the two targets, with a plain verdict."""

    name: str
    current: ScorerTally
    supervisor: ScorerTally
    verdict: str
    small_sample: bool


@dataclass(frozen=True)
class Regression:
    """A record the current agent passed and the supervisor failed."""

    question: str
    scorers: tuple[str, ...]  # the scorers that regressed on this record
    current_sql: str | None
    current_columns: tuple[str, ...]
    current_row_count: int | None
    current_outcome: str | None
    supervisor_sql: str | None
    supervisor_columns: tuple[str, ...]
    supervisor_row_count: int | None
    supervisor_outcome: str | None


@dataclass(frozen=True)
class CompareReport:
    """The side-by-side comparison ``handoff compare`` prints."""

    dataset: str
    case_count: int
    current: TargetSummary
    supervisor: TargetSummary
    scorers: tuple[ScorerSummary, ...]
    regressions: tuple[Regression, ...]
    small_sample: bool


# ---------------------------------------------------------------------------
# Predict functions for the three target kinds
# ---------------------------------------------------------------------------


def resolve_supervisor_invocation(ws: Any, supervisor_id: str) -> SupervisorInvocation:
    """Resolve and verify the supervisor's invocation path from its record.

    The supervisor record names its serving endpoint; the endpoint must be
    readable and ready. Anything else fails here, before a single question
    is scored — a supervisor that cannot be invoked is an error, not a zero
    score.
    """
    name = (
        supervisor_id
        if supervisor_id.startswith("supervisor-agents/")
        else f"supervisor-agents/{supervisor_id}"
    )
    try:
        record = ws.supervisor_agents.get_supervisor_agent(name=name)
    except Exception as exc:  # noqa: BLE001 — any read failure is reported the same way
        raise HandoffCompareError(
            f"supervisor {supervisor_id} could not be read "
            f"({type(exc).__name__}: {str(exc)[:160]}). Check the ID and your permissions."
        ) from exc
    endpoint = getattr(record, _A_ENDPOINT_NAME, None)
    display = getattr(record, _A_DISPLAY_NAME, None)
    if not isinstance(endpoint, str) or not endpoint:
        raise HandoffCompareError(
            f"supervisor {supervisor_id} "
            f"({display if isinstance(display, str) else 'unnamed'}) has no serving endpoint "
            "on its record, so it cannot be invoked from the CLI. Create it with "
            "`apx-agent handoff generate --create` and let the endpoint finish starting."
        )
    try:
        ep = ws.serving_endpoints.get(endpoint)
    except Exception as exc:  # noqa: BLE001
        raise HandoffCompareError(
            f"the supervisor's endpoint {endpoint} could not be read "
            f"({type(exc).__name__}: {str(exc)[:160]}); it cannot be invoked from the CLI."
        ) from exc
    state = getattr(getattr(ep, _A_STATE, None), _A_READY, None)
    ready = getattr(state, _A_VALUE, state)
    if ready is not None and str(ready) != "READY":
        raise HandoffCompareError(
            f"the supervisor's endpoint {endpoint} is {ready}, not READY; "
            "wait for it to start and retry."
        )
    return SupervisorInvocation(
        supervisor_id=supervisor_id,
        display_name=display if isinstance(display, str) and display else None,
        endpoint_name=endpoint,
    )


def _evidence_from_payload(payload: Any) -> dict[str, Any]:
    """Best-effort Genie evidence from a supervisor invocation response.

    A supervisor's Genie calls carry no ``apx.genie.*`` tags, so the scorers
    can only read what the response itself carries. When it carries nothing,
    the Genie scorers return "not assessed" — the report counts it, never
    passes or fails it.
    """
    found: dict[str, Any] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            sql = node.get("sql")
            if isinstance(sql, str) and sql and "sql" not in found:
                found["sql"] = sql
            columns = node.get("columns")
            if (
                isinstance(columns, list)
                and columns
                and all(isinstance(c, str) for c in columns)
                and "columns" not in found
            ):
                found["columns"] = list(columns)
            row_count = node.get("row_count")
            if isinstance(row_count, int) and not isinstance(row_count, bool) and "row_count" not in found:
                found["row_count"] = row_count
            space_id = node.get("space_id")
            if isinstance(space_id, str) and space_id and "space_id" not in found:
                found["space_id"] = space_id
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    if "sql" in found:
        found["outcome"] = "answered"
    return found


def supervisor_predict_fn(ws: Any, endpoint_name: str) -> Callable[..., dict[str, Any]]:
    """Ask the supervisor through its serving endpoint, one question per call.

    Each call is a fresh invocation — a new conversation, so dataset records
    stay independent. The output dict is the scorer-facing shape: the answer
    plus whatever Genie evidence the response carried.
    """
    from ._eval import _extract_non_stream_text  # noqa: PLC0415

    def predict(question: Any = None, **fields: Any) -> dict[str, Any]:
        text = question if isinstance(question, str) and question else _extract_question(fields)
        try:
            payload = ws.api_client.do(
                "POST",
                f"/serving-endpoints/{endpoint_name}/invocations",
                body={"input": [{"role": "user", "content": text}]},
            )
        except Exception as exc:  # noqa: BLE001 — an invocation failure is an error turn, not a crash
            return {
                "question": text,
                "answer": None,
                "outcome": "error",
                "error": f"{type(exc).__name__}: {str(exc)[:160]}",
            }
        outputs: dict[str, Any] = {"question": text, "answer": _extract_non_stream_text(payload)}
        outputs.update(_evidence_from_payload(payload))
        return outputs

    return predict


def url_predict_fn(url: str, *, token: str | None = None, profile: str | None = None) -> Callable[..., dict[str, Any]]:
    """Drive a deployed App / endpoint URL with ``eval run --endpoint-url`` semantics.

    Token resolution is the same fallback chain (explicit token,
    ``DATABRICKS_TOKEN``, ``databricks auth token --profile``); it runs here,
    before the first question, so an unresolvable token fails fast. The URL
    target's plain-text answer carries no Genie evidence — the Genie scorers
    assess it from the run trace when the deployed agent stamps
    ``apx.genie.*`` spans into the scored experiment, and report not
    assessed otherwise.
    """
    inner = endpoint_predict_fn(url, token=token, profile=profile)

    def predict(question: Any = None, **fields: Any) -> dict[str, Any]:
        text = question if isinstance(question, str) and question else _extract_question(fields)
        return {"question": text, "answer": inner({"question": text})}

    return predict


def _load_callable(spec: str) -> Callable[[str], Any]:
    """``pkg.module:fn`` — the current agent as a plain Python callable."""
    module_name, sep, fn_name = spec.partition(":")
    if not sep or not module_name or not fn_name:
        raise HandoffCompareError(
            f"--current-callable must be a 'pkg.module:fn' spec, got {spec!r}."
        )
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001
        raise HandoffCompareError(
            f"could not import {module_name!r} for --current-callable: "
            f"{type(exc).__name__}: {str(exc)[:160]}"
        ) from exc
    fn = getattr(module, fn_name, None)
    if not callable(fn):
        raise HandoffCompareError(f"{spec!r} does not resolve to a callable.")
    return fn


def callable_predict_fn(spec: str) -> Callable[..., dict[str, Any]]:
    """The current agent as ``fn(question)``, any framework, no adapter.

    The callable takes the question and returns text or a mapping. A mapping
    may carry the scorer-facing Genie fields (``sql``, ``outcome``,
    ``columns``, ``row_count``, ``space_id``, ``answer``) — that is how a
    non-apx agent makes its Genie turns assessable.
    """
    fn = _load_callable(spec)

    def predict(question: Any = None, **fields: Any) -> dict[str, Any]:
        text = question if isinstance(question, str) and question else _extract_question(fields)
        result = fn(text)
        if isinstance(result, dict):
            outputs = dict(result)
            outputs.setdefault("question", text)
            return outputs
        return {"question": text, "answer": str(result) if result is not None else None}

    return predict


def calling_user_identity(ws: Any) -> str:
    """The identity the workspace client invokes as, for the report header."""
    try:
        name = getattr(ws.current_user.me(), _A_USER_NAME, None)
    except Exception:  # noqa: BLE001 — unresolvable identity is reported, not hidden
        return "the workspace client identity (unresolved)"
    if isinstance(name, str) and name:
        return f"user {name}"
    return "the workspace client identity (unresolved)"


# ---------------------------------------------------------------------------
# Running the two evaluations
# ---------------------------------------------------------------------------


def _evaluate_role(
    mlflow: Any,
    target: CompareTarget,
    data: Any,
    scorers: list[Any],
    *,
    experiment: str | None,
    dataset_key: str | None,
    dataset_uri: str | None,
) -> Any:
    """One ``mlflow.genai.evaluate`` run for one target, tagged with its role.

    The active-run pattern mirrors ``_eval._evaluate_versioned``: the role
    tag lands on the eval run itself. The dataset version is recorded the
    way every ``eval run`` records it.
    """
    if experiment:
        mlflow.set_experiment(experiment)
    run = mlflow.start_run()
    try:
        mlflow.set_tag("apx.handoff.role", target.role)
        result = mlflow.genai.evaluate(data=data, predict_fn=target.predict, scorers=scorers)
    finally:
        mlflow.end_run()
    run_id = getattr(result, _A_RUN_ID, None)
    if not isinstance(run_id, str) or not run_id:
        run_id = run.info.run_id
    if dataset_key is not None and dataset_uri is not None:
        from ._eval_datasets import record_eval_dataset  # noqa: PLC0415

        record_eval_dataset(run_id, key=dataset_key, uri=dataset_uri)
    return result


# ---------------------------------------------------------------------------
# Reading the results back
# ---------------------------------------------------------------------------


def _is_na(value: Any) -> bool:
    return value is None or (isinstance(value, float) and math.isnan(value))


def _verdict(value: Any) -> bool | None:
    """True/False for a boolean assessment; None for anything else."""
    if _is_na(value):
        return None
    if isinstance(value, bool) or type(value).__name__ == "bool_":
        return bool(value)
    return None


def _trace_duration_ms(value: Any) -> int | None:
    """Execution duration from a result_df trace cell (object or JSON string)."""
    if _is_na(value):
        return None
    trace = value
    if isinstance(trace, str):
        try:
            from mlflow.entities import Trace  # noqa: PLC0415

            trace = Trace.from_json(trace)
        except Exception:  # noqa: BLE001 — an unparseable cell is no telemetry
            return None
    try:
        info = getattr(trace, _A_INFO)
        duration = getattr(info, _A_EXECUTION_DURATION)
    except AttributeError:
        return None
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration):
        return None
    return int(duration)


def _row_outcome(row: Any, scorer_names: list[str]) -> RowOutcome:
    """One result_df row as a RowOutcome (question, verdicts, evidence)."""
    inputs = row.get("inputs")
    outputs = row.get("outputs")
    question = _extract_question(inputs) if not _is_na(inputs) else "(unknown question)"
    verdicts = {name: _verdict(row.get(f"{name}/value")) for name in scorer_names}
    sql: str | None = None
    columns: list[str] = []
    row_count: int | None = None
    outcome: str | None = None
    answer: str | None = None
    if isinstance(outputs, dict):
        raw_sql = outputs.get("sql")
        sql = raw_sql if isinstance(raw_sql, str) and raw_sql else None
        raw_columns = outputs.get("columns")
        if isinstance(raw_columns, list):
            columns = [c for c in raw_columns if isinstance(c, str)]
        raw_count = outputs.get("row_count")
        if isinstance(raw_count, int) and not isinstance(raw_count, bool):
            row_count = raw_count
        raw_outcome = outputs.get("outcome")
        outcome = raw_outcome if isinstance(raw_outcome, str) and raw_outcome else None
        raw_answer = outputs.get("answer")
        answer = raw_answer if isinstance(raw_answer, str) and raw_answer else None
    elif isinstance(outputs, str) and outputs:
        answer = outputs
    return RowOutcome(
        question=question,
        verdicts=verdicts,
        sql=sql,
        columns=tuple(columns),
        row_count=row_count,
        outcome=outcome,
        answer=answer,
    )


def _summarize_result(result: Any, target: CompareTarget, case_count: int) -> TargetSummary:
    """Per-scorer tallies, outcome classes and latency for one target's run."""
    frame = getattr(result, "result_df", None)
    run_id = getattr(result, _A_RUN_ID, None)
    if frame is None:
        return TargetSummary(
            role=target.role, label=target.label, identity=target.identity,
            case_count=case_count, scorers={}, outcome_counts={},
            latency_p50_ms=None, latency_p95_ms=None, latency_cases=0,
            run_id=run_id if isinstance(run_id, str) else None, rows=(),
        )
    scorer_names = [
        column[: -len("/value")]
        for column in frame.columns
        if isinstance(column, str) and column.endswith("/value")
    ]
    rows: list[RowOutcome] = []
    tallies: dict[str, dict[str, int]] = {
        name: {"passed": 0, "failed": 0, "informational": 0, "not_assessed": 0}
        for name in scorer_names
    }
    outcome_counts: dict[str, int] = {}
    durations: list[int] = []
    for _, row in frame.iterrows():
        outcome = _row_outcome(row, scorer_names)
        rows.append(outcome)
        for name, verdict in outcome.verdicts.items():
            raw = row.get(f"{name}/value")
            if verdict is True:
                tallies[name]["passed"] += 1
            elif verdict is False:
                tallies[name]["failed"] += 1
            elif _is_na(raw):
                tallies[name]["not_assessed"] += 1
            else:
                tallies[name]["informational"] += 1
        outcome_key = outcome.outcome if outcome.outcome is not None else "unknown"
        outcome_counts[outcome_key] = outcome_counts.get(outcome_key, 0) + 1
        duration = _trace_duration_ms(row.get(_A_TRACE))
        if duration is not None:
            durations.append(duration)
    durations.sort()
    return TargetSummary(
        role=target.role,
        label=target.label,
        identity=target.identity,
        case_count=len(rows),
        scorers={name: ScorerTally(**counts) for name, counts in tallies.items()},
        outcome_counts=outcome_counts,
        latency_p50_ms=_percentile(durations, 50),
        latency_p95_ms=_percentile(durations, 95),
        latency_cases=len(durations),
        run_id=run_id if isinstance(run_id, str) else None,
        rows=tuple(rows),
    )


def _scorer_summary(name: str, current: ScorerTally, supervisor: ScorerTally) -> ScorerSummary:
    """The plain verdict line for one scorer."""
    small = any(
        0 < tally.assessed < MIN_CONCLUSIVE_SAMPLE for tally in (current, supervisor)
    )
    if current.rate is None and supervisor.rate is None:
        verdict = "not assessed on either target — cannot compare"
    elif supervisor.rate is None:
        verdict = (
            f"assessed only on the current agent ({current.passed}/{current.assessed} passed) — "
            "the supervisor carried no evidence; cannot compare"
        )
    elif current.rate is None:
        verdict = (
            f"assessed only on the supervisor ({supervisor.passed}/{supervisor.assessed} passed) — "
            "the current agent carried no evidence; cannot compare"
        )
    elif supervisor.rate > current.rate:
        verdict = f"supervisor did better ({_pct(supervisor.rate)} vs {_pct(current.rate)})"
    elif current.rate > supervisor.rate:
        verdict = f"current agent did better ({_pct(current.rate)} vs {_pct(supervisor.rate)})"
    else:
        verdict = f"even ({_pct(current.rate)} each)"
    if small:
        verdict += " — small sample, directional only"
    return ScorerSummary(name, current, supervisor, verdict, small)


def _pct(rate: float | None) -> str:
    if rate is None:
        return "n/a"
    return f"{rate * 100:.0f}%"


def _regressions(current: TargetSummary, supervisor: TargetSummary) -> list[Regression]:
    """Records the current agent passed (a scorer True) and the supervisor failed (False).

    Rows pair by question text; a record whose supervisor side is missing or
    merely not assessed is not a regression — not-assessed is counted on the
    scorer tallies, never read as a failure.
    """
    by_question: dict[str, RowOutcome] = {}
    for row in supervisor.rows:
        if row.question not in by_question:
            by_question[row.question] = row
    found: list[Regression] = []
    for row in current.rows:
        other = by_question.get(row.question)
        if other is None:
            continue
        regressed = sorted(
            name
            for name, verdict in row.verdicts.items()
            if verdict is True and other.verdicts.get(name) is False
        )
        if not regressed:
            continue
        found.append(
            Regression(
                question=row.question,
                scorers=tuple(regressed),
                current_sql=row.sql,
                current_columns=row.columns,
                current_row_count=row.row_count,
                current_outcome=row.outcome,
                supervisor_sql=other.sql,
                supervisor_columns=other.columns,
                supervisor_row_count=other.row_count,
                supervisor_outcome=other.outcome,
            )
        )
    return found


def build_report(
    current_result: Any,
    supervisor_result: Any,
    *,
    current: CompareTarget,
    supervisor: CompareTarget,
    dataset: str,
    case_count: int,
) -> CompareReport:
    """The side-by-side report from the two eval results."""
    current_summary = _summarize_result(current_result, current, case_count)
    supervisor_summary = _summarize_result(supervisor_result, supervisor, case_count)
    scorer_names = sorted(
        set(current_summary.scorers) | set(supervisor_summary.scorers)
    )
    summaries = tuple(
        _scorer_summary(
            name,
            current_summary.scorers.get(name, ScorerTally()),
            supervisor_summary.scorers.get(name, ScorerTally()),
        )
        for name in scorer_names
    )
    regressions = _regressions(current_summary, supervisor_summary)
    return CompareReport(
        dataset=dataset,
        case_count=max(current_summary.case_count, supervisor_summary.case_count, case_count),
        current=current_summary,
        supervisor=supervisor_summary,
        scorers=summaries,
        regressions=tuple(regressions),
        small_sample=any(summary.small_sample for summary in summaries),
    )


def run_handoff_compare(
    *,
    data: Any,
    dataset: str,
    dataset_uri: str | None,
    case_count: int,
    current: CompareTarget,
    supervisor: CompareTarget,
    scorers: list[Any],
    experiment: str | None,
) -> CompareReport:
    """Score both targets on the same records and build the report.

    Identical records, independent conversations, the same scorers. Each
    target's run is tagged ``apx.handoff.role`` and, when a dataset is
    named, with the dataset version it scored.
    """
    try:
        import mlflow
    except ImportError as e:
        raise HandoffCompareError(
            "handoff compare requires mlflow. Install with: pip install 'apx-agent[eval]'"
        ) from e

    results: dict[str, Any] = {}
    for target in (current, supervisor):
        results[target.role] = _evaluate_role(
            mlflow, target, data, scorers,
            experiment=experiment, dataset_key=dataset, dataset_uri=dataset_uri,
        )
    return build_report(
        results["current"], results["supervisor"],
        current=current, supervisor=supervisor, dataset=dataset, case_count=case_count,
    )
