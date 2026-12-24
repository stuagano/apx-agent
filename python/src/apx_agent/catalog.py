"""catalog_tool, lineage_tool, schema_tool, uc_function_tool — Unity Catalog tool factories.

Annotations are intentionally NOT deferred (no ``from __future__ import annotations``)
so that ``UserClientDependency`` is resolved eagerly and ``get_type_hints()`` in
_inspection.py sees the real Annotated[...] type, not a string.
"""

import logging
import math
import re
from typing import Any, Callable, Iterable, Literal

from databricks.sdk.errors.base import DatabricksError

from ._errors import ToolError
from ._preview_override import _lookup_override
from ._sql import run_sql, sql_str_literal

logger = logging.getLogger(__name__)

UC_TABLE_OVERRIDES_ENV = "APX_UC_TABLE_OVERRIDES"
"""Preview rebind map (#1320): JSON ``{<main table>: <clone table>}``; preview apps only."""


def apply_table_override(identifier: str) -> str:
    """Rebind a table identifier to its preview clone when running inside a preview app.

    ``preview up --clone-tables`` injects ``APX_UC_TABLE_OVERRIDES`` into the
    preview app's env; a tool that builds SQL from a hard-coded three-level
    name calls this so the preview reads the clone instead of main::

        from apx_agent.catalog import apply_table_override

        def top_orders(ws: Dependencies.Workspace) -> list[dict]:
            return run_sql(ws, f"SELECT * FROM {apply_table_override('main.sales.orders')} LIMIT 10")

    Outside a preview the var is unset and the identifier passes through. A
    malformed map changes nothing — this never raises.
    """
    return _lookup_override(UC_TABLE_OVERRIDES_ENV, identifier)

# A plain finite decimal literal: optional sign, digits, optional fraction and
# exponent. Deliberately excludes ``nan``/``inf`` and Python underscore/hex forms
# that ``float()`` accepts but SQL does not.
_NUMERIC_LITERAL = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


# ---------------------------------------------------------------------------
# SQL literal helper (used by uc_function_tool)
# ---------------------------------------------------------------------------

def _to_sql_literal(value: Any, type_name: str) -> str:
    """Convert a Python value to a safe SQL literal for a UC function call."""
    if value is None:
        return "NULL"
    type_upper = type_name.upper()
    if type_upper in ("BOOLEAN",):
        # Python truthiness would render the string "false" as TRUE and 0/[]/{}
        # as FALSE — a silently inverted or coerced predicate inside a governed
        # UC call. Only a real bool is a BOOLEAN argument; anything else is a
        # legible argument error the agent should see and retry.
        if not isinstance(value, bool):
            raise ToolError(
                f"BOOLEAN parameter expects true or false, got {type(value).__name__}. "
                "Pass a JSON boolean, not a string or number."
            )
        return "TRUE" if value else "FALSE"
    if type_upper in ("STRING", "CHAR", "VARCHAR", "TEXT"):
        return sql_str_literal(str(value))
    # Numeric types — pass raw only if the value is a clean, finite decimal
    # literal. ``float()`` also accepts ``nan``/``inf`` and Python underscore/hex
    # forms (``1_000``, ``0x10``) that are junk or invalid as raw SQL tokens, so
    # anything that isn't a plain numeric literal falls back to a quoted string
    # (a clean type error at UC beats an unquoted token in the statement).
    raw = str(value)
    try:
        num = float(raw)
    except (ValueError, TypeError):
        return sql_str_literal(raw)
    if math.isfinite(num) and _NUMERIC_LITERAL.fullmatch(raw):
        return raw
    return sql_str_literal(raw)


def catalog_tool(
    catalog: str,
    schema: str,
    *,
    name: str = "list_tables",
    description: str | None = None,
) -> Any:
    """Return a tool that lists tables in a Unity Catalog schema.

    Usage::

        from apx_agent import Agent, catalog_tool

        agent = Agent(tools=[catalog_tool("main", "sales")])

    Args:
        catalog: Unity Catalog catalog name.
        schema:  Schema name within the catalog.
        name:    Tool name shown to the LLM. Defaults to ``"list_tables"``.
        description: Tool description shown to the LLM.
    """
    from ._defaults import UserClientDependency

    _desc = description or f"List all tables in {catalog}.{schema} with their names and descriptions."

    async def _list_tables(ws: UserClientDependency) -> list[dict[str, Any]]:  # type: ignore[valid-type]
        """Placeholder doc — overwritten below."""
        tables = []
        try:
            for t in ws.tables.list(catalog_name=catalog, schema_name=schema):
                tables.append({
                    "name": t.name,
                    "full_name": t.full_name,
                    "table_type": str(getattr(t, "table_type", "") or ""),
                    "comment": getattr(t, "comment", None) or "",
                })
        except Exception as e:
            logger.warning("Failed to list tables in %s.%s: %s", catalog, schema, e)
        return tables

    _list_tables.__name__ = name
    _list_tables.__qualname__ = name
    _list_tables.__doc__ = _desc
    return _list_tables


def lineage_tool(
    *,
    name: str = "get_table_lineage",
    description: str | None = None,
) -> Any:
    """Return a tool that fetches upstream/downstream lineage for a table.

    Usage::

        from apx_agent import Agent, lineage_tool

        agent = Agent(tools=[lineage_tool()])

    The returned tool accepts ``table_name: str`` — the fully qualified name
    (``catalog.schema.table_name``).

    Args:
        name:        Tool name shown to the LLM. Defaults to ``"get_table_lineage"``.
        description: Tool description shown to the LLM.
    """
    from ._defaults import UserClientDependency

    _desc = description or (
        "Get the upstream sources and downstream consumers for a Unity Catalog table. "
        "Pass the full table name as catalog.schema.table_name."
    )

    async def _get_lineage(table_name: str, ws: UserClientDependency) -> dict[str, Any]:  # type: ignore[valid-type]
        """Placeholder doc — overwritten below."""
        try:
            result = ws.api_client.do(
                "GET",
                "/api/2.0/lineage-tracking/table-lineage",
                query={"table_name": table_name},
            )
        except DatabricksError as e:
            # A missing table / denied access is a finding the agent should
            # reason about, not a pipeline-fatal 500 (#562). Parsing bugs below
            # are NOT caught, so a genuine defect still fails loud.
            raise ToolError(f"get_table_lineage failed for {table_name!r}: {e}") from e
        assert isinstance(result, dict)
        upstreams = [
            {
                "full_name": u.get("tableInfo", {}).get("name", ""),
                "table_type": u.get("tableInfo", {}).get("table_type", ""),
            }
            for u in result.get("upstreams", [])
            if u.get("tableInfo")
        ]
        downstreams = [
            {
                "full_name": d.get("tableInfo", {}).get("name", ""),
                "table_type": d.get("tableInfo", {}).get("table_type", ""),
            }
            for d in result.get("downstreams", [])
            if d.get("tableInfo")
        ]
        return {"table": table_name, "upstreams": upstreams, "downstreams": downstreams}

    _get_lineage.__name__ = name
    _get_lineage.__qualname__ = name
    _get_lineage.__doc__ = _desc
    return _get_lineage


def schema_tool(
    *,
    name: str = "describe_table",
    description: str | None = None,
) -> Any:
    """Return a tool that describes the columns of a Unity Catalog table.

    Usage::

        from apx_agent import Agent, schema_tool

        agent = Agent(tools=[schema_tool()])

    The returned tool accepts ``table_name: str`` — the fully qualified name
    (``catalog.schema.table_name``).

    Args:
        name:        Tool name shown to the LLM. Defaults to ``"describe_table"``.
        description: Tool description shown to the LLM.
    """
    from ._defaults import UserClientDependency

    _desc = description or (
        "Describe the columns of a Unity Catalog table — names, types, and descriptions. "
        "Pass the full table name as catalog.schema.table_name."
    )

    async def _describe_table(table_name: str, ws: UserClientDependency) -> list[dict[str, Any]]:  # type: ignore[valid-type]
        """Placeholder doc — overwritten below."""
        try:
            t = ws.tables.get(full_name=table_name)
        except DatabricksError as e:
            # Missing table / denied access is a finding, not a 500 (#562).
            raise ToolError(f"describe_table failed for {table_name!r}: {e}") from e
        return [
            {
                "name": col.name,
                "type": str(col.type_name or ""),
                "type_text": col.type_text or "",
                "comment": col.comment or "",
                "nullable": col.nullable if col.nullable is not None else True,
                "position": col.position if col.position is not None else 0,
            }
            for col in (t.columns or [])
        ]

    _describe_table.__name__ = name
    _describe_table.__qualname__ = name
    _describe_table.__doc__ = _desc
    return _describe_table


def uc_function_tool(
    function_name: str,
    *,
    auth: Literal["user", "app"] = "user",
    name: str | None = None,
    description: str | None = None,
    ws: Any | None = None,
) -> Any:
    """Return a tool that executes a Unity Catalog function via SQL.

    Parameter names, types, and order come from the baked ``.apx/schema.json``
    signature when available. Local projects without a baked signature fall
    back to one live UC lookup on the first call.

    Usage::

        from apx_agent import Agent, uc_function_tool

        agent = Agent(tools=[
            uc_function_tool("main.tools.classify_intent"),
        ])

    Description policy — in order of precedence:
      1. ``description`` argument, when set.
      2. The UC function's baked ``comment`` or, when ``ws`` is provided,
         the live comment fetched at factory time.
      3. A generic ``"Execute the Unity Catalog function ..."`` fallback.

    Pass ``ws`` to get the data team's documentation (the function's UC
    ``COMMENT``) surfaced as the LLM-facing tool description without the
    AI engineer having to copy it. The ``uc_function_toolkit`` helper
    does this automatically for every function in a schema.

    Args:
        function_name: Fully qualified UC function name (``catalog.schema.function``).
        auth:          ``"user"`` (default) runs as the calling user (OBO), so
                       the caller's UC grants apply. ``"app"`` runs as the App
                       service principal; it is never used unless explicitly
                       requested.
        name:          Tool name shown to the LLM. Defaults to the short function name.
        description:   Tool description override. When omitted and ``ws`` is set,
                       falls back to the UC function's ``comment``.
        ws:            Optional workspace client. When provided, the factory
                       eagerly fetches the function's ``comment`` to use as
                       the default description. Without ``ws``, the generic
                       fallback description is used.
    """
    if auth not in ("user", "app"):
        raise ValueError("uc_function_tool() auth must be 'user' or 'app'")

    from ._defaults import ClientDependency, UserClientDependency

    _short_name = function_name.rsplit(".", 1)[-1]
    _tool_name = name or _short_name

    # Mutable cache — populated from the baked manifest or on first live call.
    # Key: "parameters" (list ordered by position).
    _cache: dict[str, Any] = {}

    from ._schema import load_baked_schema
    _baked = load_baked_schema()
    _signature = (
        (_baked.get("functions") or {}).get(function_name)
        if isinstance(_baked, dict) else None
    )
    if isinstance(_signature, dict) and isinstance(_signature.get("parameters"), list):
        _cache["parameters"] = sorted(
            _signature["parameters"], key=lambda parameter: parameter.get("position", 0)
        )

    baked_comment = _signature.get("comment") if isinstance(_signature, dict) else None
    _comment_desc = str(baked_comment).strip() if baked_comment else None
    if ws is not None and description is None and _signature is None:
        try:
            func_info = ws.functions.get(function_name)
            comment = getattr(func_info, "comment", None)
            if comment:
                _comment_desc = comment.strip()
        except Exception as e:
            logger.warning(
                "Failed to fetch comment for UC function %s: %s — "
                "falling back to generic description.",
                function_name, e,
            )

    from ._tool_factory import resolve_description
    _initial_desc = resolve_description(
        description,
        uc_comment=_comment_desc,
        fallback=(
            f"Execute the Unity Catalog function `{function_name}`. "
            f"Pass parameters as a dict with parameter names as keys, e.g. "
            f'`{{"param1": "value1", "param2": 42}}`.'
        ),
    )

    async def _execute(params: dict[str, Any], ws: Any) -> Any:
        # Fetch and cache function definition on first call
        if not _cache:
            try:
                func_info = ws.functions.get(function_name)
            except DatabricksError as e:
                # Unknown function / denied access is a finding, not a 500 (#562).
                raise ToolError(
                    f"UC function {function_name!r} lookup failed: {e}. "
                    "Bake function signatures with `apx-agent agents refresh-schema` "
                    "or grant the runtime token the `unity-catalog` scope."
                ) from e
            raw_params = getattr(getattr(func_info, "input_params", None), "parameters", None) or []
            _cache["parameters"] = sorted(
                [
                    {
                        "name": p.name,
                        "position": p.position if p.position is not None else 0,
                        "type_name": str(p.type_name or "STRING"),
                    }
                    for p in raw_params
                ],
                key=lambda p: p["position"],
            )

        # Build positional SQL args from param dict
        cached_params: list[dict[str, Any]] = _cache["parameters"]
        known_names = {p["name"] for p in cached_params}
        unknown = set(params) - known_names
        if unknown:
            raise ToolError(
                f"Unknown parameter(s) for UC function {function_name!r}: "
                f"{', '.join(sorted(unknown))}. "
                f"Expected: {', '.join(p['name'] for p in cached_params) or '(none)'}."
            )
        # Preserve the existing omitted-argument behavior (NULL). Do not require
        # every signature parameter here: older baked signatures do not carry
        # enough metadata to distinguish required parameters from defaults.
        sql_args = [
            _to_sql_literal(params.get(p["name"]), p["type_name"])
            for p in cached_params
        ]
        sql = (
            f"SELECT {function_name}()"
            if not sql_args
            else f"SELECT {function_name}({', '.join(sql_args)})"
        )

        try:
            rows = run_sql(ws, sql, warehouse_id=None)
        except (DatabricksError, RuntimeError) as e:
            # run_sql raises RuntimeError on query failure (incl. the #556
            # re-authorize hint). Contain it as a finding rather than a 500 (#562).
            raise ToolError(f"UC function {function_name!r} call failed: {e}") from e

        # Scalar function: unwrap the single cell
        if rows and len(rows) == 1 and len(rows[0]) == 1:
            return next(iter(rows[0].values()))
        return rows

    if auth == "user":
        async def _call_uc_function(params: dict[str, Any], ws: UserClientDependency) -> Any:  # type: ignore[valid-type]
            """Placeholder doc — overwritten below."""
            return await _execute(params, ws)
    else:
        async def _call_uc_function(  # type: ignore[misc]
            params: dict[str, Any], ws: ClientDependency,  # type: ignore[valid-type]
        ) -> Any:
            """Placeholder doc — overwritten below."""
            return await _execute(params, ws)

    # Declare the UC function as a Mosaic AI resource so the compile path can
    # auto-derive ``resources=[DatabricksFunction(...)]`` at log time.
    from ._resources import ResourceSpec
    from ._tool_factory import build_tool
    return build_tool(
        _call_uc_function,
        name=_tool_name,
        description=_initial_desc,
        resources=[ResourceSpec("uc_function", function_name)],
    )


def uc_tool(
    object_name: str,
    *,
    auth: Literal["user", "app"] = "user",
    name: str | None = None,
    description: str | None = None,
    ws: Any | None = None,
) -> Any:
    """Bind a Unity Catalog tool object by its three-part name (#1432).

    ``object_name`` is a UC function or a tool published to UC with
    ``publish_tools_to_uc`` — both are UC functions, resolved and executed
    through :func:`uc_function_tool`. On top of that, ``uc_tool`` declares a
    ``ServiceBinding(object_name, auth)`` on the tool, so the agent's declared
    bindings name every governed object it calls.

    Runs as the calling user (OBO) by default, so the caller's UC grants apply;
    pass ``auth="app"`` explicitly to run as the App service principal. The
    declared binding auth always matches the runtime identity.

    Args:
        object_name: Three-part UC object name (``catalog.schema.object``).
        auth:        ``"user"`` (default, OBO) or ``"app"`` (App service
                     principal, only when explicitly requested).
        name:        Tool name shown to the LLM. Defaults to the short object name.
        description: Tool description override (see :func:`uc_function_tool`).
        ws:          Optional workspace client for a factory-time comment lookup.

    Example::

        from apx_agent import Agent, uc_tool

        agent = Agent(tools=[uc_tool("main.tools.classify_intent")])
    """
    from ._resources import ServiceBinding, bind_service

    binding = ServiceBinding(object_name, auth, kind="function")  # validates catalog.schema.object
    return bind_service(
        uc_function_tool(object_name, auth=auth, name=name, description=description, ws=ws),
        binding,
    )


def tool_uc_names(tools: Iterable[Any]) -> dict[str, str]:
    """Map each bound tool to the UC object it calls, for tag rules (#1434).

    Collects the three-part UC name each tool declares: the
    ``ServiceBinding(kind="function")`` that :func:`uc_tool` attaches and
    the ``ResourceSpec("uc_function", ...)`` that ``@tool(uc=...)`` /
    :func:`uc_function_tool` attach. Pass the result to
    ``UCTagPolicy(tool_uc_names=...)`` so approval rules come from the
    objects' Unity Catalog tags instead of per-agent configuration. When
    a tool declares both, the resource (the executed object) wins.

    Args:
        tools: The agent's tool callables.

    Returns:
        ``{tool_name: uc_object_name}`` for every tool that declares a UC
        function. Tools without one are omitted — they are not
        tag-governed.
    """
    from ._resources import get_resources

    names: dict[str, str] = {}
    for tool_fn in tools:
        uc_name = None
        for binding in getattr(tool_fn, "_apx_service_bindings", None) or []:
            if getattr(binding, "kind", None) == "function":
                uc_name = binding.service
        for spec in get_resources(tool_fn):
            if spec.kind == "uc_function":
                uc_name = spec.identifier
        tool_name = getattr(tool_fn, "__name__", None)
        if uc_name is not None and tool_name:
            names[str(tool_name)] = uc_name
    return names


def uc_tag_reader(
    ws: Any, *, entity_type: str = "function",
) -> Callable[[str], dict[str, str] | None]:
    """Build a ``UCTagPolicy`` tag reader from a workspace client (#1434).

    The returned callable fetches the tag assignments on a three-part UC
    object name and returns them as ``{tag_key: tag_value}``. Any lookup
    failure returns ``None`` — ``UCTagPolicy`` treats that as fail-closed
    (the call requires approval) rather than silently allowing it.

    Args:
        ws: A workspace client (or any object exposing
            ``entity_tag_assignments.list``).
        entity_type: The UC entity type the tags are read from. Defaults
            to ``"function"`` — the object a bound tool executes. If a
            workspace rejects tag assignments on functions, operators
            can tag the enclosing object and read from that type
            instead; the failure mode is fail-closed either way.

    Returns:
        A ``tag_reader`` callable for ``UCTagPolicy``.
    """

    def read(uc_name: str) -> dict[str, str] | None:
        try:
            return {
                assignment.tag_key: assignment.tag_value
                for assignment in ws.entity_tag_assignments.list(entity_type, uc_name)
            }
        except Exception as exc:  # any failure must fail closed, not raise
            logger.warning(
                "Could not read UC tags for %s (%s) — UCTagPolicy will fail closed.",
                uc_name, exc,
            )
            return None

    return read


def uc_function_toolkit(
    catalog_schema: str,
    *,
    ws: Any | None = None,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[Any]:
    """Discover Unity Catalog functions in a schema and return them as tools.

    Lists every function in ``catalog.schema``, builds a ``uc_function_tool``
    for each, and returns the list. Each returned tool carries the function's
    UC ``comment`` as its LLM-facing description and an auto-attached
    ``DatabricksFunction`` resource declaration.

    Use this to register an entire UC-governed tool surface in one line —
    the data team curates the schema; the agent picks up everything they
    publish without per-function wiring::

        from apx_agent import Agent, uc_function_toolkit
        from databricks.sdk import WorkspaceClient

        agent = Agent(
            instructions="Triage customer queries.",
            tools=uc_function_toolkit("main.agent_tools", ws=WorkspaceClient()),
        )

    Args:
        catalog_schema: ``"catalog.schema"`` identifying the UC schema to
            enumerate.
        ws: Workspace client used to list functions and fetch each
            function's comment. When omitted, a default ``WorkspaceClient()``
            is constructed (works in any environment where the
            ``databricks`` CLI / SDK auth chain is configured).
        include: Optional whitelist — only functions whose short names
            are in this list are returned. Use to bound the surface in a
            larger shared schema.
        exclude: Optional blacklist — functions whose short names are in
            this list are skipped.

    Returns:
        A list of tool callables ready to pass to ``Agent(tools=...)``.
        Empty list if the schema has no functions (or if listing fails;
        a warning is logged).
    """
    if "." not in catalog_schema or catalog_schema.count(".") != 1:
        raise ValueError(
            f"uc_function_toolkit expects a two-part catalog.schema identifier; "
            f"got {catalog_schema!r}"
        )
    catalog, schema = catalog_schema.split(".")

    from ._schema import load_baked_schema
    baked = load_baked_schema()
    baked_functions = (
        baked.get("functions")
        if isinstance(baked, dict)
        and baked.get("catalog") == catalog
        and baked.get("schema") == schema
        and isinstance(baked.get("functions"), dict)
        else None
    )
    if baked_functions is not None:
        from types import SimpleNamespace
        function_infos = [
            SimpleNamespace(
                name=full_name.rsplit(".", 1)[-1],
                full_name=full_name,
                comment=signature.get("comment"),
            )
            for full_name, signature in baked_functions.items()
            if isinstance(signature, dict)
            and full_name.startswith(f"{catalog}.{schema}.")
        ]
    else:
        if ws is None:
            from databricks.sdk import WorkspaceClient
            ws = WorkspaceClient()
        try:
            function_infos = list(ws.functions.list(catalog_name=catalog, schema_name=schema))
        except Exception as e:
            logger.warning(
                "uc_function_toolkit: failed to list functions in %s.%s: %s",
                catalog, schema, e,
            )
            return []

    include_set = set(include) if include else None
    exclude_set = set(exclude) if exclude else set()

    tools: list[Any] = []
    for info in function_infos:
        short_name = getattr(info, "name", None)
        if not short_name:
            continue
        if include_set is not None and short_name not in include_set:
            continue
        if short_name in exclude_set:
            continue
        full_name = getattr(info, "full_name", None) or f"{catalog}.{schema}.{short_name}"
        # Use the info we already have to set the description, avoiding a
        # second ws.functions.get round-trip per function. uc_function_tool
        # accepts a pre-resolved description.
        comment = getattr(info, "comment", None)
        tools.append(uc_function_tool(
            full_name,
            description=(comment.strip() if comment else None),
        ))

    return tools
