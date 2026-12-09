"""Exercise the installed CLI against controlled cloud boundaries."""

import importlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import click
import pytest
import yaml
from click.testing import CliRunner

from apx_agent import AgentConfig, LlmAgent
from apx_agent._agentbricks_deploy import deploy_native_project, native_model_services, validate_cli_deployment
from apx_agent._llm import model_service_name
from apx_agent._apps_authorization import compile_authorization_plan
from apx_agent._durable_agent import build_native_manifest
from apx_agent._project_gen import _build_databricks_yml, generate_project


@pytest.mark.parametrize("failure", [None, "grant", "rollout"])
def test_installed_cli_rollout_preserves_native_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    from ctk import Artifact, verify
    from databricks_agentbricks.projects.agent_project import AgentProject

    # Production runs the CLI in a child process. Contain its global Click
    # customization while exercising the real command in this test process.
    monkeypatch.setattr(click.UsageError, "show", click.UsageError.show)
    from databricks_agentbricks.cli.app import agentbricks
    from databricks_agentbricks import errors
    from databricks_agentbricks.clients import apps_user_auth_client as user_auth, tracing_client as tracing
    from databricks_agentbricks.clients.api_client_provider import ApiClientProvider
    from databricks_agentbricks.clients.apps_client import AppsClient
    from databricks_agentbricks.services.deployment import tool_access_provisioner as tool_access
    from databricks_agentbricks.services.deployment.app_provisioner import AppProvisioner

    monkeypatch.setattr(errors, "_OUTPUT_MODE", errors._OUTPUT_MODE)

    native = importlib.import_module("databricks_agentbricks.cli.deploy")
    config = AgentConfig(name="proof", target="durable_agent_server",
                         memory={"type": "managed", "store_name": "memory"},
                         session={"type": "managed", "store_name": "sessions"})
    agent = LlmAgent(name="proof")
    plan = compile_authorization_plan(agent, model=config.model)
    (tmp_path / "agent.toml").write_text(build_native_manifest(config=config, authorization_plan=plan, agent=agent))
    sdk = MagicMock()
    sdk.current_user = "owner@example.com"
    sdk.host = "https://workspace.example.com"
    sdk.create_memory_store.return_value = {"name": "memory-stores/memory-id", "display_name": "memory"}
    sdk.create_session_store.return_value = {"name": "session-stores/sessions"}
    sdk.create_runtime_store.return_value = {
        "name": "runtime-stores/agent-bricks-proof",
        "owner": {"app": {"name": "agent-bricks-proof", "service_principal_id": "app-sp"}},
        "storage_backend": {"lakebase": {"branch": "projects/p/branches/b", "database_id": "runtime"}},
    }
    if failure == "grant":
        sdk.grant_session_store_permission.side_effect = errors.AgentCliError("synthetic-secret")
    monkeypatch.setattr(ApiClientProvider, "get", lambda self: sdk)
    monkeypatch.setattr(user_auth, "plan_app_user_scope_update", lambda name, *a, **k: SimpleNamespace(
        name=name, existing_scopes=[]))
    auth = MagicMock()
    monkeypatch.setattr(AppProvisioner, "_reconcile_scoped_app", auth)
    monkeypatch.setattr(AppsClient, "wait_for_active", lambda *a: None)
    monkeypatch.setattr(AppsClient, "get_service_principal", lambda *a: "app-sp")
    monkeypatch.setattr(AppsClient, "get_app_url", lambda *a: "https://proof.databricksapps.com")
    monkeypatch.setattr(tracing, "create_experiment_idempotent", lambda *a: SimpleNamespace(
        experiment_id="experiment", tables=tracing.MLflowTraceTables()))
    monkeypatch.setattr(tracing.TracingClient, "reconcile_app_resources", lambda *a, **k: None)
    monkeypatch.setattr(tool_access, "reconcile_tool_access", lambda *a, **k: None)
    monkeypatch.setattr(tool_access, "finalize_tool_access", lambda *a, **k: None)
    cloud_calls = []

    def cloud(args, profile, **kwargs):
        assert profile == "chosen"
        cloud_calls.append(args)
        if failure == "rollout" and args[:2] == ["apps", "deploy"]:
            raise click.ClickException("synthetic-secret")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(native, "_databricks", cloud)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        assert command[1:3] == ["-m", "databricks_agentbricks.cli.app"]
        assert "--allow-user-scope-update" in command
        assert kwargs["cwd"] == tmp_path
        result = CliRunner().invoke(agentbricks, command[3:])
        return subprocess.CompletedProcess(command, result.exit_code, result.output, "")

    monkeypatch.setattr("apx_agent._agentbricks_deploy.subprocess.run", run)
    app = {"config": {"command": ["python", "-m", "agent_server.start_host"], "env": [
        {"name": "APX_APPS_HOST", "value": "agentbricks"},
        {"name": "TRANSIENT", "value": "synthetic-secret"},
    ]}}
    # The chat model's Unity Gateway service rides the native manifest (#1267).
    model_services = native_model_services(
        [r.identifier for r in plan.service_resources if r.kind == "model_service"],
        model_service_name(config.model),
    )
    assert model_services == {"agent": model_service_name(config.model)}
    kwargs = dict(app=app, app_name="agent-bricks-proof", profile="chosen",
                  experiment_name="/Users/owner/proof", transient_env_keys=["TRANSIENT"],
                  model_services=model_services)
    if failure:
        with pytest.raises(click.ClickException) as error:
            deploy_native_project(tmp_path, **kwargs)
        assert "synthetic-secret" not in str(error.value)
    else:
        result = deploy_native_project(tmp_path, **kwargs)
        assert result["store_grant"] == "granted"
        assert result["trace_experiment_id"] == "experiment"
        # Redeploy must accept the files rewritten by the real CLI.
        deploy_native_project(tmp_path, **kwargs)
        verify(Artifact(str(tmp_path / "agent.toml"), must_contain="[auth.user]"))
        verify(Artifact(str(tmp_path / "agent.toml"), must_contain="[experimental.model_services.agent]"))
        sdk.grant_model_service_execute.assert_called_with(model_services["agent"], "app-sp")
        sdk.create_runtime_store.assert_called_with("agent-bricks-proof", "app-sp", app_name="agent-bricks-proof", retry_transient=True)
    project = AgentProject.load(tmp_path)
    assert project.memory_store == "memory" and project.session_store == "sessions"
    assert project.user_auth.required
    assert project.deployment_name == "agent-bricks-proof"
    assert project.trace_experiment_name == "/Users/owner/proof"
    saved = yaml.safe_load((tmp_path / "app.yaml").read_text())
    env = {entry["name"]: entry["value"] for entry in saved["env"]}
    assert "TRANSIENT" not in env
    assert env["AGENT_MEMORY_STORE"] == "memory-id"
    assert env["AGENT_SESSION_STORE"] == "sessions"
    assert env["DATABRICKS_AGENTBRICKS_RUNTIME_STORE_USERNAME"] == "app-sp"
    assert any(args[:2] == ["apps", "deploy"] for args in cloud_calls)
    assert auth.call_count == len(commands)


@pytest.mark.parametrize("problem", ["profile", "name", "no_run", "resources", "scaling", "target", "env", "index"])
def test_native_preflight_rejects_configuration_loss(tmp_path: Path, problem: str) -> None:
    config = AgentConfig(name="proof", target="durable_agent_server")
    generate_project(config, tmp_path)
    doc = yaml.safe_load(_build_databricks_yml(config))
    app = doc["resources"]["apps"]["proof"]
    assert app["name"] == "agent-bricks-proof"
    original_error_formatter = click.UsageError.show
    validate_cli_deployment(doc, bundle_key="proof", app_name=app["name"], profile="chosen", no_run=False)
    assert click.UsageError.show is original_error_formatter
    if problem == "resources":
        app["resources"] = [{"name": "existing-grant"}]
    elif problem == "scaling":
        app.update(compute_min_instances=1, compute_max_instances=2)
    elif problem == "target":
        doc["targets"]["prod"]["resources"]["jobs"] = {"job": {}}
    elif problem == "env":
        app["config"]["env"].append({"name": "SECRET", "value_from": "resource"})
    elif problem == "index":
        app["config"]["env"].append({"name": "UV_INDEX_URL", "value": "https://custom.example"})
    with pytest.raises(click.ClickException):
        validate_cli_deployment(doc, bundle_key="proof", app_name="old-app" if problem == "name" else app["name"],
                                profile=None if problem == "profile" else "chosen", no_run=problem == "no_run")


@pytest.mark.parametrize("symlink", [False, True])
def test_native_staging_preserves_authored_files(tmp_path: Path, symlink: bool) -> None:
    authored = tmp_path / "authored.yaml"
    authored.write_text("command: [user-command]\n")
    staged = tmp_path / "app.yaml"
    if symlink:
        staged.symlink_to(authored)
    else:
        staged.write_text(authored.read_text())
    with pytest.raises(click.ClickException, match="symlinked|authored"):
        deploy_native_project(tmp_path, app={}, app_name="agent-bricks-proof", profile="chosen",
                              experiment_name=None, transient_env_keys=[], model_services={})
    assert authored.read_text() == "command: [user-command]\n"
    assert staged.read_text() == authored.read_text()


def test_native_source_rebuild_removes_stale_files_and_preserves_sources(tmp_path: Path) -> None:
    from apx_agent._agentbricks_deploy import stage_native_source
    from ctk import Artifact, verify

    generate_project(AgentConfig(name="direct", target="durable_agent_server"), tmp_path)
    assert not (tmp_path / "databricks.yml").exists()
    assert not (tmp_path / "app.yml").exists()
    tools = tmp_path / "tools.py"
    tools.write_text("TOOL_VERSION = 1\n")
    stage_native_source(tmp_path)
    verify(Artifact(str(tmp_path / ".build" / "tools.py"), must_contain="TOOL_VERSION = 1"))
    tools.unlink()
    stage_native_source(tmp_path)
    assert not (tmp_path / ".build" / "tools.py").exists()
    verify(Artifact(str(tmp_path / ".build" / "agent.py"), must_contain="LlmAgent"))
    assert (tmp_path / "agent.py").read_text() == (tmp_path / ".build" / "agent.py").read_text()


def test_optional_yaml_native_input_can_be_rematerialized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import cli as cli_mod
    from apx_agent._inspection import _load_agent_config

    monkeypatch.setattr(cli_mod, "_bake_schema_into_project", lambda *args: False)
    config = AgentConfig(name="direct", target="durable_agent_server", model="first-model")
    spec = tmp_path / "direct.yaml"
    spec.write_text(yaml.safe_dump(config.model_dump(mode="json", exclude_none=True)))
    project = cli_mod._materialize_yaml_project(spec, config, None)
    updated = config.model_copy(update={"model": "updated-model"})
    assert cli_mod._materialize_yaml_project(spec, updated, None) == project
    import runpy
    import sys

    from apx_agent._settings import resolve_settings

    sys.path.insert(0, str(project))
    try:
        agent = runpy.run_path(str(project / "agent.py"))["agent"]
    finally:
        sys.path.remove(str(project))
    effective = resolve_settings(agent, _load_agent_config(pyproject_path=project / "pyproject.toml"))
    assert effective.model_dump() == updated.model_dump()  # 3b-3b: settings live in agent.py
    assert not (project / "databricks.yml").exists()


def test_native_generated_guidance_has_no_bundle_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import cli as cli_mod
    from ctk import Artifact, verify

    monkeypatch.setattr(cli_mod, "_bake_schema_into_project", lambda *args: False)
    monkeypatch.setattr(cli_mod, "_emit_governance_receipt", lambda *args, **kwargs: None)
    cli_mod._materialize_agent(AgentConfig(name="direct", target="durable_agent_server"), tmp_path, force=False)
    verify(Artifact(str(tmp_path / "README.md"), must_contain="--profile <profile>"))
    assert "`agentbricks doctor .` passes" in (tmp_path / "README.md").read_text()
    assert not (tmp_path / "databricks.yml").exists()
    assert not (tmp_path / "scripts" / "quickstart.py").exists()
    assert not (tmp_path / ".env.example").exists()
    assert not (tmp_path / "agent_server").exists()


@pytest.mark.parametrize("deploy", [
    {"backend": "apps_api", "entrypoint": "app"},
    {"backend": "apps_api", "entrypoint": "app", "space": "shared-space"},
])
def test_apps_api_materialize_gets_native_aux_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deploy: dict[str, Any],
) -> None:
    """Apps API projects get the native aux set, App Space included (#1363).

    The README must not claim generated files the Apps API shape does not have:
    ``server.py``/``app.yaml`` are not project files there — APX stages
    ``app.yaml`` into the build at deploy time.
    """
    from apx_agent import cli as cli_mod
    from ctk import Artifact, verify

    monkeypatch.setattr(cli_mod, "_bake_schema_into_project", lambda *args: False)
    monkeypatch.setattr(cli_mod, "_emit_governance_receipt", lambda *args, **kwargs: None)
    cli_mod._materialize_agent(
        AgentConfig(name="direct", target="durable_agent_server", deploy=deploy), tmp_path, force=False,
    )
    verify(Artifact(str(tmp_path / "README.md"), must_contain="--profile <profile>"))
    readme = (tmp_path / "README.md").read_text()
    assert "deploys through the Apps API without a Bundle" in readme
    assert "`server.py` and `app.yaml` are generated by APX" not in readme
    assert "agentbricks doctor" not in readme
    assert (tmp_path / ".gitignore").is_file()
    assert not (tmp_path / "scripts" / "quickstart.py").exists()
    assert not (tmp_path / ".env.example").exists()
    assert not (tmp_path / "databricks.yml").exists()
    assert not (tmp_path / "agent_server").exists()


@pytest.mark.parametrize("config", [
    AgentConfig(name="direct", target="durable_agent_server", deploy={"space": "shared-space"}),
    AgentConfig(name="direct", target="responses_agent"),
])
def test_bundle_and_non_durable_materialize_keep_bundle_aux_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: AgentConfig,
) -> None:
    """Bundle-managed space deploys and non-durable targets keep the
    Bundle-flavored `.env.example`/README/quickstart aux files (#1363)."""
    from apx_agent import cli as cli_mod
    from ctk import Artifact, verify

    monkeypatch.setattr(cli_mod, "_bake_schema_into_project", lambda *args: False)
    monkeypatch.setattr(cli_mod, "_emit_governance_receipt", lambda *args, **kwargs: None)
    cli_mod._materialize_agent(config, tmp_path, force=False)
    verify(Artifact(str(tmp_path / ".env.example"), must_contain="DATABRICKS_CONFIG_PROFILE"))
    verify(Artifact(str(tmp_path / "scripts" / "quickstart.py"), min_bytes=200))
    readme = (tmp_path / "README.md").read_text()
    assert "apx-agent project targeting Databricks Apps" in readme
    assert "agentbricks doctor" not in readme


def test_native_rematerialization_preserves_unrelated_python_project(tmp_path: Path) -> None:
    from apx_agent import cli as cli_mod

    project = tmp_path / "existing"
    project.mkdir()
    (project / "agent.py").write_text("# authored agent\n")
    (project / "pyproject.toml").write_text('[project]\nname = "unrelated"\n')
    with pytest.raises(click.ClickException, match="non-apx directory"):
        cli_mod._materialize_yaml_project(tmp_path / "existing.yaml",
                                         AgentConfig(name="native", target="durable_agent_server"), None)
    assert (project / "agent.py").read_text() == "# authored agent\n"


@pytest.mark.parametrize("hazard", ["unowned", "source-link", "destination-link", "lock-link"])
def test_native_source_staging_fails_closed(tmp_path: Path, hazard: str) -> None:
    from apx_agent._agentbricks_deploy import stage_native_source

    protected = tmp_path / "protected"
    protected.write_text("preserve me")
    if hazard == "unowned":
        (tmp_path / ".build").mkdir()
        (tmp_path / ".build" / "authored.py").write_text("preserve me")
    elif hazard == "source-link":
        (tmp_path / "agent_server").mkdir()
        (tmp_path / "agent_server" / "nested.py").symlink_to(protected)
    elif hazard == "lock-link":
        (tmp_path / "uv.lock").symlink_to(protected)
    else:
        (tmp_path / ".build").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(click.ClickException, match="symlinked|unowned"):
        stage_native_source(tmp_path)
    assert protected.read_text() == "preserve me"
    if hazard == "unowned":
        assert (tmp_path / ".build" / "authored.py").read_text() == "preserve me"


def test_native_prefix_error_points_mcp_names_at_apps_api() -> None:
    from apx_agent._agentbricks_deploy import validate_native_app

    # An mcp- name cannot use the Agent Bricks CLI; the error names the path that keeps it.
    with pytest.raises(click.ClickException, match='backend = "apps_api"'):
        validate_native_app({}, app_name="mcp-data-triage", profile="chosen", no_run=False)


def test_deploy_tolerates_stale_run_manifest_only(tmp_path: Path) -> None:
    """#1145: a killed `agents run` leaves its APX-marker app.yaml; an authored one still refuses."""
    from apx_agent._agentbricks_deploy import MARKER, refuse_root_manifest

    (tmp_path / "app.yaml").write_text(MARKER + "\ncommand: [python]\n")
    refuse_root_manifest(tmp_path, "Native APX deployment")
    (tmp_path / "app.yaml").write_text("command: [python]\n")
    with pytest.raises(click.ClickException, match="existing root manifest"):
        refuse_root_manifest(tmp_path, "Native APX deployment")
    (tmp_path / "app.yaml").unlink()
    (tmp_path / "app.yml").write_text(MARKER + "\n")  # apx never writes app.yml
    with pytest.raises(click.ClickException, match="app.yml"):
        refuse_root_manifest(tmp_path, "Native APX deployment")


@pytest.mark.parametrize("output,mapped", [
    ("Error: Workspace has reached the maximum of 50 managed memory stores. backend-secret", True),
    ("Error: workspace has reached the maximum of managed memory stores backend-secret", True),
    ("Error: backend-secret", False),
])
def test_native_deploy_maps_memory_store_cap_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str, mapped: bool,
) -> None:
    """#1289: the workspace memory-store cap gets an actionable message; raw CLI output stays out."""
    config = AgentConfig(name="proof", target="durable_agent_server",
                         memory={"type": "managed", "store_name": "memory"})
    agent = LlmAgent(name="proof")
    plan = compile_authorization_plan(agent, model=config.model)
    (tmp_path / "agent.toml").write_text(build_native_manifest(config=config, authorization_plan=plan, agent=agent))
    monkeypatch.setattr("apx_agent._agentbricks_deploy.subprocess.run",
                        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "progress\n", output))
    app = {"config": {"command": ["python", "-m", "agent_server.start_host"], "env": []}}
    with pytest.raises(click.ClickException) as error:
        deploy_native_project(tmp_path, app=app, app_name="agent-bricks-proof", profile="chosen",
                              experiment_name=None, transient_env_keys=[], model_services={})
    message = str(error.value)
    assert "backend-secret" not in message
    assert "deploy failed (exit 1)" in message
    assert ("managed memory store limit" in message) is mapped
    assert ("Databricks representative" in message) is mapped
