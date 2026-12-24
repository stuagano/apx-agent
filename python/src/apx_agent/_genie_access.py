"""Prove and grant the access a Genie space needs for its runtime identity (#1315).

One helper shared by online doctor (``_doctor.check_declared_tools``), deploy
preflight (``_doctor.check_agent_prerequisites``), Apps API deploy
(``_apps_api_deploy._grant_genie_access``), the doctor TTY apply prompt, and
``apx-agent resources genie-grants``.

The live space definition is the source of truth for what a space reads:
``warehouse_id``, the tables and metric views under
``serialized_space.data_sources``, and the attached UC volumes under
``data_sources.volumes`` (``/Volumes/<catalog>/<schema>/<volume>`` paths,
converted to the ``catalog.schema.volume`` names ``ResourceSpec("uc_volume",
...)`` uses). Deploy grants only the two permissions that are safe to grant
automatically — ``CAN RUN`` on the space and ``CAN USE`` on its warehouse, for
``auth = "app"`` bindings — and never grants tables or volumes. Missing table
and volume privileges are printed as exact ``GRANT`` statements and run only
by an explicit apply path (the doctor TTY prompt or ``resources genie-grants
--apply``), as the invoking user.

``CAN RUN`` on a space is read and granted through the workspace object
Permissions API with object type ``"genie"`` (``ws.permissions.get`` /
``ws.permissions.update``) — the API the Genie Share dialog writes. The Genie
management API (``ws.genie``) has no permission methods of its own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from ._env import resolve_env_var

if TYPE_CHECKING:
    from ._doctor import Check
    from ._resources import ResourceSpec

# Genie space permission levels that include CAN RUN.
_SPACE_RUN_LEVELS = frozenset({"CAN_RUN", "CAN_EDIT", "CAN_MANAGE"})


@dataclass(frozen=True)
class SpaceBinding:
    """One statically known Genie space and the identity that runs it at runtime."""

    space_id: str
    identity: str  # "app" (the app service principal) | "user" (each calling user)
    origin: str  # where the binding was declared, for check details


@dataclass(frozen=True)
class VolumeBinding:
    """A UC volume declared on a tool (not necessarily attached to the space)."""

    name: str  # catalog.schema.volume
    identity: str
    origin: str


@dataclass(frozen=True)
class GenieInventory:
    """Every Genie binding found across agent.toml and the authorization plan."""

    spaces: tuple[SpaceBinding, ...]
    tool_volumes: tuple[VolumeBinding, ...]
    genie_one: tuple[str, ...]  # genie_one origins: workspace-wide, no space to check
    unresolved: tuple[str, ...]  # space references that are not statically resolvable


@dataclass(frozen=True)
class GenieGrantPlan:
    """The printed table/volume GRANT statements and the warehouse to run them on."""

    statements: tuple[str, ...]
    warehouse_id: str | None


@dataclass(frozen=True)
class GrantOutcome:
    """The result of running one GRANT statement."""

    statement: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class PrincipalResolution:
    """The resolved runtime identity, or why it cannot be checked."""

    principal: str | None
    problem: str | None  # SKIP reason when principal is None


@dataclass(frozen=True)
class UcAccess:
    """Missing and unverifiable UC privileges, plus the GRANTs that would fix the missing ones."""

    missing: tuple[str, ...]
    unverifiable: tuple[str, ...]
    statements: tuple[str, ...]


@dataclass(frozen=True)
class TableGrantRead:
    """The table/volume GRANTs a principal still needs on one space's data."""

    statements: tuple[str, ...]
    problem: str | None  # set when the space or its grants could not be read


@dataclass
class SpaceReport:
    """What one space check found for one principal."""

    binding: SpaceBinding
    principal: str
    space_missing: bool = False
    unreadable: str | None = None
    definition_unverified: bool = False
    warehouse_id: str | None = None
    missing: list[str] = field(default_factory=list)
    unverifiable: list[str] = field(default_factory=list)
    statements: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _SpaceData:
    tables: list[str]
    metric_views: list[str]
    volumes: list[str]


@dataclass(frozen=True)
class _SpaceRead:
    warehouse_id: str | None
    data: _SpaceData | None  # None when serialized_space is missing or unparseable


@dataclass(frozen=True)
class _BindingRow:
    """One doctor row plus the space report it came from (None when the row skips early)."""

    row: Check
    report: SpaceReport | None


@dataclass(frozen=True)
class _VolumeRow:
    """One doctor row plus the GRANT statements it printed."""

    row: Check
    statements: list[str]


@dataclass(frozen=True)
class ProjectPlan:
    """Agent, authorization plan and config compiled the way doctor's declared-tools check builds them."""

    agent: Any
    plan: Any
    cfg: Any


_LAST_GRANT_PLAN: GenieGrantPlan | None = None


def last_grant_plan() -> GenieGrantPlan | None:
    """The grant plan the most recent :func:`check_genie_access` collected.

    Doctor's TTY apply prompt reads this after ``run_checks``; it holds the
    same statements the FAIL rows printed, so the prompt never offers grants
    that were not printed. ``None`` (or empty statements) means no prompt.
    """
    return _LAST_GRANT_PLAN


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------


def _toml_tools(project_root: Path) -> list[Any]:
    """``[[tools]]`` specs from agent.toml; ``[]`` when unreadable (check_agent_toml reports why)."""
    from ._agent_toml import load_agent_toml  # noqa: PLC0415

    try:
        project = load_agent_toml(project_root)
    except Exception:  # noqa: BLE001 — no agentbricks extra or a malformed file; check_agent_toml owns that row
        return []
    if project is None:
        return []
    return list(project.tools)


def collect_genie_inventory(
    project_root: Path | None,
    *,
    user_specs: Iterable["ResourceSpec"] = (),
    service_specs: Iterable["ResourceSpec"] = (),
    agent: Any = None,
) -> GenieInventory:
    """Every Genie binding: agent.toml ``genie_agent``/``genie_one`` tools and plan resources.

    Plan ``genie_space`` specs come from the Python factories (``genie_tool``,
    ``genie_query_tool``, ``genie_agent_tool``), ``DataAgent(genie_space=...)``
    and YAML ``type: genie`` entries; the factories inject
    ``UserClientDependency`` and always run as the calling user. agent.toml is
    read as well so a binding that is declared but not yet referenced is not
    missed. A space ID that is not statically resolvable (for example an unset
    ``$VAR``) is reported, not checked.
    """
    spaces: dict[tuple[str, str], SpaceBinding] = {}
    volumes: dict[tuple[str, str], VolumeBinding] = {}
    genie_one: list[str] = []
    unresolved: list[str] = []

    def add_space(raw_id: str, identity: str, origin: str) -> None:
        space_id = resolve_env_var(raw_id)
        if not space_id:
            unresolved.append(f"{origin}: space ID {raw_id!r} is not statically resolvable")
            return
        spaces.setdefault((space_id, identity), SpaceBinding(space_id, identity, origin))

    for specs, identity in ((user_specs, "user"), (service_specs, "app")):
        for spec in specs:
            if spec.kind == "genie_space":
                add_space(spec.identifier, identity, "Python tool resources")
            elif spec.kind == "uc_volume":
                volumes.setdefault(
                    (spec.identifier, identity),
                    VolumeBinding(spec.identifier, identity, "Python tool resources"),
                )

    if project_root is not None:
        for tool in _toml_tools(project_root):
            kind = getattr(tool.source, "kind", None)
            if kind == "genie_agent":
                space_id = getattr(tool.source, "space_id", None)
                # A missing auth means app identity; it is never upgraded to user.
                identity = tool.auth if tool.auth in ("app", "user") else "app"
                if isinstance(space_id, str) and space_id:
                    add_space(space_id, identity, f"agent.toml tool {tool.id!r}")
                else:
                    unresolved.append(f"agent.toml tool {tool.id!r}: no static space_id")
            elif kind == "genie_one":
                origin = f"agent.toml tool {tool.id!r}"
                if origin not in genie_one:
                    genie_one.append(origin)

    if agent is not None:
        from ._resources import _iter_tool_fns, get_resources, get_user_api_scopes  # noqa: PLC0415

        for fn in _iter_tool_fns(agent):
            # genie_one_tool() declares the genie user scope and no resource: it
            # is workspace-wide, with no single space, warehouse, or table list.
            if "genie" in get_user_api_scopes(fn) and not get_resources(fn):
                name = getattr(fn, "__name__", "genie_one_tool")
                origin = f"Python tool {name}"
                if origin not in genie_one:
                    genie_one.append(origin)

    return GenieInventory(
        tuple(spaces.values()), tuple(volumes.values()), tuple(genie_one), tuple(unresolved)
    )


def app_genie_bindings(project_root: Path) -> list[SpaceBinding]:
    """``auth = "app"`` ``genie_agent`` bindings in agent.toml — what Apps API deploy grants."""
    bindings: dict[str, SpaceBinding] = {}
    for tool in _toml_tools(project_root):
        if getattr(tool.source, "kind", None) != "genie_agent":
            continue
        if tool.auth not in (None, "app"):
            continue
        space_id = getattr(tool.source, "space_id", None)
        if isinstance(space_id, str) and space_id and space_id not in bindings:
            bindings[space_id] = SpaceBinding(space_id, "app", f"agent.toml tool {tool.id!r}")
    return list(bindings.values())


# ---------------------------------------------------------------------------
# Live space resolution
# ---------------------------------------------------------------------------


def _volume_name(path: Any) -> str | None:
    """``/Volumes/<catalog>/<schema>/<volume>`` → ``catalog.schema.volume``."""
    if not isinstance(path, str):
        return None
    parts = [part for part in path.split("/") if part]
    if len(parts) == 4 and parts[0] == "Volumes":
        return ".".join(parts[1:])
    return None


def _resolve_space(ws: Any, space_id: str) -> _SpaceRead:
    """Read the live space: its warehouse, tables, metric views and attached volumes.

    Reuses ``_genie_space_as_code._live_space_dict`` for the serialized_space
    shape. ``data`` is None when the space returned no usable serialized_space —
    the caller WARNs and does not guess tables or volumes.
    """
    from ._genie_space_as_code import _live_space_dict  # noqa: PLC0415

    space = ws.genie.get_space(space_id, include_serialized_space=True)
    warehouse = getattr(space, "warehouse_id", None)
    warehouse_id = warehouse if isinstance(warehouse, str) and warehouse else None
    try:
        serialized = _live_space_dict(space)
    except Exception:  # noqa: BLE001 — absent or unparseable; tables/volumes stay unverified
        return _SpaceRead(warehouse_id, None)
    sources = serialized.get("data_sources")
    if not isinstance(sources, dict):
        return _SpaceRead(warehouse_id, _SpaceData([], [], []))

    def identifiers(key: str) -> list[str]:
        items = sources.get(key)
        if not isinstance(items, list):
            return []
        return [
            item["identifier"]
            for item in items
            if isinstance(item, dict) and isinstance(item.get("identifier"), str)
        ]

    volume_items = sources.get("volumes")
    volumes = [
        name
        for name in (
            _volume_name(item.get("path"))
            for item in (volume_items if isinstance(volume_items, list) else [])
            if isinstance(item, dict)
        )
        if name is not None
    ]
    return _SpaceRead(
        warehouse_id,
        _SpaceData(identifiers("tables"), identifiers("metric_views"), volumes),
    )


# ---------------------------------------------------------------------------
# Privilege reads
# ---------------------------------------------------------------------------


def _space_can_run(ws: Any, space_id: str, principal: str) -> bool:
    """True when the space ACL gives ``principal`` (or the ``users`` group) CAN RUN or more.

    Read through the workspace object Permissions API with object type
    ``"genie"`` — the same ACL the Genie Share dialog writes. Mirrors
    ``_doctor._can_use_warehouse``.
    """
    acl = ws.permissions.get("genie", space_id).access_control_list or []
    for entry in acl:
        if (
            principal not in (entry.user_name, entry.group_name, entry.service_principal_name)
            and entry.group_name != "users"
        ):
            continue
        for permission in entry.all_permissions or []:
            level = permission.permission_level
            if level is not None and level.value in _SPACE_RUN_LEVELS:
                return True
    return False


def _quoted(name: str) -> str:
    return ".".join(f"`{part}`" for part in name.split("."))


def _check_uc_access(
    ws: Any,
    principal: str,
    *,
    tables: Iterable[str] = (),
    volumes: Iterable[str] = (),
    metric_views: Iterable[str] = (),
) -> UcAccess:
    """Effective UC privileges for the space's data: USE CATALOG / USE SCHEMA / SELECT / READ VOLUME.

    Uses ``held_privileges`` (``grants.get_effective``), so catalog- or
    schema-level grants count for the tables under them, as ``_read_grants``
    documents. An unreadable grant list makes that object unverifiable (WARN),
    never missing (FAIL). Metric views get the same catalog, schema and SELECT
    statements as tables; they are never auto-granted either.
    """
    from ._registry import held_privileges  # noqa: PLC0415

    missing: list[str] = []
    unverifiable: list[str] = []
    grants: dict[tuple[str, str, str], None] = {}

    def require(securable: str, name: str, privilege: str, label: str) -> None:
        try:
            held = held_privileges(ws, securable, name, principal)
        except Exception:  # noqa: BLE001 — the checking identity may not read grants; WARN, don't fail
            unverifiable.append(label)
            return
        if privilege in held or "ALL_PRIVILEGES" in held:
            return
        missing.append(f"{privilege.replace('_', ' ')} on {label}")
        grants[(privilege, securable, name)] = None

    scopes: dict[tuple[str, str], None] = {}
    reads: list[tuple[str, str, str, str]] = []  # (securable, name, privilege, label)
    for table in (*tables, *metric_views):
        parts = table.split(".")
        if len(parts) != 3:
            unverifiable.append(f"table {table} (not a three-level name)")
            continue
        scopes[(parts[0], f"{parts[0]}.{parts[1]}")] = None
        reads.append(("TABLE", table, "SELECT", f"table {table}"))
    for volume in volumes:
        parts = volume.split(".")
        if len(parts) != 3:
            unverifiable.append(f"volume {volume} (not a three-level name)")
            continue
        scopes[(parts[0], f"{parts[0]}.{parts[1]}")] = None
        reads.append(("VOLUME", volume, "READ_VOLUME", f"volume {volume}"))

    for catalog, schema in scopes:
        require("CATALOG", catalog, "USE_CATALOG", f"catalog {catalog}")
        require("SCHEMA", schema, "USE_SCHEMA", f"schema {schema}")
    for securable, name, privilege, label in reads:
        require(securable, name, privilege, label)

    order = {"USE_CATALOG": 0, "USE_SCHEMA": 1, "SELECT": 2, "READ_VOLUME": 3}
    statements = tuple(
        f"GRANT {privilege.replace('_', ' ')} ON {securable} {_quoted(name)} TO `{principal}`"
        for privilege, securable, name in sorted(grants, key=lambda grant: (order[grant[0]], grant[2]))
    )
    return UcAccess(tuple(missing), tuple(unverifiable), statements)


# ---------------------------------------------------------------------------
# Per-space inspection
# ---------------------------------------------------------------------------


def inspect_space(ws: Any, binding: SpaceBinding, principal: str) -> SpaceReport:
    """Check every privilege ``principal`` needs on one space. Never raises."""
    from databricks.sdk.errors import NotFound  # noqa: PLC0415

    from ._doctor import _can_use_warehouse  # noqa: PLC0415

    report = SpaceReport(binding, principal)
    try:
        read = _resolve_space(ws, binding.space_id)
    except Exception as exc:  # noqa: BLE001 — classified below; doctor reports, never raises
        code = getattr(exc, "error_code", None)
        if isinstance(exc, NotFound) or code in {"NOT_FOUND", "RESOURCE_DOES_NOT_EXIST"}:
            report.space_missing = True
        else:
            report.unreadable = f"{type(exc).__name__}: {str(exc)[:120]}"
        return report
    report.warehouse_id = read.warehouse_id
    try:
        if not _space_can_run(ws, binding.space_id, principal):
            report.missing.append("CAN RUN on the space")
    except Exception:  # noqa: BLE001 — an unreadable ACL is unverified, not absent
        report.unverifiable.append("space permissions")
    if read.warehouse_id is None:
        report.unverifiable.append("warehouse (the space declares no warehouse_id)")
    else:
        try:
            if not _can_use_warehouse(ws, read.warehouse_id, principal):
                report.missing.append(f"CAN USE on warehouse {read.warehouse_id}")
        except Exception:  # noqa: BLE001 — as above
            report.unverifiable.append(f"warehouse {read.warehouse_id} permissions")
    if read.data is None:
        report.definition_unverified = True
        return report
    access = _check_uc_access(
        ws,
        principal,
        tables=read.data.tables,
        volumes=read.data.volumes,
        metric_views=read.data.metric_views,
    )
    report.missing.extend(access.missing)
    report.unverifiable.extend(access.unverifiable)
    report.statements.extend(access.statements)
    return report


def _app_principal(ws: Any, app_name: str | None) -> PrincipalResolution:
    """The app service principal, resolved the way ``check_prompt_grants`` resolves it."""
    from databricks.sdk.errors import NotFound  # noqa: PLC0415

    if not app_name:
        return PrincipalResolution(None, "no agent configuration names the app; the app principal is not checked")
    try:
        sp_id = ws.apps.get(app_name).service_principal_client_id
    except NotFound:
        return PrincipalResolution(None, f"{app_name!r} is not deployed yet (deploy the app first)")
    except Exception as exc:  # noqa: BLE001 — the checking identity may not read the app
        return PrincipalResolution(None, f"could not read app {app_name!r} ({str(exc)[:120]})")
    if not isinstance(sp_id, str) or not sp_id:
        return PrincipalResolution(None, f"{app_name!r} has no service principal yet (deploy the app first)")
    return PrincipalResolution(sp_id, None)


def _user_principal(ws: Any) -> PrincipalResolution:
    """The identity running doctor — the runtime identity of every user-auth Genie tool."""
    try:
        name = getattr(ws.current_user.me(), "user_name", None)
    except Exception as exc:  # noqa: BLE001 — unverified, not absent
        return PrincipalResolution(None, f"could not resolve the calling user ({str(exc)[:120]})")
    if not isinstance(name, str) or not name:
        return PrincipalResolution(None, "the calling user could not be resolved")
    return PrincipalResolution(name, None)


def _binding_row(ws: Any, binding: SpaceBinding, resolution: PrincipalResolution) -> _BindingRow:
    """One doctor row for one (space, identity) binding."""
    from ._doctor import Check, Status  # noqa: PLC0415

    label = f"Genie access ({binding.space_id[:20]})"
    if resolution.problem is not None or resolution.principal is None:
        return _BindingRow(Check(label, Status.SKIP, resolution.problem or "the runtime identity is unresolved"), None)
    principal = resolution.principal
    who = f"app SP {principal}" if binding.identity == "app" else principal
    report = inspect_space(ws, binding, principal)
    if report.space_missing:
        return _BindingRow(Check(
            label, Status.FAIL,
            f"space {binding.space_id} does not exist ({binding.origin})",
            "Confirm the space ID, or create the space first.",
        ), report)
    if report.unreadable is not None:
        return _BindingRow(Check(
            label, Status.WARN,
            f"could not read space {binding.space_id} ({report.unreadable}); access is unverified",
            "Doctor reads the space as the identity running it; confirm it can read the space.",
        ), report)
    if report.missing:
        fixes: list[str] = []
        platform = [item for item in report.missing if item.startswith("CAN ")]
        if platform and binding.identity == "app":
            fixes.append(
                'Redeploy to grant these (every Apps API deploy grants CAN RUN and CAN USE for auth = "app" bindings).'
            )
        elif platform:
            fixes.append("Ask the space and warehouse owners to grant these to every caller.")
        if report.statements:
            fixes.append(
                "Tables and volumes are never granted by deploy. Apply as a principal with MANAGE:\n    "
                + "\n    ".join(report.statements)
            )
        detail = f"{who} is missing: {'; '.join(report.missing)}"
        if report.unverifiable:
            detail += f"; unverified: {', '.join(report.unverifiable)}"
        return _BindingRow(Check(label, Status.FAIL, detail, "\n".join(fixes) or None), report)
    unverified = list(report.unverifiable)
    if report.definition_unverified:
        unverified.append("tables and volumes (the space returned no serialized_space)")
    if unverified:
        return _BindingRow(Check(
            label, Status.WARN,
            f"could not list grants for {', '.join(unverified)} — access for {who} is unverified",
            "Doctor reads grants as the identity running it; run it as an owner or a principal with "
            "MANAGE on these objects, or check with SHOW GRANTS.",
        ), report)
    if binding.identity == "user":
        return _BindingRow(Check(
            label, Status.WARN,
            f"verified for {principal} (the identity running doctor); every end user who calls the "
            "agent needs the same access",
            "Grant each caller CAN RUN on the space, CAN USE on its warehouse, and SELECT / READ VOLUME "
            "on the data the space reads.",
        ), report)
    return _BindingRow(Check(
        label, Status.OK,
        f"{who} has CAN RUN on the space, CAN USE on warehouse {report.warehouse_id}, and read access "
        "to the space's tables and volumes",
    ), report)


def _volume_row(ws: Any, binding: VolumeBinding, resolution: PrincipalResolution) -> _VolumeRow:
    """One doctor row for a tool-declared volume."""
    from ._doctor import Check, Status  # noqa: PLC0415

    label = f"Genie volume access ({binding.name})"
    if resolution.problem is not None or resolution.principal is None:
        return _VolumeRow(Check(label, Status.SKIP, resolution.problem or "the runtime identity is unresolved"), [])
    principal = resolution.principal
    who = f"app SP {principal}" if binding.identity == "app" else principal
    access = _check_uc_access(ws, principal, volumes=[binding.name])
    if access.missing:
        detail = f"{who} is missing: {'; '.join(access.missing)}"
        if access.unverifiable:
            detail += f"; unverified: {', '.join(access.unverifiable)}"
        return _VolumeRow(Check(
            label, Status.FAIL, detail,
            "Volumes are never granted by deploy. Apply as a principal with MANAGE:\n    "
            + "\n    ".join(access.statements),
        ), list(access.statements))
    if access.unverifiable:
        return _VolumeRow(Check(
            label, Status.WARN,
            f"could not list grants for {', '.join(access.unverifiable)} — access for {who} is unverified",
            "Doctor reads grants as the identity running it; run it as an owner or a principal with "
            "MANAGE on the volume, or check with SHOW GRANTS.",
        ), [])
    if binding.identity == "user":
        return _VolumeRow(Check(
            label, Status.WARN,
            f"verified for {principal} (the identity running doctor); every end user who calls the "
            "agent needs the same access",
            "Grant each caller READ VOLUME on the volume.",
        ), [])
    return _VolumeRow(Check(label, Status.OK, f"{who} has READ VOLUME on {binding.name}"), [])


# ---------------------------------------------------------------------------
# The check (doctor + deploy preflight + resources genie-grants)
# ---------------------------------------------------------------------------


def check_genie_access(
    project_root: Path | None,
    *,
    online: bool,
    auth_ok: bool,
    ws: Any = None,
    user_specs: Iterable["ResourceSpec"] = (),
    service_specs: Iterable["ResourceSpec"] = (),
    app_name: str | None = None,
    agent: Any = None,
) -> list["Check"]:
    """Prove the runtime identity's access for every statically declared Genie space.

    FAIL when a required privilege is missing, WARN when grants cannot be
    listed (the checking identity lacks permission, or the API errors), SKIP
    offline or without auth. ``auth = "app"`` bindings check the app service
    principal (resolved like ``check_prompt_grants``; a missing app or
    principal SKIPs with "deploy the app first"). ``auth = "user"`` bindings
    and the Python factories check the identity running doctor and WARN that
    every end user needs the same access. Genie One is inventoried and
    skipped: it is workspace-wide, with no single space, warehouse, or table
    set to check.

    Also records the collected table/volume GRANT statements for
    :func:`last_grant_plan` (the doctor TTY prompt and ``resources
    genie-grants``); nothing is applied here.
    """
    global _LAST_GRANT_PLAN
    from ._doctor import Check, Status  # noqa: PLC0415

    _LAST_GRANT_PLAN = None
    inventory = collect_genie_inventory(
        project_root, user_specs=user_specs, service_specs=service_specs, agent=agent
    )
    rows: list[Check] = [
        Check(
            f"Genie One ({origin})", Status.SKIP,
            "workspace-wide: no single space, warehouse, or table set to check",
        )
        for origin in inventory.genie_one
    ]
    rows.extend(
        Check("Genie space", Status.SKIP, f"{item}; its access is not checked")
        for item in inventory.unresolved
    )
    if not online or not auth_ok:
        reason = "fix Databricks auth first" if not auth_ok else "run doctor online to verify Genie access"
        rows.extend(
            Check(f"Genie access ({binding.space_id[:20]})", Status.SKIP, f"skipped — {reason}")
            for binding in inventory.spaces
        )
        rows.extend(
            Check(f"Genie volume access ({binding.name})", Status.SKIP, f"skipped — {reason}")
            for binding in inventory.tool_volumes
        )
        return rows
    if not inventory.spaces and not inventory.tool_volumes:
        return rows
    if ws is None:
        from ._defaults import _make_workspace_client  # noqa: PLC0415

        try:
            ws = _make_workspace_client()
        except Exception as exc:  # noqa: BLE001 — no auth material, nothing to live-test
            return [*rows, Check("Genie access", Status.SKIP, f"workspace client unavailable ({str(exc)[:120]})")]

    resolutions: dict[str, PrincipalResolution] = {}

    def resolution_for(identity: str) -> PrincipalResolution:
        if identity not in resolutions:
            resolutions[identity] = _app_principal(ws, app_name) if identity == "app" else _user_principal(ws)
        return resolutions[identity]

    statements: list[str] = []
    warehouse_for_grants: str | None = None
    for binding in inventory.spaces:
        binding_row = _binding_row(ws, binding, resolution_for(binding.identity))
        rows.append(binding_row.row)
        if binding_row.report is not None:
            statements.extend(binding_row.report.statements)
            if warehouse_for_grants is None and binding_row.report.warehouse_id is not None:
                warehouse_for_grants = binding_row.report.warehouse_id
    for binding in inventory.tool_volumes:
        volume_row = _volume_row(ws, binding, resolution_for(binding.identity))
        rows.append(volume_row.row)
        statements.extend(statement for statement in volume_row.statements if statement not in statements)
    _LAST_GRANT_PLAN = GenieGrantPlan(tuple(statements), warehouse_for_grants)
    return rows


# ---------------------------------------------------------------------------
# Deploy grants (Apps API): CAN RUN on the space, CAN USE on its warehouse
# ---------------------------------------------------------------------------


def ensure_app_genie_access(ws: Any, space_id: str, principal: str) -> list[str]:
    """Grant the missing space-run and warehouse-use permissions; one log line per grant.

    Reads the current ACLs first, so a re-deploy re-grants only what is
    missing and nothing is recreated. An unreadable ACL falls through to the
    grant attempt; a failed grant raises — deploy surfaces it, never skips it.
    """
    from ._doctor import _can_use_warehouse  # noqa: PLC0415

    granted: list[str] = []
    space = ws.genie.get_space(space_id, include_serialized_space=True)
    try:
        can_run = _space_can_run(ws, space_id, principal)
    except Exception:  # noqa: BLE001 — an unreadable ACL does not block the grant; its own error surfaces
        can_run = False
    if not can_run:
        _grant_space_run(ws, space_id, principal)
        granted.append(f"granted CAN RUN on Genie space {space_id} to the app principal")
    warehouse = getattr(space, "warehouse_id", None)
    if isinstance(warehouse, str) and warehouse:
        try:
            can_use = _can_use_warehouse(ws, warehouse, principal)
        except Exception:  # noqa: BLE001 — as above
            can_use = False
        if not can_use:
            _grant_warehouse_use(ws, warehouse, principal)
            granted.append(f"granted CAN USE on warehouse {warehouse} to the app principal")
    return granted


def _grant_space_run(ws: Any, space_id: str, principal: str) -> None:
    """``PATCH /api/2.0/permissions/genie/{space_id}``: add CAN RUN for the principal."""
    from databricks.sdk.service.iam import AccessControlRequest, PermissionLevel  # noqa: PLC0415

    ws.permissions.update(
        "genie",
        space_id,
        access_control_list=[
            AccessControlRequest(service_principal_name=principal, permission_level=PermissionLevel.CAN_RUN)
        ],
    )


def _grant_warehouse_use(ws: Any, warehouse_id: str, principal: str) -> None:
    from databricks.sdk.service.sql import WarehouseAccessControlRequest, WarehousePermissionLevel  # noqa: PLC0415

    ws.warehouses.update_permissions(
        warehouse_id,
        access_control_list=[
            WarehouseAccessControlRequest(
                service_principal_name=principal, permission_level=WarehousePermissionLevel.CAN_USE
            )
        ],
    )


def table_grant_statements(ws: Any, space_id: str, principal: str) -> TableGrantRead:
    """The table/volume GRANTs ``principal`` still needs on the space's data. Never runs them.

    Deploy prints these so the operator can apply them; doctor prints the same
    statements. ``problem`` is set when the space or its grants could not be
    read, in which case nothing is printed either.
    """
    try:
        read = _resolve_space(ws, space_id)
    except Exception as exc:  # noqa: BLE001 — unverified, reported, never raised into deploy
        return TableGrantRead((), f"{type(exc).__name__}: {str(exc)[:120]}")
    if read.data is None:
        return TableGrantRead((), "the space returned no serialized_space")
    access = _check_uc_access(
        ws,
        principal,
        tables=read.data.tables,
        volumes=read.data.volumes,
        metric_views=read.data.metric_views,
    )
    problem = f"grants unverified: {', '.join(access.unverifiable)}" if access.unverifiable else None
    return TableGrantRead(access.statements, problem)


# ---------------------------------------------------------------------------
# Apply path (doctor TTY prompt and `resources genie-grants --apply`)
# ---------------------------------------------------------------------------


def apply_grant_plan(ws: Any, plan: GenieGrantPlan) -> list[GrantOutcome]:
    """Run each statement as the client's identity; one outcome per statement.

    A failure on one statement is reported next to it and never hides the
    others. A permission error is not retried as a different grant.
    """
    from ._sql import run_sql  # noqa: PLC0415

    outcomes: list[GrantOutcome] = []
    for statement in plan.statements:
        try:
            run_sql(ws, statement, warehouse_id=plan.warehouse_id)
        except Exception as exc:  # noqa: BLE001 — per-statement failure is reported, not raised
            outcomes.append(GrantOutcome(statement, False, f"{type(exc).__name__}: {str(exc)[:160]}"))
        else:
            outcomes.append(GrantOutcome(statement, True, "granted"))
    return outcomes


def load_project_config(pyproject: str) -> Any:
    """Reject legacy TOML declarations and load the agent config from ``pyproject``.

    The one config load doctor's declared-tools check and the Genie grant
    commands share, so they cannot disagree about the same project.
    """
    from ._inspection import _load_agent_config  # noqa: PLC0415
    from ._tool_config import reject_legacy_tool_config  # noqa: PLC0415

    reject_legacy_tool_config(pyproject)
    return _load_agent_config(pyproject_path=pyproject)


def build_project_plan(cwd: Path, ws: Any, cfg: Any, pyproject: str) -> ProjectPlan:
    """Resolve, finalize and compile the authorization plan inside ``cwd``.

    Uses the same module detection, finalization and authorization walker as
    the CLI, not a second parser or a tool registry scan.
    """
    from contextlib import chdir  # noqa: PLC0415

    from ._apps_authorization import compile_authorization_plan  # noqa: PLC0415
    from ._wiring import finalize_agent, resolve_agent  # noqa: PLC0415
    from .cli import _detect_module_spec  # noqa: PLC0415

    with chdir(cwd):
        agent = resolve_agent(_detect_module_spec(), cfg, ws=ws)
        finalize_agent(agent, cfg, pyproject_path=pyproject, ws=ws)
        plan = compile_authorization_plan(
            agent, model=cfg.model if cfg else "", agent_identity=cfg.identity if cfg else None
        )
    return ProjectPlan(agent, plan, cfg)


def load_project_plan(cwd: Path, ws: Any) -> ProjectPlan:
    """Agent, plan and config compiled the way doctor's declared-tools check builds them.

    Used by ``resources genie-grants`` so the command sees the same Python
    factory resources doctor checks.
    """
    pyproject = str(cwd.resolve() / "pyproject.toml")
    cfg = load_project_config(pyproject)
    return build_project_plan(cwd, ws, cfg, pyproject)
