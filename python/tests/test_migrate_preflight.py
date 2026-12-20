"""Tests for the migrate preflight (#1522) — fakes only, never a live workspace."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from databricks.sdk.errors import DatabricksError
from databricks.sdk.service.supervisoragents import SupervisorAgent, Tool

from apx_agent import cli
from apx_agent._doctor import Check, Status
from apx_agent.migrate.preflight import (
    DEFAULT_MIGRATE_MODEL,
    PROMPT_FILENAME,
    PreflightReport,
    build_prompt,
    run_preflight,
    supervisor_resource_name,
    write_prompt,
)

_AGS = "supervisor-agents/ag"


@pytest.fixture(autouse=True)
def _auth_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve the doctor's auth check from env and fake the live round-trip."""
    monkeypatch.setenv("DATABRICKS_HOST", "https://fake.cloud.databricks.com")
    monkeypatch.setenv("DATABRICKS_TOKEN", "fake-token")
    live = MagicMock()
    live.config.host = "https://fake.cloud.databricks.com"
    live.current_user.me.return_value = SimpleNamespace(user_name="preflight-user")
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", MagicMock(return_value=live))


def _fake_ws(tools: tuple[Tool, ...]) -> MagicMock:
    """A workspace client answering every preflight read with a pass."""
    ws = MagicMock()
    ws.supervisor_agents.get_supervisor_agent.return_value = SupervisorAgent(
        display_name="Sales Supervisor", instructions="Answer sales questions.")
    ws.supervisor_agents.list_tools.return_value = iter(tools)
    ws.supervisor_agents.get_tool.return_value = tools[0] if tools else None
    ws.apps.list.return_value = iter([SimpleNamespace(name="an-app")])
    ws.warehouses.list.return_value = iter([SimpleNamespace(name="Starter", warehouse_id="w1")])
    ws.api_client.do.return_value = {"name": "system.ai.claude-sonnet-4-6"}
    return ws


def _tool(tool_id: str, tool_type: str = "genie_space") -> Tool:
    return Tool(tool_type=tool_type, tool_id=tool_id, name=f"{_AGS}/tools/{tool_id}")


@pytest.mark.parametrize("given,expected", [
    ("ag", _AGS),
    (_AGS, _AGS),
    (f"{_AGS}/", _AGS),
])
def test_resource_name_accepts_bare_id_and_full_name(given: str, expected: str) -> None:
    assert supervisor_resource_name(given) == expected


def test_passing_preflight_reports_ok_writes_prompt_and_only_reads(tmp_path: Path) -> None:
    ws = _fake_ws((_tool("sales"), _tool("fn", tool_type="uc_function")))
    out = tmp_path / PROMPT_FILENAME
    report = run_preflight("ag", ws=ws, output=out)
    assert report.ok
    assert [check.status for check in report.checks] == [Status.OK] * 8
    assert report.prompt_path == out
    text = out.read_text()
    assert f"{_AGS} (Sales Supervisor)" in text
    assert "Answer sales questions." in text
    assert "- sales (genie_space)" in text
    assert "export-supervisor" in text
    mutating = ("create", "update", "delete", "set_")
    assert not any(call[0].split(".")[-1].startswith(mutating) for call in ws.mock_calls)


def test_unreadable_supervisor_fails_with_fix_and_writes_nothing(tmp_path: Path) -> None:
    ws = _fake_ws(())
    ws.supervisor_agents.get_supervisor_agent.side_effect = DatabricksError(
        "denied", error_code="PERMISSION_DENIED")
    out = tmp_path / PROMPT_FILENAME
    report = run_preflight("ag", ws=ws, output=out)
    assert not report.ok
    assert not out.exists()
    supervisor_check = report.checks[2]
    assert supervisor_check.status is Status.FAIL
    assert supervisor_check.fix is not None
    assert "CAN_QUERY" in supervisor_check.fix


def test_unreadable_tools_fail_per_tool(tmp_path: Path) -> None:
    ws = _fake_ws((_tool("sales"), _tool("fn", tool_type="uc_function")))
    ws.supervisor_agents.get_tool.side_effect = DatabricksError(
        "denied", error_code="PERMISSION_DENIED")
    report = run_preflight("ag", ws=ws, output=tmp_path / PROMPT_FILENAME)
    assert not report.ok
    tool_checks = [check for check in report.checks if check.name.startswith("Tool ")]
    assert [(check.name, check.status) for check in tool_checks] == [
        ("Tool sales", Status.FAIL), ("Tool fn", Status.FAIL)]
    assert all(check.fix for check in tool_checks)


def test_no_tools_warns_but_still_passes(tmp_path: Path) -> None:
    ws = _fake_ws(())
    out = tmp_path / PROMPT_FILENAME
    report = run_preflight("ag", ws=ws, output=out)
    tools_check = next(check for check in report.checks if check.name == "Supervisor tools")
    assert tools_check.status is Status.WARN
    assert report.ok and out.exists()


def test_disabled_apps_fails(tmp_path: Path) -> None:
    ws = _fake_ws(())
    ws.apps.list.side_effect = DatabricksError("Apps feature is disabled", error_code="FEATURE_DISABLED")
    report = run_preflight("ag", ws=ws, output=tmp_path / PROMPT_FILENAME)
    apps_check = next(check for check in report.checks if check.name == "Databricks Apps")
    assert apps_check.status is Status.FAIL
    assert apps_check.fix is not None
    assert "admin" in apps_check.fix


def test_no_warehouse_fails(tmp_path: Path) -> None:
    ws = _fake_ws(())
    ws.warehouses.list.return_value = iter(())
    report = run_preflight("ag", ws=ws, output=tmp_path / PROMPT_FILENAME)
    warehouse_check = next(check for check in report.checks if check.name == "SQL warehouse")
    assert warehouse_check.status is Status.FAIL
    assert warehouse_check.fix is not None
    assert "Create one" in warehouse_check.fix


def test_missing_model_service_fails(tmp_path: Path) -> None:
    ws = _fake_ws(())
    ws.api_client.do.side_effect = DatabricksError("not found", error_code="NOT_FOUND")
    report = run_preflight("ag", ws=ws, output=tmp_path / PROMPT_FILENAME)
    model_check = next(check for check in report.checks if check.name.startswith("Model service"))
    assert model_check.status is Status.FAIL


def test_auth_failure_skips_live_checks_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("DATABRICKS_HOST", "DATABRICKS_TOKEN", "DATABRICKS_CLIENT_ID",
                "DATABRICKS_CONFIG_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("apx_agent.cli._databrickscfg_profiles", lambda: ["a", "b"])
    ws = _fake_ws(())
    out = tmp_path / PROMPT_FILENAME
    report = run_preflight("ag", ws=ws, output=out)
    assert not report.ok
    assert ws.mock_calls == []
    assert not out.exists()
    assert report.checks[1].status is Status.SKIP


def test_cli_preflight_prints_failures_and_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    def fake_run(supervisor: str, *, model: str = DEFAULT_MIGRATE_MODEL,
                 output: Path | None = None) -> PreflightReport:
        captured["supervisor"] = supervisor
        return PreflightReport(supervisor="supervisor-agents/ag", checks=(
            Check("Supervisor (supervisor-agents/ag)", Status.FAIL, "could not read", "ask the owner"),
        ))

    monkeypatch.setattr("apx_agent.migrate.preflight.run_preflight", fake_run)
    result = CliRunner().invoke(cli.main, ["migrate", "preflight", "ag"])
    assert result.exit_code == 1, result.output
    assert captured["supervisor"] == "ag"
    assert "ask the owner" in result.output


def test_cli_preflight_pass_reports_the_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "prompt.md"

    def fake_run(supervisor: str, *, model: str = DEFAULT_MIGRATE_MODEL,
                 output: Path | None = None) -> PreflightReport:
        assert output == out
        out.write_text("filled-in prompt")
        return PreflightReport(supervisor=_AGS, checks=(Check("All", Status.OK, "ok", None),),
                               prompt_path=out)

    monkeypatch.setattr("apx_agent.migrate.preflight.run_preflight", fake_run)
    result = CliRunner().invoke(cli.main, ["migrate", "preflight", "ag", "--output", str(out)])
    assert result.exit_code == 0, result.output
    assert f"wrote {out}" in result.output


def test_write_prompt_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.md"
    target.write_text("existing")
    link = tmp_path / "link.md"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        write_prompt(link, "new text")
    assert target.read_text() == "existing"


def test_build_prompt_without_record_or_tools() -> None:
    text = build_prompt(_AGS, None, None)
    assert f"Supervisor: {_AGS}" in text
    assert "read-only" in text


def test_build_prompt_points_at_bundled_skill() -> None:
    text = build_prompt(_AGS, None, None)
    assert "migrate-agent-bricks/SKILL.md" in text


def test_bundled_skill_ships_with_front_matter() -> None:
    from importlib.resources import files

    text = (files("apx_agent") / "_skills" / "migrate-agent-bricks" / "SKILL.md").read_text()
    assert text.startswith("---\n")
    assert "name:" in text and "description:" in text
