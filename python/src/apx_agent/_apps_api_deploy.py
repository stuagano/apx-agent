"""Apps API durable deploy: seven get-or-create steps, no Agent Bricks CLI."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from ._apps_authorization import AppFamilyPermissions, AuthorizationPlan

if TYPE_CHECKING:
    from ._registry import RegistryTables
    from ._runtime_targets import TargetReport

GRANT_UPDATE_MASK = "user_api_scopes,resources"
APX_MODEL_ENV = "APX_MODEL"
TRACKING_ENV = "MLFLOW_TRACKING_URI"
EXPERIMENT_ENV = "MLFLOW_EXPERIMENT_ID"
MEMORY_ENV = "AGENT_MEMORY_STORE"
SESSION_ENV = "AGENT_SESSION_STORE"


def _require_durable_target_compatible(agent: Any, config: Any) -> TargetReport:
    """One Apps API target check for deploy and doctor preflight; a declared memory
    configuration passes with long_term_memory as the only unsatisfied item."""
    from ._runtime_targets import inspect_target

    report = inspect_target(agent, config=config, target="durable_agent_server")
    declared_memory = config.memory is not None
    if not declared_memory or any(name != "long_term_memory" for name in report.unsatisfied):
        report.require_compatible()
    return report


def deploy_apps_api(
    *,
    cwd: Path,
    agent: Any,
    config: Any,
    plan: AuthorizationPlan,
    family_permissions: AppFamilyPermissions,
    workspace: Any,
    profile: str | None,
    bundle_target: str,
    app_name: str,
    auto_experiment: bool,
    auto_build_wheel: bool,
    readyz_gate: bool,
    register_uc: bool,
    uc_name: str | None,
    module: str,
    no_run: bool,
    vars: tuple[str, ...],
    env_pairs: tuple[str, ...],
    secret_env_pairs: tuple[str, ...],
    app_name_override: str | None,
    description_override: str | None = None,
    json_output: bool,
    extra_version_tags: dict[str, str] | None,
    poll_timeout_seconds: int,
    readyz_attempts: int,
    pin: Any,
    log: Callable[[str], None],
    smoke_input: Path | None = None,
    registry_tables: "RegistryTables | None" = None,
    registry_grants: bool = True,
) -> str:
    """Run the Apps API path. Re-running is safe; nothing is deleted on failure."""
    if config.target != "durable_agent_server" or config.deploy is None or config.deploy.backend != "apps_api":
        raise click.ClickException("Apps API deploy requires target='durable_agent_server' and backend='apps_api'.")
    if config.deploy.entrypoint is None:
        raise click.ClickException("backend='apps_api' requires deploy.entrypoint.")
    if no_run:
        raise click.ClickException("Apps API deploy includes rollout; --no-run is unsupported.")
    if not profile:
        raise click.ClickException("Apps API deployment requires an explicit --profile.")
    if vars or secret_env_pairs:
        raise click.ClickException("Apps API projects do not use Bundle --var or --secret-env; declare deploy.env or use --env.")
    if app_name_override and app_name_override != app_name:
        raise click.ClickException("Apps API uses the declared app name; --app-name cannot rename it.")
    if family_permissions.can_use_groups or family_permissions.can_manage_groups:
        raise click.ClickException("Apps API deployment cannot reconcile app-family grants; configure access separately.")
    from .cli import _prepare_native_smoke_input

    native_smoke_input = _prepare_native_smoke_input(agent, smoke_input, readyz_gate=readyz_gate)
    resources = deployment_resources(config, plan)

    _require_durable_target_compatible(agent, config)
    from ._agent_toml import project_session_store

    try:  # serving takes AGENT_SESSION_STORE over agent.toml, so it carries the bound store (#1047)
        session_store = project_session_store(cwd, agent, config)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    space = config.deploy.space
    log(f"# Apps API deploy {app_name}" + (f" (space {space})" if space else " (dedicated)"))

    build_dir = _stage(cwd, config, agent, plan, log)
    _stage_lock(build_dir, auto_build_wheel, log, space=space)
    if space:
        from ._app_space import reject_package_bypasses

        # Before any workspace mutation. The upload excludes uv.lock; requirements.txt is what ships.
        _write_space_requirements(build_dir, log)
        reject_package_bypasses(build_dir, lock=False)
    _ensure_memory_store(workspace, config, log)
    app = _ensure_app(workspace, app_name=app_name, space=space,
                      description=description_override if description_override is not None else config.description or None,
                      log=log)
    _grant_prompt_schemas(workspace, cwd=cwd, app=app, log=log)
    _grant_genie_access(workspace, cwd=cwd, app=app, log=log)
    _apply_grants(workspace, app_name=app_name, space=space, profile=profile, plan=plan, family_permissions=family_permissions, log=log, resources=resources)
    env = _runtime_and_env(workspace, profile=profile, app_name=app_name, space=space, config=config,
                           session_store=session_store, bundle_target=bundle_target, auto_experiment=auto_experiment,
                           env_pairs=env_pairs, app=app, log=log)
    _write_app_yaml(build_dir, config.deploy.entrypoint, env, space=space is not None)
    _upload_and_rollout(build_dir, app_name=app_name, profile=profile, workspace=workspace, log=log)
    return _verify(
        cwd=cwd, app_name=app_name, profile=profile, module=module, bundle_target=bundle_target,
        readyz_gate=readyz_gate, readyz_attempts=readyz_attempts, poll_timeout_seconds=poll_timeout_seconds,
        register_uc=register_uc, uc_name=uc_name, session_store=session_store,
        experiment_id=env.get(EXPERIMENT_ENV),
        extra_version_tags=extra_version_tags, pin=pin, json_output=json_output, log=log,
        smoke_input=native_smoke_input, smoke_agent=agent, registry_tables=registry_tables,
        registry_grants=registry_grants,
    )


def preflight_apps_api(cwd: Path, config: Any, agent: Any) -> str:
    """Offline declaration and staged-source check for doctor rows 3 and 4."""
    deploy = config.deploy
    if deploy is None or deploy.backend != "apps_api" or deploy.entrypoint is None:
        raise click.ClickException("Apps API doctor preflight requires backend='apps_api' and deploy.entrypoint.")
    from ._agents import LlmAgent, SequentialAgent

    report = _require_durable_target_compatible(agent, config)
    manifest = cwd / ".build" / "agent.toml"
    # An LlmAgent, or a composite keeping session_keys, binds a session store.
    binds_store = isinstance(agent, LlmAgent) or (isinstance(agent, SequentialAgent) and bool(agent._session_keys))
    if manifest.is_file() and not binds_store and "[session_store]" in manifest.read_text():
        raise click.ClickException("Staged agent.toml declares a session_store a composite agent cannot bind.")
    staged = cwd / ".build" / "app.yaml"
    if staged.is_file():
        import yaml

        doc = yaml.safe_load(staged.read_text()) or {}
        if doc.get("command") != _entrypoint_command(deploy.entrypoint, space=deploy.space is not None):
            raise click.ClickException("Staged app.yaml command disagrees with deploy.entrypoint.")
    placement = f"space {deploy.space}" if deploy.space else "dedicated"
    session = "session preflight required" if report.session_store else "no managed session"
    return f"Apps API {placement} preflight passes for {config.name} ({session}; no workspace objects created)"


def _stage(cwd: Path, config: Any, agent: Any, plan: AuthorizationPlan, log: Callable[[str], None]) -> Path:
    from ._agent_toml import stage_agent_toml
    from ._agentbricks_deploy import refuse_root_manifest, stage_native_source

    refuse_root_manifest(cwd, "Apps API deployment")
    stage_native_source(cwd, include=tuple(config.deploy.include))
    source = cwd / ".build"
    if not source.is_dir() or not source.resolve().is_relative_to(cwd.resolve()):
        raise click.ClickException("The Apps API path requires a staged source directory inside the project.")
    try:
        stage_agent_toml(cwd, source, log)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    return source


def _ensure_memory_store(workspace: Any, config: Any, log: Callable[[str], None]) -> None:
    """Create or reuse the declared store before the app exists; runtime_store_env
    grants the app principal WRITE once _ensure_app has produced it (#1309)."""
    if config.memory is not None and config.memory.type == "managed":
        from ._memory_managed import provision_managed_memory

        try:
            log("  " + provision_managed_memory(workspace, config.memory.store_name).splitlines()[0])
        except Exception as exc:
            raise click.ClickException(
                f"Could not ensure memory store {config.memory.store_name!r}: {exc}. "
                "A permission error is not retried as a create; grant access and rerun."
            ) from exc


def _ensure_app(workspace: Any, *, app_name: str, space: str | None, description: str | None, log: Callable[[str], None]) -> Any:
    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.apps import App

    try:
        existing = workspace.apps.get(app_name)
    except NotFound:
        existing = None
    except Exception as exc:
        raise click.ClickException(f"Could not read app {app_name!r}: {exc}. Check workspace access and retry.") from exc
    if existing is not None:
        _refuse_move(existing, space)
        log(f"  reusing app {app_name}")
        _wait_compute_active(workspace, app_name, log)
        return workspace.apps.get(app_name)
    if space is not None:
        _require_space(workspace, space)
    created = App(name=app_name, description=description, space=space)
    try:
        app = workspace.apps.create(created).result()
    except Exception as exc:
        raise click.ClickException(
            f"Could not create app {app_name!r}" + (f" in space {space!r}" if space else "")
            + f": {exc}. Check Apps permissions and retry; nothing was deleted."
        ) from exc
    log(f"  created app {app_name}")
    _wait_compute_active(workspace, app_name, log)
    # Compute ACTIVE is when the service principal exists. Grants and the
    # Runtime Store both need that identity, not the create response.
    return workspace.apps.get(app_name)


def _grant_prompt_schemas(workspace: Any, *, cwd: Path, app: Any, log: Callable[[str], None]) -> None:
    """Grant the app principal on each bound prompt schema once the app exists (#1311).

    Same ordering rule as the session-store and memory-store grants: the binding
    is declared in the project, but the grant runs only after ``_ensure_app`` has
    produced the app's service principal. Covers the dedicated app and the App
    Space placement; the ``agentbricks`` path grants upstream and is untouched.
    """
    from ._prompt_pins import PromptPinError, bound_prompt_schemas, grant_prompt_schemas

    try:
        schemas = bound_prompt_schemas(cwd)
    except PromptPinError as exc:
        raise click.ClickException(str(exc)) from exc
    if not schemas:
        return
    principal = app.service_principal_client_id
    if not isinstance(principal, str) or not principal:
        raise click.ClickException("Cannot grant prompt schema access: the app has no service principal.")
    try:
        granted = grant_prompt_schemas(workspace, schemas, principal)
    except Exception as exc:
        raise click.ClickException(
            f"Could not grant the app service principal on the bound prompt schemas ({', '.join(schemas)}): {exc}. "
            "A permission error is not skipped; grant access and rerun."
        ) from exc
    for line in granted:
        log(f"  {line}")


def _grant_genie_access(workspace: Any, *, cwd: Path, app: Any, log: Callable[[str], None]) -> None:
    """Grant the app principal missing CAN_RUN on each auth="app" Genie space and CAN_USE on its warehouse (#1315).

    Same ordering rule as ``_grant_prompt_schemas`` and the memory-store grant:
    the binding is declared in agent.toml, but the grant runs only after
    ``_ensure_app`` has produced the app's service principal. Covers the
    dedicated app and the App Space placement; the ``agentbricks`` path grants
    upstream and is untouched. Re-deploys re-grant only what is missing and
    recreate nothing. Tables and volumes are never granted here — the missing
    table/volume ``GRANT`` statements are printed for the operator to apply.
    """
    from . import _genie_access

    bindings = _genie_access.app_genie_bindings(cwd)
    if not bindings:
        return
    principal = app.service_principal_client_id
    if not isinstance(principal, str) or not principal:
        raise click.ClickException("Cannot grant Genie space access: the app has no service principal.")
    for binding in bindings:
        try:
            granted = _genie_access.ensure_app_genie_access(workspace, binding.space_id, principal)
        except Exception as exc:
            raise click.ClickException(
                f"Could not grant the app service principal on Genie space {binding.space_id!r}: {exc}. "
                "A permission error is not skipped; grant access and rerun."
            ) from exc
        for line in granted:
            log(f"  {line}")
        read = _genie_access.table_grant_statements(workspace, binding.space_id, principal)
        if read.statements:
            log(f"  Genie space {binding.space_id}: the app principal still needs table/volume access; "
                "deploy never grants tables or volumes. Apply:")
            for statement in read.statements:
                log(f"    {statement}")
        elif read.problem is not None:
            log(f"  Genie space {binding.space_id}: table/volume grants unverified ({read.problem})")


def _app_space(existing: Any) -> str | None:
    current = existing.space
    return current if isinstance(current, str) and current else None


def _refuse_move(existing: Any, space: str | None) -> None:
    current = _app_space(existing)
    if current == space:
        return
    if space is None:
        raise click.ClickException("Refusing to turn a space app into a dedicated app.")
    if current is None:
        raise click.ClickException("Refusing to move an existing dedicated app into an App Space.")
    raise click.ClickException("Refusing to move an existing app into a different App Space.")


def _require_space(workspace: Any, space: str) -> None:
    from databricks.sdk.errors import NotFound

    try:
        workspace.apps.get_space(space)
    except NotFound as exc:
        raise click.ClickException(f"App Space {space!r} was not found. Create it before deploying; this path does not create spaces.") from exc
    except Exception as exc:
        raise click.ClickException(f"Could not read App Space {space!r}: {exc}.") from exc


def _compute_state(status: Any) -> str:
    """SDK states are ComputeState enums; tests and older payloads are strings."""
    raw_state = getattr(status, "state", None) if status is not None else None
    value = getattr(raw_state, "value", raw_state)
    return value.upper() if isinstance(value, str) else ""


def _poll_app(workspace: Any, app_name: str, deadline: float) -> Any:
    """apps.get uses a ~3s SDK retry budget. A slow poll must not end the wait."""
    while True:
        try:
            return workspace.apps.get(app_name)
        except Exception as exc:
            if time.time() >= deadline:
                raise click.ClickException(
                    f"Could not read app {app_name!r} while waiting for ACTIVE compute: {exc}. "
                    "Nothing was deleted; check workspace access and retry."
                ) from exc
            time.sleep(min(2.0, max(0.0, deadline - time.time())))


def _wait_compute_active(workspace: Any, app_name: str, log: Callable[[str], None], *, timeout_seconds: int = 300) -> None:
    deadline = time.time() + timeout_seconds
    delay = 1.0
    started = False
    while True:
        app = _poll_app(workspace, app_name, deadline)
        state = _compute_state(app.compute_status)
        if state == "ACTIVE":
            return
        if state == "ERROR":
            raise click.ClickException(f"App {app_name!r} compute entered ERROR. Nothing was deleted; inspect the app and retry.")
        if state == "STOPPED" and not started:
            # A scaled-to-zero space app stays STOPPED until start. One call;
            # later polls wait for ACTIVE rather than starting again.
            try:
                workspace.apps.start(app_name)
            except Exception as exc:
                raise click.ClickException(
                    f"Could not start app {app_name!r}: {exc}. Nothing was deleted; check Apps permissions and retry."
                ) from exc
            started = True
            log(f"  compute=STOPPED; started {app_name}")
        elif time.time() >= deadline:
            shown = state if state else "?"
            raise click.ClickException(f"Timed out waiting for app {app_name!r} compute to become ACTIVE (last state {shown}).")
        else:
            shown = state if state else "?"
            log(f"  compute={shown}; waiting")
        time.sleep(min(delay, max(0.0, deadline - time.time())))
        delay = min(delay * 1.5, 15.0)


def deployment_resources(config: Any, plan: AuthorizationPlan) -> list[dict[str, Any]]:
    """Render the complete declared attachment set without reading legacy grants.

    Reject overlaps before staging or workspace mutations. Deployment attachments
    do not enter the compiled authorization plan or grant user API scopes.
    """
    from ._resources import ResourceSpec, _bounded_name, resources_to_databricks_yml

    result = resources_to_databricks_yml(plan.service_resources)
    keys = {(spec.kind, spec.identifier) for spec in plan.service_resources}
    names = {entry["name"] for entry in result}
    for resource in config.deploy.resources:
        key = (resource.kind, resource.identifier)
        if resource.kind == "experiment":
            entry = {"name": _bounded_name(resource.identifier, resource.kind), "experiment": {
                "experiment_id": resource.identifier, "permission": resource.permission,
            }}
        else:
            entry = resources_to_databricks_yml([ResourceSpec(*key)])[0]
        if key in keys or entry["name"] in names:
            raise click.ClickException(f"deploy.resources collides with another attachment: {resource.kind} {resource.identifier}")
        keys.add(key)
        names.add(entry["name"])
        result.append(entry)
    return result


def _apply_grants(
    workspace: Any, *, app_name: str, space: str | None, profile: str | None,
    plan: AuthorizationPlan, family_permissions: AppFamilyPermissions, log: Callable[[str], None],
    resources: list[dict[str, Any]] | None = None,
) -> None:
    if space is not None:
        from ._app_space import validate_space_deployment

        # The existing check reads scopes and resources and refuses a space move.
        # It does not update the app. A synthetic bundle keeps that contract intact.
        validate_space_deployment(
            _space_check_doc(app_name, space), bundle_key=app_name, app_name=app_name, profile=profile,
            plan=plan, family_permissions=family_permissions,
        )
        log("# App Space: inherited authorization checked; no app grant update sent")
        return
    from databricks.sdk.service.apps import App, AppResource
    from ._resources import resources_to_databricks_yml

    class _DeclaredResource(AppResource):
        """Serializes the declared entry as-is. ``AppResource.from_dict`` maps an enum
        value the installed SDK does not know (``MODEL_SERVICE``) to None."""

        def __init__(self, entry: dict[str, Any]) -> None:
            super().__init__(name=entry["name"])
            self._entry = entry

        def as_dict(self) -> dict[str, Any]:
            return dict(self._entry)

    attachments = resources_to_databricks_yml(plan.service_resources) if resources is None else resources
    app_resources: list[AppResource] = [_DeclaredResource(entry) for entry in attachments]
    # The SDK requires name. The mask is what the API applies; name is not in it.
    # Empty lists are the declared sets. Omitting them could leave old grants in place.
    app = App(name=app_name, user_api_scopes=list(plan.user_api_scopes), resources=app_resources)
    try:
        workspace.apps.create_update(app_name, GRANT_UPDATE_MASK, app=app).result()
    except Exception as exc:
        raise click.ClickException(
            f"Could not update grants on dedicated app {app_name!r}: {exc}. "
            "The update mask is user_api_scopes,resources only; grant Apps update permission and retry."
        ) from exc
    log("  updated dedicated app grants")


def _space_check_doc(app_name: str, space: str) -> dict[str, Any]:
    return {"resources": {"apps": {app_name: {
        "name": app_name, "space": space, "source_code_path": ".build",
        "config": {"command": ["python", "-m", "app"], "env": [{"name": "APX_APPS_HOST", "value": "agentbricks"}]},
    }}}}


def _runtime_and_env(
    workspace: Any, *, profile: str | None, app_name: str, space: str | None, config: Any,
    session_store: str | None, bundle_target: str, auto_experiment: bool, env_pairs: tuple[str, ...],
    app: Any, log: Callable[[str], None],
) -> dict[str, str]:
    from databricks_agentkit._api_client import _AgentBricksApiClient
    from ._app_space import runtime_store_env

    client = _AgentBricksApiClient(profile) if profile else _AgentBricksApiClient(workspace_client=workspace)
    principal = app.service_principal_client_id
    memory_store = config.memory.store_name if config.memory is not None and config.memory.type == "managed" else None
    runtime = runtime_store_env(
        client, app_name=app_name, space=space,
        service_principal_id=principal if isinstance(principal, str) else None,
        session_store=session_store, memory_store=memory_store,
    )
    env = {
        APX_MODEL_ENV: config.model,
        TRACKING_ENV: "databricks",
        **runtime,
        **dict(config.deploy.env),
    }
    for raw in env_pairs:
        from .cli import _parse_env_flag

        pair = _parse_env_flag(raw)
        if pair.name in env:
            raise click.ClickException(f"--env conflicts with declared or generated {pair.name}; existing settings are preserved.")
        env[pair.name] = pair.value
    if memory_store is not None:
        env[MEMORY_ENV] = memory_store
        log(f"  memory store {memory_store} granted WRITE to the app principal")
    if session_store is not None:
        env[SESSION_ENV] = session_store
        log(f"  session store {session_store} ensured and granted to the app principal")
    experiment_id = _resolve_experiment(profile, app_name, bundle_target, auto_experiment, log)
    if experiment_id:
        env[EXPERIMENT_ENV] = experiment_id
        principal = app.service_principal_client_id
        if isinstance(principal, str) and principal:
            from .cli import _grant_experiment_to_sp, _grant_trace_uc_tables_to_sp

            if _grant_experiment_to_sp(experiment_id, principal, profile=profile):
                log("  granted app SP CAN_MANAGE on tracing experiment")
            if _grant_trace_uc_tables_to_sp(experiment_id, principal, profile=profile):
                log("  granted app SP UC permissions on trace tables")
    return env


def _resolve_experiment(profile: str | None, app_name: str, bundle_target: str, auto_experiment: bool, log: Callable[[str], None]) -> str | None:
    if not auto_experiment:
        return None
    from .cli import _ensure_experiment_id

    return _ensure_experiment_id(profile, app_name, bundle_target, None)


def _entrypoint_command(entrypoint: str, *, space: bool = False) -> list[str]:
    """Dedicated apps omit uv.lock, so `uv run` installs deps at start (#956).

    An App Space has no public egress. `uv run` resolves pypi.org and the DNS
    lookup fails, and a public-PyPI uv.lock makes the space build's
    `uv sync --locked` reject the injected workspace index. The space build
    pip-installs requirements.txt through that proxy, then starts with python.
    """
    if space:
        return ["python", "-m", entrypoint]
    return ["uv", "run", "python", "-m", entrypoint]


def _write_app_yaml(build_dir: Path, entrypoint: str, env: dict[str, str], *, space: bool = False) -> None:
    import yaml

    path = build_dir / "app.yaml"
    if path.exists() and not path.read_text().startswith("# Generated by APX"):
        raise click.ClickException("Refusing to overwrite authored app.yaml in the staged source.")
    document = {
        "command": _entrypoint_command(entrypoint, space=space),
        "env": [{"name": name, "value": value} for name, value in env.items()],
    }
    path.write_text("# Generated by APX from agent declarations; do not edit.\n" + yaml.safe_dump(document, sort_keys=False))


def _write_space_requirements(build_dir: Path, log: Callable[[str], None]) -> None:
    """Export a hash-free requirements.txt so the space build uses the workspace package proxy."""
    import subprocess

    if not (build_dir / "uv.lock").is_file():
        raise click.ClickException("App Space deploy needs the staged uv.lock to export requirements.txt.")
    try:
        result = subprocess.run(
            ["uv", "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project", "-o", "requirements.txt"],
            cwd=build_dir, capture_output=True, text=True, check=False,
        )
    except OSError as exc:
        raise click.ClickException(f"Could not export requirements.txt for the App Space build: {exc}") from exc
    requirements = build_dir / "requirements.txt"
    if result.returncode != 0 or not requirements.is_file() or requirements.stat().st_size == 0:
        detail = (result.stderr or result.stdout or "uv export produced no requirements.txt").strip()
        raise click.ClickException(f"Could not export requirements.txt for the App Space build: {detail}")
    log("  exported requirements.txt for the App Space package proxy")


def _stage_lock(build_dir: Path, auto_build_wheel: bool, log: Callable[[str], None], *, space: str | None) -> None:
    from .cli import _build_git_apx_wheel, _ensure_apx_wheel, _stage_build_manifest

    wheel = _ensure_apx_wheel(build_dir.parent) if auto_build_wheel else None
    if wheel is None and auto_build_wheel and space is not None:
        wheel = _build_git_apx_wheel(build_dir.parent)  # App Space ships the wheel, not a git URL (#1069)
    _stage_build_manifest(build_dir, wheel)
    if not (build_dir / "pyproject.toml").exists():
        raise click.ClickException("deploy aborted: .build/pyproject.toml is missing after staging.")
    log("  staged dependency manifest")


def upload_destination(workspace: Any, app_name: str) -> str:
    """The one workspace folder an Apps API deploy uploads to for *app_name*.

    Shared with ``destroy`` so teardown derives the path exactly as the deploy
    does (#1360); the deploy records it nowhere else.
    """
    me = workspace.current_user.me()
    user = me.user_name
    if not isinstance(user, str) or not user or "/" in user:
        raise click.ClickException("Could not resolve the current workspace user for the Apps API source path.")
    return f"/Workspace/Users/{user}/apx_deployments/{app_name}"


def remove_upload_folder(workspace: Any, app_name: str) -> str | None:
    """Delete the app's upload folder recursively; ``None`` when already absent.

    Only the single ``/Workspace/Users/<user>/apx_deployments/<app_name>``
    folder is removed — never the parent ``apx_deployments`` directory or a
    sibling (#1360). The resolved path is validated to exactly that shape
    before anything is deleted.
    """
    destination = upload_destination(workspace, app_name)
    segments = destination.split("/")  # leading "" for the root
    if (
        len(segments) != 6
        or segments[1:3] != ["Workspace", "Users"]
        or segments[4] != "apx_deployments"
        or segments[5] != app_name
        or not app_name
        or ".." in segments
    ):
        raise click.ClickException(f"Refusing to delete unexpected upload path {destination!r}.")
    from databricks.sdk.errors import NotFound

    try:
        workspace.workspace.get_status(destination)
    except NotFound:
        return None
    workspace.workspace.delete(destination, recursive=True)
    return destination


def _upload_and_rollout(build_dir: Path, *, app_name: str, profile: str, workspace: Any, log: Callable[[str], None]) -> None:
    from databricks.sdk.service.workspace import ObjectType

    from .cli import _run_databricks_cmd

    destination = upload_destination(workspace, app_name)
    # The backend owns this stage; repository ignore rules commonly exclude .build.
    sync = _run_databricks_cmd(["sync", str(build_dir), destination, "--include", "**",
                                "--exclude", "uv.lock", "--exclude", ".databricks/**"], profile)
    if sync.returncode != 0:
        raise click.ClickException(f"`databricks sync` failed (exit {sync.returncode}); App rollout was not attempted.")
    for filename in ("app.yaml", "agent.toml", "pyproject.toml"):
        try:
            uploaded = workspace.workspace.get_status(f"{destination}/{filename}")
            if uploaded.object_type != ObjectType.FILE:
                raise ValueError("Expected a workspace file")
        except Exception:
            raise click.ClickException(
                f"Uploaded source verification failed for {filename}; App rollout was not attempted. Inspect {destination} and retry."
            ) from None
    deploy = _run_databricks_cmd(["apps", "deploy", app_name, "--source-code-path", destination], profile)
    if deploy.returncode != 0:
        raise click.ClickException(f"`databricks apps deploy` failed (exit {deploy.returncode}); the app may be unavailable. Inspect its deployment status before retrying.")
    log(f"  uploaded {destination} and rolled out {app_name}")


def _verify(
    *, cwd: Path, app_name: str, profile: str | None, module: str, bundle_target: str,
    readyz_gate: bool, readyz_attempts: int, poll_timeout_seconds: int, register_uc: bool,
    uc_name: str | None, session_store: str | None, experiment_id: str | None,
    extra_version_tags: dict[str, str] | None, pin: Any, json_output: bool, log: Callable[[str], None],
    smoke_input: dict[str, Any] | None = None, smoke_agent: Any = None,
    registry_tables: "RegistryTables | None" = None,
    registry_grants: bool = True,
) -> str:
    import json

    from .cli import (
        _check_native_execution, _check_readyz, _deploy_registry_step, _fetch_app_log_tail, _maybe_write_deploy_state,
        _poll_app_ready, _read_apx_agent_config, _register_apps_manifest_step, _resolve_apps_uc_name,
    )

    payload = _poll_app_ready(app_name, profile, timeout_seconds=poll_timeout_seconds, log=log)
    raw_url = payload.get("url")
    if not isinstance(raw_url, str) or not raw_url:
        raise click.ClickException(f"App {app_name!r} is RUNNING but has no URL; verification stopped and nothing was deleted.")
    app_url = raw_url
    checks: dict[str, Any] | None = None
    if readyz_gate:
        log(f"# readyz gate: GET {app_url}/readyz")
        ok, checks = _check_readyz(app_url, profile=profile, attempts=readyz_attempts)
        ok = ok and isinstance(checks, dict) and checks.get("durable") is True
        if ok:
            log(f"# execution smoke: POST {app_url}/api/invocations")
            smoke = _check_native_execution(app_url, profile=profile, session_store=session_store,
                                            smoke_input=smoke_input, smoke_agent=smoke_agent)
            ok = smoke.completed
            if not ok and isinstance(checks, dict):
                checks = {**checks, "agent_execution": smoke.detail}
        if not ok:
            if register_uc:
                _register_apps_manifest_step(
                    module=module, config=_read_apx_agent_config(), app_name=app_name, bundle_target=bundle_target,
                    uc_name_override=uc_name, extra_version_tags={**(extra_version_tags or {}), "apx.apps.readyz": "failed"},
                    experiment_id=experiment_id, profile=profile, load_cwd=cwd / ".build", required=False, log=log,
                )
            raise click.ClickException(
                f"readyz gate failed — the app is STILL LIVE:\n  app: {app_name}\n  url: {app_url}\n{checks}\n"
                f"{_fetch_app_log_tail(app_name, profile=profile)}\nNothing was deleted."
            )
        log(f"  readyz: ready ({checks})")
    registered_version = None
    if register_uc:
        registered_version = _register_apps_manifest_step(
            module=module, config=_read_apx_agent_config(), app_name=app_name, bundle_target=bundle_target,
            uc_name_override=uc_name, extra_version_tags=extra_version_tags, experiment_id=experiment_id,
            profile=profile, load_cwd=cwd / ".build", required=True, log=log,
        )
    if registry_tables is not None:
        _deploy_registry_step(profile=profile, app_name=app_name, app_url=app_url,
                              tables=registry_tables, module=module, log=log, grants=registry_grants)
    recorded = _maybe_write_deploy_state(
        profile=profile, app_name=app_name, bundle_target=bundle_target, app_url=app_url,
        experiment_id=experiment_id, pin=pin, wheel_path=None, log=log,
    )
    if json_output:
        click.echo(json.dumps({
            "ok": True, "app_name": app_name, "app_url": app_url, "bundle_target": bundle_target,
            "uc_name": _resolve_apps_uc_name(_read_apx_agent_config(), app_name, override=uc_name),
            "version": registered_version, "readyz": checks, "deploy_state_recorded": recorded,
            "deployment_backend": "apps_api",
            "registry_recorded": registry_tables is not None,
            "registry_table": registry_tables.agents if registry_tables is not None else None,
        }, default=str))
    else:
        log(f"# app ready: {app_name}")
        click.echo(app_url)
    return app_url
