"""sql_tool — expose a Databricks SQL warehouse as a tool.

A general-purpose SQL execution tool the LLM can call to query data. For
production tools that should only query specific tables, prefer wrapping
the SQL in a UC function and registering it via ``@tool(uc=...)``
(governed, auditable, narrowly scoped). Use ``sql_tool`` when the agent
genuinely needs to author SQL on the fly.

Annotations are intentionally NOT deferred (no ``from __future__ import annotations``)
so that ``UserClientDependency`` is resolved eagerly at function definition time
and ``get_type_hints()`` in ``_inspection.py`` sees the real ``Annotated[...]``
type, not a string.
"""

import logging
from collections.abc import Callable
from typing import Any

from ._sql import run_sql

logger = logging.getLogger(__name__)


def sql_tool(
    *,
    warehouse_id: str | None = None,
    name: str = "run_sql",
    description: str | None = None,
    max_rows: int = 1000,
    tenant: bool = False,
) -> Any:
    """Return a tool that runs a SQL query and returns the rows.

    The query runs against a Databricks SQL warehouse. When ``warehouse_id``
    is provided, that warehouse is used and declared as a Mosaic AI resource;
    when omitted, the framework auto-discovers a warehouse at call time
    (handy for dev, less suitable for production where you want explicit
    governance).

    The workspace client is injected automatically and runs as the calling
    user, so UC table grants apply.

    Usage::

        from apx_agent import Agent, sql_tool

        agent = Agent(tools=[
            sql_tool(warehouse_id="abc123",
                     description="Run SQL against the analytics warehouse."),
        ])

    Args:
        warehouse_id: Fixed SQL warehouse ID to use. When set, declared as
            a ``DatabricksSQLWarehouse`` resource at log time (which also
            derives the ``sql`` OBO scope). When omitted, the warehouse is
            auto-discovered on each call (no resource declaration); the
            ``sql`` OBO scope is still declared so deploy does not depend on
            the scaffold baseline alone.
        name: Tool name shown to the LLM. Defaults to ``"run_sql"``.
        description: Tool description shown to the LLM. When omitted,
            generated from the warehouse_id (or a generic description).
        max_rows: Maximum number of rows returned to the LLM. Truncated
            with a warning if the query produces more. Default 1000.
        tenant: Run as the request's resolved query identity on the agent's
            pinned warehouse (``query_identity=`` #1448, or the deprecated
            ``tenant_sql=``). The external user or tenant comes from trusted
            request context, never from the model. Under ``tenant_sql=`` a
            request with no resolved tenant is refused; under
            ``query_identity=`` it runs as the OBO user or the app service
            principal. Do not also pass ``warehouse_id``.
    """
    from ._defaults import UserClientDependency
    from ._resources import ResourceSpec, require_user_api_scopes
    from ._tool_factory import build_tool

    if tenant:
        if warehouse_id is not None:
            raise ValueError("sql_tool(tenant=True) runs on tenant_sql.warehouse_id; do not pass warehouse_id")
        return _tenant_sql_tool(name=name, description=description, max_rows=max_rows)

    if description is None:
        if warehouse_id:
            _desc = (
                f"Run a SQL query against warehouse `{warehouse_id}` and return the rows. "
                f"Returns up to {max_rows} rows. Auth is per-call user identity — "
                f"the query sees only what the calling user has UC grants on."
            )
        else:
            _desc = (
                f"Run a SQL query and return the rows. Returns up to {max_rows} rows. "
                f"Auth is per-call user identity — the query sees only what the "
                f"calling user has UC grants on."
            )
    else:
        _desc = description

    async def _run_sql(query: str, ws: UserClientDependency) -> dict[str, Any]:  # type: ignore[valid-type]
        """Placeholder doc — overwritten below."""
        return _rows_result(lambda: run_sql(ws, query, warehouse_id=warehouse_id), max_rows)

    tool = build_tool(
        _run_sql,
        name=name,
        description=_desc,
        resources=[ResourceSpec("sql_warehouse", warehouse_id)] if warehouse_id else (),
    )
    if not warehouse_id:
        require_user_api_scopes(tool, ["sql"])
    return tool


def _rows_result(run: Callable[[], list[dict[str, Any]]], max_rows: int) -> dict[str, Any]:
    """The tool payload for one query: rows (truncated to *max_rows*) or the error."""
    try:
        rows = run()
    except Exception as e:
        logger.warning("SQL query failed: %s", e)
        return {"error": str(e), "rows": []}

    truncated = len(rows) > max_rows
    if truncated:
        logger.info("SQL result truncated from %d to %d rows", len(rows), max_rows)
        rows = rows[:max_rows]
    return {
        "row_count": len(rows),
        "truncated": truncated,
        "rows": rows,
    }


def _tenant_sql_tool(*, name: str, description: str | None, max_rows: int) -> Any:
    """``sql_tool(tenant=True)``: the query runs as the request tenant's token."""
    from ._defaults import TenantSqlDependency
    from ._tool_factory import build_tool

    desc = description if description is not None else (
        f"Run a SQL query and return the rows. Returns up to {max_rows} rows. "
        "The query runs with the current tenant's own credentials, so it sees only "
        "the rows the tenant-filtered views return for that tenant."
    )

    async def _run_sql(query: str, sql: TenantSqlDependency) -> dict[str, Any]:  # type: ignore[valid-type]
        """Placeholder doc — overwritten below."""
        return _rows_result(lambda: sql(query), max_rows)

    return build_tool(_run_sql, name=name, description=desc)
