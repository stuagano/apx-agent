"""Tests for the Omnigent conformance suite (#1422).

Every test uses a fake client with recorded responses — no live calls. The
response shapes mirror sanitized samples of the managed Omnigent API: runs
listed under ``data`` from ``GET /v1/workflows/{id}/runs``, run detail
through the run's session (``GET /v1/sessions/{id}`` plus ``/journal`` and
``/items``), and approvals as ``function_call`` items named
``mcp__omnigent__sys_workflow_request_input`` answered by the
``function_call_output`` with the same ``call_id``.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from apx_agent._omnigent_conformance import (
    READ_METHODS,
    RUNNERS,
    CHECKS,
    ApiError,
    CheckOutcome,
    CheckResult,
    ConfigError,
    HttpOmnigentClient,
    OmnigentClient,
    OmnigentConfig,
    Verdict,
    _content_text,
    _resolve_run,
    _rollup_f7c5,
    _step_state,
    _to_result,
    config_from_env,
    render_markdown,
    run_checks,
    scorecard_dict,
    write_scorecard,
)
from apx_agent.cli import main


class FakeOmnigentClient:
    """Records every call and returns queued responses (the last one repeats).

    A queue entry that is an ``ApiError`` is raised instead of returned.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.responses: dict[str, list[Any]] = {}

    def _next(self, method: str, default: Any) -> Any:
        self.calls.append(method)
        queue = self.responses.get(method)
        if not queue:
            return default
        value = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(value, ApiError):
            raise value
        return value

    def get_info(self) -> dict[str, Any]:
        return self._next("get_info", {})

    def get_workflow(self, workflow_id: str) -> dict[str, Any]:
        return self._next("get_workflow", {})

    def list_runs(self, workflow_id: str) -> list[dict[str, Any]]:
        return self._next("list_runs", [])

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._next("get_session", {})

    def get_session_journal(self, session_id: str) -> list[dict[str, Any]]:
        return self._next("get_session_journal", [])

    def get_session_items(self, session_id: str) -> list[dict[str, Any]]:
        return self._next("get_session_items", [])

    def get_session_owner(self, session_id: str) -> dict[str, Any]:
        return self._next("get_session_owner", {})

    def list_policies(self) -> list[dict[str, Any]]:
        return self._next("list_policies", [])

    def list_policy_registry(self) -> list[dict[str, Any]]:
        return self._next("list_policy_registry", [])

    def get_session_policies(self, session_id: str) -> list[dict[str, Any]]:
        return self._next("get_session_policies", [])

    def list_workflow_versions(self, workflow_id: str) -> list[dict[str, Any]]:
        return self._next("list_workflow_versions", [])

    def export_workflow(self, workflow_id: str) -> dict[str, Any]:
        return self._next("export_workflow", {})

    def get_run_trace(self, run_id: str) -> dict[str, Any]:
        return self._next("get_run_trace", {})

    def get_run_policy_decisions(self, run_id: str) -> list[dict[str, Any]]:
        return self._next("get_run_policy_decisions", [])

    def list_evaluations(self) -> list[dict[str, Any]]:
        return self._next("list_evaluations", [])

    def create_workflow(self, definition: dict[str, Any]) -> dict[str, Any]:
        return self._next("create_workflow", {"id": "wf-created"})

    def delete_workflow(self, workflow_id: str) -> None:
        self._next("delete_workflow", None)

    def start_run(
        self,
        workflow_id: str,
        run_input: dict[str, Any],
        *,
        budget_usd: float | None = None,
    ) -> dict[str, Any]:
        return self._next("start_run", {"id": "run-1"})

    def cancel_run(self, run_id: str) -> None:
        self._next("cancel_run", None)

    def resume_run(self, run_id: str) -> None:
        self._next("resume_run", None)

    def submit_gate_decision(self, session_id: str, call_id: str, decision: str) -> None:
        self._next("submit_gate_decision", None)

    def create_scheduled_task(self, workflow_id: str, run_at: str) -> dict[str, Any]:
        return self._next("create_scheduled_task", {"id": "task-1"})

    def attach_policy(self, workflow_id: str, policy: dict[str, Any]) -> dict[str, Any]:
        return self._next("attach_policy", {"id": "pol-1"})

    def detach_policy(self, workflow_id: str, policy_id: str) -> None:
        self._next("detach_policy", None)

    def delete_policy(self, policy_id: str) -> None:
        self._next("delete_policy", None)


def _config(**overrides: Any) -> OmnigentConfig:
    base: dict[str, Any] = {
        "base_url": "https://omnigent.example.invalid",
        "token": "conformance-test-token",
        "workflow_id": "wf-test",
        "run_id": None,
        "catalog": None,
        "schema": None,
        "write_mode": False,
        "echo_workflow_id": None,
        "scoped_workflow_id": None,
        "other_table": None,
        "run_budget_usd": 0.05,
        "poll_attempts": 4,
        "poll_interval_s": 0.0,
        "timeout_s": 1.0,
    }
    base.update(overrides)
    return OmnigentConfig(**base)


def _run_single(check_id: str, client: OmnigentClient, config: OmnigentConfig | None = None) -> CheckResult:
    """Run one check's runner directly, so queued fakes stay deterministic."""
    cfg = config if config is not None else _config()
    outcome = RUNNERS[check_id](client, cfg)
    spec = next(s for s in CHECKS if s.check_id == check_id)
    return _to_result(spec, outcome, cfg.secrets())


# ---------------------------------------------------------------------------
# Sanitized response shapes of the managed Omnigent API
# ---------------------------------------------------------------------------


def _status_entry(step: str, status: str, position: int, text: str | None = None) -> dict[str, Any]:
    return {
        "id": f"entry_{step}_{position}",
        "position": position,
        "created_at": 1000 + position,
        "step": step,
        "author": {"type": "agent"},
        "kind": "status",
        "content": {"status": status, "text": text},
    }


def _run_shape(**overrides: Any) -> dict[str, Any]:
    """A run as listed by ``GET /v1/workflows/{id}/runs`` (under ``data``)."""
    run: dict[str, Any] = {
        "id": "run_example_1",
        "workflow_id": "wf_example",
        "plan_graph_revision": "rev_example",
        "session_id": "sess_example",
        "title": "example run 1",
        "started_at": 1000,
        "session_status": "idle",
        "progress": {"total": 2, "started": 0, "done": 2, "needs_input": 0, "failed": 0},
        "steps": [
            {"id": "intake", "name": "Capture the request", "goal": "goal", "depends_on": []},
            {"id": "approval", "name": "Reviewer approval", "goal": "goal", "depends_on": ["intake"]},
        ],
        "statuses": [
            _status_entry("intake", "done", 2, "brief written"),
            _status_entry("approval", "done", 9, "Approved: accepted; approver identity not reported"),
        ],
    }
    run.update(overrides)
    return run


def _approval_items(
    *,
    answered: bool = True,
    answer: str = "approve",
    with_identity: bool = False,
    with_timestamp: bool = True,
) -> list[dict[str, Any]]:
    """Session items carrying one approval request (and, when answered, its
    matching ``function_call_output``)."""
    items: list[dict[str, Any]] = [{
        "id": "item_approval",
        "type": "function_call",
        "status": "completed",
        "created_at": 1005,
        "name": "mcp__omnigent__sys_workflow_request_input",
        "arguments": json.dumps({"step": "approval", "questions": [{"question": "Approve?"}]}),
        "call_id": "call_approval",
    }]
    if answered:
        output: dict[str, Any] = {
            "id": "item_approval_out",
            "type": "function_call_output",
            "status": "completed",
            "call_id": "call_approval",
            "output": json.dumps([{
                "type": "text",
                "text": json.dumps({"answered": True, "answers": [{"question": "Approve?", "answer": answer}]}),
            }]),
        }
        if with_timestamp:
            output["created_at"] = 1006
        if with_identity:
            output["decided_by"] = "user@example.com"
        items.append(output)
    return items


def _journal_shape() -> list[dict[str, Any]]:
    """Step-status entries as in ``GET /v1/sessions/{id}/journal`` (under ``data``)."""
    return [
        _status_entry("intake", "done", 2, "brief written"),
        _status_entry("approval", "done", 9, "Approved: accepted; approver identity not reported"),
    ]


# ---------------------------------------------------------------------------
# Registry and configuration
# ---------------------------------------------------------------------------


def test_every_acceptance_criterion_has_a_check() -> None:
    counts: dict[str, int] = {}
    seen: set[str] = set()
    for spec in CHECKS:
        counts[spec.feature] = counts.get(spec.feature, 0) + 1
        assert spec.check_id not in seen
        seen.add(spec.check_id)
        assert spec.mode in {"read", "write", "manual", "rollup"}
        if spec.mode == "manual":
            assert spec.manual_reason
        elif spec.mode != "rollup":
            assert spec.check_id in RUNNERS
    assert counts == {"f1": 7, "f2": 5, "f3": 5, "f4": 4, "f5": 5, "f6": 4, "f7": 5}


def test_missing_config_names_each_missing_setting() -> None:
    with pytest.raises(ConfigError) as excinfo:
        config_from_env({})
    message = str(excinfo.value)
    assert "APX_OMNIGENT_BASE_URL" in message
    assert "APX_OMNIGENT_TOKEN" in message
    assert "APX_OMNIGENT_WORKFLOW_ID" in message


def test_config_resolves_env_and_write_mode() -> None:
    config = config_from_env({
        "APX_OMNIGENT_BASE_URL": "https://omnigent.example.invalid",
        "APX_OMNIGENT_TOKEN": "conformance-test-token",
        "APX_OMNIGENT_WORKFLOW_ID": "wf-env",
        "APX_OMNIGENT_WRITE_MODE": "1",
    })
    assert config.write_mode is True
    assert config.workflow_id == "wf-env"


# ---------------------------------------------------------------------------
# HTTP client — the probed paths and the "data" list envelope
# ---------------------------------------------------------------------------


def test_http_client_uses_the_probed_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class _Response:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _fake_urlopen(request: Any, timeout: float = 0) -> _Response:
        calls.append(f"{request.get_method()} {request.full_url}")
        path = request.full_url.split("/v1/", 1)[1]
        if path.startswith("workflows/wf_example/runs"):
            return _Response({"object": "list", "data": [{"id": "run_example_1"}], "next_cursor": None})
        if path.startswith("sessions/sess_example/journal") or path.startswith("sessions/sess_example/items"):
            return _Response({"object": "list", "data": [{"id": "entry_1"}], "has_more": False})
        if path == "policies" or path == "policy-registry" or path.endswith("/policies"):
            return _Response({"object": "list", "data": []})
        if path.endswith("/owner"):
            return _Response({"owner": "user@example.com"})
        return _Response({"id": "sess_example"})

    monkeypatch.setattr("apx_agent._omnigent_conformance.urllib.request.urlopen", _fake_urlopen)
    client = HttpOmnigentClient("https://omnigent.example.invalid", "conformance-test-token")
    assert client.list_runs("wf_example") == [{"id": "run_example_1"}]
    assert client.get_session_journal("sess_example") == [{"id": "entry_1"}]
    assert client.get_session_items("sess_example") == [{"id": "entry_1"}]
    assert client.get_session("sess_example") == {"id": "sess_example"}
    assert client.get_session_owner("sess_example") == {"owner": "user@example.com"}
    assert client.list_policies() == []
    assert client.list_policy_registry() == []
    assert client.get_session_policies("sess_example") == []
    assert calls == [
        "GET https://omnigent.example.invalid/v1/workflows/wf_example/runs?limit=50",
        "GET https://omnigent.example.invalid/v1/sessions/sess_example/journal?limit=100",
        "GET https://omnigent.example.invalid/v1/sessions/sess_example/items?limit=100",
        "GET https://omnigent.example.invalid/v1/sessions/sess_example",
        "GET https://omnigent.example.invalid/v1/sessions/sess_example/owner",
        "GET https://omnigent.example.invalid/v1/policies",
        "GET https://omnigent.example.invalid/v1/policy-registry",
        "GET https://omnigent.example.invalid/v1/sessions/sess_example/policies",
    ]


class _PayloadResponse:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def __enter__(self) -> _PayloadResponse:
        return self

    def __exit__(self, *args: Any) -> bool:
        return False

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


def _http_client(
    monkeypatch: pytest.MonkeyPatch, handler: Any, calls: list[str]
) -> HttpOmnigentClient:
    """An HttpOmnigentClient over a recording urlopen fake.

    ``handler`` maps the request path (after ``/v1/``) to the payload to
    return; it raises on any unexpected path. Requested paths are appended
    to ``calls``.
    """

    def _fake_urlopen(request: Any, timeout: float = 0) -> _PayloadResponse:
        path = request.full_url.split("/v1/", 1)[1]
        calls.append(path)
        return _PayloadResponse(handler(path))

    monkeypatch.setattr("apx_agent._omnigent_conformance.urllib.request.urlopen", _fake_urlopen)
    return HttpOmnigentClient("https://omnigent.example.invalid", "conformance-test-token")


def _fill_item(n: int) -> dict[str, Any]:
    """A filler session item, as on the probed multi-page session."""
    return {
        "id": f"item_example_fill_{n:03d}",
        "type": "function_call",
        "status": "completed",
        "created_at": 1000 + n,
        "name": "Bash",
        "arguments": json.dumps({"command": "echo step"}),
        "call_id": f"call_example_fill_{n:03d}",
    }


def test_list_runs_pages_backwards_with_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runs list pages backwards: ``before=<next_cursor>`` fetches the
    next page until ``next_cursor`` is null (probed live)."""

    def _handler(path: str) -> Any:
        if path == "workflows/wf_example/runs?limit=50":
            return {
                "object": "list",
                "data": [{"id": "run_example_1"}],
                "next_cursor": "cursor_example_page1",
            }
        if path == "workflows/wf_example/runs?limit=50&before=cursor_example_page1":
            return {"object": "list", "data": [{"id": "run_example_21"}], "next_cursor": None}
        raise AssertionError(f"unexpected path {path}")

    calls: list[str] = []
    client = _http_client(monkeypatch, _handler, calls)
    assert client.list_runs("wf_example") == [{"id": "run_example_1"}, {"id": "run_example_21"}]
    assert calls == [
        "workflows/wf_example/runs?limit=50",
        "workflows/wf_example/runs?limit=50&before=cursor_example_page1",
    ]


def test_session_lists_page_forward_with_after(monkeypatch: pytest.MonkeyPatch) -> None:
    """Session items and the journal page forward with ``after=<last_id>``
    while ``has_more`` is true (probed live)."""

    def _handler(path: str) -> Any:
        if path == "sessions/sess_example/items?limit=100":
            return {"object": "list", "data": [_fill_item(n) for n in range(100)], "has_more": True}
        if path == "sessions/sess_example/items?limit=100&after=item_example_fill_099":
            return {"object": "list", "data": [_fill_item(100)], "has_more": False}
        if path == "sessions/sess_example/journal?limit=100":
            return {
                "object": "list",
                "data": [_status_entry("intake", "done", n) for n in range(100)],
                "has_more": True,
            }
        if path == "sessions/sess_example/journal?limit=100&after=entry_intake_99":
            return {"object": "list", "data": [_status_entry("intake", "done", 100)], "has_more": False}
        raise AssertionError(f"unexpected path {path}")

    calls: list[str] = []
    client = _http_client(monkeypatch, _handler, calls)
    items = client.get_session_items("sess_example")
    journal = client.get_session_journal("sess_example")
    assert len(items) == 101
    assert len(journal) == 101
    assert calls == [
        "sessions/sess_example/items?limit=100",
        "sessions/sess_example/items?limit=100&after=item_example_fill_099",
        "sessions/sess_example/journal?limit=100",
        "sessions/sess_example/journal?limit=100&after=entry_intake_99",
    ]


def test_run_id_resolves_a_run_past_the_first_page(monkeypatch: pytest.MonkeyPatch) -> None:
    def _handler(path: str) -> Any:
        if path == "workflows/wf_example/runs?limit=50":
            return {
                "object": "list",
                "data": [_run_shape()],
                "next_cursor": "cursor_example_page1",
            }
        if path == "workflows/wf_example/runs?limit=50&before=cursor_example_page1":
            return {
                "object": "list",
                "data": [_run_shape(id="run_example_31", session_id="sess_example_31")],
                "next_cursor": None,
            }
        raise AssertionError(f"unexpected path {path}")

    calls: list[str] = []
    client = _http_client(monkeypatch, _handler, calls)
    run = _resolve_run(client, _config(workflow_id="wf_example", run_id="run_example_31"))
    assert run is not None
    assert run["id"] == "run_example_31"
    assert calls == [
        "workflows/wf_example/runs?limit=50",
        "workflows/wf_example/runs?limit=50&before=cursor_example_page1",
    ]


# ---------------------------------------------------------------------------
# Read-only by default; write mode opt-in
# ---------------------------------------------------------------------------


def test_read_only_mode_makes_no_write_calls() -> None:
    client = FakeOmnigentClient()
    results = run_checks(client, _config())
    write_calls = [c for c in client.calls if c not in READ_METHODS]
    assert write_calls == []
    write_results = [r for r in results if r.spec.mode == "write"]
    assert write_results
    for result in write_results:
        assert result.verdict is Verdict.SKIPPED
        assert result.reason is not None and "write-mode" in result.reason
    manual = [r for r in results if r.spec.mode == "manual"]
    assert len(manual) == 9
    for result in manual:
        assert result.verdict is Verdict.SKIPPED
        assert result.reason is not None and result.reason.startswith("manual:")


def test_write_mode_runs_write_checks() -> None:
    client = FakeOmnigentClient()
    run_checks(client, _config(write_mode=True))
    assert "start_run" in client.calls
    assert "create_workflow" in client.calls
    assert "attach_policy" in client.calls


# ---------------------------------------------------------------------------
# Verdict logic — at least one check per feature, all with fake responses
# ---------------------------------------------------------------------------


def _pending_gate_run() -> dict[str, Any]:
    return _run_shape(
        progress={"total": 3, "started": 2, "done": 1, "needs_input": 1, "failed": 0},
        steps=[
            {"id": "intake", "name": "i", "goal": "g", "depends_on": []},
            {"id": "approval", "name": "a", "goal": "g", "depends_on": ["intake"]},
            {"id": "summary", "name": "s", "goal": "g", "depends_on": ["approval"]},
        ],
        statuses=[
            _status_entry("intake", "done", 2, "brief written"),
            _status_entry("approval", "needs_input", 8, "Approve?"),
        ],
    )


def _denied_run(*, dependent_started: bool) -> dict[str, Any]:
    statuses = [
        _status_entry("intake", "done", 2, "brief written"),
        _status_entry("approval", "done", 9, "Denied: rejected; approver identity not reported"),
    ]
    if dependent_started:
        statuses.append(_status_entry("summary", "started", 10))
    return _run_shape(
        progress={"total": 3, "started": 2, "done": 2, "needs_input": 0, "failed": 0},
        steps=[
            {"id": "intake", "name": "i", "goal": "g", "depends_on": []},
            {"id": "approval", "name": "a", "goal": "g", "depends_on": ["intake"]},
            {"id": "summary", "name": "s", "goal": "g", "depends_on": ["approval"]},
        ],
        statuses=statuses,
    )


def test_f1c1_met_when_denial_stops_dependents() -> None:
    client = FakeOmnigentClient()
    client.responses["start_run"] = [{"id": "run_example_1"}]
    client.responses["list_runs"] = [
        [_pending_gate_run()],
        [_denied_run(dependent_started=False)],
    ]
    client.responses["get_session_items"] = [
        _approval_items(answered=False),
        _approval_items(answer="deny"),
    ]
    result = _run_single("f1c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.MET
    assert "submit_gate_decision" in client.calls


def test_f1c1_not_met_when_dependents_start() -> None:
    client = FakeOmnigentClient()
    client.responses["start_run"] = [{"id": "run_example_1"}]
    client.responses["list_runs"] = [
        [_pending_gate_run()],
        [_denied_run(dependent_started=True)],
    ]
    client.responses["get_session_items"] = [
        _approval_items(answered=False),
        _approval_items(answer="deny"),
    ]
    result = _run_single("f1c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.NOT_MET


def test_f1c2_not_met_when_decisions_lack_approver_identity() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [_approval_items()]
    result = _run_single("f1c2", client)
    assert result.verdict is Verdict.NOT_MET
    assert result.evidence == [
        "1 approval decision(s) recorded",
        "1 without an approver identity",
        "0 without a timestamp",
    ]


def test_f1c2_partial_when_a_decision_lacks_only_the_timestamp() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [
        _approval_items(with_identity=True, with_timestamp=False)
    ]
    result = _run_single("f1c2", client)
    assert result.verdict is Verdict.PARTIAL
    assert result.evidence == [
        "1 approval decision(s) recorded",
        "0 without an approver identity",
        "1 without a timestamp",
    ]


def test_f1c2_met_when_decisions_carry_identity() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [_approval_items(with_identity=True)]
    result = _run_single("f1c2", client)
    assert result.verdict is Verdict.MET


def test_f1c2_not_met_without_decisions() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [[]]
    result = _run_single("f1c2", client)
    assert result.verdict is Verdict.NOT_MET


def _checkpoint_run(statuses: list[dict[str, Any]]) -> dict[str, Any]:
    return _run_shape(
        progress={"total": 2, "started": 0, "done": 2, "needs_input": 0, "failed": 0},
        steps=[
            {"id": "calibrate", "name": "c", "goal": "g", "depends_on": []},
            {"id": "compound", "name": "c2", "goal": "g", "depends_on": ["calibrate"]},
        ],
        statuses=statuses,
    )


def test_f2c1_met_when_resume_completes_dependents_without_reruns() -> None:
    client = FakeOmnigentClient()
    client.responses["start_run"] = [{"id": "run_example_1"}]
    client.responses["list_runs"] = [
        [_checkpoint_run([_status_entry("calibrate", "done", 2)])],
        [_checkpoint_run([
            _status_entry("calibrate", "started", 1),
            _status_entry("calibrate", "done", 2),
            _status_entry("compound", "started", 3),
            _status_entry("compound", "done", 4),
        ])],
    ]
    result = _run_single("f2c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.MET
    assert "cancel_run" in client.calls
    assert "resume_run" in client.calls


def test_f2c1_not_met_when_a_step_re_executes() -> None:
    client = FakeOmnigentClient()
    client.responses["start_run"] = [{"id": "run_example_1"}]
    client.responses["list_runs"] = [
        [_checkpoint_run([_status_entry("calibrate", "done", 2)])],
        [_checkpoint_run([
            _status_entry("calibrate", "started", 1),
            _status_entry("calibrate", "done", 2),
            _status_entry("compound", "started", 3),
            _status_entry("compound", "done", 4),
            _status_entry("calibrate", "started", 5),
            _status_entry("calibrate", "done", 6),
        ])],
    ]
    result = _run_single("f2c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.NOT_MET


def _scheduled_run(progress: dict[str, Any]) -> dict[str, Any]:
    return _run_shape(id="run_9", session_id="sess_9", progress=progress, statuses=[])


def test_f3c1_met_when_task_fires_without_entitlement_refusals() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [
        [],
        [_scheduled_run({"total": 2, "started": 1, "done": 0, "needs_input": 0, "failed": 0})],
        [_scheduled_run({"total": 2, "started": 0, "done": 2, "needs_input": 0, "failed": 0})],
    ]
    result = _run_single("f3c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.MET


def test_f3c1_not_met_when_task_never_fires() -> None:
    client = FakeOmnigentClient()
    result = _run_single("f3c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.NOT_MET


def test_f3c1_partial_on_entitlement_refusal() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [
        [],
        [_scheduled_run({"total": 2, "started": 1, "done": 0, "needs_input": 0, "failed": 0})],
        [_scheduled_run({"total": 2, "started": 0, "done": 2, "needs_input": 0, "failed": 0})],
    ]
    client.responses["get_session_items"] = [[{
        "id": "item_err",
        "type": "function_call_output",
        "status": "completed",
        "call_id": "call_sql",
        "output": json.dumps([{
            "type": "text",
            "text": "This API is disabled for users without the databricks-sql-access entitlement",
        }]),
    }]]
    result = _run_single("f3c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.PARTIAL


def test_f4c2_met_with_typed_parameter_schema() -> None:
    client = FakeOmnigentClient()
    client.responses["get_workflow"] = [{
        "id": "wf-test",
        "tools": [
            {
                "type": "uc_function",
                "name": "catalog.schema.pricing_function",
                "parameters": [{"name": "symbol", "type": "string", "description": "ticker"}],
            },
        ],
    }]
    result = _run_single("f4c2", client)
    assert result.verdict is Verdict.MET


def test_f4c2_partial_without_parameter_schema() -> None:
    client = FakeOmnigentClient()
    client.responses["get_workflow"] = [{
        "id": "wf-test",
        "tools": [{"type": "uc_function", "name": "catalog.schema.pricing_function"}],
    }]
    result = _run_single("f4c2", client)
    assert result.verdict is Verdict.PARTIAL


def test_f4c2_not_met_without_function_tools() -> None:
    client = FakeOmnigentClient()
    client.responses["get_workflow"] = [{"id": "wf-test", "tools": []}]
    result = _run_single("f4c2", client)
    assert result.verdict is Verdict.NOT_MET


def test_f5c4_not_met_when_no_decision_log_surface() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_run_policy_decisions"] = [ApiError(404, "/v1/runs/run_example_1/policy-decisions")]
    result = _run_single("f5c4", client)
    assert result.verdict is Verdict.NOT_MET
    assert any("no policy-decision log surface" in line for line in result.evidence)


def test_f5c4_met_with_complete_allow_and_deny_log() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_run_policy_decisions"] = [[
        {
            "time": "2026-01-01T00:00:00Z",
            "policy": "allow-pricing",
            "principal": "user@example.com",
            "action": "table.read",
            "verdict": "allow",
        },
        {
            "time": "2026-01-01T00:01:00Z",
            "policy": "deny-genie",
            "principal": "user@example.com",
            "action": "genie.query",
            "verdict": "deny",
        },
    ]]
    result = _run_single("f5c4", client)
    assert result.verdict is Verdict.MET


def test_f5c4_partial_with_missing_fields() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_run_policy_decisions"] = [[
        {"policy": "deny-genie", "action": "genie.query", "verdict": "deny"},
    ]]
    result = _run_single("f5c4", client)
    assert result.verdict is Verdict.PARTIAL


def test_f5c4_not_met_with_empty_log() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    result = _run_single("f5c4", client)
    assert result.verdict is Verdict.NOT_MET


def test_f6c1_not_met_when_no_trace_surface() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_run_trace"] = [ApiError(404, "/v1/runs/run_example_1/trace")]
    result = _run_single("f6c1", client)
    assert result.verdict is Verdict.NOT_MET
    assert any("no run-trace surface" in line for line in result.evidence)


def test_f6c1_met_with_a_span_per_step() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_run_trace"] = [{
        "spans": [
            {"id": "s1", "kind": "step", "name": "intake"},
            {"id": "s2", "kind": "step", "name": "approval"},
        ],
    }]
    client.responses["get_session_journal"] = [_journal_shape()]
    result = _run_single("f6c1", client)
    assert result.verdict is Verdict.MET


def test_f6c1_partial_when_a_step_lacks_a_span() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_run_trace"] = [{"spans": [{"id": "s1", "kind": "step", "name": "intake"}]}]
    client.responses["get_session_journal"] = [_journal_shape()]
    result = _run_single("f6c1", client)
    assert result.verdict is Verdict.PARTIAL


def test_f6c2_met_with_complete_records_and_uc_residency() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape(audit_table="example_catalog.example_schema.workflow_runs")]]
    client.responses["get_session_owner"] = [{"owner": "user@example.com"}]
    client.responses["get_session_journal"] = [_journal_shape()]
    client.responses["get_session_items"] = [_approval_items()]
    client.responses["get_run_policy_decisions"] = [[
        {"time": "t", "policy": "p", "principal": "user@example.com", "action": "a", "verdict": "allow"},
    ]]
    result = _run_single("f6c2", client)
    assert result.verdict is Verdict.MET


def test_f6c2_partial_when_no_decision_log_surface() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_owner"] = [{"owner": "user@example.com"}]
    client.responses["get_session_journal"] = [_journal_shape()]
    client.responses["get_session_items"] = [_approval_items()]
    client.responses["get_run_policy_decisions"] = [ApiError(404, "/v1/runs/run_example_1/policy-decisions")]
    result = _run_single("f6c2", client)
    assert result.verdict is Verdict.PARTIAL
    assert any("no policy-decision log surface" in line for line in result.evidence)


def test_f6c2_not_met_when_core_records_missing() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape(plan_graph_revision=None)]]
    result = _run_single("f6c2", client)
    assert result.verdict is Verdict.NOT_MET
    assert any("missing:" in line for line in result.evidence)


def test_f6c3_not_met_when_no_evaluation_surface() -> None:
    client = FakeOmnigentClient()
    client.responses["list_evaluations"] = [ApiError(404, "/v1/evaluations")]
    result = _run_single("f6c3", client)
    assert result.verdict is Verdict.NOT_MET
    assert any("no evaluation surface" in line for line in result.evidence)


def test_f6c3_not_met_without_evaluations() -> None:
    client = FakeOmnigentClient()
    result = _run_single("f6c3", client)
    assert result.verdict is Verdict.NOT_MET


def test_f6c3_met_with_per_case_and_aggregate_scores() -> None:
    client = FakeOmnigentClient()
    client.responses["list_evaluations"] = [[
        {"id": "ev_example", "cases": [{"case": "c1", "score": 1.0}], "aggregate": {"mean": 1.0}},
    ]]
    result = _run_single("f6c3", client)
    assert result.verdict is Verdict.MET


def test_f6c3_partial_without_scores() -> None:
    client = FakeOmnigentClient()
    client.responses["list_evaluations"] = [[{"id": "ev_example"}]]
    result = _run_single("f6c3", client)
    assert result.verdict is Verdict.PARTIAL


def test_f6c4_partial_when_denial_lacks_approver_identity() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [_approval_items(answer="deny")]
    result = _run_single("f6c4", client)
    assert result.verdict is Verdict.PARTIAL


def test_f6c4_met_when_denial_records_the_approver() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [_approval_items(answer="deny", with_identity=True)]
    result = _run_single("f6c4", client)
    assert result.verdict is Verdict.MET


def test_f6c4_skipped_without_a_denied_run() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [_approval_items(answer="approve")]
    client.responses["get_session_journal"] = [_journal_shape()]
    result = _run_single("f6c4", client)
    assert result.verdict is Verdict.SKIPPED


def test_f6c4_not_met_when_a_denied_run_records_no_decision() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [[]]
    client.responses["get_session_journal"] = [[
        _status_entry("approval", "done", 9, "Denied: rejected; approver identity not reported"),
    ]]
    result = _run_single("f6c4", client)
    assert result.verdict is Verdict.NOT_MET


def test_f6c4_not_met_when_the_journal_says_decision_denied() -> None:
    """The probed denial text starts "decision=denied", not "denied"."""
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [[]]
    client.responses["get_session_journal"] = [[
        _status_entry("approval", "done", 9, "decision=denied (decider unknown); approval.json written"),
    ]]
    result = _run_single("f6c4", client)
    assert result.verdict is Verdict.NOT_MET


def test_f6c4_partial_when_the_answer_says_decision_denied() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[_run_shape()]]
    client.responses["get_session_items"] = [_approval_items(answer="decision=denied")]
    result = _run_single("f6c4", client)
    assert result.verdict is Verdict.PARTIAL


def test_f6c4_inspects_the_configured_run_only() -> None:
    client = FakeOmnigentClient()
    denied = _run_shape(id="run_example_denied")
    client.responses["list_runs"] = [[_run_shape(), denied]]
    client.responses["get_session_items"] = [_approval_items(answer="deny", with_identity=True)]
    result = _run_single("f6c4", client, _config(run_id="run_example_denied"))
    assert result.verdict is Verdict.MET
    assert client.calls.count("get_session_items") == 1


def test_f6c4_finds_a_denied_run_past_page_one_with_the_denial_past_item_100(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probed workspace shape: the denied run sits on runs page 2 and its
    approval request and "deny" answer sit past item 100 of its session."""

    def _handler(path: str) -> Any:
        if path == "workflows/wf_example/runs?limit=50":
            return {
                "object": "list",
                "data": [_run_shape(id="run_example_1", session_id="sess_example_1")],
                "next_cursor": "cursor_example_page1",
            }
        if path == "workflows/wf_example/runs?limit=50&before=cursor_example_page1":
            return {
                "object": "list",
                "data": [_run_shape(id="run_example_31", session_id="sess_example_31")],
                "next_cursor": None,
            }
        if path == "sessions/sess_example_1/items?limit=100":
            return {"object": "list", "data": _approval_items(answer="approve"), "has_more": False}
        if path == "sessions/sess_example_1/journal?limit=100":
            return {"object": "list", "data": _journal_shape(), "has_more": False}
        if path == "sessions/sess_example_31/items?limit=100":
            return {"object": "list", "data": [_fill_item(n) for n in range(100)], "has_more": True}
        if path == "sessions/sess_example_31/items?limit=100&after=item_example_fill_099":
            return {"object": "list", "data": _approval_items(answer="deny"), "has_more": False}
        raise AssertionError(f"unexpected path {path}")

    calls: list[str] = []
    client = _http_client(monkeypatch, _handler, calls)
    result = _run_single("f6c4", client, _config(workflow_id="wf_example"))
    assert result.verdict is Verdict.PARTIAL
    assert result.evidence == [
        "1 denial decision(s) recorded",
        "1 without an approver identity",
    ]
    assert "sessions/sess_example_31/items?limit=100&after=item_example_fill_099" in calls


def test_f7c1_met_when_invalid_definition_is_rejected_naming_the_field() -> None:
    client = FakeOmnigentClient()
    client.responses["create_workflow"] = [
        {"id": "wf-created"},
        ApiError(400, "/v1/workflows", '{"field": "output_schema", "message": "must be an object"}'),
    ]
    result = _run_single("f7c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.MET
    assert "delete_workflow" in client.calls  # probe definition cleaned up


def test_f7c1_not_met_when_invalid_definition_is_accepted() -> None:
    client = FakeOmnigentClient()
    client.responses["create_workflow"] = [{"id": "wf-a"}, {"id": "wf-b"}]
    result = _run_single("f7c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.NOT_MET


def test_f7c1_partial_when_rejection_does_not_name_the_field() -> None:
    client = FakeOmnigentClient()
    client.responses["create_workflow"] = [
        {"id": "wf-created"},
        ApiError(400, "/v1/workflows", "bad request"),
    ]
    result = _run_single("f7c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.PARTIAL


def test_f7c2_not_met_when_no_versions_surface() -> None:
    client = FakeOmnigentClient()
    client.responses["list_workflow_versions"] = [ApiError(404, "/v1/workflows/wf_example/versions")]
    result = _run_single("f7c2", client)
    assert result.verdict is Verdict.NOT_MET
    assert any("no workflow-versions surface" in line for line in result.evidence)


def test_f7c2_not_met_when_versions_empty() -> None:
    client = FakeOmnigentClient()
    result = _run_single("f7c2", client)
    assert result.verdict is Verdict.NOT_MET


def test_f7c2_met_when_runs_record_the_revision() -> None:
    client = FakeOmnigentClient()
    client.responses["list_workflow_versions"] = [[{"version": 1}, {"version": 2}]]
    client.responses["list_runs"] = [[_run_shape()]]
    result = _run_single("f7c2", client)
    assert result.verdict is Verdict.MET


def test_f7c2_partial_when_a_run_records_no_revision() -> None:
    client = FakeOmnigentClient()
    client.responses["list_workflow_versions"] = [[{"version": 1}]]
    client.responses["list_runs"] = [[_run_shape(plan_graph_revision=None)]]
    result = _run_single("f7c2", client)
    assert result.verdict is Verdict.PARTIAL


def test_f7c3_not_met_when_no_export_surface() -> None:
    client = FakeOmnigentClient()
    client.responses["export_workflow"] = [ApiError(404, "/v1/workflows/wf_example/export")]
    result = _run_single("f7c3", client)
    assert result.verdict is Verdict.NOT_MET
    assert any("no workflow export surface" in line for line in result.evidence)


def test_f7c3_not_met_when_export_returns_no_definition() -> None:
    client = FakeOmnigentClient()
    result = _run_single("f7c3", client)
    assert result.verdict is Verdict.NOT_MET


def test_f7c3_partial_when_export_exists_without_import() -> None:
    client = FakeOmnigentClient()
    client.responses["export_workflow"] = [{"id": "wf_example", "steps": [{"id": "intake"}]}]
    result = _run_single("f7c3", client)
    assert result.verdict is Verdict.PARTIAL


def _fabricated(check_id: str, verdict: Verdict) -> CheckResult:
    spec = next(s for s in CHECKS if s.check_id == check_id)
    return CheckResult(spec=spec, verdict=verdict, evidence=[], reason=None)


def test_f7c5_rolls_up_enforcement_checks() -> None:
    by_id = {
        "f1c1": _fabricated("f1c1", Verdict.MET),
        "f4c1": _fabricated("f4c1", Verdict.MET),
        "f5c1": _fabricated("f5c1", Verdict.MET),
    }
    assert _rollup_f7c5(by_id).verdict is Verdict.MET

    by_id["f4c1"] = _fabricated("f4c1", Verdict.NOT_MET)
    assert _rollup_f7c5(by_id).verdict is Verdict.NOT_MET

    by_id["f4c1"] = _fabricated("f4c1", Verdict.PARTIAL)
    assert _rollup_f7c5(by_id).verdict is Verdict.PARTIAL

    skipped = {cid: _fabricated(cid, Verdict.SKIPPED) for cid in ("f1c1", "f4c1", "f5c1")}
    assert _rollup_f7c5(skipped).verdict is Verdict.SKIPPED


# ---------------------------------------------------------------------------
# Status entry content field lookup
# ---------------------------------------------------------------------------


def test_step_state_reads_status_and_content_text_reads_text() -> None:
    entry = {"content": {"status": "done", "text": "step finished"}}
    assert _step_state(entry) == "done"
    assert _content_text(entry) == "step finished"


def test_content_helpers_return_none_for_non_mapping_content() -> None:
    assert _step_state({"content": "done"}) is None
    assert _content_text({"content": "some text"}) is None
    assert _step_state({}) is None
    assert _content_text({}) is None


def test_content_helpers_return_none_for_missing_key() -> None:
    entry = {"content": {"other": "value"}}
    assert _step_state(entry) is None
    assert _content_text(entry) is None


@pytest.mark.parametrize("bad", ["", "   ", 7, None, ["done"]])
def test_content_helpers_return_none_for_blank_or_non_string_value(bad: Any) -> None:
    assert _step_state({"content": {"status": bad}}) is None
    assert _content_text({"content": {"text": bad}}) is None


def test_content_helpers_return_the_string_unchanged() -> None:
    assert _step_state({"content": {"status": " in progress "}}) == " in progress "
    assert _content_text({"content": {"text": "needs approval"}}) == "needs approval"


# ---------------------------------------------------------------------------
# Redaction and scorecard output
# ---------------------------------------------------------------------------


def test_output_redacts_config_values_and_uuid_shapes() -> None:
    config = _config()
    poisoned = CheckOutcome(
        Verdict.PARTIAL,
        [
            "token conformance-test-token seen at https://omnigent.example.invalid "
            f"for wf-test and run {uuid.uuid4()}"
        ],
        None,
    )
    spec = next(s for s in CHECKS if s.check_id == "f1c2")
    redacted = _to_result(spec, poisoned, config.secrets())
    blob = json.dumps(scorecard_dict([redacted], write_mode=False))
    assert "conformance-test-token" not in blob
    assert "omnigent.example.invalid" not in blob
    assert "wf-test" not in blob
    assert "<id>" in blob
    markdown = render_markdown([redacted], write_mode=False)
    assert "conformance-test-token" not in markdown
    assert "omnigent.example.invalid" not in markdown


def test_scorecard_files_written_with_full_mapping(tmp_path: Path) -> None:
    results = run_checks(FakeOmnigentClient(), _config())
    paths = write_scorecard(results, tmp_path, write_mode=False)
    data = json.loads(paths.json_path.read_text(encoding="utf-8"))
    assert data["suite"] == "omnigent-conformance"
    assert len(data["checks"]) == 35
    assert data["summary"]["total"] == 35
    for check in data["checks"]:
        assert {"check_id", "feature", "feature_name", "criterion", "mode", "verdict"} <= set(check)
    markdown = paths.markdown_path.read_text(encoding="utf-8")
    assert "## f1 — Enforced, recorded approvals" in markdown
    assert "| f1c2 | AC2 | read |" in markdown
    assert "## Manual checks" in markdown


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def test_cli_fails_naming_missing_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("APX_OMNIGENT_BASE_URL", "APX_OMNIGENT_TOKEN", "APX_OMNIGENT_WORKFLOW_ID"):
        monkeypatch.delenv(name, raising=False)
    result = CliRunner().invoke(main, ["omnigent", "check"])
    assert result.exit_code != 0
    assert "APX_OMNIGENT_BASE_URL" in result.output
    assert "APX_OMNIGENT_TOKEN" in result.output
    assert "APX_OMNIGENT_WORKFLOW_ID" in result.output


def test_cli_runs_suite_and_writes_scorecard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = FakeOmnigentClient()
    monkeypatch.setattr(
        "apx_agent._omnigent_conformance.HttpOmnigentClient",
        lambda *args, **kwargs: fake,
    )
    result = CliRunner().invoke(
        main,
        [
            "omnigent",
            "check",
            "--base-url",
            "https://omnigent.example.invalid",
            "--token",
            "conformance-test-token",
            "--workflow-id",
            "wf-test",
            "--output-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "f1c2" in result.output
    assert "met 0" in result.output
    assert json.loads((tmp_path / "omnigent-conformance.json").read_text(encoding="utf-8"))[
        "summary"
    ]["total"] == 35
