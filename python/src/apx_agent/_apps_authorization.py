"""Infer the credential identity required by one declared Apps operation."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlparse

import click

from ._defaults import (
    _get_principal,
    _get_request,
    _get_sql_runner,
    _get_user_client,
    _get_workspace_client,
    get_databricks_headers,
)
from ._env import resolve_env_var
from ._inspection import _tool_dependency_callables
from ._llm import model_service_name
from ._resources import (
    ResourceSpec,
    _iter_sub_agents,
    _iter_tool_fns,
    _sub_agent_to_endpoint,
    get_resources,
    get_user_api_scopes,
    resources_to_databricks_yml,
    user_api_scopes_for,
)
from ._tool import ExecutionIdentity, get_tool_metadata

if TYPE_CHECKING:
    from ._agents import BaseAgent

__all__ = [
    "AppDependency",
    "AppFamilyPermissions",
    "AuthorizationPlan",
    "OperationAuthorization",
    "ResolvedAppDependency",
    "WorkspaceAppsScopeAllowlist",
    "authorization_summary_lines",
    "compile_authorization_plan",
    "infer_operation_authorization",
    "read_app_family_permissions",
    "read_workspace_apps_scope_allowlist",
    "require_workspace_scope_allowlist",
]


@dataclass(frozen=True)
class OperationAuthorization:
    """The identity and declarations required to execute one tool operation."""

    name: str
    execution_identity: ExecutionIdentity
    requires_request_context: bool
    resources: tuple[ResourceSpec, ...]
    user_api_scopes: tuple[str, ...]
    # The named service principal a "service" operation runs as. None means
    # the App's own service principal — the only credential an App container
    # actually holds unless the name matches it.
    principal: str | None = None
    # URL the app process calls directly: a remote MCP server, a remote
    # sub-agent, or the spec an ``openapi_tool`` fetches at startup.
    remote_url: str | None = None


@dataclass(frozen=True)
class AppDependency:
    """One Databricks App peer for A2A.

    Trust is per-hop user OBO. The native ``CAN_USE`` resource is only a
    fallback for distinct-SP topologies; it is inapplicable where apps share
    one service principal.
    """

    url: str


@dataclass(frozen=True)
class ResolvedAppDependency:
    """Immutable workspace identity for one exact App dependency match."""

    id: str
    name: str
    url: str
    # The peer App's configured user API scopes. A forwarded user token must carry
    # them for the peer to accept the caller (otherwise 401 MCP_USER_AUTH_REQUIRED).
    user_api_scopes: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppFamilyPermissions:
    """Group-only permissions shared by an App family."""

    can_use_groups: tuple[str, ...] = ()
    can_manage_groups: tuple[str, ...] = ()


@dataclass(frozen=True)
class AuthorizationPlan:
    """Identity-partitioned Apps authorization requirements for an agent."""

    operations: tuple[OperationAuthorization, ...]
    user_resources: tuple[ResourceSpec, ...]
    service_resources: tuple[ResourceSpec, ...]
    user_api_scopes: tuple[str, ...]
    app_dependencies: tuple[AppDependency, ...]
    # The agent's declared identity ("sp" | "obo" | "named-sp:<name>"), when it
    # declares one. None means tools keep today's per-tool inference.
    agent_identity: str | None = None
    # Chat model this plan was compiled for. None when there is no chat model.
    # ``user_api_scopes`` includes ``ai-gateway`` when this is set; the model is
    # a ``model_service`` service resource, not a ``serving_endpoint``.
    model: str | None = None
    # Every ``http(s)`` ``sub_agents`` URL, called from the app process.
    sub_agent_urls: tuple[str, ...] = ()
    # Group whose role a role-required App Space assumes for user authorization,
    # read at deploy preflight. None when the deploy is not to such a space.
    space_role: str | None = None


_USER_DEPENDENCIES = frozenset({_get_user_client, _get_sql_runner})
_REQUEST_CONTEXT_DEPENDENCIES = frozenset({
    get_databricks_headers,
    _get_principal,
    _get_request,
})
_AGENT_CARD_SUFFIX = "/.well-known/agent.json"


def read_app_family_permissions(pyproject_path: Path) -> AppFamilyPermissions:
    """Read only ``[tool.apx.apps.permissions]`` from a deployment project."""
    if not pyproject_path.is_file():
        return AppFamilyPermissions()

    data = tomllib.loads(pyproject_path.read_text())
    section: Any = data
    for key in ("tool", "apx", "apps", "permissions"):
        if not isinstance(section, dict):
            raise ValueError(
                "[tool.apx.apps.permissions] must be a TOML table."
            )
        if key not in section:
            return AppFamilyPermissions()
        section = section[key]
    if not isinstance(section, dict):
        raise ValueError("[tool.apx.apps.permissions] must be a TOML table.")

    def groups(key: str) -> list[str]:
        raw = section.get(key, [])
        if not isinstance(raw, list) or any(
            not isinstance(name, str) or not name.strip()
            for name in raw
        ):
            raise ValueError(
                f"[tool.apx.apps.permissions].{key} must contain non-empty group names."
            )
        return sorted(set(raw))

    can_use_groups = groups("can_use_groups")
    can_manage_groups = groups("can_manage_groups")
    overlap = sorted(set(can_use_groups) & set(can_manage_groups))
    if overlap:
        raise ValueError(
            "[tool.apx.apps.permissions] cannot grant the same group both "
            f"CAN_USE and CAN_MANAGE: {', '.join(overlap)}."
        )
    return AppFamilyPermissions(
        can_use_groups=tuple(can_use_groups),
        can_manage_groups=tuple(can_manage_groups),
    )


def _agent_principal_lines(identity: str | None) -> list[str]:
    """One line naming the principal the agent's own work runs as.

    The platform injects one service principal per App, so a declared name is
    reported as that App service principal rather than as a second credential
    apx does not have.
    """
    if identity is None:
        return ["app service principal (no identity= declared on the agent)"]
    if identity == "obo":
        return ["the calling user, on-behalf-of (every undeclared tool)"]
    if identity == "sp":
        return ["app service principal"]
    from ._tool_scope import named_sp_name

    name = named_sp_name(identity)
    return [
        f"app service principal, declared as {name!r} "
        "(a Databricks App has one service principal; deploy rejects a name "
        "the App record does not carry)"
    ]


def _obo_callers(plan: AuthorizationPlan) -> list[str]:
    """Tools and sub-agent hops that run as the calling user (per-hop OBO)."""
    return [*(f"tool {op.name!r}" for op in plan.operations if op.execution_identity == "user"),
            *(f"sub-agent {url!r}" for url in plan.sub_agent_urls)]


def authorization_summary_lines(
    plan: AuthorizationPlan,
    resolved_dependencies: list[ResolvedAppDependency],
    family_permissions: AppFamilyPermissions,
    *,
    explicit_resources: tuple[str, ...] = (),
) -> list[str]:
    """Render the deterministic, credential-free Apps authorization summary."""
    sections = (
        ("Agent principal:", _agent_principal_lines(plan.agent_identity)),
        (
            "Operation authorization:",
            _operation_authorization_lines(plan.operations),
        ),
        (
            "User operations:",
            sorted(
                operation.name
                for operation in plan.operations
                if operation.execution_identity == "user"
            ),
        ),
        (
            "Service operations:",
            sorted(
                operation.name
                for operation in plan.operations
                if operation.execution_identity == "service"
            ),
        ),
        ("User scopes:", sorted(plan.user_api_scopes)),
        (
            "Service resources:",
            [
                f"{resource.kind} {resource.identifier}: {_resource_permission(resource)}"
                for resource in sorted(
                    plan.service_resources,
                    key=lambda item: (item.kind, item.identifier),
                )
            ],
        ),
        ("Explicit/plugin resources:", sorted(explicit_resources)),
        (
            # A2A trust is per-hop user OBO (the caller's token rides to the
            # peer, which runs under the *user's* UC grants); the app-to-app
            # CAN_USE grant is infra reachability, not access control. Surface
            # that on every dependency so the boundary is visible where the
            # grant is declared. See docs/design/a2a-trust-model.md (#814).
            "App-to-App dependencies:",
            [
                f"{dependency.url} -> {dependency.name} (id: {dependency.id}) "
                "| trust: per-hop user OBO (CAN_USE = infra reachability)"
                for dependency in sorted(
                    resolved_dependencies,
                    key=lambda item: (item.url, item.name, item.id),
                )
            ],
        ),
        (
            "Audience groups:",
            [
                f"{group}: CAN_USE"
                for group in sorted(family_permissions.can_use_groups)
            ],
        ),
        (
            "Admin groups:",
            [
                f"{group}: CAN_MANAGE"
                for group in sorted(family_permissions.can_manage_groups)
            ],
        ),
    )
    if plan.space_role is not None:
        # #1070: a role-required space acts with the role, not the user; deploy
        # refuses user-identity tools and hops there, so none remain here.
        sections += ((
            "App Space role:",
            [f"group {plan.space_role!r}: users act with this role's permissions; "
             "no tools or sub-agent hops run as the user"],
        ),)
    lines: list[str] = []
    for heading, entries in sections:
        lines.append(heading)
        lines.extend(f"  - {entry}" for entry in entries)
        if not entries:
            lines.append("  - (none)")
    return lines


def _principal_clause(operation: OperationAuthorization) -> str:
    """``user`` / ``service`` plus the service-principal name when one is pinned."""
    if operation.execution_identity == "service" and operation.principal:
        return f"service as {operation.principal}"
    return operation.execution_identity


def _operation_authorization_lines(
    operations: tuple[OperationAuthorization, ...],
) -> list[str]:
    lines: list[str] = []
    for operation in sorted(operations, key=lambda item: item.name):
        if not operation.resources:
            if operation.user_api_scopes:
                authorization = ", ".join(operation.user_api_scopes)
            elif operation.execution_identity == "user":
                # Runs OBO as the calling user (the principal column already
                # says ``user``); with no declared resource or scope there is
                # nothing more specific to claim — never "App credentials".
                authorization = "calling user (OBO; no scopes declared)"
            else:
                authorization = "App credentials"
            lines.append(
                f"{operation.name} | {_principal_clause(operation)} | "
                f"(no declared resource) | {authorization}"
            )
            continue
        for resource in sorted(
            operation.resources,
            key=lambda item: (item.kind, item.identifier),
        ):
            if operation.execution_identity == "service":
                authorization = _resource_permission(resource)
            else:
                authorization = ", ".join(sorted({
                    *user_api_scopes_for((resource,)),
                    *operation.user_api_scopes,
                }))
            lines.append(
                f"{operation.name} | {_principal_clause(operation)} | "
                f"{resource.kind} {resource.identifier} | {authorization}"
            )
    return lines


def _resource_permission(resource: ResourceSpec) -> str:
    [entry] = resources_to_databricks_yml([resource])
    # Entries may carry a resource-level ``name``/``description`` handle next to
    # the single typed block; select the typed body by its dict value.
    [body] = [v for v in entry.values() if isinstance(v, dict)]
    permission = body.get("permission")
    if not isinstance(permission, str):  # pragma: no cover - closed renderer table
        raise ValueError(
            f"Resource {resource.kind!r} has no generated Apps permission."
        )
    return permission


def infer_operation_authorization(fn: Callable[..., Any]) -> OperationAuthorization:
    """Infer one tool's execution identity from its declared dependencies.

    Existing dependency declarations remain the sole source of identity. A
    tool with no credential dependency defaults to user when it declares a
    resource or raw OBO scope, preserving the current fail-closed boundary.
    """
    resources = tuple(get_resources(fn))
    user_api_scopes = tuple(get_user_api_scopes(fn))
    dependencies = set(_tool_dependency_callables(fn).values())

    identities: set[ExecutionIdentity] = set()
    if _get_workspace_client in dependencies:
        identities.add("service")
    if dependencies & _USER_DEPENDENCIES:
        identities.add("user")

    name = fn.__name__
    if len(identities) > 1:
        raise ValueError(
            f"Tool {name!r} mixes user and service credential dependencies; "
            "split it into separate operations."
        )

    metadata = get_tool_metadata(fn)
    explicit = metadata.execution if metadata is not None else None
    inferred = next(iter(identities), None)
    if explicit is not None and inferred is not None and explicit != inferred:
        raise ValueError(
            f"Tool {name!r} declares execution={explicit!r} but dependencies "
            f"require {inferred!r}."
        )

    execution_identity: ExecutionIdentity
    if explicit is not None:
        execution_identity = explicit
    elif inferred is not None:
        execution_identity = inferred
    elif resources or user_api_scopes:
        execution_identity = "user"
    else:
        execution_identity = "service"

    return OperationAuthorization(
        name=name,
        execution_identity=execution_identity,
        requires_request_context=(
            execution_identity == "user"
            or bool(dependencies & _REQUEST_CONTEXT_DEPENDENCIES)
        ),
        resources=resources,
        user_api_scopes=user_api_scopes,
        principal=(
            metadata.service_principal_name if metadata is not None else None
        ),
        remote_url=metadata.remote_url if metadata is not None else None,
    )


def compile_authorization_plan(
    agent: "BaseAgent",
    *,
    model: str,
    agent_identity: str | None = None,
) -> AuthorizationPlan:
    """Compile operation declarations into user and service authorization."""
    operations = tuple(sorted(
        (infer_operation_authorization(fn) for fn in _iter_tool_fns(agent)),
        key=lambda operation: (
            operation.name,
            operation.execution_identity,
            operation.requires_request_context,
            tuple(sorted(
                (resource.kind, resource.identifier)
                for resource in operation.resources
            )),
            tuple(sorted(operation.user_api_scopes)),
            operation.principal or "",
        ),
    ))
    # One tool (or one peer) reachable from several leaves is one operation; two
    # different declarations under one name are ambiguous and rejected.
    by_name: dict[str, OperationAuthorization] = {}
    for operation in operations:
        if operation.name in by_name and by_name[operation.name] != operation:
            raise ValueError(f"Duplicate reachable operation name {operation.name!r}.")
        by_name[operation.name] = operation
    operations = tuple(by_name.values())
    user_resources: set[ResourceSpec] = set()
    # The chat model is not a serving_endpoint grant. get_llm always calls it
    # through Unity Gateway (``/ai-gateway/mlflow/v1``) with the App's own
    # credentials, so it is a ``model_service`` resource the App service
    # principal gets EXECUTE on (#1267), plus the ``ai-gateway`` OBO scope
    # (added below). A ``bedrock:…`` scheme still provisions an external-model
    # serving endpoint (``_external_model``), but that endpoint is not the
    # chat-model transport and is not granted here.
    service_resources: set[ResourceSpec] = set()
    chat_service = model_service_name(model) if model else None
    if chat_service is not None:
        service_resources.add(ResourceSpec("model_service", chat_service))
    raw_user_scopes: set[str] = {"ai-gateway"} if model else set()

    for operation in operations:
        if operation.execution_identity == "user":
            user_resources.update(operation.resources)
            raw_user_scopes.update(operation.user_api_scopes)
            continue
        if operation.user_api_scopes:
            scopes = ", ".join(sorted(operation.user_api_scopes))
            raise ValueError(
                f"Tool {operation.name!r} executes as service and cannot declare "
                f"user API scopes: {scopes}."
            )
        service_resources.update(operation.resources)

    app_dependencies: set[AppDependency] = set()
    sub_agent_urls: set[str] = set()
    for raw in _iter_sub_agents(agent):
        resolved = resolve_env_var(raw)
        if not resolved:
            continue
        if resolved.startswith(("http://", "https://")):
            sub_agent_urls.add(resolved)
        if _is_apps_https_url(resolved):
            app_dependencies.add(AppDependency(resolved))
            continue
        endpoint = _sub_agent_to_endpoint(resolved)
        if endpoint is not None:
            service_resources.add(endpoint)
    for binding in getattr(agent, "_apx_remote_leaf_bindings", {}).values():
        app_url = binding.card_url.rstrip("/")
        if app_url.endswith(_AGENT_CARD_SUFFIX):
            app_url = app_url[: -len(_AGENT_CARD_SUFFIX)]
        if _is_apps_https_url(app_url) and not any(
            dependency.url.rstrip("/") == app_url
            for dependency in app_dependencies
        ):
            app_dependencies.add(AppDependency(app_url))

    ordered_user_resources = tuple(sorted(
        user_resources,
        key=lambda resource: (resource.kind, resource.identifier),
    ))
    ordered_service_resources = tuple(sorted(
        service_resources,
        key=lambda resource: (resource.kind, resource.identifier),
    ))
    user_api_scopes = tuple(sorted({
        *user_api_scopes_for(ordered_user_resources, model=model),
        *raw_user_scopes,
    }))
    return AuthorizationPlan(
        operations=operations,
        user_resources=ordered_user_resources,
        service_resources=ordered_service_resources,
        user_api_scopes=user_api_scopes,
        app_dependencies=tuple(sorted(
            app_dependencies,
            key=lambda dependency: dependency.url,
        )),
        agent_identity=agent_identity,
        model=model,
        sub_agent_urls=tuple(sorted(sub_agent_urls)),
    )


def _is_apps_https_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname
    if host is None:
        return False
    host = host.lower()
    return (
        parsed.scheme == "https"
        and (host == "databricksapps.com" or host.endswith(".databricksapps.com"))
    )


@dataclass(frozen=True)
class WorkspaceAppsScopeAllowlist:
    """Workspace ``allowedAppsUserApiScopes`` read-back.

    ``allowed_scopes is None`` means the workspace does not restrict Apps OBO
    scopes (no list, or the ``"*"`` wildcard list). ``readable=False`` means the
    GET failed and callers must not treat that as an empty allowlist.
    """

    allowed_scopes: frozenset[str] | None
    readable: bool


def read_workspace_apps_scope_allowlist(ws: Any) -> WorkspaceAppsScopeAllowlist:
    """Read the workspace Apps OAuth-scope allowlist. Never invent a default list."""
    try:
        setting = ws.workspace_settings_v2.get_public_workspace_setting(
            "allowedAppsUserApiScopes"
        )
    except Exception:
        return WorkspaceAppsScopeAllowlist(allowed_scopes=None, readable=False)
    effective = setting.effective_allowed_apps_user_api_scopes
    declared = setting.allowed_apps_user_api_scopes
    message = effective if effective is not None else declared
    if message is None:
        return WorkspaceAppsScopeAllowlist(allowed_scopes=None, readable=True)
    scopes = message.allowed_scopes
    if not isinstance(scopes, list) or any(not isinstance(scope, str) for scope in scopes):
        return WorkspaceAppsScopeAllowlist(allowed_scopes=None, readable=True)
    if "*" in scopes:  # the wildcard allowlist: every scope is allowed
        return WorkspaceAppsScopeAllowlist(allowed_scopes=None, readable=True)
    return WorkspaceAppsScopeAllowlist(
        allowed_scopes=None if "*" in scopes else frozenset(scopes),
        readable=True,
    )


def require_workspace_scope_allowlist(ws: Any, plan: AuthorizationPlan) -> None:
    """Fail deploy when the plan requests scopes the workspace has blocked."""
    from ._app_space import _scope_owners

    read = read_workspace_apps_scope_allowlist(ws)
    if not read.readable or read.allowed_scopes is None:
        return
    missing = sorted(set(plan.user_api_scopes) - read.allowed_scopes)
    if not missing:
        return
    lines = [
        f"  - {scope}: needed by {', '.join(_scope_owners(plan, scope))}"
        for scope in missing
    ]
    raise click.ClickException(
        "Workspace allowedAppsUserApiScopes is missing required scopes; "
        "ask the workspace admin to grant them:\n" + "\n".join(lines)
    )
