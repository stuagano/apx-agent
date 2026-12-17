"""Tests for the Omnigent conformance suite (#1422).

Every test uses a fake client with recorded responses — no live calls.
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
    OmnigentConfig,
    Verdict,
    _rollup_f7c5,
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

    def list_workflow_versions(self, workflow_id: str) -> list[dict[str, Any]]:
        return self._next("list_workflow_versions", [])

    def export_workflow(self, workflow_id: str) -> dict[str, Any]:
        return self._next("export_workflow", {})

    def list_policies(self, workflow_id: str) -> list[dict[str, Any]]:
        return self._next("list_policies", [])

    def list_runs(self, workflow_id: str) -> list[dict[str, Any]]:
        return self._next("list_runs", [])

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._next("get_run", {})

    def get_run_steps(self, run_id: str) -> list[dict[str, Any]]:
        return self._next("get_run_steps", [])

    def get_run_trace(self, run_id: str) -> dict[str, Any]:
        return self._next("get_run_trace", {})

    def get_run_approvals(self, run_id: str) -> list[dict[str, Any]]:
        return self._next("get_run_approvals", [])

    def get_run_policy_decisions(self, run_id: str) -> list[dict[str, Any]]:
        return self._next("get_run_policy_decisions", [])

    def get_evaluation(self, evaluation_id: str) -> dict[str, Any]:
        return self._next("get_evaluation", {})

    def create_workflow(self, definition: dict[str, Any]) -> dict[str, Any]:
        return self._next("create_workflow", {"id": "wf-created"})

    def update_workflow(self, workflow_id: str, definition: dict[str, Any]) -> dict[str, Any]:
        return self._next("update_workflow", {})

    def delete_workflow(self, workflow_id: str) -> None:
        self._next("delete_workflow", None)

    def import_workflow(self, definition: dict[str, Any]) -> dict[str, Any]:
        return self._next("import_workflow", {"id": "wf-imported"})

    def start_run(
        self,
        workflow_id: str,
        run_input: dict[str, Any],
        *,
        version: int | None = None,
        budget_usd: float | None = None,
    ) -> dict[str, Any]:
        return self._next("start_run", {"id": "run-1", "status": "running"})

    def cancel_run(self, run_id: str) -> None:
        self._next("cancel_run", None)

    def resume_run(self, run_id: str) -> None:
        self._next("resume_run", None)

    def submit_gate_decision(self, run_id: str, gate_id: str, decision: str) -> None:
        self._next("submit_gate_decision", None)

    def create_scheduled_task(self, workflow_id: str, run_at: str) -> dict[str, Any]:
        return self._next("create_scheduled_task", {"id": "task-1"})

    def attach_policy(self, workflow_id: str, policy: dict[str, Any]) -> dict[str, Any]:
        return self._next("attach_policy", {"id": "pol-1"})

    def detach_policy(self, workflow_id: str, policy_id: str) -> None:
        self._next("detach_policy", None)

    def delete_policy(self, policy_id: str) -> None:
        self._next("delete_policy", None)

    def start_evaluation(self, workflow_id: str, dataset: str) -> dict[str, Any]:
        return self._next("start_evaluation", {"id": "ev-1"})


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
        "eval_dataset": None,
        "run_budget_usd": 0.05,
        "poll_attempts": 4,
        "poll_interval_s": 0.0,
        "timeout_s": 1.0,
    }
    base.update(overrides)
    return OmnigentConfig(**base)


def _run_single(check_id: str, client: FakeOmnigentClient, config: OmnigentConfig | None = None) -> CheckResult:
    """Run one check's runner directly, so queued fakes stay deterministic."""
    cfg = config if config is not None else _config()
    outcome = RUNNERS[check_id](client, cfg)
    spec = next(s for s in CHECKS if s.check_id == check_id)
    return _to_result(spec, outcome, cfg.secrets())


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


def test_f1c1_met_when_denial_stops_dependents() -> None:
    client = FakeOmnigentClient()
    client.responses["get_run_approvals"] = [[{"gate_id": "g1", "step_key": "approve", "status": "pending"}]]
    client.responses["get_run"] = [{"id": "run-1", "status": "denied"}]
    client.responses["get_run_steps"] = [[
        {"step_key": "intake", "status": "done", "attempt": 1},
        {"step_key": "approve", "status": "failed", "attempt": 1},
        {"step_key": "publish", "status": "pending", "depends_on": ["approve"]},
    ]]
    result = _run_single("f1c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.MET
    assert "submit_gate_decision" in client.calls


def test_f1c1_not_met_when_dependents_start() -> None:
    client = FakeOmnigentClient()
    client.responses["get_run_approvals"] = [[{"gate_id": "g1", "step_key": "approve", "status": "pending"}]]
    client.responses["get_run"] = [{"id": "run-1", "status": "done"}]
    client.responses["get_run_steps"] = [[
        {"step_key": "approve", "status": "done", "attempt": 1},
        {"step_key": "publish", "status": "done", "attempt": 1, "depends_on": ["approve"]},
    ]]
    result = _run_single("f1c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.NOT_MET


def test_f1c2_met_when_decisions_carry_identity() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    client.responses["get_run_approvals"] = [[
        {
            "gate_id": "g1",
            "decision": "approved",
            "decided_by": "user@example.com",
            "decided_at": "2026-01-01T00:00:00Z",
        },
    ]]
    result = _run_single("f1c2", client)
    assert result.verdict is Verdict.MET


def test_f1c2_partial_when_decided_by_unknown() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    client.responses["get_run_approvals"] = [[
        {"gate_id": "g1", "decision": "denied", "decided_by": "unknown", "decided_at": None},
    ]]
    result = _run_single("f1c2", client)
    assert result.verdict is Verdict.PARTIAL


def test_f1c2_not_met_without_decisions() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    result = _run_single("f1c2", client)
    assert result.verdict is Verdict.NOT_MET


def test_f2c1_met_when_resume_reuses_outputs() -> None:
    client = FakeOmnigentClient()
    client.responses["get_run_steps"] = [
        [{"step_key": "calibrate", "status": "done", "attempt": 1}],
        [
            {"step_key": "calibrate", "status": "done", "attempt": 1, "output": {"rate": "x"}},
            {
                "step_key": "compound",
                "status": "done",
                "attempt": 1,
                "depends_on": ["calibrate"],
                "inputs": {"calibrate": {"rate": "x"}},
            },
        ],
    ]
    client.responses["get_run"] = [{"id": "run-1", "status": "done"}]
    result = _run_single("f2c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.MET
    assert "cancel_run" in client.calls
    assert "resume_run" in client.calls


def test_f2c1_not_met_when_a_step_re_executes() -> None:
    client = FakeOmnigentClient()
    client.responses["get_run_steps"] = [
        [{"step_key": "calibrate", "status": "done", "attempt": 1}],
        [
            {"step_key": "calibrate", "status": "done", "attempt": 1, "output": {"rate": "x"}},
            {"step_key": "calibrate", "status": "done", "attempt": 2, "output": {"rate": "x"}},
        ],
    ]
    client.responses["get_run"] = [{"id": "run-1", "status": "done"}]
    result = _run_single("f2c1", client, _config(write_mode=True))
    assert result.verdict is Verdict.NOT_MET


def test_f3c1_met_when_task_fires_without_entitlement_refusals() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [
        [],
        [{"id": "run-9", "status": "running"}],
    ]
    client.responses["get_run"] = [{"id": "run-9", "status": "done"}]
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
        [{"id": "run-9", "status": "running"}],
    ]
    client.responses["get_run"] = [{"id": "run-9", "status": "failed"}]
    client.responses["get_run_steps"] = [[
        {
            "step_key": "query",
            "status": "failed",
            "error": "This API is disabled for users without the databricks-sql-access or "
            "workspace-consume entitlements",
        },
    ]]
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


def test_f5c4_met_with_complete_allow_and_deny_log() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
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
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    client.responses["get_run_policy_decisions"] = [[
        {"policy": "deny-genie", "action": "genie.query", "verdict": "deny"},
    ]]
    result = _run_single("f5c4", client)
    assert result.verdict is Verdict.PARTIAL


def test_f5c4_not_met_with_empty_log() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    result = _run_single("f5c4", client)
    assert result.verdict is Verdict.NOT_MET


def test_f6c1_met_with_a_span_per_step() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    client.responses["get_run_steps"] = [[
        {"step_key": "intake", "status": "done"},
        {"step_key": "price", "status": "done"},
    ]]
    client.responses["get_run_trace"] = [{
        "spans": [
            {"id": "s1", "kind": "step", "name": "intake"},
            {"id": "s2", "kind": "step", "name": "price"},
        ],
    }]
    result = _run_single("f6c1", client)
    assert result.verdict is Verdict.MET


def test_f6c1_partial_when_a_step_lacks_a_span() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    client.responses["get_run_steps"] = [[
        {"step_key": "intake", "status": "done"},
        {"step_key": "price", "status": "done"},
    ]]
    client.responses["get_run_trace"] = [{"spans": [{"id": "s1", "kind": "step", "name": "intake"}]}]
    result = _run_single("f6c1", client)
    assert result.verdict is Verdict.PARTIAL


def test_f6c1_not_met_without_a_trace() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    client.responses["get_run_steps"] = [[{"step_key": "intake", "status": "done"}]]
    result = _run_single("f6c1", client)
    assert result.verdict is Verdict.NOT_MET


def test_f6c2_met_with_complete_records_and_uc_residency() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    client.responses["get_run"] = [{
        "id": "run-1",
        "workflow_version": 3,
        "requester": "user@example.com",
        "status": "done",
        "audit_table": "catalog.schema.workflow_runs",
    }]
    client.responses["get_run_steps"] = [[{"step_key": "intake", "status": "done", "started_at": "t"}]]
    client.responses["get_run_approvals"] = [[
        {"decision": "approved", "decided_by": "user@example.com", "decided_at": "t"},
    ]]
    client.responses["get_run_policy_decisions"] = [[
        {"time": "t", "policy": "p", "principal": "user@example.com", "action": "a", "verdict": "allow"},
    ]]
    result = _run_single("f6c2", client)
    assert result.verdict is Verdict.MET


def test_f6c2_not_met_when_core_records_missing() -> None:
    client = FakeOmnigentClient()
    client.responses["list_runs"] = [[{"id": "run-1", "status": "done"}]]
    client.responses["get_run"] = [{"id": "run-1", "status": "done"}]
    result = _run_single("f6c2", client)
    assert result.verdict is Verdict.NOT_MET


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
