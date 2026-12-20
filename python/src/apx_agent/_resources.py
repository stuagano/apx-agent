"""Resource declaration — auto-derive Mosaic AI resources from an agent tree.

When an apx-agent ``BaseAgent`` is compiled to an MLflow ``ChatAgent`` and
logged to Unity Catalog, the platform requires a declared ``resources=[...]``
list so it can mint a scoped token at serving time. The agent can only access
the resources it declared; everything outside the list is denied. This is the
governance backbone of the Model Serving deployment story.

This module derives that list automatically from the agent's own structure:

  * Each platform tool factory (``genie_tool``, ``uc_function_tool``, etc.)
    attaches its resource requirement to the returned callable as the
    ``_apx_resources`` attribute — a list of ``ResourceSpec`` tuples.
  * ``collect_resource_specs(agent, model=...)`` walks the agent tree
    (LlmAgent, SequentialAgent, ParallelAgent, LoopAgent, RouterAgent,
    HandoffAgent), gathers every tool's specs, and adds an endpoint reference
    for each sub-agent. The chat ``model`` is not a serving-endpoint resource;
    it is called through Unity Catalog AI Gateway (OBO scope ``ai-gateway``).

The spec layer is mlflow-free so the package imports cleanly without the
``eval`` extra.

Custom tools can opt in by setting ``my_tool._apx_resources`` to a list of
``ResourceSpec`` instances at definition time.

A tool that calls a Databricks API with no securable to point a ``ResourceSpec``
at — the UC metadata/discovery REST API is the motivating case — can instead
declare its raw OBO scope directly via ``require_user_api_scopes`` (#563);
``collect_user_api_scopes`` gathers those for the Apps deploy to union in.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable

from ._env import resolve_env_var

if TYPE_CHECKING:
    from ._agents import BaseAgent

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Spec type
# ---------------------------------------------------------------------------


_VALID_KINDS = frozenset({
    "uc_function",
    "genie_space",
    "serving_endpoint",
    "sql_warehouse",
    "vector_search_index",
    "uc_table",
    "uc_volume",
    "uc_connection",
    "lakebase_instance",
    "job",
    "app",
    "model_service",
})


@dataclass(frozen=True)
class ResourceSpec:
    """Lightweight, mlflow-free description of a Databricks resource.

    Stored on tool callables as ``_apx_resources``.

    Args:
        kind: One of ``"uc_function"``, ``"genie_space"``,
            ``"serving_endpoint"``, ``"sql_warehouse"``,
            ``"vector_search_index"``, ``"uc_table"``, ``"uc_volume"``,
            ``"uc_connection"``, ``"lakebase_instance"``, ``"job"``, ``"app"``,
            ``"model_service"``.
        identifier: The natural identifier for the kind — function name,
            space ID, endpoint name, warehouse ID, index name, table name,
            ``catalog.schema.volume`` name, three-part Unity Gateway model
            service name.
    """

    kind: str
    identifier: str

    def __post_init__(self) -> None:
        if self.kind not in _VALID_KINDS:
            raise ValueError(
                f"Unknown resource kind {self.kind!r}. "
                f"Valid kinds: {sorted(_VALID_KINDS)}"
            )
        if not self.identifier:
            raise ValueError(f"ResourceSpec({self.kind!r}) requires a non-empty identifier")


# ---------------------------------------------------------------------------
# Tool-side annotation helpers
# ---------------------------------------------------------------------------


def attach_resources(fn: Any, specs: Iterable[ResourceSpec]) -> Any:
    """Annotate ``fn`` with a ``_apx_resources`` list. Returns ``fn`` for chaining.

    Tool factories call this so the resource walker can find what each tool
    needs. Users with custom tools can call it too::

        def my_tool(...): ...
        attach_resources(my_tool, [ResourceSpec("uc_table", "main.sales.orders")])
    """
    existing = list(getattr(fn, "_apx_resources", []) or [])
    new = list(specs)
    fn._apx_resources = existing + new  # type: ignore[attr-defined]
    return fn


def get_resources(fn: Any) -> list[ResourceSpec]:
    """Return the ``_apx_resources`` list on ``fn``, or ``[]`` if unset."""
    specs = getattr(fn, "_apx_resources", None)
    if not specs:
        return []
    return [s for s in specs if isinstance(s, ResourceSpec)]


# ---------------------------------------------------------------------------
# Tool-side raw OBO-scope declaration
# ---------------------------------------------------------------------------


# The raw Databricks OBO scopes a tool may declare directly. Kept as a closed
# set so a typo becomes a deploy-time error instead of another prod-only
# "missing scopes" 500 (#563).
_KNOWN_USER_API_SCOPES = frozenset({
    "ai-functions",
    "ai-gateway",
    "apps",
    "files",
    "genie",
    "model-serving",
    "postgres",
    "sql",
    "sql:restricted-query",
    "vector-search",
    "catalog.catalogs",
    "catalog.catalogs:read",
    "catalog.connections",
    "catalog.connections:read",
    "catalog.schemas",
    "catalog.schemas:read",
    "catalog.tables",
    "catalog.tables:read",
    "workspace.workspace",
    "workspace.workspace:read",
})


def require_user_api_scopes(fn: Any, scopes: Iterable[str]) -> Any:
    """Declare raw OBO ``user_api_scopes`` a tool needs. Returns ``fn``.

    Most scopes are *derived* from a tool's ``ResourceSpec``s (a Genie space
    implies ``genie``; a serving endpoint implies ``model-serving`` — see
    :func:`user_api_scopes_for`). Use this
    only for a tool that calls a Databricks API with **no securable** to point a
    ``ResourceSpec`` at. The UC metadata/discovery REST API is the motivating
    case: ``ws.catalogs.list()`` / ``ws.schemas.list()`` / ``ws.tables.get()``
    need an SDK catalog scope but name no specific securable, so the scope can't
    be inferred from a resource (#563)::

        def list_catalogs(ws): ...
        require_user_api_scopes(list_catalogs, ["catalog.catalogs:read"])

    ``apx-agent deploy`` unions these declared scopes onto the resource-derived
    baseline in ``databricks.yml`` — turning a runtime "does not have required
    scopes" 500 into a scope declared at deploy time. Raises ``ValueError`` on
    an unknown scope string so a typo fails fast rather than silently.
    """
    cleaned = [s for s in scopes if s]
    unknown = [s for s in cleaned if s not in _KNOWN_USER_API_SCOPES]
    if unknown:
        raise ValueError(
            f"Unknown user_api_scope(s) {unknown}. "
            f"Known scopes: {sorted(_KNOWN_USER_API_SCOPES)}"
        )
    merged = list(getattr(fn, "_apx_user_api_scopes", []) or [])
    for s in cleaned:
        if s not in merged:
            merged.append(s)
    fn._apx_user_api_scopes = merged  # type: ignore[attr-defined]
    return fn


def get_user_api_scopes(fn: Any) -> list[str]:
    """Return the raw OBO scopes declared on ``fn`` via ``require_user_api_scopes``."""
    scopes = getattr(fn, "_apx_user_api_scopes", None)
    if not scopes:
        return []
    return [s for s in scopes if isinstance(s, str) and s]


# ---------------------------------------------------------------------------
# Tool-side Unity Catalog service binding (system.ai.* or any catalog.schema.service)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ServiceBinding:
    """A Unity Catalog service or tool object a tool runs on, and as whom.

    The same shape as an Agent Bricks ``[[tools]]`` entry: ``service`` is any
    three-part Unity Catalog name (``catalog.schema.service``) — a
    Databricks-provided ``system.ai.*`` service, a custom Unity Gateway MCP
    service, or a UC function / published tool object bound with ``uc_tool``
    (#1432). ``auth`` is ``"user"`` (OBO, the default) or ``"app"`` (the App
    service principal, only when explicitly requested). ``kind`` is what the
    declaration expects the object to be: ``"mcp_service"`` (the default —
    ``sandbox_tool``, ``unity_gateway_mcp``/``gateway_mcp``) or ``"function"``
    (``uc_tool``, #1433). ``apx-agent doctor`` validates the object against
    the declared kind and reports a kind mismatch as a failure.
    ``sandbox_tool`` declares ``ServiceBinding("system.ai.sandbox", auth)``,
    the binding that ``agentbricks tools add sandbox [--auth app]`` writes.
    ``unity_gateway_mcp(service)`` (#1268) declares ``ServiceBinding(service,
    "user")`` on each MCP tool it wraps, so ``sandbox_tool()`` and
    ``unity_gateway_mcp("system.ai.sandbox")`` share one binding.
    ``apx-agent doctor`` checks the preview behind each declared service. These
    services have no Apps resource, so a binding adds nothing to
    ``databricks.yml``; the ``ai-gateway`` user scope carries the call.
    """

    service: str
    auth: str = "user"
    kind: str = "mcp_service"

    def __post_init__(self) -> None:
        parts = self.service.split(".")
        if len(parts) != 3 or not all(parts):
            raise ValueError(
                f"ServiceBinding needs a three-part Unity Catalog service name "
                f"(catalog.schema.service), got {self.service!r}"
            )
        if self.auth not in ("user", "app"):
            raise ValueError(f"ServiceBinding auth must be 'user' or 'app', got {self.auth!r}")
        if self.kind not in ("function", "mcp_service"):
            raise ValueError(
                f"ServiceBinding kind must be 'function' or 'mcp_service', got {self.kind!r}"
            )


def bind_service(fn: Any, binding: ServiceBinding) -> Any:
    """Annotate ``fn`` with a Unity Catalog service binding. Returns ``fn``."""
    fn._apx_service_bindings = [*getattr(fn, "_apx_service_bindings", []), binding]  # type: ignore[attr-defined]
    return fn


def collect_service_bindings(agent: "BaseAgent") -> list[ServiceBinding]:
    """Every service binding declared by tools anywhere in the agent tree, deduplicated in order."""
    out: list[ServiceBinding] = []
    for fn in _iter_tool_fns(agent):
        for binding in getattr(fn, "_apx_service_bindings", []):
            if binding not in out:
                out.append(binding)
    return out


# ---------------------------------------------------------------------------
# Sub-agent URL → endpoint name
# ---------------------------------------------------------------------------


def _sub_agent_to_endpoint(raw: str) -> ResourceSpec | None:
    """Translate a sub_agents entry to a serving_endpoint ResourceSpec.

    Accepted forms (after ``$VAR`` expansion):

      * ``endpoints/<name>``                       → serving_endpoint(<name>)
      * ``serving-endpoints/<name>``               → serving_endpoint(<name>)
      * ``<name>`` (bare, no scheme, no path)      → serving_endpoint(<name>)
      * ``https://<host>/serving-endpoints/<name>/invocations`` → serving_endpoint(<name>)
      * ``https://<app>.databricksapps.com/...``   → None (Apps URL — declared
                                                     via app-to-app permissions
                                                     instead, not via MLflow
                                                     resources)
    """
    # Expand $VAR / ${VAR}
    if raw.startswith("$"):
        expanded = resolve_env_var(raw)
        if not expanded:
            logger.warning("sub_agent env var %s not set — skipping", raw)
            return None
        raw = expanded

    if not raw:
        return None

    # Apps URLs are not Model Serving endpoints — return None and let the
    # Apps deployment path handle them via CAN_USE permissions.
    if "databricksapps.com" in raw:
        return None

    # Strip scheme/host if present
    name = raw
    if "://" in name:
        _, _, rest = name.partition("://")
        # Take everything after the host
        if "/" in rest:
            _, _, name = rest.partition("/")
        else:
            name = ""

    if not name:
        return None

    # Normalise known prefixes and tail
    for prefix in ("serving-endpoints/", "endpoints/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break

    # Trim trailing path components (e.g. "/invocations")
    if "/" in name:
        name = name.split("/", 1)[0]

    name = name.strip()
    if not name:
        return None

    return ResourceSpec("serving_endpoint", name)


# ---------------------------------------------------------------------------
# Tree walker
# ---------------------------------------------------------------------------


def _iter_tool_fns(agent: "BaseAgent") -> Iterable[Any]:
    """Yield the raw tool callables registered anywhere in the agent tree.

    Descends into every composition type via ``_iter_child_agents`` (the same
    canonical child-walk the topology/discovery card uses), so router/composite
    leaves — including ``KeywordRouter`` branches and ``RouterAgent`` routes —
    are reached, not just the direct children a hand-rolled walk happened to
    enumerate.
    """
    from ._agents import LlmAgent
    from ._topology import _iter_child_agents

    if isinstance(agent, LlmAgent):
        for fn in agent._tool_fns:
            yield fn
        return

    children = _iter_child_agents(agent)
    if children:
        for _name, sub in children:
            yield from _iter_tool_fns(sub)
        return

    # Unknown agent — fall back to collect_tools() if it carries raw fns,
    # otherwise emit nothing. Custom agents can override this by exposing
    # ``_tool_fns``.
    raw = getattr(agent, "_tool_fns", None)
    if raw:
        for fn in raw:
            yield fn


def _iter_sub_agents(agent: "BaseAgent") -> Iterable[str]:
    """Yield raw sub_agent URL strings registered anywhere in the tree.

    Like :func:`_iter_tool_fns`, descends through ``_iter_child_agents`` so
    sub-agents declared on router/composite leaves (``KeywordRouter`` branches,
    ``RouterAgent`` routes) are surfaced — not only those on the root.
    """
    from ._agents import LlmAgent
    from ._topology import _iter_child_agents

    if isinstance(agent, LlmAgent):
        for u in agent._sub_agent_urls:
            yield u
        return

    for _name, sub in _iter_child_agents(agent):
        yield from _iter_sub_agents(sub)


def collect_resource_specs(
    agent: "BaseAgent",
    *,
    model: str | None = None,
    extra: Iterable[ResourceSpec] | None = None,
) -> list[ResourceSpec]:
    """Walk the agent tree and return a deduplicated resource spec list.

    Includes:

      * Every tool's ``_apx_resources`` annotations.
      * One ``ResourceSpec("serving_endpoint", ...)`` per sub_agent URL that
        resolves to a Model Serving endpoint reference. Apps URLs are skipped
        (they're declared via app-to-app permissions, not MLflow resources).
      * Any ``extra`` specs passed by the caller (escape hatch for warehouses,
        UC tables, vector indices, etc. that aren't auto-inferrable).

    The chat ``model`` is not a ``serving_endpoint`` resource. The compiled
    graph calls it through Unity Catalog AI Gateway, whose OBO scope is
    ``ai-gateway`` (see :func:`user_api_scopes_for`). A tool or sub-agent that
    really is a Model Serving endpoint still produces a ``serving_endpoint``
    spec.

    Order is preserved for the first occurrence of each (kind, identifier)
    pair; duplicates are dropped. ``model`` is accepted so existing callers
    stay compatible; it no longer adds a resource.
    """
    del model  # chat LLM is an ai-gateway scope, not a serving_endpoint resource
    seen: set[tuple[str, str]] = set()
    out: list[ResourceSpec] = []

    def _add(spec: ResourceSpec) -> None:
        key = (spec.kind, spec.identifier)
        if key in seen:
            return
        seen.add(key)
        out.append(spec)

    for fn in _iter_tool_fns(agent):
        for spec in get_resources(fn):
            _add(spec)

    for sub_url in _iter_sub_agents(agent):
        ep = _sub_agent_to_endpoint(sub_url)
        if ep is not None:
            _add(ep)

    for spec in extra or []:
        _add(spec)

    return out


# ---------------------------------------------------------------------------
# MLflow materialisation
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Databricks Apps bundle YAML materialisation
# ---------------------------------------------------------------------------


_YML_NAME_SAFE = "abcdefghijklmnopqrstuvwxyz0123456789-_"

# Disambiguator suffix appended to the slug so cross-kind name collisions
# don't happen (e.g. a uc_function named ``main.tools.bar`` and a warehouse
# whose only memorable substring is also ``bar``).
_DAB_KIND_SUFFIX: dict[str, str] = {
    "serving_endpoint": "endpoint",
    "sql_warehouse": "warehouse",
    "genie_space": "genie",
    "uc_function": "function",
    "vector_search_index": "vsi",
    "uc_table": "table",
    "uc_volume": "volume",
    "uc_connection": "connection",
    "lakebase_instance": "lakebase",
    "job": "job",
    "app": "app",
    "model_service": "model",
}


def _resource_slug(identifier: str) -> str:
    """Build the shared identifier slug: prefix drop, safe chars, ``--`` collapse.

    Empty result (identifier slugs to nothing) is returned as ``""``; callers
    apply their own ``"resource"`` fallback.
    """
    ident = identifier or ""
    # For UC names, drop the catalog/schema prefix so the slug stays compact.
    short = ident.rsplit(".", 1)[-1] if "." in ident else ident
    out: list[str] = []
    for ch in short.lower():
        if ch in _YML_NAME_SAFE:
            out.append(ch)
        elif ch in "./: ":
            out.append("-")
        # else drop
    slug = "".join(out).strip("-_")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug


def _resource_digest(kind: str, identifier: str) -> str:
    """Deterministic 8-char digest of ``kind`` plus the *original* identifier."""
    return hashlib.sha256(f"{kind}:{identifier}".encode()).hexdigest()[:8]


def _slugify(identifier: str, kind: str) -> str:
    """Produce a databricks.yml-safe ``name`` slug for a resource entry.

    The bundle YAML uses the ``name`` field as the local handle for the
    resource (and as the key for app-scoped OBO grants). It must be unique
    within a single app's resource block, so we suffix the identifier-slug
    with a per-kind disambiguator.
    """
    slug = _resource_slug(identifier) or "resource"
    suffix = _DAB_KIND_SUFFIX.get(kind, kind)
    return f"{slug}-{suffix}-{_resource_digest(kind, identifier)}"


def _bounded_name(identifier: str, kind: str) -> str:
    """Produce a databricks.yml resource-level ``name`` handle bounded at 30 chars.

    The Apps ``resources[].name`` handle must be 2-30 characters. Unlike
    :func:`_slugify` (which targets the inner per-kind identifier slug and can
    overflow 30 once the kind suffix + digest are appended), this handle drops
    the redundant kind suffix — the resource type is already explicit in the
    entry key — and truncates the slug so ``slug + '-' + digest`` fits 30.
    The 8-char kind+identifier digest keeps it deterministic and unique.
    """
    base = _resource_slug(identifier) or "resource"
    # 30 = len(base) + 1 (hyphen) + 8 (digest); cap base at 21.
    return f"{base[:21]}-{_resource_digest(kind, identifier)}"


def _spec_to_yml_entry(spec: "ResourceSpec") -> dict[str, Any] | None:
    """Project a single ``ResourceSpec`` onto its databricks.yml resource shape.

    Every entry is a resource-level ``name`` handle (the Apps API requires it
    on all kinds; omitting it fails bundle deploy with a 2-30 char name error)
    plus one typed block carrying the identifier field and the OBO permission
    the App needs at runtime. Typed blocks carry only fields the Apps API
    defines — ``uc_securable``/``sql_warehouse``/``job``/``database`` have no
    inner ``name``; ``serving_endpoint``/``app``/``genie_space`` do.
    """
    ident = spec.identifier
    blocks: dict[str, tuple[str, dict[str, str]]] = {
        "serving_endpoint": ("serving_endpoint", {"name": ident, "permission": "CAN_QUERY"}),
        "uc_function": (
            "uc_securable",
            {"securable_full_name": ident, "securable_type": "FUNCTION", "permission": "EXECUTE"},
        ),
        "genie_space": (
            "genie_space",
            {"name": _slugify(ident, spec.kind), "space_id": ident, "permission": "CAN_RUN"},
        ),
        "vector_search_index": (
            "uc_securable",
            {"securable_full_name": ident, "securable_type": "TABLE", "permission": "SELECT"},
        ),
        "sql_warehouse": ("sql_warehouse", {"id": ident, "permission": "CAN_USE"}),
        "job": ("job", {"id": ident, "permission": "CAN_MANAGE_RUN"}),
        "app": ("app", {"name": ident, "permission": "CAN_USE"}),
        "uc_connection": (
            "uc_securable",
            {
                "securable_full_name": ident,
                "securable_type": "CONNECTION",
                "permission": "USE_CONNECTION",
            },
        ),
        "lakebase_instance": (
            "database",
            {
                "database_name": "databricks_postgres",
                "instance_name": ident,
                "permission": "CAN_CONNECT_AND_CREATE",
            },
        ),
        "uc_table": (
            "uc_securable",
            {"securable_full_name": ident, "securable_type": "TABLE", "permission": "SELECT"},
        ),
        # UC volume, e.g. one attached to a Genie Agent. READ_VOLUME is the
        # read level (WRITE_VOLUME is the other Apps option).
        "uc_volume": (
            "uc_securable",
            {"securable_full_name": ident, "securable_type": "VOLUME", "permission": "READ_VOLUME"},
        ),
        # Unity Gateway model service (Apps resource, Public Preview). EXECUTE is
        # the only level. Apps also grants the app SP USE CATALOG / USE SCHEMA when
        # the deployer holds MANAGE or account users already have them.
        "model_service": (
            "uc_securable",
            {"securable_full_name": ident, "securable_type": "MODEL_SERVICE", "permission": "EXECUTE"},
        ),
    }
    if spec.kind not in blocks:
        return None  # pragma: no cover — guarded by _VALID_KINDS above
    key, body = blocks[spec.kind]
    return {"name": _bounded_name(ident, spec.kind), key: body}


def resources_to_databricks_yml(
    resources: Iterable["ResourceSpec"],
) -> list[dict[str, Any]]:
    """Project ``ResourceSpec`` list to the Databricks Apps bundle YAML shape.

    Apps deployments declare their grants in ``databricks.yml`` rather than in
    a logged pyfunc's ``resources=`` list — at deploy time, the bundle's
    ``resources`` block is what determines which Databricks objects the
    App's runtime token can access.

    Output shape per spec kind:

      +----------------------+------------------------------------------------+
      | ``ResourceSpec.kind``| databricks.yml resource entry                  |
      +======================+================================================+
      | serving_endpoint     | ``{name, serving_endpoint: {name:              |
      |                      | <endpoint-id>, permission: CAN_QUERY}}``       |
      | uc_function          | ``{uc_securable: {name, securable_full_name,   |
      |                      | securable_type: FUNCTION, permission: EXECUTE}}``|
      | genie_space          | ``{genie_space: {name, space_id,               |
      |                      | permission: CAN_RUN}}``                        |
      | vector_search_index  | ``{uc_securable: {..., securable_type: TABLE,  |
      |                      | permission: SELECT}}``                         |
      | sql_warehouse        | ``{sql_warehouse: {name, id,                   |
      |                      | permission: CAN_USE}}``                        |
      | uc_connection        | ``{uc_securable: {..., securable_type:         |
      |                      | CONNECTION, permission: USE_CONNECTION}}``     |
      | lakebase_instance    | ``{database: {name, database_name:             |
      |                      | databricks_postgres, instance_name,            |
      |                      | permission: CAN_CONNECT_AND_CREATE}}``         |
      | uc_table             | ``{uc_securable: {..., securable_type: TABLE,  |
      |                      | permission: SELECT}}``                         |
      | uc_volume            | ``{uc_securable: {..., securable_type: VOLUME, |
      |                      | permission: READ_VOLUME}}``                    |
      | job                  | ``{job: {name, id,                             |
      |                      | permission: CAN_MANAGE_RUN}}``                 |
      | app                  | ``{app: {name, permission: CAN_USE}}``         |
      | model_service        | ``{uc_securable: {..., securable_type:         |
      |                      | MODEL_SERVICE, permission: EXECUTE}}``         |
      +----------------------+------------------------------------------------+

    Each entry's ``name`` field is auto-derived from the resource identifier
    via a readable slug plus a short hash of the complete kind and identifier,
    except for ``app`` where the CLI schema uses ``name`` as the peer's natural
    identifier. Callers that need a stable name across edits can post-process
    the returned list before merging it into the bundle.

    Args:
        resources: Specs to project. Typically the output of
            :func:`collect_resource_specs`.

    Returns:
        List of dicts, each shaped as ``{"<resource_type>": {name, ...}}``,
        ready to embed under ``resources:`` in a Databricks Apps bundle.
    """
    out: list[dict[str, Any]] = []
    for spec in resources:
        entry = _spec_to_yml_entry(spec)
        if entry is not None:
            out.append(entry)
    return out


# Map a ResourceSpec kind → the Databricks Apps OAuth scope the forwarded user
# (OBO) token needs to use it. The iam.* defaults are always granted and are
# never listed. These names track the current Apps authorization scopes.
_KIND_TO_SCOPE: dict[str, str] = {
    "sql_warehouse": "sql",
    "uc_table": "sql",
    "uc_function": "sql",
    "uc_connection": "sql",
    "serving_endpoint": "model-serving",
    "genie_space": "genie",
    "vector_search_index": "vector-search",
    "lakebase_instance": "postgres",
    "app": "apps",
    "model_service": "ai-gateway",
}


def user_api_scopes_for(
    resources: Iterable["ResourceSpec"],
    *,
    model: str | None = None,
) -> list[str]:
    """Derive the OBO ``user_api_scopes`` an Apps deploy needs from its resources.

    e.g. a Genie space → ``genie``; a serving endpoint →
    ``model-serving``. A chat ``model`` adds ``ai-gateway``: the compiled
    graph calls it through Unity Catalog AI Gateway, not Model Serving, and
    there is no ``ResourceSpec`` kind for that client. Returned sorted +
    de-duplicated. Note: a ``sql_tool`` that auto-discovers its warehouse
    declares no SQL resource — that path uses :func:`require_user_api_scopes`
    for ``sql`` instead, and deploy unions both sources onto the scaffold
    baseline.
    """
    scopes = {
        _KIND_TO_SCOPE[s.kind] for s in resources if s.kind in _KIND_TO_SCOPE
    }
    if model:
        scopes.add("ai-gateway")
    return sorted(scopes)


def collect_user_api_scopes(agent: "BaseAgent") -> list[str]:
    """Raw OBO scopes declared by tools anywhere in the agent tree.

    Walks the same tool set as :func:`collect_resource_specs` (so router /
    composite leaves are included) and unions every tool's
    :func:`require_user_api_scopes` declaration. Sorted + de-duplicated. These
    are scopes with no backing ``ResourceSpec`` — e.g. ``catalog.tables:read``
    for UC metadata/discovery calls — so :func:`user_api_scopes_for` can't
    derive them;
    the deploy path unions this onto the derived baseline (#563).
    """
    scopes: set[str] = set()
    for fn in _iter_tool_fns(agent):
        scopes.update(get_user_api_scopes(fn))
    return sorted(scopes)
