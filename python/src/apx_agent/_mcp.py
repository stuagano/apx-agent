"""MCP server — SSE and stateless HTTP transports for Genie Code / Claude Desktop / Cursor."""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI

from ._models import AgentContext

@dataclass(frozen=True)
class _McpComponents:
    server: Any
    sse_transport: Any


# Request-scoped auth context — avoids race conditions with concurrent MCP clients
_mcp_auth_header: contextvars.ContextVar[str] = contextvars.ContextVar("_mcp_auth_header", default="")
_mcp_obo_token: contextvars.ContextVar[str] = contextvars.ContextVar("_mcp_obo_token", default="")
_mcp_caller_email: contextvars.ContextVar[str] = contextvars.ContextVar("_mcp_caller_email", default="")
_mcp_tenant_headers: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "_mcp_tenant_headers", default=None
)


def set_mcp_auth(
    auth_header: str, obo_token: str, caller_email: str, tenant_headers: dict[str, str] | None = None
) -> None:
    """Set MCP auth context for the current request (called from protocol routes).

    *tenant_headers* (tenant mode only) are forwarded to the tool route, which
    resolves the tenant from them under the trusted-caller rules.
    """
    _mcp_auth_header.set(auth_header)
    _mcp_obo_token.set(obo_token)
    _mcp_caller_email.set(caller_email)
    _mcp_tenant_headers.set(tenant_headers)


def mcp_tenant_headers(request: Any) -> dict[str, str] | None:
    """The upstream caller and tenant header to forward to ``/tools`` under the claim path."""
    from ._tenant_sql import tenant_sql_for

    ctx = getattr(request.app.state, "agent_context", None)
    cfg = tenant_sql_for(ctx.agent) if ctx is not None else None
    if cfg is None:
        return None
    names = ["X-Forwarded-User", *([cfg.tenant_header] if cfg.tenant_header else [])]
    return {name: request.headers[name] for name in names if name in request.headers}


def _build_mcp_components(ctx: AgentContext, app: FastAPI, api_prefix: str = "/api") -> _McpComponents:
    """Build an MCP Server + SseServerTransport from the agent's tool registry.

    Returns server and sse_transport to be stored on app.state.
    Tool calls are dispatched via ASGI to the existing {api_prefix}/tools/<name> routes
    so they share the same FastAPI dependency injection (auth, workspace client, etc.).
    """
    from mcp.server import Server
    from mcp.server.sse import SseServerTransport
    import mcp.types as mcp_types

    server: Any = Server(ctx.config.name)
    sse = SseServerTransport("/mcp/messages/")

    @server.list_tools()
    async def _list_tools() -> list[Any]:
        from ._tool_scope import ToolScope, caller_allowed

        caller = _mcp_caller_email.get()
        return [
            mcp_types.Tool(
                name=t.name,
                description=t.description or "",
                inputSchema=t.input_schema or {"type": "object", "properties": {}},
            )
            for t in ctx.tools
            if caller_allowed(ToolScope(callers=t.callers), caller)
        ]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict[str, Any] | None) -> list[Any]:
        from httpx import ASGITransport, AsyncClient

        # Read auth from request-scoped contextvars (set by protocol routes)
        mcp_auth = _mcp_auth_header.get()
        mcp_obo = _mcp_obo_token.get()
        mcp_caller = _mcp_caller_email.get()
        extra_headers: dict[str, str] = {}
        if mcp_auth:
            extra_headers["Authorization"] = mcp_auth
        if mcp_obo:
            extra_headers["X-Forwarded-Access-Token"] = mcp_obo
        if mcp_caller:
            # The tool route enforces the callers allowlist (#831) on this header.
            extra_headers["X-Forwarded-Email"] = mcp_caller
        tenant_headers = _mcp_tenant_headers.get()
        if tenant_headers:
            extra_headers.update(tenant_headers)

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://internal",
        ) as client:
            response = await client.post(
                f"{api_prefix}/tools/{name}",
                json=arguments or {},
                headers=extra_headers,
            )

        import json as _json

        if response.status_code >= 400:
            text = f"Tool error ({response.status_code}): {response.text}"
        else:
            result = response.json()
            text = result if isinstance(result, str) else _json.dumps(result, indent=2)

        return [mcp_types.TextContent(type="text", text=text)]

    return _McpComponents(server=server, sse_transport=sse)
