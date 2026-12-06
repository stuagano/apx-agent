"""Tests for Apps tool identity inference."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import click
import pytest

from apx_agent import Dependencies, ResourceSpec, require_user_api_scopes, tool
from apx_agent._apps_authorization import (
    AppDependency,
    AppFamilyPermissions,
    AuthorizationPlan,
    OperationAuthorization,
    ResolvedAppDependency,
    _operation_authorization_lines,
    authorization_summary_lines,
    compile_authorization_plan,
    infer_operation_authorization,
    read_app_family_permissions,
    read_workspace_apps_scope_allowlist,
    require_workspace_scope_allowlist,
)
from apx_agent._defaults import _get_workspace_client
from apx_agent._resources import attach_resources


def test_client_dependency_uses_service_identity() -> None:
    def lookup(ws: Dependencies.Client) -> str:
        return "ok"

    authorization = infer_operation_authorization(lookup)

    assert authorization.execution_identity == "service"
    assert authorization.requires_request_context is False


def test_inference_uses_inspection_dependency_callables(monkeypatch: pytest.MonkeyPatch) -> None:
    def lookup() -> str:
        return "ok"

    monkeypatch.setattr(
        "apx_agent._apps_authorization._tool_dependency_callables",
        lambda _fn: {"ws": _get_workspace_client},
    )

    assert infer_operation_authorization(lookup).execution_identity == "service"


@pytest.mark.parametrize("dependency", [Dependencies.UserClient, Dependencies.Workspace, Dependencies.Sql])
def test_user_client_dependencies_use_user_identity(dependency: Any) -> None:
    def lookup(client: str) -> str:
        return "ok"

    lookup.__annotations__["client"] = dependency

    authorization = infer_operation_authorization(lookup)

    assert authorization.execution_identity == "user"
    assert authorization.requires_request_context is True


@pytest.mark.parametrize("dependency", [Dependencies.Headers, Dependencies.Principal, Dependencies.Request])
def test_request_context_dependencies_do_not_select_identity(dependency: Any) -> None:
    def lookup(context: str) -> str:
        return "ok"

    lookup.__annotations__["context"] = dependency

    authorization = infer_operation_authorization(lookup)

    assert authorization.execution_identity == "service"
    assert authorization.requires_request_context is True


@pytest.mark.parametrize("dependency", [Dependencies.Progress, Dependencies.State])
def test_progress_and_state_do_not_select_identity(dependency: Any) -> None:
    def lookup(context: str) -> str:
        return "ok"

    lookup.__annotations__["context"] = dependency

    authorization = infer_operation_authorization(lookup)

    assert authorization.execution_identity == "service"
    assert authorization.requires_request_context is False


def test_matching_explicit_identity_succeeds() -> None:
    @tool(execution="service")
    def lookup(ws: Dependencies.Client) -> str:
        return "ok"

    assert infer_operation_authorization(lookup).execution_identity == "service"


def test_conflicting_explicit_identity_fails_with_tool_and_values() -> None:
    @tool(execution="user")
    def lookup(ws: Dependencies.Client) -> str:
        return "ok"

    with pytest.raises(ValueError, match="lookup.*user.*service"):
        infer_operation_authorization(lookup)


def test_mixed_client_dependencies_fail() -> None:
    def lookup(
        service_ws: Dependencies.Client,
        user_ws: Dependencies.UserClient,
    ) -> str:
        return "ok"

    with pytest.raises(ValueError, match="lookup.*user.*service"):
        infer_operation_authorization(lookup)


@pytest.mark.parametrize("declared", ["resource", "scope"])
def test_resource_or_scope_without_credential_dependency_defaults_to_user(declared: str) -> None:
    def lookup() -> str:
        return "ok"

    if declared == "resource":
        attach_resources(lookup, [ResourceSpec("uc_table", "main.sales.orders")])
    else:
        require_user_api_scopes(lookup, ["catalog.tables:read"])

    authorization = infer_operation_authorization(lookup)

    assert authorization.execution_identity == "user"
    assert authorization.requires_request_context is True


def test_pure_tool_uses_service_without_request_context() -> None:
    def lookup() -> str:
        return "ok"

    authorization = infer_operation_authorization(lookup)

    assert authorization.name == "lookup"
    assert authorization.execution_identity == "service"
    assert authorization.requires_request_context is False
    assert authorization.resources == ()
    assert authorization.user_api_scopes == ()


def test_compile_partitions_resources_scopes_and_structural_dependencies() -> None:
    def user_orders(ws: Dependencies.UserClient) -> str:
        return "ok"

    attach_resources(user_orders, [
        ResourceSpec("uc_table", "main.sales.orders"),
        ResourceSpec("uc_table", "main.shared.accounts"),
    ])
    require_user_api_scopes(user_orders, ["catalog.tables:read"])

    @tool(execution="service")
    def background_telemetry() -> str:
        return "ok"

    attach_resources(background_telemetry, [
        ResourceSpec("job", "telemetry-job"),
        ResourceSpec("uc_table", "main.shared.accounts"),
    ])

    from apx_agent import Agent

    plan = compile_authorization_plan(
        Agent(
            tools=[background_telemetry, user_orders],
            sub_agents=["https://peer.cloud.databricksapps.com"],
        ),
        model="databricks-claude-sonnet-4-6",
    )

    assert [operation.name for operation in plan.operations] == [
        "background_telemetry",
        "user_orders",
    ]
    assert plan.user_resources == (
        ResourceSpec("uc_table", "main.sales.orders"),
        ResourceSpec("uc_table", "main.shared.accounts"),
    )
    # The chat model is the Unity Gateway service the App SP calls (#1267).
    assert plan.service_resources == (
        ResourceSpec("job", "telemetry-job"),
        ResourceSpec("model_service", "system.ai.claude-sonnet-4-6"),
        ResourceSpec("uc_table", "main.shared.accounts"),
    )
    assert plan.user_api_scopes == ("ai-gateway", "catalog.tables:read", "sql")
    assert plan.app_dependencies == (
        AppDependency("https://peer.cloud.databricksapps.com"),
    )


def test_compile_rejects_raw_user_scope_on_service_operation() -> None:
    @tool(execution="service")
    def background_telemetry() -> str:
        return "ok"

    require_user_api_scopes(background_telemetry, ["catalog.tables:read"])

    from apx_agent import Agent

    with pytest.raises(ValueError, match="background_telemetry.*service.*catalog.tables:read"):
        compile_authorization_plan(Agent(tools=[background_telemetry]), model="model")


def test_compile_merges_one_operation_reachable_twice() -> None:
    """A pipeline that delegates to the same peer from two stages declares one
    operation twice; identical declarations are the same operation."""
    from apx_agent import Agent, SequentialAgent

    def lookup(ws: Dependencies.UserClient) -> str:
        return "ok"

    pipeline = SequentialAgent([Agent(name="first", tools=[lookup]), Agent(name="second", tools=[lookup])])
    plan = compile_authorization_plan(pipeline, model="model")
    assert [operation.name for operation in plan.operations].count("lookup") == 1


def test_compile_rejects_duplicate_reachable_operation_names() -> None:
    def user_lookup(ws: Dependencies.UserClient) -> str:
        return "ok"

    @tool(execution="service")
    def service_lookup() -> str:
        return "ok"

    user_lookup.__name__ = "duplicate"
    service_lookup.__name__ = "duplicate"

    from apx_agent import Agent

    with pytest.raises(ValueError, match="Duplicate reachable operation name 'duplicate'"):
        compile_authorization_plan(
            Agent(tools=[user_lookup, service_lookup]),
            model="model",
        )


def test_compile_output_order_is_independent_of_tool_order() -> None:
    @tool(execution="user")
    def z_lookup() -> str:
        return "ok"

    @tool(execution="service")
    def a_refresh() -> str:
        return "ok"

    attach_resources(z_lookup, [ResourceSpec("uc_table", "other.sales.orders")])
    attach_resources(a_refresh, [ResourceSpec("job", "refresh")])

    from apx_agent import Agent

    forward = compile_authorization_plan(Agent(tools=[z_lookup, a_refresh]), model="model")
    reverse = compile_authorization_plan(Agent(tools=[a_refresh, z_lookup]), model="model")

    assert forward == reverse


def test_compile_resolves_environment_backed_app_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apx_agent import Agent

    monkeypatch.setenv(
        "PEER_APP_URL",
        "https://peer.cloud.databricksapps.com",
    )

    plan = compile_authorization_plan(
        Agent(tools=[], sub_agents=["$PEER_APP_URL"]),
        model="model",
    )

    assert plan.app_dependencies == (
        AppDependency("https://peer.cloud.databricksapps.com"),
    )


@pytest.mark.parametrize(
    "binding_url",
    [
        "https://pricing.cloud.databricksapps.com",
        "https://pricing.cloud.databricksapps.com/.well-known/agent.json",
    ],
)
def test_compile_includes_finalized_named_binding_as_app_dependency(
    binding_url: str,
    tmp_path: Path,
) -> None:
    from apx_agent import Agent, AgentConfig, SequentialAgent, finalize_agent

    root = SequentialAgent(
        [Agent(name="review"), Agent(name="pricing")],
        name="root",
    )
    finalize_agent(
        root,
        AgentConfig(name="root", bindings={"pricing": binding_url}),
        pyproject_path=str(tmp_path / "missing.toml"),
    )

    plan = compile_authorization_plan(root, model="model")

    assert plan.app_dependencies == (
        AppDependency("https://pricing.cloud.databricksapps.com"),
    )


def test_compile_deduplicates_named_and_legacy_app_dependency(tmp_path: Path) -> None:
    from apx_agent import Agent, AgentConfig, SequentialAgent, finalize_agent

    peer_url = "https://pricing.cloud.databricksapps.com"
    legacy_url = f"{peer_url}/"
    root = SequentialAgent(
        [
            Agent(name="review"),
            Agent(name="pricing", sub_agents=[legacy_url]),
        ],
        name="root",
    )
    finalize_agent(
        root,
        AgentConfig(
            name="root",
            bindings={"pricing": f"{peer_url}/.well-known/agent.json"},
        ),
        pyproject_path=str(tmp_path / "missing.toml"),
    )

    plan = compile_authorization_plan(root, model="model")

    assert plan.app_dependencies == (AppDependency(legacy_url),)


def test_compile_excludes_external_https_named_binding(tmp_path: Path) -> None:
    from apx_agent import Agent, AgentConfig, SequentialAgent, finalize_agent

    root = SequentialAgent([Agent(name="pricing")], name="root")
    finalize_agent(
        root,
        AgentConfig(
            name="root",
            bindings={
                "pricing": "https://pricing.example.com/.well-known/agent.json",
            },
        ),
        pyproject_path=str(tmp_path / "missing.toml"),
    )

    plan = compile_authorization_plan(root, model="model")

    assert plan.app_dependencies == ()


def test_read_app_family_permissions_reads_only_group_policy(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    original = """\
[project]
name = "kept"

[tool.apx.deploy]
model = "kept-model"

[tool.apx.apps.permissions]
can_use_groups = ["z-users", "a-users", "z-users"]
can_manage_groups = ["operators", "operators"]
"""
    pyproject.write_text(original)

    permissions = read_app_family_permissions(pyproject)

    assert permissions == AppFamilyPermissions(
        can_use_groups=("a-users", "z-users"),
        can_manage_groups=("operators",),
    )
    assert pyproject.read_text() == original


@pytest.mark.parametrize(
    "content",
    [
        "[project]\nname = 'no-apx'\n",
        "[tool.apx.deploy]\nname = 'no-apps-policy'\n",
        "[tool.apx.apps]\nname = 'no-permissions'\n",
    ],
)
def test_read_app_family_permissions_missing_blocks_are_empty(
    tmp_path: Path,
    content: str,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(content)

    assert read_app_family_permissions(pyproject) == AppFamilyPermissions()


@pytest.mark.parametrize("key", ["can_use_groups", "can_manage_groups"])
@pytest.mark.parametrize("empty_name", ["", "   "])
def test_read_app_family_permissions_rejects_empty_group_names(
    tmp_path: Path,
    key: str,
    empty_name: str,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f"[tool.apx.apps.permissions]\n{key} = [{empty_name!r}]\n",
    )

    with pytest.raises(ValueError, match=key):
        read_app_family_permissions(pyproject)


def test_read_app_family_permissions_rejects_malformed_owned_block(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[tool.apx.apps]\npermissions = "not-a-table"\n')

    with pytest.raises(ValueError, match=r"tool\.apx\.apps\.permissions"):
        read_app_family_permissions(pyproject)


def test_read_app_family_permissions_sanitizes_malformed_toml(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    marker = "configured-text-must-not-leak"
    pyproject.write_text(
        "[tool.apx.apps.permissions]\n"
        f'can_use_groups = ["{marker}"\n',
    )

    with pytest.raises(ValueError) as exc_info:
        read_app_family_permissions(pyproject)

    error = str(exc_info.value)
    assert len(error) < 200
    assert marker not in error


@pytest.mark.parametrize(
    "value",
    ['"not-an-array"', '["valid-group", 7]'],
    ids=["non-array", "non-string-member"],
)
def test_read_app_family_permissions_rejects_invalid_group_shapes(
    tmp_path: Path,
    value: str,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f"[tool.apx.apps.permissions]\ncan_use_groups = {value}\n",
    )

    with pytest.raises(ValueError, match="can_use_groups") as exc_info:
        read_app_family_permissions(pyproject)

    assert len(str(exc_info.value)) < 200


def test_read_app_family_permissions_rejects_group_in_both_roles(
    tmp_path: Path,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[tool.apx.apps.permissions]\n"
        'can_use_groups = ["operators"]\n'
        'can_manage_groups = ["operators"]\n',
    )

    with pytest.raises(ValueError, match="both CAN_USE and CAN_MANAGE"):
        read_app_family_permissions(pyproject)


def test_authorization_summary_is_deterministic_and_complete() -> None:
    user_operation = OperationAuthorization(
        name="z_user_lookup",
        execution_identity="user",
        requires_request_context=True,
        resources=(ResourceSpec("uc_table", "main.sales.orders"),),
        user_api_scopes=(),
    )
    service_operation = OperationAuthorization(
        name="a_background_job",
        execution_identity="service",
        requires_request_context=False,
        resources=(ResourceSpec("job", "job-123"),),
        user_api_scopes=(),
    )
    plan = AuthorizationPlan(
        operations=(user_operation, service_operation),
        user_resources=(ResourceSpec("uc_table", "main.sales.orders"),),
        service_resources=(
            ResourceSpec("job", "job-123"),
            ResourceSpec("serving_endpoint", "model-endpoint"),
        ),
        user_api_scopes=("sql",),
        app_dependencies=(
            AppDependency("https://peer.cloud.databricksapps.com"),
        ),
    )
    resolved = [
        ResolvedAppDependency(
            id="app-id-123",
            name="peer-app",
            url="https://peer.cloud.databricksapps.com",
        ),
    ]
    policy = AppFamilyPermissions(
        can_use_groups=("audience-b", "audience-a"),
        can_manage_groups=("admins",),
    )

    assert authorization_summary_lines(
        plan,
        resolved,
        policy,
        explicit_resources=("secret llm-key: READ",),
    ) == [
        "Agent principal:",
        "  - app service principal (no identity= declared on the agent)",
        "Operation authorization:",
        "  - a_background_job | service | job job-123 | CAN_MANAGE_RUN",
        "  - z_user_lookup | user | uc_table main.sales.orders | sql",
        "User operations:",
        "  - z_user_lookup",
        "Service operations:",
        "  - a_background_job",
        "User scopes:",
        "  - sql",
        "Service resources:",
        "  - job job-123: CAN_MANAGE_RUN",
        "  - serving_endpoint model-endpoint: CAN_QUERY",
        "Explicit/plugin resources:",
        "  - secret llm-key: READ",
        "App-to-App dependencies:",
        "  - https://peer.cloud.databricksapps.com -> peer-app (id: app-id-123) "
        "| trust: per-hop user OBO (CAN_USE = infra reachability)",
        "Audience groups:",
        "  - audience-a: CAN_USE",
        "  - audience-b: CAN_USE",
        "Admin groups:",
        "  - admins: CAN_MANAGE",
    ]


def test_resource_less_user_tool_is_not_labeled_app_credentials() -> None:
    """#1331: a scaffolded custom SQL tool (``Dependencies.Workspace``) runs OBO
    as the calling user; the summary must not claim ``App credentials``."""

    def sample_dicom_tags(ws: Dependencies.Workspace) -> dict[str, Any]:
        return {"rows": []}

    operation = infer_operation_authorization(sample_dicom_tags)

    assert operation.execution_identity == "user"
    assert operation.resources == ()
    [line] = _operation_authorization_lines((operation,))
    assert line == (
        "sample_dicom_tags | user | (no declared resource) | "
        "calling user (OBO; no scopes declared)"
    )
    assert "App credentials" not in line


def test_resource_less_service_tool_keeps_app_credentials() -> None:
    """A tool with no user dependency genuinely runs on the App's credentials."""

    def background() -> str:
        return "ok"

    operation = infer_operation_authorization(background)

    assert operation.execution_identity == "service"
    [line] = _operation_authorization_lines((operation,))
    assert line == "background | service | (no declared resource) | App credentials"


def _plan_with_scopes(*scopes: str) -> AuthorizationPlan:
    return AuthorizationPlan(
        operations=(),
        user_resources=(),
        service_resources=(),
        user_api_scopes=scopes,
        app_dependencies=(),
    )


def test_workspace_allowlist_unread_does_not_block() -> None:
    ws = MagicMock()
    ws.workspace_settings_v2.get_public_workspace_setting.side_effect = RuntimeError("nope")
    read = read_workspace_apps_scope_allowlist(ws)
    assert read.readable is False
    require_workspace_scope_allowlist(ws, _plan_with_scopes("sql"))


def test_workspace_allowlist_unrestricted_does_not_block() -> None:
    ws = MagicMock()
    ws.workspace_settings_v2.get_public_workspace_setting.return_value = SimpleNamespace(
        effective_allowed_apps_user_api_scopes=None,
        allowed_apps_user_api_scopes=None,
    )
    read = read_workspace_apps_scope_allowlist(ws)
    assert read.readable is True
    assert read.allowed_scopes is None
    require_workspace_scope_allowlist(ws, _plan_with_scopes("sql"))


def test_workspace_allowlist_wildcard_does_not_block() -> None:
    """``["*"]`` is the "all scopes allowed" allowlist (seen live on a workspace)."""
    ws = MagicMock()
    ws.workspace_settings_v2.get_public_workspace_setting.return_value = SimpleNamespace(
        effective_allowed_apps_user_api_scopes=SimpleNamespace(allowed_scopes=["*"]),
        allowed_apps_user_api_scopes=None,
    )
    read = read_workspace_apps_scope_allowlist(ws)
    assert read.readable is True
    assert read.allowed_scopes is None
    require_workspace_scope_allowlist(ws, _plan_with_scopes("sql", "catalog.tables:read"))


def test_workspace_allowlist_missing_sql_fails_deploy() -> None:
    ws = MagicMock()
    ws.workspace_settings_v2.get_public_workspace_setting.return_value = SimpleNamespace(
        effective_allowed_apps_user_api_scopes=SimpleNamespace(allowed_scopes=["genie"]),
        allowed_apps_user_api_scopes=None,
    )
    with pytest.raises(click.ClickException, match="allowedAppsUserApiScopes") as raised:
        require_workspace_scope_allowlist(ws, _plan_with_scopes("sql", "genie"))
    msg = str(raised.value)
    assert "- sql:" in msg
    assert "- genie:" not in msg


@pytest.mark.parametrize("effective", [True, False])
def test_workspace_allowlist_wildcard_does_not_block(effective: bool) -> None:
    ws = MagicMock()
    wildcard = SimpleNamespace(allowed_scopes=["*"])
    ws.workspace_settings_v2.get_public_workspace_setting.return_value = SimpleNamespace(
        effective_allowed_apps_user_api_scopes=wildcard if effective else None,
        allowed_apps_user_api_scopes=SimpleNamespace(allowed_scopes=[]) if effective else wildcard,
    )
    read = read_workspace_apps_scope_allowlist(ws)
    assert read.readable is True
    assert read.allowed_scopes is None
    require_workspace_scope_allowlist(ws, _plan_with_scopes("sql", "ai-gateway"))


@pytest.mark.parametrize("scopes", [[], ["genie"]])
def test_workspace_allowlist_effective_restrictions_override_declared_wildcard(
    scopes: list[str],
) -> None:
    ws = MagicMock()
    ws.workspace_settings_v2.get_public_workspace_setting.return_value = SimpleNamespace(
        effective_allowed_apps_user_api_scopes=SimpleNamespace(allowed_scopes=scopes),
        allowed_apps_user_api_scopes=SimpleNamespace(allowed_scopes=["*"]),
    )
    read = read_workspace_apps_scope_allowlist(ws)
    assert read.readable is True
    assert read.allowed_scopes == frozenset(scopes)
    with pytest.raises(click.ClickException, match="allowedAppsUserApiScopes"):
        require_workspace_scope_allowlist(ws, _plan_with_scopes("sql"))
