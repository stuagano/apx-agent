"""CLI surfaces for the agent-registry routing ledger (#1439).

`agents list` merges registry-only rows and hides expired/retired ones unless
--include-stale; `agents cleanup` retires expired rows — dry-run by default,
never deleting. All SQL is faked; no workspace calls happen.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from apx_agent._registry import RegistryTables
from apx_agent.cli import main

_TABLE = "c.apx.agent_registry"
_TABLES = RegistryTables(_TABLE, "c.apx.agent_tools")

_LIVE = {
    "agent_id": "a", "name": "live-agent", "stage": "prod", "runtime_target": "app",
    "endpoint_url": "https://fake.cloud.databricks.com/apps/live", "expires_at": None,
    "updated_at": 100.0,
}
_EXPIRED = {
    "agent_id": "b", "name": "old-agent", "stage": "preview", "runtime_target": "sandbox",
    "endpoint_url": None, "expires_at": 1.0, "updated_at": 90.0,
}
_RETIRED = {
    "agent_id": "d", "name": "dead-agent", "stage": "retired", "runtime_target": "sandbox",
    "endpoint_url": None, "expires_at": None, "updated_at": 80.0,
}


def _capture(calls: list[str], rows_for: dict[str, list[dict]]):
    def _fake(_ws, sql, warehouse_id=None, **_kw):
        flat = " ".join(sql.split())
        calls.append(flat)
        for marker, rows in rows_for.items():
            if marker in flat:
                return rows
        return []

    return _fake


def _stub_list_environment(monkeypatch: pytest.MonkeyPatch, calls: list[str], rows: list[dict]):
    monkeypatch.setattr("apx_agent.cli._require_sdk", lambda profile: MagicMock())
    monkeypatch.setattr("apx_agent.cli._fleet_resolve", lambda *a, **k: [])
    monkeypatch.setattr("apx_agent._apps_discovery.discover_app_agents", lambda ws, **k: [])
    monkeypatch.setattr("apx_agent.cli._read_apx_agent_config", lambda *a, **k: {})
    monkeypatch.setattr("apx_agent.cli._cli_registry_tables", lambda *a, **k: _TABLES)
    monkeypatch.setattr(
        "apx_agent._sql.run_sql", _capture(calls, {f"FROM {_TABLE}": rows})
    )


def test_agents_list_hides_stale_registry_rows_by_default(monkeypatch):
    calls: list[str] = []
    _stub_list_environment(monkeypatch, calls, [_LIVE, _EXPIRED, _RETIRED])
    result = CliRunner().invoke(main, ["agents", "list"])
    assert result.exit_code == 0, result.output
    assert "live-agent" in result.output
    assert "old-agent" not in result.output  # expired
    assert "dead-agent" not in result.output  # retired
    assert "registry:app/prod" in result.output


def test_agents_list_shows_stale_rows_with_the_flag(monkeypatch):
    calls: list[str] = []
    _stub_list_environment(monkeypatch, calls, [_LIVE, _EXPIRED, _RETIRED])
    result = CliRunner().invoke(main, ["agents", "list", "--include-stale"])
    assert result.exit_code == 0, result.output
    assert "live-agent" in result.output
    assert "old-agent" in result.output
    assert "dead-agent" in result.output
    assert "sandbox/retired" in result.output


def test_agents_list_json_keeps_a_parseable_payload(monkeypatch):
    calls: list[str] = []
    _stub_list_environment(monkeypatch, calls, [_LIVE, _EXPIRED])
    result = CliRunner().invoke(main, ["agents", "list", "--format", "json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert [r["agent_name"] for r in rows] == ["live-agent"]
    assert rows[0]["stage"] == "prod"


def test_agents_list_survives_an_unreadable_registry(monkeypatch):
    monkeypatch.setattr("apx_agent.cli._require_sdk", lambda profile: MagicMock())
    monkeypatch.setattr("apx_agent.cli._fleet_resolve", lambda *a, **k: [])
    monkeypatch.setattr("apx_agent._apps_discovery.discover_app_agents", lambda ws, **k: [])
    monkeypatch.setattr("apx_agent.cli._read_apx_agent_config", lambda *a, **k: {})
    monkeypatch.setattr("apx_agent.cli._cli_registry_tables", lambda *a, **k: _TABLES)

    def _denied(_ws, sql, warehouse_id=None, **_kw):
        raise RuntimeError("PERMISSION_DENIED")

    monkeypatch.setattr("apx_agent._sql.run_sql", _denied)
    result = CliRunner().invoke(main, ["agents", "list", "--format", "json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []  # json stays parseable


def _stub_cleanup_environment(monkeypatch: pytest.MonkeyPatch, calls: list[str], rows: list[dict]):
    monkeypatch.setattr(
        "apx_agent.cli._connect_workspace",
        lambda profile: (MagicMock(), SimpleNamespace(host="https://fake.cloud.databricks.com")),
    )
    monkeypatch.setattr("apx_agent.cli._read_apx_agent_config", lambda *a, **k: {})
    monkeypatch.setattr("apx_agent.cli._cli_registry_tables", lambda *a, **k: _TABLES)
    monkeypatch.setattr(
        "apx_agent._sql.run_sql", _capture(calls, {"SELECT agent_id": rows})
    )


def test_cleanup_is_a_dry_run_by_default(monkeypatch):
    calls: list[str] = []
    _stub_cleanup_environment(monkeypatch, calls, [dict(_EXPIRED)])
    result = CliRunner().invoke(main, ["agents", "cleanup"])
    assert result.exit_code == 0, result.output
    assert "would retire 1 expired row(s)" in result.output
    assert "old-agent" in result.output
    assert "Dry-run" in result.output
    assert not any(s.startswith("UPDATE") for s in calls)
    assert not any("DELETE" in s for s in calls)


def test_cleanup_apply_retires_expired_rows_without_deleting(monkeypatch):
    calls: list[str] = []
    _stub_cleanup_environment(monkeypatch, calls, [dict(_EXPIRED)])
    result = CliRunner().invoke(main, ["agents", "cleanup", "--apply"])
    assert result.exit_code == 0, result.output
    assert "retired 1 expired row(s)" in result.output
    update = next(s for s in calls if s.startswith("UPDATE"))
    assert update.startswith(f"UPDATE {_TABLE} SET stage = 'retired'")
    assert not any("DELETE" in s for s in calls)


def test_cleanup_json_reports_the_dry_run(monkeypatch):
    calls: list[str] = []
    _stub_cleanup_environment(monkeypatch, calls, [dict(_EXPIRED)])
    result = CliRunner().invoke(main, ["agents", "cleanup", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["dry_run"] is True
    assert payload["registry_table"] == _TABLE
    assert [r["name"] for r in payload["rows"]] == ["old-agent"]


def test_cleanup_with_nothing_expired_says_so(monkeypatch):
    calls: list[str] = []
    _stub_cleanup_environment(monkeypatch, calls, [])
    result = CliRunner().invoke(main, ["agents", "cleanup"])
    assert result.exit_code == 0, result.output
    assert "No expired rows" in result.output
    assert not any(s.startswith("UPDATE") for s in calls)
