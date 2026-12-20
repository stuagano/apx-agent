"""Native App Space validation and SDK-owned Runtime Store binding."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from pathlib import Path

import click

RUNTIME_STORE_VARIABLES = {
    "DATABRICKS_AGENTBRICKS_RUNTIME_STORE_" + suffix: "apx_runtime_store_" + suffix.lower()
    for suffix in ("LAKEBASE_BRANCH", "DATABASE", "USERNAME", "SCHEMA")
}


def validate_space_env(env: list[dict[str, Any]]) -> None:
    forbidden = {"PIP_INDEX_URL", "UV_INDEX_URL", "UV_DEFAULT_INDEX",
                 "DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL", "DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LAKEBASE_ENDPOINT"}
    if any(entry.get("name") in forbidden for entry in env):
        raise click.ClickException("Remove local/legacy Runtime Store and package-index overrides for App Space deployment.")


def reject_package_bypasses(source: Path, *, lock: bool) -> None:
    """App Space installs packages only through Databricks-managed proxies; refuse inputs that bypass them."""
    from ._doctor import _SPACE_DOCS, space_package_bypasses

    try:
        found = space_package_bypasses(source, lock=lock)
    except ValueError as exc:
        raise click.ClickException(f"Could not read the staged install inputs in {source}: {exc}") from exc
    if found:
        raise click.ClickException(
            "App Space installs packages only through Databricks-managed proxies; custom package repositories "
            "aren't supported. These staged install inputs bypass them:\n"
            + "\n".join(f"  - {line}" for line in found) + f"\nSee {_SPACE_DOCS}")


def validate_space_source(cwd: Path, app: dict[str, Any]) -> None:
    """Source configuration must not replace the validated bundle binding."""
    import yaml

    validate_space_env(app.get("config", {}).get("env", []))
    source = app.get("source_code_path")
    if not isinstance(source, str) or "${" in source:
        raise click.ClickException("App Space requires a literal source_code_path.")
    reject_package_bypasses(cwd / source, lock=True)
    for name in ("app.yaml", "app.yml"):
        path = cwd / source / name
        if path.exists():
            config = yaml.safe_load(path.read_text()) or {}
            env = config.get("env", [])
            validate_space_env(env)
            if any(str(entry.get("name")).startswith("DATABRICKS_AGENTBRICKS_RUNTIME_STORE_")
                   or entry.get("name") == "APX_APPS_HOST" for entry in env):
                raise click.ClickException("Put the host selector and Runtime Store binding in databricks.yml, not source app.yaml/app.yml.")


def validate_space_bundle(doc: dict[str, Any], *, bundle_key: str) -> str:
    """Offline App Space bundle-shape checks; returns the declared space name."""
    app = doc["resources"]["apps"][bundle_key]
    space = app.get("space")
    if not isinstance(space, str) or not space or "${" in space:
        raise click.ClickException("App Space must be a literal non-empty name in the root app declaration.")
    if doc.get("include") or doc.get("permissions"):
        raise click.ClickException("App Space deployment requires a self-contained bundle without bundle-level permissions.")
    if any(key in app for key in ("compute_size", "compute_min_instances", "compute_max_instances")):
        raise click.ClickException("App Space selects its compute; remove dedicated-instance scaling fields.")
    if any(app.get(key) for key in ("resources", "user_api_scopes", "permissions")):
        raise click.ClickException("App Space permissions are inherited; remove app resources, user_api_scopes and permissions declarations.")
    for target in doc.get("targets", {}).values():
        if target.get("permissions") or target.get("presets"):
            raise click.ClickException("App Space deployment does not support target permission or preset overrides.")
        override = target.get("resources", {}).get("apps", {}).get(bundle_key, {})
        if set(override) - {"name"}:
            raise click.ClickException("App Space runtime configuration must be in the root app declaration, not target overrides.")
        if any(name.endswith("_keepalive") for name in target.get("resources", {}).get("jobs", {})):
            raise click.ClickException("Configure the paused keepalive job in the root declaration, not target overrides.")
    env = app.get("config", {}).get("env", [])
    validate_space_env(env)
    for name, job in doc.get("resources", {}).get("jobs", {}).items():
        if name.endswith("_keepalive") and job.get("schedule", {}).get("pause_status") != "PAUSED":
            raise click.ClickException("Pause or remove the generated keepalive job before deploying to an App Space.")
    return space


def _scope_owners(plan: Any, scope: str) -> list[str]:
    """Name what in the plan needs ``scope``: user-identity tools and the chat model."""
    from ._resources import user_api_scopes_for

    owners = [f"tool {op.name!r}" for op in plan.operations if op.execution_identity == "user"
              and scope in {*op.user_api_scopes, *user_api_scopes_for(op.resources)}]
    if plan.model and scope in user_api_scopes_for((), model=plan.model):
        owners.append(f"chat model {plan.model!r}")
    return owners


_SPACE_EGRESS_DOCS = "https://docs.databricks.com/aws/en/dev-tools/databricks-apps/governed-agentic-app-building"


def _reject_external_tools(plan: Any, workspace_client: Any) -> None:
    """App Space Beta has no public internet egress: refuse tools that call outside the workspace.

    An Apps URL passes only when ``apps.get`` resolves it to this workspace: a
    peer App in another workspace is public internet from the space, and the
    forwarded user token is scoped to this workspace anyway. Plain ``@tool``
    functions that open their own HTTP clients declare nothing to check.
    """
    from urllib.parse import urlparse

    from databricks.sdk.errors import NotFound

    from ._apps_authorization import _is_apps_https_url
    from ._remote import _url_to_app_name
    from .mcp_consume import _same_origin

    def in_workspace(url: str) -> bool:
        if _same_origin(url, workspace_client.config.host):
            return True
        name = _url_to_app_name(url)
        if not _is_apps_https_url(url) or name is None:
            return False
        try:
            app = workspace_client.apps.get(name)
        except NotFound:
            return False
        return app.url is not None and urlparse(app.url).hostname == urlparse(url).hostname

    callers = [(f"tool {op.name!r}", op.remote_url) for op in plan.operations if op.remote_url is not None]
    callers += [(f"sub-agent {url!r}", url) for url in plan.sub_agent_urls]
    lines = [f"  - {who} calls {urlparse(url).hostname}" for who, url in callers if not in_workspace(url)]
    if lines:
        raise click.ClickException(
            "App Space apps have no public internet egress; these tools call hosts outside the workspace:\n"
            + "\n".join(lines) + f"\nSee {_SPACE_EGRESS_DOCS}")


def _require_checked(check: Any) -> None:
    """Fail the deploy on a FAIL row; an unverified read warns and continues."""
    from ._doctor import Status

    if check.status is Status.FAIL:
        raise click.ClickException(f"{check.name}: {check.detail}. {check.fix}")
    if check.status is Status.WARN:
        click.echo(f"# WARNING: {check.name}: {check.detail}. {check.fix}", err=True)


def _require_partner_ai(workspace_client: Any) -> None:
    """Fail when the workspace setting reads off; an unreadable setting is a warning, not a failure."""
    from ._doctor import check_space_partner_ai

    _require_checked(check_space_partner_ai(workspace_client))


def _require_space_region(workspace_client: Any) -> None:
    """Fail closed when the workspace is GovCloud or outside the App Space Beta regions."""
    from ._doctor import check_space_region

    _require_checked(check_space_region(workspace_client))


@dataclass(frozen=True)
class SpacePreflight:
    """The SDK client a space deploy continues with, and the group whose role the space assumes (None: no role)."""

    client: Any
    role: str | None


def validate_space_deployment(
    doc: dict[str, Any], *, bundle_key: str, app_name: str, profile: str | None,
    plan: Any, family_permissions: Any,
) -> SpacePreflight:
    """Read inherited policy; never migrate an app or widen a space's grants."""
    space = validate_space_bundle(doc, bundle_key=bundle_key)
    if not profile:
        raise click.ClickException("App Space deployment requires an explicit --profile.")
    if family_permissions.can_use_groups or family_permissions.can_manage_groups:
        raise click.ClickException("App Space deployment cannot reconcile app-family grants; configure access through the space.")

    try:
        from databricks_agentkit._api_client import _AgentBricksApiClient
    except ImportError as exc:
        raise click.ClickException("Install apx-agent[agentbricks] to deploy the durable target.") from exc
    from databricks.sdk.errors import NotFound
    from ._resources import resources_to_databricks_yml

    client = _AgentBricksApiClient(profile)
    _reject_external_tools(plan, client.workspace_client)
    _require_partner_ai(client.workspace_client)
    _require_space_region(client.workspace_client)
    inherited = client.workspace_client.apps.get_space(space)
    # #1070: a role-required space acts with the role, so user-identity tools and hops are refused.
    from ._apps_authorization import _obo_callers
    from ._doctor import Status, check_space_role

    role = check_space_role(space, inherited.assume_group_id, _obo_callers(plan))
    if role.status is Status.FAIL:
        raise click.ClickException(f"{role.name}: {role.detail}\n{role.fix}")
    # Some workspaces leave effective_user_api_scopes unset; the space's declared
    # scopes are then what it grants. When populated, effective is authoritative.
    granted = inherited.effective_user_api_scopes
    if granted is None:
        granted = inherited.user_api_scopes
    missing = set(plan.user_api_scopes) - set(granted if granted is not None else [])
    if missing:
        # The space admin owns the scope allowlist; apx only validates against it (#815).
        lines = [f"  - {scope}: needed by {', '.join(_scope_owners(plan, scope))}" for scope in sorted(missing)]
        raise click.ClickException(
            f"App Space {space!r} is missing required scopes; ask the space admin to grant them:\n" + "\n".join(lines))
    resources = [resource.as_dict() for resource in inherited.resources or []]
    # Existing spaces never configured the chat model's MODEL_SERVICE grant (#1267);
    # requiring it would break their deploys. Tool model services are new
    # declarations and must be configured in the space.
    from ._llm import model_service_name

    chat = model_service_name(plan.model or "")
    required_resources = [r for r in plan.service_resources if not (r.kind == "model_service" and r.identifier == chat)]
    for required in resources_to_databricks_yml(required_resources):
        if not any(all(entry.get(key) == value for key, value in required.items() if key != "name") for entry in resources):
            raise click.ClickException("App Space lacks a required service resource; configure it in the space before deployment.")
    try:
        existing = client.workspace_client.apps.get(app_name)
    except NotFound:
        existing = None
    if existing is not None and existing.space != space:
        raise click.ClickException("Refusing to move an existing app into a different App Space.")
    return SpacePreflight(client, inherited.assume_group_id)


def runtime_store_env(
    client: Any, *, app_name: str, space: str | None, service_principal_id: str | None = None,
    session_store: str | None = None, memory_store: str | None = None,
) -> dict[str, str]:
    """Bind only a Runtime Store whose app and principal ownership the SDK verifies.

    A declared ``session_store`` is created on 404 and granted to the app
    principal, as ``agentbricks deploy`` does for the native CLI path (#910).
    A declared ``memory_store`` already exists (provisioned before the app);
    it is granted WRITE here, once the app principal exists (#1309).

    ``space`` is the declared App Space, or ``None`` for a dedicated app. A space
    deploy reads the raw REST payload and confirms both membership and ``LIQUID``,
    because the installed SDK deserializes ``LIQUID`` as ``None``. A dedicated
    deploy does not enter that branch. Both still create or reuse the backend.
    """
    from databricks_agentbricks.clients.managed_runtime_store import get_or_create_backend
    from databricks_agentkit.runtime.store import (
        RUNTIME_STORE_LAKEBASE_BRANCH_ENV, RUNTIME_STORE_DATABASE_ENV,
        RUNTIME_STORE_USERNAME_ENV, RUNTIME_STORE_SCHEMA_ENV, DEFAULT_RUNTIME_STORE_SCHEMA,
    )

    from urllib.parse import quote

    principal = service_principal_id
    if space is not None:
        app = client.workspace_client.api_client.do("GET", f"/api/2.0/apps/{quote(app_name, safe='')}")
        if app.get("space") != space or app.get("compute_size") != "LIQUID":
            raise click.ClickException("App readback did not confirm the declared space and LIQUID compute.")
        principal = app.get("service_principal_client_id")
    backend = get_or_create_backend(client, app_name, principal)
    if session_store is not None:
        _ensure_session_store(client, session_store, principal)
    if memory_store is not None:
        _grant_memory_store(client.workspace_client, memory_store, principal)
    return {
        RUNTIME_STORE_LAKEBASE_BRANCH_ENV: backend.branch,
        RUNTIME_STORE_DATABASE_ENV: backend.database_id,
        RUNTIME_STORE_USERNAME_ENV: backend.username,
        RUNTIME_STORE_SCHEMA_ENV: DEFAULT_RUNTIME_STORE_SCHEMA,
    }


def _require_grant_principal(store_kind: str, name: str, principal: str | None) -> str:
    """Refuse to grant a store when the app has no service principal to grant to."""
    if not principal:
        raise click.ClickException(f"Cannot grant {store_kind} {name!r}: the app has no service principal.")
    return principal


def _ensure_session_store(client: Any, name: str, principal: str | None) -> None:
    """Create only on 404, never on permission errors; then grant the app principal WRITE."""
    from ._memory_managed import _is_not_found

    principal = _require_grant_principal("session store", name, principal)
    try:
        try:
            client.get_session_store(name)
        except Exception as exc:
            if not _is_not_found(exc):
                raise
            client.create_session_store(name, description="apx-agent managed sessions", retry_transient=True)
        client.grant_session_store_permission(
            name, principal, permission="WRITE", principal_type="SERVICE_PRINCIPAL"
        )
    except Exception as exc:
        raise click.ClickException(
            f"Could not ensure session store {name!r}: {exc}. "
            "A permission error is not retried as a create; grant access and rerun."
        ) from exc


def _grant_memory_store(workspace_client: Any, name: str, principal: str | None) -> None:
    """Grant the app principal WRITE on its bound memory store once the app exists (#1309).

    The store itself is provisioned before the app; this pass gets it and grants,
    so a re-deploy re-grants without recreating. A permission error raises, never
    retries as a create — ``provision_managed_memory`` already holds that contract.
    """
    from ._memory_managed import provision_managed_memory

    principal = _require_grant_principal("memory store", name, principal)
    try:
        provision_managed_memory(workspace_client, name, grant_service_principals=[principal])
    except Exception as exc:
        raise click.ClickException(
            f"Could not grant memory store {name!r} to the app service principal: {exc}. "
            "A permission error is not retried as a create; grant access and rerun."
        ) from exc
