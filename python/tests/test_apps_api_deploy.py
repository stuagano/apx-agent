"""Apps API deploy: mocked workspace, seven get-or-create steps, four-row routing."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import click
import pytest
import yaml
from click.testing import CliRunner

from apx_agent import AgentConfig, KeywordRouter, LlmAgent
from apx_agent._apps_authorization import AuthorizationPlan, compile_authorization_plan
from apx_agent._durable_agent import build_native_manifest
from apx_agent.cli import main

PYPROJECT = """\
[project]
name = "{name}"
version = "0.1.0"

[tool.apx.deploy]
name = "{name}"
{deploy}
"""


def _config(**deploy: Any) -> AgentConfig:
    return AgentConfig(
        name="proof", target="durable_agent_server",
        deploy={"backend": "apps_api", "entrypoint": "app", **deploy},
        session={"type": "managed", "store_name": "proof-sessions"},
        memory={"type": "managed", "store_name": "proof-memory"},
    )


def _project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "proof"\n')
    (tmp_path / "agent.py").write_text("agent = None\n")
    (tmp_path / "prompts.py").write_text("PROMPT = 'hi'\n")
    return tmp_path


def test_explicit_deploy_resources_preserve_attachments(harness: dict[str, Any]) -> None:
    resources = [
        {"kind": "experiment", "identifier": "1694681152367532", "permission": "CAN_MANAGE"},
        {"kind": "sql_warehouse", "identifier": "e60471096d7311eb", "permission": "CAN_USE"},
        {"kind": "serving_endpoint", "identifier": "databricks-claude-opus-4-8", "permission": "CAN_QUERY"},
    ]
    config = _config(resources=resources)
    agent = LlmAgent(name="proof")
    before = compile_authorization_plan(agent, model=config.model)
    assert build_native_manifest(config=config, authorization_plan=before, agent=agent) == build_native_manifest(
        config=_config(), authorization_plan=before, agent=agent,
    )
    _deploy(harness, config, agent)
    app = harness["ws"].apps.create_update.call_args.kwargs["app"]
    assert [r.as_dict() for r in app.resources] == [
        {"name": r.name, **{key: body}} for r, key, body in zip(app.resources,
            ["experiment", "sql_warehouse", "serving_endpoint"], [
                {"experiment_id": "1694681152367532", "permission": "CAN_MANAGE"},
                {"id": "e60471096d7311eb", "permission": "CAN_USE"},
                {"name": "databricks-claude-opus-4-8", "permission": "CAN_QUERY"},
            ], strict=True)
    ]
    assert app.user_api_scopes == ["sql"]
    assert compile_authorization_plan(agent, model=config.model) == before


@pytest.mark.parametrize("resource", [
    {"kind": "job", "identifier": "123", "permission": "CAN_MANAGE"},
    {"kind": "experiment", "identifier": "123", "permission": "CAN_QUERY"},
    {"kind": "experiment", "identifier": "${EXPERIMENT}", "permission": "CAN_MANAGE"},
    {"kind": "sql_warehouse", "identifier": "../warehouse", "permission": "CAN_USE"},
    {"kind": "serving_endpoint", "identifier": " endpoint ", "permission": "CAN_QUERY"},
    {"kind": "experiment", "identifier": "123", "permission": "CAN_MANAGE", "scope": "all-apis"},
    {"kind": "experiment", "identifier": "123", "permission": "CAN_MANAGE", "secret": "secret-ref"},
])
def test_invalid_deploy_resources_are_rejected(resource: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        _config(resources=[resource])


def test_deploy_resources_roundtrip_and_placement_guards() -> None:
    import tomllib
    from apx_agent._project_gen import _build_pyproject

    resource = {"kind": "experiment", "identifier": "123", "permission": "CAN_MANAGE"}
    config = _config(resources=[resource])
    from apx_agent._inspection import _fold_deploy_table

    loaded = AgentConfig.model_validate(_fold_deploy_table(tomllib.loads(_build_pyproject(config)), {}))
    assert loaded.deploy.resources == config.deploy.resources
    for changes in ({"space": "space"}, {"backend": "agentbricks", "entrypoint": None}):
        with pytest.raises(ValueError, match="dedicated"):
            _config(resources=[resource], **changes)
    with pytest.raises(ValueError, match="Duplicate"):
        _config(resources=[resource, resource])
    with pytest.raises(ValueError, match="durable_agent_server"):
        AgentConfig(name="bad", target="langgraph", deploy=config.deploy)


def test_deploy_resources_reject_derived_collision_before_mutation(harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._apps_api_deploy import deployment_resources
    from apx_agent._resources import ResourceSpec

    resource = {"kind": "sql_warehouse", "identifier": "abc123", "permission": "CAN_USE"}
    plan = AuthorizationPlan((), (), (ResourceSpec("sql_warehouse", "abc123"),), (), ())
    with pytest.raises(click.ClickException, match="collides"):
        deployment_resources(_config(resources=[resource]), plan)
    monkeypatch.setattr("apx_agent._resources._bounded_name", lambda *args: "collision")
    resources = [resource, {"kind": "experiment", "identifier": "123", "permission": "CAN_MANAGE"}]
    with pytest.raises(click.ClickException, match="collides"):
        _deploy(harness, _config(resources=resources), LlmAgent(name="proof"))
    assert harness["state"]["calls"] == []
    assert not (harness["project"] / ".build").exists()


def test_deploy_resources_combine_with_service_resources() -> None:
    from apx_agent._apps_api_deploy import deployment_resources
    from apx_agent._resources import ResourceSpec

    config = _config(resources=[{"kind": "experiment", "identifier": "123", "permission": "CAN_MANAGE"}])
    plan = AuthorizationPlan((), (), (ResourceSpec("sql_warehouse", "abc123"),), (), ())
    result = deployment_resources(config, plan)
    assert result[0]["sql_warehouse"] == {"id": "abc123", "permission": "CAN_USE"}
    assert result[1]["experiment"] == {"experiment_id": "123", "permission": "CAN_MANAGE"}
    assert result == deployment_resources(config, plan)


class _Wait:
    def __init__(self, value: Any) -> None:
        self.value = value

    def result(self) -> Any:
        return self.value


def _app(space: str | None, *, compute: str = "ACTIVE") -> SimpleNamespace:
    return SimpleNamespace(
        name="proof", space=space, description="proof", service_principal_client_id="sp-1",
        compute_status=SimpleNamespace(state=compute),
    )


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.workspace import ObjectType

    project = _project(tmp_path)
    state: dict[str, Any] = {"app": None, "memory": False, "session": False, "calls": [], "held": {}}
    ws = MagicMock()
    ws.workspace.get_status.return_value = SimpleNamespace(object_type=ObjectType.FILE)

    def get_effective(securable: str, name: str, principal: str | None = None, **kwargs: Any) -> Any:
        state["calls"].append(("grants.get_effective", name, principal))
        held = state["held"].get(name, set())
        return SimpleNamespace(privilege_assignments=[
            SimpleNamespace(privileges=[SimpleNamespace(privilege=SimpleNamespace(value=value)) for value in sorted(held)])
        ] if held else [])

    def update_grants(securable: str, name: str, *, changes: Any = None, **kwargs: Any) -> Any:
        for change in changes if changes is not None else []:
            added = {privilege.value for privilege in change.add} if change.add is not None else set()
            state["calls"].append(("prompt.grant", name, tuple(sorted(added)), change.principal))
            state["held"].setdefault(name, set()).update(added)
        return SimpleNamespace()

    ws.grants.get_effective.side_effect = get_effective
    ws.grants.update.side_effect = update_grants

    def get_app(name: str) -> Any:
        state["calls"].append("apps.get")
        if state["app"] is None:
            raise NotFound(name)
        return state["app"]

    def create_app(app: Any, **kwargs: Any) -> _Wait:
        state["calls"].append(("apps.create", kwargs, app.space))
        state["app"] = _app(app.space)
        return _Wait(state["app"])

    def update_app(*args: Any, **kwargs: Any) -> _Wait:
        state["calls"].append(("apps.update", args, kwargs))
        return _Wait(SimpleNamespace())

    ws.apps.get.side_effect = get_app
    ws.apps.create.side_effect = create_app
    ws.apps.create_update.side_effect = update_app
    ws.apps.get_space.return_value = SimpleNamespace(name="app-space")
    ws.current_user.me.return_value = SimpleNamespace(user_name="me@example.com")
    ws.api_client.do.return_value = {
        "space": "app-space", "compute_size": "LIQUID", "service_principal_client_id": "sp-1",
    }
    # #1315: Genie space + warehouse ACLs, granted only when missing.
    state["genie_acl"] = []
    state["warehouse_acl"] = []
    ws.genie.get_space.return_value = SimpleNamespace(
        warehouse_id="wh-1",
        serialized_space=json.dumps(
            {"version": 2, "data_sources": {"tables": [{"identifier": "cat.sch.tbl"}]}}
        ),
    )

    def _entries(acls: list[tuple[str, str, str]]) -> list[Any]:
        return [
            SimpleNamespace(
                user_name=name if field == "user_name" else None,
                group_name=name if field == "group_name" else None,
                service_principal_name=name if field == "service_principal_name" else None,
                all_permissions=[SimpleNamespace(permission_level=SimpleNamespace(value=level))],
            )
            for field, name, level in acls
        ]

    def get_genie_permissions(object_type: str, object_id: str) -> Any:
        state["calls"].append(("genie.permissions.get", object_id))
        return SimpleNamespace(access_control_list=_entries(state["genie_acl"]))

    def update_genie_permissions(object_type: str, object_id: str, *, access_control_list: Any = None, **kwargs: Any) -> Any:
        for entry in access_control_list or []:
            level = entry.permission_level.value
            field, name = (
                ("service_principal_name", entry.service_principal_name)
                if entry.service_principal_name
                else ("user_name", entry.user_name)
            )
            state["genie_acl"].append((field, name, level))
            state["calls"].append(("genie.grant", object_id, level, name))
        return SimpleNamespace()

    def get_warehouse_permissions(warehouse_id: str) -> Any:
        state["calls"].append(("warehouse.permissions.get", warehouse_id))
        return SimpleNamespace(access_control_list=_entries(state["warehouse_acl"]))

    def update_warehouse_permissions(warehouse_id: str, *, access_control_list: Any = None, **kwargs: Any) -> Any:
        for entry in access_control_list or []:
            level = entry.permission_level.value
            field, name = (
                ("service_principal_name", entry.service_principal_name)
                if entry.service_principal_name
                else ("user_name", entry.user_name)
            )
            state["warehouse_acl"].append((field, name, level))
            state["calls"].append(("warehouse.grant", warehouse_id, level, name))
        return SimpleNamespace()

    ws.permissions.get.side_effect = get_genie_permissions
    ws.permissions.update.side_effect = update_genie_permissions
    ws.warehouses.get_permissions.side_effect = get_warehouse_permissions
    ws.warehouses.update_permissions.side_effect = update_warehouse_permissions
    bricks = MagicMock()
    bricks.workspace_client = ws

    def get_session(name: str) -> None:
        state["calls"].append(("session.get", name))
        if not state["session"]:
            raise NotFound(name)

    bricks.get_session_store.side_effect = get_session
    bricks.create_session_store.side_effect = lambda name, **k: state["calls"].append(("session.create", name)) or state.update(session=True)
    def grant_session(name: str, sp: str, *, permission: str, principal_type: str) -> None:
        state["calls"].append(("session.grant", name, sp, permission, principal_type))

    bricks.grant_session_store_permission.side_effect = grant_session
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda *a, **k: bricks)
    monkeypatch.setattr(
        "databricks_agentbricks.clients.managed_runtime_store.get_or_create_backend",
        lambda *a, **k: state["calls"].append("runtime") or SimpleNamespace(branch="b", database_id="db", username="sp-1"),
    )
    monkeypatch.setattr("apx_agent.cli._ensure_experiment_id", lambda *a, **k: "exp-1")
    monkeypatch.setattr("apx_agent.cli._grant_experiment_to_sp", lambda *a, **k: state["calls"].append("grant") or True)
    monkeypatch.setattr("apx_agent.cli._grant_trace_uc_tables_to_sp", lambda *a, **k: True)
    monkeypatch.setattr("apx_agent.cli._ensure_apx_wheel", lambda cwd: None)
    monkeypatch.setattr("apx_agent.cli._stage_build_manifest", lambda build, wheel: (build / "pyproject.toml").write_text("[project]\nname = \"proof\"\n"))
    monkeypatch.setattr(
        "apx_agent._apps_api_deploy._write_space_requirements",
        lambda build_dir, log: (build_dir / "requirements.txt").write_text("./proof.whl\n"),
    )
    monkeypatch.setattr("apx_agent.cli._poll_app_ready", lambda *a, **k: state["calls"].append("poll") or {"url": "https://proof"})
    monkeypatch.setattr("apx_agent.cli._check_readyz", lambda *a, **k: state["calls"].append("readyz") or (True, {"durable": True}))
    monkeypatch.setattr("apx_agent.cli._check_native_execution", lambda *a, **k: state["calls"].append("smoke") or SimpleNamespace(completed=True, detail="ok"))
    monkeypatch.setattr("apx_agent.cli._register_apps_manifest_step", lambda **k: "1")
    monkeypatch.setattr("apx_agent.cli._maybe_write_deploy_state", lambda **k: True)
    monkeypatch.setattr("apx_agent.cli._run_databricks_cmd", lambda args, profile=None: state["calls"].append(tuple(args)) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    def provision_memory(ws: Any, name: str, *, grant_service_principals: Any = (), **kwargs: Any) -> str:
        state["calls"].append("memory.create" if not state["memory"] else "memory.get")
        state.update(memory=True)
        for principal in grant_service_principals:
            state["calls"].append(("memory.grant", name, principal))
        return f"memory {name}"

    monkeypatch.setattr("apx_agent._memory_managed.provision_managed_memory", provision_memory)
    monkeypatch.setattr("apx_agent._app_space.validate_space_deployment", lambda *a, **k: state["calls"].append("space-check"))
    return {"project": project, "ws": ws, "state": state}


def _deploy(box: dict[str, Any], config: AgentConfig, agent: Any, *, profile: str | None = "chosen", smoke_input: Path | None = None,
            registry_tables: Any = None, register_uc: bool = False, json_output: bool = False) -> None:
    from apx_agent._agent_toml import write_agent_toml
    from apx_agent._apps_api_deploy import deploy_apps_api

    plan = AuthorizationPlan((), (), (), ("sql",), ())
    if not (box["project"] / "agent.toml").exists():  # authored at scaffold; deploy only stages it
        write_agent_toml(box["project"], config, plan, agent)
    logs = box["state"].setdefault("logs", [])
    deploy_apps_api(
        cwd=box["project"], agent=agent, config=config, plan=plan,
        family_permissions=SimpleNamespace(can_use_groups=(), can_manage_groups=()), workspace=box["ws"],
        profile=profile, bundle_target="dev", app_name="proof", auto_experiment=True, auto_build_wheel=False,
        readyz_gate=True, register_uc=register_uc, uc_name=None, module="agent:agent", no_run=False, vars=(),
        env_pairs=(), secret_env_pairs=(), app_name_override=None, json_output=json_output, extra_version_tags={},
        poll_timeout_seconds=1, readyz_attempts=1, pin=SimpleNamespace(), log=logs.append,
        smoke_input=smoke_input, registry_tables=registry_tables,
    )


def test_apps_api_validates_and_forwards_typed_smoke(harness, monkeypatch, tmp_path):
    from tests.test_native_deploy_smoke import Domain

    agent = LlmAgent(name="proof", input_schema=Domain, input_key="domain", output_schema=Domain)
    with pytest.raises(click.ClickException, match="--smoke-input"):
        _deploy(harness, _config(), agent)
    assert harness["state"]["calls"] == []
    assert not (harness["project"] / ".build").exists()
    path = tmp_path / "smoke.json"
    path.write_text('{"value": 1}')
    captured = {}
    def smoke(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(completed=True, detail="ok")
    monkeypatch.setattr("apx_agent.cli._check_native_execution", smoke)
    _deploy(harness, _config(), agent, smoke_input=path)
    assert captured["smoke_input"]["apx_data_parts"][0]["data"] == {"value": 1}
    assert captured["smoke_agent"] is agent
    assert not (harness["project"] / ".build" / "smoke.json").exists()


def test_deploy_resources_still_require_explicit_profile(harness: dict[str, Any]) -> None:
    config = _config(resources=[{"kind": "experiment", "identifier": "123", "permission": "CAN_MANAGE"}])
    with pytest.raises(click.ClickException, match="explicit --profile"):
        _deploy(harness, config, LlmAgent(name="proof"), profile=None)
    assert harness["state"]["calls"] == []


def test_sync_uploads_the_gitignored_build_tree(harness: dict[str, Any]) -> None:
    """``.build/`` is gitignored and ``databricks sync`` honors .gitignore, so
    without an include override the source folder ends up empty (seen live)."""
    _deploy(harness, _config(), LlmAgent(name="proof"))
    sync = next(call for call in harness["state"]["calls"] if isinstance(call, tuple) and call[0] == "sync")
    assert "--include" in sync and sync[sync.index("--include") + 1] == "**"
    assert sync[sync.index("--exclude") + 1] == "uv.lock"
    assert not (harness["project"] / ".build" / "requirements.txt").exists()
    dedicated = yaml.safe_load((harness["project"] / ".build" / "app.yaml").read_text().split("\n", 1)[1])
    assert dedicated["command"] == ["uv", "run", "python", "-m", "app"]


def test_steps_run_in_order_and_rerun_does_not_recreate(harness: dict[str, Any]) -> None:
    config = _config(space="app-space", include=["prompts.py"], env={"DATA_INSPECTOR_URL": "https://inspector.example"})
    _deploy(harness, config, LlmAgent(name="proof"))
    names = [item if isinstance(item, str) else item[0] for item in harness["state"]["calls"]]
    assert names.index("memory.create") < names.index("apps.create")
    assert names.index("apps.create") < names.index("space-check") < names.index("runtime")
    # #910: a missing session store is created after the app exists, then granted to its principal.
    assert names.index("runtime") < names.index("session.create") < names.index("session.grant") < names.index("sync")
    assert ("session.grant", "proof-sessions", "sp-1", "WRITE", "SERVICE_PRINCIPAL") in harness["state"]["calls"]
    # #1309: the memory store is created before the app, but WRITE is granted to its principal after.
    assert names.index("apps.create") < names.index("memory.grant") < names.index("sync")
    assert ("memory.grant", "proof-memory", "sp-1") in harness["state"]["calls"]
    assert names.index("runtime") < names.index("sync") < names.index("apps") < names.index("poll")
    assert names.index("poll") < names.index("readyz") < names.index("smoke")
    assert "apps.update" not in names
    sync = next(item for item in harness["state"]["calls"] if isinstance(item, tuple) and item[0] == "sync")
    assert sync[3:] == ("--include", "**", "--exclude", "uv.lock", "--exclude", ".databricks/**")
    app_yaml = yaml.safe_load((harness["project"] / ".build" / "app.yaml").read_text().split("\n", 1)[1])
    # Space builds pip-install requirements.txt through the workspace proxy (#956, #1069).
    assert app_yaml["command"] == ["python", "-m", "app"]
    assert (harness["project"] / ".build" / "requirements.txt").read_text() == "./proof.whl\n"
    env = {item["name"]: item["value"] for item in app_yaml["env"]}
    assert env["DATA_INSPECTOR_URL"] == "https://inspector.example"
    assert env["AGENT_SESSION_STORE"] == "proof-sessions"
    assert (harness["project"] / ".build" / "prompts.py").is_file()
    created = [item for item in harness["state"]["calls"] if isinstance(item, tuple) and item[0] == "apps.create"]
    assert created[0][1] == {} and created[0][2] == "app-space"
    harness["state"]["calls"].clear()
    _deploy(harness, config, LlmAgent(name="proof"))
    again = [item if isinstance(item, str) else item[0] for item in harness["state"]["calls"]]
    assert "apps.create" not in again and "memory.create" not in again and "session.create" not in again
    assert "session.grant" in again
    # Re-deploy re-grants the memory store without recreating it, as session.grant already does.
    assert "memory.grant" in again
    assert ("memory.grant", "proof-memory", "sp-1") in harness["state"]["calls"]


def test_memory_grant_requires_the_app_service_principal(harness: dict[str, Any]) -> None:
    """#1309: no silent skip — a principal-less app fails the grant, as the session grant does."""
    harness["state"]["app"] = SimpleNamespace(
        name="proof", space=None, description="proof", service_principal_client_id=None,
        compute_status=SimpleNamespace(state="ACTIVE"),
    )
    config = AgentConfig(
        name="proof", target="durable_agent_server",
        deploy={"backend": "apps_api", "entrypoint": "app"},
        memory={"type": "managed", "store_name": "proof-memory"},
    )
    leaf = LlmAgent(name="leaf")
    router = KeywordRouter(branches=[("investigate", leaf, ["missing"])], default=leaf)
    with pytest.raises(click.ClickException, match="Cannot grant memory store 'proof-memory': the app has no service principal"):
        _deploy(harness, config, router)


def test_no_declared_memory_means_no_memory_grant(harness: dict[str, Any]) -> None:
    config = AgentConfig(
        name="proof", target="durable_agent_server",
        deploy={"backend": "apps_api", "entrypoint": "app"},
        session={"type": "managed", "store_name": "proof-sessions"},
    )
    _deploy(harness, config, LlmAgent(name="proof"))
    calls = harness["state"]["calls"]
    assert "memory.create" not in calls and "memory.get" not in calls
    assert not any(isinstance(item, tuple) and item[0] == "memory.grant" for item in calls)


_PROMPT_BINDING = '\n[experimental.prompts]\nwriter = "main.prompts.writer" # prompts:/main.prompts.writer/7\n'


def _deploy_with_prompt_binding(box: dict[str, Any], config: AgentConfig, agent: Any) -> None:
    """Deploy a project whose authored agent.toml binds one pinned prompt (#1311)."""
    from apx_agent._agent_toml import write_agent_toml

    write_agent_toml(box["project"], config, AuthorizationPlan((), (), (), ("sql",), ()), agent)
    path = box["project"] / "agent.toml"
    path.write_text(path.read_text() + _PROMPT_BINDING)
    _deploy(box, config, agent)


@pytest.mark.parametrize("space", [None, "app-space"])
def test_prompt_schemas_granted_to_the_app_principal_after_app_create(harness: dict[str, Any], space: str | None) -> None:
    """Dedicated apps and App Spaces grant the four prompt privileges after apps.create."""
    config = _config(**({"space": space} if space is not None else {}))
    _deploy_with_prompt_binding(harness, config, LlmAgent(name="proof"))
    calls = harness["state"]["calls"]
    names = [item if isinstance(item, str) else item[0] for item in calls]
    assert names.index("apps.create") < names.index("prompt.grant")
    grants = [item for item in calls if isinstance(item, tuple) and item[0] == "prompt.grant"]
    assert grants == [("prompt.grant", "main.prompts", ("CREATE_FUNCTION", "EXECUTE", "MANAGE", "USE_SCHEMA"), "sp-1")]


def test_prompt_grant_requires_the_app_service_principal(harness: dict[str, Any]) -> None:
    """#1311: no silent skip — a principal-less app fails the grant, as the memory grant does."""
    harness["state"]["app"] = SimpleNamespace(
        name="proof", space=None, description="proof", service_principal_client_id=None,
        compute_status=SimpleNamespace(state="ACTIVE"),
    )
    config = AgentConfig(
        name="proof", target="durable_agent_server",
        deploy={"backend": "apps_api", "entrypoint": "app"},
    )
    with pytest.raises(click.ClickException, match="Cannot grant prompt schema access: the app has no service principal"):
        _deploy_with_prompt_binding(harness, config, LlmAgent(name="proof"))


def test_prompt_grant_permission_error_fails_the_deploy(harness: dict[str, Any]) -> None:
    from databricks.sdk.errors import PermissionDenied

    def deny(securable: str, name: str, *, changes: Any = None, **kwargs: Any) -> Any:
        raise PermissionDenied("no MANAGE on schema")

    harness["ws"].grants.update.side_effect = deny
    with pytest.raises(click.ClickException, match="Could not grant the app service principal.*no MANAGE on schema"):
        _deploy_with_prompt_binding(harness, _config(), LlmAgent(name="proof"))


def test_prompt_grant_redeploy_regrants_only_what_is_missing(harness: dict[str, Any]) -> None:
    config = _config()
    _deploy_with_prompt_binding(harness, config, LlmAgent(name="proof"))
    assert any(isinstance(item, tuple) and item[0] == "prompt.grant" for item in harness["state"]["calls"])
    harness["state"]["calls"].clear()
    _deploy(harness, config, LlmAgent(name="proof"))
    calls = harness["state"]["calls"]
    names = [item if isinstance(item, str) else item[0] for item in calls]
    assert "apps.create" not in names and "memory.create" not in names
    assert not any(isinstance(item, tuple) and item[0] == "prompt.grant" for item in calls)
    # The effective-privileges read still runs so a non-owner re-deploy sends no GRANT.
    assert ("grants.get_effective", "main.prompts", "sp-1") in calls


def test_prompt_grant_adds_only_missing_privileges(harness: dict[str, Any]) -> None:
    harness["state"]["held"]["main.prompts"] = {"USE_SCHEMA", "EXECUTE"}
    _deploy_with_prompt_binding(harness, _config(), LlmAgent(name="proof"))
    grants = [item for item in harness["state"]["calls"] if isinstance(item, tuple) and item[0] == "prompt.grant"]
    assert grants == [("prompt.grant", "main.prompts", ("CREATE_FUNCTION", "MANAGE"), "sp-1")]


def test_prompt_grant_all_privileges_counts_as_held(harness: dict[str, Any]) -> None:
    harness["state"]["held"]["main.prompts"] = {"ALL_PRIVILEGES"}
    _deploy_with_prompt_binding(harness, _config(), LlmAgent(name="proof"))
    assert not any(isinstance(item, tuple) and item[0] == "prompt.grant" for item in harness["state"]["calls"])


def test_no_prompt_bindings_means_no_schema_grant(harness: dict[str, Any]) -> None:
    _deploy(harness, _config(), LlmAgent(name="proof"))
    assert not any(
        isinstance(item, tuple) and item[0] in {"prompt.grant", "grants.get_effective"}
        for item in harness["state"]["calls"]
    )


_GENIE_SPACE = "01ef0123456789abcdef0123456789ab"
_GENIE_TOOL = (
    '\n[[tools]]\nid = "pricing"\nauth = "app"\n[tools.source]\nkind = "genie_agent"\n'
    f'space_id = "{_GENIE_SPACE}"\n'
)


def _deploy_with_genie_binding(box: dict[str, Any], config: AgentConfig, agent: Any, *, tool_toml: str = _GENIE_TOOL) -> None:
    """Deploy a project whose authored agent.toml binds one Genie Agent tool (#1315)."""
    from apx_agent._agent_toml import write_agent_toml

    write_agent_toml(box["project"], config, AuthorizationPlan((), (), (), ("sql",), ()), agent)
    path = box["project"] / "agent.toml"
    path.write_text(path.read_text() + tool_toml)
    _deploy(box, config, agent)


@pytest.mark.parametrize("space", [None, "app-space"])
def test_genie_grants_run_after_app_create(harness: dict[str, Any], space: str | None) -> None:
    """Dedicated apps and App Spaces grant CAN RUN and CAN USE after apps.create (#1315)."""
    config = _config(**({"space": space} if space is not None else {}))
    _deploy_with_genie_binding(harness, config, LlmAgent(name="proof"))
    calls = harness["state"]["calls"]
    names = [item if isinstance(item, str) else item[0] for item in calls]
    assert names.index("apps.create") < names.index("genie.grant")
    assert ("genie.grant", _GENIE_SPACE, "CAN_RUN", "sp-1") in calls
    assert ("warehouse.grant", "wh-1", "CAN_USE", "sp-1") in calls


def test_genie_table_grants_are_printed_never_run(harness: dict[str, Any]) -> None:
    """Deploy prints the table GRANTs the app principal still needs; it never runs them."""
    _deploy_with_genie_binding(harness, _config(), LlmAgent(name="proof"))
    assert any(
        "GRANT SELECT ON TABLE `cat`.`sch`.`tbl` TO `sp-1`" in line
        for line in harness["state"]["logs"]
    )
    assert not any(
        isinstance(item, tuple) and item[0] == "prompt.grant" for item in harness["state"]["calls"]
    )  # grants.update never ran for the table


def test_genie_redeploy_regrants_only_what_is_missing(harness: dict[str, Any]) -> None:
    config = _config()
    _deploy_with_genie_binding(harness, config, LlmAgent(name="proof"))
    assert any(isinstance(item, tuple) and item[0] == "genie.grant" for item in harness["state"]["calls"])
    harness["state"]["calls"].clear()
    _deploy(harness, config, LlmAgent(name="proof"))
    calls = harness["state"]["calls"]
    assert not any(
        isinstance(item, tuple) and item[0] in {"genie.grant", "warehouse.grant"} for item in calls
    )
    # The ACL reads still run, so a re-deploy grants only what is missing.
    assert ("genie.permissions.get", _GENIE_SPACE) in calls
    assert ("warehouse.permissions.get", "wh-1") in calls


def test_genie_grant_requires_the_app_service_principal(harness: dict[str, Any]) -> None:
    """No silent skip — a principal-less app fails the grant, as the prompt grant does."""
    harness["state"]["app"] = SimpleNamespace(
        name="proof", space=None, description="proof", service_principal_client_id=None,
        compute_status=SimpleNamespace(state="ACTIVE"),
    )
    with pytest.raises(click.ClickException, match="Cannot grant Genie space access: the app has no service principal"):
        _deploy_with_genie_binding(harness, _config(), LlmAgent(name="proof"))


def test_genie_grant_permission_error_fails_the_deploy(harness: dict[str, Any]) -> None:
    from databricks.sdk.errors import PermissionDenied

    def deny(*args: Any, **kwargs: Any) -> Any:
        raise PermissionDenied("cannot manage the space")

    harness["ws"].permissions.update.side_effect = deny
    with pytest.raises(click.ClickException, match="Could not grant the app service principal on Genie space"):
        _deploy_with_genie_binding(harness, _config(), LlmAgent(name="proof"))


def test_user_auth_genie_binding_is_not_granted_to_the_app_principal(harness: dict[str, Any]) -> None:
    """auth = "user" bindings run as each caller; deploy never grants the app principal for them."""
    _deploy_with_genie_binding(
        harness, _config(), LlmAgent(name="proof"),
        tool_toml=_GENIE_TOOL.replace('auth = "app"', 'auth = "user"'),
    )
    calls = harness["state"]["calls"]
    assert not any(
        isinstance(item, tuple) and item[0] in {"genie.grant", "warehouse.grant"} for item in calls
    )


class _ReachedAppsApiDeploy(Exception):
    """Raised by the stubbed deploy: the flow got past preflight."""


@pytest.mark.parametrize("deploy", [
    'backend = "apps_api"\nentrypoint = "app"\n',
    'backend = "apps_api"\nentrypoint = "app"\nspace = "app-space"\n',
])
def test_apps_api_deploy_preflight_runs_the_prompt_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deploy: str,
) -> None:
    """#1311: dedicated and App Space apps_api preflights wire the pin and grant checks in."""
    from apx_agent import cli

    root = _doctor_project(tmp_path, "pre", deploy=deploy, bundle=None, agent=LLM.format(name="pre"))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "_preflight_databricks_cli", lambda: None)
    monkeypatch.setattr(cli, "_preflight_apps", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_make_scaffold_workspace_client", lambda profile: MagicMock())
    monkeypatch.setattr(
        cli._doctor_mod, "check_agent_prerequisites",
        lambda config, **kwargs: seen.append(kwargs) or [],
    )
    monkeypatch.setattr(cli, "_load_finalized_agent", lambda module: LlmAgent(name="pre"))
    monkeypatch.setattr("apx_agent._agent_toml.require_agent_toml_ok", lambda *a, **k: None)
    monkeypatch.setattr("apx_agent._apps_authorization.require_workspace_scope_allowlist", lambda *a, **k: None)

    def stop(**kwargs: Any) -> str:
        raise _ReachedAppsApiDeploy

    monkeypatch.setattr("apx_agent._apps_api_deploy.deploy_apps_api", stop)
    monkeypatch.chdir(root)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--profile", "chosen"])
    assert isinstance(result.exception, _ReachedAppsApiDeploy), result.output
    # The session-store probe also calls check_agent_prerequisites; the two
    # _require_prerequisites passes are the preflight that must see the project.
    required = [call for call in seen if "session_store" not in call]
    assert [call.get("online") for call in required] == [False, True]
    assert [call.get("project_root") for call in required] == [root, root]


def test_apps_api_deploy_preflight_fails_on_a_bad_prompt_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1311: a malformed binding fails the apps_api deploy before any workspace mutation."""
    from apx_agent import cli

    root = _doctor_project(tmp_path, "bad", deploy='backend = "apps_api"\nentrypoint = "app"\n', bundle=None,
                           agent=LLM.format(name="bad"))
    (root / "agent.toml").write_text(
        'schema_version = 1\n\n[agent]\nframework = "langgraph"\nserver = "agentbricks"\n'
        '\n[experimental.prompts]\nwriter = "prompts:/main.prompts.writer/7"\n')
    monkeypatch.setattr(cli, "_preflight_databricks_cli", lambda: None)
    monkeypatch.setattr(cli, "_preflight_apps", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_make_scaffold_workspace_client", lambda profile: MagicMock())

    def stop(**kwargs: Any) -> str:
        raise AssertionError("deploy must not run past preflight")

    monkeypatch.setattr("apx_agent._apps_api_deploy.deploy_apps_api", stop)
    monkeypatch.chdir(root)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--profile", "chosen"])
    assert result.exit_code != 0
    assert "Prompt registry (writer)" in result.output
    assert "schema_of" in result.output


@pytest.mark.parametrize("missing", ["app.yaml", "agent.toml", "pyproject.toml"])
def test_empty_upload_does_not_start_rollout(harness, missing):
    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.workspace import ObjectType

    def status(path):
        if path.endswith("/" + missing):
            raise NotFound("missing staged manifest")
        return SimpleNamespace(object_type=ObjectType.FILE)
    harness["ws"].workspace.get_status.side_effect = status
    with pytest.raises(click.ClickException, match="source verification failed"):
        _deploy(harness, _config(), LlmAgent(name="proof"))
    assert not any(isinstance(item, tuple) and item[:2] == ("apps", "deploy") for item in harness["state"]["calls"])


def test_rollout_failure_does_not_claim_previous_app_is_active(harness, monkeypatch):
    def run(args, profile=None):
        return SimpleNamespace(returncode=1 if args[:2] == ["apps", "deploy"] else 0, stdout="", stderr="")
    monkeypatch.setattr("apx_agent.cli._run_databricks_cmd", run)
    with pytest.raises(click.ClickException) as exc:
        _deploy(harness, _config(), LlmAgent(name="proof"))
    assert "may be unavailable" in str(exc.value)
    assert "previous deployment was left in place" not in str(exc.value)


def test_failed_sync_does_not_claim_atomic_upload_or_start_rollout(harness, monkeypatch):
    commands = []
    def run(args, profile=None):
        commands.append(args)
        return SimpleNamespace(returncode=1, stdout="", stderr="")
    monkeypatch.setattr("apx_agent.cli._run_databricks_cmd", run)
    with pytest.raises(click.ClickException, match="App rollout was not attempted") as exc:
        _deploy(harness, _config(), LlmAgent(name="proof"))
    assert "source was not replaced" not in str(exc.value)
    assert not any(args[:2] == ["apps", "deploy"] for args in commands)
    harness["ws"].workspace.get_status.assert_not_called()


def test_dedicated_update_mask_and_no_liquid_read(harness: dict[str, Any]) -> None:
    _deploy(harness, _config(), LlmAgent(name="proof"))
    update = next(item for item in harness["state"]["calls"] if isinstance(item, tuple) and item[0] == "apps.update")
    assert update[1][1] == "user_api_scopes,resources"
    sent = update[2]["app"]
    assert sent.name == "proof"
    assert sent.user_api_scopes == ["sql"]
    assert sent.resources == []
    assert sent.space is None and sent.description is None
    assert not any(item == "space-check" for item in harness["state"]["calls"])
    # Dedicated still creates the runtime store and does not read the raw app payload.
    assert "runtime" in harness["state"]["calls"]
    harness["ws"].api_client.do.assert_not_called()
    # #1309: the memory grant takes the principal from the SDK app object.
    assert ("memory.grant", "proof-memory", "sp-1") in harness["state"]["calls"]


def test_space_refuses_proxy_bypassing_install_before_mutation(harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """#1069: App Space installs only through managed proxies; a git+ dependency stops the deploy first."""
    monkeypatch.setattr("apx_agent.cli._stage_build_manifest", lambda build, wheel: (build / "pyproject.toml").write_text(
        '[project]\nname = "proof"\ndependencies = ["apx-agent @ git+https://github.com/stuagano/apx-agent.git@abc"]\n'))
    with pytest.raises(click.ClickException, match="bypass them:\n  - pyproject.toml \\[project\\].dependencies: apx-agent @ git\\+"):
        _deploy(harness, _config(space="app-space"), LlmAgent(name="proof"))
    assert harness["state"]["calls"] == []


def test_space_runs_scope_check_and_liquid_read(harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def check(doc: dict[str, Any], **kwargs: Any) -> None:
        seen["doc"] = doc
        seen["space"] = kwargs
        harness["state"]["calls"].append("space-check")

    monkeypatch.setattr("apx_agent._app_space.validate_space_deployment", check)
    _deploy(harness, _config(space="app-space"), LlmAgent(name="proof"))
    assert seen["doc"]["resources"]["apps"]["proof"]["space"] == "app-space"
    assert not any(isinstance(item, tuple) and item[0] == "apps.update" for item in harness["state"]["calls"])
    assert harness["ws"].api_client.do.call_args.args[:2] == ("GET", "/api/2.0/apps/proof")


@pytest.mark.parametrize(("existing_space", "declared"), [
    ("other", "app-space"),
    (None, "app-space"),
    ("app-space", None),
])
def test_placement_mismatch_is_refused(harness: dict[str, Any], existing_space: str | None, declared: str | None) -> None:
    harness["state"]["app"] = _app(existing_space)
    with pytest.raises(click.ClickException, match="Refusing"):
        _deploy(harness, _config(**({} if declared is None else {"space": declared})), LlmAgent(name="proof"))
    assert not any(isinstance(item, tuple) and item[0] in {"apps.create", "apps.update"} for item in harness["state"]["calls"])


def test_stopped_enum_starts_compute_once(harness: dict[str, Any]) -> None:
    from enum import Enum

    from apx_agent._apps_api_deploy import _wait_compute_active

    class ComputeState(Enum):
        STOPPED = "STOPPED"
        ACTIVE = "ACTIVE"

    states = iter((ComputeState.STOPPED, ComputeState.STOPPED, ComputeState.ACTIVE))

    def get_app(name: str) -> SimpleNamespace:
        harness["state"]["calls"].append("apps.get")
        return SimpleNamespace(compute_status=SimpleNamespace(state=next(states)))

    harness["ws"].apps.get.side_effect = get_app
    harness["ws"].apps.start.side_effect = lambda name: harness["state"]["calls"].append(("apps.start", name))
    _wait_compute_active(harness["ws"], "proof", lambda message: None, timeout_seconds=5)
    starts = [item for item in harness["state"]["calls"] if isinstance(item, tuple) and item[0] == "apps.start"]
    assert starts == [("apps.start", "proof")]
    assert harness["state"]["calls"].count("apps.get") == 3


def test_compute_poll_retries_a_transient_get(harness: dict[str, Any]) -> None:
    from apx_agent._apps_api_deploy import _wait_compute_active

    answers = iter((TimeoutError("Timed out after 0:00:01"), _app(None)))

    def get_app(name: str) -> SimpleNamespace:
        harness["state"]["calls"].append("apps.get")
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    harness["ws"].apps.get.side_effect = get_app
    _wait_compute_active(harness["ws"], "proof", lambda message: None, timeout_seconds=5)
    assert harness["state"]["calls"].count("apps.get") == 2
    harness["ws"].apps.start.assert_not_called()


def test_composite_skips_session_even_when_declared(harness: dict[str, Any]) -> None:
    leaf = LlmAgent(name="leaf")
    router = KeywordRouter(branches=[("investigate", leaf, ["missing"])], default=leaf)
    config = _config()
    assert config.session is not None and config.session.type == "managed"
    _deploy(harness, config, router)
    assert not any(isinstance(item, tuple) and item[0] == "session.get" for item in harness["state"]["calls"])
    manifest = (harness["project"] / ".build" / "agent.toml").read_text()
    assert "[session_store]" not in manifest
    plan = compile_authorization_plan(leaf, model=config.model)
    written = build_native_manifest(config=config, authorization_plan=plan, agent=LlmAgent(name="proof"))
    assert "[session_store]" in written


def test_deploy_config_requires_entrypoint_only_for_apps_api() -> None:
    with pytest.raises(ValueError, match="entrypoint"):
        AgentConfig(name="x", target="durable_agent_server", deploy={"backend": "apps_api"})
    with pytest.raises(ValueError, match="apps_api"):
        AgentConfig(name="x", target="durable_agent_server", deploy={"entrypoint": "app"})
    with pytest.raises(ValueError, match="closed|apps_api|agentbricks"):
        AgentConfig(name="x", target="durable_agent_server", deploy={"backend": "bundle"})


def _doctor_project(tmp_path: Path, name: str, *, deploy: str, bundle: str | None, agent: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "pyproject.toml").write_text(PYPROJECT.format(name=name, deploy=deploy))
    (root / "agent.py").write_text(agent)
    if bundle is not None:
        (root / "databricks.yml").write_text(bundle)
    return root


LLM = (
    "from apx_agent import LlmAgent\n"
    "agent = LlmAgent(name='{name}', tools=[], model='databricks-claude-sonnet-4-6', target='durable_agent_server')\n"
)
BUNDLE = """\
bundle:
  name: {app}
resources:
  apps:
    {app}:
      name: {app}
{extra}      source_code_path: ./.build
"""
SPACE = """\
      space: app-space
      config:
        command: [python, -m, app]
        env:
          - name: APX_APPS_HOST
            value: agentbricks
"""


@pytest.mark.parametrize(("deploy", "bundle", "needle"), [
    ("", BUNDLE.format(app="agent-bricks-row1", extra=""), "native deploy preflight"),
    ('space = "app-space"\n', BUNDLE.format(app="mcp-row2", extra=SPACE), "App Space deploy preflight"),
    ('backend = "apps_api"\nentrypoint = "app"\nspace = "app-space"\n', None, "Apps API space app-space"),
    ('backend = "apps_api"\nentrypoint = "app"\n', None, "Apps API dedicated"),
])
def test_doctor_routes_all_four_rows(tmp_path: Path, deploy: str, bundle: str | None, needle: str) -> None:
    from apx_agent._doctor import Status
    from apx_agent._doctor_durable import check_durable_readiness

    root = _doctor_project(tmp_path, "row", deploy=deploy, bundle=bundle, agent=LLM.format(name="row"))
    deploy_check = next(check for check in check_durable_readiness(root) if check.name == "Deploy")
    assert deploy_check.status is Status.OK, deploy_check.detail
    assert needle in deploy_check.detail


@pytest.mark.parametrize(("space", "built"), [("app-space", True), (None, False)])
def test_stage_lock_builds_the_git_wheel_only_for_a_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, space: str | None, built: bool,
) -> None:
    """#1069: only an App Space deploy swaps the scaffold's git URL for a bundled wheel."""
    from apx_agent._apps_api_deploy import _stage_lock

    wheel = tmp_path / "apx_agent-1-py3-none-any.whl"
    staged: list[Path | None] = []
    monkeypatch.setattr("apx_agent.cli._ensure_apx_wheel", lambda cwd: None)
    monkeypatch.setattr("apx_agent.cli._build_git_apx_wheel", lambda cwd: wheel)
    monkeypatch.setattr("apx_agent.cli._stage_build_manifest", lambda build, w: (
        staged.append(w), (build / "pyproject.toml").write_text("[project]\n")))
    (tmp_path / ".build").mkdir()
    _stage_lock(tmp_path / ".build", True, lambda line: None, space=space)
    assert staged == [wheel if built else None]


def test_space_requirements_export_uses_the_staged_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._apps_api_deploy import _write_space_requirements

    build = tmp_path / ".build"
    build.mkdir()
    with pytest.raises(click.ClickException, match="staged uv.lock"):
        _write_space_requirements(build, lambda line: None)
    (build / "uv.lock").write_text("version = 1\n")
    seen: dict[str, Any] = {}

    def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        seen["cmd"] = cmd
        seen["cwd"] = kwargs["cwd"]
        (build / "requirements.txt").write_text("./local.whl\naiohttp==1.0.0\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    _write_space_requirements(build, lambda line: None)
    assert seen["cmd"] == ["uv", "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project", "-o", "requirements.txt"]
    assert seen["cwd"] == build
    assert (build / "requirements.txt").read_text().startswith("./local.whl\n")

    def fail(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=1, stdout="", stderr="lock mismatch")

    monkeypatch.setattr("subprocess.run", fail)
    with pytest.raises(click.ClickException, match="lock mismatch"):
        _write_space_requirements(build, lambda line: None)


def test_git_wheel_rewrite_joins_an_existing_uv_sources_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bundled wheel source joins a declared [tool.uv.sources] table instead of a second header."""
    import tomllib

    from apx_agent.cli import _stage_build_manifest

    build = tmp_path / ".build"
    build.mkdir()
    wheel = tmp_path / "apx_agent-1-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "proof"\nversion = "0"\n'
        'dependencies = ["apx-agent[eval] @ git+https://github.com/stuagano/apx-agent.git@abc#subdirectory=python"]\n'
        '[tool.uv.sources]\nhelper = { path = "./helper" }\n'
    )
    monkeypatch.setattr("apx_agent.cli.subprocess.run", lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr("apx_agent.cli._sanitize_uv_lock", lambda path: False)
    monkeypatch.setattr("apx_agent.cli._warn_unknown_lock_mirrors", lambda path: None)
    _stage_build_manifest(build, wheel)
    doc = tomllib.loads((build / "pyproject.toml").read_text())
    assert doc["project"]["dependencies"] == ["apx-agent[eval]"]
    assert doc["tool"]["uv"]["sources"] == {"apx-agent": {"path": f"./{wheel.name}"}, "helper": {"path": "./helper"}}


def test_stage_build_manifest_replaces_a_stale_wheel_with_the_same_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """hatch-vcs dirty versions carry only a date, so a same-named wheel in .build/ may hold stale code."""
    from apx_agent.cli import _stage_build_manifest

    build = tmp_path / ".build"
    build.mkdir()
    wheel = tmp_path / "apx_agent-0.7.4.dev1+g1234.d20261107-py3-none-any.whl"
    wheel.write_bytes(b"new wheel bytes")
    (build / wheel.name).write_bytes(b"stale")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "proof"\nversion = "0"\n'
        'dependencies = ["apx-agent @ git+https://github.com/stuagano/apx-agent.git@abc#subdirectory=python"]\n'
    )
    monkeypatch.setattr("apx_agent.cli.subprocess.run", lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr("apx_agent.cli._sanitize_uv_lock", lambda path: False)
    monkeypatch.setattr("apx_agent.cli._warn_unknown_lock_mirrors", lambda path: None)
    _stage_build_manifest(build, wheel)
    assert (build / wheel.name).read_bytes() == b"new wheel bytes"


def test_uv_lock_unsets_frozen_only_for_that_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent.cli import _stage_build_manifest

    build = tmp_path / ".build"
    build.mkdir()
    wheel = tmp_path / "apx_agent-0.whl"
    wheel.write_bytes(b"wheel")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "proof"\nversion = "0"\ndependencies = []\n'
        '[tool.uv.sources]\napx-agent = { path = "../.." }\n'
    )
    seen: dict[str, str | None] = {}

    def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        assert cmd == ["uv", "lock"]
        seen["frozen"] = kwargs["env"].get("UV_FROZEN")
        (build / "uv.lock").write_text("version = 1\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setenv("UV_FROZEN", "1")
    monkeypatch.setattr("apx_agent.cli.subprocess.run", run)
    monkeypatch.setattr("apx_agent.cli._sanitize_uv_lock", lambda path: False)
    monkeypatch.setattr("apx_agent.cli._warn_unknown_lock_mirrors", lambda path: None)
    _stage_build_manifest(build, wheel)
    assert seen["frozen"] is None
    assert os.environ["UV_FROZEN"] == "1"


@pytest.mark.parametrize(("name", "deploy", "bundle", "backend", "app_name"), [
    ("row1", "", BUNDLE.format(app="agent-bricks-row1", extra=""), None, "agent-bricks-row1"),
    ("row2", 'space = "app-space"\n', BUNDLE.format(app="mcp-row2", extra=SPACE), None, "mcp-row2"),
    ("row3", 'backend = "apps_api"\nentrypoint = "app"\nspace = "app-space"\n', None, "apps_api", "row3"),
    ("row4", 'backend = "apps_api"\nentrypoint = "app"\n', None, "apps_api", "row4"),
    # #909: an mcp- name keeps MCP discovery without an App Space.
    ("mcp-row4", 'backend = "apps_api"\nentrypoint = "app"\n', None, "apps_api", "mcp-row4"),
])
def test_agents_deploy_routes_all_four_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, deploy: str, bundle: str | None,
    backend: str | None, app_name: str,
) -> None:
    root = _doctor_project(tmp_path, name, deploy=deploy, bundle=bundle, agent=LLM.format(name=name))
    monkeypatch.chdir(root)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--dry-run", "--json-output"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["app_name"] == app_name
    if backend == "apps_api":
        assert payload["deployment_backend"] == "apps_api"
        assert "agent-bricks-" not in payload["app_name"]
    else:
        assert payload.get("deployment_backend") != "apps_api"


def test_apps_api_honors_declared_deploy_app_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """[tool.apx.deploy] app_name wins over the agent name (the agent name is a tool name)."""
    from apx_agent.cli import _resolve_project_app_name

    root = _doctor_project(
        tmp_path, "inspector", deploy='backend = "apps_api"\nentrypoint = "app"\napp_name = "mcp-inspector"\n',
        bundle=None, agent=LLM.format(name="inspector"),
    )
    assert _resolve_project_app_name(root) == "mcp-inspector"
    monkeypatch.chdir(root)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--dry-run", "--json-output"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["app_name"] == "mcp-inspector"


def test_apps_api_name_is_not_agent_bricks_prefixed(tmp_path: Path) -> None:
    from apx_agent.cli import _resolve_project_app_name

    root = _doctor_project(
        tmp_path, "named", deploy='backend = "apps_api"\nentrypoint = "app"\n',
        bundle=None, agent=LLM.format(name="named"),
    )
    assert _resolve_project_app_name(root) == "named"


def test_plan_routes_apps_api_without_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _doctor_project(
        tmp_path, "planned",
        deploy='backend = "apps_api"\nentrypoint = "app"\nspace = "app-space"\n',
        bundle=None, agent=LLM.format(name="planned"),
    )
    monkeypatch.chdir(root)
    result = CliRunner().invoke(main, ["agents", "deploy", "--target", "apps", "--dry-run", "--json-output"])
    assert result.exit_code == 0, result.output
    payload = yaml.safe_load(result.stdout) if result.stdout.startswith("target") else __import__("json").loads(result.stdout)
    assert payload["deployment_backend"] == "apps_api"
    assert payload["app_name"] == "planned"
    assert "agent-bricks-" not in payload["app_name"]


def test_apps_api_records_registry_after_ledger_and_reports_json(harness, monkeypatch, capsys):
    from apx_agent._registry import RegistryTables

    steps: list[Any] = []
    monkeypatch.setattr("apx_agent.cli._register_apps_manifest_step", lambda **k: steps.append("ledger") or "1")
    monkeypatch.setattr("apx_agent.cli._deploy_registry_step",
                        lambda **k: steps.append(("registry", k["app_name"], k["tables"].agents)))
    tables = RegistryTables("c.apx.agent_registry", "c.apx.agent_tools")
    _deploy(harness, _config(), LlmAgent(name="proof"), registry_tables=tables, register_uc=True, json_output=True)
    assert steps == ["ledger", ("registry", "proof", "c.apx.agent_registry")]
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert doc["registry_recorded"] is True and doc["registry_table"] == "c.apx.agent_registry"


def test_apps_api_without_registry_reports_not_recorded(harness, capsys):
    _deploy(harness, _config(), LlmAgent(name="proof"), registry_tables=None, json_output=True)
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert doc["registry_recorded"] is False and doc["registry_table"] is None


def test_keyed_composite_serves_on_its_agent_toml_store(harness: dict[str, Any]) -> None:
    # #1047: AGENT_SESSION_STORE wins at serving (_durable_agent), so it must carry the
    # store agent.toml binds, not the auto-derived apx-proof-sessions guess.
    from apx_agent import SequentialAgent

    (harness["project"] / "agent.toml").write_text(
        'schema_version = 1\n\n[agent]\nframework = "langgraph"\nserver = "agentbricks"\n'
        '\n[auth.user]\nrequired = true\nadditional_api_scopes = ["sql"]\n'
        '\n[session_store]\nname = "team-sessions"\n')
    config = AgentConfig(name="proof", target="durable_agent_server",
                         deploy={"backend": "apps_api", "entrypoint": "app"},
                         memory={"type": "managed", "store_name": "proof-memory"})
    _deploy(harness, config, SequentialAgent([LlmAgent(name="leaf")], name="proof", session_keys=("intake",)))
    app_yaml = yaml.safe_load((harness["project"] / ".build" / "app.yaml").read_text().split("\n", 1)[1])
    env = {item["name"]: item["value"] for item in app_yaml["env"]}
    assert env["AGENT_SESSION_STORE"] == "team-sessions"
    assert ("session.grant", "team-sessions", "sp-1", "WRITE", "SERVICE_PRINCIPAL") in harness["state"]["calls"]


def test_remove_upload_folder_deletes_only_the_app_folder() -> None:
    """#1360: exactly ``/Workspace/Users/<user>/apx_deployments/<app>``, recursively."""
    from apx_agent._apps_api_deploy import remove_upload_folder

    ws = MagicMock()
    ws.current_user.me.return_value = SimpleNamespace(user_name="user")
    removed = remove_upload_folder(ws, "proof")
    assert removed == "/Workspace/Users/user/apx_deployments/proof"
    ws.workspace.delete.assert_called_once_with(removed, recursive=True)


def test_remove_upload_folder_tolerates_a_missing_folder() -> None:
    from databricks.sdk.errors import NotFound

    from apx_agent._apps_api_deploy import remove_upload_folder

    ws = MagicMock()
    ws.current_user.me.return_value = SimpleNamespace(user_name="user")
    ws.workspace.get_status.side_effect = NotFound("gone", error_code="NOT_FOUND")
    assert remove_upload_folder(ws, "proof") is None
    ws.workspace.delete.assert_not_called()


@pytest.mark.parametrize("app_name", ["", "..", "a/b"])
def test_remove_upload_folder_refuses_unexpected_app_names(app_name: str) -> None:
    """The guard refuses anything that is not the one app folder (#1360)."""
    from apx_agent._apps_api_deploy import remove_upload_folder

    ws = MagicMock()
    ws.current_user.me.return_value = SimpleNamespace(user_name="user")
    with pytest.raises(click.ClickException, match="Refusing"):
        remove_upload_folder(ws, app_name)
    ws.workspace.delete.assert_not_called()


def test_remove_upload_folder_refuses_a_dotdot_user() -> None:
    from apx_agent._apps_api_deploy import remove_upload_folder

    ws = MagicMock()
    ws.current_user.me.return_value = SimpleNamespace(user_name="..")
    with pytest.raises(click.ClickException, match="Refusing"):
        remove_upload_folder(ws, "proof")
    ws.workspace.delete.assert_not_called()


def test_upload_destination_requires_a_resolvable_user() -> None:
    from apx_agent._apps_api_deploy import upload_destination

    ws = MagicMock()
    ws.current_user.me.return_value = SimpleNamespace(user_name="a/b")
    with pytest.raises(click.ClickException, match="Could not resolve"):
        upload_destination(ws, "proof")


@pytest.fixture
def target_report(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Route the durable-target check through a controlled unsatisfied list (#1607)."""
    from dataclasses import replace

    from apx_agent._runtime_targets import inspect_target as real_inspect

    seen: list[str] = []

    def _patch(unsatisfied: list[str]) -> list[str]:
        def fake_inspect(agent: Any, *, config: Any = None, target: str | None = None, **kwargs: Any) -> Any:
            seen.append(target)
            return replace(real_inspect(agent, config=config, target=target, **kwargs), unsatisfied=unsatisfied)

        monkeypatch.setattr("apx_agent._runtime_targets.inspect_target", fake_inspect)
        return seen

    return _patch


@pytest.mark.parametrize("memory,unsatisfied", [
    (False, ["sessions"]),
    (True, ["long_term_memory"]),
    (True, ["long_term_memory", "sessions"]),
], ids=["no-memory-gap", "memory-ltm-only", "memory-other-gap"])
def test_shared_target_check_drives_deploy_and_preflight(
    harness: dict[str, Any], target_report: Any, tmp_path: Path, memory: bool, unsatisfied: list[str]
) -> None:
    """#1607: one durable-target check definition serves deploy and doctor preflight."""
    from apx_agent._apps_api_deploy import preflight_apps_api

    config = _config() if memory else AgentConfig(
        name="proof", target="durable_agent_server",
        deploy={"backend": "apps_api", "entrypoint": "app"},
        session={"type": "managed", "store_name": "proof-sessions"},
    )
    seen = target_report(unsatisfied)
    agent = LlmAgent(name="proof")
    if memory and unsatisfied == ["long_term_memory"]:
        _deploy(harness, config, agent)
        assert "preflight passes" in preflight_apps_api(tmp_path, config, agent)
    else:
        with pytest.raises(ValueError, match="cannot satisfy requirements"):
            _deploy(harness, config, agent)
        with pytest.raises(ValueError, match="cannot satisfy requirements"):
            preflight_apps_api(tmp_path, config, agent)
    assert seen and set(seen) == {"durable_agent_server"}
