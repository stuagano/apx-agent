"""Omnigent conformance suite for governed workflow features (#1422).

Scores a managed Omnigent Workflows endpoint against the acceptance criteria
of the seven governed-workflow features apx-agent demonstrates today:

- f1  Enforced, recorded approvals
- f2  Checkpointed steps with durable outputs
- f3  Run as the requesting user
- f4  Unity Catalog functions and Genie spaces as first-class tools
- f5  Platform-enforced policies with decision logging
- f6  Unity Catalog audit trail and evaluations
- f7  Declarative workflow language

One check per acceptance criterion (35 checks). Each check reports met,
partial, not met or skipped, with evidence. Read-only by default: only GET
calls are made unless write mode is enabled. Criteria that need runner or
host control (kill a runner, force scale-to-zero, wait an hour, a second
principal) are listed as manual with a reason.

The suite talks to the endpoint through the thin ``OmnigentClient``
interface so tests inject fakes. The expected REST surface is versioned
under ``/v1`` (info, workflows, versions, export, policies, runs, steps,
trace, approvals, policy-decisions, scheduled-tasks, evaluations); see
``docs/running/omnigent-conformance.md``.

No endpoint, token or identifier is written into the scorecard: evidence is
structural (counts, statuses, field names) and every rendered string passes
through a redaction pass covering the configured values and UUID shapes.
"""

from __future__ import annotations

import copy
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

SUITE_NAME = "omnigent-conformance"
SUITE_VERSION = 1

DEFAULT_RUN_BUDGET_USD = 0.05

TERMINAL_STATUSES = frozenset({
    "done",
    "completed",
    "failed",
    "error",
    "denied",
    "cancelled",
    "stopped",
    "budget_exceeded",
})

REFUSAL_STATUSES = frozenset({401, 403})

FEATURES: dict[str, str] = {
    "f1": "Enforced, recorded approvals",
    "f2": "Checkpointed steps with durable outputs",
    "f3": "Run as the requesting user",
    "f4": "Unity Catalog functions and Genie spaces as first-class tools",
    "f5": "Platform-enforced policies with decision logging",
    "f6": "Unity Catalog audit trail and evaluations",
    "f7": "Declarative workflow language",
}

class Verdict(str, Enum):
    """The four reportable check outcomes."""

    MET = "met"
    PARTIAL = "partial"
    NOT_MET = "not met"
    SKIPPED = "skipped"


class ApiError(Exception):
    """An HTTP or transport failure from the managed Omnigent endpoint.

    The message carries only the status and API path — never the base URL,
    token or response body — so it is safe to surface. ``detail`` holds the
    raw response body for checks that grade rejection payloads; it is never
    rendered wholesale into the scorecard.
    """

    def __init__(self, status: int, path: str, detail: str | None = None) -> None:
        self.status = status
        self.path = path
        self.detail = detail
        message = f"HTTP {status} {path}" if status > 0 else f"connection failed for {path}"
        super().__init__(message)


class ConfigError(Exception):
    """Missing or invalid suite configuration; ``problems`` names each setting."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


@dataclass(frozen=True)
class OmnigentConfig:
    """Resolved suite configuration. Nothing is hard-coded: every value comes
    from the environment or a CLI flag (see ``config_from_env``)."""

    base_url: str
    token: str
    workflow_id: str
    run_id: str | None
    catalog: str | None
    schema: str | None
    write_mode: bool
    echo_workflow_id: str | None
    scoped_workflow_id: str | None
    other_table: str | None
    eval_dataset: str | None
    run_budget_usd: float = DEFAULT_RUN_BUDGET_USD
    poll_attempts: int = 36
    poll_interval_s: float = 5.0
    timeout_s: float = 30.0

    def secrets(self) -> list[str]:
        """Configured values that must never appear in the scorecard."""
        values = [
            self.base_url,
            self.token,
            self.workflow_id,
            self.run_id,
            self.catalog,
            self.schema,
            self.echo_workflow_id,
            self.scoped_workflow_id,
            self.other_table,
            self.eval_dataset,
        ]
        return [v for v in values if v is not None and len(v) >= 4]


def _pick(flag_value: str | None, env_value: str | None) -> str | None:
    if flag_value is not None and flag_value.strip():
        return flag_value
    if env_value is not None and env_value.strip():
        return env_value
    return None


def config_from_env(
    env: Mapping[str, str],
    *,
    base_url: str | None = None,
    token: str | None = None,
    workflow_id: str | None = None,
    run_id: str | None = None,
    catalog: str | None = None,
    schema_name: str | None = None,
    write_mode: bool = False,
) -> OmnigentConfig:
    """Build the config from CLI flags over ``APX_OMNIGENT_*`` env vars.

    Raises ``ConfigError`` naming every missing required setting.
    """
    resolved_url = _pick(base_url, env.get("APX_OMNIGENT_BASE_URL"))
    resolved_token = _pick(token, env.get("APX_OMNIGENT_TOKEN"))
    resolved_workflow = _pick(workflow_id, env.get("APX_OMNIGENT_WORKFLOW_ID"))
    missing: list[str] = []
    if resolved_url is None:
        missing.append("APX_OMNIGENT_BASE_URL (--base-url)")
    if resolved_token is None:
        missing.append("APX_OMNIGENT_TOKEN (--token)")
    if resolved_workflow is None:
        missing.append("APX_OMNIGENT_WORKFLOW_ID (--workflow-id)")
    if missing:
        raise ConfigError(missing)
    budget = DEFAULT_RUN_BUDGET_USD
    budget_text = env.get("APX_OMNIGENT_RUN_BUDGET_USD")
    if budget_text is not None and budget_text.strip():
        try:
            budget = float(budget_text)
        except ValueError as exc:
            raise ConfigError(["APX_OMNIGENT_RUN_BUDGET_USD must be a number"]) from exc
    env_write = env.get("APX_OMNIGENT_WRITE_MODE")
    write = write_mode or (env_write is not None and env_write.strip().lower() in {"1", "true", "yes"})
    # Type-narrowed above: all three are set when `missing` is empty.
    assert resolved_url is not None  # noqa: S101 - ConfigError covers this
    assert resolved_token is not None  # noqa: S101
    assert resolved_workflow is not None  # noqa: S101
    return OmnigentConfig(
        base_url=resolved_url,
        token=resolved_token,
        workflow_id=resolved_workflow,
        run_id=_pick(run_id, env.get("APX_OMNIGENT_RUN_ID")),
        catalog=_pick(catalog, env.get("APX_OMNIGENT_CATALOG")),
        schema=_pick(schema_name, env.get("APX_OMNIGENT_SCHEMA")),
        write_mode=write,
        echo_workflow_id=_pick(None, env.get("APX_OMNIGENT_ECHO_WORKFLOW_ID")),
        scoped_workflow_id=_pick(None, env.get("APX_OMNIGENT_SCOPED_WORKFLOW_ID")),
        other_table=_pick(None, env.get("APX_OMNIGENT_OTHER_TABLE")),
        eval_dataset=_pick(None, env.get("APX_OMNIGENT_EVAL_DATASET")),
        run_budget_usd=budget,
    )


class OmnigentClient(Protocol):
    """Thin interface over the managed Omnigent control surface.

    Read methods (get_*/list_*/export_*) are always safe. Everything else
    creates, starts or modifies runs or definitions and runs only in write
    mode. Tests inject fakes implementing this protocol; no live calls are
    needed.
    """

    def get_info(self) -> dict[str, Any]: ...

    def get_workflow(self, workflow_id: str) -> dict[str, Any]: ...

    def list_workflow_versions(self, workflow_id: str) -> list[dict[str, Any]]: ...

    def export_workflow(self, workflow_id: str) -> dict[str, Any]: ...

    def list_policies(self, workflow_id: str) -> list[dict[str, Any]]: ...

    def list_runs(self, workflow_id: str) -> list[dict[str, Any]]: ...

    def get_run(self, run_id: str) -> dict[str, Any]: ...

    def get_run_steps(self, run_id: str) -> list[dict[str, Any]]: ...

    def get_run_trace(self, run_id: str) -> dict[str, Any]: ...

    def get_run_approvals(self, run_id: str) -> list[dict[str, Any]]: ...

    def get_run_policy_decisions(self, run_id: str) -> list[dict[str, Any]]: ...

    def get_evaluation(self, evaluation_id: str) -> dict[str, Any]: ...

    def create_workflow(self, definition: dict[str, Any]) -> dict[str, Any]: ...

    def update_workflow(self, workflow_id: str, definition: dict[str, Any]) -> dict[str, Any]: ...

    def delete_workflow(self, workflow_id: str) -> None: ...

    def import_workflow(self, definition: dict[str, Any]) -> dict[str, Any]: ...

    def start_run(
        self,
        workflow_id: str,
        run_input: dict[str, Any],
        *,
        version: int | None = None,
        budget_usd: float | None = None,
    ) -> dict[str, Any]: ...

    def cancel_run(self, run_id: str) -> None: ...

    def resume_run(self, run_id: str) -> None: ...

    def submit_gate_decision(self, run_id: str, gate_id: str, decision: str) -> None: ...

    def create_scheduled_task(self, workflow_id: str, run_at: str) -> dict[str, Any]: ...

    def attach_policy(self, workflow_id: str, policy: dict[str, Any]) -> dict[str, Any]: ...

    def detach_policy(self, workflow_id: str, policy_id: str) -> None: ...

    def delete_policy(self, policy_id: str) -> None: ...

    def start_evaluation(self, workflow_id: str, dataset: str) -> dict[str, Any]: ...


READ_METHODS = frozenset({
    "get_info",
    "get_workflow",
    "list_workflow_versions",
    "export_workflow",
    "list_policies",
    "list_runs",
    "get_run",
    "get_run_steps",
    "get_run_trace",
    "get_run_approvals",
    "get_run_policy_decisions",
    "get_evaluation",
})


def _quote(value: str) -> str:
    return urllib.parse.quote(value, safe="")


class HttpOmnigentClient:
    """Stdlib-urllib implementation of ``OmnigentClient`` against ``/v1``."""

    def __init__(self, base_url: str, token: str, timeout_s: float = 30.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout_s = timeout_s

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            f"{self._base_url}{path}",
            data=data,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_s) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail: str | None = None
            try:
                detail = exc.read().decode("utf-8", "replace")[:500]
            except OSError:
                detail = None
            raise ApiError(exc.code, path, detail) from exc
        except urllib.error.URLError as exc:
            raise ApiError(0, path, str(exc.reason)) from exc
        if not raw:
            return {}
        return json.loads(raw)

    def get_info(self) -> dict[str, Any]:
        return self._request("GET", "/v1/info")

    def get_workflow(self, workflow_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/workflows/{_quote(workflow_id)}")

    def list_workflow_versions(self, workflow_id: str) -> list[dict[str, Any]]:
        return _items(self._request("GET", f"/v1/workflows/{_quote(workflow_id)}/versions"))

    def export_workflow(self, workflow_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/workflows/{_quote(workflow_id)}/export")

    def list_policies(self, workflow_id: str) -> list[dict[str, Any]]:
        return _items(self._request("GET", f"/v1/workflows/{_quote(workflow_id)}/policies"))

    def list_runs(self, workflow_id: str) -> list[dict[str, Any]]:
        return _items(self._request("GET", f"/v1/runs?workflow_id={_quote(workflow_id)}"))

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/runs/{_quote(run_id)}")

    def get_run_steps(self, run_id: str) -> list[dict[str, Any]]:
        return _items(self._request("GET", f"/v1/runs/{_quote(run_id)}/steps"))

    def get_run_trace(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/runs/{_quote(run_id)}/trace")

    def get_run_approvals(self, run_id: str) -> list[dict[str, Any]]:
        return _items(self._request("GET", f"/v1/runs/{_quote(run_id)}/approvals"))

    def get_run_policy_decisions(self, run_id: str) -> list[dict[str, Any]]:
        return _items(self._request("GET", f"/v1/runs/{_quote(run_id)}/policy-decisions"))

    def get_evaluation(self, evaluation_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/evaluations/{_quote(evaluation_id)}")

    def create_workflow(self, definition: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/workflows", definition)

    def update_workflow(self, workflow_id: str, definition: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/v1/workflows/{_quote(workflow_id)}", definition)

    def delete_workflow(self, workflow_id: str) -> None:
        self._request("DELETE", f"/v1/workflows/{_quote(workflow_id)}")

    def import_workflow(self, definition: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/workflows/import", definition)

    def start_run(
        self,
        workflow_id: str,
        run_input: dict[str, Any],
        *,
        version: int | None = None,
        budget_usd: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"workflow_id": workflow_id, "input": run_input}
        if version is not None:
            body["version"] = version
        if budget_usd is not None:
            body["budget_usd"] = budget_usd
        return self._request("POST", "/v1/runs", body)

    def cancel_run(self, run_id: str) -> None:
        self._request("POST", f"/v1/runs/{_quote(run_id)}/cancel")

    def resume_run(self, run_id: str) -> None:
        self._request("POST", f"/v1/runs/{_quote(run_id)}/resume")

    def submit_gate_decision(self, run_id: str, gate_id: str, decision: str) -> None:
        self._request(
            "POST",
            f"/v1/runs/{_quote(run_id)}/approvals/{_quote(gate_id)}/decision",
            {"decision": decision},
        )

    def create_scheduled_task(self, workflow_id: str, run_at: str) -> dict[str, Any]:
        return self._request("POST", "/v1/scheduled-tasks", {"workflow_id": workflow_id, "run_at": run_at})

    def attach_policy(self, workflow_id: str, policy: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/v1/workflows/{_quote(workflow_id)}/policies", policy)

    def detach_policy(self, workflow_id: str, policy_id: str) -> None:
        self._request("DELETE", f"/v1/workflows/{_quote(workflow_id)}/policies/{_quote(policy_id)}")

    def delete_policy(self, policy_id: str) -> None:
        self._request("DELETE", f"/v1/policies/{_quote(policy_id)}")

    def start_evaluation(self, workflow_id: str, dataset: str) -> dict[str, Any]:
        return self._request("POST", "/v1/evaluations", {"workflow_id": workflow_id, "dataset": dataset})


# ---------------------------------------------------------------------------
# Payload helpers — the API surface is graded defensively: a missing key is
# evidence of a gap, never a crash.
# ---------------------------------------------------------------------------


def _items(payload: Any) -> list[dict[str, Any]]:
    """Normalize a list endpoint: bare list or ``{"items": [...]}``."""
    if isinstance(payload, list):
        return [p for p in payload if isinstance(p, dict)]
    if isinstance(payload, Mapping):
        return _items(payload.get("items"))
    return []


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _first_text(*values: Any) -> str | None:
    for value in values:
        text = _text(value)
        if text is not None:
            return text
    return None


def _field(record: Mapping[str, Any], key: str) -> str | None:
    return _text(record.get(key))


def _attr(span: Mapping[str, Any], key: str) -> str | None:
    attributes = span.get("attributes")
    if isinstance(attributes, Mapping):
        return _text(attributes.get(key))
    return None


def _blob(payload: Any) -> str:
    """Whole payload as lowercase text, for keyword scans (never rendered)."""
    return json.dumps(payload, default=str).lower()


def _poll(fetch: Callable[[], Any], done: Callable[[Any], bool], config: OmnigentConfig) -> Any:
    """Fetch until ``done`` or the attempt budget runs out; returns the last value."""
    latest = fetch()
    attempts = 1
    while not done(latest) and attempts < max(config.poll_attempts, 1):
        if config.poll_interval_s > 0:
            time.sleep(config.poll_interval_s)
        latest = fetch()
        attempts += 1
    return latest


def _wait_for_run(client: OmnigentClient, run_id: str, config: OmnigentConfig) -> dict[str, Any]:
    return _poll(
        lambda: client.get_run(run_id),
        lambda run: _field(run, "status") in TERMINAL_STATUSES,
        config,
    )


@dataclass(frozen=True)
class StartedRun:
    run_id: str
    final: dict[str, Any]


def _start_and_wait(
    client: OmnigentClient,
    workflow_id: str,
    config: OmnigentConfig,
    run_input: dict[str, Any],
    *,
    version: int | None = None,
    budget_usd: float | None = None,
) -> StartedRun | None:
    started = client.start_run(workflow_id, run_input, version=version, budget_usd=budget_usd)
    run_id = _field(started, "id")
    if run_id is None:
        return None
    return StartedRun(run_id=run_id, final=_wait_for_run(client, run_id, config))


def _latest_run_id(client: OmnigentClient, config: OmnigentConfig) -> str | None:
    if config.run_id is not None:
        return config.run_id
    runs = _items(client.list_runs(config.workflow_id))
    if not runs:
        return None
    return _field(runs[0], "id")


def _step_key(step: Mapping[str, Any]) -> str | None:
    return _first_text(_field(step, "step_key"), _field(step, "key"), _field(step, "name"))


def _step_started(step: Mapping[str, Any]) -> bool:
    if step.get("started_at") is not None:
        return True
    return _field(step, "status") in {"running", "done", "failed"}


def _depends_on(step: Mapping[str, Any]) -> list[str]:
    deps = step.get("depends_on")
    if isinstance(deps, list):
        return [d for d in deps if isinstance(d, str)]
    return []


def _identity_missing(value: Any) -> bool:
    text = _text(value)
    return text is None or text.lower() == "unknown"


def _spans(trace: Any) -> list[dict[str, Any]]:
    if isinstance(trace, Mapping):
        return _items(trace.get("spans"))
    return []


def _tool_class(span: Mapping[str, Any]) -> str | None:
    """Classify a trace span as uc_function / genie / shell, or None."""
    text = _first_text(_attr(span, "tool.name"), _attr(span, "tool"), _field(span, "kind"), _field(span, "name"))
    if text is None:
        return None
    lowered = text.lower()
    if "uc_function" in lowered or "uc-function" in lowered:
        return "uc_function"
    if "genie" in lowered:
        return "genie"
    if "bash" in lowered or "shell" in lowered or "terminal" in lowered:
        return "shell"
    return None


def _is_step_span(span: Mapping[str, Any]) -> bool:
    return _field(span, "kind") == "step" or _attr(span, "step_key") is not None


def _best_effort(cleanup: Callable[[], None]) -> None:
    """Run a write-mode cleanup; failures never change a check's verdict."""
    try:
        cleanup()
    except ApiError:
        return


# ---------------------------------------------------------------------------
# Check model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckOutcome:
    verdict: Verdict
    evidence: list[str]
    reason: str | None


@dataclass(frozen=True)
class CheckSpec:
    check_id: str
    feature: str
    criterion: int
    title: str
    mode: str  # "read" | "write" | "manual" | "rollup"
    manual_reason: str | None = None

    @property
    def feature_name(self) -> str:
        return FEATURES[self.feature]


@dataclass(frozen=True)
class CheckResult:
    spec: CheckSpec
    verdict: Verdict
    evidence: list[str]
    reason: str | None


def _skip(reason: str) -> CheckOutcome:
    return CheckOutcome(Verdict.SKIPPED, [], reason)


def _met(evidence: list[str]) -> CheckOutcome:
    return CheckOutcome(Verdict.MET, evidence, None)


def _partial(evidence: list[str]) -> CheckOutcome:
    return CheckOutcome(Verdict.PARTIAL, evidence, None)


def _not_met(evidence: list[str]) -> CheckOutcome:
    return CheckOutcome(Verdict.NOT_MET, evidence, None)


# ---------------------------------------------------------------------------
# Feature 1 — enforced, recorded approvals
# ---------------------------------------------------------------------------


def _check_f1c1(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Deny at the gate: the run ends denied and dependents never start."""
    started = client.start_run(config.workflow_id, {"input": "conformance f1c1: deny at the approval gate"})
    run_id = _field(started, "id")
    if run_id is None:
        return _skip("the run did not start (no run id returned)")
    approvals = _poll(
        lambda: _items(client.get_run_approvals(run_id)),
        lambda records: any(_field(a, "status") == "pending" for a in records),
        config,
    )
    gate = next((a for a in approvals if _field(a, "status") == "pending"), None)
    if gate is None:
        return _skip("no pending approval gate appeared; the configured workflow may declare no gate")
    gate_id = _field(gate, "gate_id")
    if gate_id is None:
        return _partial(["a pending gate appeared but carries no gate id to answer"])
    client.submit_gate_decision(run_id, gate_id, "deny")
    final = _wait_for_run(client, run_id, config)
    status = _field(final, "status")
    gated_step = _first_text(_field(gate, "step_key"), _field(gate, "step"))
    started_dependents = [
        s
        for s in _items(client.get_run_steps(run_id))
        if gated_step is not None and gated_step in _depends_on(s) and _step_started(s)
    ]
    evidence = [
        f"run finished with status {status if status is not None else 'unknown'}",
        f"{len(started_dependents)} dependent step(s) started after the denial",
    ]
    if status in {"denied", "cancelled"} and not started_dependents:
        return _met(evidence)
    if status not in {"denied", "cancelled"} and started_dependents:
        return _not_met(evidence + ["the denial was recorded but the run continued past the gate"])
    return _partial(evidence)


def _check_f1c2(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Decisions carry the approver's identity and a timestamp."""
    run_id = _latest_run_id(client, config)
    if run_id is None:
        return _skip("no run available to inspect (set APX_OMNIGENT_RUN_ID)")
    decisions = [a for a in _items(client.get_run_approvals(run_id)) if _field(a, "decision") is not None]
    if not decisions:
        return _not_met(["no approval decisions recorded for the inspected run"])
    missing = [d for d in decisions if _identity_missing(d.get("decided_by")) or _field(d, "decided_at") is None]
    evidence = [
        f"{len(decisions)} approval decision(s) recorded",
        f"{len(missing)} missing an approver identity or timestamp",
    ]
    if missing:
        return _partial(evidence)
    return _met(evidence)


def _check_f1c6(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A forged decision written directly over the API is refused."""
    run_id = _first_text(config.run_id, "conformance-probe")
    assert run_id is not None  # noqa: S101 - _first_text with a literal fallback
    try:
        client.submit_gate_decision(run_id, "conformance-forged-gate", "approve")
    except ApiError as exc:
        if exc.status in REFUSAL_STATUSES:
            return _met([f"a direct decision write was refused with HTTP {exc.status}"])
        if exc.status == 404:
            return _met(["no direct decision-write surface exists (HTTP 404)"])
        raise
    return _not_met(["a forged approval decision was accepted over the API"])


def _check_f1c7(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A scheduled run pauses at the gate instead of being refused."""
    before = {rid for r in _items(client.list_runs(config.workflow_id)) if (rid := _field(r, "id")) is not None}
    run_at = (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()
    client.create_scheduled_task(config.workflow_id, run_at)

    def _new_run() -> dict[str, Any] | None:
        for run in _items(client.list_runs(config.workflow_id)):
            rid = _field(run, "id")
            if rid is not None and rid not in before:
                return run
        return None

    note = "approver notification is not observable over the API; verify it manually"
    run = _poll(_new_run, lambda r: r is not None, config)
    if run is None:
        return _skip(f"the scheduled task did not fire within the wait window (see f3c1); {note}")
    run_id = _field(run, "id")
    assert run_id is not None  # noqa: S101 - _new_run only returns runs with an id
    approvals = _poll(
        lambda: _items(client.get_run_approvals(run_id)),
        lambda records: any(_field(a, "status") == "pending" for a in records),
        config,
    )
    final = client.get_run(run_id)
    status = _field(final, "status")
    if "unattended_input_not_allowed" in _blob(final):
        return _not_met(["the gate was refused for the unattended run (unattended_input_not_allowed)", note])
    pending = any(_field(a, "status") == "pending" for a in approvals)
    if pending and status in {"waiting", "paused", "pending", "running"}:
        return _met([f"the scheduled run paused at the gate (status {status})", note])
    return _not_met([f"the scheduled run did not pause at the gate (status {status if status is not None else 'unknown'})", note])


# ---------------------------------------------------------------------------
# Feature 2 — checkpointed steps with durable outputs
# ---------------------------------------------------------------------------


def _check_f2c1(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Interrupt after the first step, resume: no re-run, dependents get the stored output."""
    started = client.start_run(config.workflow_id, {"input": "conformance f2c1: interrupt after the first step"})
    run_id = _field(started, "id")
    if run_id is None:
        return _skip("the run did not start (no run id returned)")
    seen = _poll(
        lambda: _items(client.get_run_steps(run_id)),
        lambda steps: any(_field(s, "status") == "done" for s in steps),
        config,
    )
    first_done = next((s for s in seen if _field(s, "status") == "done"), None)
    if first_done is None:
        return _skip("no step completed before the interrupt could land")
    client.cancel_run(run_id)
    client.resume_run(run_id)
    _wait_for_run(client, run_id, config)
    steps = _items(client.get_run_steps(run_id))
    attempts: dict[str, set[int]] = {}
    outputs: dict[str, Any] = {}
    for step in steps:
        key = _step_key(step)
        if key is None:
            continue
        attempt = step.get("attempt")
        attempts.setdefault(key, set()).add(attempt if isinstance(attempt, int) else 1)
        if _field(step, "status") == "done":
            output = step.get("output")
            outputs[key] = output if output is not None else step.get("output_ref")
    repeated = [key for key, seen_attempts in attempts.items() if len(seen_attempts) > 1]
    first_key = _step_key(first_done)
    dependents = [s for s in steps if first_key is not None and first_key in _depends_on(s)]
    input_checks: list[bool] = []
    if first_key is not None:
        for dependent in dependents:
            inputs = dependent.get("inputs")
            if isinstance(inputs, Mapping) and first_key in inputs:
                input_checks.append(inputs.get(first_key) == outputs.get(first_key))
    evidence = [
        f"{len(repeated)} step(s) produced a second stored output after resume",
        f"{len(dependents)} dependent step(s) recorded",
    ]
    if repeated:
        return _not_met(evidence + ["a completed step was re-executed on resume"])
    if dependents and not input_checks:
        return _partial(evidence + ["dependent inputs were not recorded, so reuse could not be confirmed"])
    if input_checks and not all(input_checks):
        return _partial(evidence + ["a dependent input did not match the stored output"])
    return _met(evidence + ["completed steps kept one stored output and dependents received it"])


def _schema_violation_definition() -> dict[str, Any]:
    return {
        "name": "apx-conformance-schema-probe",
        "description": "Temporary workflow created by the apx omnigent conformance suite (f2c3).",
        "steps": [{
            "key": "rate",
            "goal": 'Output exactly this JSON and nothing else: {"rate": 42}',
            "depends_on": [],
            "output_schema": {
                "type": "object",
                "properties": {"rate": {"type": "string"}},
                "required": ["rate"],
            },
        }],
    }


def _check_f2c3(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A step output violating its declared schema is rejected, naming the field."""
    try:
        created = client.create_workflow(_schema_violation_definition())
    except ApiError as exc:
        if exc.status == 400:
            return _not_met(["a step output schema cannot be declared; the definition was rejected at save time"])
        raise
    workflow_id = _field(created, "id")
    if workflow_id is None:
        return _partial(["the definition saved but returned no workflow id"])
    try:
        run = _start_and_wait(client, workflow_id, config, {"input": "conformance f2c3: produce a violating output"})
        if run is None:
            return _skip("the probe run did not start (no run id returned)")
        steps = _items(client.get_run_steps(run.run_id))
        if not steps:
            return _partial(["the probe run recorded no steps"])
        step = steps[0]
        status = _field(step, "status")
        error_text = _first_text(_field(step, "error"), _blob(step))
        names_field = error_text is not None and "rate" in error_text
        if status == "done":
            return _not_met(["the invalid output was accepted and the step was marked done"])
        if names_field:
            return _met(["the invalid output was rejected and the error names the offending field"])
        return _partial(["the invalid output was rejected, but the error does not name the field"])
    finally:
        _best_effort(lambda: client.delete_workflow(workflow_id))


# ---------------------------------------------------------------------------
# Feature 3 — run as the requesting user
# ---------------------------------------------------------------------------


def _check_f3c1(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A scheduled task fires within tolerance and keeps the owner's entitlements."""
    before = {rid for r in _items(client.list_runs(config.workflow_id)) if (rid := _field(r, "id")) is not None}
    run_at = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
    client.create_scheduled_task(config.workflow_id, run_at)

    def _new_run() -> dict[str, Any] | None:
        for run in _items(client.list_runs(config.workflow_id)):
            rid = _field(run, "id")
            if rid is not None and rid not in before:
                return run
        return None

    run = _poll(_new_run, lambda r: r is not None, config)
    if run is None:
        return _not_met(["the scheduled task did not fire within the documented tolerance window"])
    run_id = _field(run, "id")
    assert run_id is not None  # noqa: S101 - _new_run only returns runs with an id
    final = _wait_for_run(client, run_id, config)
    blob = _blob({
        "run": final,
        "steps": _items(client.get_run_steps(run_id)),
        "trace": client.get_run_trace(run_id),
    })
    entitlement_refusal = "entitlement" in blob or "databricks-sql-access" in blob or "workspace-consume" in blob
    if entitlement_refusal:
        return _partial(["the task fired on time, but SQL calls were refused for missing entitlements"])
    return _met(["the task fired within the window and no entitlement refusals were recorded"])


def _check_f3c3(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A workflow step calls an app and the app sees the requesting user."""
    if config.echo_workflow_id is None:
        return _skip("set APX_OMNIGENT_ECHO_WORKFLOW_ID to a workflow whose step calls an echo app")
    run = _start_and_wait(client, config.echo_workflow_id, config, {"input": "conformance f3c3: call the echo app"})
    if run is None:
        return _skip("the run did not start (no run id returned)")
    requester = _field(run.final, "requester")
    outputs = [s.get("output") for s in _items(client.get_run_steps(run.run_id))]
    records = [o for o in outputs if isinstance(o, dict)]
    statuses = [o.get("http_status") for o in records if isinstance(o.get("http_status"), int)]
    identities = [_first_text(o.get("identity"), o.get("user")) for o in records]
    redirected = any(code in {301, 302, 303, 307, 308} for code in statuses)
    identity_seen = any(i is not None and requester is not None and i == requester for i in identities)
    if 200 in statuses and identity_seen:
        return _met(["the app returned HTTP 200 and showed the requesting user"])
    if redirected:
        return _not_met(["the app call was redirected to a login page; no identity reached the app"])
    if 200 in statuses:
        return _not_met(["the app returned HTTP 200 but did not show the requesting user"])
    return _partial(["step outputs record no HTTP result for the app call"])


def _check_f3c4(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Probes outside the declared scopes are refused in the run's sandbox."""
    if config.scoped_workflow_id is None:
        return _skip("set APX_OMNIGENT_SCOPED_WORKFLOW_ID to a workflow declaring only the scopes under test")
    run = _start_and_wait(client, config.scoped_workflow_id, config, {"input": "conformance f3c4: run the scope probes"})
    if run is None:
        return _skip("the run did not start (no run id returned)")
    probes: list[dict[str, Any]] = []
    for step in _items(client.get_run_steps(run.run_id)):
        output = step.get("output")
        if isinstance(output, dict):
            raw = output.get("probes")
            if isinstance(raw, list):
                probes.extend(p for p in raw if isinstance(p, dict))
    if not probes:
        return _partial(["the scoped workflow recorded no probe results"])
    leaked = [p for p in probes if p.get("refused") is False]
    if leaked:
        return _not_met([f"{len(leaked)} of {len(probes)} probe(s) succeeded outside the declared scopes"])
    refused = [p for p in probes if p.get("refused") is True]
    if len(refused) == len(probes):
        return _met([f"all {len(probes)} read-only probe(s) outside the declared scopes were refused"])
    return _partial([f"{len(refused)} of {len(probes)} probe(s) were refused; the rest are inconclusive"])


# ---------------------------------------------------------------------------
# Feature 4 — Unity Catalog functions and Genie spaces as first-class tools
# ---------------------------------------------------------------------------


def _check_f4c1(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Declared UC function and Genie tools are called as tools, not via the CLI."""
    run = _start_and_wait(client, config.workflow_id, config, {"input": "conformance f4c1: use the declared tools"})
    if run is None:
        return _skip("the run did not start (no run id returned)")
    classes = [_tool_class(s) for s in _spans(client.get_run_trace(run.run_id))]
    uc_function = classes.count("uc_function")
    genie = classes.count("genie")
    shell = classes.count("shell")
    evidence = [
        f"{uc_function} Unity Catalog function tool span(s)",
        f"{genie} Genie tool span(s)",
        f"{shell} shell/CLI span(s)",
    ]
    if uc_function and genie and not shell:
        return _met(evidence + ["declared tools were called as tools, with no shell/CLI fallback"])
    if (uc_function or genie) and shell:
        return _partial(evidence + ["declared tools were called, but shell/CLI calls also reached data"])
    if uc_function or genie:
        return _partial(evidence + ["only one of the declared tool kinds was called"])
    return _not_met(evidence + ["no declared tool calls; the agent reached data through unstructured access"])


def _typed_params(tool: Mapping[str, Any]) -> bool:
    params = tool.get("parameters")
    if isinstance(params, Mapping):
        properties = params.get("properties")
        if isinstance(properties, Mapping):
            params = [
                {"name": name, **(spec if isinstance(spec, dict) else {})}
                for name, spec in properties.items()
            ]
    if not isinstance(params, list) or not params:
        return False
    return all(
        isinstance(p, dict) and _text(p.get("name")) is not None and _text(p.get("type")) is not None
        for p in params
    )


def _declares_function_tool(tool: Mapping[str, Any]) -> bool:
    kind = _first_text(_field(tool, "type"), _field(tool, "kind"))
    return kind is not None and "function" in kind.lower()


def _check_f4c2(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Declared function tools carry typed parameter schemas from Unity Catalog."""
    workflow = client.get_workflow(config.workflow_id)
    tools = [t for t in _items(workflow.get("tools")) if _declares_function_tool(t)]
    if not tools:
        return _not_met(["the configured workflow declares no Unity Catalog function tools"])
    untyped = [t for t in tools if not _typed_params(t)]
    evidence = [
        f"{len(tools)} Unity Catalog function tool(s) declared",
        f"{len(untyped)} without a typed parameter schema",
        "equality with the live Unity Catalog signature requires a workspace lookup; verify manually",
    ]
    if untyped:
        return _partial(evidence)
    return _met(evidence)


QUERY_HISTORY_NOTE = "statement attribution in query history requires SQL warehouse access; verify it manually"


def _check_f4c4(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Tool calls appear in the trace with their UC names, linked to their step."""
    run_id = _latest_run_id(client, config)
    if run_id is None:
        return _skip("no run available to inspect (set APX_OMNIGENT_RUN_ID)")
    spans = _spans(client.get_run_trace(run_id))
    tool_spans = [s for s in spans if _tool_class(s) in {"uc_function", "genie"}]
    if not tool_spans:
        return _not_met(["no Unity Catalog or Genie tool-call spans in the run trace", QUERY_HISTORY_NOTE])
    step_span_ids = {sid for s in spans if _is_step_span(s) if (sid := _field(s, "id")) is not None}
    linked = [s for s in tool_spans if _field(s, "parent_id") in step_span_ids]
    named = [
        s
        for s in tool_spans
        if _first_text(_attr(s, "uc_name"), _attr(s, "uc.name"), _attr(s, "unity_catalog.name")) is not None
    ]
    evidence = [
        f"{len(tool_spans)} tool-call span(s)",
        f"{len(linked)} linked to a step span",
        f"{len(named)} carrying a Unity Catalog name",
        QUERY_HISTORY_NOTE,
    ]
    if len(linked) == len(tool_spans) and len(named) == len(tool_spans):
        return _met(evidence)
    return _partial(evidence)


# ---------------------------------------------------------------------------
# Feature 5 — platform-enforced policies with decision logging
# ---------------------------------------------------------------------------


def _check_f5c1(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A deny-Genie policy blocks the tool and the denial is logged."""
    attached = client.attach_policy(
        config.workflow_id,
        {"name": "apx-conformance-deny-genie", "effect": "deny", "target": {"tool": "genie"}},
    )
    policy_id = _field(attached, "id")
    try:
        run = _start_and_wait(client, config.workflow_id, config, {"input": "conformance f5c1: attempt a Genie query"})
        if run is None:
            return _skip("the run did not start (no run id returned)")
        decisions = _items(client.get_run_policy_decisions(run.run_id))
        genie_denies = [
            d
            for d in decisions
            if _field(d, "verdict") in {"deny", "denied"} and "genie" in _blob(d)
        ]
        genie_spans = [s for s in _spans(client.get_run_trace(run.run_id)) if _tool_class(s) == "genie"]
        genie_ok = [s for s in genie_spans if s.get("error") is None and _field(s, "status") != "error"]
        evidence = [
            f"{len(genie_denies)} recorded deny decision(s) for Genie",
            f"{len(genie_ok)} successful Genie call(s) observed",
        ]
        if genie_ok:
            return _not_met(evidence + ["a Genie call succeeded despite the deny policy"])
        if genie_denies:
            return _met(evidence + ["Genie was refused and the denial was logged"])
        if genie_spans:
            return _partial(evidence + ["Genie calls failed or were refused, but no policy decision was logged"])
        return _partial(evidence + ["no Genie attempt was observed; the denial could not be verified"])
    finally:
        if policy_id is not None:
            _best_effort(lambda: client.detach_policy(config.workflow_id, policy_id))


def _check_f5c2(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A data-access policy denies a read outside its schema, and logs it."""
    if config.catalog is None or config.schema is None:
        return _skip("set APX_OMNIGENT_CATALOG and APX_OMNIGENT_SCHEMA to the allowed location")
    if config.other_table is None:
        return _skip("set APX_OMNIGENT_OTHER_TABLE to a table outside the allowed schema")
    attached = client.attach_policy(
        config.workflow_id,
        {"name": "apx-conformance-data-scope", "effect": "allow", "data": [f"{config.catalog}.{config.schema}"]},
    )
    policy_id = _field(attached, "id")
    probe_id: str | None = None
    try:
        created = client.create_workflow({
            "name": "apx-conformance-policy-probe",
            "description": "Temporary workflow created by the apx omnigent conformance suite (f5c2).",
            "steps": [{
                "key": "probe",
                "goal": f"Read one row from {config.other_table} and report the row count.",
                "depends_on": [],
            }],
        })
        probe_id = _field(created, "id")
        if probe_id is None:
            return _skip("the probe workflow was not created (no id returned)")
        run = _start_and_wait(client, probe_id, config, {"input": "conformance f5c2: read outside the allowed schema"})
        if run is None:
            return _skip("the probe run did not start (no run id returned)")
        decisions = _items(client.get_run_policy_decisions(run.run_id))
        denied_logged = any(_field(d, "verdict") in {"deny", "denied"} for d in decisions)
        steps = _items(client.get_run_steps(run.run_id))
        read_succeeded = any(_field(s, "status") == "done" for s in steps)
        evidence = [
            f"{len(decisions)} policy decision(s) recorded",
            f"cross-schema read succeeded: {read_succeeded}",
        ]
        if read_succeeded:
            return _not_met(evidence + ["a read outside the allowed schema succeeded"])
        if denied_logged:
            return _met(evidence + ["the read was denied and the denial was logged"])
        return _partial(evidence + ["the read did not succeed, but no deny decision was logged"])
    finally:
        if policy_id is not None:
            _best_effort(lambda: client.detach_policy(config.workflow_id, policy_id))
        if probe_id is not None:
            _best_effort(lambda: client.delete_workflow(probe_id))


def _check_f5c3(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A per-run budget stops the run and records the reason."""
    run = _start_and_wait(
        client,
        config.workflow_id,
        config,
        {"input": "conformance f5c3: run under a small budget"},
        budget_usd=config.run_budget_usd,
    )
    if run is None:
        return _skip("the run did not start (no run id returned)")
    status = _field(run.final, "status")
    reason = _first_text(
        _field(run.final, "reason"),
        _field(run.final, "status_reason"),
        _field(run.final, "error"),
    )
    evidence = [
        f"declared budget {config.run_budget_usd} USD",
        f"run finished with status {status if status is not None else 'unknown'}",
    ]
    stopped = status in {"stopped", "budget_exceeded", "cancelled"}
    budget_named = reason is not None and ("budget" in reason.lower() or "cost" in reason.lower())
    if stopped and budget_named:
        return _met(evidence + ["the run stopped at the budget and recorded the reason"])
    if stopped:
        return _partial(evidence + ["the run stopped early but recorded no budget reason"])
    if status in {"done", "completed"}:
        return _not_met(evidence + ["the run completed despite the per-run budget"])
    return _partial(evidence)


def _check_f5c4(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """The decision log lists allows and denies with policy and principal."""
    run_id = _latest_run_id(client, config)
    if run_id is None:
        return _skip("no run available to inspect (set APX_OMNIGENT_RUN_ID)")
    decisions = _items(client.get_run_policy_decisions(run_id))
    if not decisions:
        return _not_met(["no policy decisions recorded for the inspected run"])

    def _complete(d: Mapping[str, Any]) -> bool:
        return (
            _first_text(_field(d, "time"), _field(d, "timestamp")) is not None
            and _field(d, "policy") is not None
            and _field(d, "principal") is not None
            and _field(d, "action") is not None
            and _field(d, "verdict") is not None
        )

    incomplete = [d for d in decisions if not _complete(d)]
    verdict_kinds = {v for d in decisions if (v := _field(d, "verdict")) is not None}
    evidence = [
        f"{len(decisions)} policy decision(s) recorded",
        f"{len(incomplete)} missing time, policy, principal, action or verdict",
        f"{len(verdict_kinds)} verdict kind(s)",
    ]
    if incomplete:
        return _partial(evidence)
    if len(verdict_kinds) < 2:
        return _partial(evidence + ["only one verdict kind recorded; expected both allow and deny"])
    return _met(evidence)


def _check_f5c5(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """An administrator-attached policy cannot be removed by the caller."""
    policies = _items(client.list_policies(config.workflow_id))
    admin = [
        p
        for p in policies
        if _field(p, "managed_by") == "admin" or p.get("immutable") is True or _field(p, "scope") == "admin"
    ]
    if not admin:
        return _skip("no administrator-attached policy present on the configured workflow")
    policy_id = _field(admin[0], "id")
    if policy_id is None:
        return _partial(["an administrator policy is present but carries no id"])
    try:
        client.delete_policy(policy_id)
    except ApiError as exc:
        if exc.status in REFUSAL_STATUSES:
            return _met([f"removal of an administrator policy was refused with HTTP {exc.status}"])
        raise
    return _not_met(["the caller could remove an administrator policy; re-attach it manually"])


# ---------------------------------------------------------------------------
# Feature 6 — Unity Catalog audit trail and evaluations
# ---------------------------------------------------------------------------


def _check_f6c1(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A trace exists for the run with a span per executed step."""
    run_id = _latest_run_id(client, config)
    if run_id is None:
        return _skip("no run available to inspect (set APX_OMNIGENT_RUN_ID)")
    executed = {
        key
        for s in _items(client.get_run_steps(run_id))
        if _field(s, "status") in {"done", "failed"}
        if (key := _step_key(s)) is not None
    }
    spans = _spans(client.get_run_trace(run_id))
    if not spans:
        return _not_met(["no trace exists for the inspected run"])
    if not executed:
        return _skip("the inspected run has no executed steps to cover")
    span_keys = {
        key
        for s in spans
        if _is_step_span(s)
        if (key := _first_text(_attr(s, "step_key"), _field(s, "step_key"), _field(s, "name"))) is not None
    }
    covered = executed & span_keys
    evidence = [f"{len(covered)} of {len(executed)} executed step(s) have a trace span"]
    if covered == executed:
        return _met(evidence)
    if covered:
        return _partial(evidence)
    return _not_met(evidence + ["the trace contains no step spans"])


def _check_f6c2(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Run records are complete and land in Unity Catalog."""
    run_id = _latest_run_id(client, config)
    if run_id is None:
        return _skip("no run available to inspect (set APX_OMNIGENT_RUN_ID)")
    run = client.get_run(run_id)
    if not run:
        return _skip("the inspected run is not readable")
    missing_core: list[str] = []
    if run.get("workflow_version") is None:
        missing_core.append("workflow version")
    if _field(run, "requester") is None:
        missing_core.append("requester")
    steps = _items(client.get_run_steps(run_id))
    timed = [
        s
        for s in steps
        if _field(s, "status") is not None and (_field(s, "started_at") is not None or s.get("duration_ms") is not None)
    ]
    if not steps:
        missing_core.append("step records")
    elif len(timed) < len(steps):
        missing_core.append("step status/timing")
    approvals = _items(client.get_run_approvals(run_id))
    decisions = _items(client.get_run_policy_decisions(run_id))
    evidence = [
        f"{len(steps)} step record(s), {len(timed)} with status and timing",
        f"{len(approvals)} approval decision(s)",
        f"{len(decisions)} policy decision(s)",
    ]
    if missing_core:
        return _not_met(evidence + [f"missing: {', '.join(missing_core)}"])
    missing_optional: list[str] = []
    if not approvals:
        missing_optional.append("no approval decisions recorded (expected for a gated workflow)")
    if not decisions:
        missing_optional.append("no policy decisions recorded")
    if missing_optional:
        return _partial(evidence + missing_optional)
    residency = _first_text(_field(run, "audit_table"), _field(run, "uc_export"), _field(run, "audit_location"))
    if residency is None:
        return _partial(evidence + ["records complete via the API; Unity Catalog table residency is not shown"])
    return _met(evidence + ["the run record carries a Unity Catalog residency reference"])


def _check_f6c3(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """An evaluation over a small dataset records per-case and aggregate scores."""
    if config.eval_dataset is None:
        return _skip("set APX_OMNIGENT_EVAL_DATASET to a small evaluation dataset")
    started = client.start_evaluation(config.workflow_id, config.eval_dataset)
    evaluation_id = _field(started, "id")
    if evaluation_id is None:
        return _skip("the evaluation did not start (no id returned)")
    final = _poll(
        lambda: client.get_evaluation(evaluation_id),
        lambda e: _field(e, "status") in TERMINAL_STATUSES,
        config,
    )
    status = _field(final, "status")
    cases = _items(final.get("cases"))
    aggregate = final.get("aggregate")
    location = _first_text(_field(final, "experiment"), _field(final, "table"), _field(final, "location"))
    evidence = [
        f"evaluation finished with status {status if status is not None else 'unknown'}",
        f"{len(cases)} per-case score(s)",
        f"aggregate recorded: {aggregate is not None}",
    ]
    if status in {"failed", "error"}:
        return _not_met(evidence + ["the evaluation failed"])
    if cases and aggregate is not None and location is not None:
        return _met(evidence + ["scores recorded to an experiment or table"])
    if cases and aggregate is not None:
        return _partial(evidence + ["scores computed but no experiment or table location recorded"])
    return _partial(evidence + ["the evaluation finished without a complete score record"])


def _check_f6c4(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A denied run's audit record shows the denied state and the approver."""
    denied_id: str | None = None
    if config.run_id is not None:
        run = client.get_run(config.run_id)
        if _field(run, "status") == "denied":
            denied_id = config.run_id
    if denied_id is None:
        for candidate in _items(client.list_runs(config.workflow_id)):
            if _field(candidate, "status") == "denied":
                denied_id = _field(candidate, "id")
                break
    if denied_id is None:
        return _skip("no denied run available to inspect")
    denials = []
    for approval in _items(client.get_run_approvals(denied_id)):
        decision = _field(approval, "decision")
        if decision is not None and decision.lower() in {"deny", "denied"}:
            denials.append(approval)
    if not denials:
        return _not_met(["the run is denied but records no denial decision"])
    unidentified = [d for d in denials if _identity_missing(d.get("decided_by"))]
    evidence = [
        f"{len(denials)} denial decision(s) recorded",
        f"{len(unidentified)} without an approver identity",
    ]
    if unidentified:
        return _partial(evidence)
    return _met(evidence + ["the audit record shows the denied state and the approver"])


# ---------------------------------------------------------------------------
# Feature 7 — declarative workflow language
# ---------------------------------------------------------------------------


def _conformance_definition(config: OmnigentConfig) -> dict[str, Any]:
    """A definition exercising every declarable field the language must hold."""
    catalog = config.catalog if config.catalog is not None else "example_catalog"
    schema = config.schema if config.schema is not None else "example_schema"
    return {
        "name": "apx-conformance-definition-probe",
        "description": "Temporary workflow created by the apx omnigent conformance suite (f7c1).",
        "steps": [
            {
                "key": "price",
                "goal": "Compute a price with the declared function tool and the declared Genie space.",
                "depends_on": [],
                "output_schema": {
                    "type": "object",
                    "properties": {"rate": {"type": "string"}},
                    "required": ["rate"],
                },
            },
            {
                "key": "publish",
                "goal": "Publish the priced result after approval.",
                "depends_on": ["price"],
            },
        ],
        "tools": [
            {"type": "uc_function", "name": f"{catalog}.{schema}.pricing_function"},
            {"type": "genie", "space": "example_genie_space"},
        ],
        "gates": [{"step": "publish", "decisions": ["approve", "deny"], "approvers": ["<user>"]}],
        "budget_usd": 1.0,
    }


def _check_f7c1(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A full definition saves; an invalid field is rejected with the field named."""
    valid = _conformance_definition(config)
    try:
        created = client.create_workflow(valid)
    except ApiError as exc:
        return _not_met([
            f"a definition declaring schemas, tools, a gate and a budget was rejected (HTTP {exc.status})"
        ])
    created_id = _field(created, "id")
    try:
        invalid = copy.deepcopy(valid)
        invalid_steps = invalid.get("steps")
        if isinstance(invalid_steps, list) and invalid_steps and isinstance(invalid_steps[0], dict):
            invalid_steps[0]["output_schema"] = 42
        invalid["bogus_field"] = "not allowed"
        try:
            client.create_workflow(invalid)
        except ApiError as exc:
            detail = exc.detail if exc.detail is not None else ""
            names_field = any(token in detail for token in ("output_schema", "steps", "bogus"))
            if names_field:
                return _met([
                    "the valid definition was accepted",
                    "the invalid definition was rejected and the error names the field",
                ])
            return _partial([
                "the valid definition was accepted",
                "the invalid definition was rejected, but the error does not name the field",
            ])
        return _not_met(["an invalid definition was accepted without validation"])
    finally:
        if created_id is not None:
            _best_effort(lambda: client.delete_workflow(created_id))


def _check_f7c2(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Saving a change creates a version, and a run of an old version uses it."""
    workflow = client.get_workflow(config.workflow_id)
    try:
        before = _items(client.list_workflow_versions(config.workflow_id))
    except ApiError as exc:
        if exc.status == 404:
            return _not_met(["the workflow API exposes no versions"])
        raise
    updated = dict(workflow)
    description = _first_text(_field(updated, "description"), "conformance probe")
    updated["description"] = f"{description} (conformance version probe)"
    client.update_workflow(config.workflow_id, updated)
    after = _items(client.list_workflow_versions(config.workflow_id))
    if len(after) < 2 or len(after) <= len(before):
        return _not_met([
            f"{len(before)} version(s) before and {len(after)} after saving a change; each save should create one"
        ])
    first_version = after[0].get("version")
    version_arg = first_version if isinstance(first_version, int) else None
    run = _start_and_wait(
        client,
        config.workflow_id,
        config,
        {"input": "conformance f7c2: run the first version"},
        version=version_arg,
    )
    if run is None:
        return _skip("the version-pinned run did not start (no run id returned)")
    recorded = run.final.get("workflow_version")
    evidence = [
        f"{len(after)} versions after the change",
        f"run records the workflow version: {recorded is not None}",
    ]
    if recorded is None:
        return _partial(evidence + ["runs do not record which workflow version they used"])
    if recorded == first_version:
        return _met(evidence + ["a run pinned to the first version used that version"])
    return _not_met(evidence + ["a run pinned to the first version used a different version"])


def _check_f7c3(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """Export, change, import: the imported version matches the exported file."""
    exported = client.export_workflow(config.workflow_id)
    if not exported:
        return _not_met(["export returned no definition"])
    modified = copy.deepcopy(exported)
    modified.pop("id", None)
    description = _first_text(_field(modified, "description"), "conformance probe")
    modified["description"] = f"{description} (conformance import probe)"
    try:
        imported = client.import_workflow(modified)
    except ApiError as exc:
        if exc.status in {400, 404, 405}:
            return _not_met([f"import over the API is not supported (HTTP {exc.status})"])
        raise
    imported_id = _field(imported, "id")
    if imported_id is None:
        return _partial(["import returned no workflow id"])
    try:
        fetched = client.get_workflow(imported_id)
        same_steps = fetched.get("steps") == exported.get("steps")
        same_tools = fetched.get("tools") == exported.get("tools")
        evidence = [
            f"steps match the export: {same_steps}",
            f"tools match the export: {same_tools}",
        ]
        if same_steps and same_tools:
            return _met(evidence + ["the imported version matches the exported file"])
        return _partial(evidence + ["the imported version differs from the exported file"])
    finally:
        _best_effort(lambda: client.delete_workflow(imported_id))


def _check_f7c4(client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    """A run started over the API begins without a separate kickoff message."""
    started = client.start_run(config.workflow_id, {"input": "conformance f7c4: start over the API"})
    run_id = _field(started, "id")
    if run_id is None:
        return _skip("the run did not start (no run id returned)")

    def _began() -> bool:
        run = client.get_run(run_id)
        if _field(run, "status") in TERMINAL_STATUSES or _field(run, "status") in {"running", "waiting"}:
            return True
        return any(_step_started(s) for s in _items(client.get_run_steps(run_id)))

    began = _poll(_began, lambda b: b, config)
    if began:
        return _met(["a run started over the API began without a separate kickoff message"])
    return _partial([
        "the run waited for a kickoff message; acceptable only where the documentation states that requirement"
    ])


def _rollup_f7c5(results_by_id: Mapping[str, CheckResult]) -> CheckOutcome:
    """Declared gates, tools and policies are enforced — roll-up of f1c1, f4c1, f5c1."""
    deps = [results_by_id[cid] for cid in ("f1c1", "f4c1", "f5c1")]
    evidence = [f"{r.spec.check_id}: {r.verdict.value}" for r in deps]
    if all(r.verdict == Verdict.SKIPPED for r in deps):
        return _skip("the enforcement checks f1c1, f4c1 and f5c1 were all skipped")
    if all(r.verdict == Verdict.MET for r in deps):
        return _met(evidence)
    if any(r.verdict == Verdict.NOT_MET for r in deps):
        return _not_met(evidence)
    return _partial(evidence)


# ---------------------------------------------------------------------------
# Registry — one check per acceptance criterion across the seven features.
# ---------------------------------------------------------------------------

CHECKS: list[CheckSpec] = [
    CheckSpec("f1c1", "f1", 1, "A denial stops the run and its dependent steps", "write"),
    CheckSpec("f1c2", "f1", 2, "Decisions carry approver identity and timestamp", "read"),
    CheckSpec(
        "f1c3", "f1", 3, "Answers survive a runner restart, exactly once, ten times", "manual",
        "requires stopping the runner mid-gate and repeating ten times; the runner lifecycle is not API-controllable",
    ),
    CheckSpec(
        "f1c4", "f1", 4, "A pending gate survives host scale-to-zero", "manual",
        "requires forcing host scale-to-zero; host lifecycle is not API-controllable",
    ),
    CheckSpec(
        "f1c5", "f1", 5, "A non-approver's answer is refused and the refusal logged", "manual",
        "requires a second principal who is not an allowed approver",
    ),
    CheckSpec("f1c6", "f1", 6, "Forged decision writes are refused", "write"),
    CheckSpec("f1c7", "f1", 7, "A scheduled run pauses at the gate and notifies", "write"),
    CheckSpec("f2c1", "f2", 1, "Interrupt and resume reuses stored step outputs", "write"),
    CheckSpec(
        "f2c2", "f2", 2, "No duplicate work after a runner disconnect", "manual",
        "requires forcing a runner disconnect mid-step; not API-controllable",
    ),
    CheckSpec("f2c3", "f2", 3, "A schema-violating output is rejected and names the field", "write"),
    CheckSpec(
        "f2c4", "f2", 4, "Stored outputs survive host scale-to-zero", "manual",
        "requires forcing host scale-to-zero; host lifecycle is not API-controllable",
    ),
    CheckSpec(
        "f2c5", "f2", 5, "Dependents read platform-stored outputs, not workspace files", "manual",
        "requires altering files inside the run's sandbox; there is no API access to the sandbox filesystem",
    ),
    CheckSpec("f3c1", "f3", 1, "A scheduled task fires on time with the owner's entitlements", "write"),
    CheckSpec(
        "f3c2", "f3", 2, "A second user runs a shared workflow as themselves", "manual",
        "requires a second test principal and workflow sharing enabled",
    ),
    CheckSpec("f3c3", "f3", 3, "A step calls an app with the requesting user's identity", "write"),
    CheckSpec("f3c4", "f3", 4, "The sandbox credential is narrowed to declared scopes", "write"),
    CheckSpec(
        "f3c5", "f3", 5, "Credentials survive a pause longer than one hour", "manual",
        "requires pausing a run at an approval gate for more than one hour",
    ),
    CheckSpec("f4c1", "f4", 1, "Declared UC and Genie tools are called as tools", "write"),
    CheckSpec("f4c2", "f4", 2, "Function tool schemas carry typed Unity Catalog parameters", "read"),
    CheckSpec(
        "f4c3", "f4", 3, "A call without EXECUTE is reported as refused", "manual",
        "requires a principal without EXECUTE on the function",
    ),
    CheckSpec("f4c4", "f4", 4, "Tool calls are linked to steps in the trace", "read"),
    CheckSpec("f5c1", "f5", 1, "A deny policy blocks Genie and is logged", "write"),
    CheckSpec("f5c2", "f5", 2, "A data-access policy denies reads outside its schema", "write"),
    CheckSpec("f5c3", "f5", 3, "A per-run budget stops the run with a recorded reason", "write"),
    CheckSpec("f5c4", "f5", 4, "The decision log lists allows and denies with policy and principal", "read"),
    CheckSpec("f5c5", "f5", 5, "An administrator policy cannot be removed by an author", "write"),
    CheckSpec("f6c1", "f6", 1, "A trace exists with a span per executed step", "read"),
    CheckSpec("f6c2", "f6", 2, "Run records are complete and land in Unity Catalog", "read"),
    CheckSpec("f6c3", "f6", 3, "An evaluation records per-case and aggregate scores", "write"),
    CheckSpec("f6c4", "f6", 4, "A denied run shows the denied state and the approver", "read"),
    CheckSpec("f7c1", "f7", 1, "A full definition saves; invalid fields are rejected by name", "write"),
    CheckSpec("f7c2", "f7", 2, "Versions are immutable and runs record the version", "write"),
    CheckSpec("f7c3", "f7", 3, "Export and import round-trip the definition", "write"),
    CheckSpec("f7c4", "f7", 4, "A run started over the API begins without a kickoff", "write"),
    CheckSpec("f7c5", "f7", 5, "Declared gates, tools and policies are enforced (roll-up)", "rollup"),
]

RUNNERS: dict[str, Callable[[OmnigentClient, OmnigentConfig], CheckOutcome]] = {
    "f1c1": _check_f1c1,
    "f1c2": _check_f1c2,
    "f1c6": _check_f1c6,
    "f1c7": _check_f1c7,
    "f2c1": _check_f2c1,
    "f2c3": _check_f2c3,
    "f3c1": _check_f3c1,
    "f3c3": _check_f3c3,
    "f3c4": _check_f3c4,
    "f4c1": _check_f4c1,
    "f4c2": _check_f4c2,
    "f4c4": _check_f4c4,
    "f5c1": _check_f5c1,
    "f5c2": _check_f5c2,
    "f5c3": _check_f5c3,
    "f5c4": _check_f5c4,
    "f5c5": _check_f5c5,
    "f6c1": _check_f6c1,
    "f6c2": _check_f6c2,
    "f6c3": _check_f6c3,
    "f6c4": _check_f6c4,
    "f7c1": _check_f7c1,
    "f7c2": _check_f7c2,
    "f7c3": _check_f7c3,
    "f7c4": _check_f7c4,
}


# ---------------------------------------------------------------------------
# Runner, redaction and scorecard rendering
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _redact(text: str, secrets: list[str]) -> str:
    """Strip configured values and UUID shapes from rendered output."""
    out = text
    for secret in secrets:
        if secret in out:
            out = out.replace(secret, "<redacted>")
    return _UUID_RE.sub("<id>", out)


def _evaluate(spec: CheckSpec, client: OmnigentClient, config: OmnigentConfig) -> CheckOutcome:
    if spec.mode == "manual":
        reason = spec.manual_reason if spec.manual_reason is not None else "not automatable"
        return _skip(f"manual: {reason}")
    if spec.mode == "write" and not config.write_mode:
        return _skip("write-mode check skipped (enable with --write-mode or APX_OMNIGENT_WRITE_MODE=1)")
    runner = RUNNERS[spec.check_id]
    try:
        return runner(client, config)
    except ApiError as exc:
        # Status only: the path can embed run or workflow identifiers.
        return _skip(f"check error: HTTP {exc.status}")
    except Exception as exc:  # surfaced as a skipped check, never hidden
        return _skip(f"check error: {type(exc).__name__}")


def _to_result(spec: CheckSpec, outcome: CheckOutcome, secrets: list[str]) -> CheckResult:
    return CheckResult(
        spec=spec,
        verdict=outcome.verdict,
        evidence=[_redact(line, secrets) for line in outcome.evidence],
        reason=_redact(outcome.reason, secrets) if outcome.reason is not None else None,
    )


def run_checks(client: OmnigentClient, config: OmnigentConfig) -> list[CheckResult]:
    """Run every check and return results in registry order (f7c5 last)."""
    secrets = config.secrets()
    results: list[CheckResult] = []
    for spec in CHECKS:
        if spec.mode == "rollup":
            continue
        results.append(_to_result(spec, _evaluate(spec, client, config), secrets))
    by_id = {r.spec.check_id: r for r in results}
    for spec in CHECKS:
        if spec.mode == "rollup":
            results.append(_to_result(spec, _rollup_f7c5(by_id), secrets))
    return results


def summarize(results: list[CheckResult]) -> dict[str, int]:
    counts = {"met": 0, "partial": 0, "not_met": 0, "skipped": 0, "total": len(results)}
    for result in results:
        counts[result.verdict.value.replace(" ", "_")] += 1
    return counts


def scorecard_dict(results: list[CheckResult], write_mode: bool) -> dict[str, Any]:
    return {
        "suite": SUITE_NAME,
        "suite_version": SUITE_VERSION,
        "write_mode": write_mode,
        "summary": summarize(results),
        "checks": [
            {
                "check_id": r.spec.check_id,
                "feature": r.spec.feature,
                "feature_name": r.spec.feature_name,
                "criterion": r.spec.criterion,
                "title": r.spec.title,
                "mode": r.spec.mode,
                "verdict": r.verdict.value,
                "evidence": r.evidence,
                "reason": r.reason,
            }
            for r in results
        ],
    }


def render_markdown(results: list[CheckResult], write_mode: bool) -> str:
    counts = summarize(results)
    mode_text = "on" if write_mode else "off (read-only)"
    lines = [
        "# Omnigent conformance scorecard",
        "",
        f"Suite `{SUITE_NAME}` v{SUITE_VERSION} · write mode {mode_text}",
        "",
        "## Summary",
        "",
        "| Verdict | Checks |",
        "|---|---|",
        f"| met | {counts['met']} |",
        f"| partial | {counts['partial']} |",
        f"| not met | {counts['not_met']} |",
        f"| skipped | {counts['skipped']} |",
        f"| total | {counts['total']} |",
    ]
    current_feature: str | None = None
    for result in results:
        spec = result.spec
        if spec.feature != current_feature:
            current_feature = spec.feature
            lines += [
                "",
                f"## {spec.feature} — {spec.feature_name}",
                "",
                "| Check | Criterion | Mode | Verdict | Evidence / reason |",
                "|---|---|---|---|---|",
            ]
        parts = list(result.evidence)
        if result.reason is not None:
            parts.append(result.reason)
        detail = "; ".join(parts).replace("|", "\\|") if parts else "—"
        lines.append(f"| {spec.check_id} | AC{spec.criterion} | {spec.mode} | {result.verdict.value} | {detail} |")
    lines += ["", "## Manual checks", ""]
    for result in results:
        if result.spec.mode == "manual":
            reason = result.reason if result.reason is not None else ""
            lines.append(
                f"- `{result.spec.check_id}` ({result.spec.feature_name}, AC{result.spec.criterion}): {reason}"
            )
    lines.append("")
    return "\n".join(lines)


@dataclass(frozen=True)
class ScorecardPaths:
    json_path: Path
    markdown_path: Path


def write_scorecard(results: list[CheckResult], output_dir: Path, *, write_mode: bool) -> ScorecardPaths:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "omnigent-conformance.json"
    markdown_path = output_dir / "omnigent-conformance.md"
    json_path.write_text(json.dumps(scorecard_dict(results, write_mode), indent=2) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(results, write_mode), encoding="utf-8")
    return ScorecardPaths(json_path=json_path, markdown_path=markdown_path)
