"""Read-only discovery for governed tools (#1431).

``apx-agent tools list`` extends ``uc tools`` (Unity Catalog functions only)
to every object kind the Tool Registry governs through Unity Gateway: Unity
Catalog functions, Unity Catalog MCP services and Genie spaces. Each row
carries the object's name, kind, description, tags and the *caller's* grants,
so "is the tool missing or just not granted?" has one answer.

Every call is a read: list APIs, ``grants.get_effective``, the workspace
object Permissions API and the UC entity tag-assignment API (one read per
function — the functions list/get responses carry no ``tags`` field). A kind
whose listing is refused (a grants problem) or unavailable (anything else) is
reported with a distinct status while the other kinds still list, and so is a
function tag read that is refused or fails.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from ._doctor import _checking_principal, _uc_lookup_error
from ._registry import held_privileges

KIND_FUNCTION = "function"
KIND_MCP_SERVICE = "mcp_service"
KIND_GENIE_SPACE = "genie_space"
ALL_KINDS = (KIND_FUNCTION, KIND_MCP_SERVICE, KIND_GENIE_SPACE)

# Status kind for function tag reads (#1484) — a sub-outcome of the function
# listing, present in ``statuses`` only when a read was refused or failed.
KIND_FUNCTION_TAGS = "function_tags"

_UC_KINDS = (KIND_FUNCTION, KIND_MCP_SERVICE)

_SKIP_CATALOGS = frozenset({"system", "__databricks_internal"})
_SKIP_SCHEMAS = frozenset({"information_schema"})

_MCP_SERVICES_PATH = "/api/2.1/unity-catalog/mcp-services"
_MCP_NAME_PREFIX = "mcp-services/"


@dataclass(frozen=True)
class ToolEntry:
    """One governed tool. ``space_id`` is set only for Genie spaces; ``tags``
    is empty where the API does not expose tags, and ``None`` for a function
    whose tag read was refused or failed — distinct from ``[]``, no tags;
    ``grants`` is empty when the caller holds nothing or the grant read is
    not permitted."""

    name: str
    kind: str
    description: str | None
    tags: list[str] | None
    grants: list[str]
    space_id: str | None = None


@dataclass(frozen=True)
class KindStatus:
    """How one kind's listing went: ``ok``, ``refused`` (denied — a grants
    problem, not an error) or ``unavailable`` (not inspectable)."""

    kind: str
    status: str
    detail: str | None = None


@dataclass(frozen=True)
class ToolListing:
    """The discovered tools plus one status per requested kind."""

    tools: list[ToolEntry]
    statuses: list[KindStatus]


@dataclass(frozen=True)
class _Failure:
    refused: bool
    detail: str


@dataclass
class _Acc:
    entries: list[ToolEntry] = field(default_factory=list)
    failures: dict[str, list[_Failure]] = field(default_factory=dict)
    tag_failures: list[_Failure] = field(default_factory=list)


def _attr(obj: Any, name: str) -> Any:
    """Attribute (or dict key) lookup; None when absent. SDK objects, REST
    dicts and test fakes all flow through here."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _str_attr(obj: Any, name: str) -> str | None:
    value = _attr(obj, name)
    return value if isinstance(value, str) and value else None


def _tags_of(obj: Any) -> list[str]:
    """Tags as ``key=value`` strings, where the API exposes them."""
    raw = _attr(obj, "tags")
    if not isinstance(raw, list):
        return []
    rendered = [_render_tag(tag) for tag in raw]
    return [tag for tag in rendered if tag is not None]


def _render_tag(tag: Any) -> str | None:
    if isinstance(tag, str):
        return tag
    key = _str_attr(tag, "tag_key") or _str_attr(tag, "key")
    if key is None:
        return None
    value = _str_attr(tag, "tag_value") or _str_attr(tag, "value")
    return f"{key}={value}" if value is not None else key


def _is_denied(exc: Exception) -> bool:
    return _uc_lookup_error(exc) == "denied"


def _uc_grants(ws: Any, securable: str, name: str, principal: str | None) -> list[str]:
    """Effective UC privileges the caller holds; empty when unreadable."""
    if principal is None:
        return []
    try:
        return sorted(held_privileges(ws, securable, name, principal))
    except Exception:  # noqa: BLE001 — an unreadable grant list must not hide the tool
        return []


def _genie_grants(ws: Any, space_id: str | None, principal: str | None) -> list[str]:
    """Permission levels the caller holds on a Genie space, via the workspace
    object Permissions API (object type ``"genie"``) — the same ACL the Genie
    Share dialog writes. Empty when unreadable."""
    if principal is None or space_id is None:
        return []
    try:
        acl = ws.permissions.get("genie", space_id).access_control_list
    except Exception:  # noqa: BLE001 — an unreadable ACL must not hide the space
        return []
    held: set[str] = set()
    for entry in acl or []:
        if (
            principal
            not in (
                _attr(entry, "user_name"),
                _attr(entry, "group_name"),
                _attr(entry, "service_principal_name"),
            )
            and _attr(entry, "group_name") != "users"
        ):
            continue
        for permission in _attr(entry, "all_permissions") or []:
            level = _attr(permission, "permission_level")
            if level is None:
                continue
            value = level if isinstance(level, str) else _attr(level, "value")
            if isinstance(value, str):
                held.add(value)
    return sorted(held)


def _catalog_names(ws: Any) -> list[str]:
    names = [
        name
        for name in (_str_attr(c, "name") for c in ws.catalogs.list())
        if name is not None and name not in _SKIP_CATALOGS
    ]
    names.sort()
    return names


def _schema_names(ws: Any, catalog: str) -> list[str]:
    names = [
        name
        for name in (_str_attr(s, "name") for s in ws.schemas.list(catalog_name=catalog))
        if name is not None and name not in _SKIP_SCHEMAS
    ]
    names.sort()
    return names


def _target_schemas(ws: Any, *, catalog: str | None, schema: str | None) -> list[tuple[str, str]]:
    """The (catalog, schema) pairs to scan for UC-backed kinds."""
    if catalog is not None and schema is not None:
        return [(catalog, schema)]
    if catalog is not None:
        return [(catalog, name) for name in _schema_names(ws, catalog)]
    return [
        (cat, sch) for cat in _catalog_names(ws) for sch in _schema_names(ws, cat)
    ]


def _mcp_services_in(ws: Any, catalog: str, schema: str) -> list[Any]:
    """Every page of ``GET /api/2.1/unity-catalog/mcp-services`` for one schema."""
    query: dict[str, str] = {"parent": f"schemas/{catalog}.{schema}"}
    items: list[Any] = []
    while True:
        page = ws.api_client.do("GET", _MCP_SERVICES_PATH, query=query)
        if not isinstance(page, dict):
            return items
        found = page.get("mcp_services")
        if isinstance(found, list):
            items.extend(found)
        token = page.get("next_page_token")
        if not token:
            return items
        query["page_token"] = str(token)


def _function_tags(ws: Any, name: str, failures: list[_Failure]) -> list[str] | None:
    """UC tags on one function, read from the entity tag-assignment API (the
    functions list/get responses carry no ``tags`` field). Entity type
    ``functions`` — accepted per the API's plural entity-type convention, not
    documented for functions; a refused or failed read appends a failure and
    returns ``None``, never an empty list."""
    try:
        raw = list(ws.entity_tag_assignments.list("functions", name))
    except Exception as exc:  # noqa: BLE001 — an unreadable tag list must not hide the tool
        failures.append(_Failure(_is_denied(exc), f"{name}: {str(exc)[:160]}"))
        return None
    rendered = [_render_tag(assignment) for assignment in raw]
    return [tag for tag in rendered if tag is not None]


def _collect_functions(
    ws: Any, scopes: list[tuple[str, str]], principal: str | None, acc: _Acc
) -> None:
    failures = acc.failures[KIND_FUNCTION]
    for catalog, schema in scopes:
        try:
            functions = list(ws.functions.list(catalog_name=catalog, schema_name=schema))
        except Exception as exc:
            failures.append(_Failure(_is_denied(exc), f"{catalog}.{schema}: {str(exc)[:160]}"))
            continue
        for fn in functions:
            name = _str_attr(fn, "full_name") or _str_attr(fn, "name")
            if name is None:
                continue
            acc.entries.append(
                ToolEntry(
                    name=name,
                    kind=KIND_FUNCTION,
                    description=_str_attr(fn, "comment"),
                    tags=_function_tags(ws, name, acc.tag_failures),
                    grants=_uc_grants(ws, "FUNCTION", name, principal),
                )
            )


def _collect_mcp_services(
    ws: Any, scopes: list[tuple[str, str]], principal: str | None, acc: _Acc
) -> None:
    failures = acc.failures[KIND_MCP_SERVICE]
    for catalog, schema in scopes:
        try:
            services = _mcp_services_in(ws, catalog, schema)
        except Exception as exc:
            failures.append(_Failure(_is_denied(exc), f"{catalog}.{schema}: {str(exc)[:160]}"))
            continue
        for service in services:
            raw = _str_attr(service, "name")
            if raw is None:
                continue
            name = raw.removeprefix(_MCP_NAME_PREFIX)
            acc.entries.append(
                ToolEntry(
                    name=name,
                    kind=KIND_MCP_SERVICE,
                    description=_str_attr(service, "comment"),
                    tags=_tags_of(service),
                    grants=_uc_grants(ws, "MCP_SERVICE", name, principal),
                )
            )


def _collect_genie_spaces(ws: Any, principal: str | None, acc: _Acc) -> None:
    failures = acc.failures[KIND_GENIE_SPACE]
    try:
        spaces = list(ws.genie.list_spaces())
    except Exception as exc:
        failures.append(_Failure(_is_denied(exc), str(exc)[:160]))
        return
    for space in spaces:
        space_id = _str_attr(space, "space_id") or _str_attr(space, "id")
        title = _str_attr(space, "title") or _str_attr(space, "display_name") or space_id
        if title is None:
            continue
        acc.entries.append(
            ToolEntry(
                name=title,
                kind=KIND_GENIE_SPACE,
                description=_str_attr(space, "description"),
                tags=_tags_of(space),
                grants=_genie_grants(ws, space_id, principal),
                space_id=space_id,
            )
        )


def _status_of(kind: str, failures: list[_Failure]) -> KindStatus:
    if not failures:
        return KindStatus(kind, "ok")
    status = "refused" if all(f.refused for f in failures) else "unavailable"
    detail = "; ".join(f.detail for f in failures[:3])
    if len(failures) > 3:
        detail = f"{detail}; +{len(failures) - 3} more"
    return KindStatus(kind, status, detail)


def list_tools(
    ws: Any,
    *,
    catalog: str | None = None,
    schema: str | None = None,
    kinds: Iterable[str] = ALL_KINDS,
) -> ToolListing:
    """List governed tools the caller can see, with the caller's grants.

    ``catalog``/``schema`` scope the UC-backed kinds (functions and MCP
    services); Genie spaces are workspace-level and always listed. With no
    filters every visible catalog and schema is scanned. A kind that refuses
    or is unavailable does not fail the others — its ``KindStatus`` says so,
    and so does a refused or failed function tag read (``function_tags``).
    Read-only: list APIs, effective-grant reads, ACL reads and entity tag
    reads only.
    """
    principal = _checking_principal(ws)
    requested = [kind for kind in ALL_KINDS if kind in kinds]
    acc = _Acc(failures={kind: [] for kind in requested})

    scopes: list[tuple[str, str]] = []
    scope_failure: _Failure | None = None
    if KIND_FUNCTION in requested or KIND_MCP_SERVICE in requested:
        try:
            scopes = _target_schemas(ws, catalog=catalog, schema=schema)
        except Exception as exc:
            scope_failure = _Failure(_is_denied(exc), str(exc)[:160])

    if KIND_FUNCTION in requested:
        if scope_failure is not None:
            acc.failures[KIND_FUNCTION].append(scope_failure)
        else:
            _collect_functions(ws, scopes, principal, acc)
    if KIND_MCP_SERVICE in requested:
        if scope_failure is not None:
            acc.failures[KIND_MCP_SERVICE].append(scope_failure)
        else:
            _collect_mcp_services(ws, scopes, principal, acc)
    if KIND_GENIE_SPACE in requested:
        _collect_genie_spaces(ws, principal, acc)

    entries = sorted(acc.entries, key=lambda e: (e.kind, e.name))
    statuses = [_status_of(kind, acc.failures[kind]) for kind in requested]
    if acc.tag_failures:
        statuses.append(_status_of(KIND_FUNCTION_TAGS, acc.tag_failures))
    return ToolListing(tools=entries, statuses=statuses)
