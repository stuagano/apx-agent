"""#1343: a freshly scaffolded agent.toml passes the deploy checks for the agent it ships with.

The data template's tools need a request user, so its scaffold writes
``[auth.user] required = true`` with the scopes ``check_agent_toml`` demands;
the base template has no such tools and keeps ``required = false`` until one
is added. Both must pass ``check_agent_toml`` as scaffolded — a mismatch here
is what used to fail the first ``preview up`` / ``agents deploy``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from apx_agent import cli
from apx_agent._agent_toml import check_agent_toml, load_agent_toml
from apx_agent._apps_authorization import compile_authorization_plan
from apx_agent._doctor import Check, Status
from apx_agent._inspection import _load_agent_config
from apx_agent._project_gen import _load_project_agent
from apx_agent._settings import resolve_settings


@pytest.fixture(autouse=True)
def _offline_scaffold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_make_ws_for_scaffold", lambda *_: None)
    monkeypatch.setattr(cli, "_schema_manifest_for_scaffold", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_probe_first_table", lambda *a: None)
    monkeypatch.setattr(cli, "_discover_default_data", lambda *a: None)
    for var in ("CI", "GITHUB_ACTIONS", "GITHUB_HEAD_REF"):
        monkeypatch.delenv(var, raising=False)


def _scaffold(tmp_path: Path, template: str) -> Path:
    result = CliRunner().invoke(
        cli.main,
        ["agents", "scaffold", "orders", "--here", "--dir", str(tmp_path),
         "--template", template, "--no-interactive"],
    )
    assert result.exit_code == 0, result.output
    return tmp_path / "orders"


def _check_fails(root: Path) -> list[Check]:
    """check_agent_toml FAILs on the scaffold's own inputs — what deploy runs."""
    agent = _load_project_agent(root)
    config = resolve_settings(agent, _load_agent_config(pyproject_path=root / "pyproject.toml"))
    plan = compile_authorization_plan(agent, model=config.model, agent_identity=config.identity)
    return [c for c in check_agent_toml(root, agent, plan, config) if c.status is Status.FAIL]


def test_base_template_scaffolds_required_false_and_passes_checks(tmp_path: Path) -> None:
    root = _scaffold(tmp_path, "base")
    project = load_agent_toml(root)
    assert project is not None
    assert bool(project.user_auth.required) is False
    assert list(project.user_auth.additional_api_scopes) == []
    assert _check_fails(root) == []


def test_data_template_scaffolds_the_request_user_and_demanded_scopes(tmp_path: Path) -> None:
    root = _scaffold(tmp_path, "data")
    project = load_agent_toml(root)
    assert project is not None
    assert bool(project.user_auth.required) is True
    assert {"ai-gateway", "sql"} <= {str(s) for s in project.user_auth.additional_api_scopes}
    assert _check_fails(root) == []
