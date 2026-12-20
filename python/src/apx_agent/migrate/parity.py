"""Migration parity: compare a source Supervisor Agent with the migrated agent (#1520).

``apx-agent handoff compare --parity`` (alias ``migrate parity``) sends every
case of a dataset to two targets — the source Supervisor Agent serving
endpoint and the migrated apx-agent app or local dev server — and reports
where behavior changed: a per-route table with pass rate and latency, the
regressed / fixed / both-fail counts, and a per-case diff.

Read-only toward the source: comparing only sends the case's turns to the
supervisor's serving endpoint, on the same invocation path
``_handoff_compare.supervisor_predict_fn`` uses, extended to carry the
conversation history so multi-turn cases stay one conversation. Nothing is
ever created, updated or deleted on the source.

Dataset cases are eval records (``inputs``) with optional parity fields:

- ``question`` — one turn, or ``turns`` — the case's turns in order (one of
  the two, not both);
- ``route`` — which route the case exercises (default ``default``);
- ``forbidden`` — substrings that must not appear in the answer;
- ``expected_tools`` — tool names that must be called, read best-effort from
  each target's response payload (Responses-API ``function_call`` items,
  OpenAI-style ``tool_calls``, or any name paired with ``arguments``).

Expectations are checked deterministically, not with a judge: a case passes
for a target when the target answered without error, no forbidden substring
appears in the answer, and every expected tool was called.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import click

from .._eval import _extract_non_stream_text, _resolve_endpoint_token
from .._handoff_compare import (
    HandoffCompareError,
    _load_callable,
    resolve_supervisor_invocation,
)
from .._percentile import _percentile

# How long one case may take against one target, all turns included — the
# same per-request timeout `eval run --endpoint-url` uses.
CASE_TIMEOUT_SECONDS = 300.0

# Hosts a local dev server runs on: no bearer token needed or expected.
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# The route a case without one lands in.
DEFAULT_ROUTE = "default"


@dataclass(frozen=True)
class TurnResult:
    """What one target answered for one turn."""

    answer: str | None
    tools: tuple[str, ...]


@dataclass(frozen=True)
class ParityCase:
    """One dataset record as the parity run reads it."""

    index: int
    route: str
    question: str  # the first turn — the per-case label
    turns: tuple[str, ...]
    forbidden: tuple[str, ...]
    expected_tools: tuple[str, ...]


@dataclass(frozen=True)
class TargetCase:
    """One case as one target answered it."""

    passed: bool
    answer: str | None
    tools: tuple[str, ...]
    latency_ms: int
    failures: tuple[str, ...]  # empty when the case passed


@dataclass(frozen=True)
class CaseResult:
    """One case against both targets, classified."""

    route: str
    question: str
    source: TargetCase
    migrated: TargetCase
    status: str  # pass | regressed | fixed | both_fail


@dataclass(frozen=True)
class RouteSummary:
    """One route's pass rates, latency and behavior-change counts."""

    route: str
    cases: int
    source_pass_rate: float | None
    migrated_pass_rate: float | None
    source_p50_ms: int | None
    source_p95_ms: int | None
    migrated_p50_ms: int | None
    migrated_p95_ms: int | None
    regressed: int
    fixed: int
    both_fail: int


@dataclass(frozen=True)
class ParityReport:
    """What ``handoff compare --parity`` prints."""

    dataset: str
    source_label: str
    migrated_label: str
    case_count: int
    routes: tuple[RouteSummary, ...]
    cases: tuple[CaseResult, ...]
    regressed: int
    fixed: int
    both_fail: int
    both_pass: int


# An invoker asks one target one turn, given the conversation so far, and
# answers with that turn's result. History carries the user turns and the
# target's own answers, so a multi-turn case stays one conversation.
Invoker = Callable[[str, list[dict[str, str]]], TurnResult]


def _parse_case(row: Any, index: int) -> ParityCase:
    """One eval record as a ParityCase; a malformed case is an error, not a skip."""
    inputs = row.get("inputs") if isinstance(row, dict) else None
    if isinstance(inputs, str):
        inputs = {"question": inputs}
    if not isinstance(inputs, dict):
        raise HandoffCompareError(
            f"dataset case {index} carries no inputs — a parity case needs a question or turns."
        )
    question = inputs.get("question")
    turns = inputs.get("turns")
    if isinstance(question, str) and question:
        if turns:
            raise HandoffCompareError(
                f"dataset case {index}: pass either question or turns, not both."
            )
        turns = [question]
    if not isinstance(turns, list) or not turns:
        raise HandoffCompareError(
            f"dataset case {index} carries no question and no turns — "
            "a parity case needs at least one turn."
        )
    if not all(isinstance(turn, str) and turn for turn in turns):
        raise HandoffCompareError(f"dataset case {index}: every turn must be a non-empty string.")
    forbidden = inputs.get("forbidden")
    expected = inputs.get("expected_tools")
    route = inputs.get("route")
    return ParityCase(
        index=index,
        route=route if isinstance(route, str) and route else DEFAULT_ROUTE,
        question=turns[0],
        turns=tuple(turns),
        forbidden=tuple(_str_list(forbidden, index, "forbidden")),
        expected_tools=tuple(_str_list(expected, index, "expected_tools")),
    )


def _str_list(value: Any, index: int, field: str) -> list[str]:
    """The string entries of an expectations list; anything else is an error."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(entry, str) and entry for entry in value):
        raise HandoffCompareError(f"dataset case {index}: {field} must be a list of strings.")
    return value


def _tool_names(payload: Any) -> list[str]:
    """Tool names a response payload exposes, best effort, deduplicated.

    Reads the shapes tool calls take in the wild: OpenAI-style ``tool_calls``
    entries, Responses-API ``function_call`` items, and any dict pairing a
    ``name`` with ``arguments``. A payload carrying none yields an empty
    tuple — a case that expects tools then fails, which is the honest
    verdict rather than a silent pass.
    """
    names: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for call in node.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function")
                name = fn.get("name") if isinstance(fn, dict) else None
                if not isinstance(name, str) or not name:
                    name = call.get("name")
                if isinstance(name, str) and name:
                    names.append(name)
            name = node.get("name")
            kind = node.get("type")
            if (
                isinstance(name, str)
                and name
                and ("arguments" in node or (isinstance(kind, str) and "function_call" in kind))
            ):
                names.append(name)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return list(dict.fromkeys(names))


def _supervisor_invoker(ws: Any, endpoint_name: str) -> Invoker:
    """Ask the source supervisor through its serving endpoint.

    The same invocation path ``_handoff_compare.supervisor_predict_fn`` uses
    — a POST to the endpoint's ``/invocations`` — carrying the case's turns
    and the source's own answers so far. Read-only: only questions and the
    source's own previous answers are ever sent.
    """

    def invoke(turn: str, history: list[dict[str, str]]) -> TurnResult:
        history.append({"role": "user", "content": turn})
        payload = ws.api_client.do(
            "POST",
            f"/serving-endpoints/{endpoint_name}/invocations",
            body={"input": list(history)},
        )
        answer = _extract_non_stream_text(payload)
        history.append({"role": "assistant", "content": answer})
        return TurnResult(answer=answer, tools=tuple(_tool_names(payload)))

    return invoke


def _url_invoker(url: str, *, token: str | None, profile: str | None) -> Invoker:
    """Drive the migrated app or local dev server at ``{url}/invocations``.

    The same endpoint, body and non-stream handling ``eval run
    --endpoint-url`` uses, with the conversation history in ``input``. A
    local dev server is called without a bearer token; a deployed App gets
    the same token-resolution chain as ``--current-url``, resolved before
    the first question so an unresolvable token fails fast.
    """
    headers = {"Content-Type": "application/json"}
    resolved = token if token else os.environ.get("DATABRICKS_TOKEN")
    host = urlsplit(url).hostname
    if resolved is None and host not in _LOCAL_HOSTS:
        resolved = _resolve_endpoint_token(None, profile=profile)
    if resolved is not None:
        headers["Authorization"] = f"Bearer {resolved}"
    endpoint_url = f"{url.rstrip('/')}/invocations"

    def invoke(turn: str, history: list[dict[str, str]]) -> TurnResult:
        import urllib.request  # noqa: PLC0415

        history.append({"role": "user", "content": turn})
        request = urllib.request.Request(
            endpoint_url,
            data=json.dumps({"input": list(history), "stream": False}).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=CASE_TIMEOUT_SECONDS) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        answer = _extract_non_stream_text(payload)
        history.append({"role": "assistant", "content": answer})
        return TurnResult(answer=answer, tools=tuple(_tool_names(payload)))

    return invoke


def _callable_invoker(spec: str) -> Invoker:
    """The migrated agent as ``pkg.module:fn`` — ``fn(turn)`` per turn.

    A callable takes only the turn text, so a multi-turn case runs as
    sequential calls with no shared conversation state. A mapping result may
    carry ``answer`` and tool-call fields, which the expectations read.
    """
    fn = _load_callable(spec)

    def invoke(turn: str, history: list[dict[str, str]]) -> TurnResult:
        history.append({"role": "user", "content": turn})
        result = fn(turn)
        if isinstance(result, dict):
            answer = result.get("answer")
            if not isinstance(answer, str) or not answer:
                answer = (
                    _extract_non_stream_text(result)
                    if isinstance(result.get("output"), list)
                    else None
                )
            return TurnResult(answer=answer, tools=tuple(_tool_names(result)))
        return TurnResult(answer=str(result) if result is not None else None, tools=())

    return invoke


def _run_case(invoke: Invoker, case: ParityCase) -> TargetCase:
    """One case against one target: every turn over one conversation.

    An invocation failure is a failed case with the reason, never a crash —
    the same mapping ``supervisor_predict_fn`` makes for error turns.
    """
    history: list[dict[str, str]] = []
    tools: list[str] = []
    answer: str | None = None
    started = time.perf_counter()
    try:
        for turn in case.turns:
            result = invoke(turn, history)
            answer = result.answer
            tools.extend(name for name in result.tools if name not in tools)
    except Exception as exc:  # noqa: BLE001 — a failed case keeps the run going
        latency_ms = int((time.perf_counter() - started) * 1000)
        return TargetCase(
            passed=False,
            answer=None,
            tools=tuple(tools),
            latency_ms=latency_ms,
            failures=(f"invocation failed: {type(exc).__name__}: {str(exc)[:160]}",),
        )
    latency_ms = int((time.perf_counter() - started) * 1000)
    failures: list[str] = []
    if not answer:
        failures.append("no answer text")
    else:
        lowered = answer.lower()
        failures.extend(
            f"forbidden text present: {piece!r}"
            for piece in case.forbidden
            if piece.lower() in lowered
        )
    missing = [name for name in case.expected_tools if name not in tools]
    if missing:
        failures.append("missing tools: " + ", ".join(missing))
    return TargetCase(
        passed=not failures,
        answer=answer,
        tools=tuple(tools),
        latency_ms=latency_ms,
        failures=tuple(failures),
    )


def _classify(source: TargetCase, migrated: TargetCase) -> str:
    """Where behavior changed: the source passed, the migrated agent must too."""
    if source.passed and migrated.passed:
        return "pass"
    if source.passed:
        return "regressed"
    if migrated.passed:
        return "fixed"
    return "both_fail"


def _route_summaries(results: list[CaseResult]) -> list[RouteSummary]:
    by_route: dict[str, list[CaseResult]] = {}
    for result in results:
        by_route.setdefault(result.route, []).append(result)
    summaries: list[RouteSummary] = []
    for route in sorted(by_route):
        rows = by_route[route]
        count = len(rows)
        summaries.append(
            RouteSummary(
                route=route,
                cases=count,
                source_pass_rate=sum(1 for r in rows if r.source.passed) / count,
                migrated_pass_rate=sum(1 for r in rows if r.migrated.passed) / count,
                source_p50_ms=_percentile([r.source.latency_ms for r in rows], 50),
                source_p95_ms=_percentile([r.source.latency_ms for r in rows], 95),
                migrated_p50_ms=_percentile([r.migrated.latency_ms for r in rows], 50),
                migrated_p95_ms=_percentile([r.migrated.latency_ms for r in rows], 95),
                regressed=sum(1 for r in rows if r.status == "regressed"),
                fixed=sum(1 for r in rows if r.status == "fixed"),
                both_fail=sum(1 for r in rows if r.status == "both_fail"),
            )
        )
    return summaries


def run_parity_compare(
    ws: Any,
    rows: Any,
    *,
    supervisor_id: str,
    dataset: str,
    current_url: str | None = None,
    current_callable: str | None = None,
    token: str | None = None,
    profile: str | None = None,
) -> ParityReport:
    """Compare the source supervisor with the migrated agent on the same cases.

    ``rows`` is the dataset the way ``handoff compare`` loads it: a list of
    eval records, or a managed dataset with ``to_df()``. Each case runs
    against both targets — the source first — one conversation per case.
    Read-only toward the source: only its serving endpoint is invoked.
    """
    if (current_url is None) == (current_callable is None):
        raise HandoffCompareError("Pass exactly one of --current-url or --current-callable.")
    if not isinstance(rows, list):
        rows = rows.to_df().to_dict("records")
    cases = [_parse_case(row, index) for index, row in enumerate(rows, start=1)]
    if not cases:
        raise HandoffCompareError(f"dataset {dataset} holds no cases to compare.")
    invocation = resolve_supervisor_invocation(ws, supervisor_id)
    source_invoke = _supervisor_invoker(ws, invocation.endpoint_name)
    if current_url is not None:
        migrated_invoke: Invoker = _url_invoker(current_url, token=token, profile=profile)
        migrated_label = current_url
    else:
        assert current_callable is not None
        migrated_invoke = _callable_invoker(current_callable)
        migrated_label = current_callable
    results: list[CaseResult] = []
    for case in cases:
        source = _run_case(source_invoke, case)
        migrated = _run_case(migrated_invoke, case)
        results.append(
            CaseResult(
                route=case.route,
                question=case.question,
                source=source,
                migrated=migrated,
                status=_classify(source, migrated),
            )
        )
    return ParityReport(
        dataset=dataset,
        source_label=invocation.display_name or supervisor_id,
        migrated_label=migrated_label,
        case_count=len(results),
        routes=tuple(_route_summaries(results)),
        cases=tuple(results),
        regressed=sum(1 for r in results if r.status == "regressed"),
        fixed=sum(1 for r in results if r.status == "fixed"),
        both_fail=sum(1 for r in results if r.status == "both_fail"),
        both_pass=sum(1 for r in results if r.status == "pass"),
    )


def _pct(rate: float | None) -> str:
    if rate is None:
        return "n/a"
    return f"{rate * 100:.0f}%"


def _ms(value: int | None) -> str:
    return str(value) if value is not None else "n/a"


def _target_line(target: TargetCase) -> str:
    line = f"{'pass' if target.passed else 'FAIL'} · {_ms(target.latency_ms)} ms"
    if target.tools:
        line += " · tools: " + ", ".join(target.tools)
    return line


def _snippet(text: str | None) -> str:
    if not text:
        return "(no answer)"
    if len(text) > 200:
        text = text[:197] + "..."
    return repr(text)


def echo_parity_report(report: ParityReport) -> None:
    """Print the parity report: per-route table, totals, per-case diff."""
    click.echo(
        f"Dataset: {report.dataset} ({report.case_count} cases) — "
        f"source: {report.source_label} | migrated: {report.migrated_label}\n"
    )
    click.echo(
        " | ".join(
            [
                "Route",
                "Cases",
                "Source pass",
                "Migrated pass",
                "Source p50/p95 ms",
                "Migrated p50/p95 ms",
                "Regressed",
                "Fixed",
                "Both fail",
            ]
        )
    )
    rows = list(report.routes) + [
        RouteSummary(
            route="ALL",
            cases=report.case_count,
            source_pass_rate=(report.both_pass + report.regressed) / report.case_count
            if report.case_count
            else None,
            migrated_pass_rate=(report.both_pass + report.fixed) / report.case_count
            if report.case_count
            else None,
            source_p50_ms=_percentile([c.source.latency_ms for c in report.cases], 50),
            source_p95_ms=_percentile([c.source.latency_ms for c in report.cases], 95),
            migrated_p50_ms=_percentile([c.migrated.latency_ms for c in report.cases], 50),
            migrated_p95_ms=_percentile([c.migrated.latency_ms for c in report.cases], 95),
            regressed=report.regressed,
            fixed=report.fixed,
            both_fail=report.both_fail,
        )
    ]
    for row in rows:
        click.echo(
            " | ".join(
                [
                    row.route,
                    str(row.cases),
                    _pct(row.source_pass_rate),
                    _pct(row.migrated_pass_rate),
                    f"{_ms(row.source_p50_ms)} / {_ms(row.source_p95_ms)}",
                    f"{_ms(row.migrated_p50_ms)} / {_ms(row.migrated_p95_ms)}",
                    str(row.regressed),
                    str(row.fixed),
                    str(row.both_fail),
                ]
            )
        )
    click.echo("\nPer-case diff")
    for result in report.cases:
        marker = "pass" if result.status == "pass" else result.status.upper()
        click.echo(f"[{result.route}] {result.question!r} — {marker}")
        if result.status == "pass":
            continue
        click.echo(f"    source  : {_target_line(result.source)}")
        click.echo(f"    migrated: {_target_line(result.migrated)}")
        for failure in result.migrated.failures if result.status == "regressed" else (
            result.source.failures + result.migrated.failures
        ):
            click.echo(f"      - {failure}")
        click.echo(f"    source answer  : {_snippet(result.source.answer)}")
        click.echo(f"    migrated answer: {_snippet(result.migrated.answer)}")
